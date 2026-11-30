"""OpenSearch query builders for the MTR Monitor (plans/2026-11-25_mtr-path-monitor-plan.md).

The collector (`mtr-network.py`) writes one `doc_type: run` summary plus one `doc_type: hop`
document per hop for every trace into `mtr-network-YYYY.MM.DD`, linked by `run_id`. A monitored
path is identified by `(source.name, target.label)` (plan §0, decision #10). Every string field is
a plain `keyword` in this index (no `.keyword` sub-field).

Q-rules: Q-01 @timestamp range on every query, Q-02 explicit terms size (≤ 500),
Q-03 `_source.includes` only, Q-04/Q-08 `search_after` for run history, Q-05 aggregations
for every number, Q-06 equivalent = exact `term` on `doc_type`, Q-07 one query per cluster
(issued concurrently), never one per path.

An unreachable cluster (DC today) is handled by safe_search: it returns an empty skeleton, so
the other cluster's paths still render.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from opensearchpy import AsyncOpenSearch

from app.opensearch.client import get_dc_client, get_drc_client
from app.opensearch.query import drop_partial_tail, safe_search

INDEX_PATTERN = "mtr-network-*"
CLUSTERS: dict[str, Callable[[], AsyncOpenSearch]] = {"dc": get_dc_client, "drc": get_drc_client}

_SERIES_SIZE = 500   # Q-02 cap for path aggregations
_MAX_HITS = 10_000   # Q-08: from + size never above 10 000
RUNS_PAGE = 50       # run-history page (plan §2.1)
HOPS_PER_RUN = 64    # mtr -m 30 → ≤ 30 hops; 64 leaves headroom

# Status / failover window: the collector runs every minute, so 5 minutes ≈ the last 5 runs.
# The status averages those runs instead of trusting one run (plan §7.3), and Failover needs
# K = 5 consecutive mismatching runs (plan §1.6).
LIVE_WINDOW_MS = 5 * 60 * 1000
FAILOVER_K = 5
# The Add picker lists paths seen in the last 15 minutes (plan §1.1a).
DISCOVER_WINDOW_MS = 15 * 60 * 1000

# Chart bucket ladder (span seconds → bucket seconds); runs arrive once a minute.
_BUCKET_LADDER = ((7_200, 60), (21_600, 180), (43_200, 300), (86_400, 600))

# A middle hop slower than every later hop by this much is that router answering late,
# not added delay (plan §1.4).
_SLOW_REPLY_MS = 10.0

_IDENTITY = ["@timestamp", "source", "target", "probe"]
_RUN_FIELDS = ["@timestamp", "run_id", "target.ip", "run"]
_HOP_FIELDS = ["run_id", "hop", "loss_pct", "rtt"]


def live_window(now_ms: Optional[int] = None) -> tuple[int, int]:
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    return now - LIVE_WINDOW_MS, now


def discover_window(now_ms: Optional[int] = None) -> tuple[int, int]:
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    return now - DISCOVER_WINDOW_MS, now


def bucket_seconds(gte_ms: int, lte_ms: int) -> int:
    span = (lte_ms - gte_ms) / 1000
    for limit, secs in _BUCKET_LADDER:
        if span <= limit:
            return secs
    return max(3_600, int(span / 300) // 60 * 60)  # ≤ ~300 buckets on long custom ranges


def _query(doc_type: str, gte_ms: int, lte_ms: int, *extra: dict) -> dict:
    return {"bool": {"filter": [
        {"term": {"doc_type": doc_type}},
        {"range": {"@timestamp": {"gte": gte_ms, "lte": lte_ms, "format": "epoch_millis"}}},
        *extra,
    ]}}


def _series_filter(source_name: str, label: str) -> list[dict]:
    return [{"term": {"source.name": source_name}}, {"term": {"target.label": label}}]


def _quality_aggs() -> dict:
    """End-to-end numbers over a set of run docs (list window, detail tiles, chart buckets)."""
    return {
        "avg_ms": {"avg": {"field": "run.rtt.avg"}},
        "worst_ms": {"max": {"field": "run.rtt.worst"}},
        "jitter_ms": {"avg": {"field": "run.rtt.stddev"}},
        "loss_pct": {"avg": {"field": "run.loss_pct"}},
        "reached": {"filter": {"term": {"run.reached": True}}},
    }


# ── Query bodies ─────────────────────────────────────────────────


def discover_body(gte_ms: int, lte_ms: int) -> dict:
    return {
        "size": 0,
        "query": _query("run", gte_ms, lte_ms),
        "aggs": {"series": {
            "multi_terms": {"terms": [{"field": "source.name"}, {"field": "target.label"}],
                            "size": _SERIES_SIZE},
            "aggs": {"latest": {"top_hits": {
                "size": 1,
                "sort": [{"@timestamp": {"order": "desc"}}],
                "_source": {"includes": _IDENTITY},
            }}},
        }},
    }


def live_body(pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> dict:
    sources = sorted({s for s, _ in pairs})
    labels = sorted({lbl for _, lbl in pairs})
    return {
        "size": 0,
        "query": _query("run", gte_ms, lte_ms,
                        {"terms": {"source.name": sources}}, {"terms": {"target.label": labels}}),
        "aggs": {"series": {
            "multi_terms": {"terms": [{"field": "source.name"}, {"field": "target.label"}],
                            "size": min(len(pairs), _SERIES_SIZE) or 1},
            "aggs": {
                **_quality_aggs(),
                # Window peaks for MTR alert rules with aggregation = max (plan §4.1).
                "max_avg_ms": {"max": {"field": "run.rtt.avg"}},
                "max_loss_pct": {"max": {"field": "run.loss_pct"}},
                "latest": {"top_hits": {
                    "size": FAILOVER_K,
                    "sort": [{"@timestamp": {"order": "desc"}}],
                    "_source": {"includes": _RUN_FIELDS},
                }},
            },
        }},
    }


def hops_body(run_ids: list[str], gte_ms: int, lte_ms: int) -> dict:
    """Every hop of the given runs, in order: one query per cluster for the whole list (Q-07)."""
    return {
        "size": min(len(run_ids) * HOPS_PER_RUN, _MAX_HITS),
        "query": _query("hop", gte_ms, lte_ms, {"terms": {"run_id": run_ids}}),
        "sort": [{"run_id": {"order": "asc"}}, {"hop.number": {"order": "asc"}}],
        "_source": {"includes": _HOP_FIELDS},
    }


def detail_body(source_name: str, label: str, gte_ms: int, lte_ms: int, bucket_s: int,
                path_hash: Optional[str] = None) -> dict:
    """Detail tiles + E2E charts + path variants + latest run, in one query.

    With `path_hash` the tiles, charts and latest run cover only that path variant (a filter
    aggregation); the variants list always covers every run so the user can switch variant."""
    selected = {
        **_quality_aggs(),
        "over_time": {
            "date_histogram": {
                "field": "@timestamp",
                "fixed_interval": f"{bucket_s}s",
                "min_doc_count": 0,
                "extended_bounds": {"min": gte_ms, "max": lte_ms},
            },
            "aggs": _quality_aggs(),
        },
        "latest": {"top_hits": {
            "size": 1,
            "sort": [{"@timestamp": {"order": "desc"}}],
            "_source": {"includes": _RUN_FIELDS},
        }},
    }
    return {
        "size": 0,
        "track_total_hits": True,
        "query": _query("run", gte_ms, lte_ms, *_series_filter(source_name, label)),
        "aggs": {
            **(selected if not path_hash else
               {"sel": {"filter": {"term": {"run.path_hash": path_hash}}, "aggs": selected}}),
            "variants": {
                "terms": {"field": "run.path_hash", "size": 20},
                "aggs": {
                    "first_seen": {"min": {"field": "@timestamp"}},
                    "last_seen": {"max": {"field": "@timestamp"}},
                    "avg_ms": {"avg": {"field": "run.rtt.avg"}},
                    "loss_pct": {"avg": {"field": "run.loss_pct"}},
                    "sample": {"top_hits": {
                        "size": 1,
                        "sort": [{"@timestamp": {"order": "desc"}}],
                        "_source": {"includes": ["run.path_str", "run.as_path_str", "run.hop_count", "run.isp"]},
                    }},
                },
            },
        },
    }


def variant_run_ids_body(source_name: str, label: str, gte_ms: int, lte_ms: int, path_hash: str) -> dict:
    """run_ids of one path variant (hop docs carry run_id, not path_hash), newest first."""
    return {
        "size": _MAX_HITS,
        "query": _query("run", gte_ms, lte_ms, *_series_filter(source_name, label),
                        {"term": {"run.path_hash": path_hash}}),
        "sort": [{"@timestamp": {"order": "desc"}}],
        "_source": {"includes": ["run_id"]},
    }


def hop_latency_body(source_name: str, label: str, gte_ms: int, lte_ms: int, bucket_s: int,
                     run_ids: Optional[list[str]] = None) -> dict:
    """Per-hop latency over time for the 6 hops whose latency moves most (plan §1.3).
    `run_ids` limits it to the runs of one path variant."""
    extra = [{"terms": {"run_id": run_ids}}] if run_ids is not None else []
    return {
        "size": 0,
        "query": _query("hop", gte_ms, lte_ms, *_series_filter(source_name, label),
                        {"term": {"hop.responded": True}}, *extra),
        "aggs": {"hop": {
            "terms": {"field": "hop.number", "size": 6, "order": {"spread.std_deviation": "desc"}},
            "aggs": {
                "spread": {"extended_stats": {"field": "rtt.avg"}},
                "over_time": {
                    "date_histogram": {
                        "field": "@timestamp",
                        "fixed_interval": f"{bucket_s}s",
                        "min_doc_count": 0,
                        "extended_bounds": {"min": gte_ms, "max": lte_ms},
                    },
                    "aggs": {"avg_ms": {"avg": {"field": "rtt.avg"}}},
                },
            },
        }},
    }


def runs_body(source_name: str, label: str, gte_ms: int, lte_ms: int,
              search_after: Optional[list] = None, path_hash: Optional[str] = None) -> dict:
    extra = [{"term": {"run.path_hash": path_hash}}] if path_hash else []
    body: dict[str, Any] = {
        "size": RUNS_PAGE,
        "query": _query("run", gte_ms, lte_ms, *_series_filter(source_name, label), *extra),
        "sort": [{"@timestamp": {"order": "desc"}}, {"run_id": {"order": "asc"}}],
        "_source": {"includes": _RUN_FIELDS},
    }
    if search_after:
        body["search_after"] = search_after
    return body


TRACKER_PAGE = 1000      # runs per search_after page for the path-change tracker
TRACKER_MAX_PAGES = 10   # ≤ 10 000 runs per cluster per tick (a 24 h backfill of ~7 paths)
_TRACKER_FIELDS = ["@timestamp", "run_id", "source.name", "target.label", "run.reached", "run.path",
                   "run.as_path_str", "run.isp"]


def tracker_runs_body(pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int,
                      search_after: Optional[list] = None) -> dict:
    """Runs of the curated paths after the oldest watermark, oldest first (plan §3.5 step 1)."""
    body: dict[str, Any] = {
        "size": TRACKER_PAGE,
        "query": _query("run", gte_ms, lte_ms,
                        {"terms": {"source.name": sorted({s for s, _ in pairs})}},
                        {"terms": {"target.label": sorted({lbl for _, lbl in pairs})}}),
        "sort": [{"@timestamp": {"order": "asc"}}, {"run_id": {"order": "asc"}}],
        "_source": {"includes": _TRACKER_FIELDS},
    }
    if search_after:
        body["search_after"] = search_after
    return body


# ── Parsing ──────────────────────────────────────────────────────


# ── R-12 "Path Quality (MTR)" report (plan §5) ──────────────────

REPORT_UNREACHED_MAX = 10_000  # Q-08: unreached runs listed per cluster for outage periods
REPORT_HOTSPOTS = 20           # hops listed in the loss hotspot table
_UNREACHED_GAP_MS = 90_000     # runs are 60 s apart: a longer gap starts a new outage period


def _pairs_filter(pairs: list[tuple[str, str]]) -> dict:
    """Exactly the curated (source.name, target.label) pairs — no cross-product of the two lists."""
    return {"bool": {"should": [{"bool": {"filter": _series_filter(s, lbl)}} for s, lbl in pairs],
                     "minimum_should_match": 1}}


def report_body(pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int, bucket_s: int) -> dict:
    """Per path over the report range: quality (+ p95), distinct path hashes, ISP steering,
    egress-filtered runs, uplinks and an E2E timeline for the chart."""
    return {
        "size": 0,
        "query": _query("run", gte_ms, lte_ms, _pairs_filter(pairs)),
        "aggs": {"series": {
            "multi_terms": {"terms": [{"field": "source.name"}, {"field": "target.label"}],
                            "size": min(len(pairs), _SERIES_SIZE) or 1},
            "aggs": {
                **_quality_aggs(),
                "p95": {"percentiles": {"field": "run.rtt.avg", "percents": [95]}},
                "variants": {"cardinality": {"field": "run.path_hash"}},
                "steering": {"filters": {"filters": {
                    "expected": {"term": {"run.isp_match": True}},
                    "other": {"term": {"run.isp_match": False}},
                }}},
                # Reached, but no `isp` hop answered: the egress hop filters replies (plan §1.6).
                "egress_filtered": {"filter": {"bool": {
                    "filter": [{"term": {"run.reached": True}}],
                    "must_not": [{"exists": {"field": "run.isp"}}],
                }}},
                "uplinks": {"terms": {"field": "run.isp", "size": 10}},
                "over_time": {
                    "date_histogram": {"field": "@timestamp", "fixed_interval": f"{bucket_s}s",
                                       "min_doc_count": 0,
                                       "extended_bounds": {"min": gte_ms, "max": lte_ms}},
                    "aggs": {"avg_ms": {"avg": {"field": "run.rtt.avg"}},
                             "loss_pct": {"avg": {"field": "run.loss_pct"}}},
                },
            },
        }},
    }


def report_unreached_body(pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> dict:
    """Unreached runs in time order — grouped into outage periods (listing, not arithmetic)."""
    return {
        "size": REPORT_UNREACHED_MAX,
        "query": _query("run", gte_ms, lte_ms, _pairs_filter(pairs), {"term": {"run.reached": False}}),
        "sort": [{"@timestamp": {"order": "asc"}}],
        "_source": {"includes": ["@timestamp", "run_id", "source.name", "target.label"]},
    }


def report_hotspots_body(pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> dict:
    """Answering hops that lost packets, most frequent first."""
    return {
        "size": 0,
        "query": _query("hop", gte_ms, lte_ms, _pairs_filter(pairs),
                        {"term": {"hop.responded": True}}, {"range": {"loss_pct": {"gt": 0}}}),
        "aggs": {"hops": {
            "terms": {"field": "hop.ip", "size": REPORT_HOTSPOTS},
            "aggs": {
                "avg_loss": {"avg": {"field": "loss_pct"}},
                "worst_loss": {"max": {"field": "loss_pct"}},
                "runs": {"cardinality": {"field": "run_id"}},
                "target": {"max": {"field": "hop.is_last"}},
                "paths": {"terms": {"field": "target.label", "size": 5}},
                "info": {"top_hits": {"size": 1, "_source": {
                    "includes": ["hop.asn", "hop.as_org", "hop.hostname", "hop.net"]}}},
            },
        }},
    }


def _val(agg: Optional[dict]) -> Optional[float]:
    v = (agg or {}).get("value")
    return float(v) if v is not None else None


def parse_quality(b: dict, samples: Optional[int] = None) -> dict:
    n = int(samples if samples is not None else b.get("doc_count", 0))
    reached = int((b.get("reached") or {}).get("doc_count", 0))
    return {
        "avg_ms": _val(b.get("avg_ms")),
        "worst_ms": _val(b.get("worst_ms")),
        "jitter_ms": _val(b.get("jitter_ms")),
        "loss_pct": _val(b.get("loss_pct")),
        "reachability_pct": round(reached / n * 100, 2) if n else None,
        "samples": n,
    }


def parse_run(src: dict) -> dict:
    """A run document → the fields the API exposes (never raw _source)."""
    run = src.get("run") or {}
    rtt = run.get("rtt") or {}
    return {
        "run_id": src.get("run_id"),
        "ts": src.get("@timestamp"),
        "target_ip": (src.get("target") or {}).get("ip"),
        "reached": run.get("reached"),
        "loss_pct": run.get("loss_pct"),
        "avg_ms": rtt.get("avg"),
        "best_ms": rtt.get("best"),
        "worst_ms": rtt.get("worst"),
        "jitter_ms": rtt.get("stddev"),
        "hop_count": run.get("hop_count"),
        "silent_hops": run.get("silent_hops"),
        "path_hash": run.get("path_hash"),
        "path": run.get("path") or [],
        "as_path": run.get("as_path_str"),
        "isp": run.get("isp"),
        "isp_match": run.get("isp_match"),
    }


def parse_hop(src: dict) -> dict:
    hop = src.get("hop") or {}
    rtt = src.get("rtt") or {}
    net = hop.get("net") or {}
    geo = hop.get("geo") or {}
    return {
        "number": hop.get("number"),
        "ip": hop.get("ip"),
        "hostname": hop.get("hostname"),
        "asn": hop.get("asn"),
        "as_org": hop.get("as_org"),
        "responded": bool(hop.get("responded")),
        "is_last": bool(hop.get("is_last")),
        "net_type": net.get("type"),
        "net_name": net.get("name"),
        "net_cidr": net.get("cidr"),
        "city": geo.get("city"),
        "country_iso": geo.get("country_iso"),
        "loss_pct": src.get("loss_pct"),
        "last_ms": rtt.get("last"),
        "avg_ms": rtt.get("avg"),
        "best_ms": rtt.get("best"),
        "worst_ms": rtt.get("worst"),
        "stddev_ms": rtt.get("stddev"),
    }


def _hit_sources(agg: Optional[dict]) -> list[dict]:
    return [h.get("_source", {}) for h in ((agg or {}).get("hits") or {}).get("hits") or []]


def parse_discovered(b: dict, cluster: str) -> Optional[dict]:
    srcs = _hit_sources(b.get("latest"))
    if not srcs:
        return None
    s = srcs[0]
    source, target, probe = s.get("source") or {}, s.get("target") or {}, s.get("probe") or {}
    return {
        "cluster": cluster,
        "source_name": source.get("name"),
        "source_site": source.get("site"),
        "label": target.get("label"),
        "target_name": target.get("name"),
        "group": target.get("group"),
        "expect_isp": target.get("expect_isp"),
        "protocol": probe.get("protocol"),
        "port": probe.get("port"),
        "tos": probe.get("tos"),
        "source_ip": probe.get("source_ip"),
        "last_seen": s.get("@timestamp"),
    }


def parse_live_bucket(b: dict) -> dict:
    runs = [parse_run(s) for s in _hit_sources(b.get("latest"))]
    return {**parse_quality(b), "latest": runs[0] if runs else None,
            "max_avg_ms": _val(b.get("max_avg_ms")), "max_loss_pct": _val(b.get("max_loss_pct")),
            "failover_isp": failover_isp(runs)}


def failover_isp(runs: list[dict]) -> Optional[str]:
    """The uplink of a confirmed Failover: the newest K runs all left through an ISP other
    than the expected one (isp_match = false). None otherwise (plan §1.6)."""
    if len(runs) < FAILOVER_K or any(r.get("isp_match") is not False for r in runs[:FAILOVER_K]):
        return None
    return runs[0].get("isp")


# ── Reading rules (plan §1.4 – §1.6) ─────────────────────────────


def break_class(hop: Optional[dict]) -> str:
    """Where an unreached path stops, from the collector's hop.net tag only (plan §1.5 A)."""
    if hop is None:
        return "Source side"
    t, name = hop.get("net_type"), hop.get("net_name")
    if t == "private":
        return f"Site {name}" if name else "Private (unlisted)"
    if t == "isp":
        return f"ISP {name}" if name else "ISP"
    return "Transit"


def analyze_run(hops: list[dict], reached: Optional[bool]) -> dict:
    """Pure function over the hops of one run: a state per hop plus run-level flags.

    Hop states: ok · silent (no reply, normal) · filtered (loss or a slow reply that does not
    carry on to later hops: the router's own rate limit, information only) · loss_start /
    loss (real loss: starts here and continues to the target) · target · break (last reply of
    an unreached run) · after_break (silent hops past the break).
    """
    out = [dict(h, state="silent" if not h.get("responded") else "ok") for h in hops]
    answering = [i for i, h in enumerate(out) if h["responded"]]

    target_i = next((i for i, h in enumerate(out) if h.get("is_last") and h["responded"]), None)
    end_i = target_i if reached and target_i is not None else (answering[-1] if answering else None)

    # Real loss: the longest run of answering hops ending at the target that all lose packets.
    loss_from: Optional[int] = None
    if reached and target_i is not None and (out[target_i].get("loss_pct") or 0) > 0:
        for i in reversed([j for j in answering if j <= target_i]):
            if (out[i].get("loss_pct") or 0) > 0:
                loss_from = i
            else:
                break
    for i in answering:
        if end_i is not None and i > end_i:
            continue
        later = [j for j in answering if i < j <= (end_i if end_i is not None else i)]
        if loss_from is not None and i >= loss_from:
            out[i]["state"] = "loss_start" if i == loss_from else "loss"
        elif later and ((out[i].get("loss_pct") or 0) > 0 or _slow_reply(out, i, later)):
            out[i]["state"] = "filtered"
    if reached and target_i is not None:
        out[target_i]["state"] = "loss_start" if loss_from == target_i else (
            "loss" if loss_from is not None else "target")

    break_hop = None
    if not reached:
        if answering:
            last = answering[-1]
            out[last]["state"] = "break"
            for h in out[last + 1:]:
                h["state"] = "after_break"
            break_hop = out[last]
        else:
            for h in out:
                h["state"] = "after_break"

    egress_filtered = (not any(h.get("net_type") == "isp" for h in out)
                       and any(h.get("net_type") == "public" for h in out if h["responded"]))
    return {
        "hops": out,
        "break_point": None if reached else {
            "hop": break_hop["number"] if break_hop else None,
            "ip": break_hop["ip"] if break_hop else None,
            "cls": break_class(break_hop),
        },
        "egress_filtered": egress_filtered,
    }


def _slow_reply(hops: list[dict], i: int, later: list[int]) -> bool:
    avg = hops[i].get("avg_ms")
    later_avgs = [hops[j].get("avg_ms") for j in later if hops[j].get("avg_ms") is not None]
    return avg is not None and bool(later_avgs) and avg - max(later_avgs) > _SLOW_REPLY_MS


def derive_status(enabled: bool, expected_down: bool, m: Optional[dict],
                  warn_loss_pct: float, warn_latency_ms: float) -> str:
    """disabled / no_data / expected_down / unreachable / degraded / up — always from the
    end-to-end numbers (plan §1.2). Unreachable = the latest run did not reach the target;
    degraded uses the window average so one slow run does not flip the status."""
    if not enabled:
        return "disabled"
    latest = (m or {}).get("latest")
    if not m or not m.get("samples") or not latest:
        return "expected_down" if expected_down else "no_data"
    if not latest.get("reached"):
        return "expected_down" if expected_down else "unreachable"
    loss, avg = m.get("loss_pct"), m.get("avg_ms")
    if (loss is not None and loss > warn_loss_pct) or (avg is not None and avg > warn_latency_ms):
        return "degraded"
    return "up"


# ── Runners ──────────────────────────────────────────────────────


async def discover_series(gte_ms: int, lte_ms: int) -> list[dict]:
    """Paths every cluster reports in the window (powers the Add picker)."""
    names = list(CLUSTERS)
    results = await asyncio.gather(*(
        safe_search(CLUSTERS[c](), INDEX_PATTERN, discover_body(gte_ms, lte_ms)) for c in names
    ))
    out: list[dict] = []
    for cluster, resp in zip(names, results):
        for b in resp.get("aggregations", {}).get("series", {}).get("buckets", []):
            row = parse_discovered(b, cluster)
            if row:
                out.append(row)
    return out


async def _hops_by_run(cluster: str, run_ids: list[str], gte_ms: int, lte_ms: int) -> dict[str, list[dict]]:
    if not run_ids:
        return {}
    resp = await safe_search(CLUSTERS[cluster](), INDEX_PATTERN, hops_body(run_ids, gte_ms, lte_ms))
    out: dict[str, list[dict]] = {}
    for h in resp.get("hits", {}).get("hits", []):
        src = h.get("_source", {})
        out.setdefault(src.get("run_id"), []).append(parse_hop(src))
    return out


async def _live_cluster(cluster: str, pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> dict:
    resp = await safe_search(CLUSTERS[cluster](), INDEX_PATTERN, live_body(pairs, gte_ms, lte_ms))
    wanted = set(pairs)
    rows: dict[tuple[str, str], dict] = {}
    for b in resp.get("aggregations", {}).get("series", {}).get("buckets", []):
        key = tuple(b.get("key") or ())
        if key in wanted:
            rows[key] = parse_live_bucket(b)  # type: ignore[index]
    run_ids = [r["latest"]["run_id"] for r in rows.values() if r["latest"]]
    hops = await _hops_by_run(cluster, run_ids, gte_ms, lte_ms)
    for r in rows.values():
        if r["latest"]:
            r["analysis"] = analyze_run(hops.get(r["latest"]["run_id"], []), r["latest"]["reached"])
    return rows


async def mtr_live(pairs_by_cluster: dict[str, list[tuple[str, str]]], gte_ms: int, lte_ms: int
                   ) -> dict[tuple[str, str, str], dict]:
    """Window quality + latest run (with hop analysis) per curated path, keyed by
    (cluster, source_name, label). Two queries per cluster with paths: runs, then their hops."""
    jobs = [(c, pairs) for c, pairs in pairs_by_cluster.items() if pairs and c in CLUSTERS]
    results = await asyncio.gather(*(_live_cluster(c, pairs, gte_ms, lte_ms) for c, pairs in jobs))
    out: dict[tuple[str, str, str], dict] = {}
    for (cluster, _pairs), rows in zip(jobs, results):
        for (source, label), row in rows.items():
            out[(cluster, source, label)] = row
    return out


async def mtr_detail(cluster: str, source_name: str, label: str, gte_ms: int, lte_ms: int,
                     path_hash: Optional[str] = None) -> dict:
    bucket_s = bucket_seconds(gte_ms, lte_ms)
    client = CLUSTERS[cluster]()
    detail_q = safe_search(client, INDEX_PATTERN, detail_body(source_name, label, gte_ms, lte_ms, bucket_s, path_hash))
    if path_hash:
        resp, ids_resp = await asyncio.gather(detail_q, safe_search(
            client, INDEX_PATTERN, variant_run_ids_body(source_name, label, gte_ms, lte_ms, path_hash)))
        run_ids = [h.get("_source", {}).get("run_id") for h in ids_resp.get("hits", {}).get("hits", [])]
        hop_resp = await safe_search(client, INDEX_PATTERN,
                                     hop_latency_body(source_name, label, gte_ms, lte_ms, bucket_s, run_ids or ["-"]))
    else:
        resp, hop_resp = await asyncio.gather(detail_q, safe_search(
            client, INDEX_PATTERN, hop_latency_body(source_name, label, gte_ms, lte_ms, bucket_s)))
    root = resp.get("aggregations", {}) or {}
    total = resp.get("hits", {}).get("total", {}).get("value", 0)
    aggs = root.get("sel", {}) if path_hash else root
    selected_total = int(aggs.get("doc_count", 0)) if path_hash else total
    buckets = drop_partial_tail(aggs.get("over_time", {}).get("buckets", []), bucket_s, lte_ms)
    points = [{"ts_ms": int(b["key"]), **parse_quality(b)} for b in buckets]
    variants = []
    for b in root.get("variants", {}).get("buckets", []):
        sample = (_hit_sources(b.get("sample")) or [{}])[0].get("run") or {}
        variants.append({
            "path_hash": b["key"], "runs": int(b["doc_count"]),
            "share_pct": round(b["doc_count"] / total * 100, 1) if total else 0.0,
            "first_seen_ms": int(_val(b.get("first_seen")) or 0),
            "last_seen_ms": int(_val(b.get("last_seen")) or 0),
            "avg_ms": _val(b.get("avg_ms")), "loss_pct": _val(b.get("loss_pct")),
            "path": sample.get("path_str"), "as_path": sample.get("as_path_str"),
            "hop_count": sample.get("hop_count"), "isp": sample.get("isp"),
        })
    hop_series = []
    for b in (hop_resp.get("aggregations", {}) or {}).get("hop", {}).get("buckets", []):
        hb = drop_partial_tail(b.get("over_time", {}).get("buckets", []), bucket_s, lte_ms)
        hop_series.append({"hop": int(b["key"]),
                           "points": [{"ts_ms": int(x["key"]), "avg_ms": _val(x.get("avg_ms"))} for x in hb]})
    latest_src = _hit_sources(aggs.get("latest"))
    latest = parse_run(latest_src[0]) if latest_src else None
    analysis = None
    if latest:
        hops = await _hops_by_run(cluster, [latest["run_id"]], gte_ms, lte_ms)
        analysis = analyze_run(hops.get(latest["run_id"], []), latest["reached"])
    return {
        "bucket_seconds": bucket_s,
        "stats": parse_quality(aggs, samples=selected_total),
        "points": points,
        "variants": variants,
        "hop_series": hop_series,
        "latest": latest,
        "analysis": analysis,
    }


async def tracker_runs(cluster: str, pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> list[dict]:
    """Every run of the given paths in the window, oldest first: one paged query per cluster
    (search_after, Q-04/Q-08), capped at TRACKER_MAX_PAGES. Returns
    {ts_ms, run_id, source, label, reached, path, as_path, isp} rows."""
    wanted = set(pairs)
    out: list[dict] = []
    cursor: Optional[list] = None
    for _ in range(TRACKER_MAX_PAGES):
        resp = await safe_search(CLUSTERS[cluster](), INDEX_PATTERN,
                                 tracker_runs_body(pairs, gte_ms, lte_ms, cursor), use_cache=False)
        hits = resp.get("hits", {}).get("hits", [])
        for h in hits:
            src = h.get("_source", {})
            key = ((src.get("source") or {}).get("name"), (src.get("target") or {}).get("label"))
            if key not in wanted:
                continue
            run = src.get("run") or {}
            out.append({
                "ts_ms": int(h["sort"][0]), "run_id": src.get("run_id"),
                "source": key[0], "label": key[1], "reached": bool(run.get("reached")),
                "path": run.get("path") or [], "as_path": run.get("as_path_str"), "isp": run.get("isp"),
            })
        if len(hits) < TRACKER_PAGE:
            break
        cursor = hits[-1]["sort"]
    return out


async def mtr_runs(cluster: str, source_name: str, label: str, gte_ms: int, lte_ms: int,
                   search_after: Optional[list] = None, path_hash: Optional[str] = None) -> dict:
    resp = await safe_search(CLUSTERS[cluster](), INDEX_PATTERN,
                             runs_body(source_name, label, gte_ms, lte_ms, search_after, path_hash), use_cache=False)
    hits = resp.get("hits", {}).get("hits", [])
    return {
        "runs": [parse_run(h.get("_source", {})) for h in hits],
        "next": hits[-1].get("sort") if len(hits) == RUNS_PAGE else None,
    }


async def mtr_run_hops(cluster: str, run_id: str, ts_ms: int) -> dict:
    """Hops of one run. The run's own timestamp bounds the query (Q-01)."""
    gte, lte = ts_ms - 120_000, ts_ms + 120_000
    hops = (await _hops_by_run(cluster, [run_id], gte, lte)).get(run_id, [])
    reached = any(h["is_last"] and h["responded"] for h in hops)
    return analyze_run(hops, reached)


# ── R-12 report runner ──────────────────────────────────────────


def parse_report_bucket(b: dict) -> dict:
    steer = (b.get("steering") or {}).get("buckets") or {}
    p95 = ((b.get("p95") or {}).get("values") or {}).get("95.0")
    return {
        **parse_quality(b),
        "p95_ms": float(p95) if p95 is not None else None,
        "variants": int((b.get("variants") or {}).get("value") or 0),
        "on_expected": int((steer.get("expected") or {}).get("doc_count", 0)),
        "on_other": int((steer.get("other") or {}).get("doc_count", 0)),
        "egress_filtered": int((b.get("egress_filtered") or {}).get("doc_count", 0)),
        "uplinks": [(u.get("key"), int(u.get("doc_count", 0)))
                    for u in (b.get("uplinks") or {}).get("buckets", [])],
        "timeline": [{"ts": int(t.get("key", 0)), "avg_ms": _val(t.get("avg_ms")),
                      "loss_pct": _val(t.get("loss_pct")), "runs": int(t.get("doc_count", 0))}
                     for t in (b.get("over_time") or {}).get("buckets", [])],
    }


def unreached_periods(srcs: list[dict]) -> dict[tuple[str, str], dict]:
    """Group unreached runs (time-ordered) into outage periods per path. Two or more runs in a
    row make a period; a lone failed run only counts as isolated."""
    by_key: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for s in srcs:
        key = ((s.get("source") or {}).get("name"), (s.get("target") or {}).get("label"))
        ts = _ts_ms(s.get("@timestamp"))
        if ts is not None:
            by_key.setdefault(key, []).append((ts, s.get("run_id")))  # type: ignore[arg-type]
    out: dict[tuple[str, str], dict] = {}
    for key, runs in by_key.items():
        groups: list[list[tuple[int, str]]] = []
        for r in runs:
            if groups and r[0] - groups[-1][-1][0] <= _UNREACHED_GAP_MS:
                groups[-1].append(r)
            else:
                groups.append([r])
        out[key] = {
            "periods": [{"start_ms": g[0][0], "end_ms": g[-1][0], "runs": len(g), "last_run_id": g[-1][1]}
                        for g in groups if len(g) >= 2],
            "isolated": sum(1 for g in groups if len(g) == 1),
        }
    return out


def _ts_ms(v: Any) -> Optional[int]:
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        from datetime import datetime
        try:
            return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def parse_hotspot(b: dict) -> dict:
    info = (_hit_sources(b.get("info")) or [{}])[0].get("hop") or {}
    net = info.get("net") or {}
    return {
        "ip": b.get("key"),
        "hostname": info.get("hostname"),
        "asn": info.get("asn"),
        "as_org": info.get("as_org"),
        "net": f"{net.get('type')} {net.get('name') or ''}".strip() if net.get("type") else None,
        "samples": int(b.get("doc_count", 0)),
        "runs": int((b.get("runs") or {}).get("value") or 0),
        "avg_loss": _val(b.get("avg_loss")),
        "worst_loss": _val(b.get("worst_loss")),
        "is_target": bool(_val(b.get("target"))),
        "paths": [p.get("key") for p in (b.get("paths") or {}).get("buckets", [])],
    }


async def mtr_report(cluster: str, pairs: list[tuple[str, str]], gte_ms: int, lte_ms: int) -> dict:
    """R-12 data for one cluster: three queries in parallel (quality, unreached runs, loss
    hotspots), then one hop query for the last run of every outage period (break point)."""
    if not pairs or cluster not in CLUSTERS:
        return {"series": {}, "outages": {}, "hotspots": []}
    client = CLUSTERS[cluster]()
    bucket_s = bucket_seconds(gte_ms, lte_ms)
    main, unr, hot = await asyncio.gather(
        safe_search(client, INDEX_PATTERN, report_body(pairs, gte_ms, lte_ms, bucket_s)),
        safe_search(client, INDEX_PATTERN, report_unreached_body(pairs, gte_ms, lte_ms)),
        safe_search(client, INDEX_PATTERN, report_hotspots_body(pairs, gte_ms, lte_ms)),
    )
    wanted = set(pairs)
    series: dict[tuple[str, str], dict] = {}
    for b in main.get("aggregations", {}).get("series", {}).get("buckets", []):
        key = tuple(b.get("key") or ())
        if key in wanted:
            series[key] = parse_report_bucket(b)  # type: ignore[index]
    outages = unreached_periods([h.get("_source", {}) for h in unr.get("hits", {}).get("hits", [])])
    last_ids = [p["last_run_id"] for o in outages.values() for p in o["periods"]][:_MAX_HITS // HOPS_PER_RUN]
    hops = await _hops_by_run(cluster, last_ids, gte_ms, lte_ms)
    for o in outages.values():
        for p in o["periods"]:
            bp = analyze_run(hops.get(p["last_run_id"], []), False)["break_point"] if p["last_run_id"] in hops else None
            p["break_point"] = bp
    hotspots = [parse_hotspot(b) for b in hot.get("aggregations", {}).get("hops", {}).get("buckets", [])]
    return {"series": series, "outages": outages, "hotspots": hotspots}

