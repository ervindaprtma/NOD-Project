// MTR Monitor API shapes (backend/app/api/mtr.py) + shared presentational helpers.
import { formatMs, formatPercent } from "@/lib/constants";

export type MtrStatus = "up" | "path_changed" | "degraded" | "unreachable" | "expected_down" | "disabled" | "no_data";
export type HopState = "ok" | "silent" | "filtered" | "loss_start" | "loss" | "target" | "break" | "after_break";

export interface MtrQuality {
  avg_ms: number | null;
  worst_ms: number | null;
  jitter_ms: number | null;
  loss_pct: number | null;
  reachability_pct: number | null;
  samples: number;
}

export interface MtrRun {
  run_id: string;
  ts: string;
  target_ip: string | null;
  reached: boolean | null;
  loss_pct: number | null;
  avg_ms: number | null;
  best_ms: number | null;
  worst_ms: number | null;
  jitter_ms: number | null;
  hop_count: number | null;
  silent_hops: number | null;
  path_hash: string | null;
  path: string[];
  as_path: string | null;
  isp: string | null;
  isp_match: boolean | null;
}

export interface MtrHop {
  number: number;
  ip: string | null;
  hostname: string | null;
  asn: string | null;
  as_org: string | null;
  responded: boolean;
  is_last: boolean;
  net_type: string | null;
  net_name: string | null;
  net_cidr: string | null;
  city: string | null;
  country_iso: string | null;
  loss_pct: number | null;
  last_ms: number | null;
  avg_ms: number | null;
  best_ms: number | null;
  worst_ms: number | null;
  stddev_ms: number | null;
  state: HopState;
}

export interface MtrAnalysis {
  hops: MtrHop[];
  break_point: { hop: number | null; ip: string | null; cls: string } | null;
  egress_filtered: boolean;
}

export interface MtrSeries {
  id: string;
  cluster: "dc" | "drc";
  source_name: string;
  source_site: string;
  label: string;
  display_name: string;
  custom_name: string | null;
  group_name: string | null;
  target_name: string;
  protocol: string;
  port: number | null;
  tos: number | null;
  source_ip: string | null;
  expect_isp: string | null;
  expected_down: boolean;
  enabled: boolean;
  status: MtrStatus;
  failover_isp: string | null;
  flapping: boolean;
  changes_24h: number;
  as_changes_24h: number;
  last_change_ms: number | null;
  quality: MtrQuality;
  latest: MtrRun | null;
  analysis: MtrAnalysis | null;
}

export interface MtrSeriesList {
  window_ms: number;
  failover_runs: number;
  warn_loss_pct: number;
  warn_latency_ms: number;
  series: MtrSeries[];
}

export interface DiscoveredSeries {
  cluster: "dc" | "drc";
  source_name: string;
  source_site: string | null;
  label: string;
  target_name: string | null;
  group: string | null;
  expect_isp: string | null;
  protocol: string | null;
  port: number | null;
  tos: number | null;
  source_ip: string | null;
  last_seen: string | null;
}

export interface MtrPoint extends MtrQuality {
  ts_ms: number;
}

export interface MtrVariant {
  path_hash: string;
  runs: number;
  share_pct: number;
  first_seen_ms: number;
  last_seen_ms: number;
  avg_ms: number | null;
  loss_pct: number | null;
  path: string | null;
  as_path: string | null;
  hop_count: number | null;
  isp: string | null;
  same_route: boolean;   // tracker: same as the current route (only ECMP / target IP differ)
}

export interface MtrEvent {
  id: string;
  kind: "change" | "flapping";
  level: string;
  detected_at: string;
  confirmed_at: string | null;
  ended_at: string | null;
  first_run_id: string | null;
  confirm_run_id: string | null;
  from_path: string[] | null;
  to_path: string[] | null;
  diverge_hop: number | null;
  changed_hops: number[] | null;
  from_as_path: string | null;
  to_as_path: string | null;
  asn_changed: boolean;
  from_isp: string | null;
  to_isp: string | null;
  isp_changed: boolean;
  switches: number | null;
}

export interface MtrEventsPage {
  total: number;
  events: MtrEvent[];
}

export interface MtrDetail {
  gte_ms: number;
  lte_ms: number;
  bucket_seconds: number;
  stats: MtrQuality;
  points: MtrPoint[];
  variants: MtrVariant[];
  hop_series: { hop: number; points: { ts_ms: number; avg_ms: number | null }[] }[];
  latest: MtrRun | null;
  analysis: MtrAnalysis | null;
  events: MtrEvent[];
}

export interface MtrRunsPage {
  runs: MtrRun[];
  next: [number, string] | null;
}

// ── Presentational helpers ──

// Same badge classes as Ping Monitor; "unreachable" is MTR's "down", "path changed" = a change
// confirmed in the last 15 minutes (badge-info).
export const STATUS_STYLE: Record<MtrStatus, { dot: string; badge: string; label: string }> = {
  up: { dot: "bg-emerald-500", badge: "badge-success", label: "Up" },
  path_changed: { dot: "bg-blue-500", badge: "badge-info", label: "Path changed" },
  degraded: { dot: "bg-amber-500", badge: "badge-warning", label: "Degraded" },
  unreachable: { dot: "bg-red-500", badge: "badge-danger", label: "Unreachable" },
  expected_down: { dot: "bg-slate-400", badge: "badge-neutral", label: "Expected down" },
  disabled: { dot: "bg-slate-400", badge: "badge-neutral", label: "Disabled" },
  no_data: { dot: "bg-slate-400", badge: "badge-neutral", label: "No data" },
};

export const STATUS_RANK: Record<MtrStatus, number> = {
  unreachable: 0, degraded: 1, path_changed: 2, no_data: 3, up: 4, expected_down: 5, disabled: 6,
};

export const fmtMs = (v: number | null | undefined): string => (v == null ? "—" : formatMs(v));
export const fmtPct = (v: number | null | undefined): string => (v == null ? "—" : formatPercent(v));

export function fmtAge(iso: string | null | undefined): string {
  return iso ? fmtAgeMs(new Date(iso).getTime()) : "—";
}

export function fmtAgeMs(ms: number): string {
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  return `${Math.round(s / 3600)}h`;
}

export const probeLabel = (s: { protocol: string; port: number | null }): string =>
  `${s.protocol.toUpperCase()}${s.port ? ` ${s.port}` : ""}`;

// Note under the status badge: break point / failover / filtered, in that order of weight.
export function statusNote(s: MtrSeries): { text: string; tone: "danger" | "warn" | "info" | "muted" } | null {
  const bp = s.analysis?.break_point;
  if (s.status === "unreachable" && bp) {
    return { text: bp.hop ? `breaks after hop ${bp.hop} · ${bp.cls}` : `no hop answers · ${bp.cls}`, tone: "danger" };
  }
  if (s.status === "degraded") {
    const lossy = (s.quality.loss_pct ?? 0) > 0;
    return { text: lossy ? "loss > threshold" : "latency > threshold", tone: "warn" };
  }
  if (s.last_change_ms && s.status === "path_changed") {
    return { text: `path changed ${fmtAgeMs(s.last_change_ms)} ago`, tone: "info" };
  }
  const filtered = s.analysis?.hops.filter((h) => h.state === "filtered").length ?? 0;
  return filtered ? { text: `${filtered} filtered hop${filtered > 1 ? "s" : ""} (info)`, tone: "muted" } : null;
}

// Hop dot styling, shared by the list strip, the live map and the detail chain (design legend).
export const HOP_DOT: Record<HopState, string> = {
  ok: "bg-emerald-500",
  silent: "border border-dashed border-slate-400",
  filtered: "bg-slate-300 dark:bg-slate-600",
  loss_start: "bg-red-500",
  loss: "bg-red-300 dark:bg-red-800",
  target: "bg-emerald-500 rounded-[2px]",
  break: "bg-red-500",
  after_break: "border border-dashed border-slate-300",
};

export const HOP_NOTE: Partial<Record<HopState, string>> = {
  silent: "no reply — normal while later hops answer",
  filtered: "filtered / rate-limited at this hop — target reachable",
  loss_start: "loss starts here and continues to the target",
  loss: "loss continues",
  break: "last reply — nothing answers after this hop",
};

// ── Zones: consecutive hops grouped by the collector's hop.net tag, then AS (plan §1.5) ──

export interface Zone {
  key: string;
  label: string;
  meta: string;
  hops: MtrHop[];
  kind: "site" | "isp" | "private" | "transit" | "target" | "gap";
}

function zoneOf(h: MtrHop, targetAsn: string | null): Omit<Zone, "hops"> | null {
  if (!h.responded) return null;  // silent hops join the zone they sit in
  const where = [h.as_org, h.city].filter(Boolean).join(" · ");
  if (h.net_type === "private" && h.net_name) {
    return { key: `site:${h.net_name}`, label: `Site · ${h.net_name}`, meta: [h.net_cidr, "private"].filter(Boolean).join(" · "), kind: "site" };
  }
  if (h.net_type === "private") return { key: "private", label: "Private (unlisted)", meta: "private", kind: "private" };
  if (h.net_type === "isp") {
    return { key: `isp:${h.net_name}`, label: `ISP ${h.net_name ?? ""}${h.asn ? ` · ${h.asn}` : ""}`.trim(), meta: where, kind: "isp" };
  }
  const isTarget = h.is_last || (!!h.asn && h.asn === targetAsn);
  const asn = h.asn ?? "no ASN";
  return isTarget
    ? { key: `target:${asn}`, label: `Target · ${asn}`, meta: where, kind: "target" }
    : { key: `transit:${asn}`, label: `Transit · ${asn}`, meta: where, kind: "transit" };
}

export function buildZones(hops: MtrHop[]): Zone[] {
  const targetAsn = hops.find((h) => h.is_last && h.responded)?.asn ?? null;
  const zones: Zone[] = [];
  const gap = hops.filter((h) => h.state === "after_break");
  for (const h of hops) {
    if (h.state === "after_break") continue;
    const z = zoneOf(h, targetAsn);
    const cur = zones[zones.length - 1];
    if (!z) {
      if (cur) cur.hops.push(h);
      else zones.push({ key: "gap:start", label: "No reply", meta: "", hops: [h], kind: "gap" });
    } else if (cur && cur.key === z.key) cur.hops.push(h);
    else zones.push({ ...z, hops: [h] });
  }
  if (gap.length) {
    zones.push({
      key: "gap:end", kind: "gap", hops: gap, meta: "no ASN · no geo",
      label: `No reply · hops ${gap[0].number}–${gap[gap.length - 1].number}`,
    });
  }
  return zones;
}

// Status-note colour classes (list, map card, detail header).
export const NOTE_TONE: Record<"danger" | "warn" | "info" | "muted", string> = {
  danger: "text-red-600 dark:text-red-400",
  warn: "text-amber-600 dark:text-amber-400",
  info: "text-blue-600 dark:text-blue-400",
  muted: "text-muted-foreground",
};
