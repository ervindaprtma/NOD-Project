"use client";

import { useState, useEffect } from "react";
import useSWR from "swr";
import { getAccessToken, apiFetch, hasMinRole, ApiError, getErrorMessage } from "@/lib/api";
import { cn } from "@/lib/utils";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { formatDateTime } from "@/lib/constants";
import DateTimeInput from "@/components/panels/DateTimeInput";

// ── Types ────────────────────────────────────────────────────

interface ReportJob {
  job_id: string;
  report_type: string;
  output_format: string;
  status: "pending" | "running" | "completed" | "failed" | "expired";
  file_size_bytes: number | null;
  file_deleted: boolean;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
  expires_at: string | null;
}

interface ReportListResponse {
  success: boolean;
  data: ReportJob[];
}

interface GenerateResponse {
  success: boolean;
  data: { job_id: string; status: string };
}

interface StatusResponse {
  success: boolean;
  data: ReportJob;
}

// ── Constants ─────────────────────────────────────────────────

const REPORT_TYPES = [
  { id: "R-01", title: "Traffic Internet", desc: "Top apps, throughput, AS, countries, protocol, per-site" },
  { id: "R-02", title: "Resource Usage", desc: "Per-device CPU, memory, sessions, HA status" },
  { id: "R-03", title: "VPN Users", desc: "SSL VPN & IPsec VPN active user counts" },
  { id: "R-04", title: "SD-WAN SLA", desc: "Latency, jitter, packet loss, link status per site" },
  { id: "R-05", title: "Traffic Inbound", desc: "Top services, client AS, countries, egress interfaces" },
  { id: "R-06", title: "Traffic Internal", desc: "Intra-LAN, inter-site flow, top services" },
  { id: "R-07", title: "Executive Summary", desc: "KPI dashboard, 1-page overview" },
  { id: "R-08", title: "All-in-One", desc: "Combined report: all sections" },
  { id: "R-09", title: "Interface Bandwidth", desc: "WAN/MPLS per-interface throughput, avg In/Out, time-range table" },
  { id: "R-10", title: "Device Availability", desc: "Per-device SLA %, uptime, reboots, downtime & collector gaps per site" },
  { id: "R-11", title: "Network Device Interfaces", desc: "Per-device interface table: name, admin/oper status, description, link speed, current In/Out traffic" },
  { id: "R-12", title: "Path Quality (MTR)", desc: "Per-path reachability, latency/loss, path changes, ISP steering, outages & hop hotspots" },
];

const SITES = [
  { id: "Site_FGT-DC", label: "DC" },
  { id: "Site_FGT-DRC", label: "DRC" },
  { id: "Site_FGT_Office", label: "Office" },
];

const SECTIONS: Record<string, { id: string; label: string }[]> = {
  "R-01": [
    { id: "top_apps", label: "Top Applications" },
    { id: "throughput", label: "Throughput Timeline" },
    { id: "top_as", label: "Top AS Orgs" },
    { id: "top_countries", label: "Top Countries" },
    { id: "protocol_dist", label: "Protocol Distribution" },
    { id: "per_site", label: "Per-Site Breakdown" },
  ],
  "R-02": [
    { id: "device_status", label: "Device Status" },
    { id: "cpu_timeline", label: "CPU Timeline" },
    { id: "memory_timeline", label: "Memory Timeline" },
    { id: "session_timeline", label: "Session Timeline" },
  ],
  "R-03": [
    { id: "ssl_vpn", label: "SSL VPN" },
    { id: "ipsec_vpn", label: "IPsec VPN" },
    { id: "user_count", label: "User Count Timeline" },
    { id: "active_users", label: "Active Users Table" },
    { id: "bandwidth_detail", label: "Bandwidth Detail" },
  ],
  "R-04": [
    { id: "latency", label: "Latency" },
    { id: "jitter", label: "Jitter" },
    { id: "packet_loss", label: "Packet Loss" },
    { id: "link_status", label: "Link Status" },
  ],
  "R-05": [
    { id: "top_services", label: "Top Services" },
    { id: "top_client_as", label: "Top Client AS" },
    { id: "top_countries", label: "Top Countries" },
    { id: "egress", label: "Egress Interfaces" },
  ],
  "R-06": [
    { id: "top_services", label: "Top Services" },
    { id: "top_clients", label: "Top Client IPs" },
    { id: "top_servers", label: "Top Server IPs" },
  ],
  "R-09": [
    { id: "summary", label: "Summary" },
    { id: "timeline", label: "Bandwidth Timeline" },
    { id: "detail_table", label: "Detail Table" },
  ],
  "R-10": [
    { id: "summary", label: "Per-Site Summary" },
    { id: "device_table", label: "Device SLA Table" },
    { id: "collector_gaps", label: "Collector Gaps" },
  ],
  "R-12": [
    { id: "summary", label: "Executive Summary" },
    { id: "stability", label: "Path Stability" },
    { id: "steering", label: "SD-WAN Steering" },
    { id: "outages", label: "Unreachable Periods" },
    { id: "change_log", label: "Change Log" },
    { id: "hotspots", label: "Hop Hotspots" },
    { id: "charts", label: "Latency & Loss Charts" },
  ],
};

const AVAIL_WINDOWS = [
  { label: "24h", value: "24h" },
  { label: "7d", value: "7d" },
  { label: "30d", value: "30d" },
  { label: "90d", value: "90d" },
  { label: "365d", value: "365d" },
];

const FORMATS = [
  { id: "pdf", label: "PDF", ext: ".pdf" },
  { id: "html", label: "HTML", ext: ".html" },
  { id: "docx", label: "DOCX", ext: ".docx" },
];

const TIME_PRESETS = [
  { label: "15m", seconds: 900 },
  { label: "30m", seconds: 1800 },
  { label: "1h", seconds: 3600 },
  { label: "2h", seconds: 7200 },
  { label: "4h", seconds: 14400 },
  { label: "6h", seconds: 21600 },
  { label: "12h", seconds: 43200 },
  { label: "24h", seconds: 86400 },
];
// R-12 is reviewed weekly (plan §5): it adds a 7d preset and opens on it.
const R12_PRESETS = [...TIME_PRESETS, { label: "7d", seconds: 604800 }];

const TABLE_INTERVALS = [
  { label: "15m", value: "15m" },
  { label: "30m", value: "30m" },
  { label: "1h", value: "1h" },
  { label: "2h", value: "2h" },
  { label: "4h", value: "4h" },
  { label: "6h", value: "6h" },
  { label: "12h", value: "12h" },
  { label: "24h", value: "24h" },
];

const CHANNELS = [
  { id: "email", label: "Email", icon: "📧" },
  { id: "telegram", label: "Telegram", icon: "📱" },
  { id: "discord", label: "Discord", icon: "💬" },
  { id: "whatsapp", label: "WhatsApp", icon: "💬" },
];

// ── Helpers ───────────────────────────────────────────────────

function formatBytes(b: number | null): string {
  if (b == null) return "—";
  if (b < 1024) return `${b} B`;
  if (b < 1024 ** 2) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / 1024 ** 2).toFixed(1)} MB`;
}

function formatDate(iso: string | null): string {
  if (!iso) return "—";
  return formatDateTime(iso, { seconds: true });
}

function statusBadge(s: string) {
  const map: Record<string, string> = {
    pending: "bg-muted text-muted-foreground",
    running: "bg-blue-500/10 text-blue-600",
    completed: "bg-emerald-500/10 text-emerald-600",
    failed: "bg-red-500/10 text-red-600",
    expired: "bg-orange-500/10 text-orange-600",
  };
  return (
    <span className={cn("px-2 py-0.5 rounded text-xs font-medium", map[s] || "bg-muted text-muted-foreground")}>
      {s}
    </span>
  );
}

function isExpired(job: ReportJob): boolean {
  // Truly expired: TTL has passed
  if (job.status === "expired") return true;
  if (job.expires_at && new Date(job.expires_at) < new Date()) return true;
  return false;
}

function isFileLost(job: ReportJob): boolean {
  // File missing but TTL not yet passed — lost due to restart/cleanup
  return !!job.file_deleted && !isExpired(job);
}

// ── Main Page ─────────────────────────────────────────────────

export default function ReportsPage() {
  // Form state
  const [reportType, setReportType] = useState("R-01");
  const [outputFormat, setOutputFormat] = useState("pdf");
  const [timePreset, setTimePreset] = useState("15m");
  const [customGte, setCustomGte] = useState("");
  const [customLte, setCustomLte] = useState("");
  const [useCustom, setUseCustom] = useState(false);
  const [tableInterval, setTableInterval] = useState("1h");
  const [availWindow, setAvailWindow] = useState("24h");
  // R-04 SLA ceilings by link type (breach = measured value above threshold). Sensible
  // defaults; the operator adjusts before generating.
  const [slaThresholds, setSlaThresholds] = useState({
    wan: { latency: 100, jitter: 30, packet_loss: 1 },
    mpls: { latency: 50, jitter: 20, packet_loss: 0.5 },
  });
  const canGenerateReports = hasMinRole("operator");
  const [generating, setGenerating] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [showWarning, setShowWarning] = useState(false);

  // Site & section selection
  const [selectedSites, setSelectedSites] = useState<string[]>(["Site_FGT-DC", "Site_FGT-DRC", "Site_FGT_Office"]);
  const [selectedSections, setSelectedSections] = useState<string[]>([]);
  // R-11: specific devices (source_ips); empty = all devices in the selected sites.
  const [selectedDevices, setSelectedDevices] = useState<string[]>([]);
  // R-12: specific MTR paths (series ids); empty = every path probed from the selected sites.
  const [selectedPaths, setSelectedPaths] = useState<string[]>([]);

  // Distribute state
  const [distChannels, setDistChannels] = useState<string[]>([]);
  const [distEmail, setDistEmail] = useState("");
  const [distPhone, setDistPhone] = useState("");
  const [distJobId, setDistJobId] = useState<string | null>(null);
  const [distStatus, setDistStatus] = useState<{ ok: boolean; msg: string } | null>(null);

  // Auto-dismiss toast after 5s
  useEffect(() => {
    if (!distStatus) return;
    const t = setTimeout(() => setDistStatus(null), 5000);
    return () => clearTimeout(t);
  }, [distStatus]);
  const token = typeof window !== "undefined" ? getAccessToken() : null;

  // Report list (poll every 5s)
  const { data: listData, mutate: refreshList } = useSWR<ReportListResponse>(
    token ? "/api/v1/reports" : null,
    apiFetch,
    { refreshInterval: 5000 }
  );

  // R-11 device picker: roster filtered to the selected sites (site label e.g. "DC").
  const { data: deviceData } = useSWR<{ data: { source_ip: string; name: string; site: string; vendor: string }[] }>(
    token && reportType === "R-11" ? "/api/v1/network-devices/devices" : null,
    apiFetch,
  );
  const siteLabelById = Object.fromEntries(SITES.map((s) => [s.id, s.label]));
  const selectedSiteLabels = new Set(selectedSites.map((id) => siteLabelById[id]));
  const deviceChoices = (deviceData?.data || []).filter((d) => selectedSiteLabels.has(d.site));

  // R-12 path picker: curated MTR paths probed from the selected sites.
  const { data: mtrData } = useSWR<{ data: { series: { id: string; display_name: string; source_site: string; source_name: string; enabled: boolean }[] } }>(
    token && reportType === "R-12" ? "/api/v1/mtr/series" : null,
    apiFetch,
  );
  const pathChoices = (mtrData?.data?.series || []).filter((t) => t.enabled && selectedSites.includes(t.source_site));
  const timePresets = reportType === "R-12" ? R12_PRESETS : TIME_PRESETS;

  // Active job status (poll every 2s while generating)
  const jobId = activeJobId || (listData?.data?.find((j) => j.status === "running")?.job_id ?? null);
  const { data: statusData } = useSWR<StatusResponse>(
    jobId ? `/api/v1/reports/status/${jobId}` : null,
    apiFetch,
    { refreshInterval: 2000 }
  );

  // Auto-clear active job when done
  useEffect(() => {
    if (statusData?.data?.status === "completed" || statusData?.data?.status === "failed") {
      const t = setTimeout(() => {
        setActiveJobId(null);
        refreshList();
      }, 2000);
      return () => clearTimeout(t);
    }
  }, [statusData?.data?.status, refreshList]);

  // ── Time range ──────────────────────────────────────────

  function getTimeRange(): { gte: number; lte: number } {
    if (useCustom && customGte && customLte) {
      return { gte: new Date(customGte).getTime(), lte: new Date(customLte).getTime() };
    }
    const now = Date.now();
    const preset = timePresets.find((p) => p.label === timePreset) || timePresets[0];
    return { gte: now - preset.seconds * 1000, lte: now };
  }

  // ── Generate ────────────────────────────────────────────

  async function handleGenerate() {
    // R-10 is scoped by its Availability Window, not the report time range; the range
    // is required by the API but ignored server-side, so send a fixed dummy and skip the
    // 24h-range warning entirely (a stale >24h custom range must not block it).
    if (reportType === "R-10") {
      const now = Date.now();
      await doGenerate(now - 3600_000, now);
      return;
    }

    const { gte, lte } = getTimeRange();
    const durationSec = (lte - gte) / 1000;

    // FR-14: 24h warning (not for R-12: aggregation-only, and meant to cover a week)
    if (durationSec > 86400 && reportType !== "R-12") {
      setShowWarning(true);
      return;
    }

    await doGenerate(gte, lte);
  }

  async function doGenerate(gte: number, lte: number) {
    setGenerating(true);
    setShowWarning(false);
    try {
      const res = await apiFetch<GenerateResponse>(
        "/api/v1/reports/generate",
        {
          method: "POST",
          body: JSON.stringify({
          report_type: reportType,
          output_format: outputFormat,
          time_range_start: gte,
          time_range_end: lte,
          sites: selectedSites,
          sections: selectedSections.length > 0 ? selectedSections : undefined,
          table_interval:
            reportType === "R-09" ? tableInterval : reportType === "R-10" ? availWindow : undefined,
          sla_thresholds: reportType === "R-04" ? slaThresholds : undefined,
          devices: reportType === "R-11" && selectedDevices.length > 0 ? selectedDevices
            : reportType === "R-12" && selectedPaths.length > 0 ? selectedPaths : undefined,
        }),
        },
      );
      if (res.success) {
        setActiveJobId(res.data.job_id);
        refreshList();
      }
    } catch (e) {
      console.error("Generate failed", e);
    } finally {
      setGenerating(false);
    }
  }

  // ── Download ────────────────────────────────────────────

  async function handleDownload(job: ReportJob) {
    try {
      const token = getAccessToken();
      const res = await fetch(`/api/v1/reports/download/${job.job_id}`, {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        credentials: "include",
      });
      if (!res.ok) {
        const msg = res.status === 404 ? "Report expired or not found" : `HTTP ${res.status}`;
        throw new Error(msg);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `nod_report_${job.job_id.slice(0, 8)}.${job.output_format}`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (e) {
      alert("Download failed: " + (e instanceof Error ? e.message : "Unknown error"));
    }
  }

  // ── Distribute ──────────────────────────────────────────

  async function handleDistribute(job: ReportJob) {
    if (distChannels.length === 0) return;
    try {
      const resp: any = await apiFetch(`/api/v1/reports/distribute/${job.job_id}`, {
        method: "POST",
        body: JSON.stringify({
          channels: distChannels,
          recipient_email: distEmail || undefined,
          recipient_phone: distPhone || undefined,
        }),
      });
      const data = resp?.data || resp;
      const results = data?.results || {};
      const warning = data?.warning;
      const okChannels = Object.entries(results).filter(([, v]) => v).map(([k]) => k);
      const failChannels = Object.entries(results).filter(([, v]) => !v).map(([k]) => k);

      let msg = "";
      if (okChannels.length > 0) msg += `Sent via: ${okChannels.join(", ")}`;
      if (failChannels.length > 0) msg += `${msg ? ". " : ""}Failed: ${failChannels.join(", ")}. Check API config.`;
      if (warning) msg += ` ${warning}`;
      if (!msg) msg = "Distribution complete.";

      setDistStatus({ ok: failChannels.length === 0, msg });
      setDistJobId(null);
      setDistChannels([]);
      setDistEmail("");
      setDistPhone("");
    } catch (e: unknown) {
      const msg = getErrorMessage(e, "Unknown error");
      setDistStatus({ ok: false, msg: `Distribution failed: ${msg}` });
      setDistJobId(null);
      setDistChannels([]);
    }
  }

  // ── Render ──────────────────────────────────────────────

  const jobs = listData?.data || [];
  const activeStatus = statusData?.data;

  return (
    <div className="space-y-6 max-w-4xl">
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold tracking-tight">Reports</h1>
        <p className="text-sm text-muted-foreground">FR-12 Report Export Engine · FR-13 Distribution</p>
      </div>

      {/* ── Generate Form ─────────────────────────────── */}
      <div className="bg-card border rounded-lg p-6 space-y-4">
        <h2 className="text-lg font-semibold">Generate Report</h2>

        {/* Report Type */}
        <div>
          <label className="text-sm font-medium mb-2 block">Report Type</label>
          <div className="grid grid-cols-4 gap-2">
            {REPORT_TYPES.map((rt) => (
              <button
                key={rt.id}
                onClick={() => {
                  setReportType(rt.id);
                  if (rt.id === "R-12") { setTimePreset("7d"); setUseCustom(false); }
                  else if (timePreset === "7d") setTimePreset("15m");
                }}
                className={cn(
                  "text-left p-3 rounded-md border transition-colors",
                  reportType === rt.id
                    ? "border-primary bg-primary/5 ring-1 ring-primary"
                    : "border-border hover:bg-muted/50"
                )}
              >
                <span className="text-sm font-semibold">{rt.id} — {rt.title}</span>
                <p className="text-xs text-muted-foreground mt-0.5">{rt.desc}</p>
              </button>
            ))}
          </div>
        </div>

        {/* Sites */}
        <div>
          <label className="text-sm font-medium mb-2 block">Sites</label>
          <div className="flex gap-2">
            {SITES.map((site) => (
              <label
                key={site.id}
                className={cn(
                  "flex items-center gap-1.5 px-3 py-2 rounded-md border text-sm font-medium cursor-pointer transition-colors",
                  selectedSites.includes(site.id)
                    ? "border-primary bg-primary/5 text-foreground"
                    : "border-border text-muted-foreground hover:bg-muted"
                )}
              >
                <input
                  type="checkbox"
                  checked={selectedSites.includes(site.id)}
                  onChange={() =>
                    setSelectedSites((prev) =>
                      prev.includes(site.id) ? prev.filter((s) => s !== site.id) : [...prev, site.id]
                    )
                  }
                  className="h-3.5 w-3.5 rounded border-border"
                />
                {site.label}
              </label>
            ))}
          </div>
        </div>

        {/* R-11: device scope — all devices in the selected sites, or pick specific ones */}
        {reportType === "R-11" && (
          <div>
            <label className="text-sm font-medium mb-2 block">
              Devices{" "}
              <span className="text-xs font-normal text-muted-foreground">
                ({selectedDevices.length === 0 ? "all devices in the selected sites" : `${selectedDevices.length} selected`})
              </span>
            </label>
            <div className="flex flex-wrap gap-2 max-h-40 overflow-auto rounded-md border border-border p-2">
              <button
                onClick={() => setSelectedDevices([])}
                className={cn(
                  "px-3 py-1.5 text-xs rounded-md border transition-colors",
                  selectedDevices.length === 0 ? "border-primary bg-primary/5 text-foreground" : "border-border text-muted-foreground hover:bg-muted"
                )}
              >
                All devices
              </button>
              {deviceChoices.map((d) => (
                <label
                  key={d.source_ip}
                  className={cn(
                    "flex items-center gap-1.5 px-3 py-1.5 rounded-md border text-xs cursor-pointer transition-colors",
                    selectedDevices.includes(d.source_ip) ? "border-primary bg-primary/5 text-foreground" : "border-border text-muted-foreground hover:bg-muted"
                  )}
                >
                  <input
                    type="checkbox"
                    checked={selectedDevices.includes(d.source_ip)}
                    onChange={() =>
                      setSelectedDevices((prev) =>
                        prev.includes(d.source_ip) ? prev.filter((x) => x !== d.source_ip) : [...prev, d.source_ip]
                      )
                    }
                    className="h-3.5 w-3.5 rounded border-border"
                  />
                  {d.name} <span className="text-muted-foreground">· {d.site}</span>
                </label>
              ))}
              {deviceChoices.length === 0 && (
                <span className="text-xs text-muted-foreground px-1 py-1.5">No devices in the selected sites.</span>
              )}
            </div>
          </div>
        )}


        {/* R-12: path scope — every path of the selected sites, or pick specific ones */}
        {reportType === "R-12" && (
          <div>
            <label className="text-sm font-medium mb-2 block">
              Paths{" "}
              <span className="text-xs font-normal text-muted-foreground">
                ({selectedPaths.length === 0 ? "all paths in the selected sites" : `${selectedPaths.length} selected`})
              </span>
            </label>
            <div className="flex flex-wrap gap-2 max-h-40 overflow-auto rounded-md border border-border p-2">
              <button
                onClick={() => setSelectedPaths([])}
                className={cn(
                  "px-3 py-1.5 text-xs rounded-md border transition-colors",
                  selectedPaths.length === 0 ? "border-primary bg-primary/5 text-foreground" : "border-border text-muted-foreground hover:bg-muted"
                )}
              >
                All paths
              </button>
              {pathChoices.map((t) => (
                <label
                  key={t.id}
                  className={cn(
                    "flex items-center gap-1.5 px-3 py-1.5 rounded-md border text-xs cursor-pointer transition-colors",
                    selectedPaths.includes(t.id) ? "border-primary bg-primary/5 text-foreground" : "border-border text-muted-foreground hover:bg-muted"
                  )}
                >
                  <input
                    type="checkbox"
                    checked={selectedPaths.includes(t.id)}
                    onChange={() =>
                      setSelectedPaths((prev) =>
                        prev.includes(t.id) ? prev.filter((x) => x !== t.id) : [...prev, t.id]
                      )
                    }
                    className="h-3.5 w-3.5 rounded border-border"
                  />
                  {t.display_name} <span className="text-muted-foreground">· {t.source_name}</span>
                </label>
              ))}
              {pathChoices.length === 0 && (
                <span className="text-xs text-muted-foreground px-1 py-1.5">No MTR paths in the selected sites.</span>
              )}
            </div>
          </div>
        )}

        {/* Format */}
        <div>
          <label className="text-sm font-medium mb-2 block">Output Format</label>
          <div className="flex gap-2">
            {FORMATS.map((f) => (
              <button
                key={f.id}
                onClick={() => setOutputFormat(f.id)}
                className={cn(
                  "px-4 py-2 rounded-md border text-sm font-medium transition-colors",
                  outputFormat === f.id
                    ? "border-primary bg-primary text-primary-foreground"
                    : "border-border hover:bg-muted"
                )}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>

        {/* Time Range — hidden for R-10, which is scoped by its own Availability Window */}
        {reportType !== "R-10" && (
        <div>
          <label className="text-sm font-medium mb-2 block">Time Range</label>
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={() => setUseCustom(false)}
              className={cn(
                "px-3 py-1.5 text-xs rounded-md border transition-colors",
                !useCustom ? "bg-primary text-primary-foreground border-primary" : "border-border hover:bg-muted"
              )}
            >
              Preset
            </button>
            <button
              onClick={() => setUseCustom(true)}
              className={cn(
                "px-3 py-1.5 text-xs rounded-md border transition-colors",
                useCustom ? "bg-primary text-primary-foreground border-primary" : "border-border hover:bg-muted"
              )}
            >
              Custom
            </button>
            {!useCustom ? (
              <div className="flex gap-1 bg-muted rounded-md p-1">
                {timePresets.map((p) => (
                  <button
                    key={p.label}
                    onClick={() => setTimePreset(p.label)}
                    className={cn(
                      "px-2.5 py-1 text-xs rounded-sm transition-colors",
                      timePreset === p.label
                        ? "bg-background text-foreground shadow-sm"
                        : "text-muted-foreground hover:text-foreground"
                    )}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            ) : (
              <div className="flex items-center gap-2">
                <DateTimeInput
                  value={customGte}
                  onChange={setCustomGte}
                  aria-label="From (dd-mm-yyyy HH:mm)"
                  className="px-2 py-1.5 text-xs rounded-md border bg-background"
                />
                <span className="text-xs text-muted-foreground">to</span>
                <DateTimeInput
                  value={customLte}
                  onChange={setCustomLte}
                  aria-label="To (dd-mm-yyyy HH:mm)"
                  className="px-2 py-1.5 text-xs rounded-md border bg-background"
                />
              </div>
            )}
          </div>
        </div>
        )}

        {/* Table Interval (R-09 only) */}
        {reportType === "R-09" && (
          <div>
            <label className="text-sm font-medium mb-2 block">Table Interval</label>
            <div className="flex flex-wrap gap-1 bg-muted rounded-md p-1">
              {TABLE_INTERVALS.map((ti) => (
                <button
                  key={ti.value}
                  onClick={() => setTableInterval(ti.value)}
                  className={cn(
                    "px-2.5 py-1 text-xs rounded-sm transition-colors",
                    tableInterval === ti.value
                      ? "bg-background text-foreground shadow-sm"
                      : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  {ti.label}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* SLA Thresholds (R-04 only) */}
        {reportType === "R-04" && (
          <div>
            <label className="text-sm font-medium mb-2 block">SLA Thresholds</label>
            <p className="text-xs text-muted-foreground mb-2">
              A link is marked <span className="font-medium">Breached</span> when a measured value exceeds its type&apos;s ceiling.
            </p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              {(["wan", "mpls"] as const).map((lt) => (
                <div key={lt} className="border rounded-md p-3 bg-muted/30">
                  <div className="text-xs font-semibold uppercase mb-2">{lt}</div>
                  <div className="space-y-2">
                    {([
                      { k: "latency", label: "Latency (ms)", step: 1 },
                      { k: "jitter", label: "Jitter (ms)", step: 1 },
                      { k: "packet_loss", label: "Packet Loss (%)", step: 0.1 },
                    ] as const).map(({ k, label, step }) => (
                      <div key={k} className="flex items-center justify-between gap-2">
                        <span className="text-xs text-muted-foreground">{label}</span>
                        <input
                          type="number"
                          min={0}
                          step={step}
                          value={slaThresholds[lt][k]}
                          onChange={(e) =>
                            setSlaThresholds((prev) => ({
                              ...prev,
                              [lt]: { ...prev[lt], [k]: e.target.value === "" ? 0 : Number(e.target.value) },
                            }))
                          }
                          className="w-24 px-2 py-1 text-xs rounded-md border bg-background text-right"
                        />
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Availability Window (R-10 only) */}
        {reportType === "R-10" && (
          <div>
            <label className="text-sm font-medium mb-2 block">Availability Window</label>
            <div className="flex flex-wrap gap-1 bg-muted rounded-md p-1">
              {AVAIL_WINDOWS.map((w) => (
                <button
                  key={w.value}
                  onClick={() => setAvailWindow(w.value)}
                  className={cn(
                    "px-2.5 py-1 text-xs rounded-sm transition-colors",
                    availWindow === w.value
                      ? "bg-background text-foreground shadow-sm"
                      : "text-muted-foreground hover:text-foreground"
                  )}
                >
                  {w.label}
                </button>
              ))}
            </div>
            <p className="text-xs text-muted-foreground mt-1">
              Availability is measured over this SLA window, independent of the time range above.
            </p>
          </div>
        )}

        {/* Generate Button */}
        <button
          onClick={handleGenerate}
          disabled={generating || !canGenerateReports}
          className={cn(
            "px-6 py-2.5 rounded-md text-sm font-medium transition-colors",
            generating || !canGenerateReports
              ? "bg-muted text-muted-foreground cursor-not-allowed"
              : "bg-primary text-primary-foreground hover:bg-primary/90"
          )}
        >
          {!canGenerateReports ? "Requires operator+" : generating ? "Generating..." : "Generate Report"}
        </button>

        {/* Active Job Status */}
        {activeStatus && activeStatus.status !== "completed" && (
          <div className="flex items-center gap-2 text-sm">
            <span className="animate-spin">⏳</span>
            <span className="text-muted-foreground">
              Job <code className="text-xs bg-muted px-1 rounded">{activeStatus.job_id.slice(0, 8)}</code> —{" "}
              {statusBadge(activeStatus.status)}
            </span>
          </div>
        )}
      </div>

      {/* ── Report History ─────────────────────────────── */}
      <div className="bg-card border rounded-lg p-6 space-y-4">
        <h2 className="text-lg font-semibold">Report History</h2>

        {jobs.length === 0 ? (
          <p className="text-sm text-muted-foreground">No reports generated yet.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b text-left">
                  <th className="py-2 pr-3 font-medium">Job</th>
                  <th className="py-2 pr-3 font-medium">Type</th>
                  <th className="py-2 pr-3 font-medium">Format</th>
                  <th className="py-2 pr-3 font-medium">Status</th>
                  <th className="py-2 pr-3 font-medium">Size</th>
                  <th className="py-2 pr-3 font-medium">Created</th>
                  <th className="py-2 pr-3 font-medium">Actions</th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((job) => (
                  <tr key={job.job_id} className="border-b last:border-0 hover:bg-muted/30">
                    <td className="py-2 pr-3">
                      <code className="text-xs bg-muted px-1 rounded">{job.job_id.slice(0, 8)}</code>
                    </td>
                    <td className="py-2 pr-3 text-xs">{job.report_type}</td>
                    <td className="py-2 pr-3 text-xs uppercase">{job.output_format}</td>
                    <td className="py-2 pr-3">{statusBadge(job.status)}</td>
                    <td className="py-2 pr-3 text-xs text-muted-foreground">{formatBytes(job.file_size_bytes)}</td>
                    <td className="py-2 pr-3 text-xs text-muted-foreground">{formatDate(job.created_at)}</td>
                    <td className="py-2 pr-3">
                      <div className="flex gap-1">
                        {isExpired(job) ? (
                          <div className="flex flex-col gap-0.5">
                            <span className="text-xs text-orange-500 font-medium">Expired</span>
                            {job.expires_at && (
                              <span className="text-[10px] text-muted-foreground">since {formatDate(job.expires_at)}</span>
                            )}
                          </div>
                        ) : isFileLost(job) ? (
                          <div className="flex flex-col gap-0.5">
                            <span className="text-xs text-yellow-500 font-medium">File Unavailable</span>
                            <span className="text-[10px] text-muted-foreground">expires {formatDate(job.expires_at)}</span>
                          </div>
                        ) : job.status === "completed" && canGenerateReports ? (
                          <>
                            <button
                              onClick={() => handleDownload(job)}
                              className="px-2 py-1 text-xs rounded bg-emerald-500/10 text-emerald-600 hover:bg-emerald-500/20"
                            >
                              Download
                            </button>
                            {job.output_format === "html" && (
                              <button
                                onClick={async () => {
                                  try {
                                    const tk = getAccessToken();
                                    const res = await fetch(`/api/v1/reports/preview/${job.job_id}`, {
                                      headers: tk ? { Authorization: `Bearer ${tk}` } : {},
                                      credentials: "include",
                                    });
                                    if (!res.ok) throw new Error("Report expired or unavailable" + (res.status === 404 ? " (expired)" : ` (HTTP ${res.status})`));
                                    const blob = await res.blob();
                                    const blobUrl = URL.createObjectURL(blob);
                                    window.open(blobUrl, "_blank");
                                  } catch (e) {
                                    alert("Preview unavailable: " + (e instanceof Error ? e.message : "Unknown error"));
                                  }
                                }}
                                className="px-2 py-1 text-xs rounded bg-blue-500/10 text-blue-600 hover:bg-blue-500/20"
                              >
                                Preview
                              </button>
                            )}
                            <button
                              onClick={() => {
                                const next = distJobId === job.job_id ? null : job.job_id;
                                setDistJobId(next);
                              }}
                              className="px-2 py-1 text-xs rounded bg-blue-500/10 text-blue-600 hover:bg-blue-500/20"
                            >
                              Distribute
                            </button>
                          </>
                        ) : job.status === "completed" && !canGenerateReports ? (
                          <span className="text-[11px] text-muted-foreground">—</span>
                        ) : job.status === "failed" && job.error_message ? (
                          <span className="text-xs text-red-500 truncate max-w-[120px]" title={job.error_message}>
                            {job.error_message.slice(0, 40)}
                          </span>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* ── Distribute Modal ──────────────────────────────── */}
      {distJobId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50">
          <ErrorBoundary variant="panel">
          <div className="bg-card border rounded-lg p-6 w-full max-w-md mx-4 space-y-4 shadow-xl">
            <h2 className="text-lg font-semibold">
              Distribute Report <code className="text-xs bg-muted px-1 rounded">{distJobId.slice(0, 8)}</code>
            </h2>

            <div>
              <label className="text-sm font-medium mb-2 block">Channels</label>
              <div className="flex flex-wrap gap-2">
                {CHANNELS.map((ch) => (
                  <button
                    key={ch.id}
                    onClick={() =>
                      setDistChannels((prev) =>
                        prev.includes(ch.id) ? prev.filter((c) => c !== ch.id) : [...prev, ch.id]
                      )
                    }
                    className={cn(
                      "px-3 py-1.5 rounded-md border text-sm transition-colors",
                      distChannels.includes(ch.id)
                        ? "border-primary bg-primary/10 text-primary"
                        : "border-border hover:bg-muted"
                    )}
                  >
                    {ch.icon} {ch.label}
                  </button>
                ))}
              </div>
            </div>

            {distChannels.includes("email") && (
              <div>
                <label className="text-sm font-medium mb-1 block">Recipient Email</label>
                <input
                  type="email"
                  value={distEmail}
                  onChange={(e) => setDistEmail(e.target.value)}
                  placeholder="user@example.com"
                  className="px-3 py-2 rounded-md border bg-background text-sm w-full"
                />
              </div>
            )}

            {distChannels.includes("whatsapp") && (
              <div>
                <label className="text-sm font-medium mb-1 block">Recipient Phone</label>
                <input
                  type="tel"
                  value={distPhone}
                  onChange={(e) => setDistPhone(e.target.value)}
                  placeholder="+628****7890"
                  className="px-3 py-2 rounded-md border bg-background text-sm w-full"
                />
              </div>
            )}

            <div className="flex gap-3 justify-end">
              <button
                onClick={() => {
                  setDistJobId(null);
                  setDistChannels([]);
                }}
                className="px-4 py-2 rounded-md border text-sm hover:bg-muted"
              >
                Cancel
              </button>
              <button
                onClick={() => {
                  const job = jobs.find((j) => j.job_id === distJobId);
                  if (job) handleDistribute(job);
                }}
                disabled={distChannels.length === 0}
                className={cn(
                  "px-6 py-2 rounded-md text-sm font-medium transition-colors",
                  distChannels.length === 0
                    ? "bg-muted text-muted-foreground cursor-not-allowed"
                    : "bg-primary text-primary-foreground hover:bg-primary/90"
                )}
              >
                Send Report
              </button>
            </div>
          </div>
          </ErrorBoundary>
        </div>
      )}

      {/* ── Distribute Status Toast ───────────────────────── */}
      {distStatus && (
        <div
          className={cn(
            "fixed bottom-4 right-4 z-50 max-w-sm px-4 py-3 rounded-lg shadow-lg text-sm flex items-center gap-3",
            distStatus.ok
              ? "bg-green-50 border border-green-200 text-green-800 dark:bg-green-950 dark:border-green-800 dark:text-green-200"
              : "bg-red-50 border border-red-200 text-red-800 dark:bg-red-950 dark:border-red-800 dark:text-red-200"
          )}
        >
          <span>{distStatus.ok ? "✅" : "❌"}</span>
          <span className="flex-1">{distStatus.msg}</span>
          <button onClick={() => setDistStatus(null)} className="font-bold hover:opacity-70">
            ×
          </button>
        </div>
      )}
      {/* ── 24h Warning Dialog ──────────────────────────── */}
      {showWarning && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50">
          <div className="bg-card border rounded-lg p-6 max-w-md mx-4 space-y-4 shadow-xl">
            <h3 className="text-lg font-semibold text-destructive">⚠️ Warning</h3>
            <p className="text-sm text-muted-foreground">
              Querying data beyond 24 hours may cause high resource usage on OpenSearch.
              Do you want to continue?
            </p>
            <div className="flex gap-3 justify-end">
              <button
                onClick={() => setShowWarning(false)}
                className="px-4 py-2 rounded-md border text-sm hover:bg-muted"
              >
                Cancel
              </button>
              <button
                onClick={() => {
                  const { gte, lte } = getTimeRange();
                  doGenerate(gte, lte);
                }}
                className="px-4 py-2 rounded-md bg-destructive text-destructive-foreground text-sm hover:bg-destructive/90"
              >
                Continue Anyway
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
