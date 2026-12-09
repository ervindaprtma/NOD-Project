"use client";

import { useState, useRef, useEffect, useMemo } from "react";
import useSWR from "swr";
import * as d3Sankey from "d3-sankey";
import { swrFetcherLong, getAccessToken } from "@/lib/api";
import { cn } from "@/lib/utils";
import {
  TIME_PRESETS,
  REFRESH_INTERVALS,
  DEFAULT_REFRESH_MS,
  formatBytes,
  getDefaultTimeRange,
  TAB_TRIGGER_CLASS,
  formatBucketLabelWIB,
  formatDateTime,
} from "@/lib/constants";
import type {
  TrafficFlowSummary,
  TrafficFlowChartData,
  TrafficFlowTableData,
  TrafficFlowTableRecord,
  SankeyResponse, SankeyNodeExt, SankeyLinkExt,
  ResponseMeta,
} from "@/types";
import { DegradedBanner } from "@/components/panels/DegradedBanner";
import TimeRangePicker, {
  type CustomTimeRange,
} from "@/components/panels/TimeRangePicker";
import { TagFilterField, splitChips, withChip } from "@/components/TagFilterField";
import { useFilterContextMenu, ipTargets, type FilterTarget } from "@/components/FilterContextMenu";
import {
  ByteViewToggle, BYTE_VIEW_SUFFIX, metricQS, pickBytes, pickRowBytes, topRowsByView, type ByteView,
} from "@/components/panels/ByteViewToggle";

import { AreaChart } from "@/components/charts/AreaChart";
import { ChartHeader } from "@/components/charts/ChartHeader";
import { useSvgDragSelect, useElementWidth } from "@/lib/chartZoom";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@radix-ui/react-tabs";

// ── Constants ────────────────────────────────────────────────────

const SITES = ["Site_FGT-DC", "Site_FGT-DRC", "Site_FGT_Office"];
const SITE_LABELS: Record<string, string> = {
  "Site_FGT-DC": "DC",
  "Site_FGT-DRC": "DRC",
  "Site_FGT_Office": "Office",
};

// ── Filter types ──────────────────────────────────────────────────

interface FilterState {
  application: string[];
  category: string[];
  client_ip: string[];
  server_ip: string[];
  protocol: string[];
  dst_port: string[];
  dst_as_org: string[];
  ingress_interface: string[];
  egress_interface: string[];
  risk: string[];
  vendor: string[];
  tech: string[];
  dst_country: string[];
}

const defaultFilters: FilterState = {
  application: [],
  category: [],
  client_ip: [],
  server_ip: [],
  protocol: [],
  dst_port: [],
  dst_as_org: [],
  ingress_interface: [],
  egress_interface: [],
  risk: [],
  vendor: [],
  tech: [],
  dst_country: [],
};

// Filter panel labels — also the right-click menu's "Filter <label>" text.
const FILTER_LABELS: Record<keyof FilterState, string> = {
  application: "Application",
  category: "Category",
  client_ip: "Client IP",
  server_ip: "Server IP",
  protocol: "Protocol",
  dst_port: "Dst Port",
  dst_as_org: "Destination AS",
  ingress_interface: "Ingress Interface",
  egress_interface: "Egress Interface",
  risk: "Risk",
  vendor: "Vendor",
  tech: "Technology",
  dst_country: "Destination Country",
};

/** Right-click target for one filter field. */
function ft(field: keyof FilterState, value: string): FilterTarget[] {
  return [{ field, label: FILTER_LABELS[field], value }];
}

function countActiveFilters(f: FilterState): number {
  let n = 0;
  if (f.application.length > 0) n++;
  if (f.category.length > 0) n++;
  if (f.client_ip.length > 0) n++;
  if (f.server_ip.length > 0) n++;
  if (f.protocol.length > 0) n++;
  if (f.dst_port.length > 0) n++;
  if (f.dst_as_org.length > 0) n++;
  if (f.ingress_interface.length > 0) n++;
  if (f.egress_interface.length > 0) n++;
  if (f.risk.length > 0) n++;
  if (f.vendor.length > 0) n++;
  if (f.tech.length > 0) n++;
  if (f.dst_country.length > 0) n++;
  return n;
}

// ── Main Page Component ──────────────────────────────────────────

export default function TrafficPage() {
  const defaultRange = getDefaultTimeRange();
  const [gteMs, setGteMs] = useState(defaultRange.gte_ms);
  const [lteMs, setLteMs] = useState(defaultRange.lte_ms);
  const [selectedPreset, setSelectedPreset] = useState("15m");
  const [activePresetSeconds, setActivePresetSeconds] = useState(
    TIME_PRESETS[0].seconds
  );
  const [siteName, setSiteName] = useState("Site_FGT-DC");
  // Pre-select the site when navigated from Overview with ?site=… (client-only; a useState
  // initializer reading the URL would hydration-mismatch the SSR default).
  useEffect(() => {
    const s = new URLSearchParams(window.location.search).get("site");
    if (s && SITES.includes(s)) setSiteName(s);
  }, []);
  const [refreshInterval, setRefreshInterval] = useState(DEFAULT_REFRESH_MS);
  const [showCustomPicker, setShowCustomPicker] = useState(false);
  const [customRangeLabel, setCustomRangeLabel] = useState<string | null>(null);
  const prevIntervalRef = useRef(DEFAULT_REFRESH_MS);

  // Filter state
  const [filters, setFilters] = useState<FilterState>(defaultFilters);
  const [draftFilters, setDraftFilters] = useState<FilterState>(defaultFilters);
  const [showFilters, setShowFilters] = useState(false);
  const [byteView, setByteView] = useState<ByteView>("total");

  const token = typeof window !== "undefined" ? getAccessToken() : null;

  const [currentGteMs, setCurrentGteMs] = useState(defaultRange.gte_ms);
  const [currentLteMs, setCurrentLteMs] = useState(defaultRange.lte_ms);
  const [isZoomed, setIsZoomed] = useState(false);
  const preZoomRef = useRef<{ gteMs: number; lteMs: number; activePresetSeconds: number; selectedPreset: string; customRangeLabel: string | null; refreshInterval: number } | null>(null);

  // Dynamic bucket: keep ~30 bars on chart regardless of time range
  const bucketSeconds = useMemo(() => {
    const rangeMs = currentLteMs - currentGteMs;
    const rangeSec = Math.max(60, Math.floor(rangeMs / 1000));
    return Math.max(60, Math.ceil(rangeSec / 30));
  }, [currentGteMs, currentLteMs]);

  useEffect(() => {
    if (activePresetSeconds <= 0) {
      setCurrentGteMs(gteMs);
      setCurrentLteMs(lteMs);
      return;
    }
    const tick = () => {
      const now = Date.now();
      setCurrentGteMs(now - activePresetSeconds * 1000);
      setCurrentLteMs(now);
    };
    tick();
    const id = setInterval(
      tick,
      refreshInterval > 0 ? refreshInterval : 60_000
    );
    return () => clearInterval(id);
  }, [activePresetSeconds, refreshInterval, gteMs, lteMs]);

  // ── Build filter query string ──
  const filterQS = useMemo(() => {
    const parts: string[] = [];
    // Split each field's chips into include / exclude (leading "-") → <param> / <param>_not.
    const push = (param: string, vals: string[]) => {
      const { include, exclude } = splitChips(vals);
      if (include.length) parts.push(`${param}=${encodeURIComponent(include.join(","))}`);
      if (exclude.length) parts.push(`${param}_not=${encodeURIComponent(exclude.join(","))}`);
    };
    push("app_filter", filters.application);
    push("category_filter", filters.category);
    push("client_ip", filters.client_ip);
    push("server_ip", filters.server_ip);
    push("protocol", filters.protocol);
    push("dst_port", filters.dst_port);
    push("dst_as_org", filters.dst_as_org);
    push("ingress_interface", filters.ingress_interface);
    push("egress_interface", filters.egress_interface);
    push("risk_filter", filters.risk);
    push("vendor_filter", filters.vendor);
    push("tech_filter", filters.tech);
    push("dst_country", filters.dst_country);
    return parts.length > 0 ? "&" + parts.join("&") : "";
  }, [filters]);

  // ── SWR keys ──
  const summaryKey = token
    ? `/api/v1/traffic-flow/summary?site_name=${siteName}&gte_ms=${currentGteMs}&lte_ms=${currentLteMs}${filterQS}${metricQS(byteView)}`
    : null;
  const chartKey = token
    ? `/api/v1/traffic-flow/chart?site_name=${siteName}&gte_ms=${currentGteMs}&lte_ms=${currentLteMs}&bucket_seconds=${bucketSeconds}${filterQS}${metricQS(byteView)}`
    : null;
  const tableKey = token
    ? `/api/v1/traffic-flow/table?site_name=${siteName}&gte_ms=${currentGteMs}&lte_ms=${currentLteMs}${filterQS}`
    : null;

  const sankeyUploadKey = token
    ? `/api/v1/traffic-flow/sankey?site_name=${siteName}&gte_ms=${currentGteMs}&lte_ms=${currentLteMs}&direction=upload${filterQS}`
    : null;
  const sankeyDownloadKey = token
    ? `/api/v1/traffic-flow/sankey?site_name=${siteName}&gte_ms=${currentGteMs}&lte_ms=${currentLteMs}&direction=download${filterQS}`
    : null;

  const {
    data: summaryEnv,
    error: summaryError,
    isLoading: summaryLoading,
  } = useSWR<{ success: boolean; data: TrafficFlowSummary; meta: ResponseMeta | null }>(
    summaryKey, swrFetcherLong, { refreshInterval: 0 }
  );

  const {
    data: chartEnv,
    error: chartError,
    isLoading: chartLoading,
  } = useSWR<{ success: boolean; data: TrafficFlowChartData; meta: ResponseMeta | null }>(
    chartKey, swrFetcherLong, { refreshInterval: 0 }
  );

  const {
    data: tableEnv,
    error: tableError,
    isLoading: tableLoading,
  } = useSWR<{ success: boolean; data: TrafficFlowTableData; meta: ResponseMeta | null }>(
    tableKey, swrFetcherLong, { refreshInterval: 0 }
  );

  const {
    data: sankeyUploadEnv,
    error: sankeyUploadError,
    isLoading: sankeyUploadLoading,
  } = useSWR<{ success: boolean; data: SankeyResponse; meta: ResponseMeta | null }>(
    sankeyUploadKey, swrFetcherLong, { refreshInterval: 0 }
  );

  const {
    data: sankeyDownloadEnv,
    error: sankeyDownloadError,
    isLoading: sankeyDownloadLoading,
  } = useSWR<{ success: boolean; data: SankeyResponse; meta: ResponseMeta | null }>(
    sankeyDownloadKey, swrFetcherLong, { refreshInterval: 0 }
  );

  const summary: TrafficFlowSummary | undefined = summaryEnv?.data;
  const chart: TrafficFlowChartData | undefined = chartEnv?.data;
  const table: TrafficFlowTableData | undefined = tableEnv?.data;
  const queryTook = summaryEnv?.meta?.query_took_ms;
  const sankeyUploadData: SankeyResponse | undefined = sankeyUploadEnv?.data;
  const sankeyDownloadData: SankeyResponse | undefined = sankeyDownloadEnv?.data;
  const hasError = summaryError || chartError || tableError;

  // ── Tab state ──
  const [activeTab, setActiveTab] = useState<"overview" | "sankey">("overview");

  // ── Derived data for charts ──
  const throughputTimeline = useMemo(() => {
    if (!chart?.chart_data) return [];
    const divSec = chart.bucket_seconds || bucketSeconds;
    let prevMs: number | null = null;
    return chart.chart_data.map((row: Record<string, any>) => {
      let totalBytes = 0;
      for (const app of chart.app_names || []) {
        totalBytes += Number(row[app]) || 0;
      }
      const ms = row.timestampMs || (row.timestamp ? new Date(row.timestamp).getTime() : 0);
      const mbps = parseFloat(((totalBytes * 8) / divSec / 1_000_000).toFixed(2));
      const label = ms ? formatBucketLabelWIB(ms, prevMs) : row.timestamp;
      prevMs = ms || prevMs;
      return { timestamp: label, mbps, tsMs: ms };
    });
  }, [chart, bucketSeconds]);

  const stackedBarData = useMemo(() => {
    if (!chart?.chart_data || !chart?.app_names) return { data: [], appNames: [] };
    const appNames = chart.app_names.filter(a => a !== "app-0").slice(0, 50);
    const divSec = chart.bucket_seconds || bucketSeconds;
    let prevMs: number | null = null;
    const data = chart.chart_data.map((row: Record<string, any>) => {
      const ms = row.timestampMs || (row.timestamp ? new Date(row.timestamp).getTime() : 0);
      const entry: Record<string, any> = {
        timestamp: ms ? formatBucketLabelWIB(ms, prevMs) : row.timestamp,
        tsMs: ms,
      };
      prevMs = ms || prevMs;
      for (const app of appNames) {
        const bytes = Number(row[app]) || 0;
        entry[app] = parseFloat(((bytes * 8) / divSec / 1_000_000).toFixed(2));
      }
      return entry;
    });
    return { data, appNames };
  }, [chart, bucketSeconds]);

  // ── Time handlers ──
  function handlePreset(seconds: number, label: string) {
    const now = Date.now();
    setGteMs(now - seconds * 1000);
    setLteMs(now);
    setActivePresetSeconds(seconds);
    setSelectedPreset(label);
    setCustomRangeLabel(null);
    setShowCustomPicker(false);
    setRefreshInterval((prev) =>
      prev === 0 ? prevIntervalRef.current : prev
    );
  }

  function handleCustomApply(range: CustomTimeRange) {
    setGteMs(range.gte_ms);
    setLteMs(range.lte_ms);
    setActivePresetSeconds(0);
    setSelectedPreset("custom");
    prevIntervalRef.current = refreshInterval > 0 ? refreshInterval : DEFAULT_REFRESH_MS;
    setRefreshInterval(0);
    setShowCustomPicker(false);
    const from = new Date(range.gte_ms);
    const to = new Date(range.lte_ms);
    setCustomRangeLabel(
      `${formatDateTime(from, { timeZone: "Asia/Jakarta" })} — ${formatDateTime(to, { timeZone: "Asia/Jakarta" })}`
    );
  }

  // Drag-zoom: apply a brush-selected range, remembering the pre-zoom view so
  // "Reset zoom" can restore it. Reuses handleCustomApply (custom mode + no auto-refresh).
  function applyBrushRange(g: number, l: number) {
    if (!isZoomed) {
      preZoomRef.current = { gteMs, lteMs, activePresetSeconds, selectedPreset, customRangeLabel, refreshInterval };
      setIsZoomed(true);
    }
    handleCustomApply({ gte_ms: g, lte_ms: l });
  }

  function resetZoom() {
    const s = preZoomRef.current;
    setIsZoomed(false);
    if (!s) return;
    setActivePresetSeconds(s.activePresetSeconds);
    setSelectedPreset(s.selectedPreset);
    setCustomRangeLabel(s.customRangeLabel);
    setRefreshInterval(s.refreshInterval);
    setGteMs(s.gteMs);
    setLteMs(s.lteMs);
  }

  function applyFilters() {
    setFilters({ ...draftFilters });
  }

  function resetFilters() {
    setDraftFilters(defaultFilters);
    setFilters(defaultFilters);
  }

  // Right-click a listed value → applied at once and mirrored into the panel draft.
  function addFilter(field: string, value: string, exclude: boolean) {
    const k = field as keyof FilterState;
    setFilters((f) => ({ ...f, [k]: withChip(f[k], value, exclude) }));
    setDraftFilters((f) => ({ ...f, [k]: withChip(f[k], value, exclude) }));
  }
  const filterMenu = useFilterContextMenu(addFilter);
  const bv = (x: Parameters<typeof pickBytes>[0]) => pickBytes(x, byteView);

  const activeFilterCount = countActiveFilters(filters);

  // ── Render ──
  return (
    <div className="space-y-6">
      {/* ═══ HEADER ═══ */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <h1 className="text-2xl font-bold tracking-tight text-foreground">
          Traffic Internet
        </h1>
        <div className="flex items-center gap-3 flex-wrap">
          {/* Site selector */}
          <select
            value={siteName}
            onChange={(e) => setSiteName(e.target.value)}
            className="px-3 py-1.5 rounded-md border border-border/60 dark:border-border/40 bg-background text-sm shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 focus:outline-none focus:ring-2 focus:ring-primary/20 focus:border-primary/30 transition-shadow"
          >
            {SITES.map((s) => (
              <option key={s} value={s}>
                {SITE_LABELS[s] || s}
              </option>
            ))}
          </select>

          {/* Time presets */}
          <div className="flex gap-1 bg-muted rounded-md p-1">
            {TIME_PRESETS.map((p) => (
              <button
                key={p.label}
                onClick={() => handlePreset(p.seconds, p.label)}
                className={cn(
                  "px-2.5 py-1 text-xs rounded-sm transition-colors",
                  selectedPreset === p.label
                    ? "bg-background text-foreground shadow ring-1 ring-black/5 dark:ring-white/20"
                    : "text-muted-foreground hover:text-foreground hover:bg-background/50 dark:hover:bg-background/20"
                )}
              >
                {p.label}
              </button>
            ))}
            <button
              onClick={() => setShowCustomPicker(true)}
              className={cn(
                "px-2.5 py-1 text-xs rounded-sm transition-colors",
                selectedPreset === "custom"
                  ? "bg-background text-foreground shadow ring-1 ring-black/5 dark:ring-white/20"
                  : "text-muted-foreground hover:text-foreground hover:bg-background/50 dark:hover:bg-background/20"
              )}
              title={customRangeLabel || "Select custom date/time range"}
            >
              {selectedPreset === "custom" && customRangeLabel
                ? customRangeLabel.length > 24
                  ? customRangeLabel.slice(0, 22) + "…"
                  : customRangeLabel
                : "Custom"}
            </button>
          </div>

          {/* Refresh selector */}
          <select
            value={refreshInterval}
            onChange={(e) => setRefreshInterval(Number(e.target.value))}
            className="h-7 px-2 text-xs border border-border/60 dark:border-border/40 rounded-md bg-card text-muted-foreground cursor-pointer shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20"
          >
            {REFRESH_INTERVALS.map((ri) => (
              <option key={ri.value} value={ri.value}>
                {ri.label === "Off" ? "⏸ Off" : `↻ ${ri.label}`}
              </option>
            ))}
          </select>

          {queryTook != null && (
            <span className="text-xs text-muted-foreground">{queryTook}ms</span>
          )}
        </div>
      </div>

      {/* Error banner */}
      {hasError && (
        <div className="p-4 rounded-lg bg-destructive/10 text-destructive text-sm">
          Failed to load traffic data.{" "}
          <button onClick={() => window.location.reload()} className="underline">Retry</button>
        </div>
      )}

      {/* ═══ FILTER BAR ═══ */}
      <div className="border border-border/60 dark:border-border/40 rounded-lg bg-card shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20">
        <button
          onClick={() => setShowFilters(!showFilters)}
          className="w-full flex items-center justify-between px-4 py-2.5 text-sm font-medium hover:bg-muted/30 transition-colors rounded-t-lg"
        >
          <span>
            🔍 Filters
            {activeFilterCount > 0 && (
              <span className="ml-2 px-1.5 py-0.5 text-xs bg-primary text-primary-foreground rounded-full">
                {activeFilterCount} active
              </span>
            )}
          </span>
          <span className={cn("text-xs text-muted-foreground transition-transform", showFilters && "rotate-180")}>
            ▼
          </span>
        </button>
        {showFilters && (
          <div className="px-4 pb-4 pt-1 border-t border-muted/40">
            <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
              <TagFilterField label="Application" values={draftFilters.application}
                onChange={(v) => setDraftFilters({ ...draftFilters, application: v })} />
              <TagFilterField label="Category" values={draftFilters.category}
                onChange={(v) => setDraftFilters({ ...draftFilters, category: v })} />
              <TagFilterField label="Client IP" values={draftFilters.client_ip}
                onChange={(v) => setDraftFilters({ ...draftFilters, client_ip: v })} mono />
              <TagFilterField label="Server IP" values={draftFilters.server_ip}
                onChange={(v) => setDraftFilters({ ...draftFilters, server_ip: v })} mono />
              <TagFilterField label="Protocol" values={draftFilters.protocol}
                onChange={(v) => setDraftFilters({ ...draftFilters, protocol: v })} />
              <TagFilterField label="Dst Port" values={draftFilters.dst_port}
                onChange={(v) => setDraftFilters({ ...draftFilters, dst_port: v })} />
              <TagFilterField label="Destination AS" values={draftFilters.dst_as_org}
                onChange={(v) => setDraftFilters({ ...draftFilters, dst_as_org: v })} />
              <TagFilterField label="Ingress Interface" values={draftFilters.ingress_interface}
                onChange={(v) => setDraftFilters({ ...draftFilters, ingress_interface: v })} mono />
              <TagFilterField label="Egress Interface" values={draftFilters.egress_interface}
                onChange={(v) => setDraftFilters({ ...draftFilters, egress_interface: v })} mono />
              <TagFilterField label="Risk" values={draftFilters.risk}
                onChange={(v) => setDraftFilters({ ...draftFilters, risk: v })} />
              <TagFilterField label="Vendor" values={draftFilters.vendor}
                onChange={(v) => setDraftFilters({ ...draftFilters, vendor: v })} />
              <TagFilterField label="Technology" values={draftFilters.tech}
                onChange={(v) => setDraftFilters({ ...draftFilters, tech: v })} />
              <TagFilterField label={FILTER_LABELS.dst_country} values={draftFilters.dst_country}
                onChange={(v) => setDraftFilters({ ...draftFilters, dst_country: v })} />
            </div>
            <div className="flex items-center gap-2 mt-3">
              <button onClick={applyFilters}
                className="px-4 py-1.5 text-xs font-medium bg-primary text-primary-foreground rounded-md hover:bg-primary/90 transition-colors">
                Apply
              </button>
              <button onClick={resetFilters}
                className="px-4 py-1.5 text-xs font-medium border rounded-md hover:bg-muted transition-colors">
                Reset
              </button>
            </div>
          </div>
        )}
      </div>

      {/* ── Tab Navigation ── */}
      <div className="mb-4">
        <DegradedBanner metas={[summaryEnv?.meta, chartEnv?.meta, tableEnv?.meta, sankeyUploadEnv?.meta, sankeyDownloadEnv?.meta]} />
      </div>

      <Tabs defaultValue={activeTab === "overview" ? "overview" : "sankey"} onValueChange={(v) => setActiveTab(v as "overview" | "sankey")}>
        <TabsList className="mb-6 p-1 gap-1 bg-muted/40 dark:bg-muted/30 rounded-lg inline-flex">
          <TabsTrigger value="overview" className={TAB_TRIGGER_CLASS}>Overview</TabsTrigger>
          <TabsTrigger value="sankey" className={TAB_TRIGGER_CLASS}>Sankey Diagram</TabsTrigger>
        </TabsList>
        {/* ═══ OVERVIEW TAB ═══ */}
        <TabsContent value="overview">
            <div className="flex justify-end mb-4">
              <ByteViewToggle value={byteView} onChange={setByteView} />
            </div>
            {!summaryLoading && !chartLoading && !tableLoading && !hasError && !summary && !chart && !table && (
              <div className="p-4 rounded-lg bg-amber-50 dark:bg-amber-950/20 border border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-300 text-sm">
                No traffic flow data returned for {SITE_LABELS[siteName] || siteName}.
                The device may be unreachable or has not reported metrics yet.
              </div>
            )}

            {/* ═══ ROW 1 — 2 Wide Cards ═══ */}
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 mb-6">
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Applications"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_apps || []).filter(a => a.app_name !== "app-0").slice(0, 10).map(a => ({ name: a.app_name, value: bv(a), targets: ft("application", a.app_name) }))}
                color="blue" wide
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Categories"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.app_categories || []).filter(c => c.category_name !== "app-0").slice(0, 10).map(c => ({ name: c.category_name, value: bv(c), targets: ft("category", c.category_name) }))}
                color="emerald" wide
              />
            </div>

            {/* ═══ ROW 2 — 4 Medium Cards ═══ */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Dest AS Orgs"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_dst_as_org || []).slice(0, 10).map(o => ({ name: o.org_name, value: bv(o), targets: ft("dst_as_org", o.org_name) }))}
                color="amber"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Dest Countries"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_dst_as_country || []).slice(0, 10).map(c => ({ name: `${flagEmoji(c.flag_code)} ${c.country}`, value: bv(c), targets: ft("dst_country", c.country) }))}
                color="indigo"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Client IPs"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_clients || []).slice(0, 10).map(c => ({ name: c.ip, value: bv(c), mono: true, targets: ipTargets(c.ip, "client_ip") }))}
                color="violet"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Server IPs"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_servers || []).slice(0, 10).map(s => ({ name: s.ip + (s.hostname ? ` (${s.hostname})` : ""), value: bv(s), mono: true, targets: ipTargets(s.ip, "server_ip") }))}
                color="pink"
              />
            </div>

            {/* ═══ ROW 3 — AppID Enrichment (Risk / Vendor / Tech) ═══ */}
            {/* Full-row trio: 3 equal fluid (1fr) columns, always 3-across (desktop→phone).
                Cards dynamically divide the whole row (~1/3 each); grid align-items:stretch
                keeps them equal height. Bars are max-normalised + clamped in RankedCard, so
                the Risk (severity-sorted) bars stay inside the card. */}
            <div className="grid grid-cols-3 gap-4 mb-6">
              <RankedCard
                onFilter={filterMenu.open}
                title="Application Risk"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_risk || []).map(r => ({ name: r.risk, value: bv(r), targets: ft("risk", r.risk) }))}
                color="rose"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Vendors"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_vendor || []).slice(0, 10).map(v => ({ name: v.vendor, value: bv(v), targets: ft("vendor", v.vendor) }))}
                color="sky"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Top Technologies"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.top_tech || []).slice(0, 10).map(t => ({ name: t.tech, value: bv(t), targets: ft("tech", t.tech) }))}
                color="teal"
              />
            </div>

            {/* ═══ ROW 4 — Ingress + Egress ═══ */}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 mb-6">
              <RankedCard
                onFilter={filterMenu.open}
                title="Ingress Interfaces"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.ingress_breakdown || []).slice(0, 10).map(e => ({ name: e.interface, value: bv(e), mono: true, targets: ft("ingress_interface", e.interface) }))}
                color="emerald"
              />
              <RankedCard
                onFilter={filterMenu.open}
                title="Egress Interfaces"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.egress_breakdown || []).slice(0, 10).map(e => ({ name: e.interface, value: bv(e), mono: true, targets: ft("egress_interface", e.interface) }))}
                color="orange"
              />
            </div>

            {/* ═══ ROW 5 — Protocol ═══ */}
            <div className="mb-6">
              <RankedCard
                onFilter={filterMenu.open}
                title="Protocol Distribution"
                loading={summaryLoading}
                error={!!summaryError}
                items={(summary?.protocol_dist || []).map(p => ({ name: p.protocol, value: bv(p), targets: ft("protocol", p.protocol) }))}
                color="cyan" wide
              />
            </div>

            {/* ═══ ROW 5 — Throughput Charts ═══ */}
            <div className="space-y-4 mb-6">
              <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6">
                <ChartHeader title={`Total Throughput Over Time (${BYTE_VIEW_SUFFIX[byteView]})`} isZoomed={isZoomed} onReset={resetZoom} />
                {chartLoading ? (
                  <SkeletonChart />
                ) : chartError ? (
                  <ErrorText />
                ) : throughputTimeline.length > 0 ? (
                  <AreaChart
                    data={throughputTimeline}
                    categories={["mbps"]}
                    index="timestamp"
                    valueFormatter={(v: number) => v >= 100 ? `${v.toFixed(0)} Mbps` : v >= 1 ? `${v.toFixed(2)} Mbps` : `${v.toFixed(2)} Mbps`}
                    colors={["#3b82f6"]}
                    showLegend={false}
                    showGridLines={true}
                    showXAxis={true}
                    showYAxis={true}
                    className="h-72 [&_text]:fill-gray-500 dark:[&_text]:fill-gray-400"
                    onRangeSelect={applyBrushRange}
                    bucketMs={(chart?.bucket_seconds || bucketSeconds) * 1000}
                  />
                ) : (
                  <EmptyState message="No throughput timeline data" />
                )}
              </div>
              <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6">
                <ChartHeader title={`App Throughput (Mbps, ${BYTE_VIEW_SUFFIX[byteView]})`} isZoomed={isZoomed} onReset={resetZoom} />
                {chartLoading ? (
                  <SkeletonChart />
                ) : chartError ? (
                  <ErrorText />
                ) : stackedBarData.data.length > 0 ? (
                  <StackedBarChart
                    data={stackedBarData.data}
                    appNames={stackedBarData.appNames}
                    onRangeSelect={applyBrushRange}
                    bucketMs={(chart?.bucket_seconds || bucketSeconds) * 1000}
                  />
                ) : (
                  <EmptyState message="No application throughput data" />
                )}
              </div>
            </div>

            {/* ═══ ROW 6 — Flow Records Table ═══ */}
            <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6">
              <h2 className="text-lg font-semibold mb-3">Flow Records</h2>
              {tableLoading ? (
                <div className="space-y-2">
                  {[1, 2, 3, 4, 5].map((i) => (
                    <div key={i} className="h-8 bg-muted rounded animate-pulse" />
                  ))}
                </div>
              ) : tableError ? (
                <ErrorText />
              ) : table?.records && table.records.length > 0 ? (
                <FlowRecordsTable records={topRowsByView(table.records.filter(r => r.app_name !== "app-0"), byteView, 25)} view={byteView} onFilter={filterMenu.open} />
              ) : (
                <EmptyState message="No flow records found" />
              )}
            </div>
        </TabsContent>
        {/* ═══ SANKEY TAB — side-by-side ═══ */}
        <TabsContent value="sankey">
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              <div>
                <h3 className="text-base font-semibold text-foreground mb-2">Upload</h3>
                <SankeyView
                  data={sankeyUploadData}
                  loading={sankeyUploadLoading}
                  error={!!sankeyUploadError}
                />
              </div>
              <div>
                <h3 className="text-base font-semibold text-foreground mb-2">Download</h3>
                <SankeyView
                  data={sankeyDownloadData}
                  loading={sankeyDownloadLoading}
                  error={!!sankeyDownloadError}
                />
              </div>
            </div>
        </TabsContent>
      </Tabs>

      {filterMenu.menu}

      {/* Custom TimeRangePicker */}
      <TimeRangePicker
        isOpen={showCustomPicker}
        onApply={handleCustomApply}
        onCancel={() => setShowCustomPicker(false)}
        initialGteMs={gteMs}
        initialLteMs={lteMs}
      />
    </div>
  );
}

// ── Sankey View Component ───────────────────────────────────────

const LEVEL_COLORS: Record<number, string> = {
  0: "#3b82f6",
  1: "#22c55e",
  2: "#f97316",
  3: "#a855f7",
};

const LEVEL_LABELS: Record<number, string> = {
  0: "Zone",
  1: "App",
  2: "Egress",
  3: "AS Org",
};

function SankeyView({ data, loading, error }: {
  data: SankeyResponse | undefined;
  loading: boolean;
  error: boolean;
}) {
  const svgRef = useRef<SVGSVGElement>(null);

  useEffect(() => {
    if (!data || !svgRef.current) return;

    const rawNodes = data.nodes.filter((n) =>
      data.links.some(
        (l) => (l.source === n.id || l.target === n.id) && l.value > 0
      )
    );
    const rawLinks = data.links.filter((l) => l.value > 0);

    if (rawNodes.length === 0) return;

    const nodeById = new Map<number, number>();
    rawNodes.forEach((n, i) => { nodeById.set(n.id, i); });

    interface SankeyNodeExt {
      id: number; label: string; level: number;
      x0?: number; x1?: number; y0?: number; y1?: number;
      value?: number; index?: number; depth?: number; height?: number;
      sourceLinks?: any[]; targetLinks?: any[];
    }
    interface SankeyLinkExt {
      source: number; target: number; value: number;
      width?: number; y0?: number; y1?: number; index?: number;
    }

    const nodes: SankeyNodeExt[] = rawNodes.map((n) => ({ ...n }));
    const links: SankeyLinkExt[] = rawLinks.map((l) => ({
      source: nodeById.get(l.source) ?? 0,
      target: nodeById.get(l.target) ?? 0,
      value: l.value,
    }));

    const width = 800;
    const height = 400;

    const sankey = d3Sankey.sankey<any, SankeyNodeExt, SankeyLinkExt>()
      .nodeWidth(20)
      .nodePadding(16)
      .extent([[8, 8], [width - 8, height - 8]])
      .nodeSort((a: any, b: any) => {
        if (a.level !== b.level) return a.level - b.level;
        return (b.value ?? 0) - (a.value ?? 0);
      });

    const scaleMB = (v: number) => v / (1024 * 1024);
    const scaledLinks = links.map((l) => ({ ...l, value: Math.max(0.1, scaleMB(l.value)) }));
    const scaledNodes = nodes.map((n) => ({ ...n, value: Math.max(0.1, scaleMB(n.value ?? 0)) }));

    const graph = sankey({ nodes: scaledNodes, links: scaledLinks }) as {
      nodes: SankeyNodeExt[]; links: SankeyLinkExt[];
    };

    const svgEl = svgRef.current;
    svgEl.innerHTML = "";

    const NS = "http://www.w3.org/2000/svg";
    function ce(tag: string, attrs: Record<string, any> = {}): SVGElement {
      const el = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) {
        if (v != null) el.setAttribute(k, String(v));
      }
      return el;
    }

    const linkPath = d3Sankey.sankeyLinkHorizontal();
    for (const link of graph.links) {
      const srcNode = (link as SankeyLinkExt).source as unknown as SankeyNodeExt;
      const tgtNode = (link as SankeyLinkExt).target as unknown as SankeyNodeExt;
      if (!srcNode || !tgtNode) continue;

      const g = ce("g");
      const path = ce("path", {
        d: linkPath(link as any),
        fill: "none",
        stroke: LEVEL_COLORS[srcNode.level] || "#6b7280",
        "stroke-opacity": "0.4",
        "stroke-width": Math.max(1, (link as any).width ?? 1),
      });
      const title = ce("title");
      title.textContent = `${srcNode.label} → ${tgtNode.label}: ${(link.value).toFixed(1)} MB`;
      path.appendChild(title);
      g.appendChild(path);

      const linkWidth = (link as any).width ?? 0;
      if (linkWidth > 3 && link.value > 0.5) {
        const midX = ((srcNode.x1 ?? 0) + (tgtNode.x0 ?? 0)) / 2;
        const midY = ((link as any).y0 + (link as any).y1) / 2;
        const labelText = link.value >= 1000
          ? `${(link.value / 1000).toFixed(1)} GB`
          : `${link.value.toFixed(1)} MB`;
        const text = ce("text", {
          x: midX, y: midY, dy: "0.35em", "text-anchor": "middle",
          "font-size": linkWidth > 8 ? "10" : "8",
          fill: "currentColor", class: "fill-muted-foreground",
        });
        text.textContent = labelText;
        g.appendChild(text);
      }
      svgEl.appendChild(g);
    }

    for (const node of graph.nodes) {
      if (!node) continue;
      const g = ce("g");
      const nodeX0 = node.x0 ?? 0, nodeX1 = node.x1 ?? 0;
      const nodeY0 = node.y0 ?? 0, nodeY1 = node.y1 ?? 0;
      if (nodeX1 - nodeX0 <= 0 || nodeY1 - nodeY0 <= 0) continue;
      const rect = ce("rect", {
        x: nodeX0, y: nodeY0, width: nodeX1 - nodeX0, height: nodeY1 - nodeY0,
        fill: LEVEL_COLORS[node.level] || "#6b7280",
        stroke: LEVEL_COLORS[node.level] || "#6b7280", "stroke-width": "1",
      });
      const title = ce("title");
      title.textContent = `${node.label}\n${LEVEL_LABELS[node.level] || "L" + node.level}\n${(node.value ?? 0).toFixed(1)} MB`;
      rect.appendChild(title);
      g.appendChild(rect);

      const nodeMidX = (nodeX0 + nodeX1) / 2;
      const nodeMidY = (nodeY0 + nodeY1) / 2;
      const isLeft = nodeMidX < width / 2;
      const text = ce("text", {
        x: isLeft ? nodeX1 + 4 : nodeX0 - 4,
        y: nodeMidY, dy: "0.35em",
        "text-anchor": isLeft ? "start" : "end",
        "font-size": "10", fill: "currentColor", class: "fill-foreground",
      });
      text.textContent = (node.label || "").length > 24
        ? (node.label || "").slice(0, 22) + "\u2026" : node.label || "";
      g.appendChild(text);
      svgEl.appendChild(g);
    }
  }, [data]);

  if (loading) {
    return (
      <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6">
        <div className="h-[400px] bg-muted rounded animate-pulse flex items-center justify-center">
          <p className="text-sm text-muted-foreground">Loading sankey data...</p>
        </div>
      </div>
    );
  }

  if (error) {
    return <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6"><ErrorText /></div>;
  }

  if (!data || !data.nodes || data.nodes.length === 0) {
    return <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6"><EmptyState message="No sankey data available for this time range" /></div>;
  }

  return (
    <div className="bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6">
      <div className="overflow-x-auto">
        <svg ref={svgRef} viewBox="0 0 800 400" className="w-full" style={{ minWidth: 500 }} />
      </div>
    </div>
  );
}

// ── Shared Components ─────────────────────────────────────────────

function SkeletonBars({ count }: { count: number }) {
  return (
    <div className="space-y-2 animate-pulse">
      {Array.from({ length: count }).map((_, i) => (
        <div key={i} className="h-4 bg-muted rounded" style={{ width: `${100 - i * 15}%` }} />
      ))}
    </div>
  );
}

function SkeletonChart() {
  return <div className="h-48 bg-muted rounded animate-pulse" />;
}

function ErrorText() {
  return <p className="text-xs text-destructive text-center py-6">Failed to load</p>;
}

// ── Ranked Card (gradient bar list) ───────────────────────────────

const RANK_COLORS: Record<string, { bg: string; bar: string; text: string }> = {
  blue:    { bg: "bg-blue-50 dark:bg-blue-950/20", bar: "bg-blue-500", text: "text-blue-700 dark:text-blue-300" },
  emerald: { bg: "bg-emerald-50 dark:bg-emerald-950/20", bar: "bg-emerald-500", text: "text-emerald-700 dark:text-emerald-300" },
  amber:   { bg: "bg-amber-50 dark:bg-amber-950/20", bar: "bg-amber-500", text: "text-amber-700 dark:text-amber-300" },
  indigo:  { bg: "bg-indigo-50 dark:bg-indigo-950/20", bar: "bg-indigo-500", text: "text-indigo-700 dark:text-indigo-300" },
  violet:  { bg: "bg-violet-50 dark:bg-violet-950/20", bar: "bg-violet-500", text: "text-violet-700 dark:text-violet-300" },
  pink:    { bg: "bg-pink-50 dark:bg-pink-950/20", bar: "bg-pink-500", text: "text-pink-700 dark:text-pink-300" },
  cyan:    { bg: "bg-cyan-50 dark:bg-cyan-950/20", bar: "bg-cyan-500", text: "text-cyan-700 dark:text-cyan-300" },
  orange:  { bg: "bg-orange-50 dark:bg-orange-950/20", bar: "bg-orange-500", text: "text-orange-700 dark:text-orange-300" },
  teal:    { bg: "bg-teal-50 dark:bg-teal-950/20", bar: "bg-teal-500", text: "text-teal-700 dark:text-teal-300" },
  rose:    { bg: "bg-rose-50 dark:bg-rose-950/20", bar: "bg-rose-500", text: "text-rose-700 dark:text-rose-300" },
  sky:     { bg: "bg-sky-50 dark:bg-sky-950/20", bar: "bg-sky-500", text: "text-sky-700 dark:text-sky-300" },
};

interface RankedItem {
  name: string;
  value: number;
  mono?: boolean;
  targets?: FilterTarget[]; // right-click → add to Filters
}

function RankedCard({ title, loading, error, items, color, wide, className, onFilter }: {
  title: string;
  loading: boolean;
  error: boolean;
  items: RankedItem[];
  color: string;
  wide?: boolean;
  className?: string;
  onFilter?: (e: React.MouseEvent, targets: FilterTarget[]) => void;
}) {
  const c = RANK_COLORS[color] || RANK_COLORS.blue;
  // True max, NOT items[0]: the Risk card is sorted by SEVERITY (Critical→Low), so its first
  // row isn't the largest value — using items[0] let a bigger later bar (e.g. Medium) compute
  // >100% and overflow the card. Bars are also clamped to 100% below as a backstop.
  const maxVal = items.length > 0 ? Math.max(...items.map(i => i.value), 1) : 1;

  return (
    <div className={`bg-card border border-border/60 dark:border-border/40 rounded-lg shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20 p-6 ${className || ""}`}>
      <h2 className="text-lg font-semibold mb-3">{title}</h2>
      {loading ? (
        <SkeletonBars count={wide ? 10 : 5} />
      ) : error ? (
        <ErrorText />
      ) : items.length > 0 ? (
        <div className="space-y-1.5">
          {items.slice(0, wide ? 10 : 10).map((item, i) => {
            const pct = Math.max(2, Math.min(100, (item.value / maxVal) * 100));
            const opacity = 1 - i * 0.06;
            return (
              <div key={i} className={cn("flex items-center gap-2 text-xs", item.targets && onFilter && "cursor-context-menu")}
                onContextMenu={item.targets && onFilter ? (e) => onFilter(e, item.targets!) : undefined}>
                <span className="w-5 text-right text-muted-foreground shrink-0">{i + 1}</span>
                <div className="flex-1 min-w-0">
                  <div className="flex items-center justify-between mb-0.5">
                    <span className={`truncate ${item.mono ? "font-mono text-[11px]" : ""}`} title={item.name}>
                      {item.name}
                    </span>
                    <span className="ml-2 text-muted-foreground shrink-0">{formatBytes(item.value)}</span>
                  </div>
                  <div className={`h-1.5 rounded-full overflow-hidden ${c.bg}`}>
                    <div className={`h-full rounded-full ${c.bar}`} style={{ width: `${pct}%`, opacity }} />
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <EmptyState message={`No ${title.toLowerCase()} data`} />
      )}
    </div>
  );
}

function EmptyState({ message }: { message?: string }) {
  return (
    <div className="flex flex-col items-center justify-center py-8 text-muted-foreground">
      <svg xmlns="http://www.w3.org/2000/svg" className="h-8 w-8 mb-2 opacity-40" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.5}>
        <path strokeLinecap="round" strokeLinejoin="round" d="M20 13V6a2 2 0 00-2-2H6a2 2 0 00-2 2v7m16 0v5a2 2 0 01-2 2H6a2 2 0 01-2-2v-5m16 0h-2.586a1 1 0 00-.707.293l-2.414 2.414a1 1 0 01-.707.293h-3.172a1 1 0 01-.707-.293l-2.414-2.414A1 1 0 006.586 13H4" />
      </svg>
      <p className="text-xs text-center">{message || "No data available"}</p>
    </div>
  );
}

// ── Flow Records Table ──────────────────────────────────────────

function isPrivateIP(ip: string): boolean {
  if (!ip) return false;
  const parts = ip.split(".");
  if (parts.length !== 4) return false;
  const b1 = parseInt(parts[0], 10);
  const b2 = parseInt(parts[1], 10);
  if (b1 === 10) return true;
  if (b1 === 172 && b2 >= 16 && b2 <= 31) return true;
  if (b1 === 192 && b2 === 168) return true;
  return false;
}

function FlowRecordsTable({ records, view, onFilter }: {
  records: TrafficFlowTableRecord[];
  view: ByteView;
  onFilter: (e: React.MouseEvent, targets: FilterTarget[]) => void;
}) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="border-b text-muted-foreground text-left">
            <th className="py-2 pr-3 font-medium">Client IP</th>
            <th className="py-2 pr-3 font-medium">Server IP</th>
            <th className="py-2 pr-3 font-medium">App Name</th>
            <th className="py-2 pr-3 font-medium text-right">{view === "upload" ? "Upload" : view === "download" ? "Download" : "Bytes"}</th>
            <th className="py-2 pr-3 font-medium text-right">Packets</th>
            <th className="py-2 font-medium text-right">Sessions</th>
          </tr>
        </thead>
        <tbody>
          {records.map((r, i) => (
            <tr key={i} className="border-b border-muted/50 last:border-0 hover:bg-muted/30 transition-colors">
              <td className="py-1.5 pr-3 font-mono text-[11px] cursor-context-menu" onContextMenu={(e) => onFilter(e, ipTargets(r.client_ip, "client_ip"))}>
                <span className={isPrivateIP(r.client_ip) ? "text-blue-600 dark:text-blue-400" : "text-amber-600 dark:text-amber-400"}>
                  {r.client_ip}
                </span>
                <span className="ml-1 text-[9px] text-muted-foreground">
                  {isPrivateIP(r.client_ip) ? "PRI" : "PUB"}
                </span>
              </td>
              <td className="py-1.5 pr-3 font-mono text-[11px] cursor-context-menu" onContextMenu={(e) => onFilter(e, ipTargets(r.server_ip, "server_ip"))}>
                <span className={isPrivateIP(r.server_ip) ? "text-blue-600 dark:text-blue-400" : "text-amber-600 dark:text-amber-400"}>
                  {r.server_ip}
                </span>
                <span className="ml-1 text-[9px] text-muted-foreground">
                  {isPrivateIP(r.server_ip) ? "PRI" : "PUB"}
                </span>
              </td>
              <td className="py-1.5 pr-3 truncate max-w-[150px] cursor-context-menu" onContextMenu={(e) => onFilter(e, ft("application", r.app_name))}>{r.app_name}</td>
              <td className="py-1.5 pr-3 text-right whitespace-nowrap">{formatBytes(pickRowBytes(r, view))}</td>
              <td className="py-1.5 pr-3 text-right whitespace-nowrap">{r.packets.toLocaleString()}</td>
              <td className="py-1.5 text-right whitespace-nowrap">{r.sessions.toLocaleString()}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── Flag emoji helper ─────────────────────────────────────────────

function flagEmoji(code: string): string {
  if (!code || code.length !== 2) return "";
  const a = code.toUpperCase();
  const cp1 = 0x1f1e6 + a.charCodeAt(0) - 65;
  const cp2 = 0x1f1e6 + a.charCodeAt(1) - 65;
  return String.fromCodePoint(cp1, cp2);
}

// ── Stacked Bar Chart (SVG — dynamic per-app colors, hover tooltips) ──

function appColor(index: number, total: number): string {
  const hue = (index * 360) / total;
  const sat = 70 + (index % 3) * 10;
  const lit = 45 + (index % 4) * 8;
  return `hsl(${hue}, ${sat}%, ${lit}%)`;
}

function formatStackTs(row: Record<string, any>, prevRow: Record<string, any> | null = null): string {
  const ts = row.tsMs || row.timestampMs || row.timestamp;
  if (!ts) return "";
  const ms = typeof ts === "number" ? ts : new Date(ts).getTime();
  if (isNaN(ms)) return String(ts).slice(-8) || "";
  const prevTs = prevRow ? (prevRow.tsMs || prevRow.timestampMs || prevRow.timestamp) : null;
  const prevMs = typeof prevTs === "number" ? prevTs : (prevTs ? new Date(prevTs).getTime() : null);
  return formatBucketLabelWIB(ms, (prevMs && !isNaN(prevMs)) ? prevMs : null);
}

function StackedBarChart({
  data,
  appNames,
  onRangeSelect,
  bucketMs = 60_000,
}: {
  data: Record<string, any>[];
  appNames: string[];
  onRangeSelect?: (gteMs: number, lteMs: number) => void;
  bucketMs?: number;
}) {
  const [hoveredBar, setHoveredBar] = useState<{
    barIndex: number;
    appBreakdown: { app: string; mbps: number; color: string }[];
    x: number;
  } | null>(null);

  // Measure the card so the SVG renders at true pixel width — matches the
  // Total Throughput chart above instead of scaling a fixed 800-unit canvas.
  const [containerRef, measuredW] = useElementWidth<HTMLDivElement>();
  const W = measuredW || 800; // ponytail: 800 fallback = pre-resize logical width
  const H = 380;
  const pad = { top: 10, right: 30, bottom: 50, left: 65 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;
  const { selRect, handlers } = useSvgDragSelect({
    tsList: data.map((d) => Number(d.tsMs) || 0),
    viewW: W, padLeft: pad.left, plotW, bucketMs, onRangeSelect,
  });

  if (!data.length || !appNames.length) {
    return <EmptyState message="No application throughput data" />;
  }

  const barGap = 2;

  let maxTotal = 0;
  for (const row of data) {
    let sum = 0;
    for (const app of appNames) sum += Number(row[app]) || 0;
    if (sum > maxTotal) maxTotal = sum;
  }
  if (maxTotal === 0) maxTotal = 1;

  const barWidth = Math.max(2, plotW / data.length - barGap);

  const yTicks = 5;
  const yTickValues = Array.from({ length: yTicks + 1 }, (_, i) => (maxTotal / yTicks) * i);

  const colorMap: Record<string, string> = {};
  appNames.forEach((app, i) => { colorMap[app] = appColor(i, appNames.length); });

  function xScale(i: number) { return pad.left + i * (plotW / data.length); }
  function yScale(v: number) { return pad.top + plotH - (v / maxTotal) * plotH; }
  const xLabelEvery = Math.max(1, Math.floor(data.length / 8));

  return (
    <div className="relative" ref={containerRef}>
      {/* Legend */}
      <div className="flex flex-wrap gap-x-4 gap-y-1 mb-3">
        {appNames.slice(0, 25).map((app) => (
          <div key={app} className="flex items-center gap-1.5 text-[11px]">
            <span className="w-3 h-3 rounded-sm shrink-0" style={{ backgroundColor: colorMap[app] }} />
            <span className="text-muted-foreground truncate max-w-[120px]">{app}</span>
          </div>
        ))}
        {appNames.length > 25 && (
          <span className="text-[11px] text-muted-foreground">+{appNames.length - 25} more</span>
        )}
      </div>

      <svg viewBox={`0 0 ${W} ${H}`} className="w-full" style={{ height: H, maxHeight: 420, cursor: onRangeSelect ? "crosshair" : undefined, touchAction: "none", userSelect: "none" }} {...handlers}>
        {/* Grid lines */}
        {yTickValues.map((v) => (
          <g key={v}>
            <line x1={pad.left} x2={W - pad.right} y1={yScale(v)} y2={yScale(v)}
              className="stroke-muted-foreground/15" strokeWidth={0.5} />
            <text x={pad.left - 6} y={yScale(v) + 4} textAnchor="end"
              className="text-[10px] fill-muted-foreground">
              {v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v >= 0.01 ? v.toFixed(2) : v.toFixed(4)}
            </text>
          </g>
        ))}

        {/* Bars */}
        {data.map((row, i) => {
          const x = xScale(i);
          let yOffset = yScale(0);
          return (
            <g key={i}>
              {appNames.map((app) => {
                const mbps = Number(row[app]) || 0;
                if (mbps <= 0) return null;
                const barH = (mbps / maxTotal) * plotH;
                const actualY = yOffset - barH;
                const el = (
                  <rect key={app} x={x} y={actualY}
                    width={Math.max(1, barWidth - barGap)} height={Math.max(1, barH)}
                    fill={colorMap[app]}
                    className="cursor-pointer transition-opacity hover:opacity-80"
                    onMouseEnter={(e) => {
                      const breakdown = appNames
                        .filter((a) => (Number(row[a]) || 0) > 0)
                        .map((a) => ({ app: a, mbps: Number(row[a]) || 0, color: colorMap[a] }))
                        .sort((a, b) => b.mbps - a.mbps);
                      const rect = (e.target as SVGRectElement).getBoundingClientRect();
                      setHoveredBar({
                        barIndex: i,
                        appBreakdown: breakdown,
                        x: rect.left + rect.width / 2,
                      });
                    }}
                    onMouseLeave={() => setHoveredBar(null)}
                  />
                );
                yOffset = actualY;
                return el;
              })}
            </g>
          );
        })}

        {/* X-axis labels */}
        {data.map((row, i) => {
          if (i % xLabelEvery !== 0 && i !== data.length - 1) return null;
          return (
            <text key={i} x={xScale(i) + barWidth / 2} y={H - pad.bottom + 16}
              textAnchor="middle" className="text-[9px] fill-muted-foreground">
              {formatStackTs(row, i > 0 ? data[i - 1] : null)}
            </text>
          );
        })}

        {/* Y-axis label */}
        <text x={12} y={H / 2} textAnchor="middle"
          className="text-[10px] fill-muted-foreground"
          transform={`rotate(-90, 12, ${H / 2})`}>
          Mbps
        </text>

        {/* Drag-select band */}
        {selRect && (
          <rect x={selRect.x} y={pad.top} width={selRect.width} height={plotH}
            fill="hsl(var(--chart-1))" fillOpacity={0.15} className="pointer-events-none" />
        )}
      </svg>

      {/* Tooltip */}
      {hoveredBar && (
        <div className="fixed z-50 bg-card border rounded-lg shadow-lg p-3 text-xs pointer-events-none"
          style={{ left: Math.min(hoveredBar.x, window.innerWidth - 260), top: 60, maxWidth: 250 }}>
          <p className="font-semibold mb-2 text-muted-foreground">
            {formatStackTs(data[hoveredBar.barIndex])}
          </p>
          {hoveredBar.appBreakdown.map(({ app, mbps, color }) => (
            <div key={app} className="flex items-center justify-between gap-3 py-0.5">
              <div className="flex items-center gap-1.5 min-w-0">
                <span className="w-2.5 h-2.5 rounded-sm shrink-0" style={{ backgroundColor: color }} />
                <span className="truncate">{app}</span>
              </div>
              <span className="font-mono font-medium shrink-0">
                {mbps >= 100 ? `${mbps.toFixed(0)} Mbps` : mbps >= 1 ? `${mbps.toFixed(2)} Mbps` : mbps >= 0.01 ? `${mbps.toFixed(2)} Mbps` : `${mbps.toFixed(4)} Mbps`}
              </span>
            </div>
          ))}
          <div className="border-t mt-2 pt-1.5 flex justify-between font-semibold">
            <span>Total</span>
            <span className="font-mono">
              {hoveredBar.appBreakdown.reduce((s, a) => s + a.mbps, 0).toFixed(2)} Mbps
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
