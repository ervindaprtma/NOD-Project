"""R-12 "Path Quality (MTR)" report data (plans/2026-11-25_mtr-path-monitor-plan.md §5).

Curated MTR paths probed from the report's site(s): quality from OpenSearch aggregations
(opensearch.mtr.mtr_report, three queries per cluster), stability and the change log from
`mtr_path_events` (the phase-2 tracker). Charts are rendered in the report process pool.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, or_, select

from app.db.models import MtrPathEvent, MtrSeries
from app.db.session import AsyncSessionLocal
from app.opensearch import mtr as mtr_qb

logger = logging.getLogger(__name__)

_RUN_MS = 60_000  # one run per minute: an outage period lasts until one run after its last failure


def _path_text(tokens: Optional[list]) -> str:
    return " › ".join("target" if t == "T" else str(t) for t in tokens) if tokens else "—"


def _minutes(ms: int) -> str:
    m = max(1, round(ms / 60_000))
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def _probe(t: MtrSeries) -> str:
    proto = (t.protocol or "").upper()
    return f"{proto} {t.port}" if t.port and proto != "ICMP" else proto or "—"


def render_path_chart(points: list[dict], markers: list[int]) -> str:
    """E2E latency (left axis, ms) + loss (right axis, %) with a dashed line per confirmed
    path change. Top-level so the report process pool can pickle it."""
    import plotly.graph_objects as go
    from zoneinfo import ZoneInfo

    from app.services.report_generator import _fig_to_b64

    tz = ZoneInfo("Asia/Jakarta")
    xs = [datetime.fromtimestamp(p["ts"] / 1000, tz=tz) for p in points]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=xs, y=[p["avg_ms"] for p in points], mode="lines", name="Latency (ms)",
                             line=dict(width=1.5, color="#2563eb"), connectgaps=False))
    fig.add_trace(go.Scatter(x=xs, y=[p["loss_pct"] for p in points], mode="lines", name="Loss (%)",
                             line=dict(width=1.2, color="#dc2626"), yaxis="y2", connectgaps=False))
    for ms in markers:
        fig.add_vline(x=datetime.fromtimestamp(ms / 1000, tz=tz), line=dict(color="#d97706", width=1, dash="dash"))
    fig.update_layout(
        xaxis=dict(tickformat="%d-%m %H:%M"),
        yaxis=dict(title="ms", title_font=dict(size=10), rangemode="tozero"),
        yaxis2=dict(title="loss %", title_font=dict(size=10), overlaying="y", side="right",
                    rangemode="tozero", showgrid=False),
        margin=dict(l=10, r=10, t=10, b=50),
        font=dict(family="Arial, sans-serif"),
        hovermode=False,
        legend=dict(orientation="h", yanchor="top", y=-0.15, xanchor="center", x=0.5),
    )
    return _fig_to_b64(fig, width=1000, height=250)


async def build_mtr_report(site_list: list[str], gte_ms: int, lte_ms: int,
                           series_ids: Optional[list[str]] = None, charts: bool = True) -> dict[str, Any]:
    """report_data["mtr_path_quality"] for the given sites (and optional series ids)."""
    from app.services.report_generator import _run_chart, format_time_ms

    gte_dt = datetime.fromtimestamp(gte_ms / 1000, tz=timezone.utc)
    lte_dt = datetime.fromtimestamp(lte_ms / 1000, tz=timezone.utc)
    async with AsyncSessionLocal() as db:
        q = select(MtrSeries).where(MtrSeries.source_site.in_(site_list), MtrSeries.enabled == True)  # noqa: E712
        if series_ids:
            q = q.where(MtrSeries.id.in_(series_ids))
        series = list((await db.execute(q.order_by(MtrSeries.source_site, MtrSeries.label))).scalars().all())
        ids = [t.id for t in series]
        events = list((await db.execute(
            select(MtrPathEvent).where(
                MtrPathEvent.series_id.in_(ids),
                # changes confirmed in the range, flapping periods overlapping it
                and_(MtrPathEvent.kind == "change", MtrPathEvent.confirmed_at >= gte_dt,
                     MtrPathEvent.confirmed_at <= lte_dt)
                | and_(MtrPathEvent.kind == "flapping", MtrPathEvent.detected_at <= lte_dt,
                       or_(MtrPathEvent.ended_at.is_(None), MtrPathEvent.ended_at >= gte_dt)),
            ).order_by(MtrPathEvent.detected_at)
        )).scalars().all()) if ids else []
    if not series:
        return {"paths": [], "changes": [], "hotspots_target": [], "hotspots_middle": []}

    pairs: dict[str, list[tuple[str, str]]] = {}
    for t in series:
        pairs.setdefault(t.cluster, []).append((t.source_name, t.label))
    clusters = list(pairs)
    results = await asyncio.gather(*(mtr_qb.mtr_report(c, pairs[c], gte_ms, lte_ms) for c in clusters))
    by_cluster = dict(zip(clusters, results))

    now_ms = int(time.time() * 1000)
    ms = lambda d: int(d.timestamp() * 1000) if d else None  # noqa: E731
    name_of = {t.id: t.display_name or t.label for t in series}
    changes = [e for e in events if e.kind == "change"]
    flaps = [e for e in events if e.kind == "flapping"]

    paths: list[dict] = []
    for t in series:
        r = by_cluster.get(t.cluster, {})
        m = r.get("series", {}).get((t.source_name, t.label), {})
        out = r.get("outages", {}).get((t.source_name, t.label), {"periods": [], "isolated": 0})
        my_changes = [e for e in changes if e.series_id == t.id]
        my_flaps = [e for e in flaps if e.series_id == t.id]
        flap_ms = sum(min(ms(e.ended_at) or lte_ms, lte_ms) - max(ms(e.detected_at) or gte_ms, gte_ms)
                      for e in my_flaps)
        steered = (m.get("on_expected", 0) + m.get("on_other", 0)) if t.expect_isp else 0
        outages = [{
            "start": format_time_ms(p["start_ms"]), "end": format_time_ms(p["end_ms"] + _RUN_MS),
            "duration": _minutes(p["end_ms"] - p["start_ms"] + _RUN_MS), "runs": p["runs"],
            "break_point": ((f"hop {p['break_point']['hop']} ({p['break_point']['ip']}) · " if p["break_point"].get("hop") else "")
                            + p["break_point"]["cls"]) if p.get("break_point") else "—",
        } for p in out["periods"]]
        chart = None
        if charts and any(x.get("runs") for x in m.get("timeline", [])):
            try:
                chart = await _run_chart(render_path_chart, m["timeline"],
                                         [ms(e.confirmed_at) for e in my_changes])
            except Exception as exc:
                logger.warning("R-12 chart failed for %s: %s", t.label, exc)
        paths.append({
            "name": t.display_name or t.label, "source": t.source_name, "target": t.target_name or t.label,
            "probe": _probe(t), "group": t.group_name, "expect_isp": t.expect_isp,
            "samples": m.get("samples", 0), "reachability_pct": m.get("reachability_pct"),
            "avg_ms": m.get("avg_ms"), "p95_ms": m.get("p95_ms"), "loss_pct": m.get("loss_pct"),
            "variants": m.get("variants", 0),
            "changes": len(my_changes), "as_changes": sum(1 for e in my_changes if e.asn_changed),
            "uplink_changes": sum(1 for e in my_changes if e.isp_changed),
            "flap_periods": len(my_flaps), "flap_time": _minutes(flap_ms) if my_flaps else "—",
            "expected_pct": round(m.get("on_expected", 0) / steered * 100, 2) if steered else None,
            "other_runs": m.get("on_other", 0) if t.expect_isp else None,
            "egress_filtered": m.get("egress_filtered", 0),
            "uplinks": ", ".join(f"{k} ({n})" for k, n in m.get("uplinks", []) if k) or "—",
            "outages": outages, "isolated_failures": out["isolated"],
            "outage_time": _minutes(sum(p["end_ms"] - p["start_ms"] + _RUN_MS for p in out["periods"])) if outages else "—",
            "chart": chart,
        })

    # Change log, newest first; "lasted" = until the path's next confirmed change (or ongoing).
    change_rows = []
    for e in sorted(changes, key=lambda e: e.confirmed_at, reverse=True):
        nxt = next((x for x in changes if x.series_id == e.series_id and x.confirmed_at > e.confirmed_at), None)
        end = ms(nxt.confirmed_at) if nxt else None
        change_rows.append({
            "time": format_time_ms(ms(e.confirmed_at) or 0), "path": name_of.get(e.series_id, "—"),
            "from_path": _path_text(e.from_path), "to_path": _path_text(e.to_path),
            "diverge_hop": e.diverge_hop or "—",
            "as_change": f"{e.from_as_path or '—'} → {e.to_as_path or '—'}" if e.asn_changed else "—",
            "uplink_change": f"{e.from_isp or '—'} → {e.to_isp or '—'}" if e.isp_changed else "—",
            "lasted": _minutes(end - (ms(e.confirmed_at) or 0)) if end else
                      f"ongoing ({_minutes(min(now_ms, lte_ms) - (ms(e.confirmed_at) or 0))})",
        })

    hotspots = sorted((h for r in results for h in r.get("hotspots", [])), key=lambda h: h["samples"], reverse=True)
    reach = [p["reachability_pct"] for p in paths if p["reachability_pct"] is not None]
    return {
        "summary": {
            "paths": len(paths),
            "avg_reachability_pct": round(sum(reach) / len(reach), 2) if reach else None,
            "changes": len(changes),
            "outages": sum(len(p["outages"]) for p in paths),
            "flapping": sum(p["flap_periods"] for p in paths),
        },
        "paths": paths,
        "changes": change_rows,
        "hotspots_target": [h for h in hotspots if h["is_target"]][:10],
        "hotspots_middle": [h for h in hotspots if not h["is_target"]][:15],
    }
