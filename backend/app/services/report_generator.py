"""
Full-stack report generator for NOD (Network Observability Dashboard).
Integrates with FastAPI background tasks.

Pipeline:
  FastAPI route → job queue → generate_report() → build_report_context()
    → Plotly charts → Jinja2 template → WeasyPrint PDF / HTML

Multi-site logic:
  Sites ordered DC → DRC → Office. When multiple sites selected,
  each site gets a full page (page break between) with its own data.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import logging
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from weasyprint import HTML
from jinja2 import Environment, FileSystemLoader

from app.core.config import get_settings

# ── Module level ──────────────────────────────────────────────────────────
logger = logging.getLogger(__name__)
chart_executor = ProcessPoolExecutor(max_workers=2)
settings = get_settings()

TEMPLATE_DIR = Path("reports/templates")
REPORT_DIR = Path("reports/output")
REPORT_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SITES = ["Site_FGT-DC", "Site_FGT-DRC", "Site_FGT_Office"]

CHART_COLORS = [
    "#2563eb", "#7c3aed", "#f59e0b", "#10b981", "#ef4444",
    "#06b6d4", "#f97316", "#8b5cf6", "#14b8a6", "#e11d48",
]

# ── Site ordering & labels ────────────────────────────────────────────────
SITE_ORDER = {
    "Site_FGT-DC": 0,
    "Site_FGT-DRC": 1,
    "Site_FGT_Office": 2,
}

SITE_LABELS = {
    "Site_FGT-DC": "DC",
    "Site_FGT-DRC": "DRC",
    "Site_FGT_Office": "Office",
}

# Reverse mapping: IP address → site name (matches traffic_flow.SITE_SOURCE_IPS)
IP_TO_SITE: dict[str, str] = {
    "10.80.150.1": "Site_FGT-DC",
    "10.90.150.1": "Site_FGT-DRC",
    "10.10.10.10": "Site_FGT_Office",
}

# Reverse mapping: site name → IP address (for display in reports)
SITE_TO_IP: dict[str, str] = {v: k for k, v in IP_TO_SITE.items()}

# ── Section mapping: frontend sub-section IDs → backend section keys ─────────
FRONTEND_TO_BACKEND_SECTION = {
    "R-01": {
        "top_apps": "traffic_overview",
        "throughput": "traffic_overview",
        "top_as": "traffic_overview",
        "top_countries": "traffic_overview",
        "protocol_dist": "traffic_overview",
        "per_site": "traffic_overview",
    },
    "R-02": {
        "device_status": "resource_usage",
        "cpu_timeline": "resource_usage",
        "memory_timeline": "resource_usage",
        "session_timeline": "resource_usage",
    },
    "R-03": {
        "ssl_vpn": "vpn_users",
        "ipsec_vpn": "vpn_users",
        "user_count": "vpn_users",
        "active_users": "vpn_users",
        "bandwidth_detail": "vpn_users",
    },
    "R-04": {
        "latency": "sdwan_sla",
        "jitter": "sdwan_sla",
        "packet_loss": "sdwan_sla",
        "link_status": "sdwan_sla",
    },
    "R-05": {
        "top_services": "traffic_inbound",
        "top_client_as": "traffic_inbound",
        "top_countries": "traffic_inbound",
        "egress": "traffic_inbound",
    },
    "R-06": {
        "top_services": "traffic_internal",
        "top_clients": "traffic_internal",
        "top_servers": "traffic_internal",
    },
    "R-09": {
        "summary": "interface_bandwidth",
        "timeline": "interface_bandwidth",
        "detail_table": "interface_bandwidth",
    },
    "R-10": {
        "summary": "device_availability",
        "device_table": "device_availability",
        "collector_gaps": "device_availability",
    },
    # R-12: one data fetch; the template shows only the sub-sections picked (active_sections).
    "R-12": {k: "mtr_path_quality" for k in
             ("summary", "stability", "steering", "outages", "change_log", "hotspots", "charts")},
}


def _normalize_sections(report_type: str, sections: list[str] | None) -> list[str] | None:
    """
    Map frontend sub-section IDs (e.g. 'top_apps', 'ssl_vpn')
    to backend section keys (e.g. 'traffic_overview', 'vpn_users').

    If a section ID is not in the map, pass it through as-is.
    """
    if not sections:
        return None
    section_map = FRONTEND_TO_BACKEND_SECTION.get(report_type, {})
    if not section_map:
        return sections
    mapped = set()
    for s in sections:
        if s in section_map:
            mapped.add(section_map[s])
        else:
            mapped.add(s)
    return list(mapped)


def _ordered_sites(sites: list[str] | None) -> list[str]:
    """Sort sites in fixed order: DC → DRC → Office."""
    if not sites:
        return list(SITE_ORDER.keys())
    return sorted(sites, key=lambda s: SITE_ORDER.get(s, 99))


def _site_label(site_id: str) -> str:
    """Return human-readable label for a site ID."""
    return SITE_LABELS.get(site_id, site_id)


def _resolve_site_name(site: str) -> str:
    """Resolve IP address or site name to the canonical site name used by traffic_flow.

    Accepts either an IP address (e.g. '10.80.150.1') or a site name
    (e.g. 'Site_FGT-DC'). Returns the canonical site name.
    """
    return IP_TO_SITE.get(site, site)


def _resolve_sites(sites: list[str] | None) -> list[str]:
    """Resolve a list of IPs/site names to canonical site names."""
    if not sites:
        return list(DEFAULT_SITES)
    return [_resolve_site_name(s) for s in sites]


# ══════════════════════════════════════════════════════════════════════════
# 1. TIMEFRAME FORMATTING
# ══════════════════════════════════════════════════════════════════════════

def format_time_ms(epoch_ms: int) -> str:
    """Convert epoch milliseconds to 'DD MMM YYYY HH:mm' in Asia/Jakarta (WIB).

    The code stores/query times as epoch milliseconds in UTC. For user-facing
    report headers we render Jakarta local time (UTC+7) without a timezone
    suffix to avoid confusion for users in WIB.
    """
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jakarta")
    dt = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).astimezone(tz)
    return dt.strftime("%d %b %Y %H:%M")


def format_time_range(start_ms: int, end_ms: int) -> tuple[str, str, str]:
    """
    Return (start_str, end_str, range_str).
    range_str is 'DD MMM YYYY HH:mm — DD MMM YYYY HH:mm'.
    """
    s = format_time_ms(start_ms)
    e = format_time_ms(end_ms)
    return s, e, f"{s} — {e}"


def bytes_human(b: int) -> str:
    """Convert raw bytes to human-readable string (decimal SI units)."""
    if b < 1000:
        return f"{b:.0f} B"
    elif b < 1000**2:
        return f"{b / 1000:.1f} KB"
    elif b < 1000**3:
        return f"{b / 1000**2:.1f} MB"
    else:
        return f"{b / 1000**3:.2f} GB"


def _interval_to_seconds(interval: str) -> int:
    """Parse an OpenSearch-style interval string (e.g. '15m', '1h') to seconds.

    Falls back to 15 minutes (900s) on parse failure.
    """
    import re

    if not interval:
        return 900
    m = re.match(r"^(\d+)([smhd])$", interval.strip().lower())
    if not m:
        return 900
    val = int(m.group(1))
    unit = m.group(2)
    mapping = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return val * mapping.get(unit, 60)


def _auto_interval_str(gte_ms: int, lte_ms: int) -> str:
    """Compute dynamic date_histogram interval string based on time range.

    Aims for ~60 data points across the chart.
    """
    delta_sec = (lte_ms - gte_ms) / 1000
    if delta_sec <= 3600:           # ≤ 1h
        return "60s"
    elif delta_sec <= 14400:        # ≤ 4h
        return "5m"
    elif delta_sec <= 86400:        # ≤ 24h
        return "15m"
    elif delta_sec <= 604800:       # ≤ 7d
        return "1h"
    else:                            # > 7d
        return "6h"


def _auto_bucket_seconds(gte_ms: int, lte_ms: int) -> int:
    """Return bucket_seconds, complement of _auto_interval_str for flow_chart APIs."""
    return _interval_to_seconds(_auto_interval_str(gte_ms, lte_ms))


def _compute_throughput_timeline(
    chart_rows: list[dict],
    bucket_seconds: int,
    label_keys: tuple[str, ...] = ("app_names", "service_names"),
) -> list[dict]:
    """Convert raw flow_chart buckets into Mbps-per-bucket for a line chart.

    Mirrors the frontend's `throughputTimeline` derivation for the
    matching dashboard page (Traffic Internet / Inbound / Internal).
    Each input row is `{"timestamp": ms, "@app_or_service": bytes, ...}`
    — we sum all per-row byte columns and apply the same
    `Mbps = bytes * 8 / bucket_seconds / 1_000_000` formula.

    Args:
        chart_rows:    list of dicts from traffic_*.flow_chart()["chart_data"]
        bucket_seconds: bucket size used in the source aggregation
        label_keys:    not used by R-05/R-06 but kept for forward-compat

    Returns:
        list of {"timestamp", "mbps"} dicts ready for render_timeseries_chart.
    """
    out = []
    for row in chart_rows or []:
        ts = row.get("timestampMs") or row.get("timestamp")
        total = 0
        for k, v in row.items():
            if k in ("timestamp", "timestampMs"):
                continue
            if isinstance(v, (int, float)):
                total += int(v)
        mbps = (total * 8) / bucket_seconds / 1_000_000 if bucket_seconds else 0.0
        out.append({"timestamp": ts, "mbps": round(mbps, 2)})
    return out


# ══════════════════════════════════════════════════════════════════════════
# 2. CHART RENDERING HELPERS (Plotly → Base64 PNG)
# ══════════════════════════════════════════════════════════════════════════

import plotly.graph_objects as go
import plotly.io as pio

# Set default template for consistent look
pio.templates.default = "plotly_white"


async def _run_chart(func, *args, **kwargs) -> str:
    """Run a CPU-bound chart function in the process pool and return base64 string."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        chart_executor, functools.partial(func, *args, **kwargs)
    )


def _fig_to_b64(fig: go.Figure, width: int = 800, height: int = 400) -> str:
    """Convert a Plotly figure to base64 PNG string using kaleido."""
    buf = io.BytesIO()
    pio.write_image(fig, buf, format="png", width=width, height=height, scale=2)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode()


def render_bar_chart(
    labels: list[str],
    values: list[float | int],
    title: str = "",
    xlabel: str = "",
    color: str = "#2563eb",
    width: int = 800,
    height: int = 400,
) -> str:
    """Render a horizontal bar chart using Plotly. Returns base64 PNG."""
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=values,
        y=labels,
        orientation="h",
        marker_color=color,
        text=[bytes_human(v) for v in values],
        textposition="outside",
        textfont=dict(size=10),
    ))
    fig.update_layout(
        title=dict(text=title, font=dict(size=13), x=0.5),
        xaxis=dict(title=xlabel, tickformat="~s", title_font=dict(size=10)),
        yaxis=dict(autorange="reversed", title_font=dict(size=10)),
        margin=dict(l=10, r=80, t=40, b=20),
        height=height,
        font=dict(family="Arial, sans-serif"),
        hovermode=False,
    )
    return _fig_to_b64(fig, width=width, height=height)


def render_timeseries_chart(
    data: list[dict],
    title: str = "",
    ylabel: str = "",
    x_key: str = "timestamp",
    y_key: str = "value",
    series_key: Optional[str] = None,
    width: int = 800,
    height: int = 400,
    tz: Optional[timezone] = None,
) -> str:
    """Render a timeseries line chart using Plotly. Returns base64 PNG.

    When tz is provided, the x-axis uses a cross-day aware tick formatter:
    hour-only inside a day, "DD MMM HH:MM" on the first tick of a new day
    in the chosen timezone, "DD MMM" for week+ ranges.
    """
    # X-axis tick formatting (date-prefix on all ranges)
    # - 1h–24h range → date + hour (always show date so cross-day windows are unambiguous)
    # - 1d–7d range   → date + hour
    # - 1w–1mo range  → date only
    # - default       → "%d %b %H:%M" for any unclassified range
    cross_day_xaxis = (
        dict(
            tickformatstops=[
                dict(dtickrange=[3600000, 86400000], value="%d %b\n%H:%M"),
                dict(dtickrange=[86400000, 604800000], value="%d %b\n%H:%M"),
                dict(dtickrange=[604800000, "M1"], value="%d %b"),
            ],
            tickformat="%d %b %H:%M",
        )
        if tz is not None
        else None
    )

    fig = go.Figure()
    layout_kwargs: dict = dict(
        title=dict(text=title, font=dict(size=13), x=0.5),
        yaxis=dict(title=ylabel, title_font=dict(size=10)),
        margin=dict(l=10, r=20, t=40, b=80),
        height=height,
        font=dict(family="Arial, sans-serif"),
        hovermode=False,
        legend=dict(orientation="h", yanchor="top", y=-0.18, xanchor="center", x=0.5),
    )
    if cross_day_xaxis is not None:
        layout_kwargs["xaxis"] = cross_day_xaxis
    fig.update_layout(**layout_kwargs)

    if series_key:
        series: dict[str, list[tuple]] = {}
        for point in data:
            key = point.get(series_key, "default")
            ts = point.get(x_key, 0)
            if isinstance(ts, (int, float)) and ts > 1e12:
                ts = datetime.fromtimestamp(ts / 1000, tz=tz or timezone.utc)
            series.setdefault(key, []).append((ts, point.get(y_key, 0)))
        for i, (label, points) in enumerate(series.items()):
            xs = [p[0] for p in points]
            ys = [p[1] for p in points]
            color = CHART_COLORS[i % len(CHART_COLORS)]
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="lines", name=label,
                line=dict(width=1.5, color=color),
            ))
    elif data:
        xs = [
            datetime.fromtimestamp(p[x_key] / 1000, tz=tz or timezone.utc)
            if isinstance(p.get(x_key), (int, float)) and p[x_key] > 1e12
            else p[x_key]
            for p in data
        ]
        ys = [p.get(y_key, 0) for p in data]
        fig.add_trace(go.Scatter(
            x=xs, y=ys, mode="lines",
            line=dict(width=1.5, color="#2563eb"),
            fill="tozeroy", fillcolor="rgba(37,99,235,0.08)",
        ))

    return _fig_to_b64(fig, width=width, height=height)


def render_stacked_timeseries_chart(
    data: list[dict],
    title: str = "",
    series_keys: list[str] | None = None,
    colors: list[str] | None = None,
    width: int = 800,
    height: int = 400,
    tz: Optional[timezone] = None,
) -> str:
    """Render a stacked timeseries line chart using Plotly. Returns base64 PNG.

    When tz is provided, uses the same cross-day aware tick formatter as
    render_timeseries_chart.
    """
    fig = go.Figure()
    xaxis_kwargs: dict = dict(title_font=dict(size=10))
    if tz is not None:
        xaxis_kwargs.update(
            tickformatstops=[
                dict(dtickrange=[3600000, 86400000], value="%d %b\n%H:%M"),
                dict(dtickrange=[86400000, 604800000], value="%d %b\n%H:%M"),
                dict(dtickrange=[604800000, "M1"], value="%d %b"),
            ],
            tickformat="%d %b %H:%M",
        )
    fig.update_layout(
        title=dict(text=title, font=dict(size=13), x=0.5),
        yaxis=dict(title="Users", title_font=dict(size=10)),
        xaxis=xaxis_kwargs,
        legend=dict(orientation="h", yanchor="top", y=-0.18, xanchor="center", x=0.5),
        margin=dict(l=10, r=20, t=40, b=80),
        height=height,
        font=dict(family="Arial, sans-serif"),
        hovermode="x unified",
    )

    if series_keys and data:
        for i, key in enumerate(series_keys):
            xs = [
                datetime.fromtimestamp(p["timestamp"] / 1000, tz=tz or timezone.utc)
                if isinstance(p.get("timestamp"), (int, float)) and p["timestamp"] > 1e12
                else p["timestamp"]
                for p in data
            ]
            ys = [p.get(key, 0) for p in data]
            color = (colors or ["#2563eb", "#ef4444"])[i % len(colors or ["#2563eb", "#ef4444"])]
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="lines", name=key.replace("_", " ").title(),
                line=dict(width=1.5, color=color),
                stackgroup="one", fill="tonexty",
            ))

    return _fig_to_b64(fig, width=width, height=height)


def render_compliance_gauge(
    value: float,
    threshold: float = 99.0,
    label: str = "SLA Compliance",
    width: int = 400,
    height: int = 300,
) -> str:
    """Render a gauge chart for SLA/health percentages using Plotly Indicator."""
    gauge_color = "#10b981" if value >= threshold else "#f59e0b" if value >= 95 else "#ef4444"
    fig = go.Figure()
    fig.add_trace(go.Indicator(
        mode="gauge+number+delta",
        value=value,
        number=dict(suffix="%", font=dict(size=28, color=gauge_color)),
        delta=dict(reference=threshold, increasing=dict(color="#10b981"), decreasing=dict(color="#ef4444")),
        gauge=dict(
            axis=dict(range=[0, 100], tickwidth=1, tickcolor="#64748b"),
            bar=dict(color=gauge_color, thickness=0.6),
            bgcolor="white",
            borderwidth=0,
            steps=[
                dict(range=[0, 95], color="#fef2f2"),
                dict(range=[95, 99], color="#fffbeb"),
                dict(range=[99, 100], color="#f0fdf4"),
            ],
            threshold=dict(
                line=dict(color="red", width=2),
                thickness=0.75,
                value=threshold,
            ),
        ),
    ))
    fig.update_layout(
        title=dict(text=label, font=dict(size=12), x=0.5),
        height=height,
        margin=dict(l=30, r=30, t=50, b=20),
        font=dict(family="Arial, sans-serif"),
    )
    return _fig_to_b64(fig, width=width, height=height)


# ══════════════════════════════════════════════════════════════════════════
# 3. CONTEXT BUILDER — produces report_data dict matching template macros
# ══════════════════════════════════════════════════════════════════════════

def _sla_link_compliance(
    link_type: str,
    avg_latency: float,
    avg_jitter: float,
    avg_packet_loss: float,
    thresholds: dict[str, Any] | None,
) -> dict[str, Any]:
    """Judge one SD-WAN link against its type's SLA ceilings (R-04).

    Higher is worse for all three metrics, so a breach is value > threshold. A metric
    with no threshold set is not evaluated. With no thresholds at all for the link type,
    falls back to the legacy 'packet loss ≥ 1%' rule so R-07/R-08 (no form) are unchanged.
    """
    tkey = "mpls" if str(link_type).upper() == "MPLS" else "wan"
    t = (thresholds or {}).get(tkey) or {}
    lat_t, jit_t, pl_t = t.get("latency"), t.get("jitter"), t.get("packet_loss")

    lat_breach = lat_t is not None and avg_latency > lat_t
    jit_breach = jit_t is not None and avg_jitter > jit_t
    pl_breach = pl_t is not None and avg_packet_loss > pl_t

    has_thresholds = any(v is not None for v in (lat_t, jit_t, pl_t))
    if has_thresholds:
        compliance = "Breached" if (lat_breach or jit_breach or pl_breach) else "Met"
    else:
        compliance = "Breached" if avg_packet_loss >= 1.0 else "Met"

    return {
        "sla_compliance": compliance,
        "latency_threshold": lat_t,
        "jitter_threshold": jit_t,
        "packet_loss_threshold": pl_t,
        "latency_breached": lat_breach,
        "jitter_breached": jit_breach,
        "packet_loss_breached": pl_breach,
        "has_thresholds": has_thresholds,
    }


async def build_report_context(
    report_type: str,
    gte_ms: int,
    lte_ms: int,
    sites: list[str] | None = None,
    sections: list[str] | None = None,
    table_interval: str | None = None,
    sla_thresholds: dict[str, Any] | None = None,
    devices: list[str] | None = None,
) -> dict[str, Any]:
    """
    Fetch all required data from OpenSearch and build the full
    report_data context dict. If `sections` is provided, only
    fetch data for those sections.

    Multi-site: When called with a single site in the sites list,
    data is scoped to that site. Use `_ordered_sites()` for ordering.
    """
    # Normalise frontend section IDs → backend section keys
    sections = _normalize_sections(report_type, sections)

    context: dict[str, Any] = {
        "report_data": {},
        "time_range_start": format_time_ms(gte_ms),
        "time_range_end": format_time_ms(lte_ms),
        "time_range": f"{format_time_ms(gte_ms)} — {format_time_ms(lte_ms)}",
    }
    charts: dict[str, str] = {}
    # Resolve IP addresses → canonical site names for flow_summary queries
    site_list: list[str] = _resolve_sites(sites)

    # ── R-01: Traffic Overview ──────────────────────────────────────
    if report_type in ("R-01", "R-07", "R-08") and (not sections or "traffic_overview" in sections or report_type in ("R-07", "R-08")):
        traffic: dict[str, Any] = {}
        try:
            from app.opensearch import traffic_flow as tf_qb

            # Top Applications — use traffic_flow per-site with path_filter='internet'
            site = site_list[0] if site_list else DEFAULT_SITES[0]
            sd = None
            top_apps_raw = []
            try:
                sd = await tf_qb.flow_summary(gte_ms=gte_ms, lte_ms=lte_ms, site_name=site, path_filter="internet")
                if sd and sd.get("top_apps"):
                    # normalize to same shape as legacy appid result
                    top_apps_raw = [{"application": a.get("app_name"), "total_bytes": a.get("total_bytes")} for a in sd.get("top_apps", [])]
            except Exception as exc:
                logger.debug("tf_qb.flow_summary failed for top_apps: %s", exc)

            if top_apps_raw:
                max_val = max(a["total_bytes"] for a in top_apps_raw)
                traffic["top_applications"] = [
                    {
                        "label": a["application"],
                        "value": a["total_bytes"],
                        "pct": round(a["total_bytes"] / max_val * 100, 1) if max_val else 0,
                        "color": CHART_COLORS[i % len(CHART_COLORS)],
                    }
                    for i, a in enumerate(top_apps_raw)
                ]
                labels = [a["application"] for a in top_apps_raw]
                values = [a["total_bytes"] for a in top_apps_raw]
                charts["top_applications"] = await _run_chart(
                    render_bar_chart, labels, values,
                    title="Top 10 Applications by Traffic Volume", xlabel="Bytes",
                )

            # Throughput Timeline — use traffic_flow.flow_chart per-site and sum per-bucket
            try:
                bucket_seconds = _auto_bucket_seconds(gte_ms, lte_ms)
                flow_chart_res = await tf_qb.flow_chart(
                    gte_ms=gte_ms, lte_ms=lte_ms, site_name=site, bucket_seconds=bucket_seconds, path_filter="internet"
                )
                tp_raw = []
                for row in flow_chart_res.get("chart_data", []):
                    # each row contains timestamp/timestampMs plus per-app bytes; sum all numeric fields except timestamps
                    bytes_sum = 0
                    for k, v in row.items():
                        if k in ("timestamp", "timestampMs"):
                            continue
                        if isinstance(v, (int, float)):
                            bytes_sum += int(v)
                    tp_raw.append({"timestamp": row.get("timestampMs") or row.get("timestamp"), "bytes": bytes_sum})
            except Exception as exc:
                logger.debug("tf_qb.flow_chart failed for throughput timeline: %s", exc)

            if tp_raw:
                # Convert bytes per-bucket into Mbps to match frontend logic:
                # Mbps = (bytes * 8) / bucket_seconds / 1_000_000
                bucket_seconds = _auto_bucket_seconds(gte_ms, lte_ms)
                tp_mbps = []
                for b in tp_raw:
                    bytes_val = int(b.get("bytes", 0) or 0)
                    mbps = (bytes_val * 8) / bucket_seconds / 1_000_000
                    tp_mbps.append({
                        "timestamp": b.get("timestamp"),
                        "mbps": round(mbps, 2),
                    })

                charts["throughput_timeline"] = await _run_chart(
                    render_timeseries_chart, tp_mbps,
                    title="Throughput Over Time", ylabel="Throughput (Mbps)",
                    y_key="mbps",
                    tz=ZoneInfo("Asia/Jakarta"),
                )

            # Total Throughput — from per-site flow_summary
            total_bytes = sd.get("total_bytes", 0) if 'sd' in locals() else 0
            traffic["total_throughput_bytes"] = total_bytes or 0

            # Top AS Orgs / Countries / Protocol Distribution
            # For multi-site reports we must aggregate per-site results so
            # Top Organizations / Countries / Protocol numbers reflect the
            # union of selected sites rather than a single-site value.
            from collections import defaultdict

            as_agg: dict[str, int] = defaultdict(int)
            country_agg: dict[str, int] = defaultdict(int)
            proto_agg: dict[str, int] = defaultdict(int)

            for s in site_list:
                try:
                    sd_site = await tf_qb.flow_summary(gte_ms=gte_ms, lte_ms=lte_ms, site_name=s, path_filter="internet")
                except Exception:
                    sd_site = None
                if not sd_site:
                    continue

                # flow_summary returns 'top_dst_as_org' and 'top_dst_as_country' and 'protocol_dist'
                for a in sd_site.get("top_dst_as_org", []):
                    name = a.get("org_name") or a.get("as_org")
                    as_agg[name] += int(a.get("total_bytes", 0) or 0)

                for c in sd_site.get("top_dst_as_country", []):
                    country = c.get("country")
                    country_agg[country] += int(c.get("total_bytes", 0) or 0)

                for p in sd_site.get("protocol_dist", []):
                    proto = p.get("protocol")
                    proto_agg[proto] += int(p.get("total_bytes", 0) or 0)

            # Top AS Orgs chart/data
            if as_agg:
                as_items = sorted(as_agg.items(), key=lambda x: -x[1])[:10]
                max_val = as_items[0][1] if as_items else 0
                traffic["top_as_orgs"] = [
                    {"label": name, "value": val, "pct": round(val / max_val * 100, 1) if max_val else 0, "color": CHART_COLORS[i % len(CHART_COLORS)]}
                    for i, (name, val) in enumerate(as_items)
                ]
                labels = [n for n, _ in as_items]
                values = [v for _, v in as_items]
                charts["top_as_orgs"] = await _run_chart(render_bar_chart, labels, values, title="Top 10 Destination AS Organizations", xlabel="Bytes")

            # Top Countries chart/data
            if country_agg:
                country_items = sorted(country_agg.items(), key=lambda x: -x[1])[:10]
                max_val = country_items[0][1] if country_items else 0
                traffic["top_countries"] = [
                    {"label": name, "value": val, "pct": round(val / max_val * 100, 1) if max_val else 0, "color": CHART_COLORS[i % len(CHART_COLORS)]}
                    for i, (name, val) in enumerate(country_items)
                ]
                labels = [n for n, _ in country_items]
                values = [v for _, v in country_items]
                charts["top_countries"] = await _run_chart(render_bar_chart, labels, values, title="Top 10 Destination Countries", xlabel="Bytes")

            # Protocol Distribution chart/data
            if proto_agg:
                proto_items = sorted(proto_agg.items(), key=lambda x: -x[1])[:10]
                labels = [n for n, _ in proto_items]
                values = [v for _, v in proto_items]
                charts["protocol_distribution"] = await _run_chart(render_bar_chart, labels, values, title="Protocol Distribution by Traffic Volume", xlabel="Bytes")

            # Per-site traffic summary — include total bytes, total Mbps (for the timeframe), and session counts
            per_site = []
            # duration in seconds for Mbps calculation
            duration_s = max((lte_ms - gte_ms) / 1000.0, 1.0)
            for site in site_list:
                try:
                    sd = await tf_qb.flow_summary(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site
                    )
                    total_bytes = int(sd.get("total_bytes", 0) or 0)
                    total_sessions = int(sd.get("total_sessions", 0) or 0)
                    mbps = round((total_bytes * 8) / duration_s / 1_000_000, 2)
                    per_site.append({
                        "site": _site_label(site),
                        "site_id": SITE_TO_IP.get(site, site),
                        "total_bytes": total_bytes,
                        "total_mbps": mbps,
                        "top_app": sd.get("top_apps", [{}])[0].get("app_name", "—") if sd.get("top_apps") else "—",
                        "sessions": total_sessions,
                    })
                except Exception as exc:
                    logger.error("Per-site fetch failed for %s: %s", site, exc)
            if per_site:
                traffic["per_site_summary"] = per_site

            # ── Per-site data (R-08 only): throughput chart + per-site data objects ──
            if report_type == "R-08":
                sites_dict: dict[str, Any] = {}
                bucket_sec = _auto_bucket_seconds(gte_ms, lte_ms)
                for site in site_list:
                    sl = _site_label(site)
                    psd: dict[str, Any] = {}
                    try:
                        sd = await tf_qb.flow_summary(gte_ms=gte_ms, lte_ms=lte_ms, site_name=site, path_filter="internet")
                        if sd:
                            # Top Applications — data objects for hbar_list
                            if sd.get("top_apps"):
                                top = sd["top_apps"][:10]
                                mx = max(a["total_bytes"] for a in top)
                                psd["top_applications"] = [
                                    {"label": a["app_name"], "value": a["total_bytes"],
                                     "pct": round(a["total_bytes"] / mx * 100, 1) if mx else 0,
                                     "color": CHART_COLORS[i % len(CHART_COLORS)]}
                                    for i, a in enumerate(top)
                                ]
                            # Top AS Orgs
                            if sd.get("top_dst_as_org"):
                                top = sd["top_dst_as_org"][:10]
                                mx = max(a["total_bytes"] for a in top)
                                psd["top_as_orgs"] = [
                                    {"label": a.get("org_name") or a.get("as_org"), "value": a["total_bytes"],
                                     "pct": round(a["total_bytes"] / mx * 100, 1) if mx else 0,
                                     "color": CHART_COLORS[i % len(CHART_COLORS)]}
                                    for i, a in enumerate(top)
                                ]
                            # Top Countries
                            if sd.get("top_dst_as_country"):
                                top = sd["top_dst_as_country"][:10]
                                mx = max(c["total_bytes"] for c in top)
                                psd["top_countries"] = [
                                    {"label": c["country"], "value": c["total_bytes"],
                                     "pct": round(c["total_bytes"] / mx * 100, 1) if mx else 0,
                                     "color": CHART_COLORS[i % len(CHART_COLORS)]}
                                    for i, c in enumerate(top)
                                ]
                            # Protocol Distribution — data for hbar_list
                            if sd.get("protocol_dist"):
                                top = sd["protocol_dist"][:10]
                                mx = max(p["total_bytes"] for p in top)
                                psd["protocol_distribution"] = [
                                    {"label": p["protocol"], "value": p["total_bytes"],
                                     "pct": round(p["total_bytes"] / mx * 100, 1) if mx else 0,
                                     "color": CHART_COLORS[i % len(CHART_COLORS)]}
                                    for i, p in enumerate(top)
                                ]
                    except Exception as exc:
                        logger.debug("R-08 per-site data (internet) failed for %s: %s", site, exc)

                    # Per-site Throughput Over Time chart
                    try:
                        fcr = await tf_qb.flow_chart(gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                                                     bucket_seconds=bucket_sec, path_filter="internet")
                        tp_raw = []
                        for row in fcr.get("chart_data", []):
                            bs = 0
                            for k, v in row.items():
                                if k in ("timestamp", "timestampMs"):
                                    continue
                                if isinstance(v, (int, float)):
                                    bs += int(v)
                            tp_raw.append({"timestamp": row.get("timestampMs") or row.get("timestamp"), "bytes": bs})
                        if tp_raw:
                            tp_mbps = []
                            for b in tp_raw:
                                bv = int(b.get("bytes", 0) or 0)
                                mbps = (bv * 8) / bucket_sec / 1_000_000
                                tp_mbps.append({"timestamp": b.get("timestamp"), "mbps": round(mbps, 2)})
                            psd["throughput_timeline"] = await _run_chart(
                                render_timeseries_chart, tp_mbps,
                                title=f"Throughput Over Time — {sl}",
                                ylabel="Throughput (Mbps)", y_key="mbps",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )
                    except Exception as exc:
                        logger.debug("R-08 per-site throughput chart failed for %s: %s", site, exc)

                    if psd:
                        sites_dict[sl] = psd
                if sites_dict:
                    traffic["sites"] = sites_dict

        except Exception as exc:
            logger.error("R-01 data fetch failed: %s", exc, exc_info=True)

        # Attach base64 chart strings
        traffic["throughput_timeline"] = charts.pop("throughput_timeline", None)
        traffic["protocol_distribution"] = charts.pop("protocol_distribution", None)
        context["report_data"]["traffic_overview"] = traffic

    # ── R-02: Resource Usage (per-site or all sites) ───────────────────
    if report_type in ("R-02", "R-07", "R-08") and (not sections or "resource_usage" in sections or report_type in ("R-07", "R-08")):
        resources: dict[str, Any] = {}
        all_devices: list[dict] = []
        all_cpu: list[dict] = []
        all_mem: list[dict] = []
        all_sessions: list[dict] = []
        # Site mapping: DC=HA members, DRC/Office=single devices
        site_handlers: dict[str, str] = {
            "Site_FGT-DC": "ha",
            "Site_FGT-DRC": "single",
            "Site_FGT_Office": "single",
        }
        sites_to_query = [s for s in site_list if s in site_handlers]
        # If no specific sites selected, use all 3
        if not sites_to_query:
            sites_to_query = list(site_handlers.keys())

        try:
            from app.opensearch import ha as ha_qb

            # ── DC: HA members (ha_member measurement) ──────────────
            if "Site_FGT-DC" in sites_to_query:
                dc_devices = await ha_qb.current_device_status(gte_ms=gte_ms, lte_ms=lte_ms)
                if dc_devices:
                    for d in dc_devices:
                        all_devices.append({
                            "device": d.get("device", "—"),
                            "hostname": d.get("hostname", "—"),
                            "site": "DC",
                            "cpu_usage": d.get("cpu_usage", 0),
                            "mem_usage": d.get("mem_usage", 0),
                            "sessions": d.get("session_count", 0),
                            "sync_status": d.get("sync_status", "Unknown"),
                            "ha_role": d.get("ha_role", ""),
                        })

                dc_timeline = await ha_qb.resource_timeline(
                    gte_ms=gte_ms, lte_ms=lte_ms, interval=_auto_interval_str(gte_ms, lte_ms)
                )
                all_cpu.extend(dc_timeline.get("cpu", []))
                all_mem.extend(dc_timeline.get("memory", []))
                all_sessions.extend(dc_timeline.get("sessions", []))

            # ── DRC: single device (Resource_FGT-DRC) ──────────────
            if "Site_FGT-DRC" in sites_to_query:
                try:
                    drc_status = await ha_qb.resource_device_status(
                        "Site_FGT-DRC", gte_ms=gte_ms, lte_ms=lte_ms
                    )
                    if drc_status:
                        all_devices.append({
                            "device": "Site_FGT-DRC",
                            "hostname": "FG_DRC_LA",
                            "site": "DRC",
                            "cpu_usage": drc_status.get("cpu_usage_percent", 0),
                            "mem_usage": drc_status.get("mem_usage_percent", 0),
                            "sessions": drc_status.get("session_count", 0),
                            "sync_status": "Standalone",
                            "ha_role": "",
                        })
                    drc_tl = await ha_qb.resource_device_timeline(
                        "Site_FGT-DRC", gte_ms=gte_ms, lte_ms=lte_ms, interval=_auto_interval_str(gte_ms, lte_ms)
                    )
                    # Tag DRC timeline entries with device name for chart series
                    for pt in drc_tl.get("cpu", []):
                        pt["device"] = "FG_DRC_LA"
                    for pt in drc_tl.get("memory", []):
                        pt["device"] = "FG_DRC_LA"
                    for pt in drc_tl.get("sessions", []):
                        pt["device"] = "FG_DRC_LA"
                    all_cpu.extend(drc_tl.get("cpu", []))
                    all_mem.extend(drc_tl.get("memory", []))
                    all_sessions.extend(drc_tl.get("sessions", []))
                except Exception as exc:
                    logger.debug("R-02 DRC resource query failed: %s", exc)

            # ── Office: single device (Resource_FGT-Office) ─────────
            if "Site_FGT_Office" in sites_to_query:
                try:
                    office_status = await ha_qb.resource_device_status(
                        "Site_FGT_Office", gte_ms=gte_ms, lte_ms=lte_ms
                    )
                    if office_status:
                        all_devices.append({
                            "device": "Site_FGT_Office",
                            "hostname": "F121G-Office",
                            "site": "Office",
                            "cpu_usage": office_status.get("cpu_usage_percent", 0),
                            "mem_usage": office_status.get("mem_usage_percent", 0),
                            "sessions": office_status.get("session_count", 0),
                            "sync_status": "Standalone",
                            "ha_role": "",
                        })
                    office_tl = await ha_qb.resource_device_timeline(
                        "Site_FGT_Office", gte_ms=gte_ms, lte_ms=lte_ms, interval=_auto_interval_str(gte_ms, lte_ms)
                    )
                    for pt in office_tl.get("cpu", []):
                        pt["device"] = "F121G-Office"
                    for pt in office_tl.get("memory", []):
                        pt["device"] = "F121G-Office"
                    for pt in office_tl.get("sessions", []):
                        pt["device"] = "F121G-Office"
                    all_cpu.extend(office_tl.get("cpu", []))
                    all_mem.extend(office_tl.get("memory", []))
                    all_sessions.extend(office_tl.get("sessions", []))
                except Exception as exc:
                    logger.debug("R-02 Office resource query failed: %s", exc)

            # ── Aggregate all devices ───────────────────────────────
            if all_devices:
                resources["devices"] = all_devices
                resources["device_count"] = len(all_devices)
                healthy = sum(
                    1 for d in all_devices
                    if d.get("cpu_usage", 100) < 80 and d.get("mem_usage", 100) < 80
                )
                resources["healthy_count"] = healthy
                resources["degraded_count"] = len(all_devices) - healthy

            # ── CPU & Memory & Sessions timelines (all devices combined) ─────
            if all_cpu:
                charts["cpu_timeline"] = await _run_chart(
                    render_timeseries_chart, all_cpu,
                    title="CPU Usage Over Time", ylabel="CPU %",
                    series_key="device",
                    tz=ZoneInfo("Asia/Jakarta"),
                )
            if all_mem:
                charts["mem_timeline"] = await _run_chart(
                    render_timeseries_chart, all_mem,
                    title="Memory Usage Over Time", ylabel="Memory %",
                    series_key="device",
                    tz=ZoneInfo("Asia/Jakarta"),
                )
            if all_sessions:
                charts["session_timeline"] = await _run_chart(
                    render_timeseries_chart, all_sessions,
                    title="Active Sessions Over Time", ylabel="Sessions",
                    series_key="device",
                    tz=ZoneInfo("Asia/Jakarta"),
                )

            # ── HA cluster status (DC only — DRC/Office are standalone)
            dc_ha = [d for d in all_devices if d.get("ha_role")]
            if dc_ha:
                resources["ha_cluster_status"] = [
                    {
                        "cluster": d.get("device", "—"),
                        "device": d.get("hostname", d.get("device", "—")),
                        "status": "success"
                        if "sync" in str(d.get("sync_status", "")).lower()
                        else "warning",
                        "details": d.get("sync_status", "Unknown"),
                    }
                    for d in dc_ha
                ]

        except Exception as exc:
            logger.error("R-02 data fetch failed: %s", exc, exc_info=True)

        resources["cpu_timeline"] = charts.pop("cpu_timeline", None)
        resources["mem_timeline"] = charts.pop("mem_timeline", None)
        resources["session_timeline"] = charts.pop("session_timeline", None)
        
        # Combine into resource_timelines if any exist
        if any([resources.get("cpu_timeline"), resources.get("mem_timeline"), resources.get("session_timeline")]):
            resources["resource_timelines"] = {
                "cpu": resources.get("cpu_timeline"),
                "mem": resources.get("mem_timeline"),
                "sessions": resources.get("session_timeline"),
            }
        context["report_data"]["resource_usage"] = resources

    # ── R-03: VPN Users ─────────────────────────────────────────────
    if report_type in ("R-03", "R-07", "R-08") and (not sections or "vpn_users" in sections or report_type in ("R-07", "R-08")):
        vpn: dict[str, Any] = {}

        # Warn if Office site is selected (no VPN data available)
        if "Site_FGT_Office" in site_list:
            logger.warning("R-03: Office site selected but has no VPN session data.")
            vpn["warnings"] = ["Office site has no VPN session data available."]

        # Determine current site for data scoping
        current_site = site_list[0] if site_list else None
        sslvpn_name = {
            "Site_FGT-DC": "Site_FGT-DC_SSLVPN",
            "Site_FGT-DRC": "Site_FGT-DRC_SSLVPN",
        }.get(current_site, None) if current_site else None
        has_sslvpn = (sslvpn_name is not None)
        # ponytail: ipsec has its own index/client, not site-scoped
        # R-08 always queries ipsec; R-03 only when DRC selected
        has_ipsec = (report_type in ("R-07", "R-08") or current_site == "Site_FGT-DRC")

        try:
            from app.opensearch import sslvpn as sslvpn_qb
            from app.opensearch import ipsec as ipsec_qb

            ssl_counts_raw: dict[int, int] = {}
            ipsec_counts_raw: dict[int, int] = {}
            ssl_users: list[dict] = []
            ipsec_users: list[dict] = []
            ssl_count: int = 0
            ipsec_count: int = 0

            # ── User Count Timeline (site-scoped) ────────────────
            try:
                if has_sslvpn:
                    ssl_counts_raw = await sslvpn_qb.all_sslvpn_users_count_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        site_names=[sslvpn_name],
                        interval=_auto_interval_str(gte_ms, lte_ms),
                    )
                if has_ipsec:
                    ipsec_counts_raw = await ipsec_qb.active_ipsec_users_count_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms, interval=_auto_interval_str(gte_ms, lte_ms),
                    )
                # Merge timelines
                all_ts = set(ssl_counts_raw.keys()) | set(ipsec_counts_raw.keys())
                user_count_timeline = []
                for ts in sorted(all_ts):
                    ssl_val = ssl_counts_raw.get(ts, 0)
                    ipsec_val = ipsec_counts_raw.get(ts, 0)
                    if ssl_val > 0:
                        user_count_timeline.append({"timestamp": ts, "protocol": "SSL VPN", "value": ssl_val})
                    if ipsec_val > 0:
                        user_count_timeline.append({"timestamp": ts, "protocol": "IPsec VPN", "value": ipsec_val})
                if user_count_timeline:
                    charts["user_count_timeline"] = await _run_chart(
                        render_timeseries_chart, user_count_timeline,
                        title="VPN User Count Over Time", ylabel="Users",
                        series_key="protocol", width=800, height=400,
                        tz=ZoneInfo("Asia/Jakarta"),
                    )
            except Exception as exc:
                logger.debug("VPN user count timeline not available: %s", exc)

            # ── Active Users Table (site-scoped) ─────────────────
            if has_sslvpn:
                ssl_users = await sslvpn_qb.active_sslvpn_users(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                    site_name=sslvpn_name,
                )
            if has_ipsec:
                ipsec_users = await ipsec_qb.active_ipsec_users_detail(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                )

            active_users = []
            for u in ssl_users[:50]:
                active_users.append({
                    "username": u.get("username", "—"),
                    "protocol": "SSL VPN",
                    "device": u.get("device", "—"),
                    "remote_ip": u.get("remote_ip", "—"),
                    "vpn_ip": u.get("vpn_ip", "—"),
                    "bytes_in": u.get("bytes_in", 0),
                    "bytes_out": u.get("bytes_out", 0),
                })
            for u in ipsec_users[:50]:
                tunnel_sec = u.get("tunnel_lifetime_sec", 0)
                if tunnel_sec:
                    hours, remainder = divmod(int(tunnel_sec), 3600)
                    minutes = remainder // 60
                    tunnel_str = f"{hours}h {minutes}m" if hours else f"{minutes}m"
                else:
                    tunnel_str = "—"
                active_users.append({
                    "username": u.get("username", "—"),
                    "protocol": "IPsec VPN",
                    "device": u.get("device", "—"),
                    "remote_gw": u.get("remote_gw_ip", "—"),
                    "assigned_ip": u.get("assigned_ip", "—"),
                    "bytes_in": u.get("bytes_in", 0),
                    "bytes_out": u.get("bytes_out", 0),
                    "tunnel_duration": tunnel_str,
                })

            vpn["active_users"] = active_users

            # ── Bandwidth Detail (site-scoped) ───────────────────
            if active_users:
                first_user = active_users[0]["username"]
                try:
                    user_bandwidth = await sslvpn_qb.user_bandwidth_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        username=first_user,
                        site_names=[sslvpn_name] if sslvpn_name else None,
                        interval=_auto_interval_str(gte_ms, lte_ms),
                    )
                    if user_bandwidth:
                        charts["bandwidth_detail"] = await _run_chart(
                            render_timeseries_chart, user_bandwidth,
                            title=f"Bandwidth: {first_user}",
                            ylabel="Bytes", series_key="device",
                            tz=ZoneInfo("Asia/Jakarta"),
                        )
                except Exception as exc:
                    logger.debug("User bandwidth detail not available: %s", exc)

            # ── Summary Counts (site-scoped) ─────────────────────
            if has_sslvpn:
                ssl_count = await sslvpn_qb.all_sslvpn_users_count(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                    site_names=[sslvpn_name],
                )
            if has_ipsec:
                ipsec_count = await ipsec_qb.active_ipsec_users_count(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                )
            vpn["ssl_vpn_count"] = ssl_count or 0
            vpn["ipsec_vpn_count"] = ipsec_count or 0
            vpn["total_vpn_count"] = (ssl_count or 0) + (ipsec_count or 0)

            # VPN bar chart (legacy)
            if ssl_count or ipsec_count:
                charts["vpn_timeline"] = await _run_chart(
                    _render_vpn_bar_chart_internal,
                    ssl_count=ssl_count or 0,
                    ipsec_count=ipsec_count or 0,
                )

        except Exception as exc:
            logger.error("R-03 data fetch failed: %s", exc, exc_info=True)

        vpn["vpn_timeline"] = charts.pop("vpn_timeline", None)
        vpn["user_count_timeline"] = charts.pop("user_count_timeline", None)
        vpn["bandwidth_detail"] = charts.pop("bandwidth_detail", None)
        context["report_data"]["vpn_users"] = vpn

    # ── R-04: SD-WAN SLA ────────────────────────────────────────────
    if report_type in ("R-04", "R-07", "R-08") and (not sections or "sdwan_sla" in sections or report_type in ("R-07", "R-08")):
        sla: dict[str, Any] = {}
        sla_timelines: dict[str, str] = {}
        try:
            from app.opensearch import sdwan as sdwan_qb

            sla_links = []
            sla_summaries = []

            for site in site_list:
                summary: dict[str, Any] | None = None
                # Timeline per metric
                for metric in ("latency", "jitter", "packet_loss"):
                    try:
                        tl = await sdwan_qb.sla_timeline(
                            gte_ms=gte_ms, lte_ms=lte_ms,
                            site_name=site, metric=metric, interval=_auto_interval_str(gte_ms, lte_ms),
                        )
                        if tl:
                            chart_key = f"sla_{metric}_{site}"
                            sla_timelines[chart_key] = await _run_chart(
                                render_timeseries_chart, tl,
                                title=f"SD-WAN {metric.title()} — {_site_label(site)}",
                                ylabel=metric.title(),
                                series_key="label",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )
                    except Exception as exc:
                        logger.debug("SLA %s timeline failed for %s: %s", metric, site, exc)

                # SLA Summary — fetch once per site, reuse for table + link cards.
                # sla_summary() returns dict with list-valued metrics (one entry per
                # link) and parallel lists of labels / link_types. Build per-link
                # rows for the table AND a flat link entry for the KPI cards.
                try:
                    summary = await sdwan_qb.sla_summary(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                    )
                except Exception as exc:
                    logger.debug("SLA summary failed for %s: %s", site, exc)
                    summary = summary or {}

                if summary:
                    # sla_summary returns parallel lists:
                    #   avg_latency[i], avg_jitter[i], avg_packet_loss[i],
                    #   labels[i], link_types[i]
                    latencies       = summary.get("avg_latency", []) or []
                    jitters         = summary.get("avg_jitter", []) or []
                    packet_losses   = summary.get("avg_packet_loss", []) or []
                    slabels         = summary.get("labels", []) or []
                    slink_types     = summary.get("link_types", []) or []

                    n_links = len(latencies) or len(slabels)
                    # Default link labels when none returned (avoid empty "Primary")
                    fallback_labels = [
                        "WAN1", "WAN2", "IPSec1", "IPSec2",
                        "WAN3", "WAN4",
                    ]

                    for i in range(max(n_links, len(slabels))):
                        link_label = slabels[i] if i < len(slabels) else fallback_labels[i] if i < len(fallback_labels) else f"Link {i + 1}"
                        link_type  = slink_types[i] if i < len(slink_types) else "WAN"
                        avg_lat    = latencies[i]       if i < len(latencies)     else 0.0
                        avg_jit    = jitters[i]         if i < len(jitters)       else 0.0
                        avg_pl     = packet_losses[i]   if i < len(packet_losses) else 0.0

                        row = {
                            "site": _site_label(site),
                            "site_id": site,
                            "link": link_label,
                            "link_type": link_type,
                            "avg_latency": round(float(avg_lat), 2),
                            "avg_jitter": round(float(avg_jit), 2),
                            "avg_packet_loss": round(float(avg_pl), 2),
                        }
                        row.update(_sla_link_compliance(
                            link_type, float(avg_lat), float(avg_jit), float(avg_pl), sla_thresholds
                        ))
                        sla_summaries.append(row)

                # Link status cards — one card per link (all links per site),
                # not just the primary link. Reuse already-fetched summary.
                # Default link labels when none returned (avoid empty "Primary")
                fallback_labels = [
                    "WAN1", "WAN2", "IPSec1", "IPSec2",
                    "WAN3", "WAN4",
                ]

                # Find this site's entries in sla_summaries (already appended above)
                site_summary_indices = [
                    idx for idx, s in enumerate(sla_summaries)
                    if s["site_id"] == site
                ]

                if site_summary_indices:
                    for sidx in site_summary_indices:
                        s = sla_summaries[sidx]
                        sla_links.append({
                            "site": _site_label(site),
                            "link_name": s["link"],
                            "link_type": s["link_type"],
                            "status": "up",
                            "latency": s["avg_latency"],
                            "jitter": s["avg_jitter"],
                            "packet_loss": s["avg_packet_loss"],
                        })
                else:
                    # Fallback: no summary available, single "Primary" card
                    sla_links.append({
                        "site": _site_label(site),
                        "link_name": "Primary",
                        "link_type": "WAN",
                        "status": "unknown",
                        "latency": 0.0,
                        "jitter": 0.0,
                        "packet_loss": 0.0,
                    })

            if sla_links:
                sla["links"] = sla_links
            if sla_summaries:
                sla["sla_summary"] = sla_summaries
            if sla_timelines:
                sla["sla_timelines"] = sla_timelines
            if sla_thresholds:
                sla["thresholds"] = sla_thresholds

        except Exception as exc:
            logger.error("R-04 data fetch failed: %s", exc, exc_info=True)

        context["report_data"]["sdwan_sla"] = sla

    # ── R-05: Traffic Inbound ────────────────────────────────────────
    if report_type in ("R-05", "R-07", "R-08") and (not sections or "traffic_inbound" in sections or report_type in ("R-07", "R-08")):
        inbound: dict[str, Any] = {}
        inbound_sites: dict[str, Any] = {}
        try:
            from app.opensearch import traffic_inbound as ti_qb

            # Global Throughput Timeline — match R-01 pattern: query first site
            # for an aggregate line chart showing combined inbound traffic.
            try:
                site = site_list[0] if site_list else DEFAULT_SITES[0]
                bucket_seconds = _auto_bucket_seconds(gte_ms, lte_ms)
                chart_res = await ti_qb.flow_chart(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                    site_name=site, bucket_seconds=bucket_seconds,
                    path_filter="inbound-vip",
                )
                tp_mbps = _compute_throughput_timeline(
                    chart_res.get("chart_data", []),
                    bucket_seconds,
                )
                if tp_mbps:
                    inbound["throughput_timeline"] = await _run_chart(
                        render_timeseries_chart, tp_mbps,
                        title="Inbound Throughput Over Time",
                        ylabel="Throughput (Mbps)",
                        y_key="mbps",
                        tz=ZoneInfo("Asia/Jakarta"),
                    )
            except Exception as exc:
                logger.debug("R-05 global throughput timeline failed: %s", exc)

            duration_s = max((lte_ms - gte_ms) / 1000.0, 1.0)
            per_site_summary: list[dict[str, Any]] = []
            total_throughput_bytes: int = 0

            for site in site_list:
                try:
                    sd = await ti_qb.flow_summary(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                    )
                    site_dict: dict[str, Any] = {}

                    # Per-site summary data — only include sites with actual traffic
                    ps_total_bytes = int(sd.get("total_bytes", 0) or 0)
                    ps_sessions = int(sd.get("total_sessions", 0) or 0)
                    if ps_total_bytes > 0:
                        ps_mbps = round((ps_total_bytes * 8) / duration_s / 1_000_000, 2) if duration_s else 0
                        top_app = sd.get("top_services", [{}])[0].get("service_name", "—") if sd.get("top_services") else "—"
                        per_site_summary.append({
                            "site": _site_label(site),
                            "site_id": site,
                            "total_bytes": ps_total_bytes,
                            "total_mbps": ps_mbps,
                            "top_app": top_app,
                            "sessions": ps_sessions,
                        })
                        total_throughput_bytes += ps_total_bytes

                    if sd.get("top_services"):
                        max_val = max(
                            s["total_bytes"] for s in sd["top_services"][:10]
                        ) if sd["top_services"] else 1
                        site_dict["top_services"] = [
                            {
                                "label": s["service_name"],
                                "value": s["total_bytes"],
                                "pct": round(s["total_bytes"] / max_val * 100, 1)
                                if max_val else 0,
                                "color": CHART_COLORS[i % len(CHART_COLORS)],
                            }
                            for i, s in enumerate(sd["top_services"][:10])
                        ]
                        labels = [s["service_name"] for s in sd["top_services"][:10]]
                        values = [s["total_bytes"] for s in sd["top_services"][:10]]
                        charts[f"inbound_services_{site}"] = await _run_chart(
                            render_bar_chart, labels, values,
                            title=f"Top Inbound Services — {_site_label(site)}", xlabel="Bytes",
                        )

                    if sd.get("top_src_as_org"):
                        max_val = max(
                            a["total_bytes"] for a in sd["top_src_as_org"][:10]
                        ) if sd["top_src_as_org"] else 1
                        site_dict["top_client_as"] = [
                            {
                                "label": a["org_name"],
                                "value": a["total_bytes"],
                                "pct": round(a["total_bytes"] / max_val * 100, 1)
                                if max_val else 0,
                                "color": CHART_COLORS[i % len(CHART_COLORS)],
                            }
                            for i, a in enumerate(sd["top_src_as_org"][:10])
                        ]

                    if sd.get("top_src_as_country"):
                        max_val = max(
                            c["total_bytes"] for c in sd["top_src_as_country"][:10]
                        ) if sd["top_src_as_country"] else 1
                        site_dict["top_countries"] = [
                            {
                                "label": c["country"],
                                "value": c["total_bytes"],
                                "pct": round(c["total_bytes"] / max_val * 100, 1)
                                if max_val else 0,
                                "color": CHART_COLORS[i % len(CHART_COLORS)],
                            }
                            for i, c in enumerate(sd["top_src_as_country"][:10])
                        ]

                    if sd.get("top_servers"):
                        max_val = max(
                            s["total_bytes"] for s in sd["top_servers"][:10]
                        ) if sd["top_servers"] else 1
                        site_dict["top_servers"] = [
                            {
                                "label": s["ip"],
                                "value": s["total_bytes"],
                                "pct": round(s["total_bytes"] / max_val * 100, 1)
                                if max_val else 0,
                                "color": CHART_COLORS[i % len(CHART_COLORS)],
                            }
                            for i, s in enumerate(sd["top_servers"][:10])
                        ]

                    if sd.get("protocol_dist"):
                        labels = [p["protocol"] for p in sd["protocol_dist"][:10]]
                        values = [p["total_bytes"] for p in sd["protocol_dist"][:10]]
                        charts[f"inbound_protocol_{site}"] = await _run_chart(
                            render_bar_chart, labels, values,
                            title=f"Inbound Protocol Distribution — {_site_label(site)}",
                            xlabel="Bytes",
                        )

                    if sd.get("egress_breakdown"):
                        labels = [e["interface"] for e in sd["egress_breakdown"][:10]]
                        values = [e["total_bytes"] for e in sd["egress_breakdown"][:10]]
                        charts[f"inbound_egress_{site}"] = await _run_chart(
                            render_bar_chart, labels, values,
                            title=f"Inbound Egress Interface — {_site_label(site)}",
                            xlabel="Bytes",
                        )

                    if site_dict:
                        # Attach per-site chart strings from the charts dict
                        prot_chart = charts.pop(f"inbound_protocol_{site}", None)
                        if prot_chart:
                            site_dict["protocol_distribution"] = prot_chart
                        egr_chart = charts.pop(f"inbound_egress_{site}", None)
                        if egr_chart:
                            site_dict["egress_breakdown"] = egr_chart
                        inbound_sites[_site_label(site)] = site_dict

                except Exception as exc:
                    logger.error("R-05 site %s failed: %s", site, exc)

            if per_site_summary:
                inbound["per_site_summary"] = per_site_summary
                inbound["total_throughput_bytes"] = total_throughput_bytes

            if inbound_sites:
                inbound["sites"] = inbound_sites

            # ── Per-site throughput timeline charts (R-08 only) ──
            if report_type == "R-08" and inbound_sites:
                bucket_sec = _auto_bucket_seconds(gte_ms, lte_ms)
                for site in site_list:
                    sl = _site_label(site)
                    sdict = inbound_sites.get(sl)
                    if not sdict:
                        continue
                    try:
                        chart_res = await ti_qb.flow_chart(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            bucket_seconds=bucket_sec, path_filter="inbound-vip",
                        )
                        tp_mbps = _compute_throughput_timeline(
                            chart_res.get("chart_data", []), bucket_sec,
                        )
                        if tp_mbps:
                            sdict["throughput_timeline"] = await _run_chart(
                                render_timeseries_chart, tp_mbps,
                                title=f"Inbound Throughput Over Time — {sl}",
                                ylabel="Throughput (Mbps)", y_key="mbps",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )
                    except Exception as exc:
                        logger.debug("R-08 per-site inbound throughput chart failed for %s: %s", site, exc)

            # Track sites with no inbound data for "tidak tersedia" message
            had_data = set(inbound_sites.keys())
            if per_site_summary:
                had_data |= {ps["site"] for ps in per_site_summary}
            no_data = []
            for s in site_list:
                label = _site_label(s)
                if label not in had_data:
                    no_data.append(label)
            if no_data:
                inbound["no_data_sites"] = no_data

        except Exception as exc:
            logger.error("R-05 data fetch failed: %s", exc, exc_info=True)

        context["report_data"]["traffic_inbound"] = inbound

    # ── R-06: Traffic Internal ──────────────────────────────────────
    if report_type in ("R-06", "R-07", "R-08") and (not sections or "traffic_internal" in sections or report_type in ("R-07", "R-08")):
        internal: dict[str, Any] = {}
        internal_sites: dict[str, Any] = {}
        try:
            from app.opensearch import traffic_internal as tint_qb

            # Per-path Throughput Timelines — inter-site and intra-lan separately
            bucket_seconds = _auto_bucket_seconds(gte_ms, lte_ms)
            for path, label in [("inter-site", "Inter-Site"), ("intra-lan", "Intra-LAN")]:
                try:
                    site = site_list[0] if site_list else DEFAULT_SITES[0]
                    chart_res = await tint_qb.flow_chart(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        site_name=site, bucket_seconds=bucket_seconds,
                        traffic_path=path,
                    )
                    tp_mbps = _compute_throughput_timeline(
                        chart_res.get("chart_data", []), bucket_seconds,
                    )
                    if tp_mbps:
                        internal[f"throughput_timeline_{path.replace('-', '_')}"] = await _run_chart(
                            render_timeseries_chart, tp_mbps,
                            title=f"{label} Throughput Over Time",
                            ylabel="Throughput (Mbps)", y_key="mbps",
                            tz=ZoneInfo("Asia/Jakarta"),
                        )
                except Exception as exc:
                    logger.debug(f"R-06 {path} throughput timeline failed: %s", exc)

            # Keep combined timeline for backward compat
            try:
                chart_res = await tint_qb.flow_chart(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                    site_name=site_list[0] if site_list else DEFAULT_SITES[0],
                    bucket_seconds=bucket_seconds, traffic_path="all",
                )
                tp_mbps = _compute_throughput_timeline(chart_res.get("chart_data", []), bucket_seconds)
                if tp_mbps:
                    internal["throughput_timeline"] = await _run_chart(
                        render_timeseries_chart, tp_mbps,
                        title="Internal Throughput Over Time",
                        ylabel="Throughput (Mbps)", y_key="mbps",
                        tz=ZoneInfo("Asia/Jakarta"),
                    )
            except Exception as exc:
                logger.debug("R-06 combined throughput timeline failed: %s", exc)

            duration_s = max((lte_ms - gte_ms) / 1000.0, 1.0)
            per_site_summary = []
            total_throughput_bytes = 0

            for site in site_list:
                try:
                    site_dict: dict[str, Any] = {}

                    # Per-site summary — combined (all paths) for the global
                    # KPI cards / per-site summary table at the bottom.
                    sd_all = await tint_qb.flow_summary(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                        traffic_path="all",
                    )

                    ps_total_bytes = int(sd_all.get("total_bytes", 0) or 0)
                    ps_sessions = int(sd_all.get("total_sessions", 0) or 0)
                    if ps_total_bytes > 0:
                        ps_mbps = round((ps_total_bytes * 8) / duration_s / 1_000_000, 2) if duration_s else 0
                        top_app = sd_all.get("top_services", [{}])[0].get("service_name", "—") if sd_all.get("top_services") else "—"
                        per_site_summary.append({
                            "site": _site_label(site),
                            "site_id": site,
                            "total_bytes": ps_total_bytes,
                            "total_mbps": ps_mbps,
                            "top_app": top_app,
                            "sessions": ps_sessions,
                        })
                        total_throughput_bytes += ps_total_bytes

                    # Per-path breakdown: fetch INTER-SITE and INTRA-LAN
                    # separately, store under site_dict[path] so the template
                    # can render two distinct sections per site.
                    def _top_services_from(sd: dict) -> list[dict]:
                        if not sd.get("top_services"):
                            return []
                        max_val = max(
                            s["total_bytes"] for s in sd["top_services"][:10]
                        ) if sd["top_services"] else 1
                        return [
                            {
                                "label": s["service_name"],
                                "value": s["total_bytes"],
                                "pct": round(s["total_bytes"] / max_val * 100, 1) if max_val else 0,
                                "color": CHART_COLORS[i % len(CHART_COLORS)],
                            }
                            for i, s in enumerate(sd["top_services"][:10])
                        ]

                    # ① Inter-Site (traffic.path = "inter-site") — listed FIRST
                    try:
                        sd_inter = await tint_qb.flow_summary(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            traffic_path="inter-site",
                        )
                        inter_bytes = int(sd_inter.get("total_bytes", 0) or 0)
                        site_dict["inter_site"] = {
                            "total_bytes": inter_bytes,
                            "total_sessions": int(sd_inter.get("total_sessions", 0) or 0),
                            "top_services": _top_services_from(sd_inter),
                        }
                    except Exception as exc:
                        logger.debug("R-06 inter-site fetch failed for %s: %s", site, exc)
                        site_dict["inter_site"] = {"total_bytes": 0, "total_sessions": 0, "top_services": []}

                    # ② Intra-LAN (traffic.path = "intra-lan") — listed SECOND
                    try:
                        sd_intra = await tint_qb.flow_summary(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            traffic_path="intra-lan",
                        )
                        intra_bytes = int(sd_intra.get("total_bytes", 0) or 0)
                        site_dict["intra_lan"] = {
                            "total_bytes": intra_bytes,
                            "total_sessions": int(sd_intra.get("total_sessions", 0) or 0),
                            "top_services": _top_services_from(sd_intra),
                        }
                    except Exception as exc:
                        logger.debug("R-06 intra-lan fetch failed for %s: %s", site, exc)
                        site_dict["intra_lan"] = {"total_bytes": 0, "total_sessions": 0, "top_services": []}

                    if site_dict:
                        internal_sites[_site_label(site)] = site_dict

                except Exception as exc:
                    logger.error("R-06 site %s failed: %s", site, exc)

            if internal_sites:
                internal["sites"] = internal_sites

            # ── Per-site throughput timeline charts (R-08 only) ──
            # NOTE: Generate SEPARATE charts for Inter-Site and Intra-LAN traffic paths
            if report_type == "R-08" and internal_sites:
                bucket_sec = _auto_bucket_seconds(gte_ms, lte_ms)
                for site in site_list:
                    sl = _site_label(site)
                    sdict = internal_sites.get(sl)
                    if not sdict:
                        continue
                    try:
                        # Combined internal throughput (all traffic paths)
                        chart_res = await tint_qb.flow_chart(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            bucket_seconds=bucket_sec, traffic_path="all",
                        )
                        tp_mbps = _compute_throughput_timeline(
                            chart_res.get("chart_data", []), bucket_sec,
                        )
                        if tp_mbps:
                            sdict["throughput_timeline"] = await _run_chart(
                                render_timeseries_chart, tp_mbps,
                                title=f"Internal Throughput Over Time — {sl}",
                                ylabel="Throughput (Mbps)", y_key="mbps",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )

                        # Inter-Site throughput timeline
                        chart_res_inter = await tint_qb.flow_chart(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            bucket_seconds=bucket_sec, traffic_path="inter-site",
                        )
                        tp_inter = _compute_throughput_timeline(
                            chart_res_inter.get("chart_data", []), bucket_sec,
                        )
                        if tp_inter and "inter_site" in sdict:
                            sdict["inter_site"]["throughput_timeline"] = await _run_chart(
                                render_timeseries_chart, tp_inter,
                                title=f"Inter-Site Throughput — {sl}",
                                ylabel="Throughput (Mbps)", y_key="mbps",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )

                        # Intra-LAN throughput timeline
                        chart_res_intra = await tint_qb.flow_chart(
                            gte_ms=gte_ms, lte_ms=lte_ms, site_name=site,
                            bucket_seconds=bucket_sec, traffic_path="intra-lan",
                        )
                        tp_intra = _compute_throughput_timeline(
                            chart_res_intra.get("chart_data", []), bucket_sec,
                        )
                        if tp_intra and "intra_lan" in sdict:
                            sdict["intra_lan"]["throughput_timeline"] = await _run_chart(
                                render_timeseries_chart, tp_intra,
                                title=f"Intra-LAN Throughput — {sl}",
                                ylabel="Throughput (Mbps)", y_key="mbps",
                                tz=ZoneInfo("Asia/Jakarta"),
                            )
                    except Exception as exc:
                        logger.debug("R-08 per-site internal throughput chart failed for %s: %s", site, exc)

            if per_site_summary:
                internal["per_site_summary"] = per_site_summary
                internal["total_throughput_bytes"] = total_throughput_bytes

        except Exception as exc:
            logger.error("R-06 data fetch failed: %s", exc, exc_info=True)

        context["report_data"]["traffic_internal"] = internal

    # ── R-07: Executive Summary ─────────────────────────────────────
    if report_type in ("R-07", "R-08") and (not sections or "executive_summary" in sections):
        summary: dict[str, Any] = {}
        try:
            to = context.get("report_data", {}).get("traffic_overview", {})
            ru = context.get("report_data", {}).get("resource_usage", {})
            vu = context.get("report_data", {}).get("vpn_users", {})
            sd = context.get("report_data", {}).get("sdwan_sla", {})

            # ── 1. KPI Cards (Global Summary) ──────────────────────────────
            total_bytes = to.get("total_throughput_bytes", 0)
            summary["total_throughput_bytes"] = total_bytes
            summary["total_throughput_human"] = bytes_human(total_bytes)

            vpn_total = vu.get("total_vpn_count", 0)
            summary["active_vpn_sessions"] = vpn_total

            summary["device_health"] = {
                "total": ru.get("device_count", 0),
                "healthy": ru.get("healthy_count", 0),
                "degraded": ru.get("degraded_count", 0),
            }
            summary["active_alerts"] = 0

            sla_summaries = sd.get("sla_summary", [])

            # ── SD-WAN Health Detail ───────────────────────────────────────
            if sla_summaries:
                summary["sdwan_health"] = [
                    {
                        "site": s.get("site_id", ""),
                        "link_name": s.get("link", ""),
                        "status": s.get("status", "UP"),
                        "latency": s.get("avg_latency", 0),
                        "jitter": s.get("avg_jitter", 0),
                        "loss_pct": s.get("avg_loss_pct", 0),
                    }
                    for s in sla_summaries
                ]
                met = sum(1 for s in sla_summaries if s.get("sla_compliance") == "Met")
                summary["sla_compliance_pct"] = round(met / len(sla_summaries) * 100, 1)
            else:
                summary["sla_compliance_pct"] = 100.0

            # ── Top Applications ────────────────────────────────────────────
            top_apps = to.get("top_applications", [])
            if top_apps:
                summary["top_applications"] = [
                    {"app": a["label"], "bytes": a["value"]}
                    for a in top_apps[:5]
                ]

            # ── Throughput Timeline ─────────────────────────────────────────
            timeline = to.get("throughput_timeline")
            if timeline:
                summary["throughput_timeline"] = timeline

            # ── 2. Per-Site Status Matrix ───────────────────────────────────
            inbound_data = context.get("report_data", {}).get("traffic_inbound", {})
            internal_data = context.get("report_data", {}).get("traffic_internal", {})

            per_site_status = []
            for site in site_list:
                site_label = _site_label(site)
                site_status: dict[str, Any] = {
                    "site": site_label,
                    "internet": None,
                    "inbound": None,
                    "internal": None,
                    "vpn": None,
                    "sdwan": None,
                }

                # Internet traffic (from overview per_site_summary)
                overview_sites = to.get("per_site_summary", [])
                overview_match = next(
                    (s for s in overview_sites if s and s.get("site") == site_label),
                    None,
                )
                if overview_match and overview_match.get("total_bytes"):
                    site_status["internet"] = overview_match["total_bytes"]

                # Inbound (hanya DC/DRC, Office=None)
                inbound_sites = inbound_data.get("per_site_summary", [])
                inbound_match = next(
                    (s for s in inbound_sites if s and s.get("site") == site_label),
                    None,
                )
                if inbound_match and inbound_match.get("total_bytes"):
                    site_status["inbound"] = inbound_match["total_bytes"]

                # Internal traffic (inter-site + intra-lan combined)
                internal_sites = internal_data.get("per_site_summary", [])
                internal_match = next(
                    (s for s in internal_sites if s and s.get("site") == site_label),
                    None,
                )
                if internal_match and internal_match.get("total_bytes"):
                    site_status["internal"] = internal_match["total_bytes"]

                # VPN count per site (SSL=DC, IPsec=DRC, Office=None)
                if site_label == "DC":
                    ssl = vu.get("ssl_vpn_users", {})
                    if ssl.get("active_count"):
                        site_status["vpn"] = ssl["active_count"]
                elif site_label == "DRC":
                    ipsec = vu.get("ipsec_vpn_users", {})
                    if ipsec.get("active_count"):
                        site_status["vpn"] = ipsec["active_count"]

                # SD-WAN status (up/partial/down per site)
                sdwan_links = summary.get("sdwan_health") or []
                site_links = [l for l in sdwan_links if l.get("site") == site_label]
                if len(site_links) == 0:
                    site_status["sdwan"] = None
                elif all(l.get("status", "").upper() == "UP" for l in site_links):
                    site_status["sdwan"] = "up"
                elif any(l.get("status", "").upper() == "DOWN" for l in site_links):
                    site_status["sdwan"] = "down"
                else:
                    site_status["sdwan"] = "partial"

                per_site_status.append(site_status)

            # ── Pandas: add computed columns + totals row ────────────────
            if per_site_status:
                df = pd.DataFrame(per_site_status)

                # Total traffic per site (sum of numeric traffic columns)
                for col in ["internet", "inbound", "internal"]:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype("int64")
                df["total_traffic"] = df["internet"] + df["inbound"] + df["internal"]

                # Traffic composition pct (avoid /0)
                df["internet_pct"] = df.apply(
                    lambda r: round(r["internet"] / r["total_traffic"] * 100, 1)
                    if r["total_traffic"] > 0 else 0, axis=1
                )
                df["inbound_pct"] = df.apply(
                    lambda r: round(r["inbound"] / r["total_traffic"] * 100, 1)
                    if r["total_traffic"] > 0 else 0, axis=1
                )
                df["internal_pct"] = df.apply(
                    lambda r: round(r["internal"] / r["total_traffic"] * 100, 1)
                    if r["total_traffic"] > 0 else 0, axis=1
                )

                # Totals row — compute real volume distribution
                tot_net = int(df["internet"].sum())
                tot_inb = int(df["inbound"].sum())
                tot_int = int(df["internal"].sum())
                tot_all = tot_net + tot_inb + tot_int
                totals = {
                    "site": "TOTAL",
                    "internet": tot_net,
                    "inbound": tot_inb,
                    "internal": tot_int,
                    "total_traffic": tot_all,
                    "internet_pct": round(tot_net / tot_all * 100, 1) if tot_all > 0 else 0,
                    "inbound_pct": round(tot_inb / tot_all * 100, 1) if tot_all > 0 else 0,
                    "internal_pct": round(tot_int / tot_all * 100, 1) if tot_all > 0 else 0,
                    "vpn": None,
                    "sdwan": None,
                }
                totals_df = pd.DataFrame([totals])

                # Convert back to list of dicts, append totals row
                df_with_totals = pd.concat([df, totals_df], ignore_index=True)
                # Replace 0 with None for cleaner template rendering (show — instead of 0 B)
                for col in ["internet", "inbound", "internal"]:
                    df_with_totals.loc[
                        (df_with_totals[col] == 0) & (df_with_totals["site"] != "TOTAL"),
                        col
                    ] = None

                summary["per_site_status"] = df_with_totals.to_dict(orient="records")

        except Exception as exc:
            logger.error("R-07 executive summary build failed: %s", exc, exc_info=True)

        context["report_data"]["executive_summary"] = summary

    # ── R-09 / R-08: Interface Bandwidth ─────────────────────────────
    # R-09: summary + charts + detail table (2 queries/site: table + chart interval)
    # R-08: summary + charts only, no detail table (1 query/site: chart interval)
    # Q-07: single query per interval returns all 4 interfaces via terms agg.
    if report_type in ("R-09", "R-08") and (not sections or "interface_bandwidth" in sections or report_type == "R-08"):
        ibw: dict[str, Any] = {}
        try:
            from app.opensearch import interface_stats as iface_qb
            from app.api.interface_stats import _compute_throughput_timeline as _iface_throughput_timeline

            is_r09 = report_type == "R-09"
            tbl_interval = table_interval or "1h"
            tbl_interval_seconds = _interval_to_seconds(tbl_interval)
            chart_interval = _auto_interval_str(gte_ms, lte_ms)
            chart_interval_seconds = _interval_to_seconds(chart_interval)

            summary_rows: list[dict] = []
            detail_rows: list[dict] = []
            iface_charts: dict[str, str] = {}

            for site in site_list:
                site_label = _site_label(site)
                iface_labels = iface_qb.SITE_IFINDEX_MAP.get(site, {})
                sort_order = iface_qb.SITE_IFACE_SORT_ORDER.get(site, {})

                # R-09: 2 queries (table + chart). R-08: 1 query (chart only, reused for summary).
                if is_r09:
                    tbl_result = await iface_qb.interface_stats_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        site_name=site, interval=tbl_interval,
                    )
                    tbl_aggs = tbl_result.get("aggregations", {})
                    chart_result = await iface_qb.interface_stats_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        site_name=site, interval=chart_interval,
                    )
                    chart_aggs = chart_result.get("aggregations", {})
                    summary_interval_seconds = tbl_interval_seconds
                    summary_buckets = tbl_aggs
                else:
                    # R-08: single query at chart interval, used for both summary and charts
                    chart_result = await iface_qb.interface_stats_timeline(
                        gte_ms=gte_ms, lte_ms=lte_ms,
                        site_name=site, interval=chart_interval,
                    )
                    chart_aggs = chart_result.get("aggregations", {})
                    tbl_aggs = chart_aggs
                    summary_interval_seconds = chart_interval_seconds
                    summary_buckets = chart_aggs

                chart_iface_buckets = {
                    cb["key"]: cb for cb in chart_aggs.get("by_interface", {}).get("buckets", [])
                }

                iface_buckets = sorted(
                    summary_buckets.get("by_interface", {}).get("buckets", []),
                    key=lambda b: sort_order.get(b["key"], 99),
                )

                for iface_bucket in iface_buckets:
                    if_index = iface_bucket["key"]
                    label = iface_labels.get(if_index, f"Interface {if_index}")
                    time_buckets = iface_bucket.get("by_time", {}).get("buckets", [])

                    # Throughput at summary interval
                    timeline, _, _, _ = _iface_throughput_timeline(
                        time_buckets, interval_seconds=summary_interval_seconds, lte_ms=lte_ms
                    )

                    # Speed and oper_status from latest non-null bucket
                    speed_mbps = None
                    oper_status = None
                    for bucket in reversed(time_buckets):
                        sv = bucket.get("speed_mbps", {}).get("value")
                        ov = bucket.get("oper_status", {}).get("value")
                        if sv is not None:
                            speed_mbps = int(sv)
                        if ov is not None:
                            oper_status = int(ov)
                        if speed_mbps is not None or oper_status is not None:
                            break

                    # Summary: avg/peak from timeline
                    in_vals = [pt.in_mbps for pt in timeline if pt.in_mbps is not None]
                    out_vals = [pt.out_mbps for pt in timeline if pt.out_mbps is not None]
                    avg_in = round(sum(in_vals) / len(in_vals), 2) if in_vals else 0.0
                    avg_out = round(sum(out_vals) / len(out_vals), 2) if out_vals else 0.0
                    peak_in = round(max(in_vals), 2) if in_vals else 0.0
                    peak_out = round(max(out_vals), 2) if out_vals else 0.0

                    summary_rows.append({
                        "site": site_label,
                        "interface": label,
                        "speed_mbps": speed_mbps,
                        "status": "UP" if oper_status == 1 else "DOWN" if oper_status else "—",
                        "avg_in_mbps": avg_in,
                        "avg_out_mbps": avg_out,
                        "peak_in_mbps": peak_in,
                        "peak_out_mbps": peak_out,
                    })

                    # Detail table: R-09 only, one row per interval bucket
                    if is_r09:
                        for pt in timeline:
                            if pt.in_mbps is None and pt.out_mbps is None:
                                continue
                            tz = ZoneInfo("Asia/Jakarta")
                            start_dt = datetime.fromtimestamp(pt.timestamp / 1000, tz=timezone.utc).astimezone(tz)
                            end_dt = start_dt + timedelta(seconds=tbl_interval_seconds)
                            if start_dt.date() == end_dt.date():
                                ts_str = f"{start_dt:%d %b %H:%M} — {end_dt:%H:%M}"
                            else:
                                ts_str = f"{start_dt:%d %b %H:%M} — {end_dt:%d %b %H:%M}"
                            detail_rows.append({
                                "time_range": ts_str,
                                "site": site_label,
                                "interface": label,
                                "avg_in_mbps": round(pt.in_mbps or 0, 2),
                                "avg_out_mbps": round(pt.out_mbps or 0, 2),
                            })

                    # Chart: use chart-interval data for this interface (already fetched)
                    cb = chart_iface_buckets.get(if_index)
                    if cb:
                        ctb = cb.get("by_time", {}).get("buckets", [])
                        c_timeline, _, _, _ = _iface_throughput_timeline(
                            ctb, interval_seconds=chart_interval_seconds, lte_ms=lte_ms
                        )
                        chart_data = []
                        for pt in c_timeline:
                            if pt.in_mbps is not None:
                                chart_data.append({"timestamp": pt.timestamp, "protocol": "In", "value": pt.in_mbps})
                            if pt.out_mbps is not None:
                                chart_data.append({"timestamp": pt.timestamp, "protocol": "Out", "value": pt.out_mbps})
                        if chart_data:
                            chart_key = f"iface_{site_label}_{label}"
                            iface_charts[chart_key] = await _run_chart(
                                render_timeseries_chart, chart_data,
                                title=f"{site_label} — {label} Bandwidth",
                                ylabel="Mbps", series_key="protocol",
                                width=800, height=300,
                                tz=ZoneInfo("Asia/Jakarta"),
                            )

            ibw["summary"] = summary_rows
            if is_r09:
                ibw["detail_table"] = detail_rows
                ibw["table_interval"] = tbl_interval
            ibw["charts"] = iface_charts

        except Exception as exc:
            logger.error("R-09 interface bandwidth fetch failed: %s", exc, exc_info=True)

        context["report_data"]["interface_bandwidth"] = ibw

    # ── R-10: Device Availability ───────────────────────────────────
    if report_type == "R-10" and (not sections or "device_availability" in sections):
        from app.opensearch import device_uptime as du

        # R-10 carries its SLA window in table_interval (24h/7d/30d/90d/365d),
        # NOT the report's generic range — availability is a period concept.
        window = table_interval if table_interval in du.WINDOW_SECONDS else "24h"
        da_sites: list[dict[str, Any]] = []
        for site in site_list:
            try:
                result = await du.device_availability(site_name=site, window=window)
            except Exception as exc:
                logger.error("R-10 device availability fetch failed for %s: %s", site, exc, exc_info=True)
                continue
            summary = result.get("summary", {})
            devices = []
            for d in result.get("devices", []):
                devices.append({
                    "hostname": d.get("hostname", "—"),
                    "vendor": d.get("vendor", "—"),
                    "status": d.get("status", "—"),
                    "availability_pct": d.get("availability_pct"),
                    "uptime_human": d.get("uptime_human_long", "—"),
                    "booted": format_time_ms(d["boot_time_ms"]) if d.get("boot_time_ms") else "—",
                    "reboot_count": d.get("reboot_count", 0),
                    "downtime_human": du.format_uptime_short(d.get("total_downtime_seconds", 0)),
                    "wrap_risk": d.get("wrap_risk", False),
                    "partial_history": d.get("partial_history", False),
                })
            gaps = [
                {
                    "start": format_time_ms(g["start_ms"]),
                    "end": format_time_ms(g["end_ms"]),
                    "duration": du.format_uptime_short(g["duration_seconds"]),
                }
                for g in summary.get("collector_gaps", [])
            ]
            da_sites.append({
                "site_label": _site_label(site),
                "summary": summary,
                "devices": devices,
                "collector_gaps": gaps,
                "history_sufficient": summary.get("history_sufficient", True),
            })
        context["report_data"]["device_availability"] = {"window": window, "sites": da_sites}

    # ── R-11: Network Device Interface Report ───────────────────────
    if report_type == "R-11" and (not sections or "device_interfaces" in sections):
        from app.opensearch import network_devices as nd

        # Snapshot: current interface status + current traffic rate (when the report is
        # generated), not the whole report range — "current/last speed traffic". The
        # selected report range is shown as the period in the header.
        snap_gte, snap_lte = nd.current_window()
        want = set(devices or [])  # source_ips; empty = all devices in the selected sites
        try:
            roster = await nd.collect_devices(snap_gte, snap_lte)
        except Exception as exc:
            logger.error("R-11 collect_devices failed: %s", exc, exc_info=True)
            roster = []
        # roster d["site"] is the short label (DC/DRC/Office); site_list is canonical.
        want_labels = {_site_label(s) for s in site_list}
        selected = [
            d for d in roster
            if d.get("site") in want_labels and (not want or d.get("source_ip") in want)
        ]
        mappings = {
            d["source_ip"]: [i["if_name"] for i in d.get("interfaces", [])]
            for d in selected if d.get("source_ip")
        }
        try:
            live = await nd.topology_live(mappings, snap_gte, snap_lte) if mappings else {}
        except Exception as exc:
            logger.error("R-11 topology_live failed: %s", exc, exc_info=True)
            live = {}

        def _fmt_link_speed(mbps: int | None) -> str:
            if not mbps or mbps <= 0:
                return "—"
            return f"{mbps / 1000:g} Gbps" if mbps >= 1000 else f"{mbps} Mbps"

        dev_blocks: list[dict[str, Any]] = []
        for d in selected:
            liface = (live.get(d["source_ip"], {}) or {}).get("interfaces", {})
            rows = []
            for i in d.get("interfaces", []):
                tr = liface.get(i["if_name"], {})
                rows.append({
                    "name": i.get("if_name", "—"),
                    "description": i.get("description") or "—",
                    "admin": i.get("admin") or "—",
                    "oper": i.get("oper") or "—",
                    "state": i.get("state", ""),
                    "speed": _fmt_link_speed(i.get("speed_mbps")),
                    "in_mbps": round(float(tr.get("rx_mbps") or 0.0), 2),
                    "out_mbps": round(float(tr.get("tx_mbps") or 0.0), 2),
                })
            dev_blocks.append({
                "hostname": d.get("name") or d.get("source_ip", "—"),
                "source_ip": d.get("source_ip", "—"),
                "site_label": _site_label(d.get("site") or ""),
                "vendor": d.get("vendor", "—"),
                "online": d.get("online", False),
                "rows": rows,
            })
        context["report_data"]["device_interfaces"] = {
            "generated_at": format_time_ms(snap_lte),
            "devices": dev_blocks,
        }

    # ── R-12: Path Quality (MTR) ────────────────────────────────────
    if report_type == "R-12" and (not sections or "mtr_path_quality" in sections):
        from app.services.mtr_report import build_mtr_report

        # `devices` carries the picked MTR path ids for R-12 (empty = every path of the sites).
        try:
            context["report_data"]["mtr_path_quality"] = await build_mtr_report(
                site_list, gte_ms, lte_ms, series_ids=devices or None)
        except Exception as exc:
            logger.error("R-12 MTR report fetch failed: %s", exc, exc_info=True)

    # ── Attach all charts ───────────────────────────────────────────
    context["charts"] = {
        k: base64.b64encode(v).decode() if isinstance(v, bytes) else v
        for k, v in charts.items()
    }

    _inject_charts(context)

    return context


def _inject_charts(context: dict[str, Any]) -> None:
    """Move chart base64 strings from context['charts'] into report_data sub-sections."""
    rd = context.setdefault("report_data", {})
    chart_map = context.get("charts", {})

    to = rd.get("traffic_overview", {})
    for k in ("throughput_timeline", "protocol_distribution"):
        if k in chart_map:
            to[k] = chart_map.pop(k, None)
    if to:
        rd["traffic_overview"] = to

    ru = rd.get("resource_usage", {})
    if "cpu_timeline" in chart_map:
        ru["cpu_timeline"] = chart_map.pop("cpu_timeline", None)
    if "mem_timeline" in chart_map:
        ru["mem_timeline"] = chart_map.pop("mem_timeline", None)
    if "session_timeline" in chart_map:
        ru["session_timeline"] = chart_map.pop("session_timeline", None)
        ru["resource_timelines"] = {
            "cpu": ru.get("cpu_timeline"),
            "mem": ru.get("mem_timeline"),
            "sessions": ru.get("session_timeline"),
        }
    if ru:
        rd["resource_usage"] = ru

    vu = rd.get("vpn_users", {})
    if "vpn_timeline" in chart_map:
        vu["vpn_timeline"] = chart_map.pop("vpn_timeline", None)
    if "user_count_timeline" in chart_map:
        vu["user_count_timeline"] = chart_map.pop("user_count_timeline", None)
    if "bandwidth_detail" in chart_map:
        vu["bandwidth_detail"] = chart_map.pop("bandwidth_detail", None)
    if vu:
        rd["vpn_users"] = vu

    # R-09: interface bandwidth charts are stored directly in report_data
    ibw = rd.get("interface_bandwidth", {})
    if ibw.get("charts"):
        ibw["charts"] = {
            k: base64.b64encode(v).decode() if isinstance(v, bytes) else v
            for k, v in ibw["charts"].items()
        }
    if ibw:
        rd["interface_bandwidth"] = ibw

    context["charts"] = chart_map


def _render_vpn_bar_chart_internal(
    ssl_count: int = 0,
    ipsec_count: int = 0,
    width: int = 800,
    height: int = 400,
) -> str:
    """Render a grouped VPN user bar chart using Plotly."""
    labels = ["SSL VPN", "IPsec VPN"]
    values = [ssl_count, ipsec_count]
    colors = ["#10b981", "#2563eb"]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=labels, y=values,
        marker_color=colors,
        text=[str(v) for v in values],
        textposition="outside",
        textfont=dict(size=12, color="#1e293b"),
        width=0.5,
    ))
    fig.update_layout(
        title=dict(text="Active VPN Users", font=dict(size=13), x=0.5),
        yaxis=dict(title="Users", title_font=dict(size=10)),
        margin=dict(l=10, r=20, t=40, b=20),
        height=height,
        font=dict(family="Arial, sans-serif"),
        hovermode=False,
    )
    return _fig_to_b64(fig, width=width, height=height)


# ══════════════════════════════════════════════════════════════════════════
# 4. RENDERER FUNCTIONS (HTML & PDF)
# ══════════════════════════════════════════════════════════════════════════

def _render_template(context: dict[str, Any]) -> str:
    """Render the Jinja2 template with the given context. Returns HTML string."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=True,
    )
    template = env.get_template("report_base.html")
    return template.render(**context)


def generate_html(context: dict[str, Any], output_path: Path) -> Path:
    """Render and write HTML report. Returns output path."""
    html = _render_template(context)
    output_path.write_text(html, encoding="utf-8")
    logger.info("HTML report written: %s", output_path)
    return output_path


def generate_pdf(context: dict[str, Any], output_path: Path) -> Path:
    """
    Render template to HTML, convert to PDF via WeasyPrint.
    Returns output path.
    """
    html = _render_template(context)
    html_path = output_path.with_suffix(".html.tmp")
    html_path.write_text(html, encoding="utf-8")
    try:
        HTML(filename=str(html_path)).write_pdf(str(output_path))
        logger.info("PDF report written: %s", output_path)
    finally:
        if html_path.exists():
            html_path.unlink()
    return output_path


def _generate_docx(context: dict, output_path: Path) -> None:
    """Delegate DOCX generation to the existing DOCX generator."""
    from app.services.docx_generator import generate_docx_report
    generate_docx_report(context, output_path)


# ══════════════════════════════════════════════════════════════════════════
# 5. MULTI-SITE REPORT GENERATION
# ══════════════════════════════════════════════════════════════════════════

def _report_title(report_type: str) -> str:
    mapping = {
        "R-01": "Traffic Internet",
        "R-02": "Resource Usage Report",
        "R-03": "Active VPN Users Report",
        "R-04": "SD-WAN SLA Report",
        "R-05": "Traffic Inbound Report",
        "R-06": "Traffic Internal Report",
        "R-07": "Executive Summary Report",
        "R-08": "All-in-One Network Observability Report",
        "R-09": "Interface Bandwidth Usage Report",
        "R-10": "Device Availability Report",
        "R-11": "Network Device Interface Report",
        "R-12": "Path Quality Report (MTR)",
    }
    return mapping.get(report_type, "NOD Report")


async def _generate_multi_site_report(job, sites_ordered: list[str], gte_ms: int, lte_ms: int) -> str:
    """
    Generate a multi-site report: one page per site, concatenated
    with page breaks between. Each site gets its own data fetch
    scoped to that site.
    """
    html_parts = []

    for i, site in enumerate(sites_ordered):
        logger.info("Generating page %d/%d: site=%s", i + 1, len(sites_ordered), site)

        site_context = await build_report_context(
            report_type=job.report_type,
            gte_ms=gte_ms,
            lte_ms=lte_ms,
            sites=[site],
            sections=job.sections,
            table_interval=getattr(job, "table_interval", None),
            sla_thresholds=getattr(job, "sla_thresholds", None),
            devices=getattr(job, "devices", None),
        )

        # Metadata
        site_context["report_title"] = _report_title(job.report_type)
        site_context["generated_at"] = format_time_ms(
            int(datetime.now(timezone.utc).timestamp() * 1000)
        )
        site_context["generated_by"] = str(job.created_by)
        site_context["job_id"] = str(job.id)
        site_context["report_type"] = job.report_type
        site_context["active_sections"] = job.sections
        site_context["site_name"] = _site_label(site)
        site_context["site_id"] = site
        site_context["is_first_page"] = (i == 0)
        site_context["total_sites"] = len(sites_ordered)
        site_context["page_number"] = i + 1

        html_parts.append(_render_template(site_context))

    # Concatenate with page break between each site page
    # But also ensure the first page doesn't have a leading page break
    full_html_parts = []
    for idx, part in enumerate(html_parts):
        if idx == 0:
            # Insert a site-nav bar after the body tag of the first page
            # and let the template handle individual page breaks
            full_html_parts.append(part)
        else:
            # For subsequent pages, inject a page break div before the content
            # Insert after <body> to avoid breaking <html>/<head> structure
            body_tag = "<body>"
            body_idx = part.find(body_tag)
            if body_idx >= 0:
                insert_pos = body_idx + len(body_tag)
                full_html_parts.append(
                    part[:insert_pos] +
                    '<div class="page-break"></div>\n<div class="site-nav">'
                    f'<span>Site: {_site_label(sites_ordered[idx])} ({idx+1}/{len(sites_ordered)})</span>'
                    '</div>' +
                    part[insert_pos:]
                )
            else:
                full_html_parts.append(
                    f'<div class="page-break"></div>\n{part}'
                )

    full_html = "".join(full_html_parts)
    return full_html


async def generate_report(job) -> str:
    """
    High-level entry point called by FastAPI background task.
    Fetches data, builds context, renders template, generates output file.

    Multi-site: If more than one site is selected, generates one page per
    site in order DC → DRC → Office, with page breaks between.
    """
    gte_ms = int(job.time_range_start.timestamp() * 1000)
    lte_ms = int(job.time_range_end.timestamp() * 1000)

    sites_ordered = _ordered_sites(job.sites)

    if len(sites_ordered) > 1 and job.report_type != "R-08":
        # Multi-site: generate one page per site
        full_html = await _generate_multi_site_report(job, sites_ordered, gte_ms, lte_ms)

        # Select output path and write
        output_path = REPORT_DIR / f"{job.id}.{job.output_format}"

        match job.output_format:
            case "html":
                output_path.write_text(full_html, encoding="utf-8")
                logger.info("Multi-site HTML report written: %s", output_path)
            case "pdf":
                html_path = output_path.with_suffix(".html.tmp")
                html_path.write_text(full_html, encoding="utf-8")
                try:
                    HTML(filename=str(html_path)).write_pdf(str(output_path))
                    logger.info("Multi-site PDF report written: %s", output_path)
                finally:
                    if html_path.exists():
                        html_path.unlink()
            case "docx":
                # For DOCX, we build a single context that has all sites
                # and rely on the template to handle
                context = await build_report_context(
                    report_type=job.report_type,
                    gte_ms=gte_ms,
                    lte_ms=lte_ms,
                    sites=sites_ordered,
                    table_interval=getattr(job, "table_interval", None),
                    sla_thresholds=getattr(job, "sla_thresholds", None),
                    sections=job.sections,
                    devices=getattr(job, "devices", None),
                )
                _apply_metadata(context, job)
                _generate_docx(context, output_path)
            case _:
                raise ValueError(f"Unsupported output format: {job.output_format}")

        return str(output_path)

    # Single-site (or R-08 All-in-One): standard generation
    context = await build_report_context(
        report_type=job.report_type,
        gte_ms=gte_ms,
        lte_ms=lte_ms,
        sites=sites_ordered,
        sections=job.sections,
        table_interval=getattr(job, "table_interval", None),
        sla_thresholds=getattr(job, "sla_thresholds", None),
        devices=getattr(job, "devices", None),
    )

    _apply_metadata(context, job)

    output_path = REPORT_DIR / f"{job.id}.{job.output_format}"

    match job.output_format:
        case "html":
            generate_html(context, output_path)
        case "pdf":
            generate_pdf(context, output_path)
        case "docx":
            _generate_docx(context, output_path)
        case _:
            raise ValueError(f"Unsupported output format: {job.output_format}")

    return str(output_path)


def _apply_metadata(context: dict[str, Any], job) -> None:
    """Apply standard metadata fields to a context dict."""
    context["report_title"] = _report_title(job.report_type)
    context["generated_at"] = format_time_ms(
        int(datetime.now(timezone.utc).timestamp() * 1000)
    )
    context["generated_by"] = str(job.created_by)
    context["job_id"] = str(job.id)
    context["report_type"] = job.report_type
    context["active_sections"] = job.sections
    sites = _ordered_sites(job.sites)
    context["site_name"] = ", ".join(_site_label(s) for s in sites) if len(sites) > 1 else _site_label(sites[0])
    context["site_id"] = sites[0] if sites else ""
    context["is_first_page"] = True
    context["total_sites"] = len(sites)
    context["page_number"] = 1
