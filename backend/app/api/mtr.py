"""MTR Monitor API (plans/2026-11-25_mtr-path-monitor-plan.md, phase 1).

Curated MTR paths: an admin picks a (probe, targets.json label) that `mtr-network-*` already
reports; nothing is auto-listed (plan §1.1a). Reads are viewer+; add / edit / delete and the
discover picker are admin+. Never returns raw OpenSearch _source — every row is mapped to the
schemas below (AGENTS.md).

DB reads use a short-lived session closed BEFORE the OpenSearch query, so a stalled cluster
(DC unreachable) can't pin pooled connections (same as Ping Monitor).
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._safe import build_meta, safe_query
from app.api.auth import get_current_user, require_role
from app.core.config import get_settings
from app.db.models import MtrPathEvent, MtrSeries, User
from app.db.session import AsyncSessionLocal, get_db
from app.opensearch import mtr as mtr_qb
from app.opensearch.query import track_degradation
from app.services.mtr_path_tracker import same_route
from app.schemas.common import APIResponse

router = APIRouter(prefix="/api/v1/mtr", tags=["MTR Monitor"])

Cluster = Literal["dc", "drc"]

_MAX_RANGE_MS = 60 * 86_400_000  # mtr-network-* is kept 60 days by the collector's ISM (plan §9 #9)
_HASH = r"^[0-9a-f]{6,64}$"     # run.path_hash
_RECENT_CHANGE_MS = 15 * 60_000  # "path changed" status: a change confirmed in the last 15 min (§1.2)


# ── Schemas ──────────────────────────────────────────────────────


class MtrQuality(BaseModel):
    avg_ms: Optional[float] = None
    worst_ms: Optional[float] = None
    jitter_ms: Optional[float] = None
    loss_pct: Optional[float] = None
    reachability_pct: Optional[float] = None
    samples: int = 0


class MtrRun(BaseModel):
    run_id: str
    ts: str
    target_ip: Optional[str] = None
    reached: Optional[bool] = None
    loss_pct: Optional[float] = None
    avg_ms: Optional[float] = None
    best_ms: Optional[float] = None
    worst_ms: Optional[float] = None
    jitter_ms: Optional[float] = None
    hop_count: Optional[int] = None
    silent_hops: Optional[int] = None
    path_hash: Optional[str] = None
    path: list[str] = []
    as_path: Optional[str] = None
    isp: Optional[str] = None
    isp_match: Optional[bool] = None


class MtrHop(BaseModel):
    number: int
    ip: Optional[str] = None
    hostname: Optional[str] = None
    asn: Optional[str] = None
    as_org: Optional[str] = None
    responded: bool
    is_last: bool
    net_type: Optional[str] = None
    net_name: Optional[str] = None
    net_cidr: Optional[str] = None
    city: Optional[str] = None
    country_iso: Optional[str] = None
    loss_pct: Optional[float] = None
    last_ms: Optional[float] = None
    avg_ms: Optional[float] = None
    best_ms: Optional[float] = None
    worst_ms: Optional[float] = None
    stddev_ms: Optional[float] = None
    state: str  # ok | silent | filtered | loss_start | loss | target | break | after_break


class MtrBreakPoint(BaseModel):
    hop: Optional[int] = None
    ip: Optional[str] = None
    cls: str  # Source side | Site <name> | Private (unlisted) | ISP <name> | Transit


class MtrAnalysis(BaseModel):
    hops: list[MtrHop]
    break_point: Optional[MtrBreakPoint] = None
    egress_filtered: bool = False


class MtrSeriesRead(BaseModel):
    id: str
    cluster: str
    source_name: str
    source_site: str
    label: str
    display_name: str            # resolved: admin name → label
    custom_name: Optional[str]   # the admin-set value (for the edit form)
    group_name: Optional[str]
    target_name: str
    protocol: str
    port: Optional[int] = None
    tos: Optional[int] = None
    source_ip: Optional[str] = None
    expect_isp: Optional[str] = None
    expected_down: bool
    enabled: bool
    status: str  # up | path_changed | degraded | unreachable | expected_down | disabled | no_data
    failover_isp: Optional[str] = None   # set when the last K runs left via another ISP
    flapping: bool = False               # ≥ 3 path switches in the last 30 min (tracker)
    changes_24h: int = 0                 # confirmed path changes in the last 24 h
    as_changes_24h: int = 0              # … of which the AS path changed
    last_change_ms: Optional[int] = None
    quality: MtrQuality
    latest: Optional[MtrRun] = None
    analysis: Optional[MtrAnalysis] = None


class MtrSeriesList(BaseModel):
    window_ms: int
    failover_runs: int
    warn_loss_pct: float
    warn_latency_ms: float
    series: list[MtrSeriesRead]


class DiscoveredSeries(BaseModel):
    cluster: str
    source_name: str
    source_site: Optional[str] = None
    label: str
    target_name: Optional[str] = None
    group: Optional[str] = None
    expect_isp: Optional[str] = None
    protocol: Optional[str] = None
    port: Optional[int] = None
    tos: Optional[int] = None
    source_ip: Optional[str] = None
    last_seen: Optional[str] = None


class MtrPoint(MtrQuality):
    ts_ms: int


class MtrVariant(BaseModel):
    path_hash: str
    runs: int
    share_pct: float
    first_seen_ms: int
    last_seen_ms: int
    avg_ms: Optional[float] = None
    loss_pct: Optional[float] = None
    path: Optional[str] = None
    as_path: Optional[str] = None
    hop_count: Optional[int] = None
    isp: Optional[str] = None
    same_route: bool = False   # tracker: same as the current route (differs only by ECMP / target IP)


class MtrHopPoint(BaseModel):
    ts_ms: int
    avg_ms: Optional[float] = None


class MtrHopSeries(BaseModel):
    hop: int
    points: list[MtrHopPoint]


class MtrEvent(BaseModel):
    id: str
    kind: str                       # change | flapping
    level: str
    detected_at: str
    confirmed_at: Optional[str] = None
    ended_at: Optional[str] = None
    first_run_id: Optional[str] = None
    confirm_run_id: Optional[str] = None
    from_path: Optional[list] = None
    to_path: Optional[list] = None
    diverge_hop: Optional[int] = None
    changed_hops: Optional[list] = None
    from_as_path: Optional[str] = None
    to_as_path: Optional[str] = None
    asn_changed: bool = False
    from_isp: Optional[str] = None
    to_isp: Optional[str] = None
    isp_changed: bool = False
    switches: Optional[int] = None


class MtrEventsPage(BaseModel):
    total: int
    events: list[MtrEvent]


class MtrDetail(BaseModel):
    gte_ms: int
    lte_ms: int
    bucket_seconds: int
    stats: MtrQuality
    points: list[MtrPoint]
    variants: list[MtrVariant]
    hop_series: list[MtrHopSeries]
    latest: Optional[MtrRun] = None
    analysis: Optional[MtrAnalysis] = None
    events: list[MtrEvent] = []       # changes / flapping overlapping the range (chart markers)


class MtrRunsPage(BaseModel):
    runs: list[MtrRun]
    next: Optional[list] = None   # search_after cursor for the next page


class MtrSeriesCreate(BaseModel):
    cluster: Cluster
    source_name: str = Field(..., min_length=1, max_length=128)
    source_site: str = Field(..., min_length=1, max_length=64)
    label: str = Field(..., min_length=1, max_length=255)
    target_name: str = Field(..., min_length=1, max_length=253)
    protocol: str = Field(..., min_length=1, max_length=8)
    port: Optional[int] = None
    tos: Optional[int] = None
    source_ip: Optional[str] = Field(default=None, max_length=45)
    expect_isp: Optional[str] = Field(default=None, max_length=64)
    display_name: Optional[str] = Field(default=None, max_length=255)
    group_name: Optional[str] = Field(default=None, max_length=64)
    expected_down: bool = False


class MtrSeriesUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=255)
    group_name: Optional[str] = Field(default=None, max_length=64)
    expected_down: Optional[bool] = None
    enabled: Optional[bool] = None


# ── Helpers ──────────────────────────────────────────────────────


def _clean(v: Optional[str]) -> Optional[str]:
    return (v or "").strip() or None


def _event(e: MtrPathEvent) -> MtrEvent:
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return MtrEvent(
        id=e.id, kind=e.kind, level=e.level, detected_at=iso(e.detected_at) or "",
        confirmed_at=iso(e.confirmed_at), ended_at=iso(e.ended_at),
        first_run_id=e.first_run_id, confirm_run_id=e.confirm_run_id,
        from_path=e.from_path, to_path=e.to_path, diverge_hop=e.diverge_hop, changed_hops=e.changed_hops,
        from_as_path=e.from_as_path, to_as_path=e.to_as_path, asn_changed=e.asn_changed,
        from_isp=e.from_isp, to_isp=e.to_isp, isp_changed=e.isp_changed, switches=e.switches,
    )


async def _change_summary() -> dict[str, tuple[int, int, Optional[int]]]:
    """series_id → (changes 24 h, AS-path changes 24 h, last confirmed change epoch ms)."""
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(MtrPathEvent.series_id, func.count(), func.count().filter(MtrPathEvent.asn_changed.is_(True)),
                   func.max(MtrPathEvent.confirmed_at))
            .where(MtrPathEvent.kind == "change", MtrPathEvent.confirmed_at >= since)
            .group_by(MtrPathEvent.series_id))).all()
    return {sid: (n, n_as, int(last.timestamp() * 1000) if last else None) for sid, n, n_as, last in rows}


def _to_read(t: MtrSeries, m: Optional[dict], changes: Optional[tuple[int, int, Optional[int]]] = None
             ) -> MtrSeriesRead:
    s = get_settings()
    m = m or {}
    n, n_as, last_change = changes or (0, 0, None)
    status_ = mtr_qb.derive_status(t.enabled, t.expected_down, m, s.PING_WARN_LOSS_PCT, s.PING_WARN_LATENCY_MS)
    if status_ == "up" and last_change and time.time() * 1000 - last_change < _RECENT_CHANGE_MS:
        status_ = "path_changed"
    return MtrSeriesRead(
        id=t.id, cluster=t.cluster, source_name=t.source_name, source_site=t.source_site,
        label=t.label, display_name=t.display_name or t.label, custom_name=t.display_name,
        group_name=t.group_name, target_name=t.target_name, protocol=t.protocol, port=t.port,
        tos=t.tos, source_ip=t.source_ip, expect_isp=t.expect_isp,
        expected_down=t.expected_down, enabled=t.enabled,
        status=status_,
        failover_isp=m.get("failover_isp"),
        flapping=bool(t.enabled and (t.tracker_state or {}).get("flap")),
        changes_24h=n, as_changes_24h=n_as, last_change_ms=last_change,
        quality=MtrQuality(**{k: m[k] for k in MtrQuality.model_fields if k in m}),
        latest=MtrRun(**m["latest"]) if m.get("latest") else None,
        analysis=MtrAnalysis(**m["analysis"]) if m.get("analysis") else None,
    )


async def _all_series() -> list[MtrSeries]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(select(MtrSeries).order_by(MtrSeries.source_site, MtrSeries.label))
        return list(rows.scalars().all())


async def _get_series(db: AsyncSession, series_id: str) -> MtrSeries:
    row = (await db.execute(select(MtrSeries).where(MtrSeries.id == series_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MTR path not found")
    return row


async def _identity(series_id: str) -> tuple[str, str, str]:
    async with AsyncSessionLocal() as db:
        t = await _get_series(db, series_id)
        return t.cluster, t.source_name, t.label


def _range(gte_ms: Optional[int], lte_ms: Optional[int]) -> tuple[int, int]:
    now = int(time.time() * 1000)
    if gte_ms is None or lte_ms is None or lte_ms <= gte_ms:
        gte_ms, lte_ms = now - 3_600_000, now
    return max(gte_ms, lte_ms - _MAX_RANGE_MS), lte_ms


# ── Routes ───────────────────────────────────────────────────────


@router.get("/series", response_model=APIResponse[MtrSeriesList])
async def list_series(current_user=Depends(get_current_user)):
    """Curated paths joined with their last-5-minutes quality and latest run."""
    t0 = time.monotonic()
    degraded = track_degradation()
    series = await _all_series()
    pairs: dict[str, list[tuple[str, str]]] = {}
    for t in series:
        if t.enabled:
            pairs.setdefault(t.cluster, []).append((t.source_name, t.label))
    gte, lte = mtr_qb.live_window()
    live, err = await safe_query(mtr_qb.mtr_live, "mtr_live", pairs_by_cluster=pairs, gte_ms=gte, lte_ms=lte)
    meta = build_meta(int((time.monotonic() - t0) * 1000), degraded, err)
    live = live or {}
    changes = await _change_summary()
    s = get_settings()
    return APIResponse.ok(data=MtrSeriesList(
        window_ms=mtr_qb.LIVE_WINDOW_MS, failover_runs=mtr_qb.FAILOVER_K,
        warn_loss_pct=s.PING_WARN_LOSS_PCT, warn_latency_ms=s.PING_WARN_LATENCY_MS,
        series=[_to_read(t, live.get((t.cluster, t.source_name, t.label)), changes.get(t.id)) for t in series],
    ), meta=meta)


@router.get("/series/{series_id}/detail", response_model=APIResponse[MtrDetail])
async def series_detail(
    series_id: str,
    gte_ms: Optional[int] = Query(None),
    lte_ms: Optional[int] = Query(None),
    path_hash: Optional[str] = Query(None, pattern=_HASH, description="limit tiles / charts / latest run to one variant"),
    current_user=Depends(get_current_user),
):
    """Detail tiles, charts, path variants and the latest run in range. Defaults to 1 hour."""
    t0 = time.monotonic()
    degraded = track_degradation()
    async with AsyncSessionLocal() as db:
        t = await _get_series(db, series_id)
        cluster, source, label, tracker = t.cluster, t.source_name, t.label, t.tracker_state
    gte_ms, lte_ms = _range(gte_ms, lte_ms)
    data, err = await safe_query(mtr_qb.mtr_detail, "mtr_detail", cluster=cluster, source_name=source,
                                 label=label, gte_ms=gte_ms, lte_ms=lte_ms, path_hash=path_hash)
    meta = build_meta(int((time.monotonic() - t0) * 1000), degraded, err)
    data = data or {"bucket_seconds": mtr_qb.bucket_seconds(gte_ms, lte_ms), "stats": {}, "points": [],
                    "variants": [], "hop_series": [], "latest": None, "analysis": None}
    for v in data["variants"]:
        v["same_route"] = same_route(tracker, v.get("path"))
    g, l_ = datetime.fromtimestamp(gte_ms / 1000, timezone.utc), datetime.fromtimestamp(lte_ms / 1000, timezone.utc)
    async with AsyncSessionLocal() as db:
        events = (await db.execute(
            select(MtrPathEvent).where(MtrPathEvent.series_id == series_id, MtrPathEvent.detected_at <= l_,
                                       (MtrPathEvent.ended_at.is_(None)) | (MtrPathEvent.ended_at >= g))
            .order_by(MtrPathEvent.detected_at).limit(200))).scalars().all()
    return APIResponse.ok(data=MtrDetail(gte_ms=gte_ms, lte_ms=lte_ms, events=[_event(e) for e in events], **data),
                          meta=meta)


@router.get("/series/{series_id}/events", response_model=APIResponse[MtrEventsPage])
async def series_events(
    series_id: str,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user=Depends(get_current_user),
):
    """Path change log (plan §2.2): confirmed changes and flapping periods, newest first."""
    async with AsyncSessionLocal() as db:
        await _get_series(db, series_id)
        cond = MtrPathEvent.series_id == series_id
        total = (await db.execute(select(func.count()).select_from(MtrPathEvent).where(cond))).scalar_one()
        rows = (await db.execute(select(MtrPathEvent).where(cond).order_by(MtrPathEvent.detected_at.desc())
                                 .limit(limit).offset(offset))).scalars().all()
    return APIResponse.ok(data=MtrEventsPage(total=total, events=[_event(e) for e in rows]))


@router.get("/series/{series_id}/runs", response_model=APIResponse[MtrRunsPage])
async def series_runs(
    series_id: str,
    gte_ms: Optional[int] = Query(None),
    lte_ms: Optional[int] = Query(None),
    after_ts: Optional[int] = Query(None, description="search_after cursor: sort value 1"),
    after_id: Optional[str] = Query(None, description="search_after cursor: sort value 2"),
    path_hash: Optional[str] = Query(None, pattern=_HASH, description="only runs of one path variant"),
    current_user=Depends(get_current_user),
):
    """Run history, newest first, 50 per page (search_after, plan §2.1)."""
    t0 = time.monotonic()
    degraded = track_degradation()
    cluster, source, label = await _identity(series_id)
    gte_ms, lte_ms = _range(gte_ms, lte_ms)
    cursor = [after_ts, after_id] if after_ts is not None and after_id is not None else None
    data, err = await safe_query(mtr_qb.mtr_runs, "mtr_runs", cluster=cluster, source_name=source,
                                 label=label, gte_ms=gte_ms, lte_ms=lte_ms, search_after=cursor,
                                 path_hash=path_hash)
    meta = build_meta(int((time.monotonic() - t0) * 1000), degraded, err)
    data = data or {"runs": [], "next": None}
    return APIResponse.ok(data=MtrRunsPage(runs=[MtrRun(**r) for r in data["runs"]], next=data["next"]),
                          meta=meta)


@router.get("/series/{series_id}/runs/{run_id}/hops", response_model=APIResponse[MtrAnalysis])
async def run_hops(
    series_id: str,
    run_id: str,
    ts_ms: int = Query(..., description="the run's @timestamp in epoch ms (bounds the query)"),
    current_user=Depends(get_current_user),
):
    """Hop table of one run with the reading rules applied (plan §1.4, §2.1 row expand)."""
    t0 = time.monotonic()
    degraded = track_degradation()
    cluster, _source, _label = await _identity(series_id)
    data, err = await safe_query(mtr_qb.mtr_run_hops, "mtr_run_hops", cluster=cluster, run_id=run_id, ts_ms=ts_ms)
    meta = build_meta(int((time.monotonic() - t0) * 1000), degraded, err)
    return APIResponse.ok(data=MtrAnalysis(**(data or {"hops": []})), meta=meta)


@router.get("/discover", response_model=APIResponse[list[DiscoveredSeries]],
            dependencies=[Depends(require_role("admin"))])
async def discover():
    """Paths mtr-network-* reports (last 15 min) that are NOT curated yet."""
    t0 = time.monotonic()
    degraded = track_degradation()
    curated = {(t.source_name, t.label) for t in await _all_series()}
    gte, lte = mtr_qb.discover_window()
    found, err = await safe_query(mtr_qb.discover_series, "discover_mtr_series", gte_ms=gte, lte_ms=lte)
    meta = build_meta(int((time.monotonic() - t0) * 1000), degraded, err)
    rows = [DiscoveredSeries(**d) for d in (found or [])
            if d.get("source_name") and d.get("label") and (d["source_name"], d["label"]) not in curated]
    rows.sort(key=lambda d: (d.source_site or "", d.label))
    return APIResponse.ok(data=rows, meta=meta)


@router.post("/series", response_model=APIResponse[MtrSeriesRead], status_code=status.HTTP_201_CREATED)
async def create_series(
    body: MtrSeriesCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
):
    row = MtrSeries(
        cluster=body.cluster, source_name=body.source_name.strip(), source_site=body.source_site.strip(),
        label=body.label.strip(), target_name=body.target_name.strip(), protocol=body.protocol.strip(),
        port=body.port, tos=body.tos, source_ip=_clean(body.source_ip), expect_isp=_clean(body.expect_isp),
        display_name=_clean(body.display_name), group_name=_clean(body.group_name),
        expected_down=body.expected_down, created_by=current_user.id,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f'"{body.label}" from {body.source_name} is already monitored')
    await db.refresh(row)
    return APIResponse.ok(data=_to_read(row, None))


@router.patch("/series/{series_id}", response_model=APIResponse[MtrSeriesRead],
              dependencies=[Depends(require_role("admin"))])
async def update_series(series_id: str, body: MtrSeriesUpdate, db: AsyncSession = Depends(get_db)):
    """Edit display metadata. (source_name, label) is the identity and stays fixed."""
    row = await _get_series(db, series_id)
    if body.display_name is not None:
        row.display_name = _clean(body.display_name)
    if body.group_name is not None:
        row.group_name = _clean(body.group_name)
    if body.expected_down is not None:
        row.expected_down = body.expected_down
    if body.enabled is not None:
        row.enabled = body.enabled
    await db.flush()
    await db.refresh(row)
    return APIResponse.ok(data=_to_read(row, None))


@router.delete("/series/{series_id}", response_model=APIResponse[dict],
               dependencies=[Depends(require_role("admin"))])
async def delete_series(series_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_series(db, series_id)
    await db.delete(row)
    return APIResponse.ok(data={"id": series_id})
