"""
Raw Data Table API (FR-05).
Implements server-side paginated, filterable raw flow records.
Q-08: Uses search_after for pagination; from+size capped at 10,000.
"""
from __future__ import annotations

import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from app.api.auth import require_role
from app.api._safe import build_meta
from app.opensearch import traffic_flow as tf_qb
from app.opensearch.query import track_degradation
from app.schemas.common import APIResponse
from app.schemas.traffic_flow import RawFlowDocument, RawFlowRecord

router = APIRouter(prefix="/api/v1/traffic", tags=["Raw Data"])


def _fmt(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    elif n < 1024**2:
        return f"{n / 1024:.1f} KB"
    elif n < 1024**3:
        return f"{n / 1024**2:.2f} MB"
    else:
        return f"{n / 1024**3:.2f} GB"


@router.get("/raw", response_model=APIResponse[list[RawFlowRecord]])
async def get_raw_flows(
    request: Request,
    gte_ms: int = Query(..., description="Start timestamp (epoch ms)"),
    lte_ms: int = Query(..., description="End timestamp (epoch ms)"),
    page_size: int = Query(default=25, ge=1, le=500, description="Rows per page (max 500)"),
    search_after_timestamp: Optional[int] = Query(default=None, description="search_after: @timestamp value"),
    search_after_id: Optional[str] = Query(default=None, description="search_after: _id tiebreaker"),
    sort_by: Optional[str] = Query(default="@timestamp", description="Sort column"),
    sort_dir: str = Query(default="desc", pattern=r"^(asc|desc)$"),
    client_ip: Optional[str] = Query(default=None),
    server_ip: Optional[str] = Query(default=None),
    application: Optional[str] = Query(default=None, description="Comma-separated application names"),
    category: Optional[str] = Query(default=None, description="Comma-separated categories"),
    risk: Optional[str] = Query(default=None, description="Comma-separated risks"),
    vendor: Optional[str] = Query(default=None, description="Comma-separated vendors"),
    tech: Optional[str] = Query(default=None, description="Comma-separated technologies"),
    behavior: Optional[str] = Query(default=None, description="Comma-separated behaviors"),
    protocol: Optional[str] = Query(default=None, description="Comma-separated protocols"),
    dst_port: Optional[str] = Query(default=None, description="Destination port(s) — single value or comma-separated list (e.g. 80,443,8080)"),
    ingress_interface: str = Query(default=None),
    egress_interface: str = Query(default=None),
    correlation_id: Optional[str] = Query(default=None, description="Comma-separated correlation IDs"),
    site_name: str = Query(default="Site_FGT-DC", description="Site: Site_FGT-DC, Site_FGT-DRC, Site_FGT_Office"),
    path_filter: str = Query(default="internet", description="Traffic path: internet, inbound-vip, inter-site, or intra-lan"),
    direction: Optional[str] = Query(default=None, description="Direction: 'upload' or 'download' (only for internet path)"),
    current_user=Depends(require_role("operator")),
):
    """
    FR-05: Server-side paginated raw flow records.
    Q-04: Uses search_after, not scroll.
    Q-03: _source includes only table columns.
    Q-08: Page size capped at 500.
    """
    t0 = time.monotonic()
    degraded = track_degradation()

    # Build filters dict — accept comma-separated values for all text fields
    filters: dict = {}
    if client_ip:
        vals = [v.strip() for v in client_ip.split(",") if v.strip()]
        if vals:
            filters["client_ip"] = vals
    if server_ip:
        vals = [v.strip() for v in server_ip.split(",") if v.strip()]
        if vals:
            filters["server_ip"] = vals
    if application:
        filters["application"] = [a.strip() for a in application.split(",") if a.strip()]
    if category:
        filters["category"] = [c.strip() for c in category.split(",") if c.strip()]
    if risk:
        filters["risk"] = [r.strip() for r in risk.split(",") if r.strip()]
    if vendor:
        filters["vendor"] = [v.strip() for v in vendor.split(",") if v.strip()]
    if tech:
        filters["tech"] = [t.strip() for t in tech.split(",") if t.strip()]
    if behavior:
        filters["behavior"] = [b.strip() for b in behavior.split(",") if b.strip()]
    if protocol:
        filters["protocol"] = [p.strip() for p in protocol.split(",") if p.strip()]
    if dst_port is not None:
        # Accept comma-separated ports, but keep as ints for OpenSearch term query
        ports = [int(p.strip()) for p in str(dst_port).split(",") if p.strip()]
        if ports:
            filters["dst_port"] = ports
    if ingress_interface:
        filters["ingress_interface"] = [z.strip() for z in ingress_interface.split(",") if z.strip()]
    if egress_interface:
        filters["egress_interface"] = [l.strip() for l in egress_interface.split(",") if l.strip()]
    if correlation_id:
        filters["correlation_id"] = [c.strip() for c in correlation_id.split(",") if c.strip()]

    # Exclude twins: same comma parsing, stored under <field>_not keys → raw_flows routes them
    # to must_not (drop rows matching any). Absent params leave the query byte-identical to before.
    for key in ("client_ip", "server_ip", "application", "category", "protocol",
                "ingress_interface", "egress_interface", "correlation_id",
                "risk", "vendor", "tech", "behavior"):
        raw = request.query_params.get(key + "_not")
        if raw:
            vals = [v.strip() for v in raw.split(",") if v.strip()]
            if vals:
                filters[key + "_not"] = vals
    raw_ports = request.query_params.get("dst_port_not")
    if raw_ports:
        ports = [int(p.strip()) for p in raw_ports.split(",") if p.strip().isdigit()]
        if ports:
            filters["dst_port_not"] = ports

    # Build search_after array
    sa = None
    if search_after_timestamp is not None and search_after_id is not None:
        sa = [search_after_timestamp, search_after_id]

    result = await tf_qb.raw_flows(
        gte_ms=gte_ms,
        lte_ms=lte_ms,
        page_size=page_size,
        search_after=sa,
        sort_by=sort_by,
        sort_dir=sort_dir,
        filters=filters,
        site_name=site_name,
        path_filter=path_filter,
        direction=direction or "",
    )

    elapsed = int((time.monotonic() - t0) * 1000)

    records = [
        RawFlowRecord(
            doc_id=r.get("doc_id", ""),
            timestamp=r["timestamp"],
            client_ip=r["client_ip"],
            server_ip=r["server_ip"],
            app_id=r.get("app_id"),
            application=r["application"],
            category=r["category"],
            protocol=r["protocol"],
            dst_port=r["dst_port"],
            total_bytes=r["total_bytes"],
            bytes_human=_fmt(r["total_bytes"]),
            packets=r["packets"],
            ingress_interface=r["ingress_interface"],
            egress_interface=r["egress_interface"],
            path=r.get("path", path_filter),
            correlation_id=r.get("correlation_id"),
            correlation_direction=r.get("correlation_direction"),
            classification=r.get("classification", ""),
            risk=r.get("risk", ""),
            vendor=r.get("vendor", ""),
            tech=r.get("tech", ""),
            url=r.get("url", ""),
            behavior=r.get("behavior", []),
        )
        for r in result["records"]
    ]

    return APIResponse.ok(
        data=records,
        meta=build_meta(
            elapsed,
            degraded,
            result.get("error"),
            total=result["total_hits"],
            total_sessions=result.get("total_sessions"),
            page_size=page_size,
            search_after=result.get("search_after"),  # cursor for next page
        ),
    )

@router.get("/raw/doc/{doc_id}", response_model=APIResponse[RawFlowDocument])
async def get_raw_flow_document(
    doc_id: str = Path(..., min_length=1, max_length=128, description="OpenSearch _id of the row"),
    ts_ms: int = Query(..., description="The row's @timestamp (epoch ms) — bounds the lookup"),
    site_name: str = Query(default="Site_FGT-DC", description="Site: Site_FGT-DC, Site_FGT-DRC, Site_FGT_Office"),
    current_user=Depends(require_role("operator")),
):
    """Raw Data row detail: every field of one flow document (Discover-style), limited to the
    explicit RAW_DOC_FIELDS allow-list (Q-03) and mapped to RawFlowDocument."""
    t0 = time.monotonic()
    degraded = track_degradation()
    doc = await tf_qb.raw_flow_document(doc_id=doc_id, ts_ms=ts_ms, site_name=site_name)
    if doc is None:
        raise HTTPException(status_code=404, detail="Flow document not found")
    elapsed = int((time.monotonic() - t0) * 1000)
    return APIResponse.ok(data=RawFlowDocument(**doc), meta=build_meta(elapsed, degraded))
