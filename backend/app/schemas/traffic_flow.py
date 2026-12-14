"""
Traffic Flow schemas for the ElastiFlow-based traffic analytics module.
Uses elastiflow-flow-codex-2.5-rollover-* index field mappings.
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


# ── SITE CONFIGURATION ───────────────────────────────────────────

# Per-site source IP filter (flow.export.ip.addr) + endpoint routing
SITE_FLOW_CONFIG: dict[str, tuple[str, str]] = {
    "Site_FGT-DC": ("10.80.150.1", "telegraf"),
    "Site_FGT-DRC": ("10.90.150.1", "appid"),
    "Site_FGT_Office": ("10.10.10.10", "appid"),
}

# ── WIDGET ITEMS ─────────────────────────────────────────────────


class ByteSplit(BaseModel):
    """True total/upload/download bytes of one Top-N item. The summary `metric` param only
    re-ranks the list; the page shows whichever of the three its View selects."""
    total_bytes: int
    upload_bytes: int = 0
    download_bytes: int = 0


class TopAppItem(ByteSplit):
    app_name: str
    speed_mbps: float
    percentage: float


class AppCategoryItem(ByteSplit):
    category_name: str
    count: int


class TopASOrgItem(ByteSplit):
    org_name: str


class TopASCountryItem(ByteSplit):
    country: str
    flag_code: str = ""


class TopClientItem(ByteSplit):
    ip: str


class TopServerItem(ByteSplit):
    ip: str
    hostname: str = ""


class ProtocolDistItem(ByteSplit):
    protocol: str
    percentage: float


class EgressBreakdownItem(ByteSplit):
    interface: str


class TopSrcASOrgItem(ByteSplit):
    org_name: str


# AppID enrichment (parser v4.7.4+) — Internet path only.
class TopVendorItem(ByteSplit):
    vendor: str


class TopTechItem(ByteSplit):
    tech: str


class TopRiskItem(ByteSplit):
    risk: str


# ── SUMMARY RESPONSE ────────────────────────────────────────────


class TrafficSummaryResponse(BaseModel):
    total_bytes: int = 0
    total_upload: int = 0
    total_download: int = 0
    total_sessions: int = 0
    top_apps: list[TopAppItem]
    app_categories: list[AppCategoryItem]
    top_dst_as_org: list[TopASOrgItem]
    top_dst_as_country: list[TopASCountryItem]
    top_clients: list[TopClientItem]
    top_servers: list[TopServerItem]
    top_src_as_org: list[TopSrcASOrgItem] = []
    protocol_dist: list[ProtocolDistItem]
    egress_breakdown: list[EgressBreakdownItem]
    ingress_breakdown: list[EgressBreakdownItem]
    # AppID enrichment — default [] so non-internet paths and the error-fallback stay valid.
    top_vendor: list[TopVendorItem] = []
    top_tech: list[TopTechItem] = []
    top_risk: list[TopRiskItem] = []


# ── CHART RESPONSE ───────────────────────────────────────────────


class TrafficChartResponse(BaseModel):
    chart_data: list[dict]  # [{timestamp, timestampMs, app1: bytes, app2: bytes, ...}]
    app_names: list[str]
    bucket_seconds: int = 60  # actual bucket width used; frontend divides bytes by this for Mbps
    global_speed_by_app: dict[str, float] = {}


# ── TABLE RESPONSE ───────────────────────────────────────────────


class FlowTableRecord(BaseModel):
    client_ip: str
    server_ip: str
    app_name: str = "Unknown"
    bytes: int = 0
    upload_bytes: int = 0
    download_bytes: int = 0
    packets: int = 0
    sessions: int = 0


class TrafficTableResponse(BaseModel):
    records: list[FlowTableRecord]
    after_key: Optional[dict] = None


# ── RAW FLOW RECORD ─────────────────────────────────────────────


class RawFlowRecord(BaseModel):
    doc_id: str = ""  # OpenSearch _id — opens the row detail (GET /traffic/raw/doc/{doc_id})
    timestamp: str  # ISO 8601
    client_ip: str
    server_ip: str
    app_id: Optional[int] = None  # FortiGate App ID (flow.application.id); None for unclassified flows
    application: str
    category: str
    protocol: str
    dst_port: int
    total_bytes: int
    bytes_human: Optional[str] = None
    packets: int
    ingress_interface: str
    egress_interface: str
    classification: str = "unresolved"  # dpi_verified | port_inferred | port_suspicious | unresolved
    path: str  # traffic path: internet, inbound-vip, inter-site, intra-lan
    correlation_id: Optional[str] = None
    correlation_direction: Optional[str] = None
    # AppID enrichment (parser v4.7.4+) — default "" so pre-upgrade docs stay valid.
    risk: str = ""
    vendor: str = ""
    tech: str = ""       # multi-valued in source; comma-joined
    url: str = ""        # FortiGuard app-control URL; rendered as a "check via link" anchor
    behavior: list[str] = []  # multi-valued; rendered as tags (absent when app has no behavior)


# A flow field's value: scalar, or a list for multi-valued fields (tags, tech, behavior).
RawFieldValue = str | int | float | bool | None | list[str | int | float | bool | None]


class RawFlowDocument(BaseModel):
    """Raw Data row detail: one flow document, flattened to dotted field paths.
    Only the explicit RAW_DOC_FIELDS allow-list (opensearch/traffic_flow.py) is returned."""
    index: str
    id: str
    fields: dict[str, RawFieldValue]


# ── SANKEY RESPONSE ──────────────────────────────────────────────


class SankeyNode(BaseModel):
    id: int
    label: str
    level: int


class SankeyLink(BaseModel):
    source: int
    target: int
    value: int


class SankeyResponse(BaseModel):
    nodes: list[SankeyNode]
    links: list[SankeyLink]