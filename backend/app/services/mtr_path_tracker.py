"""MTR path-change tracker (plans/2026-11-25_mtr-path-monitor-plan.md §3, phase 2).

Every minute, for curated + enabled paths only: one paged OpenSearch query per cluster for the
runs newer than each path's watermark, then the comparison below, then the results are stored
in PostgreSQL (tracker state on `mtr_series`, events in `mtr_path_events`). Comparing run
sequences is ordering logic, not a sum / avg, so Q-05 holds.

Comparison (L2, ECMP-tolerant, §3.2):
- a run becomes a list of tokens, one per hop position: "*" for a silent hop, "T" for the target
  of a reached run (so DNS rotation of the target never counts), otherwise the hop IP;
- the current path keeps, per position, the set of IPs known there. A run matches when it has
  the same hop count and every answering hop's IP is in that position's set (a position that
  was always silent accepts any IP — the router simply answered);
- an IP that showed up in a transient (a candidate that fell back before K runs) and shows up
  again is absorbed into the set: that is ECMP, not a change (§3.4). Only deviations of at most
  2 hops are absorbed, so two whole paths taking turns stay visible as flapping;
- unreached runs are skipped — they feed reachability, not path comparison (§3.3).

Confirmation (§3.3): a candidate becomes a change after K = 5 consecutive runs. A switch is any
run whose class (match / which deviation) differs from the run before, confirmed or not;
≥ 3 switches in 30 min = flapping: one flapping event, changes are held until it clears
(< 3 switches in the window), then the path it settled on is confirmed normally.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, select, update

from app.db.models import MtrPathEvent, MtrSeries
from app.db.session import AsyncSessionLocal
from app.opensearch import mtr as mtr_qb

logger = logging.getLogger("nod.services.mtr_path_tracker")

K_CONFIRM = 5                      # consecutive runs to confirm a change (decision #4)
FLAP_WINDOW_MS = 30 * 60 * 1000    # flapping window
FLAP_SWITCHES = 3                  # switches in the window that make it flapping
ECMP_MAX_HOPS = 2                  # a deviation this small can be absorbed as ECMP
TRANSIENT_TTL_MS = 24 * 3600 * 1000  # ECMP memory (known-set learning window)
BACKFILL_MS = 24 * 3600 * 1000     # a new / long-idle path starts from the last 24 h
RETENTION_DAYS = 180               # mtr_path_events retention (decision #5)


# ── Pure comparison logic ────────────────────────────────────────


def tokens(path: list[str], reached: bool) -> Optional[list[str]]:
    """Run path → per-position tokens, or None for an unreached run."""
    if not reached or not path:
        return None
    out = ["*" if not ip or ip == "*" else ip for ip in path]
    out[-1] = "T"
    return out


def _deviations(tok: list[str], hops: list[list[str]]) -> Optional[list[list[Any]]]:
    """[[position, ip], …] where the run leaves the current path; None = different hop count."""
    if len(tok) != len(hops):
        return None
    devs: list[list[Any]] = []
    for i, t in enumerate(tok):
        if t in ("*", "T") or not hops[i] or t in hops[i]:
            continue
        devs.append([i, t])
    return devs


def _class_key(devs: Optional[list[list[Any]]], hop_count: int) -> str:
    if devs is None:
        return f"len:{hop_count}"
    return "C" if not devs else "D:" + ",".join(f"{i}={ip}" for i, ip in devs)


def _add(hops: list[list[str]], tok: list[str]) -> None:
    for i, t in enumerate(tok):
        if t not in ("*", "T") and t not in hops[i]:
            hops[i].append(t)


def _new_path(tok: list[str], as_path: Optional[str], isp: Optional[str]) -> dict:
    hops: list[list[str]] = [[] for _ in tok]
    _add(hops, tok)
    return {"hops": hops, "path": tok, "as_path": as_path, "isp": isp}


def _diff(a: list[str], b: list[str]) -> list[int]:
    """1-based hop numbers where two token paths differ (silent hops never count)."""
    out = [i + 1 for i in range(min(len(a), len(b))) if "*" not in (a[i], b[i]) and a[i] != b[i]]
    out += [i + 1 for i in range(min(len(a), len(b)), max(len(a), len(b)))]
    return out


def same_route(state: Optional[dict], path_str: Optional[str]) -> bool:
    """True when a path (run.path_str) matches the tracker's current route — it differs only by
    ECMP members, silent hops or the target IP. Used to label path variants in the UI."""
    cur = (state or {}).get("cur")
    if not cur or not path_str:
        return False
    tok = tokens(path_str.split(" > "), True)
    return tok is not None and _deviations(tok, cur["hops"]) == []


def _ms(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)


def step(state: Optional[dict], run: dict) -> tuple[dict, list[dict]]:
    """Feed one run (oldest first) into a path's tracker state.

    Returns the new state and the actions it produced:
    {"op": "change", ...event fields} · {"op": "flap_start", ...} · {"op": "flap_end", ...}.
    """
    st: dict = dict(state or {})
    actions: list[dict] = []
    tok = tokens(run.get("path") or [], bool(run.get("reached")))
    if tok is None:
        return st, actions
    ts = int(run["ts_ms"])

    if not st.get("cur"):  # first reached run: becomes the current path, no event
        st.update(cur=_new_path(tok, run.get("as_path"), run.get("isp")), cand=None,
                  transients={}, switches=[], prev="C", flap=None)
        return st, actions

    cur = st["cur"]
    transients: dict[str, int] = {k: v for k, v in (st.get("transients") or {}).items() if ts - v < TRANSIENT_TTL_MS}
    devs = _deviations(tok, cur["hops"])

    # ECMP: an IP already seen in a transient at this hop joins the known set. Only for small
    # deviations (≤ ECMP_MAX_HOPS hops) — two whole paths alternating is flapping, not ECMP.
    if devs and len(devs) <= ECMP_MAX_HOPS:
        for i, ip in [d for d in devs if f"{d[0]}|{d[1]}" in transients]:
            cur["hops"][i].append(ip)
        devs = _deviations(tok, cur["hops"])

    key = _class_key(devs, len(tok))
    switches = [t for t in (st.get("switches") or []) if ts - t < FLAP_WINDOW_MS]
    if key != st.get("prev"):
        switches.append(ts)

    flap = st.get("flap")
    if not flap and len(switches) >= FLAP_SWITCHES:
        flap = {"since": switches[0], "id": str(uuid.uuid4())}
        actions.append({"op": "flap_start", "id": flap["id"], "detected_at": _ms(switches[0]),
                        "switches": len(switches), "first_run_id": run.get("run_id")})
    elif flap and len(switches) < FLAP_SWITCHES:
        actions.append({"op": "flap_end", "id": flap["id"], "ended_at": _ms(ts)})
        flap = None

    cand = st.get("cand")
    if key == "C":
        if cand:  # fell back before K runs: a transient — remember its IPs for ECMP learning
            for i, ip in cand.get("devs") or []:
                transients[f"{i}|{ip}"] = ts
            cand = None
        _add(cur["hops"], tok)
        cur.update(path=tok, as_path=run.get("as_path") or cur.get("as_path"), isp=run.get("isp") or cur.get("isp"))
    else:
        if cand and cand["key"] == key:
            cand["n"] += 1
            cand.update(path=tok, as_path=run.get("as_path"), isp=run.get("isp"), last_run_id=run.get("run_id"))
        else:
            if cand:
                for i, ip in cand.get("devs") or []:
                    transients[f"{i}|{ip}"] = ts
            cand = {"key": key, "devs": devs or [], "n": 1, "first_ts": ts, "first_run_id": run.get("run_id"),
                    "last_run_id": run.get("run_id"), "path": tok, "as_path": run.get("as_path"), "isp": run.get("isp")}
        if cand["n"] >= K_CONFIRM and not flap:
            changed = _diff(cur["path"], cand["path"])
            actions.append({
                "op": "change",
                "detected_at": _ms(cand["first_ts"]), "confirmed_at": _ms(ts),
                "first_run_id": cand["first_run_id"], "confirm_run_id": run.get("run_id"),
                "from_path": cur["path"], "to_path": cand["path"],
                "diverge_hop": changed[0] if changed else None, "changed_hops": changed,
                "from_as_path": cur.get("as_path"), "to_as_path": cand.get("as_path"),
                "asn_changed": (cur.get("as_path") or "") != (cand.get("as_path") or ""),
                "from_isp": cur.get("isp"), "to_isp": cand.get("isp"),
                "isp_changed": (cur.get("isp") or "") != (cand.get("isp") or ""),
            })
            st["cur"] = _new_path(cand["path"], cand.get("as_path"), cand.get("isp"))
            cand = None
            key = "C"

    st.update(cand=cand, transients=transients, switches=switches, prev=key, flap=flap)
    return st, actions


# ── Job ──────────────────────────────────────────────────────────


def _event_row(series_id: str, a: dict) -> MtrPathEvent:
    fields = {k: v for k, v in a.items() if k not in ("op", "id")}
    if a["op"] == "flap_start":
        return MtrPathEvent(id=a["id"], series_id=series_id, kind="flapping", level="L2", **fields)
    return MtrPathEvent(series_id=series_id, kind="change", level="L2", **fields)


async def run_tracker() -> None:
    """One tracker tick for every curated, enabled path."""
    t0 = time.monotonic()
    now = int(time.time() * 1000)
    async with AsyncSessionLocal() as db:
        series = list((await db.execute(select(MtrSeries).where(MtrSeries.enabled.is_(True)))).scalars().all())
        snap = {s.id: (s.cluster, s.source_name, s.label, s.watermark_ms, s.watermark_run_id, s.tracker_state)
                for s in series}
    if not snap:
        return

    # One paged query per cluster, from the oldest watermark (or 24 h back for a new path).
    by_cluster: dict[str, list[str]] = {}
    for sid, (cluster, *_rest) in snap.items():
        by_cluster.setdefault(cluster, []).append(sid)

    async def fetch(cluster: str, ids: list[str]) -> list[dict]:
        starts = [max(snap[i][3] or 0, now - BACKFILL_MS) for i in ids]
        pairs = [(snap[i][1], snap[i][2]) for i in ids]
        return await mtr_qb.tracker_runs(cluster, pairs, min(starts), now)

    clusters = [c for c in by_cluster if c in mtr_qb.CLUSTERS]
    results = await asyncio.gather(*(fetch(c, by_cluster[c]) for c in clusters), return_exceptions=True)

    events = 0
    async with AsyncSessionLocal() as db:
        for cluster, runs in zip(clusters, results):
            if isinstance(runs, BaseException):
                logger.warning("MTR tracker: %s query failed: %s", cluster, runs)
                continue
            for sid in by_cluster[cluster]:
                _c, source, label, wm, wm_run, state = snap[sid]
                floor = max(wm or 0, now - BACKFILL_MS)
                mine = [r for r in runs if r["source"] == source and r["label"] == label
                        and (r["ts_ms"] > floor or (r["ts_ms"] == wm and wm_run and r["run_id"] > wm_run))]
                if not mine:
                    continue
                actions: list[dict] = []
                for r in mine:
                    state, acts = step(state, r)
                    actions += acts
                for a in actions:
                    if a["op"] == "flap_end":
                        await db.execute(update(MtrPathEvent).where(MtrPathEvent.id == a["id"])
                                         .values(ended_at=a["ended_at"]))
                        continue
                    if a["op"] == "change":  # the previous change on this path ends here
                        await db.execute(update(MtrPathEvent)
                                         .where(MtrPathEvent.series_id == sid, MtrPathEvent.kind == "change",
                                                MtrPathEvent.ended_at.is_(None))
                                         .values(ended_at=a["confirmed_at"]))
                    db.add(_event_row(sid, a))
                    await db.flush()
                    events += 1
                last = mine[-1]
                await db.execute(update(MtrSeries).where(MtrSeries.id == sid).values(
                    tracker_state=state, watermark_ms=last["ts_ms"], watermark_run_id=last["run_id"]))
        await db.commit()
    if events:
        logger.info("MTR tracker: %d event(s) in %d ms", events, int((time.monotonic() - t0) * 1000))


async def prune_path_events() -> None:
    """Daily: drop path events older than RETENTION_DAYS (plan §3.5 step 5)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(MtrPathEvent).where(MtrPathEvent.detected_at < cutoff))
        await db.commit()


def start_mtr_tracker() -> None:
    """Register the tracker (every minute) and the retention prune (daily) on the shared scheduler."""
    from app.services.alert_engine import scheduler
    scheduler.add_job(run_tracker, "interval", seconds=60, id="mtr_path_tracker", replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=30)
    scheduler.add_job(prune_path_events, "interval", hours=24, id="mtr_path_event_prune",
                      replace_existing=True, misfire_grace_time=3600)
    logger.info("MTR path tracker started (interval=60s)")
