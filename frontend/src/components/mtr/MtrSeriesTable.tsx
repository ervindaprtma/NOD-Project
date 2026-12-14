"use client";

import { useMemo, useState, type MouseEvent } from "react";
import { apiFetch } from "@/lib/api";
import { cn } from "@/lib/utils";
import type { MtrSeries } from "./types";
import { HOP_DOT, NOTE_TONE, STATUS_RANK, STATUS_STYLE, fmtAge, fmtMs, fmtPct, probeLabel, statusNote } from "./types";

export type MtrView = "table" | "map";

// Filter bar shared by the Table and Map views (plan §1.2): search, source site, group, view.
export function MtrToolbar({
  sites, groups, search, site, group, view, shown, total,
  onSearch, onSite, onGroup, onView,
}: {
  sites: string[];
  groups: string[];
  search: string;
  site: string;
  group: string;
  view: MtrView;
  shown: number;
  total: number;
  onSearch: (v: string) => void;
  onSite: (v: string) => void;
  onGroup: (v: string) => void;
  onView: (v: MtrView) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 mb-3">
      <input
        value={search}
        onChange={(e) => onSearch(e.target.value)}
        placeholder="Search path, target or IP…"
        className="px-2.5 py-1 text-xs rounded-md border border-border bg-background w-56"
      />
      <div className="inline-flex rounded-md border border-border overflow-hidden text-xs">
        {["all", ...sites].map((s) => (
          <button
            key={s}
            onClick={() => onSite(s)}
            className={`px-3 py-1 transition ${site === s ? "bg-foreground text-background" : "hover:bg-muted/50"}`}
          >
            {s === "all" ? "All" : s}
          </button>
        ))}
      </div>
      <select
        value={group}
        onChange={(e) => onGroup(e.target.value)}
        aria-label="Group"
        className="h-7 px-2 text-xs rounded-md border border-border bg-background text-muted-foreground"
      >
        <option value="all">All groups</option>
        {groups.map((g) => <option key={g} value={g}>{g}</option>)}
      </select>
      <div className="inline-flex rounded-md border border-border overflow-hidden text-xs">
        {(["table", "map"] as const).map((v) => (
          <button
            key={v}
            onClick={() => onView(v)}
            className={`px-3 py-1 transition ${view === v ? "bg-foreground text-background" : "hover:bg-muted/50"}`}
          >
            {v === "table" ? "Table" : "Map"}
          </button>
        ))}
      </div>
      <span className="ml-auto text-xs text-muted-foreground">
        {shown} of {total} paths · runs every 60 s
      </span>
    </div>
  );
}

// Path list (plan §1.2): Ping Monitor table markup, grouped by source site, with the Alerts-page
// admin controls (row checkboxes, bulk Enable / Disable / Delete, ON/OFF pill, Edit / Del).
export function MtrSeriesTable({
  series,
  isAdmin,
  onSelect,
  onEdit,
  onChanged,
}: {
  series: MtrSeries[];
  isAdmin: boolean;
  onSelect: (id: string) => void;
  onEdit: (s: MtrSeries) => void;
  onChanged: () => void;
}) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [bulkBusy, setBulkBusy] = useState(false);
  const cols = isAdmin ? 13 : 10;

  const grouped = useMemo(() => {
    const bySite = new Map<string, MtrSeries[]>();
    for (const s of series) bySite.set(s.source_site, [...(bySite.get(s.source_site) ?? []), s]);
    return [...bySite.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([site, rows]) => [site, rows.sort(worstFirst)] as const);
  }, [series]);

  const visibleIds = series.map((s) => s.id);
  const selected = series.filter((s) => selectedIds.has(s.id));
  const toggleSelect = (id: string) =>
    setSelectedIds((prev) => { const n = new Set(prev); n.has(id) ? n.delete(id) : n.add(id); return n; });
  const toggleSelectAll = () =>
    setSelectedIds(selected.length === visibleIds.length ? new Set() : new Set(visibleIds));

  const patch = (id: string, body: object) =>
    apiFetch(`/api/v1/mtr/series/${id}`, { method: "PATCH", body: JSON.stringify(body) });
  const remove = (id: string) => apiFetch(`/api/v1/mtr/series/${id}`, { method: "DELETE" });

  async function toggleSeries(s: MtrSeries) {
    try { await patch(s.id, { enabled: !s.enabled }); onChanged(); }
    catch (e: unknown) { alert(`Failed: ${(e as Error).message}`); }
  }

  async function deleteSeries(s: MtrSeries) {
    if (!confirm(`Delete MTR path "${s.display_name}"?`)) return;
    try { await remove(s.id); onChanged(); }
    catch (e: unknown) { alert(`Failed: ${(e as Error).message}`); }
  }

  async function bulkSetEnabled(enabled: boolean) {
    const todo = selected.filter((s) => s.enabled !== enabled);
    if (todo.length === 0) return;
    setBulkBusy(true);
    try { await Promise.all(todo.map((s) => patch(s.id, { enabled }))); onChanged(); }
    catch (e: unknown) { alert(`Failed: ${(e as Error).message}`); }
    finally { setBulkBusy(false); }
  }

  async function bulkDelete() {
    if (selected.length === 0 || !confirm(`Delete ${selected.length} selected MTR path(s)? This cannot be undone.`)) return;
    setBulkBusy(true);
    try { await Promise.all(selected.map((s) => remove(s.id))); setSelectedIds(new Set()); onChanged(); }
    catch (e: unknown) { alert(`Failed: ${(e as Error).message}`); }
    finally { setBulkBusy(false); }
  }

  return (
    <div>
      {isAdmin ? (
        <div className="flex flex-wrap items-center gap-2 mb-2">
          <span className="text-xs text-muted-foreground mr-1">
            {selected.length > 0 ? `${selected.length} selected` : "No rows selected"}
          </span>
          <button onClick={() => bulkSetEnabled(true)} disabled={bulkBusy || selected.length === 0}
            className="px-2.5 py-1 text-xs rounded border bg-background hover:bg-muted disabled:opacity-40">Enable</button>
          <button onClick={() => bulkSetEnabled(false)} disabled={bulkBusy || selected.length === 0}
            className="px-2.5 py-1 text-xs rounded border bg-background hover:bg-muted disabled:opacity-40">Disable</button>
          <button onClick={bulkDelete} disabled={bulkBusy || selected.length === 0}
            className="px-2.5 py-1 text-xs rounded border border-red-200 text-red-600 hover:bg-red-50 dark:hover:bg-red-950/20 disabled:opacity-40">Delete</button>
          {bulkBusy ? <span className="text-xs text-muted-foreground">working…</span> : null}
        </div>
      ) : null}

      <div className="rounded-md border border-border overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="bg-muted/40 text-muted-foreground">
            <tr>
              {isAdmin ? (
                <th className="w-8 px-3 py-2 text-center">
                  <input type="checkbox" aria-label="Select all paths"
                    checked={visibleIds.length > 0 && selected.length === visibleIds.length}
                    ref={(el) => { if (el) el.indeterminate = selected.length > 0 && selected.length < visibleIds.length; }}
                    onChange={toggleSelectAll} className="cursor-pointer" />
                </th>
              ) : null}
              <th className="text-left px-3 py-2 font-medium">Path (label · target)</th>
              <th className="text-left px-3 py-2 font-medium">Probe</th>
              <th className="text-left px-3 py-2 font-medium">Uplink · expected</th>
              <th className="text-left px-3 py-2 font-medium">Status</th>
              <th className="text-left px-3 py-2 font-medium">Route · AS path</th>
              <th className="text-right px-3 py-2 font-medium">Hops</th>
              <th className="text-right px-3 py-2 font-medium">Latency</th>
              <th className="text-right px-3 py-2 font-medium">Loss</th>
              <th className="text-right px-3 py-2 font-medium">Changes 24h</th>
              <th className="text-right px-3 py-2 font-medium">Seen</th>
              {isAdmin ? (
                <>
                  <th className="text-center px-3 py-2 font-medium">Enabled</th>
                  <th className="text-right px-3 py-2 font-medium">Actions</th>
                </>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {grouped.map(([site, rows]) => (
              <SiteRows
                key={site}
                site={site}
                rows={rows}
                cols={cols}
                isAdmin={isAdmin}
                selectedIds={selectedIds}
                collapsed={!!collapsed[site]}
                toggle={() => setCollapsed((c) => ({ ...c, [site]: !c[site] }))}
                onSelect={onSelect}
                onToggleSelect={toggleSelect}
                onToggleEnabled={toggleSeries}
                onEdit={onEdit}
                onDelete={deleteSeries}
              />
            ))}
            {grouped.length === 0 ? (
              <tr>
                <td colSpan={cols} className="px-3 py-6 text-center text-muted-foreground">No paths match.</td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function worstFirst(a: MtrSeries, b: MtrSeries): number {
  return (
    STATUS_RANK[a.status] - STATUS_RANK[b.status] ||
    (b.quality.loss_pct ?? 0) - (a.quality.loss_pct ?? 0) ||
    (b.quality.avg_ms ?? 0) - (a.quality.avg_ms ?? 0)
  );
}

// Uplink cell + label marker (plan §1.6): Failover is a marker, never a status.
export function uplinkOf(s: MtrSeries): { text: string; sub: string; tone: "warn" | "muted" | "" } {
  if (s.analysis?.egress_filtered) return { text: "unknown", sub: "egress hop filtered", tone: "muted" };
  const isp = s.latest?.isp;
  if (!isp) return { text: s.latest ? "no ISP hop" : "—", sub: s.latest ? "private only" : "", tone: "muted" };
  if (s.failover_isp) return { text: `${s.failover_isp} ≠ ${s.expect_isp}`, sub: `failover · expected ${s.expect_isp}`, tone: "warn" };
  if (!s.expect_isp) return { text: isp, sub: "no expected ISP", tone: "" };
  return { text: isp, sub: s.latest?.isp_match ? `expected ${s.expect_isp} ✓` : `expected ${s.expect_isp}`, tone: "" };
}

export function LabelMarker({ s }: { s: MtrSeries }) {
  if (s.flapping) {
    return (
      <span className="inline-flex items-center px-1.5 py-0 rounded-full text-[11px] font-medium badge-warning"
        title="3 or more path switches in the last 30 minutes">
        ⇋ Path unstable
      </span>
    );
  }
  if (s.failover_isp) {
    return (
      <span className="inline-flex items-center px-1.5 py-0 rounded-full text-[11px] font-medium badge-warning">
        ⇄ Failover → {s.failover_isp}
      </span>
    );
  }
  if (s.analysis?.egress_filtered) {
    return (
      <span className="inline-flex items-center px-1.5 py-0 rounded-full text-[11px] font-medium badge-neutral">
        ⊘ egress hop filtered
      </span>
    );
  }
  return null;
}

// Route strip: one dot per hop of the latest run; the silent tail of an unreached run collapses
// into "···" followed by the unreached target.
export function RouteStrip({ s }: { s: MtrSeries }) {
  const hops = s.analysis?.hops ?? [];
  const shown = hops.filter((h) => h.state !== "after_break");
  const unreached = s.latest?.reached === false;
  if (!hops.length) return <span className="text-muted-foreground">—</span>;
  return (
    <span className="inline-flex items-center gap-[3px]" aria-label={`${hops.length} hops`}>
      {shown.map((h) => (
        <span key={h.number} title={`hop ${h.number} · ${h.ip ?? "no reply"}`}
          className={cn("inline-block w-2 h-2 rounded-full", HOP_DOT[h.state])} />
      ))}
      {unreached ? (
        <>
          <span className="text-[10px] text-muted-foreground leading-none">···</span>
          <span className="inline-block w-2 h-2 rounded-[2px] border border-red-500" title="target not reached" />
        </>
      ) : null}
    </span>
  );
}

function SiteRows({
  site, rows, cols, isAdmin, selectedIds, collapsed, toggle,
  onSelect, onToggleSelect, onToggleEnabled, onEdit, onDelete,
}: {
  site: string;
  rows: MtrSeries[];
  cols: number;
  isAdmin: boolean;
  selectedIds: Set<string>;
  collapsed: boolean;
  toggle: () => void;
  onSelect: (id: string) => void;
  onToggleSelect: (id: string) => void;
  onToggleEnabled: (s: MtrSeries) => void;
  onEdit: (s: MtrSeries) => void;
  onDelete: (s: MtrSeries) => void;
}) {
  const stop = (e: MouseEvent) => e.stopPropagation();
  const probes = [...new Set(rows.map((r) => r.source_name))].join(", ");
  return (
    <>
      <tr className="bg-muted/20 border-t border-border cursor-pointer" onClick={toggle}>
        <td colSpan={cols} className="px-3 py-1.5 font-semibold">
          {collapsed ? "▸" : "▾"} {site}{" "}
          <span className="text-muted-foreground font-normal">· {probes} → {rows[0].cluster.toUpperCase()} cluster ({rows.length})</span>
        </td>
      </tr>
      {collapsed
        ? null
        : rows.map((s) => {
            const st = STATUS_STYLE[s.status];
            const note = statusNote(s);
            const up = uplinkOf(s);
            return (
              <tr
                key={s.id}
                className={cn("border-t border-border hover:bg-muted/30 cursor-pointer", selectedIds.has(s.id) && "bg-primary/5")}
                onClick={() => onSelect(s.id)}
              >
                {isAdmin ? (
                  <td className="px-3 py-1.5 text-center" onClick={stop}>
                    <input type="checkbox" aria-label={`Select ${s.display_name}`}
                      checked={selectedIds.has(s.id)} onChange={() => onToggleSelect(s.id)} className="cursor-pointer" />
                  </td>
                ) : null}
                <td className="px-3 py-1.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className={`inline-block w-2 h-2 rounded-full ${st.dot}`} />
                    <span className="font-medium">{s.display_name}</span>
                    <LabelMarker s={s} />
                  </div>
                  <div className="text-[11px] text-muted-foreground pl-3.5">
                    <span className="font-mono">{s.target_name}{s.latest?.target_ip && s.latest.target_ip !== s.target_name ? ` · ${s.latest.target_ip}` : ""}</span>
                    {s.group_name ? ` · ${s.group_name}` : ""}
                  </div>
                </td>
                <td className="px-3 py-1.5 text-muted-foreground">
                  {probeLabel(s)}{s.tos != null ? <span className="block text-[11px]">ToS {s.tos}</span> : null}
                </td>
                <td className="px-3 py-1.5">
                  <span className={cn(up.tone === "warn" && "text-amber-600 dark:text-amber-400 font-medium", up.tone === "muted" && "text-muted-foreground")}>
                    {up.text}
                  </span>
                  {up.sub ? <div className={cn("text-[11px]", up.tone === "warn" ? "text-amber-600 dark:text-amber-400" : "text-muted-foreground")}>{up.sub}</div> : null}
                </td>
                <td className="px-3 py-1.5">
                  <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${st.badge}`}>{st.label}</span>
                  {note ? <div className={cn("text-[11px] mt-0.5", NOTE_TONE[note.tone])}>{note.text}</div> : null}
                </td>
                <td className="px-3 py-1.5">
                  <RouteStrip s={s} />
                  <div className="font-mono text-[10.5px] text-muted-foreground mt-0.5 truncate max-w-[260px]">{s.latest?.as_path || "—"}</div>
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">
                  {s.latest?.hop_count ?? "—"}
                  {s.latest?.silent_hops ? <span className="text-muted-foreground"> ({s.latest.silent_hops} silent)</span> : null}
                </td>
                <td className={cn("px-3 py-1.5 text-right tabular-nums", s.status === "degraded" && (s.quality.loss_pct ?? 0) === 0 && "text-amber-600 dark:text-amber-400")}>
                  {fmtMs(s.quality.avg_ms)}
                </td>
                <td className={cn("px-3 py-1.5 text-right tabular-nums", s.status === "unreachable" && "text-red-600 dark:text-red-400")}>
                  {fmtPct(s.quality.loss_pct)}
                </td>
                <td className={cn("px-3 py-1.5 text-right tabular-nums", s.changes_24h ? "text-blue-600 dark:text-blue-400 font-medium" : "text-muted-foreground")}
                  title={s.as_changes_24h ? `${s.as_changes_24h} with an AS-path change` : undefined}>
                  {s.changes_24h}{s.as_changes_24h ? <span className="text-[10px]"> ({s.as_changes_24h} AS)</span> : null}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums text-muted-foreground">{fmtAge(s.latest?.ts)}</td>
                {isAdmin ? (
                  <>
                    <td className="px-3 py-1.5 text-center" onClick={stop}>
                      <button
                        onClick={() => onToggleEnabled(s)}
                        className={cn(
                          "inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-medium transition-colors cursor-pointer",
                          s.enabled
                            ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-400"
                            : "bg-muted text-muted-foreground",
                        )}
                      >
                        {s.enabled ? "ON" : "OFF"}
                      </button>
                    </td>
                    <td className="px-3 py-1.5 text-right" onClick={stop}>
                      <div className="flex items-center justify-end gap-1">
                        <button onClick={() => onEdit(s)} className="px-2 py-1 text-[11px] rounded border bg-background hover:bg-muted">Edit</button>
                        <button onClick={() => onDelete(s)}
                          className="px-2 py-1 text-[11px] rounded border border-red-200 text-red-600 hover:bg-red-50 dark:hover:bg-red-950/20">Del</button>
                      </div>
                    </td>
                  </>
                ) : null}
              </tr>
            );
          })}
    </>
  );
}
