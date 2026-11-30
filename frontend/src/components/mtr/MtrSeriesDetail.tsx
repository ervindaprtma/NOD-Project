"use client";

import { useEffect, useRef, useState } from "react";
import useSWR from "swr";
import { swrFetcher } from "@/lib/api";
import { cn } from "@/lib/utils";
import { TIME_PRESETS, formatBucketLabelWIB, formatDateTime } from "@/lib/constants";
import TimeRangePicker, { type CustomTimeRange } from "@/components/panels/TimeRangePicker";
import type { Envelope } from "@/components/network-devices/types";
import { PingChart } from "@/components/ping/PingTargetDetail";
import type { MtrDetail, MtrSeries, MtrVariant } from "./types";
import { NOTE_TONE, STATUS_STYLE, fmtMs, fmtPct, probeLabel, statusNote } from "./types";
import { HopChain } from "./HopChain";
import { HopTable } from "./HopTable";
import { RunHistory } from "./RunHistory";
import { ChangeLog } from "./ChangeLog";
import { LabelMarker, uplinkOf } from "./MtrSeriesTable";

const DEFAULT_PRESET = "1h";
const presetSeconds = (label: string) => TIME_PRESETS.find((p) => p.label === label)?.seconds ?? 3600;
// Path-variant chips (detail + run history). Fixed order so a path keeps its colour on refresh.
const VARIANT_COLORS = ["#10b981", "#3b82f6", "#f97316", "#8b5cf6", "#ec4899", "#eab308", "#06b6d4", "#64748b"];
const HOP_COLORS = ["#3b82f6", "#f97316", "#10b981", "#8b5cf6", "#ef4444", "#06b6d4"];

// Time-range state lives in the URL (?range=1h | &gte_ms=…&lte_ms=…), same as Ping Monitor.
function writeRangeToUrl(preset: string, gte: number, lte: number) {
  const p = new URLSearchParams(window.location.search);
  if (preset === "custom") {
    p.delete("range");
    p.set("gte_ms", String(gte));
    p.set("lte_ms", String(lte));
  } else {
    p.set("range", preset);
    p.delete("gte_ms");
    p.delete("lte_ms");
  }
  window.history.replaceState(null, "", `${window.location.pathname}?${p.toString()}`);
}

const rangeLabel = (g: number, l: number) => `${formatDateTime(g)} — ${formatDateTime(l)}`;
const VARIANT_PAD_MS = 5 * 60_000;  // margin around a variant's active window

function writeVariantToUrl(hash: string | null) {
  const p = new URLSearchParams(window.location.search);
  if (hash) p.set("variant", hash);
  else p.delete("variant");
  window.history.replaceState(null, "", `${window.location.pathname}?${p.toString()}`);
}

// Detail view (plan §1.3): Ping Monitor header + time controls, stat tiles, current path
// (hop map + hop table), E2E and per-hop charts, path variants, run history.
export function MtrSeriesDetail({
  series,
  refreshMs,
  isAdmin,
  onBack,
  onEdit,
}: {
  series: MtrSeries;
  refreshMs: number;
  isAdmin: boolean;
  onBack: () => void;
  onEdit: () => void;
}) {
  const [preset, setPreset] = useState(DEFAULT_PRESET);
  const [gteMs, setGteMs] = useState(() => Date.now() - presetSeconds(DEFAULT_PRESET) * 1000);
  const [lteMs, setLteMs] = useState(() => Date.now());
  const [customLabel, setCustomLabel] = useState<string | null>(null);
  const [showPicker, setShowPicker] = useState(false);
  const [isZoomed, setIsZoomed] = useState(false);
  const [selectedHop, setSelectedHop] = useState<number | null>(null);
  const preZoom = useRef<{ preset: string; gteMs: number; lteMs: number; customLabel: string | null } | null>(null);
  // Path-variant focus: everything below follows one path_hash; the range jumps to when it was
  // active, and "All paths" restores the range from before.
  const [variant, setVariant] = useState<string | null>(null);
  const preVariant = useRef<{ preset: string; gteMs: number; lteMs: number; customLabel: string | null } | null>(null);

  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    const g = Number(p.get("gte_ms"));
    const l = Number(p.get("lte_ms"));
    const r = p.get("range");
    if (g && l && l > g) {
      setPreset("custom");
      setGteMs(g);
      setLteMs(l);
      setCustomLabel(rangeLabel(g, l));
    } else if (r && TIME_PRESETS.some((x) => x.label === r)) {
      setPreset(r);
    }
    const v = p.get("variant");
    if (v && /^[0-9a-f]{6,64}$/.test(v)) setVariant(v);
  }, []);

  // A preset slides to "now" on every refresh tick; a custom / zoomed range stays fixed.
  const live = preset !== "custom";
  useEffect(() => {
    if (!live) return;
    const tick = () => {
      const now = Date.now();
      setGteMs(now - presetSeconds(preset) * 1000);
      setLteMs(now);
    };
    tick();
    if (refreshMs <= 0) return;
    const id = setInterval(tick, refreshMs);
    return () => clearInterval(id);
  }, [live, preset, refreshMs]);

  function applyPreset(label: string) {
    setPreset(label);
    setCustomLabel(null);
    setShowPicker(false);
    setIsZoomed(false);
    const now = Date.now();
    writeRangeToUrl(label, now - presetSeconds(label) * 1000, now);
  }

  function applyCustom(r: CustomTimeRange) {
    setPreset("custom");
    setGteMs(r.gte_ms);
    setLteMs(r.lte_ms);
    setCustomLabel(rangeLabel(r.gte_ms, r.lte_ms));
    setShowPicker(false);
    writeRangeToUrl("custom", r.gte_ms, r.lte_ms);
  }

  function applyZoom(g: number, l: number) {
    if (!isZoomed) {
      preZoom.current = { preset, gteMs, lteMs, customLabel };
      setIsZoomed(true);
    }
    applyCustom({ gte_ms: g, lte_ms: l });
  }

  function resetZoom() {
    const s = preZoom.current;
    setIsZoomed(false);
    if (!s) return;
    setPreset(s.preset);
    setGteMs(s.gteMs);
    setLteMs(s.lteMs);
    setCustomLabel(s.customLabel);
    writeRangeToUrl(s.preset, s.gteMs, s.lteMs);
  }

  function selectVariant(v: MtrVariant) {
    if (variant === v.path_hash) { clearVariant(); return; }
    if (!variant) preVariant.current = { preset, gteMs, lteMs, customLabel };
    setVariant(v.path_hash);
    writeVariantToUrl(v.path_hash);
    setIsZoomed(false);
    setSelectedHop(null);
    applyCustom({ gte_ms: v.first_seen_ms - VARIANT_PAD_MS, lte_ms: Math.min(Date.now(), v.last_seen_ms + VARIANT_PAD_MS) });
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function clearVariant() {
    const s = preVariant.current;
    setVariant(null);
    writeVariantToUrl(null);
    setSelectedHop(null);
    preVariant.current = null;
    if (!s) return;
    setPreset(s.preset);
    setGteMs(s.gteMs);
    setLteMs(s.lteMs);
    setCustomLabel(s.customLabel);
    writeRangeToUrl(s.preset, s.gteMs, s.lteMs);
  }

  const { data, isLoading } = useSWR<Envelope<MtrDetail>>(
    `/api/v1/mtr/series/${series.id}/detail?gte_ms=${gteMs}&lte_ms=${lteMs}${variant ? `&path_hash=${variant}` : ""}`,
    swrFetcher,
    { keepPreviousData: true },
  );
  const d = data?.data;
  const loading = isLoading && !d;
  const bucketMs = (d?.bucket_seconds ?? 60) * 1000;
  const chartData = (d?.points ?? []).map((p, i, arr) => ({
    timestamp: formatBucketLabelWIB(p.ts_ms, i > 0 ? arr[i - 1].ts_ms : null),
    tsMs: p.ts_ms,
    "Avg latency": p.avg_ms,
    "Worst latency": p.worst_ms,
    "Packet loss": p.loss_pct,
    Jitter: p.jitter_ms,
  }));
  const hopKeys = (d?.hop_series ?? []).map((h) => `Hop ${h.hop}`);
  const hopData = (d?.points ?? []).map((p, i, arr) => {
    const row: Record<string, string | number | null> = {
      timestamp: formatBucketLabelWIB(p.ts_ms, i > 0 ? arr[i - 1].ts_ms : null),
      tsMs: p.ts_ms,
    };
    for (const h of d?.hop_series ?? []) row[`Hop ${h.hop}`] = h.points.find((x) => x.ts_ms === p.ts_ms)?.avg_ms ?? null;
    return row;
  });
  // Path-change markers (plan §1.3): a vertical line at the bucket holding the confirming run;
  // flapping marks where it started.
  const points = d?.points ?? [];
  const markers = (d?.events ?? []).flatMap((e) => {
    const at = new Date(e.kind === "change" ? e.confirmed_at ?? e.detected_at : e.detected_at).getTime();
    let i = -1;
    points.forEach((p, j) => { if (p.ts_ms <= at) i = j; });
    return i < 0 ? [] : [{ x: chartData[i].timestamp, label: e.kind === "change" ? (e.asn_changed ? "AS path change" : "path change") : "unstable" }];
  });
  const variantIndex = new Map((d?.variants ?? []).map((v, i) => [v.path_hash, i]));
  const variantColor = (hash: string | null) =>
    hash != null && variantIndex.has(hash) ? VARIANT_COLORS[variantIndex.get(hash)! % VARIANT_COLORS.length] : "#cbd5e1";

  const st = STATUS_STYLE[series.status];
  const note = statusNote(series);
  const up = uplinkOf(series);
  const run = d?.latest ?? null;

  return (
    <div>
      {/* Header — Ping Monitor detail identity row + SD-WAN SLA time controls */}
      <div className="flex flex-wrap items-center gap-3 mb-2">
        <button onClick={onBack} className="text-sm text-muted-foreground hover:text-foreground">← MTR paths</button>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className={`inline-block w-2 h-2 rounded-full ${st.dot}`} />
          <span className="font-semibold">{series.display_name}</span>
          <span className="text-muted-foreground">
            {series.source_name} ({series.source_site}) → <span className="font-mono">{series.target_name}</span>
            {run?.target_ip && run.target_ip !== series.target_name ? <span className="font-mono"> {run.target_ip}</span> : null}
            {" "}· {probeLabel(series)}{series.group_name ? ` · ${series.group_name}` : ""}
          </span>
          <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${st.badge}`}>{st.label}</span>
          <LabelMarker s={series} />
          {isAdmin ? (
            <button onClick={onEdit} className="px-2.5 py-1 text-xs rounded-md border border-border hover:bg-muted/50">✎ Edit</button>
          ) : null}
        </div>
        <div className="ml-auto flex items-center gap-2 flex-wrap">
          {isZoomed && (
            <button onClick={resetZoom} title="Restore the view before drag-zoom"
              className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium text-muted-foreground hover:bg-muted/50 transition-colors">
              ⟲ Reset zoom
            </button>
          )}
          <div className="flex gap-1 bg-muted rounded-md p-1">
            {TIME_PRESETS.map((p) => (
              <button key={p.label} onClick={() => applyPreset(p.label)}
                className={cn("px-2.5 py-1 text-xs rounded-sm transition-colors",
                  preset === p.label ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground")}>
                {p.label}
              </button>
            ))}
            <button onClick={() => setShowPicker(true)} title={customLabel || "Select custom date/time range"}
              className={cn("px-2.5 py-1 text-xs rounded-sm transition-colors",
                preset === "custom" ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground")}>
              {preset === "custom" && customLabel ? (customLabel.length > 20 ? customLabel.slice(0, 18) + "…" : customLabel) : "Custom"}
            </button>
          </div>
        </div>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-xs text-muted-foreground mb-4 pl-1">
        <span>
          Uplink <b className={cn("font-semibold", up.tone === "warn" ? "text-amber-600 dark:text-amber-400" : "text-foreground")}>{up.text}</b>
          {up.sub ? ` · ${up.sub}` : ""}
        </span>
        <span>ToS <span className="font-mono text-foreground">{series.tos ?? "—"}</span> · source IP <span className="font-mono">{series.source_ip ?? "—"}</span></span>
        <span>AS path <span className="font-mono text-foreground">{run?.as_path || "—"}</span></span>
        {note ? <span className={NOTE_TONE[note.tone]}>{note.text}</span> : null}
        <span>{series.changes_24h} path change{series.changes_24h === 1 ? "" : "s"} in 24 h</span>
      </div>

      {variant ? (
        <VariantBanner hash={variant} meta={d?.variants.find((v) => v.path_hash === variant)} color={variantColor(variant)}
          onClear={clearVariant} />
      ) : null}

      {/* Stat tiles — OverviewCards.Kpi markup */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4">
        <Kpi label="Reachability" value={d?.stats.reachability_pct != null ? `${d.stats.reachability_pct.toFixed(2)}%` : "—"}
          hint={d ? `${d.stats.samples} runs` : undefined} />
        <Kpi label="E2E avg / worst" value={d?.stats.avg_ms != null ? `${fmtMs(d.stats.avg_ms)} / ${fmtMs(d.stats.worst_ms)}` : "—"} />
        <Kpi label="Loss" value={fmtPct(d?.stats.loss_pct)} hint={d ? `jitter ${fmtMs(d.stats.jitter_ms)}` : undefined} />
        <Kpi label="Distinct paths" value={d ? String(d.variants.length) : "—"} hint="path_hash in range" />
      </div>

      {/* Current path — latest run in range (of the focused variant, when one is picked) */}
      <div className="bg-card border rounded-lg p-4 mb-4">
        <div className="flex flex-wrap items-center gap-2 mb-3">
          <h3 className="text-sm font-semibold">{variant ? "Variant path" : "Current path"}</h3>
          {run ? (
            <span className="text-[11px] text-muted-foreground">
              {variant ? "latest run of this variant in range" : "latest run in range"} · {formatDateTime(run.ts, { seconds: true, timeZone: "Asia/Jakarta" })} WIB ·{" "}
              <span className="font-mono">{run.run_id}</span> · path <span className="font-mono">{run.path_hash}</span>
            </span>
          ) : null}
        </div>
        {loading ? (
          <div className="h-24 bg-muted animate-pulse rounded" />
        ) : d?.analysis && run ? (
          <div className="space-y-3">
            <HopChain analysis={d.analysis} source={{ name: series.source_name, site: series.source_site }}
              targetName={series.target_name} reached={run.reached} selected={selectedHop} onSelect={setSelectedHop} />
            <HopTable hops={d.analysis.hops} selected={selectedHop} onSelect={setSelectedHop} />
          </div>
        ) : (
          <p className="text-xs text-muted-foreground py-6 text-center">
            {variant ? "This path variant has no run in this range." : "No run in this range."}
          </p>
        )}
      </div>

      <div className="space-y-4 mb-4">
        <PingChart title="End-to-end latency (ms)" loading={loading} data={chartData} bucketMs={bucketMs}
          categories={["Avg latency", "Worst latency"]} colors={["#3b82f6", "#f97316"]} unit="ms" onRangeSelect={applyZoom} markers={markers} connectNulls={!!variant} />
        <PingChart title="End-to-end loss (%)" loading={loading} data={chartData} bucketMs={bucketMs}
          categories={["Packet loss"]} colors={["#ef4444"]} unit="%" onRangeSelect={applyZoom} markers={markers} connectNulls={!!variant} />
        <PingChart title="Jitter (ms)" loading={loading} data={chartData} bucketMs={bucketMs}
          categories={["Jitter"]} colors={["#8b5cf6"]} unit="ms" onRangeSelect={applyZoom} markers={markers} connectNulls={!!variant} />
        <PingChart title="Per-hop latency (ms) — 6 hops that move most" loading={loading} data={hopData} bucketMs={bucketMs}
          categories={hopKeys} colors={HOP_COLORS.slice(0, hopKeys.length)} unit="ms" onRangeSelect={applyZoom} markers={markers} connectNulls={!!variant} />
      </div>

      {/* Path variants in range (plan §1.3 #4) */}
      <div className="bg-card border rounded-lg p-4 mb-4">
        <div className="flex flex-wrap items-center gap-2 mb-3">
          <h3 className="text-sm font-semibold">Path variants in range</h3>
          <span className="text-[11px] text-muted-foreground">
            click a row to see only that variant (range jumps to when it was active) · one row per raw path_hash ·
            a different target IP (DNS rotation) or a silent hop also makes a new hash
          </span>
        </div>
        <div className="rounded-md border border-border overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="bg-muted/40 text-muted-foreground">
              <tr>
                <th className="text-left px-3 py-2 font-medium">path_hash</th>
                <th className="text-left px-3 py-2 font-medium">AS path</th>
                <th className="text-left px-3 py-2 font-medium">Uplink</th>
                <th className="text-left px-3 py-2 font-medium">Path</th>
                <th className="text-right px-3 py-2 font-medium">Hops</th>
                <th className="text-right px-3 py-2 font-medium">Avg</th>
                <th className="text-right px-3 py-2 font-medium">Loss</th>
                <th className="text-right px-3 py-2 font-medium">First seen</th>
                <th className="text-right px-3 py-2 font-medium">Last seen</th>
                <th className="text-right px-3 py-2 font-medium">Runs</th>
                <th className="text-right px-3 py-2 font-medium">Share</th>
              </tr>
            </thead>
            <tbody>
              {(d?.variants ?? []).map((v) => (
                <tr key={v.path_hash} onClick={() => selectVariant(v)}
                  title={variant === v.path_hash ? "Click again to show all paths" : "Show only this path variant"}
                  className={cn("border-t border-border cursor-pointer hover:bg-muted/30",
                    variant === v.path_hash && "bg-primary/10 ring-1 ring-inset ring-primary/40")}>
                  <td className="px-3 py-1.5 whitespace-nowrap">
                    <span className="inline-block w-2 h-2 rounded-full mr-1.5 align-middle" style={{ backgroundColor: variantColor(v.path_hash) }} />
                    <span className="font-mono">{v.path_hash}</span>
                    {v.path_hash === series.latest?.path_hash ? <span className="ml-1.5 text-[10px] text-muted-foreground">current</span> : null}
                    {variant === v.path_hash ? <span className="ml-1.5 text-[10px] text-primary font-medium">● focused</span> : null}
                    {v.same_route && v.path_hash !== series.latest?.path_hash ? (
                      <span className="ml-1.5 text-[10px] text-muted-foreground" title="The tracker treats this as the current route: it differs only by ECMP or the target IP (DNS rotation)">
                        ≈ same route
                      </span>
                    ) : null}
                  </td>
                  <td className="px-3 py-1.5 font-mono text-muted-foreground">{v.as_path ?? "—"}</td>
                  <td className="px-3 py-1.5">{v.isp ?? "—"}</td>
                  <td className="px-3 py-1.5 font-mono text-[10.5px] text-muted-foreground truncate max-w-[360px]" title={v.path ?? ""}>{v.path ?? "—"}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{v.hop_count ?? "—"}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(v.avg_ms)}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{fmtPct(v.loss_pct)}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{formatDateTime(v.first_seen_ms, { timeZone: "Asia/Jakarta" })}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{formatDateTime(v.last_seen_ms, { timeZone: "Asia/Jakarta" })}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{v.runs}</td>
                  <td className="px-3 py-1.5 text-right tabular-nums">{v.share_pct.toFixed(1)}%</td>
                </tr>
              ))}
              {d && d.variants.length === 0 ? (
                <tr><td colSpan={11} className="px-3 py-6 text-center text-muted-foreground">No runs in this range.</td></tr>
              ) : null}
            </tbody>
          </table>
        </div>
      </div>

      <ChangeLog seriesId={series.id} refreshMs={refreshMs} />

      <RunHistory seriesId={series.id} gteMs={gteMs} lteMs={lteMs} variantColor={variantColor} events={d?.events ?? []}
        pathHash={variant} />

      <p className="text-xs text-muted-foreground border-t border-border pt-3 mt-4">
        Status comes from the end-to-end result only: Unreachable = the latest run did not reach the target; Degraded =
        average loss &gt; 10% or latency &gt; 100 ms over the last 5 runs. Loss on a middle hop with a clean target is that
        router rate-limiting replies and is information only. The break point is named from the collector&apos;s hop.net tag.
        Failover = the last 5 runs left through another ISP than targets.json expects.
      </p>

      <TimeRangePicker isOpen={showPicker} onApply={applyCustom} onCancel={() => setShowPicker(false)}
        initialGteMs={gteMs} initialLteMs={lteMs} />
    </div>
  );
}

function Kpi({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-2xl font-semibold tabular-nums mt-1">{value}</div>
      {hint ? <div className="text-[11px] text-muted-foreground mt-0.5">{hint}</div> : null}
    </div>
  );
}

// Focused path variant: what it is and when it was active, with the way back to all paths.
function VariantBanner({ hash, meta, color, onClear }: {
  hash: string;
  meta: MtrVariant | undefined;
  color: string;
  onClear: () => void;
}) {
  return (
    <div className="rounded-lg border border-primary/40 bg-primary/5 px-3 py-2 mb-4 text-xs">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-semibold">
          <span className="inline-block w-2 h-2 rounded-full mr-1.5 align-middle" style={{ backgroundColor: color }} />
          Path variant <span className="font-mono">{hash}</span>
        </span>
        {meta ? (
          <>
            <span className="text-muted-foreground">AS path <span className="font-mono text-foreground">{meta.as_path ?? "—"}</span></span>
            <span className="text-muted-foreground">uplink <b className="text-foreground font-medium">{meta.isp ?? "—"}</b></span>
            <span className="text-muted-foreground">{meta.hop_count ?? "—"} hops</span>
            <span className="text-muted-foreground">
              active {formatDateTime(meta.first_seen_ms, { timeZone: "Asia/Jakarta" })} → {formatDateTime(meta.last_seen_ms, { timeZone: "Asia/Jakarta" })} WIB
            </span>
            <span className="text-muted-foreground">{meta.runs} runs · avg {fmtMs(meta.avg_ms)} · loss {fmtPct(meta.loss_pct)}</span>
          </>
        ) : (
          <span className="text-muted-foreground">not seen in this range — widen it or go back to all paths</span>
        )}
        <button onClick={onClear} className="ml-auto px-2.5 py-1 rounded-md border border-border bg-background hover:bg-muted/50">
          ← All paths
        </button>
      </div>
      {meta?.path ? <div className="font-mono text-[10.5px] text-muted-foreground mt-1 break-all">{meta.path}</div> : null}
      <div className="text-[11px] text-muted-foreground mt-1">
        Tiles, charts, path map and run history show only runs of this variant. Chart lines join its runs across
        minutes when another variant was in use; the run history lists the exact times.
      </div>
    </div>
  );
}
