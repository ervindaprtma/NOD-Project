"""
Alert Engine (FR-08).
APScheduler-based polling that evaluates alert rules against OpenSearch,
manages state machine (INACTIVE → PENDING → FIRING → RESOLVED),
and dispatches notifications.

P1: msearch batching — rules are grouped by (data_source, site, eval_window)
so one OpenSearch query serves N rules instead of N queries.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time as _time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, text

from app.core.config import get_settings
from app.db.models import (
    AlertLog, AlertRule, AlertState, MaintenanceWindow, MtrPathEvent, MtrSeries, NotificationTemplate,
    PingTarget,
)
from app.db.session import AsyncSessionLocal, engine
from app.opensearch.query import degradation_scope
from sqlalchemy.ext.asyncio import AsyncSession
from app.services.sse import sse_broadcast

logger = logging.getLogger(__name__)
settings = get_settings()

scheduler = AsyncIOScheduler()

# Notification timestamps render in WIB (UTC+7, no DST) to match operators' local time
# and the Grafana-style templates. SSE/API times stay UTC ISO — the frontend localizes those.
_WIB = timezone(timedelta(hours=7))

# Phase C: last-run telemetry for the engine-health endpoint. Set at the end of
# each evaluate_all_rules() tick. Process-local (matches the in-process scheduler).
_last_run_at: datetime | None = None
_last_run_ms: int | None = None
# System Logs heartbeat throttle: prove the loop ran without 1440 INFO rows/day.
# ponytail: 5-min heartbeat, not per-tick — engine-health already shows the live tick.
_last_tick_log_at: datetime | None = None

# Phase D: Postgres session-level advisory lock key. If the backend is ever scaled to
# >1 replica, only the holder evaluates — the rest skip the tick, so notifications fire
# once, not once-per-replica. Arbitrary stable bigint (not shared with any other lock).
_EVALUATOR_LOCK_KEY = 4923017  # "nod alert evaluator"


def get_engine_health() -> dict:
    """Scheduler timings for GET /alerts/engine-health (rule count added by the API)."""
    job = scheduler.get_job("alert_evaluation")
    next_run = getattr(job, "next_run_time", None) if job else None
    return {
        "last_run_at": _last_run_at.isoformat() if _last_run_at else None,
        "last_run_ms": _last_run_ms,
        "next_run_at": next_run.isoformat() if next_run else None,
        "interval_seconds": settings.ALERT_POLL_INTERVAL_SECONDS,
        "running": scheduler.running,
    }


# ── Shared helpers ──────────────────────────────────────────────


_BASE_KEY_RE = re.compile(r"^(\w+)_link(\d+)$")


def _parse_sdwan_metric_field(metric_field: str) -> tuple[str, int]:
    """Parse 'avg_latency_link1' → ('avg_latency', 0)."""
    m = _BASE_KEY_RE.match(metric_field)
    return ((m.group(1), int(m.group(2)) - 1) if m else (metric_field, 0))


# §9.5: Jinja2 SandboxedEnvironment — only path for rendering any user-
# editable template body. SandboxedEnvironment blocks dunder / attribute-
# chain escapes by default. Do NOT swap for vanilla Environment.
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

_SANDBOX = SandboxedEnvironment(
    # autoescape OFF: every consumer (Telegram/Discord/WhatsApp/plain-text email) sends
    # this output as plain text, where HTML-escaping turns `>` into a literal `&gt;`.
    # SSTI protection comes from SandboxedEnvironment (dunder/attribute blocking) +
    # the _ALLOWED_FILTERS whitelist — NOT from autoescape, which is an XSS/HTML concern
    # that doesn't apply here. (The report generator renders HTML via its own separate
    # _render_template, not this sandbox.)
    autoescape=False,
    undefined=StrictUndefined,  # {{ missing_var }} → render error, NOT empty string
    keep_trailing_newline=False,
)

# ponytail: the only Jinja2 filters a template body may use. Adding more
# here requires a §10 gate pass — see docs/alert_notification_design.md §10.
_ALLOWED_FILTERS = frozenset({"round", "upper", "lower", "default", "e"})

_SANDBOX.filters = {k: _SANDBOX.filters[k] for k in _ALLOWED_FILTERS if k in _SANDBOX.filters}


def _render_template(text: str, ctx: dict) -> str:
    """Render a Jinja2 template body in the sandbox. Whitelist of filter names
    is enforced at module init. StrictUndefined means a typo in a variable
    name raises — caught at fire time, not silently dropped.

    Returns the rendered string. Never raises for a syntax-valid template
    referencing only allow-listed vars; re-raises for any other error so
    the engine's existing try/except logs it.
    """
    rendered: str = _SANDBOX.from_string(text).render(**ctx)
    return rendered


def sample_render_ctx(
    *, name: str = "Test Rule", severity: str = "WARNING", site_name: str = "Site_FGT-DC",
    metric_field: str = "iface.throughput_mbps", condition: str = ">",
    threshold_value: float = 80.0, metric_value: float = 95.5, data_source: str = "interface_stats",
    aggregation: str = "max", fired_at: str = "01 Jan 2026 12:00:00 WIB",
    sent_at: str | None = None, event: str = "firing",
) -> dict:
    """A fully-populated preview context — EVERY variable the fire-time notifier
    (_flush_batch_notify) provides, with sample values. Preview endpoints must use this so a
    template that renders in preview also renders when it fires (and vice-versa): the two used
    to be hand-maintained copies and drifted, 422-ing previews of templates that used newer
    vars. Update this whenever _flush_batch_notify's ctx gains a key."""
    rc = {"name": name, "severity": severity, "site_name": site_name,
          "metric_field": metric_field, "condition": condition, "threshold_value": threshold_value}
    is_vol = metric_field in ("total_bytes", "top_user_bytes")
    metric_label, metric_unit = _metric_label_unit(metric_field)
    if (metric_field or "").startswith("app."):   # scan mode → direction label, matches fire-time
        _pt, _pv, _mk, _dir = _scan_metric_parse(metric_field)
        metric_label, metric_unit = _dir, "Mbps"
    return {
        "rule": rc, **rc, "threshold": threshold_value,
        "metric_label": metric_label, "metric_unit": metric_unit,
        "metric_value": metric_value, "data_source": data_source, "aggregation": aggregation,
        "fired_at": fired_at, "sent_at": sent_at if sent_at is not None else fired_at,
        "event": event, "event_label": "Resolved" if event == "resolved" else "Firing",
        # interface throughput extras
        "link_max_mbps": 100.0, "utilization_pct": 63.0, "threshold_pct": 50.0,
        # friendly target + appid scope (samples so target/appid templates render richly)
        "target_name": "WAN LDP", "target_key": "16",
        "filter_app": "YouTube", "filter_proto": "TCP", "filter_port": 443,
        "filter_app_not": "Teams", "filter_proto_not": "UDP", "filter_port_not": 445,
        "filter_label": "app=YouTube, port=443, not app=Teams",
        # Scan mode (metric_field "app.<path>.<metric>"): offending app(s) + who/where/whom + volume
        "scan_apps": [{"app": "YouTube", "download_mbps": 87.3}, {"app": "Zoom", "download_mbps": 61.0}],
        "scan_apps_text": "YouTube (87.3 Mbps), Zoom (61.0 Mbps)",
        "scan_volume_text": "11.2 GB",
        "scan_src_ips_text": "192.168.1.200 (8.1 GB), 192.168.1.87 (2.4 GB)",
        "scan_ingress_text": "vlan-100-Users, vlan-110-WiFi",
        "scan_egress_text": "WAN-LinkNet",
        "scan_dst_orgs_text": "Google LLC, Fastly, Inc.",
        # WHAT-service triplet (port / protocol / dst IP) — preview parity with fire-time ctx.
        # On internal paths the operator uses these to identify "MS-SQL over 1433/TCP",
        # "SMB over 445/TCP" etc. without opening the Raw Data page.
        "scan_protocols_text": "TCP",
        "scan_ports_text": "443 (8.1 GB), 80 (1.2 GB)",
        "scan_dst_ips_text": "142.250.190.78 (5.4 GB), 142.250.190.46 (2.7 GB)",
        "scan_recovered_mbps": 6.2, "scan_drop_mbps": 27.4, "scan_recovered_known": True,
        # SD-WAN composite full per-link report (2 links, mixed breached/ok, incl. a DOWN state)
        "sdwan_links": [
            {"label": "WAN LDP", "metrics": [
                {"name": "Latency", "value": 28.0, "unit": "ms", "limit": 100.0, "breached": False, "is_status": False, "up": True},
                {"name": "Jitter", "value": 1.5, "unit": "ms", "limit": 50.0, "breached": False, "is_status": False, "up": True},
                {"name": "Packet Loss", "value": 8.2, "unit": "%", "limit": 5.0, "breached": True, "is_status": False, "up": True},
                {"name": "State", "value": 0, "unit": "", "limit": 1.0, "breached": False, "is_status": True, "up": True},
            ]},
            {"label": "WAN iForte", "metrics": [
                {"name": "Latency", "value": 142.6, "unit": "ms", "limit": 100.0, "breached": True, "is_status": False, "up": True},
                {"name": "Jitter", "value": 12.0, "unit": "ms", "limit": 50.0, "breached": False, "is_status": False, "up": True},
                {"name": "Packet Loss", "value": 1.0, "unit": "%", "limit": 5.0, "breached": False, "is_status": False, "up": True},
                {"name": "State", "value": 1, "unit": "", "limit": 1.0, "breached": True, "is_status": True, "up": False},
            ]},
        ],
        # VPN capacity (metric_mb/threshold_mb only meaningful for a byte-volume metric)
        "vpn_active_users": 7, "vpn_total_mb": 5500.0, "vpn_top_user_mb": 2100.0,
        "vpn_top_user": "someone",
        "vpn_over_users": [{"user": "someone", "mb": 2900.1}, {"user": "vpn-user-2", "mb": 2100.0}],
        "vpn_over_users_text": "someone (2900.1 MB), vpn-user-2 (2100.0 MB)",
        "metric_mb": round(metric_value / 1_000_000, 1) if is_vol else None,
        "threshold_mb": round(threshold_value / 1_000_000, 1) if is_vol else None,
        # VPN session-monitor events (kind="session"): the per-event fields.
        "vpn_type": "SSL VPN", "vpn_user": "someone",
        "remote_ip": "203.0.113.5", "active_ip": "10.212.134.8", "device": "FG_DC_GTN-01",
        "started_at": fired_at, "ended_at": "—", "duration": "—",
        "bytes_in": 524_000_000, "bytes_out": 88_000_000,
        "bytes_in_h": "524.0 MB", "bytes_out_h": "88.0 MB", "bytes_total_h": "612.0 MB",
        # Device reboot-monitor events (kind="reboot"): the per-event fields.
        "device_ip": "10.80.150.1", "reboot_at": fired_at,
        "downtime_seconds": 150, "downtime": "2m 30s",
        "new_uptime_seconds": 240, "new_uptime": "4m",
        "prev_uptime_seconds": 3_218_400, "prev_uptime": "37d 6h",
        # Interface state-change events (kind="iface"): from/to transition fields.
        "from_state": "up", "to_state": "down", "from_label": "UP", "to_label": "DOWN",
        "device_name": "SW-CORE-01", "site": "Site_FGT-DC", "if_desc": "Uplink to DC core",
        "change_reason": "Potential physical-link or misconfiguration issue — check the cable.",
        # Ping Monitor (data_source="ping"): the probed url + current reading of that target.
        "ping_url": "google.com", "ping_loss_pct": 100.0, "ping_avg_ms": None,
        "ping_last_ok_at": "01 Jan 2026 11:57:00 WIB",
        # MTR Monitor (data_source="mtr"): the path + its window reading / last change.
        **{f"mtr_{k}": v for k, v in {
            "path": "Cloudflare via iForte", "source": "NetBox-LT", "target": "cloudflare.com",
            "probe": "TCP 443", "loss_pct": 0.0, "avg_ms": 14.52,
            "break_point": "hop 4 (203.0.113.9) · ISP iForte", "loss_from": "hop 6 (198.51.100.4, AS7713)",
            "expect_isp": "iForte", "isp": "LinkNet", "changes": 1, "diverge_hop": 4,
            "from_path": "10.70.0.1 › 172.27.1.1 › 203.0.113.9 › target",
            "to_path": "10.70.0.1 › 172.27.1.1 › 198.51.100.4 › target",
            "as_change": "AS4800 → AS7713", "isp_change": None,
            "changed_at": "01 Jan 2026 11:58:00 WIB", "switches": 3,
        }.items()},
    }


# ── P1: Group query runner ──────────────────────────────────────
# Rules sharing the same (data_source, site_name, evaluation_window_minutes)
# are evaluated with a single OpenSearch call.  Results are cached in a
# per-cycle dict and extracted per-rule below.


def _degradation_forces_hold(degraded: list[str], result: Any) -> bool:
    """Decide whether a degraded OpenSearch read is too untrustworthy for the engine to
    evaluate (→ hold state), vs. usable enough to proceed.

    HOLD only on a HARD failure — timeout / circuit breaker returns an empty skeleton, so
    the number would be fabricated — or when the read produced no usable data at all.

    PROCEED on a partial-shard failure that still returned data: on a multi-index pattern
    (telegraf-index* / fortigate-appid-flow-*) that almost always means an OLD/cold-index
    shard failed while the RECENT index the alert actually needs succeeded. Holding on that
    made alerts NEVER fire on any cluster carrying one perpetually-failing cold shard — the
    pages tolerate it and show the value, so the engine must too, or it silently goes deaf.
    """
    if not degraded:
        return False
    hard = any(("timeout" in d) or ("circuit_breaker" in d) for d in degraded)
    return hard or not result


async def _run_group_query(
    data_source: str,
    site_name: str | None,
    window_minutes: int,
    appid_filter: dict | None = None,
    scan: dict | None = None,
) -> float | list | dict | None:
    """Execute ONE OpenSearch query for a rule group.

    Returns a raw result that _extract_per_rule_value can work with, or None when the
    result cannot be trusted — callers skip the rule and hold its state rather than
    evaluate on a bad number.

    safe_search() deliberately never raises: on timeout, circuit breaker, or partial
    shard results it returns an empty skeleton, which arrives here as a perfectly
    real-looking 0. Evaluating on that silently converts an infrastructure failure into
    a wrong answer in both directions — a "throughput < 10 Mbps" rule fires a false
    outage, and any already-FIRING rule sees 0, fails its condition, and reports a
    false all-clear. So a degraded read must be "unknown", never "zero".
    """
    # Defensive backstop: a null/zero window must never crash the whole eval cycle — the group
    # pre-fetch runs OUTSIDE the per-rule try/except, so one bad rule would blind the entire
    # engine. Fall back to 5min and let the rule evaluate rather than killing every alert.
    if not window_minutes:
        logger.warning(
            "group query got null/zero window (data_source=%s site=%s) — defaulting to 5min",
            data_source, site_name,
        )
        window_minutes = 5
    now_ms = int(_time.time() * 1000)
    window_ms = window_minutes * 60 * 1000
    gte_ms = now_ms - window_ms
    lte_ms = now_ms

    with degradation_scope() as degraded:
        try:
            if data_source == "ha_resource":
                from app.opensearch import ha as ha_qb

                result: float | list | dict | None = await ha_qb.current_device_status(
                    gte_ms=gte_ms, lte_ms=lte_ms
                )

            elif data_source == "appid_flow":
                from app.opensearch import traffic_flow as tf_qb

                if scan is not None:
                    # Scan mode: per-APP throughput list (top-N by bytes), for "monitor all apps".
                    ex = scan.get("excludes") or {}
                    result = await tf_qb.appid_flow_app_scan(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site_name or "Site_FGT-DC",
                        path=scan.get("path") or "", top_n=scan.get("top_n") or 10,
                        app_not=ex.get("app_not") or "", protocol_not=ex.get("protocol_not") or "",
                        port_not=ex.get("port_not"),
                    )
                else:
                    # Per-path dict: {internet, inbound-vip, inter-site, intra-lan, _wan}
                    # each with *_mbps / *_bytes. Extractor selects node + metric. An optional
                    # appid_filter narrows every path to one app/protocol/port.
                    af = appid_filter or {}
                    result = await tf_qb.appid_flow_alert_summary(
                        gte_ms=gte_ms, lte_ms=lte_ms, site_name=site_name or "Site_FGT-DC",
                        app_filter=af.get("app") or "", protocol=af.get("protocol") or "",
                        dst_port=af.get("port"),
                        app_not=af.get("app_not") or "", protocol_not=af.get("protocol_not") or "",
                        port_not=af.get("port_not"),
                    )

            elif data_source == "sdwan_sla":
                from app.opensearch import sdwan as sdwan_qb

                result = await sdwan_qb.sla_summary(
                    gte_ms=gte_ms, lte_ms=lte_ms, site_name=site_name or "Site_FGT-DC"
                )

            elif data_source == "vpn_ssl":
                from app.opensearch import sslvpn as sslvpn_qb

                # {count, total_bytes, top_user_bytes} — extractor picks count or a volume metric.
                result = await sslvpn_qb.sslvpn_usage_summary(
                    gte_ms=gte_ms, lte_ms=lte_ms,
                    site_name=sslvpn_qb.sslvpn_measurement_for_site(site_name),
                )

            elif data_source == "vpn_ipsec":
                from app.opensearch import ipsec as ipsec_qb

                result = await ipsec_qb.ipsec_usage_summary(gte_ms=gte_ms, lte_ms=lte_ms)

            elif data_source == "interface_stats":
                from app.opensearch import interface_stats as if_qb

                # Per-ifIndex dict of rate stats; extractor picks target_key + metric.
                # All interface rules for a (site, window) share this one query.
                result = await if_qb.interface_stats_summary(
                    gte_ms=gte_ms, lte_ms=lte_ms, site_name=site_name or "Site_FGT-DC"
                )

            elif data_source == "device_uptime":
                from app.opensearch import device_uptime as du_qb

                # {summary, devices} for the eval window. The explicit gte/lte win over
                # the named window, and resolve_range picks the bucket from the span
                # (a 5min window → 1min buckets → enough shape for silence/gap detection).
                # All device rules for a (site, window) share this one query.
                result = await du_qb.device_availability(
                    site_name=site_name or "Site_FGT-DC", gte_ms=gte_ms, lte_ms=lte_ms
                )

            elif data_source == "interface_state":
                from app.opensearch import network_devices as nd_qb

                # {if_name: state} for one device (source_ip carried in site_name).
                # All interface_state rules for a (device, window) share this one query.
                result = await nd_qb.alert_interface_states(
                    source_ip=site_name or "", gte_ms=gte_ms, lte_ms=lte_ms
                )

            elif data_source == "interface_errors":
                from app.opensearch import network_devices as nd_qb

                # {if_name: error+discard delta} for one device (source_ip in site_name).
                result = await nd_qb.alert_interface_errors(
                    source_ip=site_name or "", gte_ms=gte_ms, lte_ms=lte_ms
                )

            elif data_source == "ping":
                # {url: metrics+name+expected_down} for every enabled curated target of the
                # site's cluster. All ping rules for a (site, window) share this one query.
                result = await _ping_group(site_name, gte_ms, lte_ms)

            elif data_source == "mtr":
                # {series_id: window metrics + last change} for every enabled curated path of
                # the source site. All mtr rules for a (site, window) share this one read.
                result = await _mtr_group(site_name, gte_ms, lte_ms)

            else:
                logger.warning("Unsupported data_source for group query: %s", data_source)
                return None

        except Exception as e:
            logger.error("Group query failed for %s (site=%s): %s", data_source, site_name, e)
            return None

        if degraded:
            if _degradation_forces_hold(degraded, result):
                logger.warning(
                    "Holding rule group %s (site=%s, window=%dmin): unusable read — %s",
                    data_source, site_name, window_minutes, degraded[:2],
                )
                return None
            logger.warning(
                "Rule group %s (site=%s): proceeding despite partial data (recent index OK) — %s",
                data_source, site_name, degraded[:2],
            )

    return result


# appid_flow metric_field "traffic.<path>.<metric>" → path bucket key
_APPID_PATH_KEYS = {
    "internet": "internet", "inbound": "inbound-vip",
    "inter_site": "inter-site", "intra_lan": "intra-lan", "wan": "_wan",
}


def _extract_appid_flow(metric_field: str, group_result: dict[Any, Any]) -> float:
    """Select one value from appid_flow_alert_summary's per-path dict.

    New rules use "traffic.<path>.<metric>" (e.g. traffic.internet.download_mbps).
    Legacy field_keys (total_throughput, app_total_bytes, flow.*bytes*) predate the
    per-path split — they always measured the site-wide total in *bytes*, so they map
    to the _wan total_bytes node to keep firing exactly as before (unit-preserving).
    Migrate them to the new keys to get real per-path granularity + Mbps thresholds.
    """
    if metric_field.startswith("traffic."):
        parts = metric_field.split(".", 2)
        if len(parts) == 3:
            path = _APPID_PATH_KEYS.get(parts[1])
            if path is not None:
                return float(group_result.get(path, {}).get(parts[2], 0.0) or 0.0)
        return 0.0
    # legacy → site-wide total bytes (unchanged behavior)
    return float(group_result.get("_wan", {}).get("total_bytes", 0.0) or 0.0)


# ── appid_flow "scan all apps" mode (metric_field prefixed "app.") ──
# Monitor EVERY application on a path and fire when ANY single app's speed exceeds the
# threshold, naming the offender. metric_field = "app.<path>.<metric>", e.g.
# "app.internet.download_mbps". Knobs (top_n, min_mbps, exclude twins) live in appid_filter.

def _scan_metric_parse(metric_field: str) -> tuple[str, str | None, str, str]:
    """'app.internet.download_mbps' → (path_token, path_value|None, metric_key, direction_label).

    path_value is the flow.traffic.path term to filter on, or None for all-paths ("wan").
    metric_key indexes appid_flow_app_scan's per-app dict; direction_label is the friendly
    metric name for the notification ("Download"/"Upload"/"Total")."""
    parts = (metric_field or "").split(".")
    path_token = parts[1] if len(parts) > 1 else "internet"
    metric_key = parts[2] if len(parts) > 2 else "download_mbps"
    path_value = _APPID_PATH_KEYS.get(path_token)
    if path_value == "_wan":
        path_value = None  # the _wan node is the all-paths aggregate → no path filter
    direction = metric_key.split("_")[0].title() or "Download"
    return path_token, path_value, metric_key, direction


def _extract_app_scan(rule: AlertRule, group_result: Any) -> float:
    """Reduce appid_flow_app_scan's per-app list to ONE scalar for the shared state machine.

    Returns the driver app's Mbps (worst offender for ">", best for "<"), so the loop's own
    _check_condition(value, ...) yields "ANY app breaches". Stamps rule._scan_apps = the top 1–2
    breaching apps for the notification. min_mbps floors out tiny apps so churn can't flap the rule."""
    _pt, _pv, metric_key, _dir = _scan_metric_parse(rule.metric_field)
    if not isinstance(group_result, list):
        rule._scan_apps = []
        return 0.0
    af = getattr(rule, "appid_filter", None) or {}
    try:
        min_mbps = float(af.get("min_mbps") or 0.0)
    except (TypeError, ValueError):
        min_mbps = 0.0
    val = lambda a: float(a.get(metric_key) or 0.0)  # noqa: E731
    apps = [a for a in group_result if val(a) >= min_mbps]
    if not apps:
        rule._scan_apps = []
        return 0.0
    low = rule.condition in ("<", "<=")
    driver = min(apps, key=val) if low else max(apps, key=val)
    breaching = [a for a in apps if _check_condition(val(a), rule.condition, rule.threshold_value)]
    breaching.sort(key=val, reverse=not low)
    rule._scan_apps = breaching[:2]
    return val(driver)


def _extract_interface_stats(
    metric_field: str, target_key: str | None, aggregation: str, group_result: dict[Any, Any]
) -> float:
    """Select one value from interface_stats_summary's per-ifIndex dict.

    metric_field is "iface.<base>" (rx_mbps | tx_mbps | utilization_pct | oper_status);
    target_key is the ifIndex. Missing interface → 0 (no false fire). oper_status is a
    level (not avg/max); the rate metrics use the rule's aggregation (avg/max only).
    """
    if not target_key:
        return 0.0
    iface = group_result.get(target_key)
    if not iface:
        return 0.0
    base = metric_field.split(".", 1)[1] if "." in metric_field else metric_field
    if base == "oper_status":
        return float(iface.get("oper_status") or 0)
    agg = aggregation if aggregation in ("avg", "max") else "avg"
    return float(iface.get(base, {}).get(agg, 0.0) or 0.0)


def _extract_interface_state(metric_field: str | None, target_key: str | None,
                             group_result: dict[Any, Any]) -> float:
    """1.0 if the targeted interface(s) match the metric's down state, else 0.0.

    Two metrics over the 3-state enum (up / down / admin_down) from _derive_state:
      - oper_down  (default): 1.0 when state == "down" — oper down while admin-ENABLED
        (a real link loss). admin_down is NOT this state.
      - admin_down:           1.0 when state == "admin_down" — admin-DISABLED port.
    Condition picks the direction (== 1 = that down state, == 0 = up/not-that-state).

    target_key is the if_name; blank or "*" = "any interface on the device". Flap dampening
    is the rule's sustained_for_minutes. Missing interface → 0 (no false fire).

    ponytail: level signal (current state), not edge — a long outage keeps firing and a flap
    clears on recovery. An enabled-but-unused port reads oper `down`, so a wildcard ("*") oper
    rule is noisy on access switches; alert a specific uplink, or use the iface edge monitor.
    """
    want = "admin_down" if metric_field == "admin_down" else "down"
    if target_key in (None, "", "*"):
        return 1.0 if any(v == want for v in group_result.values()) else 0.0
    return 1.0 if group_result.get(target_key) == want else 0.0


def _extract_interface_errors(target_key: str | None, group_result: dict[Any, Any]) -> float:
    """Total error+discard delta for the targeted interface over the window; blank/"*"
    = the worst (max) interface. Missing interface → 0."""
    if target_key in (None, "", "*"):
        vals = [float(v or 0) for v in group_result.values()]
        return max(vals) if vals else 0.0
    return float(group_result.get(target_key, 0) or 0)


def _extract_device_uptime(
    metric_field: str, target_key: str | None, group_result: dict[Any, Any]
) -> float | None:
    """Select one value from device_availability()'s {summary, devices} result.

    Metrics (§11.1): not_reporting / reboot_count / uptime_seconds / wrap_risk /
    availability_pct are per-device; collector_gap is site-level.

    target_key is the device IP (tag.source). Blank = "any device at the site":
    the metric reduces to the worst case across devices, so one down/rebooting
    device fires the rule.

    Two deliberate None (→ hold, never a false fire):
      • a named device absent from the window — evaluate on nothing, not a fake 0;
      • availability_pct unknown (insufficient history) — never breach an SLA on a
        fabricated number.

    The storm guard is split: a site-wide Telegraf outage makes every silent device
    read status "collector_gap" (not "not_reporting") in the data layer, so per-device
    rules go quiet on their own; collector_gap here is the one positive signal that fires.
    """
    devices = group_result.get("devices", []) or []

    if metric_field == "collector_gap":
        return 1.0 if any(d.get("status") == "collector_gap" for d in devices) else 0.0

    if target_key:
        devices = [d for d in devices if d.get("device_key") == target_key]
        if not devices:
            return None  # named device not in window → hold
    if not devices:
        return None

    if metric_field == "not_reporting":
        return 1.0 if any(d.get("status") == "not_reporting" for d in devices) else 0.0
    if metric_field == "wrap_risk":
        return 1.0 if any(d.get("wrap_risk") for d in devices) else 0.0
    if metric_field == "reboot_count":
        return float(max((d.get("reboot_count", 0) or 0) for d in devices))
    if metric_field == "uptime_seconds":
        vals = [d["uptime_seconds"] for d in devices if d.get("uptime_seconds") is not None]
        return float(min(vals)) if vals else None
    if metric_field == "availability_pct":
        vals = [d["availability_pct"] for d in devices if d.get("availability_pct") is not None]
        return float(min(vals)) if vals else None  # unknown → hold
    return None


# ── Ping Monitor (data_source="ping") ───────────────────────────
# site_name = canonical site (Site_FGT-DC / Site_FGT-DRC → cluster), target_key = tag.url
# or "*" (every enabled, not expected-down target — one alert lifecycle per target).


async def _ping_group(site_name: str | None, gte_ms: int, lte_ms: int) -> dict | None:
    """Window metrics for every enabled curated target of the site's cluster, keyed by url.

    A curated target with no probe docs in the window is still present (empty metrics →
    the extractor returns None → that target holds). Unknown site → None (rule holds).
    """
    from app.opensearch import ping as ping_qb

    cluster = ping_qb.SITE_CLUSTER.get(site_name or "")
    if cluster is None:
        return None
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(PingTarget.url, PingTarget.display_name, PingTarget.expected_down)
            .where(PingTarget.cluster == cluster, PingTarget.enabled == True)  # noqa: E712
        )).all()
    if not rows:
        return {}
    live = await ping_qb.ping_live({cluster: [r.url for r in rows]}, gte_ms, lte_ms)
    out: dict[str, dict] = {}
    for r in rows:
        m = live.get((cluster, r.url), {})
        out[r.url] = {**m, "name": r.display_name or m.get("target_name") or r.url,
                      "expected_down": r.expected_down}
    return out


def _extract_ping(metric_field: str | None, aggregation: str | None, m: dict | None) -> float | None:
    """One target's value for a ping rule, or None (= no probes in the window → hold).

    unreachable: 1.0 when EVERY probe in the window failed (a single lost probe never counts).
    percent_packet_loss / average_response_ms: avg, or the window peak for aggregation=max.
    Latency is None when every probe failed — the rule holds; outages are unreachable's job.
    """
    if not m or not m.get("samples"):
        return None
    if metric_field == "unreachable":
        return 1.0 if m.get("availability_pct") == 0 else 0.0
    if metric_field == "percent_packet_loss":
        v = m.get("max_loss_pct") if aggregation == "max" else m.get("loss_pct")
    elif metric_field == "average_response_ms":
        v = m.get("max_ms") if aggregation == "max" else m.get("avg_ms")
    else:
        return None
    return float(v) if v is not None else None


def _ping_ctx(url: str, m: dict | None) -> dict:
    """Template vars for one ping target (ping_url / loss / latency / last reply)."""
    m = m or {}
    last_ok = m.get("last_ok_ms")
    return {"url": url, "loss_pct": m.get("loss_pct"), "avg_ms": m.get("avg_ms"),
            "last_ok_at": _fmt_wib(last_ok) if last_ok else None}


# ── MTR Monitor (data_source="mtr") ─────────────────────────────
# site_name = the probe's site (MtrSeries.source_site), target_key = series id or "*" (every
# enabled, not expected-down path of the site — one alert lifecycle per path). Plan
# plans/2026-11-25_mtr-path-monitor-plan.md §4. Loss / latency / unreached use end-to-end run
# values only, so a firewall-filtered middle hop can never fire an alert.


async def _mtr_group(site_name: str | None, gte_ms: int, lte_ms: int) -> dict | None:
    """Window metrics for every enabled curated path of the site, keyed by series id.

    One OpenSearch read per cluster (mtr_live) + one DB read for the confirmed path changes in
    the window. A path with no runs in the window is still present (no samples → the quality
    extractors hold; path_changes / path_flapping come from the tracker and still evaluate).
    """
    from app.opensearch import mtr as mtr_qb

    if not site_name:
        return None
    gte_dt = datetime.fromtimestamp(gte_ms / 1000, tz=timezone.utc)
    lte_dt = datetime.fromtimestamp(lte_ms / 1000, tz=timezone.utc)
    async with AsyncSessionLocal() as db:
        series = list((await db.execute(
            select(MtrSeries).where(MtrSeries.source_site == site_name, MtrSeries.enabled == True)  # noqa: E712
        )).scalars().all())
        events = list((await db.execute(
            select(MtrPathEvent).where(
                MtrPathEvent.series_id.in_([t.id for t in series]), MtrPathEvent.kind == "change",
                MtrPathEvent.confirmed_at >= gte_dt, MtrPathEvent.confirmed_at <= lte_dt,
            ).order_by(MtrPathEvent.confirmed_at)
        )).scalars().all()) if series else []
    if not series:
        return {}
    pairs: dict[str, list[tuple[str, str]]] = {}
    for t in series:
        pairs.setdefault(t.cluster, []).append((t.source_name, t.label))
    live = await mtr_qb.mtr_live(pairs, gte_ms, lte_ms)
    out: dict[str, dict] = {}
    for t in series:
        evs = [e for e in events if e.series_id == t.id]
        last = evs[-1] if evs else None
        tracker = t.tracker_state or {}
        proto = (t.protocol or "").upper()
        out[t.id] = {
            **live.get((t.cluster, t.source_name, t.label), {}),
            "name": t.display_name or t.label, "expected_down": t.expected_down,
            "source_name": t.source_name, "target_name": t.target_name,
            "probe": f"{proto} {t.port}" if t.port and proto != "ICMP" else proto or None,
            "expect_isp": t.expect_isp,
            "changes": len(evs),
            "last_change": {
                "diverge_hop": last.diverge_hop, "from_path": last.from_path, "to_path": last.to_path,
                "from_as_path": last.from_as_path, "to_as_path": last.to_as_path,
                "asn_changed": last.asn_changed, "from_isp": last.from_isp, "to_isp": last.to_isp,
                "isp_changed": last.isp_changed,
                "confirmed_ms": int(last.confirmed_at.timestamp() * 1000) if last.confirmed_at else None,
            } if last else None,
            "flapping": bool(tracker.get("flap")),
            "flap_switches": len(tracker.get("switches") or []),
        }
    return out


def _extract_mtr(metric_field: str | None, aggregation: str | None, m: dict | None) -> float | None:
    """One path's value for an mtr rule, or None (= nothing to judge this tick → hold).

    path_changes: confirmed L2 changes in the window · path_flapping: 1 while the tracker holds
    the path as flapping · unreached: 1 when every run in the window missed the target ·
    e2e_loss_pct / e2e_latency_ms: run loss / RTT avg (window avg, or peak for max) ·
    isp_failover: 1 while the newest K runs left through an unexpected ISP (plan §1.6).
    """
    if not m:
        return None
    if metric_field == "path_changes":
        return float(m.get("changes") or 0)
    if metric_field == "path_flapping":
        return 1.0 if m.get("flapping") else 0.0
    if not m.get("samples"):
        return None
    if metric_field == "unreached":
        return 1.0 if m.get("reachability_pct") == 0 else 0.0
    if metric_field == "isp_failover":
        return 1.0 if m.get("failover_isp") else 0.0
    if metric_field == "e2e_loss_pct":
        v = m.get("max_loss_pct") if aggregation == "max" else m.get("loss_pct")
    elif metric_field == "e2e_latency_ms":
        v = m.get("max_avg_ms") if aggregation == "max" else m.get("avg_ms")
    else:
        return None
    return float(v) if v is not None else None


def _mtr_path_text(tokens: list | None) -> str | None:
    return " › ".join("target" if t == "T" else str(t) for t in tokens) if tokens else None


_MTR_CTX_KEYS = ("path", "source", "target", "probe", "loss_pct", "avg_ms", "break_point", "loss_from", "expect_isp",
                 "isp", "changes", "diverge_hop", "from_path", "to_path", "as_change", "isp_change",
                 "changed_at", "switches")


def _mtr_ctx(m: dict | None) -> dict:
    """Template vars for one MTR path (mtr_* in the message): identity, window reading, where an
    unreached run breaks, the uplink, and the last confirmed change in the window."""
    m = m or {}
    analysis = m.get("analysis") or {}
    bp = analysis.get("break_point") or {}
    ch = m.get("last_change") or {}
    ls = next((h for h in analysis.get("hops") or [] if h.get("state") == "loss_start"), None)
    return {
        "path": m.get("name"), "source": m.get("source_name"), "target": m.get("target_name"),
        "probe": m.get("probe"), "loss_pct": m.get("loss_pct"), "avg_ms": m.get("avg_ms"),
        "break_point": (f"hop {bp['hop']} ({bp['ip']}) · {bp['cls']}" if bp.get("hop") else bp.get("cls")) or None,
        # Where real end-to-end loss starts in the latest run (plan §1.4), e.g. "hop 6 (ip, AS4800)".
        "loss_from": (f"hop {ls.get('number')} ({ls.get('ip')}"
                      f"{', ' + str(ls['asn']) if ls.get('asn') else ''})") if ls else None,
        "expect_isp": m.get("expect_isp"),
        "isp": m.get("failover_isp") or ((m.get("latest") or {}).get("isp")),
        "changes": m.get("changes") or 0,
        "diverge_hop": ch.get("diverge_hop"),
        "from_path": _mtr_path_text(ch.get("from_path")),
        "to_path": _mtr_path_text(ch.get("to_path")),
        "as_change": f"{ch.get('from_as_path') or '—'} → {ch.get('to_as_path') or '—'}" if ch.get("asn_changed") else None,
        "isp_change": f"{ch.get('from_isp') or '—'} → {ch.get('to_isp') or '—'}" if ch.get("isp_changed") else None,
        "changed_at": _fmt_wib(ch["confirmed_ms"]) if ch.get("confirmed_ms") else None,
        "switches": m.get("flap_switches"),
    }


def _extract_per_rule_value(
    rule: AlertRule,
    group_result: float | list[Any] | dict[Any, Any] | None,
) -> float | None:
    """Extract a single numeric value from the group result for one rule."""
    if group_result is None:
        return None

    try:
        if rule.data_source == "ha_resource":
            if isinstance(group_result, list):
                # num_active = how many HA members are currently reporting. current_device_status
                # only returns members seen in the window, so len() is the live active count; a
                # dropped member shrinks it below the "< 2" threshold. (Was unhandled → always 0.0,
                # which perma-fired the rule.)
                if rule.metric_field == "num_active":
                    return float(len(group_result))
                if group_result and rule.metric_field.startswith("ha_member."):
                    field_name = rule.metric_field.split(".", 1)[1]
                    return float(group_result[0].get(field_name, 0) or 0)
            return 0.0

        if rule.data_source == "appid_flow":
            if (rule.metric_field or "").startswith("app."):   # scan-all-apps mode
                return _extract_app_scan(rule, group_result)
            if isinstance(group_result, dict):
                return _extract_appid_flow(rule.metric_field, group_result)
            return 0.0

        if rule.data_source == "sdwan_sla":
            if isinstance(group_result, dict):
                base_key, link_idx = _parse_sdwan_metric_field(rule.metric_field)
                # New model: bare base metric (status / avg_latency / avg_packet_loss /
                # avg_jitter) + target_key = link number (1-based, from the link picker).
                # Legacy rules embed the link in metric_field ("status_link3") — still honored.
                if "_link" not in rule.metric_field and rule.target_key:
                    try:
                        link_idx = int(rule.target_key) - 1
                    except (TypeError, ValueError):
                        link_idx = 0
                vals = group_result.get(base_key, [0.0])
                if isinstance(vals, list):
                    # Out-of-range link → 0.0, NOT vals[0] (which silently evaluated the wrong link).
                    return float(vals[link_idx] if 0 <= link_idx < len(vals) else 0.0)
                return float(vals or 0.0)
            return 0.0

        if rule.data_source in ("vpn_ssl", "vpn_ipsec"):
            return _extract_vpn_usage(rule.metric_field, group_result)

        if rule.data_source == "interface_stats":
            if isinstance(group_result, dict):
                return _extract_interface_stats(
                    rule.metric_field, rule.target_key, rule.aggregation, group_result
                )
            return 0.0

        if rule.data_source == "device_uptime":
            if isinstance(group_result, dict):
                return _extract_device_uptime(rule.metric_field, rule.target_key, group_result)
            return None

        if rule.data_source == "interface_state":
            if isinstance(group_result, dict):
                return _extract_interface_state(rule.metric_field, rule.target_key, group_result)
            return None

        if rule.data_source == "interface_errors":
            if isinstance(group_result, dict):
                return _extract_interface_errors(rule.target_key, group_result)
            return 0.0

        if rule.data_source == "ping":
            if isinstance(group_result, dict):
                return _extract_ping(rule.metric_field, rule.aggregation,
                                     group_result.get(rule.target_key or ""))
            return None

        if rule.data_source == "mtr":
            if isinstance(group_result, dict):
                return _extract_mtr(rule.metric_field, rule.aggregation,
                                    group_result.get(rule.target_key or ""))
            return None

        return None

    except Exception as e:
        logger.error("Extract failed for rule %s: %s", rule.id, e)
        return None


# ── State-machine helpers ───────────────────────────────────────


def _extract_vpn_usage(metric_field: str, group_result: Any) -> float:
    """Pick a value from the VPN usage summary {count, total_bytes, top_user_bytes}.

    Volume metrics: total_bytes (all active users) / top_user_bytes (heaviest user), in BYTES.
    Anything else (incl. the legacy active_*_users_count field names) → count. Also accepts a
    bare number for backward compatibility with the old count-only group result."""
    if isinstance(group_result, (int, float)):
        return float(group_result)
    if isinstance(group_result, dict):
        if metric_field in ("total_bytes", "top_user_bytes"):
            return float(group_result.get(metric_field, 0) or 0)
        return float(group_result.get("count", 0) or 0)
    return 0.0


def _check_condition(value: float, op: str, threshold: float) -> bool:
    match op:
        case ">":
            return value > threshold
        case "<":
            return value < threshold
        case ">=":
            return value >= threshold
        case "<=":
            return value <= threshold
        case "==":
            return abs(value - threshold) < 0.001
    return False


# Human label + unit for a driver clause's metric_field, so a notification names the metric
# that ACTUALLY fired instead of the template hardcoding one — a latency-driven SD-WAN alert
# was rendering "Packet Loss: 142% (%)" because the composite driver can be any clause but the
# ctx exposed no metric name/unit. Composite SD-WAN clauses arrive agg-prefixed (avg_/max_…).
_METRIC_UNIT_HINTS = (
    ("packet_loss", "%"), ("latency", "ms"), ("jitter", "ms"),
    ("_mbps", "Mbps"), ("throughput", "Mbps"), ("_bytes", "bytes"), ("_pct", "%"),
)


# Exact names for fields whose generic title-case reads badly ("Average Response Ms").
_METRIC_LABEL_EXACT = {
    "percent_packet_loss": ("Packet Loss", "%"),
    "average_response_ms": ("Latency", "ms"),
    "unreachable": ("Reachability", "state"),
    # MTR Monitor
    "path_changes": ("Path changes", "changes"),
    "path_flapping": ("Path flapping", "state"),
    "unreached": ("Target reached", "state"),
    "e2e_loss_pct": ("End-to-end loss", "%"),
    "e2e_latency_ms": ("End-to-end latency", "ms"),
    "isp_failover": ("ISP failover", "state"),
}


def _metric_label_unit(metric_field: str) -> tuple[str, str]:
    """('avg_packet_loss') → ('Packet Loss', '%'). Strips the aggregation prefix, maps a unit
    by substring, and title-cases the rest. Unit '' when unknown (StrictUndefined-safe: the
    key is always present, just empty)."""
    if metric_field in _METRIC_LABEL_EXACT:
        return _METRIC_LABEL_EXACT[metric_field]
    base = re.sub(r"^(avg|max|min|sum|count)_", "", (metric_field or "").strip())
    unit = next((u for key, u in _METRIC_UNIT_HINTS if key in base), "")
    label = base.replace("_", " ").replace(".", " ").strip().title() or "Metric"
    return label, unit


def _clause_severity(c: dict) -> float:
    """How stressed a composite clause is relative to ITS OWN limit, normalized so
    clauses of different units/scales compare fairly. Picks the driver clause a message
    describes — the same clause at fire (most over its limit) and at resolve (closest to
    it). Without this the resolve path took the largest RAW value, so a recovered
    packet-loss-5% clause (now 2) lost to a latency clause (26.53, limit 100) and the
    message borrowed 'limit > 100'. Direction-aware; guards divide-by-zero."""
    val = c.get("value") or 0.0
    thr = c.get("threshold_value") or 0.0
    op = c.get("condition", ">")
    if op in ("<", "<="):          # lower is worse → severity rises as value drops below limit
        return (thr / val) if val else float("inf")
    if op == "==":                 # equality is binary — breached or not
        return 1.0 if c.get("breached") else 0.0
    return (val / thr) if thr else float("inf")   # ">", ">=": higher is worse


def _resolve_target_name(
    data_source: str | None, site_name: str | None, target_key: str | None,
    group_result: Any = None,
) -> str | None:
    """Friendly name for a rule's target so notifications read "WAN LDP" not "16".

    interface_stats → interface label, sdwan_sla → SD-WAN link name (both static maps);
    device_uptime → the hostname, taken from the device_availability result the engine
    already fetched to evaluate the rule (no extra query), falling back to the IP.
    Returns None when there's nothing to name (blank target, or an unmapped key).
    """
    if not target_key:
        return None
    if data_source == "interface_stats":
        from app.opensearch.interface_stats import SITE_IFINDEX_MAP
        return SITE_IFINDEX_MAP.get(site_name or "", {}).get(str(target_key))
    if data_source == "sdwan_sla":
        from app.schemas.sdwan_resource_vpn import SITE_LINK_LABELS
        return SITE_LINK_LABELS.get(site_name or "", {}).get(f"link{target_key}")
    if data_source == "device_uptime":
        if isinstance(group_result, dict):
            for d in group_result.get("devices", []) or []:
                if d.get("device_key") == target_key:
                    return d.get("hostname") or str(target_key)
        return str(target_key)  # fall back to the IP
    if data_source in ("interface_state", "interface_errors"):
        return "all interfaces" if target_key == "*" else str(target_key)  # target_key = if_name
    if data_source == "ping":
        if target_key == "*":
            return "all targets"
        m = group_result.get(target_key) if isinstance(group_result, dict) else None
        return (m or {}).get("name") or str(target_key)
    if data_source == "mtr":
        if target_key == "*":
            return "all paths"
        m = group_result.get(target_key) if isinstance(group_result, dict) else None
        return (m or {}).get("name") or str(target_key)
    return None


def _appid_filter_for(rule: AlertRule) -> dict | None:
    """The appid_flow scoping dict {app, protocol, port} for a rule, or None. Empty → None
    so unfiltered rules keep sharing the grouped query."""
    if rule.data_source != "appid_flow":
        return None
    f = getattr(rule, "appid_filter", None) or {}
    f = {k: v for k, v in f.items() if v not in (None, "")}
    return f or None


def _appid_sig(filt: dict | None) -> tuple | None:
    """Hashable signature of an appid filter for the group key (unfiltered rules → None so
    they share one query; each distinct filter gets its own query)."""
    if not filt:
        return None
    return tuple(sorted(filt.items()))


def _scan_descriptor_for(rule: AlertRule) -> dict | None:
    """Scan-mode descriptor {path, top_n, excludes} for an appid_flow rule whose metric_field is
    prefixed "app.", else None. Drives both the group query (which fn to call) and the cache key."""
    if rule.data_source != "appid_flow" or not (rule.metric_field or "").startswith("app."):
        return None
    _pt, path_value, _mk, _dir = _scan_metric_parse(rule.metric_field)
    af = getattr(rule, "appid_filter", None) or {}
    try:
        top_n = int(af.get("top_n") or 10)
    except (TypeError, ValueError):
        top_n = 10
    excludes = {k: af[k] for k in ("app_not", "protocol_not", "port_not") if af.get(k) not in (None, "")}
    return {"path": path_value, "top_n": max(1, top_n), "excludes": excludes}


def _group_key(rule: AlertRule) -> tuple:
    """Per-cycle group-query cache key. Scan rules get a distinct ("scan", path, top_n, excl-sig)
    slot so they NEVER collide with an unfiltered per-path appid rule (whose result is a dict, not
    a per-app list) — two scan rules of the same shape still share one query."""
    ds, site, window = rule.data_source, rule.site_name, rule.evaluation_window_minutes
    scan = _scan_descriptor_for(rule)
    if scan:
        return (ds, site, window, ("scan", scan["path"], scan["top_n"],
                                   _appid_sig(scan["excludes"] or None)))
    return (ds, site, window, _appid_sig(_appid_filter_for(rule)))


def _appid_filter_label(filt: dict | None) -> str | None:
    """Human label for a notification, e.g. "app=YouTube, port=443, not app=Teams". None when
    unfiltered. Exclude twins render as "not app=…" so an operator reads the rule's real scope."""
    if not filt:
        return None
    parts = []
    if filt.get("app"):
        parts.append(f"app={filt['app']}")
    if filt.get("protocol"):
        parts.append(f"proto={filt['protocol']}")
    if filt.get("port") is not None:
        parts.append(f"port={filt['port']}")
    if filt.get("app_not"):
        parts.append(f"not app={filt['app_not']}")
    if filt.get("protocol_not"):
        parts.append(f"not proto={filt['protocol_not']}")
    if filt.get("port_not") is not None:
        parts.append(f"not port={filt['port_not']}")
    return ", ".join(parts) or None


async def _notify(rule: AlertRule, metric_value: float):
    """Dispatch notifications via configured channels (v3 §3.13).

    Loads enabled channel configs from the notification_configs table,
    decrypts secrets, and dispatches to the appropriate notifier module.
    Falls back to env-var config if DB config is empty.

    §11.1: If rule has notification_template_id, renders subject/body/line
    from the template via sandboxed Jinja2. Falls back to hardcoded format
    if no template is set.
    """
    from app.services.notifier_helper import send_alert, load_channel_configs

    fired_at = datetime.now(timezone.utc).isoformat()
    subject: str | None = None
    message: str | None = None

    # §11.1: Try to load notification template
    if rule.notification_template_id:
        async with AsyncSessionLocal() as db:
            tmpl = await db.get(NotificationTemplate, rule.notification_template_id)
        if tmpl:
            ctx = {
                "rule": {
                    "name": rule.name,
                    "severity": rule.severity,
                    "site_name": rule.site_name,
                    "metric_field": rule.metric_field,
                    "condition": rule.condition,
                    "threshold_value": rule.threshold_value,
                },
                "metric_value": metric_value,
                "fired_at": fired_at,
            }
            try:
                subject = _render_template(tmpl.subject_template, ctx)
                message = _render_template(tmpl.body_template, ctx)
            except Exception as e:
                logger.warning(f"Template render failed, using fallback: {e}")
                tmpl = None

    # Fallback if no template or render failed
    if subject is None or message is None:
        subject = rule.name
        message = (
            f"🚨 *Alert: {rule.name}*\n"
            f"Severity: {rule.severity}\n"
            f"Metric: {rule.metric_field} = {metric_value:.2f}\n"
            f"Condition: {rule.condition} {rule.threshold_value}\n"
            f"Fired at: {fired_at}"
        )

    # Load DB channel configs once
    db_configs = await load_channel_configs(min_severity=rule.severity)

    for channel in rule.notify_channels:
        try:
            channel_config = db_configs.get(channel, {})
            await send_alert(
                channel=channel,
                config=channel_config,
                subject=subject,
                body=message,
                severity=rule.severity,
            )
        except Exception as e:
            logger.error("Failed to notify channel %s for rule %s: %s", channel, rule.id, e)


# ── Main evaluation entry points ────────────────────────────────


def _event_code(rule_id: str, fired_at: datetime, metric_value: float, driver: dict | None) -> str:
    """Stable, human-quotable per-event id: AH-<YYYYMMDD>-<8 hex of sha256(values)>.

    Deterministic from the event's own values (rule, time, value, fired metric), so it
    is reproducible/auditable and content-bound — the same event never gets two codes.
    """
    s = (driver or {}).get("metric_field") if isinstance(driver, dict) else None
    basis = json.dumps({"r": rule_id, "t": fired_at.isoformat(), "v": metric_value, "s": s},
                       sort_keys=True, default=str)
    h = hashlib.sha256(basis.encode()).hexdigest()[:8]
    return f"AH-{fired_at:%Y%m%d}-{h}"


def _clauses_for(rule: AlertRule, metric_value: float) -> list[dict]:
    """Full per-metric detail for the history row. Composite → all clauses this cycle;
    single → the one metric it fired on."""
    detail = getattr(rule, "_clauses_detail", None)
    if detail:
        return list(detail)
    return [{
        "metric_field": rule.metric_field,
        "target_key": rule.target_key,
        "value": metric_value,
        "threshold_value": rule.threshold_value,
        "condition": rule.condition,
        "breached": True,
    }]


async def _advance_state_machine(
    rule: AlertRule,
    metric_value: float,
    condition_met: bool,
    db: AsyncSession,
    notify_queue: list[tuple[AlertRule, float, str, datetime]] | None = None,
) -> None:
    """Shared state machine for single and composite rules (P5).

    Notifications are enqueued for batch dispatch (P7 grouping) rather
    than sent immediately.  SSE broadcasts remain per-rule for real-time.
    """
    state_result = await db.execute(
        select(AlertState).where(AlertState.rule_id == rule.id)
    )
    state = state_result.scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)

    now = datetime.now(timezone.utc)

    # Phase C: stamp this evaluation (a real read reached here, so not degraded).
    prev_state = state.state
    state.last_evaluated_at = now
    state.last_value = metric_value
    state.last_read_degraded = False

    if condition_met:
        if state.state in ("INACTIVE", "RESOLVED"):
            # Re-arm on a fresh breach. RESOLVED must restart the sustain timer just like
            # INACTIVE — otherwise it was terminal: a rule that fired, resolved, then breached
            # AGAIN never re-fired (RESOLVED matched neither branch), so recurring problems
            # only ever alerted once.
            state.state = "PENDING"
            state.pending_since = now
            await db.flush()

        elif state.state == "PENDING":
            pending_since = state.pending_since
            if pending_since is not None:
                sustained_duration = (now - pending_since).total_seconds() / 60
                if sustained_duration >= rule.sustained_for_minutes:
                    state.state = "FIRING"
                    state.last_fired_at = now
                    state.last_notified_at = now
                    state.pending_since = None  # free the slot: reused as the clear-timer while FIRING
                    _driver = getattr(rule, "_fired_clause", None)
                    db.add(AlertLog(
                        rule_id=rule.id,
                        rule_name=rule.name,
                        severity=rule.severity,
                        metric_value_at_firing=metric_value,
                        notified_channels=rule.notify_channels,
                        fired_at=now,
                        event_code=_event_code(rule.id, now, metric_value, _driver),
                        rule_snapshot={
                            "name": rule.name,
                            "metric_field": rule.metric_field,
                            "aggregation": rule.aggregation,
                            "condition": rule.condition,
                            "threshold_value": rule.threshold_value,
                            "site_name": rule.site_name,
                            "target_name": getattr(rule, "_target_name", None),
                            # Composite: the exact clause that fired, so the recovery message
                            # describes the SAME metric instead of re-picking at resolve time.
                            "driver": _driver,
                            # Full per-metric detail for the history row: every clause read this
                            # cycle (composite = all links × metrics; single = the one metric).
                            "clauses": _clauses_for(rule, metric_value),
                            # Scan (app.* mode): the offending apps + who/where/whom detail, so the
                            # recovery message can name them even though no app is breaching anymore.
                            "scan_apps": getattr(rule, "_scan_apps", None) or None,
                            "scan_detail": getattr(rule, "_scan_detail", None) or None,
                        },
                    ))
                    await db.flush()

                    # Notify only on the PENDING -> FIRING transition. This block used
                    # to sit one level out, so every tick of the sustain window sent a
                    # notification: sustained_for_minutes gated the state change but
                    # not the alerting, turning a 15-minute debounce on a 60s tick into
                    # ~15 messages before the rule had even fired.
                    if notify_queue is not None:
                        notify_queue.append((rule, metric_value, "firing", state.last_fired_at or now))

                    # SSE stays per-rule (real-time)
                    await sse_broadcast("alert",
                        rule_id=rule.id,
                        rule_name=rule.name,
                        severity=rule.severity,
                        metric_value=metric_value,
                        fired_at=now.isoformat(),
                    )

        elif state.state == "FIRING":
            state.pending_since = None  # breached again → cancel any in-flight resolve clear-timer
            # Per-rule re-notify cadence: None → global default; 0 → notify once (no reminders).
            interval_min = rule.renotify_interval_minutes
            if interval_min is None:
                interval_min = settings.ALERT_RENOTIFY_INTERVAL_MINUTES
            if state.last_notified_at and interval_min > 0:
                renotify_seconds = interval_min * 60
                elapsed = (now - state.last_notified_at).total_seconds()
                if elapsed >= renotify_seconds:
                    state.last_notified_at = now
                    await db.flush()

                    # Enqueue re-notification (batch)
                    if notify_queue is not None:
                        notify_queue.append((rule, metric_value, "firing", state.last_fired_at or now))

                    await sse_broadcast("alert",
                        rule_id=rule.id,
                        rule_name=rule.name,
                        severity=rule.severity,
                        metric_value=metric_value,
                        fired_at=now.isoformat(),
                    )

    else:
        # Resolve hysteresis (anti-flap) mirrors the fire debounce: a rule that must breach
        # for sustained_for_minutes to FIRE must also read clear that same duration to RESOLVE
        # (symmetric fire-slow/resolve-slow). Bursty metrics (per-app scan speed) would
        # otherwise flap fire↔resolve on the first clear tick. pending_since is dormant while
        # FIRING → reuse it as the clear-timer (None → clear starts this tick). sustained_for=0
        # → resolve at once. PENDING never fired → resolve at once too (no message sent).
        do_resolve = state.state == "PENDING"
        if state.state == "FIRING":
            hysteresis = rule.sustained_for_minutes
            if hysteresis <= 0:
                do_resolve = True
            elif state.pending_since is None:
                state.pending_since = now  # start clear-timer, stay FIRING this tick
                await db.flush()
            elif (now - state.pending_since).total_seconds() / 60 >= hysteresis:
                do_resolve = True

        if do_resolve:
            was_firing = state.state == "FIRING"
            state.state = "RESOLVED"
            state.pending_since = None
            await db.flush()

            log_result = await db.execute(
                select(AlertLog)
                .where(AlertLog.rule_id == rule.id)
                .order_by(AlertLog.fired_at.desc())
                .limit(1)
            )
            alert_log = log_result.scalar_one_or_none()
            if alert_log and not alert_log.resolved_at:
                alert_log.resolved_at = now
                await db.flush()

            # Composite recovery must describe the clause that FIRED (from the AlertLog), not
            # whatever clause is now nearest its limit — else a packet-loss alert recovers as a
            # latency message. Re-find that clause in this cycle's reads and report its current
            # value; fall back to the cycle driver if the rule's clauses changed since firing.
            resolved_value = metric_value
            fired_driver = (alert_log.rule_snapshot or {}).get("driver") if alert_log else None
            if fired_driver:
                for c in getattr(rule, "_clauses_detail", None) or []:
                    if (c.get("metric_field") == fired_driver.get("metric_field")
                            and c.get("target_key") == fired_driver.get("target_key")):
                        # Adopt the fired clause's identity AND its current value TOGETHER, so the
                        # message's label/limit and value always describe the same clause. If no
                        # clause matches (rule edited since firing), leave _fired_clause as this
                        # cycle's driver and resolved_value as its value — still self-consistent.
                        rule._fired_clause = fired_driver
                        resolved_value = c["value"]
                        break

            # Scan mode: rehydrate the offending apps + detail from the fire snapshot so the
            # recovery message names them (no app is breaching now → a fresh query would find none).
            snap = (alert_log.rule_snapshot or {}) if alert_log else {}
            if snap.get("scan_apps") is not None:
                rule._scan_apps = snap.get("scan_apps") or []
                rule._scan_detail = snap.get("scan_detail") or None
                # Clean-value parity: this cycle's driver is some unrelated top app (nothing is
                # breaching now). Name the app that FIRED and report the value it fired at, so
                # target_name / metric_value / scan_apps_text all describe the SAME app ("YouTube
                # was 87.3 Mbps"), never a mismatched current number or a filter-label target.
                if rule._scan_apps:
                    _pt, _pv, _mk, _dir = _scan_metric_parse(rule.metric_field)
                    resolved_value = float(rule._scan_apps[0].get(_mk) or resolved_value)
                    _fired_app = rule._scan_apps[0].get("app")
                    rule._target_name = _fired_app or getattr(rule, "_target_name", None)
                    # The fired app's CURRENT speed this tick (was → now). None when it has fallen
                    # out of the top-N entirely (no reliable current number → the message says so).
                    rule._scan_recovered = (getattr(rule, "_scan_now", None) or {}).get(_fired_app)

            # Stamp the recovery reading onto the SAME history row (was → now per
            # metric), so the resolved entry carries the values it cleared at.
            if alert_log is not None:
                alert_log.rule_snapshot = {
                    **(alert_log.rule_snapshot or {}),
                    "resolved_clauses": _clauses_for(rule, resolved_value),
                    "resolved_value": resolved_value,
                }
                await db.flush()

            # Recovery notification — same channels that got the alert now get the
            # all-clear. Only for a rule that actually FIRED: a PENDING→RESOLVED rule
            # was still debouncing and never notified, so a "recovered" message would
            # reference an alert the operator never received.
            if was_firing and notify_queue is not None:
                notify_queue.append((rule, resolved_value, "resolved", state.last_fired_at or now))

            await sse_broadcast("resolved",
                rule_id=rule.id,
                rule_name=rule.name,
                severity=rule.severity,
                resolved_at=now.isoformat(),
            )

    if state.state != prev_state:
        state.last_state_change_at = now
        # ALERT audit trail: one row per state transition (fired / resolved /
        # pending). username="system" — the engine, not a person, drove it.
        _ALERT_EVENT = {"FIRING": "alert.fired", "RESOLVED": "alert.resolved", "PENDING": "alert.pending"}
        _ev = _ALERT_EVENT.get(state.state)
        if _ev:
            try:
                from app.services.system_logger import log_event
                log_event(
                    level="ALERT", category="alert", event=_ev,
                    message=f"{rule.name} @ {rule.site_name or '—'}: {prev_state} → {state.state} (value {metric_value})",
                    username="system", rule_id=rule.id,
                    details={"from": prev_state, "to": state.state, "value": metric_value,
                             "severity": rule.severity},
                )
            except Exception:
                pass

    await db.commit()


async def _mark_held(rule: AlertRule, db: AsyncSession) -> None:
    """Phase C: a degraded/held read — record the attempt without advancing state.

    Stamps last_evaluated_at + last_read_degraded so the UI shows a "data delayed"
    badge instead of a silent hold. State value is left untouched (no false resolve).
    """
    state_result = await db.execute(
        select(AlertState).where(AlertState.rule_id == rule.id)
    )
    state = state_result.scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)
    was_degraded = bool(state.last_read_degraded)
    state.last_evaluated_at = datetime.now(timezone.utc)
    state.last_read_degraded = True
    await db.commit()
    # Log only the transition INTO degraded — not every held tick — so a long
    # outage is one WARNING, not one per minute.
    if not was_degraded:
        try:
            from app.services.system_logger import log_event
            log_event(level="WARNING", category="health", event="health.opensearch_degraded",
                      message=f"Rule '{rule.name}' held: a data read returned no data (degraded/held)",
                      username="system", rule_id=rule.id,
                      details={"site": rule.site_name, "data_source": rule.data_source})
        except Exception:
            pass


# Sources whose "*" rule runs one lifecycle + one message per target (ping url / mtr path).
_PER_TARGET_SOURCES = ("ping", "mtr")


def _extract_target(rule: AlertRule, m: dict | None) -> float | None:
    if rule.data_source == "mtr":
        return _extract_mtr(rule.metric_field, rule.aggregation, m)
    return _extract_ping(rule.metric_field, rule.aggregation, m)


class _TargetView:
    """Per-target stand-in for a ping / mtr "*" rule in the notify queue.

    _flush_batch_notify renders one block per queue entry from rule attributes; this view
    overrides only the target identity (target_key, _target_name, _ping / _mtr vars) and the
    history row to stamp (_alert_log_id), delegating every other attribute to the rule.
    """

    def __init__(self, rule: AlertRule, key: str, m: dict, log_id: str | None):
        self._rule = rule
        self.target_key = key
        self._target_name = m.get("name") or key
        if rule.data_source == "mtr":
            self._mtr = _mtr_ctx(m)
        else:
            self._ping = _ping_ctx(key, m)
        self._alert_log_id = log_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._rule, name)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _from_iso(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


async def _evaluate_per_target(
    rule: AlertRule, group: dict, db: AsyncSession,
    notify_queue: list[tuple[AlertRule, float, str, datetime]],
) -> None:
    """Ping / MTR rule with target_key "*": an independent PENDING → FIRING → RESOLVED lifecycle
    per target (plans/2026-11-24_ping-monitor-alert-design.md §4.1; MTR plan §4), so each
    target (ping url / mtr series id) sends its own message and gets its own Alert History row.

    Sub-states live in AlertState.session_state ({key: {...}}, ISO timestamps) — the same
    column the session/iface monitors use, so no migration. Timing rules mirror
    _advance_state_machine: fire after sustained_for, resolve after the same clear time,
    re-notify on the rule's cadence. A target with no probes this tick holds. A target that
    is removed / disabled / marked expected-down is dropped without a recovery message (it
    stopped being monitored, it didn't recover); its open history row is closed.
    """
    state = (await db.execute(select(AlertState).where(AlertState.rule_id == rule.id))).scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)
    now = datetime.now(timezone.utc)
    prev_rule_state = state.state
    old: dict = dict(state.session_state or {})
    subs: dict[str, dict] = {}
    cluster_tag = rule.site_name or ""
    code_ns = rule.data_source  # "ping" keeps its existing event-code namespace
    interval_min = rule.renotify_interval_minutes
    if interval_min is None:
        interval_min = settings.ALERT_RENOTIFY_INTERVAL_MINUTES

    async def _close_log(log_id: str | None, snapshot_extra: dict) -> None:
        row = await db.get(AlertLog, log_id) if log_id else None
        if row is not None and not row.resolved_at:
            row.resolved_at = now
            row.rule_snapshot = {**(row.rule_snapshot or {}), **snapshot_extra}

    for url, m in group.items():
        if m.get("expected_down"):
            continue
        sub = dict(old.get(url) or {"state": "INACTIVE"})
        val = _extract_target(rule, m)
        if val is None:  # no probes this tick → hold this target
            subs[url] = sub
            continue
        sub["last_value"] = val
        met = _check_condition(val, rule.condition, rule.threshold_value)
        st = sub.get("state", "INACTIVE")

        if met:
            sub.pop("clear_since", None)
            if st in ("INACTIVE", "RESOLVED"):
                sub.update(state="PENDING", pending_since=_iso(now))
            elif st == "PENDING":
                since = _from_iso(sub.get("pending_since")) or now
                if (now - since).total_seconds() / 60 >= rule.sustained_for_minutes:
                    name = m.get("name") or url
                    log = AlertLog(
                        rule_id=rule.id, rule_name=rule.name, severity=rule.severity,
                        metric_value_at_firing=val, notified_channels=rule.notify_channels,
                        fired_at=now,
                        event_code=_event_code(rule.id, now, val, {"metric_field": f"{code_ns}:{cluster_tag}:{url}"}),
                        rule_snapshot={
                            "name": rule.name, "metric_field": rule.metric_field,
                            "aggregation": rule.aggregation, "condition": rule.condition,
                            "threshold_value": rule.threshold_value, "site_name": rule.site_name,
                            "target_name": name, "target_key": url,
                            "_code_key": f"{code_ns}:{cluster_tag}:{url}",
                            "clauses": [{"metric_field": rule.metric_field, "target_key": url,
                                         "value": val, "threshold_value": rule.threshold_value,
                                         "condition": rule.condition, "breached": True}],
                        },
                    )
                    db.add(log)
                    await db.flush()
                    sub.update(state="FIRING", fired_at=_iso(now), notified_at=_iso(now), log_id=log.id)
                    sub.pop("pending_since", None)
                    state.last_fired_at = now
                    notify_queue.append((cast(AlertRule, _TargetView(rule, url, m, log.id)), val, "firing", now))
                    await sse_broadcast("alert", rule_id=rule.id, rule_name=f"{rule.name} — {name}",
                                        severity=rule.severity, metric_value=val, fired_at=now.isoformat())
            elif st == "FIRING":
                last = _from_iso(sub.get("notified_at"))
                if last and interval_min > 0 and (now - last).total_seconds() >= interval_min * 60:
                    sub["notified_at"] = _iso(now)
                    fired = _from_iso(sub.get("fired_at")) or now
                    notify_queue.append((cast(AlertRule, _TargetView(rule, url, m, sub.get("log_id"))),
                                         val, "firing", fired))
        else:
            if st == "PENDING":
                sub = {"state": "INACTIVE", "last_value": val}
            elif st == "FIRING":
                clear = _from_iso(sub.get("clear_since"))
                if rule.sustained_for_minutes > 0 and clear is None:
                    sub["clear_since"] = _iso(now)
                elif rule.sustained_for_minutes <= 0 or (now - clear).total_seconds() / 60 >= rule.sustained_for_minutes:  # type: ignore[operator]
                    fired = _from_iso(sub.get("fired_at")) or now
                    await _close_log(sub.get("log_id"), {
                        "resolved_value": val,
                        "resolved_clauses": [{"metric_field": rule.metric_field, "target_key": url,
                                              "value": val, "threshold_value": rule.threshold_value,
                                              "condition": rule.condition, "breached": False}],
                    })
                    notify_queue.append((cast(AlertRule, _TargetView(rule, url, m, sub.get("log_id"))),
                                         val, "resolved", fired))
                    await sse_broadcast("resolved", rule_id=rule.id, rule_name=f"{rule.name} — {m.get('name') or url}",
                                        severity=rule.severity, resolved_at=now.isoformat())
                    sub = {"state": "RESOLVED", "last_value": val}
        subs[url] = sub

    # Targets no longer monitored: close any open history row, no recovery message.
    for url, sub in old.items():
        if url not in subs and sub.get("state") == "FIRING":
            await _close_log(sub.get("log_id"), {"resolved_reason": "target no longer monitored"})

    firing = sum(1 for x in subs.values() if x.get("state") == "FIRING")
    pending = sum(1 for x in subs.values() if x.get("state") == "PENDING")
    if firing:
        state.state = "FIRING"
    elif pending:
        state.state = "PENDING"
    else:
        state.state = "RESOLVED" if prev_rule_state == "FIRING" else "INACTIVE"
    state.session_state = subs  # new dict → JSONB change is detected
    state.last_value = float(firing)
    state.last_evaluated_at = now
    state.last_read_degraded = False
    state.pending_since = None
    if state.state != prev_rule_state:
        state.last_state_change_at = now
    await db.commit()


async def _evaluate_composite_rule(
    rule: AlertRule, group_cache: dict | None = None
) -> tuple[float | None, bool, dict | None]:
    """Evaluate a composite rule's clauses and combine with AND/OR.

    Returns (metric_value, condition_met, driver). `driver` is the clause the
    notification should describe — the breaching clause with the largest value
    (or, if none breach, the largest-value clause) — as
    {metric_field, condition, threshold_value, value}. metric_value == driver's
    value, so the message's value and its limit come from the SAME clause (the
    top-level rule columns are only a mirror of clause[0], so rendering
    rule.threshold_value showed the wrong link's limit).
    Returns (None, False, None) if no clauses could be evaluated.

    If group_cache is provided, clauses reuse the pre-fetched OpenSearch
    results from the same cycle (§9.4). Without it, falls back to direct
    _run_group_query (test/standalone path).
    """
    if not rule.clauses:
        return None, False, None

    clauses_detail: list[dict] = []  # {value, breached, metric_field, condition, threshold_value}

    for clause in rule.clauses:
        ds_raw = clause.get("data_source")
        mf_raw = clause.get("metric_field")
        if not isinstance(ds_raw, str) or not isinstance(mf_raw, str):
            continue
        ds = ds_raw
        mf = mf_raw
        cond = clause.get("condition", ">")
        thresh = float(clause.get("threshold_value", 0.0) or 0.0)
        # `.get(key, default)` only falls back when the key is ABSENT — a clause storing
        # evaluation_window_minutes:null returns None, so use `or` to fall back to the rule window.
        window = clause.get("evaluation_window_minutes") or rule.evaluation_window_minutes
        target_key = clause.get("target_key")
        aggregation = clause.get("aggregation", "avg")

        # §9.4: read from the cycle's pre-fetched cache when available (4-tuple key; composite
        # appid clauses use the unfiltered path → sig None).
        cache_key = (ds, rule.site_name, window, None)
        if group_cache is not None and cache_key in group_cache:
            group_result = group_cache[cache_key]
        else:
            group_result = await _run_group_query(ds, rule.site_name, window)
        if group_result is None:
            break  # one clause failed → whole rule fails

        val = _extract_per_rule_value_flat(ds, mf, group_result, target_key, aggregation)
        if val is None:
            break

        clauses_detail.append({
            "value": val,
            "breached": _check_condition(val, cond, thresh),
            "metric_field": mf,
            "condition": cond,
            "threshold_value": thresh,
            "data_source": ds,
            "target_key": target_key,
        })

    if len(clauses_detail) != len(rule.clauses):
        return None, False, None  # incomplete evaluation

    # Combine with AND/OR
    notify_when = rule.notify_when or "any"
    condition_met = all(c["breached"] for c in clauses_detail) if notify_when == "all" \
        else any(c["breached"] for c in clauses_detail)

    # Driver = the clause the message describes. Prefer breaching clauses so value+limit
    # match the reason it fired; if none breach (recovery), the clause CLOSEST to its own
    # limit — normalized per-clause so a recovered packet-loss-5% rule keeps describing
    # packet loss instead of borrowing a higher-raw-value latency clause's "limit > 100".
    breaching = [c for c in clauses_detail if c["breached"]]
    driver = max(breaching or clauses_detail, key=_clause_severity)
    # Keep this cycle's per-clause reads so the RESOLVE path can re-find the clause that
    # actually fired (stored in the AlertLog) and report ITS current value — otherwise a
    # recovery re-picks the nearest-limit clause and describes a different metric than the alert.
    rule._clauses_detail = clauses_detail
    return driver["value"], condition_met, driver


# ponytail: _extract_per_rule_value but takes flat data_source/metric_field instead of a rule object
def _extract_per_rule_value_flat(
    data_source: str, metric_field: str, group_result: float | list[Any] | dict[Any, Any] | None,
    target_key: str | None = None, aggregation: str = "avg",
) -> float | None:
    """Same logic as _extract_per_rule_value but accepts flat params (P5 composite).

    target_key + aggregation are carried per-clause so interface_stats (needs an ifIndex)
    and device_uptime (per-device) clauses resolve exactly like a single rule."""
    if group_result is None:
        return None
    try:
        if data_source == "ha_resource":
            if isinstance(group_result, list):
                if metric_field == "num_active":
                    return float(len(group_result))
                if group_result and metric_field.startswith("ha_member."):
                    field_name = metric_field.split(".", 1)[1]
                    return float(group_result[0].get(field_name, 0) or 0)
            return 0.0
        if data_source == "appid_flow":
            if isinstance(group_result, dict):
                return _extract_appid_flow(metric_field, group_result)
            return 0.0
        if data_source in ("vpn_ssl", "vpn_ipsec"):
            return _extract_vpn_usage(metric_field, group_result)
        if data_source == "sdwan_sla":
            if isinstance(group_result, dict):
                base_key, link_idx = _parse_sdwan_metric_field(metric_field)
                if "_link" not in metric_field and target_key:
                    try:
                        link_idx = int(target_key) - 1
                    except (TypeError, ValueError):
                        link_idx = 0
                vals = group_result.get(base_key, [0.0])
                if isinstance(vals, list):
                    return float(vals[link_idx] if 0 <= link_idx < len(vals) else 0.0)
                return float(vals or 0.0)
            return 0.0
        if data_source == "interface_stats":
            # Needs the clause's target_key (ifIndex); without one the interface can't be
            # picked → 0 so a mis-authored clause can't false-fire.
            if isinstance(group_result, dict):
                return _extract_interface_stats(metric_field, target_key, aggregation, group_result)
            return 0.0
        if data_source == "device_uptime":
            # target_key optional — blank = "any device at the site" reduction.
            # collector_gap is site-level (target_key ignored).
            if isinstance(group_result, dict):
                return _extract_device_uptime(metric_field, target_key, group_result)
            return None
        if data_source == "interface_state":
            if isinstance(group_result, dict):
                return _extract_interface_state(metric_field, target_key, group_result)
            return None
        if data_source == "interface_errors":
            if isinstance(group_result, dict):
                return _extract_interface_errors(target_key, group_result)
            return 0.0
        return None
    except (TypeError, ValueError, IndexError):
        return None
async def _stamp_sent_payloads(
    notify_queue: list[tuple[AlertRule, float, str, datetime]],
    subject: str, per_rule_bodies: list[str], sent_results: dict[str, bool], sent_at: str,
) -> None:
    """Record the sent subject/body + per-channel ok onto each rule's latest AlertLog,
    keyed by firing/resolved.

    per_rule_bodies is the batch's per-rule message segments, aligned 1:1 with notify_queue
    (== the message body's `outputs`). Each event stores ONLY its own segment — otherwise a
    batch of simultaneous alerts cross-posts every rule's message into every event's history
    (e.g. an Interface event showing the SSL-VPN message too). Never raises — history stamping
    must not break sends."""
    try:
        # 1:1 alignment is the invariant (one appended line per queue entry). If it ever breaks,
        # fall back to the combined body so no message text is lost — just not split per event.
        aligned = len(per_rule_bodies) == len(notify_queue)
        combined = "\n\n".join(per_rule_bodies)
        channels = sorted(sent_results.keys())
        ok = all(sent_results.values()) if sent_results else False
        async with AsyncSessionLocal() as db:
            for i, (rule, _mv, event, _fired) in enumerate(notify_queue):
                key = "resolved" if event == "resolved" else "firing"
                payload = {
                    "channels": channels,
                    "subject": subject,
                    "body": per_rule_bodies[i] if aligned else combined,
                    "ok": ok,
                    "results": sent_results,
                    "sent_at": sent_at,
                }
                # Ping per-target entries know their own history row; others use the latest.
                log_id = getattr(rule, "_alert_log_id", None)
                if log_id:
                    row = await db.get(AlertLog, log_id)
                else:
                    row = (await db.execute(
                        select(AlertLog).where(AlertLog.rule_id == rule.id)
                        .order_by(AlertLog.fired_at.desc()).limit(1)
                    )).scalar_one_or_none()
                if row is not None:
                    row.sent_payloads = {**(row.sent_payloads or {}), key: payload}
            await db.commit()
    except Exception as e:
        logger.warning("sent_payloads stamp failed: %s", e)


async def _dispatch_notifications(notify_queue: list[tuple[AlertRule, float, str, datetime]]) -> None:
    """Send this tick's notifications.

    Ping and MTR alerts go out as ONE message per target (decided 2026-11-25): each entry is
    flushed on its own, so two targets going down in the same tick are two Telegram
    messages, not two blocks in one. Every other source keeps the P7 grouped digest.
    Both paths share _flush_batch_notify (templates, per-topic routing, history stamp).
    """
    single = [e for e in notify_queue if e[0].data_source in _PER_TARGET_SOURCES]
    grouped = [e for e in notify_queue if e[0].data_source not in _PER_TARGET_SOURCES]
    if grouped:
        await _flush_batch_notify(grouped)
    for entry in single:
        await _flush_batch_notify([entry])


async def _flush_batch_notify(notify_queue: list[tuple[AlertRule, float, str, datetime]]) -> None:
    """Send batched notifications — one grouped message per channel (P7).

    Instead of one message per rule, aggregates all pending notifications
    into a single message per notification channel.

    §9.5: per-rule line rendering via Jinja2 SandboxedEnvironment, if the
    rule's template has a body_template. Rules without a template use the
    legacy hardcoded line format.
    """
    if not notify_queue:
        return

    now_str = datetime.now(_WIB).strftime("%d %b %Y %H:%M:%S WIB")

    # Adapt the header/subject to content: an all-clear batch reads as a recovery; any
    # still-firing rule keeps the alert framing.
    n_res = sum(1 for _, _, ev, _ in notify_queue if ev == "resolved")
    n_fire = len(notify_queue) - n_res
    title = "✅ NOD Recovery Summary" if n_res and not n_fire else "🛑 NOD Alert Summary"

    # Build aggregated message
    lines = [f"{title} — {now_str}", "━" * 35]
    sev_emoji = {"CRITICAL": "🔴", "WARNING": "⚠️", "INFO": "ℹ️"}

    # §9.5: pre-fetch all referenced templates in one query
    template_ids = {r.template_id for r, _, _, _ in notify_queue if r.template_id}
    template_body: dict[str, str] = {}
    if template_ids:
        from app.db.models import AlertTemplate
        from app.db.session import AsyncSessionLocal
        try:
            async with AsyncSessionLocal() as tdb:
                result = await tdb.execute(
                    select(AlertTemplate.id, AlertTemplate.body_template)
                    .where(AlertTemplate.id.in_(template_ids))
                )
                template_body = {row[0]: row[1] for row in result.all() if row[1]}
        except Exception as e:
            logger.error("Failed to fetch alert templates: %s", e)

    # §11.1: pre-fetch the message templates for the per-rule line. Resolution order is
    # assigned (active) template → active default template → AlertTemplate body →
    # hardcoded, so different rules can use different templates (multi-use) and rules
    # with none fall to the admin-chosen default. Only ACTIVE templates render; an
    # inactive/retired one is skipped and the rule falls through. Prefer line_template
    # (the batch line), fall back to body_template.
    nt_ids = {r.notification_template_id for r, _, _, _ in notify_queue if r.notification_template_id}
    nt_line: dict[str, str] = {}
    default_line: str | None = None
    try:
        from app.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as tdb:
            if nt_ids:
                result = await tdb.execute(
                    select(NotificationTemplate.id, NotificationTemplate.line_template,
                           NotificationTemplate.body_template)
                    .where(NotificationTemplate.id.in_(nt_ids))
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )
                nt_line = {row[0]: (row[1] or row[2]) for row in result.all() if (row[1] or row[2])}
            drow = (await tdb.execute(
                select(NotificationTemplate.line_template, NotificationTemplate.body_template)
                .where(NotificationTemplate.is_default == True)  # noqa: E712
                .where(NotificationTemplate.is_active == True)  # noqa: E712
                .limit(1)
            )).first()
            if drow:
                default_line = drow[0] or drow[1]
    except Exception as e:
        logger.error("Failed to fetch notification templates: %s", e)

    for rule, mv, event, fired_orig in notify_queue:
        sev = sev_emoji.get(rule.severity, "🔔")
        resolved = event == "resolved"
        # Composite: describe the clause that actually fired, not the top-level clause[0]
        # mirror (a composite's rule.threshold_value is a stale copy of clause[0], so a
        # packet-loss-5% rule showed "limit > 100"). Single rules: driver is absent → use
        # the rule's own columns.
        drv = getattr(rule, "_fired_clause", None)
        eff_metric_field = drv["metric_field"] if drv else rule.metric_field
        eff_condition = drv["condition"] if drv else rule.condition
        eff_threshold = drv["threshold_value"] if drv else rule.threshold_value
        # Friendly name + unit of the clause that fired, so a template renders "Latency: 142 ms"
        # instead of hardcoding "Packet Loss: 142 %" for whatever clause happened to drive it.
        metric_label, metric_unit = _metric_label_unit(eff_metric_field)
        # Scan mode (metric_field "app.<path>.<metric>"): the friendly metric is the direction
        # (Download/Upload/Total) in Mbps — _metric_label_unit's dotted-path title-case is wrong here.
        _is_scan = rule.data_source == "appid_flow" and (rule.metric_field or "").startswith("app.")
        _scan_metric_key = "download_mbps"
        if _is_scan:
            _pt, _pv, _scan_metric_key, _dir = _scan_metric_parse(rule.metric_field)
            metric_label, metric_unit = _dir, "Mbps"
        # Interface throughput is Mbps in BOTH threshold modes (absolute, or "% of link max"
        # where threshold_value = link_max × %). So metric_value + threshold_value are Mbps —
        # the seeded template used to print them with a "%" (only right by luck when link
        # max = 100). Expose link_max + a real utilization% so a template renders either unit
        # honestly. Non-throughput rules → link_max None → the % vars are None (StrictUndefined-safe).
        link_max = getattr(rule, "link_max_mbps", None) or None
        utilization_pct = round(mv / link_max * 100, 1) if link_max else None
        threshold_pct = round(eff_threshold / link_max * 100, 1) if link_max else None
        # Friendly target name (interface / SD-WAN link / device / appid filter) from eval time.
        target_name = getattr(rule, "_target_name", None)
        eff_target_key = drv.get("target_key") if drv else rule.target_key
        _ping: dict = getattr(rule, "_ping", None) or {}
        _mtr: dict = getattr(rule, "_mtr", None) or {}
        # appid_flow scoping, broken out so a template can show app / protocol / port separately.
        appid_f = _appid_filter_for(rule) or {}
        filter_app = appid_f.get("app")
        filter_proto = appid_f.get("protocol")
        filter_port = appid_f.get("port")
        filter_app_not = appid_f.get("app_not")
        filter_proto_not = appid_f.get("protocol_not")
        filter_port_not = appid_f.get("port_not")
        filter_label = _appid_filter_label(appid_f or None)
        # VPN capacity extras — count + consumed volume in MB, so a template can show the whole
        # picture regardless of which metric (count / total / top-user) the rule fired on.
        vpn = getattr(rule, "_vpn_usage", None) or {}
        vpn_active_users = vpn.get("count")
        vpn_total_mb = round(vpn["total_bytes"] / 1_000_000, 1) if vpn.get("total_bytes") is not None else None
        vpn_top_user_mb = round(vpn["top_user_bytes"] / 1_000_000, 1) if vpn.get("top_user_bytes") is not None else None
        # The fired value in MB/GB when the metric is a byte volume (total_bytes/top_user_bytes).
        is_vol = eff_metric_field in ("total_bytes", "top_user_bytes")
        # WHO consumed it: the per-user breakdown, so a template can name the offending users
        # instead of only counting them. vpn_over_users = the users whose own usage exceeds the
        # rule's threshold (a per-user metric); vpn_top_user = the single heaviest.
        vpn_top_users = vpn.get("top_users") or []
        vpn_top_user = vpn_top_users[0]["user"] if vpn_top_users else None
        _over = [u for u in vpn_top_users if u.get("bytes", 0) > eff_threshold] if is_vol else []
        vpn_over_users = [{"user": u["user"], "mb": round(u["bytes"] / 1_000_000, 1)} for u in _over]
        vpn_over_users_text = ", ".join(f'{u["user"]} ({u["mb"]} MB)' for u in vpn_over_users) or None
        # Scan mode: name the offending app(s) + who used them (source IPs), where they went out
        # (egress interface), and to whom (dest AS org), plus the per-APP traffic volume. Detail is
        # focused on the driver (worst) app; scan_apps_text still lists the top 1–2 by speed. All
        # vars are always present (None for non-scan) so StrictUndefined never trips a template.
        _scan_apps = getattr(rule, "_scan_apps", None) or []
        _scan_detail = getattr(rule, "_scan_detail", None) or {}
        scan_apps_text = None
        # All scan_* vars are always present (None for non-scan / no detail) so StrictUndefined
        # never trips a template. Port + protocol + destination-IP are the "what service" pair the
        # operationally-meaningful fields for internal-path alerts (SMB, MSSQL, WinRM traffic etc.)
        # — they answer "MS-SQL over 1433/TCP from 192.168.1.10 → 10.10.10.5" without the operator
        # having to open the Raw Data page.
        scan_volume_text = scan_src_ips_text = scan_egress_text = scan_dst_orgs_text = None
        scan_protocols_text = scan_ports_text = scan_dst_ips_text = scan_ingress_text = None
        if _scan_apps:
            scan_apps_text = ", ".join(
                f'{a.get("app")} ({round(float(a.get(_scan_metric_key) or 0.0), 1)} Mbps)'
                for a in _scan_apps) or None
            _driver = _scan_apps[0].get("app")
            _d = _scan_detail.get(_driver) if isinstance(_scan_detail, dict) else None
            if _d:
                scan_volume_text = _fmt_bytes(_d.get("total_bytes") or 0)
                scan_src_ips_text = ", ".join(
                    f'{s.get("ip")} ({_fmt_bytes(s.get("bytes") or 0)})'
                    for s in (_d.get("src_ips") or [])) or None
                # dst_ips: same shape as src_ips (ip + bytes). Operator can see "where the traffic went".
                scan_dst_ips_text = ", ".join(
                    f'{s.get("ip")} ({_fmt_bytes(s.get("bytes") or 0)})'
                    for s in (_d.get("dst_ips") or [])) or None
                scan_ingress_text = ", ".join(_d.get("ingress") or []) or None
                scan_egress_text = ", ".join(_d.get("egress") or []) or None
                scan_dst_orgs_text = ", ".join(_d.get("dst_orgs") or []) or None
                # protocols: protocol names (TCP/UDP/ICMP/...). One name covers most internal flows.
                # Falls back to "—" only when the bucket key is genuinely missing — never to "0".
                scan_protocols_text = ", ".join(_d.get("protos") or []) or None
                # ports: list of {port: int|None, bytes: int}. Render as "443 (1.2 GB), 80 (240.0 MB)"
                # so the operator sees "the high-volume port" first. None = unmapped (rare; missing_bucket).
                _ports = _d.get("ports") or []
                if _ports:
                    scan_ports_text = ", ".join(
                        f'{p["port"] if p.get("port") is not None else "—"}({_fmt_bytes(p.get("bytes") or 0)})'
                        for p in _ports) or None
        # Recovery was→now: on a scan resolve, mv is the fire value ("was"); _scan_recovered is the
        # fired app's current speed ("now"), None if it fell out of the top-N. Drop = was − now.
        # Always present (StrictUndefined-safe): known=False for fire / non-scan / app-gone.
        scan_recovered_mbps = scan_drop_mbps = None
        scan_recovered_known = False
        if resolved and _scan_apps:
            _rv = getattr(rule, "_scan_recovered", None)
            if _rv is not None:
                scan_recovered_mbps = round(float(_rv), 1)
                scan_drop_mbps = round(max(0.0, float(mv) - float(_rv)), 1)
                scan_recovered_known = True
        # SD-WAN composite: the FULL per-link, per-metric breakdown (EVERY clause, not just the
        # driver) so one message lists Latency / Jitter / Packet Loss / State for every link,
        # marked breached vs ok — same shape on firing and resolved. Empty for non-sdwan rules.
        # Built from this cycle's _clauses_detail, so the resolve message shows the healthy values.
        sdwan_links: list[dict] = []
        _sd = [c for c in (getattr(rule, "_clauses_detail", None) or [])
               if c.get("data_source") == "sdwan_sla"]
        if _sd:
            from app.schemas.sdwan_resource_vpn import SITE_LINK_LABELS
            _labels = SITE_LINK_LABELS.get(rule.site_name, {})
            _by_link: dict[str, dict] = {}
            for c in _sd:
                tk = str(c.get("target_key") or "")
                slot = _by_link.setdefault(tk, {
                    "label": _labels.get(f"link{tk}", f"Link {tk}") if tk else "—", "metrics": []})
                mf = c.get("metric_field") or ""
                is_status = "status" in mf
                mlabel, munit = _metric_label_unit(mf)
                v = float(c.get("value") or 0.0)
                slot["metrics"].append({
                    "name": "State" if is_status else mlabel,
                    "value": round(v, 2), "unit": munit,
                    "limit": c.get("threshold_value"),
                    "breached": bool(c.get("breached")),
                    "is_status": is_status, "up": v < 1,
                })
            sdwan_links = [_by_link[k] for k in
                           sorted(_by_link, key=lambda x: int(x) if x.isdigit() else 99)]
        metric_mb = round(mv / 1_000_000, 1) if is_vol else None
        threshold_mb = round(eff_threshold / 1_000_000, 1) if is_vol else None
        # Original first-trigger time (stable across 30-min reminders); sent_at is this
        # message's time. A reminder keeps fired_at = the original fire, so the operator
        # sees how long the still-unresolved issue has been firing.
        fired_str = (fired_orig.astimezone(_WIB).strftime("%d %b %Y %H:%M:%S WIB")
                     if fired_orig else now_str)
        # Resolution: assigned (active) template → the rule's own AlertTemplate body →
        # active default → hardcoded. The AlertTemplate (built from the rule's template) is
        # more specific than the generic active default, so it must win — otherwise activating
        # the default would shadow every AlertTemplate's tailored body. nt_line only holds
        # active templates, so an inactive assignment falls through here.
        tmpl_text = (
            (nt_line.get(rule.notification_template_id) if rule.notification_template_id else None)
            or (template_body.get(rule.template_id) if rule.template_id else None)
            or default_line
        )
        # A recovery only renders through the template if that template branches on
        # `event` ({% if event == 'resolved' %}…) — otherwise an alert-worded template
        # would describe a resolved rule as if it were still firing. Templates that don't
        # mention `event` fall to the event-aware hardcoded line below. ponytail: substring
        # test, not a parse — mentioning `event` is how a template opts into recovery text.
        if tmpl_text and (not resolved or "event" in tmpl_text):
            # The seeded AlertTemplates use flat var names ({{ name }}, {{ metric_value }});
            # §11.1 NotificationTemplates use nested {{ rule.* }}. Provide both so either renders.
            ctx = {
                "rule": {
                    "name": rule.name,
                    "severity": rule.severity,
                    "site_name": rule.site_name,
                    "metric_field": eff_metric_field,
                    "condition": eff_condition,
                    "threshold_value": eff_threshold,
                },
                # Flat aliases for the seeded AlertTemplates.
                "name": rule.name,
                "severity": rule.severity,
                "site_name": rule.site_name,
                "metric_field": eff_metric_field,
                "condition": eff_condition,
                "threshold_value": eff_threshold,
                "threshold": eff_threshold,
                # Metric name + unit of the fired clause (SD-WAN composite: Packet Loss/Latency/Jitter).
                "metric_label": metric_label,
                "metric_unit": metric_unit,
                "metric_value": mv,
                # Interface throughput extras (None for other sources / absolute mode):
                "link_max_mbps": link_max,
                "utilization_pct": utilization_pct,
                "threshold_pct": threshold_pct,
                # Friendly target: interface name / SD-WAN link name / device hostname /
                # appid filter label.
                "target_name": target_name,
                "target_key": eff_target_key,
                # appid_flow scoping (None when not an appid rule or unfiltered):
                "filter_app": filter_app,
                "filter_proto": filter_proto,
                "filter_port": filter_port,
                # appid exclude scope (None when the rule has no exclude twin):
                "filter_app_not": filter_app_not,
                "filter_proto_not": filter_proto_not,
                "filter_port_not": filter_port_not,
                "filter_label": filter_label,
                # Scan mode (None for non-scan rules): offending app(s) + who/where/whom + volume.
                "scan_apps": _scan_apps or None,
                "scan_apps_text": scan_apps_text,
                "scan_volume_text": scan_volume_text,
                "scan_src_ips_text": scan_src_ips_text,
                "scan_ingress_text": scan_ingress_text,
                "scan_egress_text": scan_egress_text,
                "scan_dst_orgs_text": scan_dst_orgs_text,
                # Scan WHAT-service triplet: protocol + port + dest IP — the "MS-SQL over 1433/TCP
                # from src → dst" answer the inter-site / intra-lan operator needs to triage without
                # opening the Raw Data page. None for non-scan rules.
                "scan_protocols_text": scan_protocols_text,
                "scan_ports_text": scan_ports_text,
                "scan_dst_ips_text": scan_dst_ips_text,
                # Scan recovery was→now (resolve only; known=False on fire / app fell out of top-N):
                "scan_recovered_mbps": scan_recovered_mbps,
                "scan_drop_mbps": scan_drop_mbps,
                "scan_recovered_known": scan_recovered_known,
                # SD-WAN composite full per-link/per-metric report (empty list for non-sdwan rules):
                "sdwan_links": sdwan_links,
                # VPN capacity (None for non-VPN rules):
                "vpn_active_users": vpn_active_users,
                "vpn_total_mb": vpn_total_mb,
                "vpn_top_user_mb": vpn_top_user_mb,
                # WHO exceeded: heaviest user's name, the over-threshold users [{user, mb}],
                # and a ready-joined string (the sandbox has no `join` filter).
                "vpn_top_user": vpn_top_user,
                "vpn_over_users": vpn_over_users,
                "vpn_over_users_text": vpn_over_users_text,
                "metric_mb": metric_mb,
                "threshold_mb": threshold_mb,
                # Ping target reading (None for non-ping rules):
                "ping_url": _ping.get("url"),
                "ping_loss_pct": _ping.get("loss_pct"),
                "ping_avg_ms": _ping.get("avg_ms"),
                "ping_last_ok_at": _ping.get("last_ok_at"),
                # MTR path reading / last change (None for non-mtr rules):
                **{f"mtr_{k}": _mtr.get(k) for k in _MTR_CTX_KEYS},
                "data_source": rule.data_source,
                "aggregation": rule.aggregation,
                "fired_at": fired_str,
                "sent_at": now_str,
                # Fire vs resolve — lets one template render both ({% if event == 'resolved' %}).
                "event": event,
                "event_label": "Resolved" if resolved else "Firing",
            }
            try:
                lines.append(_render_template(tmpl_text, ctx))
                continue
            except Exception as e:
                # ponytail: render error falls back to hardcoded line — never
                # lose the alert to a template typo
                logger.error("Template render failed for rule %s: %s — falling back to hardcoded", rule.id, e)
        # Escape name/site — a rule name with a stray '<' must not break HTML mode if the
        # batch turns out HTML (from another rule's template). Plain mode is unaffected.
        nm = html.escape(rule.name)
        st = html.escape(rule.site_name or "—")
        # Include the current value AND the configured threshold so even the template-less
        # fallback answers "what value hit, and what was the limit".
        if resolved:
            lines.append(f"✅ [RESOLVED] {nm} @ {st}: recovered (now {mv}, limit {eff_condition} {eff_threshold})")
        else:
            lines.append(f"{sev} [{rule.severity}] {nm} @ {st}: {mv} (limit {eff_condition} {eff_threshold})")

    # If any rule rendered an HTML template, send the rich blocks as one HTML message
    # (grouped, matching the Grafana style) and drop the plain summary header. Otherwise
    # the classic plain-text digest. `outputs` are the per-rule strings after header+rule.
    outputs = lines[2:]
    is_html = any("<b>" in s for s in outputs)
    if is_html:
        body = "\n\n".join(outputs)
        parse_mode: str | None = "HTML"
    else:
        body = "\n".join(lines)
        parse_mode = None

    # Load channels and send — only the ones the firing rules actually want
    # (§9.3: was sending to every enabled channel; now respects rule.notify_channels).
    try:
        from app.services.notifier_helper import send_alert, load_channel_configs

        fired_channels = {ch for rule, _, _, _ in notify_queue for ch in rule.notify_channels}

        # load_channel_configs DECRYPTS the secrets (bot token etc.) and returns only enabled
        # channels. The batch path used to pass the raw NotificationConfig.config straight from
        # the DB — still ENCRYPTED — so Telegram received a garbage token, rejected every send,
        # and the error was swallowed: alerts fired but no message ever arrived.
        db_configs = await load_channel_configs()
        # System Logs: record every send outcome so "was the resolve message
        # actually delivered?" is answerable from the UI (the question that
        # motivated this feature). Never let logging break the send.
        from app.services.system_logger import log_event
        _rule_names = [r.name for r, _, _, _ in notify_queue]
        _primary_rule_id = notify_queue[0][0].id if len(notify_queue) == 1 else None
        _send_meta = {"firing": n_fire, "resolved": n_res, "rules": _rule_names[:8], "subject": title}
        sent_results: dict[str, bool] = {}

        def _assemble(idxs: list[int]) -> str:
            # Rebuild a body from a subset of per-rule segments (outputs are 1:1 with notify_queue).
            # HTML batches drop the plain header (matches the full-batch body); plain keep lines[0:2].
            segs = [outputs[i] for i in idxs]
            return "\n\n".join(segs) if is_html else "\n".join(lines[:2] + segs)

        for channel in fired_channels:
            cfg = db_configs.get(channel)
            if not cfg:
                log_event(level="WARNING", category="notify", event="notify.channel_unconfigured",
                          message=f"Channel '{channel}' wanted by a firing rule is not enabled/configured",
                          username="system", rule_id=_primary_rule_id, details=_send_meta)
                continue  # channel not enabled/configured in Settings → nothing to send to
            # Telegram routes per forum topic: group the firing rules by telegram_thread_id and
            # send ONE message per topic (None → General). Other channels get one merged message.
            if channel == "telegram":
                topic_groups: dict = defaultdict(list)
                for _i, (_r, _mv, _ev, _ft) in enumerate(notify_queue):
                    topic_groups[_r.telegram_thread_id].append(_i)
                sends = [(_assemble(idxs), tid) for tid, idxs in topic_groups.items()]
            else:
                sends = [(body, None)]
            try:
                ch_ok = True
                for sub_body, tid in sends:
                    ok = await send_alert(channel, cfg, subject=title, body=sub_body,
                                          parse_mode=parse_mode, thread_id=tid)
                    ch_ok = ch_ok and bool(ok)
                sent_results[channel] = ch_ok
                if ch_ok:
                    log_event(level="INFO", category="notify", event=f"{channel}.sent",
                              message=f"{title} → {channel} ({n_fire} firing, {n_res} resolved, {len(sends)} topic(s))",
                              username="system", rule_id=_primary_rule_id, details=_send_meta)
                else:
                    log_event(level="ERROR", category="notify", event=f"{channel}.send_failed",
                              message=f"{channel} rejected the batch ({n_fire} firing, {n_res} resolved)",
                              username="system", rule_id=_primary_rule_id, details=_send_meta)
            except Exception as e:
                sent_results[channel] = False
                logger.error("Batch notify failed for %s: %s", channel, e)
                log_event(level="ERROR", category="notify", event=f"{channel}.send_failed",
                          message=f"{channel} send raised: {e}",
                          username="system", rule_id=_primary_rule_id, details=_send_meta)

        # Alert History: stamp exactly what was sent (subject + body + per-channel ok)
        # onto EACH affected rule's latest history row, keyed by firing/resolved. This is
        # what the operator received for that alert — viewable in the history detail.
        # Pass the per-rule segments (outputs), not the combined body, so each event's history
        # carries only its own message (no cross-posting across simultaneously-fired alerts).
        await _stamp_sent_payloads(notify_queue, title, outputs, sent_results, now_str)
    except Exception as e:
        logger.error("Batch notify flush error: %s", e)


# ── VPN Session Monitor (kind="session") ────────────────────────
# Event-on-state-change, not threshold: each poll snapshots the currently-active VPN
# sessions and diffs against the previous snapshot to emit connect/disconnect alerts.
# Reuses the VPN Sessions page's active queries so what alerts == what the page shows.

async def _fetch_active_vpn_sessions(rule: AlertRule) -> dict[str, dict] | None:
    """Currently-active VPN sessions for a session rule, as {username: {remote_ip, active_ip,
    device}}. Presence window = the rule's evaluation window (default 5min = the session gap):
    a user seen within it is "connected". target_key is an optional username glob (e.g.
    "admin*"); blank = all users. Returns None on a read failure so the caller HOLDS instead
    of treating a failed query as "everyone disconnected"."""
    now_ms = int(_time.time() * 1000)
    window = max(rule.evaluation_window_minutes or 5, 1)
    gte_ms = now_ms - window * 60 * 1000
    out: dict[str, dict] = {}
    try:
        if rule.data_source == "vpn_ssl":
            from app.opensearch import sslvpn as q
            site = q.sslvpn_measurement_for_site(rule.site_name)
            for u in await q.active_sslvpn_users(gte_ms=gte_ms, lte_ms=now_ms, site_name=site):
                out[u["username"]] = {"remote_ip": u.get("remote_ip", ""),
                                      "active_ip": u.get("vpn_ip", ""), "device": u.get("device", ""),
                                      "bytes_in": int(u.get("bytes_in") or 0),
                                      "bytes_out": int(u.get("bytes_out") or 0),
                                      "login_ms": u.get("session_started"),
                                      "last_seen": u.get("last_seen")}
        elif rule.data_source == "vpn_ipsec":
            from app.opensearch import ipsec as ipsec_q
            for u in await ipsec_q.active_ipsec_users_detail(gte_ms=gte_ms, lte_ms=now_ms):
                out[u["username"]] = {"remote_ip": u.get("remote_gw_ip", ""),
                                      "active_ip": u.get("assigned_ip", ""), "device": u.get("device", ""),
                                      "bytes_in": int(u.get("bytes_in") or 0),
                                      "bytes_out": int(u.get("bytes_out") or 0),
                                      "login_ms": u.get("session_started"),
                                      "last_seen": u.get("last_seen")}
        else:
            return None
    except Exception as e:
        logger.error("Session fetch failed for rule %s (%s): %s", rule.id, rule.name, e)
        return None
    glob = (rule.target_key or "").strip().lower()
    if glob:
        import fnmatch
        out = {u: v for u, v in out.items() if fnmatch.fnmatch(u.lower(), glob)}
    return out


def _fmt_wib(ms: int | None) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(ms / 1000, tz=_WIB).strftime("%d %b %Y %H:%M:%S WIB")


def _fmt_bytes(n: int | float | None) -> str:
    """Human bytes, decimal units (1 KB = 1000 B) to match the Mbps/MB convention elsewhere."""
    b = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1000 or unit == "TB":
            return f"{int(b)} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1000
    return f"{b:.1f} TB"


def _fmt_duration(start_ms: int | None, end_ms: int | None) -> str:
    if not start_ms or not end_ms or end_ms < start_ms:
        return "—"
    secs = int((end_ms - start_ms) / 1000)
    h, m, s = secs // 3600, (secs % 3600) // 60, secs % 60
    return (f"{h}h {m}m" if h else f"{m}m {s}s" if m else f"{s}s")


def _ms_to_dt(ms: int | float | None) -> datetime:
    """Epoch-ms → aware UTC datetime, defaulting to now on a missing stamp."""
    return datetime.fromtimestamp(int(ms or _time.time() * 1000) / 1000, tz=timezone.utc)


# System Logs event names for point events, mirroring the threshold path's
# alert.fired/alert.resolved so every alert kind has an audit row.
_EVENT_LOG_NAME = {
    "connected": "vpn.connected",
    "disconnected": "vpn.disconnected",
    "rebooted": "device.rebooted",
}


async def _log_event_history(
    rule: AlertRule, event_type: str, fired_at: datetime, metric_value: float,
    snapshot: dict, subject: str, body: str,
    sent_results: dict[str, bool], channels: list[str],
) -> None:
    """Write ONE Alert History row for a point-in-time event (VPN connect/disconnect,
    device reboot). Unlike threshold rules these never resolve — the row IS the event, so
    resolved_at stays NULL and event_type carries the label. sent_payloads is keyed by the
    event so the detail drawer shows the exact message that went out.

    Also emits the System Logs audit + per-channel delivery rows that threshold rules get
    from _advance_state_machine + _flush_batch_notify — session/reboot bypass both, so
    without this they'd be invisible in System Logs."""
    # System Logs: audit trail + delivery outcome. Best-effort — never break the send/history.
    try:
        from app.services.system_logger import log_event
        meta = {"event_type": event_type, "site": rule.site_name,
                "severity": rule.severity, "channels": sorted(channels)}
        log_event(level="ALERT", category="alert",
                  event=_EVENT_LOG_NAME.get(event_type, f"event.{event_type}"),
                  message=subject, username="system", rule_id=rule.id, details=meta)
        for ch in channels:
            if ch not in sent_results:
                log_event(level="WARNING", category="notify", event="notify.channel_unconfigured",
                          message=f"Channel '{ch}' wanted by {rule.name} is not enabled/configured",
                          username="system", rule_id=rule.id, details=meta)
            elif sent_results[ch]:
                log_event(level="INFO", category="notify", event=f"{ch}.sent",
                          message=f"{subject} → {ch}", username="system", rule_id=rule.id, details=meta)
            else:
                log_event(level="ERROR", category="notify", event=f"{ch}.send_failed",
                          message=f"{ch} rejected event from {rule.name}",
                          username="system", rule_id=rule.id, details=meta)
    except Exception as e:
        logger.warning("event system-log failed (%s/%s): %s", rule.id, event_type, e)

    try:
        code_key = snapshot.get("_code_key") if snapshot else None
        code = _event_code(rule.id, fired_at, metric_value, {"metric_field": code_key})
        ok = all(sent_results.values()) if sent_results else False
        payload = {"channels": sorted(channels), "subject": subject, "body": body,
                   "ok": ok, "results": sent_results,
                   "sent_at": datetime.now(_WIB).strftime("%d %b %Y %H:%M:%S WIB")}
        async with AsyncSessionLocal() as db:
            db.add(AlertLog(
                rule_id=rule.id, rule_name=rule.name, severity=rule.severity,
                event_type=event_type, metric_value_at_firing=float(metric_value),
                notified_channels=channels, fired_at=fired_at,
                event_code=code, rule_snapshot=snapshot or {},
                sent_payloads={event_type: payload},
            ))
            await db.commit()
    except Exception as e:
        logger.warning("event history write failed (%s/%s): %s", rule.id, event_type, e)


async def _send_session_event(rule: AlertRule, event: str, user: str, info: dict) -> None:
    """Render + send ONE message for a single connect/disconnect event."""
    vpn_type = "SSL VPN" if rule.data_source == "vpn_ssl" else "IPsec VPN"
    connected = event == "connected"
    started_ms, ended_ms = info.get("started_at"), info.get("ended_at")
    # Cumulative bytes the user consumed over the session (last-known counter at disconnect).
    b_in, b_out = int(info.get("bytes_in") or 0), int(info.get("bytes_out") or 0)
    ctx = {
        "rule": {"name": rule.name, "severity": rule.severity, "site_name": rule.site_name},
        "name": rule.name, "severity": rule.severity, "site_name": rule.site_name,
        "vpn_type": vpn_type, "vpn_user": user,
        "remote_ip": info.get("remote_ip") or "—", "active_ip": info.get("active_ip") or "—",
        "device": info.get("device") or "—",
        "started_at": _fmt_wib(started_ms),
        "ended_at": _fmt_wib(ended_ms) if ended_ms else "—",
        "duration": _fmt_duration(started_ms, ended_ms) if not connected else "—",
        "bytes_in": b_in, "bytes_out": b_out,
        "bytes_in_h": _fmt_bytes(b_in), "bytes_out_h": _fmt_bytes(b_out),
        "bytes_total_h": _fmt_bytes(b_in + b_out),
        "event": event, "event_label": "Connected" if connected else "Disconnected",
        "sent_at": datetime.now(_WIB).strftime("%d %b %Y %H:%M:%S WIB"),
    }
    # Template: assigned (active) → seeded "VPN Session Monitor" → hardcoded line.
    tmpl_text: str | None = None
    try:
        async with AsyncSessionLocal() as tdb:
            if rule.notification_template_id:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.id == rule.notification_template_id)
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
            if not tmpl_text:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.name == "VPN Session Monitor")
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
    except Exception as e:
        logger.error("Session template fetch failed: %s", e)

    body: str | None = None
    if tmpl_text:
        try:
            body = _render_template(tmpl_text, ctx)
        except Exception as e:
            logger.error("Session template render failed for rule %s: %s", rule.id, e)
    if body is None:
        icon = "🟢" if connected else "🔴"
        u_e, r_e, a_e = html.escape(user), html.escape(ctx["remote_ip"]), html.escape(ctx["active_ip"])
        tail = (f"\n🕐 <b>Started:</b> {ctx['started_at']}" if connected
                else f"\n🕐 <b>Session:</b> {ctx['started_at']} → {ctx['ended_at']} ({ctx['duration']})"
                     f"\n📊 <b>Data:</b> ↓ {ctx['bytes_in_h']} · ↑ {ctx['bytes_out_h']} (total {ctx['bytes_total_h']})")
        body = (f"{icon} <b>{vpn_type} {ctx['event_label']}</b>\n"
                f"👤 <b>User:</b> {u_e} @ {html.escape(rule.site_name or '—')}\n"
                f"🌐 <b>Remote IP:</b> {r_e} · <b>Active IP:</b> {a_e}{tail}")
    parse_mode = "HTML" if "<b>" in body else None
    subject = f"VPN {ctx['event_label']}: {user}"
    sent_results: dict[str, bool] = {}
    try:
        from app.services.notifier_helper import send_alert, load_channel_configs
        db_configs = await load_channel_configs()
        for channel in rule.notify_channels:
            cfg = db_configs.get(channel)
            if not cfg:
                continue
            try:
                ok = await send_alert(channel, cfg, subject=subject, body=body, parse_mode=parse_mode,
                                      thread_id=rule.telegram_thread_id)
                sent_results[channel] = bool(ok)
            except Exception as e:
                sent_results[channel] = False
                logger.error("Session notify failed for %s: %s", channel, e)
    except Exception as e:
        logger.error("Session notify error: %s", e)

    # Record in Alert History — a connect/disconnect is its own terminal event row.
    fired_ms = started_ms if connected else (ended_ms or int(_time.time() * 1000))
    snap = {"site_name": rule.site_name, "vpn_type": vpn_type, "vpn_user": user,
            "remote_ip": ctx["remote_ip"], "active_ip": ctx["active_ip"], "device": ctx["device"],
            "started_at": ctx["started_at"], "ended_at": ctx["ended_at"], "duration": ctx["duration"],
            "bytes_in_h": ctx["bytes_in_h"], "bytes_out_h": ctx["bytes_out_h"],
            "bytes_total_h": ctx["bytes_total_h"], "_code_key": f"vpn:{user}"}
    await _log_event_history(rule, event, _ms_to_dt(fired_ms), float(b_in + b_out), snap,
                             subject, body, sent_results, list(rule.notify_channels))


def _diff_sessions(
    prev: dict[str, dict], current: dict[str, dict], now_ms: int,
) -> tuple[list[tuple[str, str, dict]], dict[str, dict]]:
    """Pure diff of two active-session snapshots → (events, new_state).

    A username in current but not prev = connected; in prev but not current = disconnected.
    new_state keeps each still-connected user's ORIGINAL started_at so a later disconnect
    reports the true session length. Pure — no cluster, no DB."""
    events: list[tuple[str, str, dict]] = []
    for u, v in current.items():
        if u not in prev:
            # Real login from the data (latest sample − session age), falling back to the
            # detection time only when the device didn't report an age. This makes the "Started"
            # line the actual login, not the poll tick that detected it.
            events.append(("connected", u, {**v, "started_at": v.get("login_ms") or now_ms, "ended_at": None}))
    for u, v in prev.items():
        if u not in current:
            # Ended = the user's real last-activity edge (newest sample observed while they
            # were still in the presence window), NOT now_ms. The 5-min window still decides
            # WHEN the disconnect fires; this only fixes the stamped logout time (and duration).
            # Falls back to now_ms only if last_seen was never captured.
            events.append(("disconnected", u, {**v, "ended_at": v.get("last_seen") or now_ms}))
    new_state = {
        # Keep the original started_at across polls; seed a new user from their real login.
        # last_seen rides along via {**v} (current's newest sample), so a later disconnect can stamp it.
        u: {**v, "started_at": (prev.get(u) or {}).get("started_at") or v.get("login_ms") or now_ms}
        for u, v in current.items()
    }
    return events, new_state


async def _evaluate_session_rule(rule: AlertRule, db: AsyncSession) -> None:
    """Diff current active VPN sessions vs the previous poll → connect/disconnect events."""
    current = await _fetch_active_vpn_sessions(rule)
    state = (await db.execute(select(AlertState).where(AlertState.rule_id == rule.id))).scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)
    now = datetime.now(timezone.utc)
    now_ms = int(_time.time() * 1000)
    state.last_evaluated_at = now

    if current is None:  # read failed → hold, never emit disconnects on a bad read
        state.last_read_degraded = True
        await db.commit()
        return
    state.last_read_degraded = False
    state.last_value = float(len(current))
    prev = state.session_state

    # First run (or after enable): baseline only — never blast a connect for everyone
    # already online. Persist, no events.
    if prev is None:
        state.session_state = {u: {**v, "started_at": v.get("login_ms") or now_ms}
                               for u, v in current.items()}
        state.last_state_change_at = now
        await db.commit()
        return

    events, new_state = _diff_sessions(prev, current, now_ms)
    state.session_state = new_state
    if events:
        state.last_state_change_at = now
    await db.commit()

    for event, user, info in events:
        try:
            await _send_session_event(rule, event, user, info)
        except Exception as e:
            logger.error("Session event send failed for %s/%s: %s", rule.id, user, e)


# ── Device Reboot Monitor (kind="reboot") ───────────────────────
# Event-on-state-change, not threshold: each poll snapshots the currently-reporting devices'
# uptime counters and diffs against the previous snapshot. A DECREASE in a device's SNMP
# sys_uptime = a reboot (counter reset), so we emit one event carrying which device rebooted,
# how long it was unreachable, and the new uptime it came back with. Reuses the same
# device_availability() query the device_uptime threshold rules use (what alerts == what the
# Resources ▸ Availability page shows).

async def _fetch_device_reboots(rule: AlertRule) -> dict[str, dict] | None:
    """Currently-reporting devices for a reboot rule, as {device_key(IP):
    {hostname, uptime_seconds, downtime_seconds}}. `downtime_seconds` is the gap around the
    most recent real reset (a 32-bit counter wrap is excluded — note is None only for a genuine
    reboot). target_key is an optional device glob (IP or hostname, e.g. "10.80.*"); blank = all
    devices at the site. Returns None on a read failure so the caller HOLDS instead of treating
    a failed query as 'no reboots'."""
    now_ms = int(_time.time() * 1000)
    window = max(rule.evaluation_window_minutes or 10, 2)
    gte_ms = now_ms - window * 60 * 1000
    try:
        from app.opensearch import device_uptime as du
        result = await du.device_availability(
            site_name=rule.site_name or "Site_FGT-DC", gte_ms=gte_ms, lte_ms=now_ms, now_ms=now_ms,
        )
    except Exception as e:
        logger.error("Reboot fetch failed for rule %s (%s): %s", rule.id, rule.name, e)
        return None
    out: dict[str, dict] = {}
    for d in (result or {}).get("devices", []) or []:
        up = d.get("uptime_seconds")
        key = d.get("device_key")
        if up is None or not key:
            continue
        reboots = [r for r in (d.get("reboots") or []) if r.get("note") is None]
        out[key] = {
            "hostname": d.get("hostname") or key,
            "uptime_seconds": float(up),
            "downtime_seconds": int(reboots[-1]["downtime_seconds"]) if reboots else 0,
        }
    glob = (rule.target_key or "").strip().lower()
    if glob:
        import fnmatch
        out = {k: v for k, v in out.items()
               if fnmatch.fnmatch(str(k).lower(), glob) or fnmatch.fnmatch(v["hostname"].lower(), glob)}
    return out


def _fmt_secs(secs: int | float | None) -> str:
    """Compact duration from a raw second count: '2h 5m' / '3m 10s' / '45s' / '—'."""
    s = int(secs or 0)
    if s <= 0:
        return "—"
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}h {m}m" if h else f"{m}m {sec}s" if m else f"{sec}s"


def _diff_reboots(
    prev: dict[str, dict], current: dict[str, dict], now_ms: int,
) -> tuple[list[tuple[str, dict]], dict[str, dict]]:
    """Pure diff of two device-uptime snapshots → (events, new_state).

    A device whose uptime counter DECREASED since the last poll rebooted (SNMP sys_uptime is
    monotonic, so a drop is unambiguous). Events carry the new uptime + the pre-reboot uptime.
    A device new to `current` is baselined silently (first sighting ≠ reboot). new_state records
    each current device's uptime for the next comparison. Pure — no cluster, no DB."""
    events: list[tuple[str, dict]] = []
    for k, v in current.items():
        p = prev.get(k)
        if p is None:
            continue
        prev_up = float(p.get("uptime_seconds", 0.0))
        cur_up = float(v.get("uptime_seconds", 0.0))
        # A genuine reset drops uptime toward zero; the +1s guard ignores SNMP tick rounding.
        if cur_up + 1.0 < prev_up:
            events.append((k, {**v, "reboot_at": now_ms, "prev_uptime_seconds": prev_up}))
    new_state = {
        k: {"hostname": v.get("hostname"), "uptime_seconds": float(v.get("uptime_seconds", 0.0))}
        for k, v in current.items()
    }
    return events, new_state


async def _send_reboot_event(rule: AlertRule, device_key: str, info: dict) -> None:
    """Render + send ONE message for a single detected device reboot."""
    from app.opensearch.device_uptime import format_uptime_short
    new_up = float(info.get("uptime_seconds") or 0.0)
    prev_up = float(info.get("prev_uptime_seconds") or 0.0)
    downtime = int(info.get("downtime_seconds") or 0)
    hostname = info.get("hostname") or str(device_key)
    ctx = {
        "rule": {"name": rule.name, "severity": rule.severity, "site_name": rule.site_name},
        "name": rule.name, "severity": rule.severity, "site_name": rule.site_name,
        "device": hostname, "device_ip": device_key, "target_key": device_key,
        "reboot_at": _fmt_wib(info.get("reboot_at")),
        "downtime_seconds": downtime, "downtime": _fmt_secs(downtime),
        "new_uptime_seconds": new_up, "new_uptime": format_uptime_short(new_up),
        "prev_uptime_seconds": prev_up, "prev_uptime": format_uptime_short(prev_up),
        "event": "rebooted", "event_label": "Rebooted",
        "sent_at": datetime.now(_WIB).strftime("%d %b %Y %H:%M:%S WIB"),
    }
    # Template: assigned (active) → seeded "Device Reboot Monitor" → hardcoded line.
    tmpl_text: str | None = None
    try:
        async with AsyncSessionLocal() as tdb:
            if rule.notification_template_id:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.id == rule.notification_template_id)
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
            if not tmpl_text:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.name == "Device Reboot Monitor")
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
    except Exception as e:
        logger.error("Reboot template fetch failed: %s", e)

    body: str | None = None
    if tmpl_text:
        try:
            body = _render_template(tmpl_text, ctx)
        except Exception as e:
            logger.error("Reboot template render failed for rule %s: %s", rule.id, e)
    if body is None:
        h_e, ip_e, s_e = html.escape(hostname), html.escape(str(device_key)), html.escape(rule.site_name or "—")
        n_e, sev_e = html.escape(rule.name or "—"), html.escape(rule.severity or "—")
        body = (f"🔁 <b>DEVICE REBOOTED</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"🏢 <b>Site:</b> {s_e}\n"
                f"🛠️ <b>Service:</b> Device Uptime\n"
                f"📌 <b>Alert:</b> {n_e}\n"
                f"🎯 <b>Device:</b> {h_e} ({ip_e})\n"
                f"⚠️ <b>Severity:</b> {sev_e}\n"
                f"🕐 <b>Rebooted at:</b> {ctx['reboot_at']}\n"
                f"🔔 <b>Notified:</b> {ctx['sent_at']}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⏱️ <b>Unreachable:</b> {ctx['downtime']}\n"
                f"⬆️ <b>New uptime:</b> {ctx['new_uptime']} (was {ctx['prev_uptime']})\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ Check device power / uplink / SNMP")
    parse_mode = "HTML" if "<b>" in body else None
    subject = f"Device Rebooted: {hostname}"
    sent_results: dict[str, bool] = {}
    try:
        from app.services.notifier_helper import send_alert, load_channel_configs
        db_configs = await load_channel_configs()
        for channel in rule.notify_channels:
            cfg = db_configs.get(channel)
            if not cfg:
                continue
            try:
                ok = await send_alert(channel, cfg, subject=subject, body=body, parse_mode=parse_mode,
                                      thread_id=rule.telegram_thread_id)
                sent_results[channel] = bool(ok)
            except Exception as e:
                sent_results[channel] = False
                logger.error("Reboot notify failed for %s: %s", channel, e)
    except Exception as e:
        logger.error("Reboot notify error: %s", e)

    # Record in Alert History — a reboot is its own terminal event row.
    snap = {"site_name": rule.site_name, "device": hostname, "device_ip": str(device_key),
            "reboot_at": ctx["reboot_at"], "downtime": ctx["downtime"],
            "new_uptime": ctx["new_uptime"], "prev_uptime": ctx["prev_uptime"],
            "_code_key": f"reboot:{device_key}"}
    await _log_event_history(rule, "rebooted", _ms_to_dt(info.get("reboot_at")), new_up, snap,
                             subject, body, sent_results, list(rule.notify_channels))


async def _evaluate_reboot_rule(rule: AlertRule, db: AsyncSession) -> None:
    """Diff current device uptimes vs the previous poll → reboot events (uptime-counter reset)."""
    current = await _fetch_device_reboots(rule)
    state = (await db.execute(select(AlertState).where(AlertState.rule_id == rule.id))).scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)
    now = datetime.now(timezone.utc)
    now_ms = int(_time.time() * 1000)
    state.last_evaluated_at = now

    if current is None:  # read failed → hold, never emit a phantom reboot on a bad read
        state.last_read_degraded = True
        await db.commit()
        return
    state.last_read_degraded = False
    state.last_value = float(len(current))
    prev = state.session_state

    # First run (or after enable): baseline only — a device already up isn't a reboot.
    if prev is None:
        state.session_state = {
            k: {"hostname": v["hostname"], "uptime_seconds": v["uptime_seconds"]}
            for k, v in current.items()
        }
        state.last_state_change_at = now
        await db.commit()
        return

    events, new_state = _diff_reboots(prev, current, now_ms)
    state.session_state = new_state
    if events:
        state.last_state_change_at = now
    await db.commit()

    for device_key, info in events:
        try:
            await _send_reboot_event(rule, device_key, info)
        except Exception as e:
            logger.error("Reboot event send failed for %s/%s: %s", rule.id, device_key, e)


# ── Interface State Change (kind="iface") ───────────────────────
# Event-on-transition, not threshold: each poll snapshots every monitored interface's state
# (up / down / admin_down, straight from alert_interface_states → _derive_state) and diffs
# against the previous snapshot. Any change emits one event carrying from→to, so a flap, a
# recovery, and an admin disable/enable all alert — admin AND oper, every direction. Because it
# fires only on CHANGE, a blank/"*" interface (all ports) is safe here (unlike the level-based
# interface_state threshold rule, which reads every enabled-but-idle port as "down").
# rule.site_name carries the DEVICE IP (tag.source); rule.target_key is an optional if_name glob.

_IFACE_STATE_LABEL = {"up": "UP", "down": "DOWN", "admin_down": "ADMIN-DOWN"}


def _iface_change_reason(from_state: str, to_state: str) -> str:
    """Human 'why' for a transition, by its oper/admin semantics (covers all 6 pairs)."""
    if to_state == "admin_down":
        return "Interface was administratively disabled by admin."
    if to_state == "up" and from_state == "admin_down":
        return "Interface was administratively enabled by admin."
    if to_state == "down":
        return ("Potential physical-link or misconfiguration issue — "
                "check the cable or the existing configuration.")
    # to_state == "up" from an operational down
    return ("Resolved from a physical-link or configuration issue — "
            "may also be a cable newly connected to another device.")


async def _fetch_iface_states(rule: AlertRule) -> dict | None:
    """{device_name, states:{if_name: state}, descs:{if_name: description}} for a device.
    Uses device_interfaces (not the thin alert_interface_states) so the message can show the
    device NAME and the interface DESCRIPTION alongside the state. None on read failure or no
    data → caller HOLDS (never emit a phantom transition on a bad read)."""
    now_ms = int(_time.time() * 1000)
    window = max(rule.evaluation_window_minutes or 5, 2)
    gte_ms = now_ms - window * 60 * 1000
    try:
        from app.opensearch import network_devices as nd_qb
        dev = await nd_qb.device_interfaces(source_ip=rule.site_name or "", gte_ms=gte_ms, lte_ms=now_ms)
    except Exception as e:
        logger.error("Iface-state fetch failed for rule %s (%s): %s", rule.id, rule.name, e)
        return None
    if not dev or not dev.get("interfaces"):
        return None
    # target_key: "*"/blank = all interfaces; otherwise a comma-separated list of if_names
    # (each matched as an fnmatch glob) → one rule can watch several specific interfaces.
    raw = (rule.target_key or "").strip()
    import fnmatch
    patterns = [t.strip() for t in raw.split(",") if t.strip()] if raw and raw != "*" else []
    states: dict[str, str] = {}
    descs: dict[str, str | None] = {}
    for i in dev["interfaces"]:
        nm = i["if_name"]
        if patterns and not any(fnmatch.fnmatch(str(nm).lower(), p.lower()) for p in patterns):
            continue
        states[nm] = i["state"]
        descs[nm] = i.get("description")
    if not states:
        return None
    return {"device_name": dev.get("name") or rule.site_name or "", "site": dev.get("site") or "",
            "states": states, "descs": descs}


def _diff_iface_states(
    prev: dict[str, str], current: dict[str, str],
) -> tuple[list[tuple[str, dict]], dict[str, str]]:
    """Pure diff of two {if_name: state} snapshots → (events, new_state). A changed state emits
    an event {from, to}; an interface new to `current` is baselined silently (first sighting ≠
    transition). Pure — no cluster, no DB."""
    events: list[tuple[str, dict]] = []
    for name, cur in current.items():
        old = prev.get(name)
        if old is not None and old != cur:
            events.append((name, {"from": old, "to": cur}))
    return events, dict(current)


async def _evaluate_iface_rule(rule: AlertRule, db: AsyncSession) -> None:
    """Diff current interface states vs the previous poll → transition events."""
    current = await _fetch_iface_states(rule)
    state = (await db.execute(select(AlertState).where(AlertState.rule_id == rule.id))).scalar_one_or_none()
    if not state:
        state = AlertState(rule_id=rule.id, state="INACTIVE")
        db.add(state)
    now = datetime.now(timezone.utc)
    state.last_evaluated_at = now

    if current is None:  # read failed / no data → hold
        state.last_read_degraded = True
        await db.commit()
        return
    state.last_read_degraded = False
    states = current["states"]
    state.last_value = float(sum(1 for v in states.values() if v != "up"))  # # of non-up ports
    prev = state.session_state

    if prev is None:  # first run (or after enable): baseline only
        state.session_state = states
        state.last_state_change_at = now
        await db.commit()
        return

    events, new_state = _diff_iface_states(prev, states)
    state.session_state = new_state
    if events:
        state.last_state_change_at = now
    await db.commit()

    for if_name, info in events:
        try:
            await _send_iface_event(rule, if_name, info,
                                    device_name=current["device_name"], site=current["site"],
                                    if_desc=current["descs"].get(if_name))
        except Exception as e:
            logger.error("Iface event send failed for %s/%s: %s", rule.id, if_name, e)


async def _send_iface_event(rule: AlertRule, if_name: str, info: dict,
                            device_name: str | None = None, site: str | None = None,
                            if_desc: str | None = None) -> None:
    """Render + send ONE message for a single interface state transition."""
    from_state, to_state = info["from"], info["to"]
    now_str = datetime.now(_WIB).strftime("%d %b %Y %H:%M:%S WIB")
    dev_name = device_name or rule.site_name or "—"
    ctx = {
        "rule": {"name": rule.name, "severity": rule.severity, "site_name": rule.site_name},
        "name": rule.name, "severity": rule.severity, "site_name": rule.site_name,
        "target_name": if_name, "target_key": if_name,
        "device_name": dev_name, "device_ip": rule.site_name or "",
        "site": site or "", "if_desc": if_desc or "",
        "from_state": from_state, "to_state": to_state,
        "from_label": _IFACE_STATE_LABEL.get(from_state, from_state.upper()),
        "to_label": _IFACE_STATE_LABEL.get(to_state, to_state.upper()),
        "change_reason": _iface_change_reason(from_state, to_state),
        # `event` is the destination state so templates branch on up/down/admin_down.
        "event": to_state, "event_label": _IFACE_STATE_LABEL.get(to_state, to_state),
        "fired_at": now_str, "sent_at": now_str,
    }
    # Template: assigned (active) → seeded "Interface State Change" → hardcoded fallback.
    tmpl_text: str | None = None
    try:
        async with AsyncSessionLocal() as tdb:
            if rule.notification_template_id:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.id == rule.notification_template_id)
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
            if not tmpl_text:
                row = (await tdb.execute(
                    select(NotificationTemplate.body_template)
                    .where(NotificationTemplate.name == "Interface State Change")
                    .where(NotificationTemplate.is_active == True)  # noqa: E712
                )).first()
                tmpl_text = row[0] if row else None
    except Exception as e:
        logger.error("Iface template fetch failed: %s", e)

    body: str | None = None
    if tmpl_text:
        try:
            body = _render_template(tmpl_text, ctx)
        except Exception as e:
            logger.error("Iface template render failed for rule %s: %s", rule.id, e)
    if body is None:
        nm = html.escape(if_name)
        dev = html.escape(f"{dev_name} ({rule.site_name})" if rule.site_name else dev_name)
        desc_line = f"📝 <b>Description:</b> {html.escape(if_desc)}\n" if if_desc else ""
        site_line = f"🏢 <b>Site:</b> {html.escape(site)}\n" if site else ""
        body = (f"🔌 <b>Interface {ctx['to_label']}</b>\n"
                f"🔌 <b>Interface:</b> {nm}\n{desc_line}🖥️ <b>Device:</b> {dev}\n{site_line}"
                f"🔀 <b>Change:</b> {ctx['from_label']} → {ctx['to_label']}\n"
                f"📋 <b>Reason:</b> {html.escape(ctx['change_reason'])}\n"
                f"🏷️ <b>Rule:</b> {html.escape(rule.name)} ({rule.severity})\n"
                f"🕐 <b>At:</b> {now_str}")
    parse_mode = "HTML" if "<b>" in body else None
    subject = f"Interface {ctx['to_label']}: {if_name} ({ctx['from_label']}→{ctx['to_label']})"
    sent_results: dict[str, bool] = {}
    try:
        from app.services.notifier_helper import send_alert, load_channel_configs
        db_configs = await load_channel_configs()
        for channel in rule.notify_channels:
            cfg = db_configs.get(channel)
            if not cfg:
                continue
            try:
                ok = await send_alert(channel, cfg, subject=subject, body=body, parse_mode=parse_mode,
                                      thread_id=rule.telegram_thread_id)
                sent_results[channel] = bool(ok)
            except Exception as e:
                sent_results[channel] = False
                logger.error("Iface notify failed for %s: %s", channel, e)
    except Exception as e:
        logger.error("Iface notify error: %s", e)

    snap = {"site_name": rule.site_name, "interface": if_name, "device_ip": rule.site_name,
            "from_state": from_state, "to_state": to_state, "at": now_str,
            "_code_key": f"iface:{rule.site_name}:{if_name}"}
    await _log_event_history(rule, to_state, datetime.now(timezone.utc), 0.0,
                             snap, subject, body, sent_results, list(rule.notify_channels))


async def _run_evaluation_cycle() -> None:
    """One tick: enabled rules → grouped OS queries → state machine → batched notify.

    Split out from evaluate_all_rules so the advisory-lock wrapper stays thin. Opens its
    own session; per-rule commits/rollbacks happen inside _advance_state_machine.
    """
    async with AsyncSessionLocal() as db:
        try:
            result = await db.execute(
                select(AlertRule).where(AlertRule.enabled == True)  # noqa: E712
            )
            rules = result.scalars().all()
            if not rules:
                logger.debug("No enabled alert rules to evaluate")
                return

            # ── Load active maintenance windows (v3 §3.14) ──
            now = datetime.now(timezone.utc)
            mw_result = await db.execute(
                select(MaintenanceWindow.site_name)
                .where(MaintenanceWindow.starts_at <= now)
                .where(MaintenanceWindow.ends_at >= now)
            )
            sites_in_maintenance = {row[0] for row in mw_result.all()}

            # Filter out rules in maintenance
            active_rules = [r for r in rules if r.site_name not in sites_in_maintenance]
            if len(active_rules) != len(rules):
                skipped = len(rules) - len(active_rules)
                logger.info("Maintenance window active — skipping %s rule(s)", skipped)

            # Split single vs composite
            single_rules = [r for r in active_rules if r.kind not in ("composite", "session", "reboot", "iface")]
            composite_rules = [r for r in active_rules if r.kind == "composite"]
            session_rules = [r for r in active_rules if r.kind == "session"]
            reboot_rules = [r for r in active_rules if r.kind == "reboot"]
            iface_rules = [r for r in active_rules if r.kind == "iface"]

            # ── 1. Single rules (P1 batched) ──
            # Group key is (ds, site, window, appid_sig): appid_flow rules with a distinct
            # app/protocol/port filter can't share the whole-path query, so the filter joins
            # the key. Unfiltered rules → sig None → keep sharing one query.
            notify_queue: list[tuple[AlertRule, float, str, datetime]] = []
            groups: dict[tuple, list[AlertRule]] = defaultdict(list)
            group_filters: dict[tuple, dict | None] = {}
            group_scans: dict[tuple, dict | None] = {}
            for rule in single_rules:
                key = _group_key(rule)
                groups[key].append(rule)
                group_filters[key] = _appid_filter_for(rule)
                group_scans[key] = _scan_descriptor_for(rule)

            # §9.4: also pre-fetch for composite clause keys, sharing the
            # cache with singles that happen to share a (ds, site, window) tuple.
            # Composite appid clauses use the unfiltered path (sig None) for now.
            for rule in composite_rules:
                for clause in (rule.clauses or []):
                    ds = clause.get("data_source")
                    if not ds:
                        continue
                    # `or` (not a .get default): a clause with evaluation_window_minutes:null must
                    # fall back to the rule window, else None reaches _run_group_query → cycle crash.
                    window = clause.get("evaluation_window_minutes") or rule.evaluation_window_minutes
                    groups.setdefault((ds, rule.site_name, window, None), [])

            group_cache: dict[tuple, float | list | dict | None] = {}
            for key in groups:
                ds, site, window, _sig = key
                group_cache[key] = await _run_group_query(
                    ds, site, window, group_filters.get(key), group_scans.get(key))

            for rule in single_rules:
                try:
                    key = _group_key(rule)
                    group_result = group_cache.get(key)
                    # Ping / MTR "*" = every monitored target, one lifecycle + message per target.
                    if rule.data_source in _PER_TARGET_SOURCES and (rule.target_key or "*") == "*":
                        if not isinstance(group_result, dict):
                            await _mark_held(rule, db)
                        else:
                            await _evaluate_per_target(rule, group_result, db, notify_queue)
                        continue
                    scan = _scan_descriptor_for(rule)
                    metric_value = _extract_per_rule_value(rule, group_result)
                    if metric_value is None:
                        await _mark_held(rule, db)
                        continue
                    condition_met = _check_condition(
                        metric_value, rule.condition, rule.threshold_value
                    )
                    # Transient: friendly target name for the notification (reuses group_result
                    # for the device hostname — no extra query). appid_flow has no target_key;
                    # its "target" is the app/protocol/port filter (or, in scan mode, the
                    # offending app), so surface that instead.
                    if scan is not None:
                        offenders = getattr(rule, "_scan_apps", None) or []
                        rule._target_name = offenders[0]["app"] if offenders else \
                            _appid_filter_label(_appid_filter_for(rule))
                    elif rule.data_source == "appid_flow":
                        rule._target_name = _appid_filter_label(_appid_filter_for(rule))
                    else:
                        rule._target_name = _resolve_target_name(
                            rule.data_source, rule.site_name, rule.target_key, group_result)
                    # Ping: the target's url + current reading for the notification template.
                    if rule.data_source == "ping" and isinstance(group_result, dict):
                        rule._ping = _ping_ctx(rule.target_key or "", group_result.get(rule.target_key or ""))
                    if rule.data_source == "mtr" and isinstance(group_result, dict):
                        rule._mtr = _mtr_ctx(group_result.get(rule.target_key or ""))
                    # VPN usage summary {count,total_bytes,top_user_bytes} for the notification.
                    rule._vpn_usage = (
                        group_result if rule.data_source in ("vpn_ssl", "vpn_ipsec")
                        and isinstance(group_result, dict) else None
                    )
                    # Scan: snapshot every app's CURRENT speed this tick, so a later resolve can
                    # report the fired app's recovered value (was → now compare). Built from the
                    # raw top-N list (pre-floor), so a fired app that dropped below min_mbps but is
                    # still ranked keeps a real number; only a fall out of the top-N reads unknown.
                    if scan is not None and isinstance(group_result, list):
                        _pt, _pv, _mk, _dir = _scan_metric_parse(rule.metric_field)
                        rule._scan_now = {a.get("app"): float(a.get(_mk) or 0.0) for a in group_result}
                    # Scan enrichment (WHO/WHERE/TO WHOM + volume) — only while breaching, scoped
                    # to the ≤2 offenders. Failure degrades the message (details → None), never
                    # blocks the alert. Stamped so the FIRE message and the snapshot both carry it.
                    rule._scan_detail = None
                    if scan is not None and condition_met and getattr(rule, "_scan_apps", None):
                        try:
                            from app.opensearch import traffic_flow as tf_qb
                            _now_ms = int(_time.time() * 1000)
                            _gte = _now_ms - rule.evaluation_window_minutes * 60 * 1000
                            rule._scan_detail = await tf_qb.appid_flow_app_detail(
                                gte_ms=_gte, lte_ms=_now_ms, site_name=rule.site_name,
                                path=scan.get("path") or "",
                                apps=[a["app"] for a in rule._scan_apps],
                                internet_path=(scan.get("path") == "internet"),
                            )
                        except Exception as ee:
                            logger.warning("scan enrichment failed for rule %s: %s", rule.id, ee)
                    await _advance_state_machine(rule, metric_value, condition_met, db, notify_queue)
                except Exception as e:
                    logger.error("Error evaluating rule %s (%s): %s", rule.id, rule.name, e)
                    await db.rollback()

            # ── 2. Composite rules (per-rule evaluation) ──
            for rule in composite_rules:
                try:
                    metric_value, condition_met, driver = await _evaluate_composite_rule(rule, group_cache)
                    if metric_value is None:
                        await _mark_held(rule, db)
                        continue
                    # Transient (not persisted): tells the notifier which clause fired so the
                    # message renders that clause's threshold, not the top-level clause[0] mirror.
                    rule._fired_clause = driver
                    # Name the driver clause's target (static maps → no query; device falls back to IP).
                    drv = driver or {}
                    rule._target_name = _resolve_target_name(
                        drv.get("data_source"), rule.site_name, drv.get("target_key")
                    )
                    await _advance_state_machine(rule, metric_value, condition_met, db, notify_queue)
                except Exception as e:
                    logger.error("Error evaluating composite rule %s (%s): %s", rule.id, rule.name, e)
                    await db.rollback()

            # ── 3. Flush notifications (P7 grouping; ping = one message per target) ──
            if notify_queue:
                await _dispatch_notifications(notify_queue)

            # ── 4. VPN session monitors (event-on-change, sent inline per event) ──
            for rule in session_rules:
                try:
                    await _evaluate_session_rule(rule, db)
                except Exception as e:
                    logger.error("Error evaluating session rule %s (%s): %s", rule.id, rule.name, e)
                    await db.rollback()

            # ── 5. Device reboot monitors (event-on-change, sent inline per event) ──
            for rule in reboot_rules:
                try:
                    await _evaluate_reboot_rule(rule, db)
                except Exception as e:
                    logger.error("Error evaluating reboot rule %s (%s): %s", rule.id, rule.name, e)
                    await db.rollback()

            # ── 5a. Interface state-change monitors (event-on-transition, sent inline) ──
            for rule in iface_rules:
                try:
                    await _evaluate_iface_rule(rule, db)
                except Exception as e:
                    logger.error("Error evaluating iface rule %s (%s): %s", rule.id, rule.name, e)
                    await db.rollback()

            # ── 5b. Counter-wrap detector (independent of any rule — point-event, no resolve).
            # A 32-bit SNMP sys_uptime rollover is currently just shown on the Resources
            # page as a "possible counter wrap" note inside reboot[]. Persist each new wrap as
            # an AlertLog row (event_type='wrap') so the Alert History reflects the event.
            # De-dup is event_code = sha("{site}|{device_ip}|{wrap_at_ms}"); same wrap
            # scanned twice → same code, idempotent on retry. Best-effort, never throw.
            try:
                from app.opensearch import device_uptime as du
                now_ms_w = int(_time.time() * 1000)
                gte_ms_w = now_ms_w - 6 * 3600 * 1000
                wrap_count = 0
                for site_name in list(du.SITE_TAG.keys()):
                    try:
                        result = await du.device_availability(
                            site_name=site_name, gte_ms=gte_ms_w,
                            lte_ms=now_ms_w, now_ms=now_ms_w,
                        )
                    except Exception as e:
                        logger.warning("Wrap fetch failed for site %s: %s", site_name, e)
                        continue
                    for d in (result or {}).get("devices", []) or []:
                        device_key = d.get("device_key") or ""
                        hostname = d.get("hostname") or device_key or "?"
                        for r in (d.get("reboots") or []):
                            note = r.get("note") or ""
                            if "wrap" not in note:
                                continue
                            at_ms = int(r.get("at_ms") or 0)
                            if not at_ms:
                                continue
                            basis = f"{site_name}|{device_key}|{at_ms}"
                            h = hashlib.sha256(basis.encode()).hexdigest()[:8]
                            fired_at = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc)
                            snap = {"site_name": site_name, "device": hostname,
                                    "device_ip": str(device_key), "wrap_at_ms": at_ms,
                                    "_code_key": f"wrap:{device_key}:{at_ms}"}
                            db.add(AlertLog(
                                rule_id=None, rule_name="Counter Wrap", severity="INFO",
                                event_type="wrap", metric_value_at_firing=0.0,
                                fired_at=fired_at, event_code=f"WRAP-{fired_at:%Y%m%d}-{h}",
                                rule_snapshot=snap,
                            ))
                            wrap_count += 1
                if wrap_count:
                    try:
                        await db.commit()
                    except Exception as e:
                        await db.rollback()
                        logger.warning("Wrap commit failed, rolled back: %s", e)
            except Exception as e:
                logger.warning("Counter-wrap detection skipped: %s", e)
                try:
                    await db.rollback()
                except Exception:
                    pass

        except Exception as e:
            logger.error("Alert evaluation cycle failed: %s", e)
            await db.rollback()


async def evaluate_all_rules():
    """
    Main alert evaluation job.  P1 batched: enabled rules are grouped by
    (data_source, site_name, evaluation_window) so N rules sharing the same
    OS profile make one query instead of N.  P5: composite rules are evaluated
    separately clause-by-clause.

    Executed by APScheduler on ALERT_POLL_INTERVAL_SECONDS.
    Complies with FR-08 state machine.
    """
    global _last_run_at, _last_run_ms
    logger.debug("Alert evaluation cycle started (P1 batched)")
    _t_start = _time.monotonic()

    # Phase D: single-evaluator guarantee. The advisory lock is session-level (tied to a
    # connection); the evaluation session commits per rule and cycles connections, so the
    # lock lives on its OWN dedicated connection held for the whole cycle. If another
    # replica holds it, skip this tick — notifications fire once, not once-per-replica.
    async with engine.connect() as lock_conn:
        got_lock = (
            await lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _EVALUATOR_LOCK_KEY})
        ).scalar()
        if not got_lock:
            logger.debug("Alert evaluator lock held elsewhere — skipping this tick")
            return

        # Self-watch: warn if the previous completed run is older than 2× the interval
        # (missed ticks / a stalled loop / OpenSearch slowness). engine-health also
        # surfaces this as `stalled`.
        if _last_run_at is not None:
            gap = (datetime.now(timezone.utc) - _last_run_at).total_seconds()
            if gap > 2 * settings.ALERT_POLL_INTERVAL_SECONDS:
                logger.warning(
                    "Alert evaluator gap %.0fs > 2× interval (%ss) — missed ticks or stall",
                    gap, settings.ALERT_POLL_INTERVAL_SECONDS,
                )

        try:
            await _run_evaluation_cycle()
        finally:
            # pg_advisory_unlock is non-transactional and runs on the same connection that
            # took the lock — the only release path (rollbacks don't drop a session lock).
            await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _EVALUATOR_LOCK_KEY})

    _last_run_at = datetime.now(timezone.utc)
    _last_run_ms = int((_time.monotonic() - _t_start) * 1000)
    logger.debug("Alert evaluation cycle completed in %dms", _last_run_ms)

    # Heartbeat into System Logs (throttled to ~5 min) so the loop's health is
    # provable historically, not only from the live engine-health endpoint.
    global _last_tick_log_at
    if _last_tick_log_at is None or (_last_run_at - _last_tick_log_at).total_seconds() >= 300:
        _last_tick_log_at = _last_run_at
        try:
            from app.services.system_logger import log_event
            log_event(level="INFO", category="system", event="engine.tick_ok",
                      message=f"Alert evaluation cycle completed in {_last_run_ms}ms",
                      username="system", duration_ms=_last_run_ms)
        except Exception:
            pass


def start_alert_scheduler():
    """Start the APScheduler with the alert evaluation job."""
    scheduler.add_job(
        evaluate_all_rules,
        "interval",
        seconds=settings.ALERT_POLL_INTERVAL_SECONDS,
        id="alert_evaluation",
        replace_existing=True,
        max_instances=1,
        # Phase D: a slow tick must not stack overlapping runs. coalesce collapses
        # any ticks that piled up during a long run into one; misfire_grace_time drops
        # a tick that's already >30s late instead of firing it against stale timing.
        coalesce=True,
        misfire_grace_time=30,
    )
    scheduler.start()
    logger.info(
        "Alert scheduler started (interval=%ss)", settings.ALERT_POLL_INTERVAL_SECONDS
    )
