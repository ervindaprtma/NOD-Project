"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import useSWR from "swr";
import { hasMinRole, swrFetcher } from "@/lib/api";
import { DEFAULT_REFRESH_MS, REFRESH_INTERVALS } from "@/lib/constants";
import { DegradedBanner } from "@/components/panels/DegradedBanner";
import type { Envelope } from "@/components/network-devices/types";
import type { MtrSeriesList } from "@/components/mtr/types";
import { MtrKpis } from "@/components/mtr/MtrKpis";
import { MtrSeriesTable, MtrToolbar, type MtrView } from "@/components/mtr/MtrSeriesTable";
import { MtrLiveMap } from "@/components/mtr/MtrLiveMap";
import { MtrSeriesDetail } from "@/components/mtr/MtrSeriesDetail";
import { AddSeriesModal } from "@/components/mtr/AddSeriesModal";
import { EditSeriesModal } from "@/components/mtr/EditSeriesModal";

// MTR Monitor (plans/2026-11-25_mtr-path-monitor-plan.md §1). List (Table | Map) → full-page
// detail on one route, like Ping Monitor. URL: ?series=<id> opens detail, ?view=map, ?site=<site>.
export default function MtrMonitorPage() {
  const [seriesId, setSeriesId] = useState<string | null>(null);
  const [view, setView] = useState<MtrView>("table");
  const [site, setSite] = useState("all");
  const [group, setGroup] = useState("all");
  const [search, setSearch] = useState("");
  const [refreshMs, setRefreshMs] = useState(DEFAULT_REFRESH_MS);
  const [showAdd, setShowAdd] = useState(false);
  const [editId, setEditId] = useState<string | null>(null);
  const [isAdmin, setIsAdmin] = useState(false);

  // Hydrate from URL + role after mount (reading them in a useState initializer mismatches SSR).
  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    setSeriesId(p.get("series"));
    if (p.get("view") === "map") setView("map");
    if (p.get("site")) setSite(p.get("site")!);
    setIsAdmin(hasMinRole("admin"));
  }, []);

  const syncUrl = useCallback((patch: Record<string, string | null>) => {
    const p = new URLSearchParams(window.location.search);
    for (const [k, v] of Object.entries(patch)) {
      if (v == null) p.delete(k);
      else p.set(k, v);
    }
    if (!p.get("series")) ["range", "gte_ms", "lte_ms"].forEach((k) => p.delete(k));  // detail-only params
    const qs = p.toString();
    window.history.replaceState(null, "", qs ? `${window.location.pathname}?${qs}` : window.location.pathname);
  }, []);

  const openSeries = (id: string | null) => { setSeriesId(id); syncUrl({ series: id }); };
  const changeView = (v: MtrView) => { setView(v); syncUrl({ view: v === "map" ? "map" : null }); };
  const changeSite = (s: string) => { setSite(s); syncUrl({ site: s === "all" ? null : s }); };

  const { data, error, isLoading, mutate } = useSWR<Envelope<MtrSeriesList>>(
    "/api/v1/mtr/series",
    swrFetcher,
    { refreshInterval: refreshMs },
  );
  const all = useMemo(() => data?.data?.series ?? [], [data]);
  const sites = useMemo(() => [...new Set(all.map((s) => s.source_site))].sort(), [all]);
  const groups = useMemo(() => [...new Set(all.map((s) => s.group_name).filter((g): g is string => !!g))].sort(), [all]);
  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return all.filter((s) =>
      (site === "all" || s.source_site === site) &&
      (group === "all" || s.group_name === group) &&
      (!q || [s.display_name, s.label, s.target_name, s.latest?.target_ip ?? "", s.source_name]
        .some((v) => v.toLowerCase().includes(q))));
  }, [all, site, group, search]);
  const selected = seriesId ? all.find((s) => s.id === seriesId) : undefined;
  const editing = editId ? all.find((s) => s.id === editId) : undefined;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between mb-4">
        <h1 className="text-xl font-semibold">MTR Monitor</h1>
        <div className="flex items-center gap-2">
          {isAdmin && !seriesId ? (
            <button onClick={() => setShowAdd(true)} className="px-3 py-1 text-xs rounded-md bg-primary text-primary-foreground">
              + Add path
            </button>
          ) : null}
          <select
            value={refreshMs}
            onChange={(e) => setRefreshMs(Number(e.target.value))}
            title="Auto-refresh interval"
            className="h-7 px-2 text-xs border border-border/60 dark:border-border/40 rounded-md bg-card text-muted-foreground cursor-pointer shadow-sm dark:shadow-none dark:ring-1 dark:ring-white/20"
          >
            {REFRESH_INTERVALS.map((ri) => (
              <option key={ri.value} value={ri.value}>{ri.label === "Off" ? "⏸ Off" : `↻ ${ri.label}`}</option>
            ))}
          </select>
        </div>
      </div>

      <DegradedBanner metas={[data?.meta]} />

      {seriesId ? (
        isLoading && !data ? (
          <p className="text-sm text-muted-foreground py-8 text-center">Loading path…</p>
        ) : selected ? (
          <MtrSeriesDetail
            key={selected.id}
            series={selected}
            refreshMs={refreshMs}
            isAdmin={isAdmin}
            onBack={() => openSeries(null)}
            onEdit={() => setEditId(selected.id)}
          />
        ) : (
          <div className="py-8 text-center space-y-2">
            <p className="text-sm text-red-500">Path not found.</p>
            <button onClick={() => openSeries(null)} className="text-sm text-muted-foreground hover:text-foreground">← MTR paths</button>
          </div>
        )
      ) : isLoading && !data ? (
        <p className="text-sm text-muted-foreground py-8 text-center">Loading MTR paths…</p>
      ) : error ? (
        <div className="text-center py-8 space-y-2">
          <p className="text-sm text-red-500">Couldn&apos;t load MTR paths.</p>
          <button onClick={() => mutate()} className="text-xs px-3 py-1 rounded-md border border-border hover:bg-muted/50">↻ Retry</button>
        </div>
      ) : all.length === 0 ? (
        <div className="text-center py-8 space-y-2">
          <p className="text-sm text-muted-foreground">
            {isAdmin ? "No MTR paths yet." : "No MTR paths yet. Ask an admin to add some."}
          </p>
          {isAdmin ? (
            <button onClick={() => setShowAdd(true)} className="px-3 py-1 text-xs rounded-md bg-primary text-primary-foreground">+ Add path</button>
          ) : null}
        </div>
      ) : (
        <>
          <MtrKpis series={visible} />
          <MtrToolbar
            sites={sites} groups={groups} search={search} site={site} group={group} view={view}
            shown={visible.length} total={all.length}
            onSearch={setSearch} onSite={changeSite} onGroup={setGroup} onView={changeView}
          />
          {view === "table" ? (
            <MtrSeriesTable
              series={visible}
              isAdmin={isAdmin}
              onSelect={(id) => openSeries(id)}
              onEdit={(s) => setEditId(s.id)}
              onChanged={() => mutate()}
            />
          ) : (
            <MtrLiveMap series={visible} onSelect={(id) => openSeries(id)} />
          )}
          <p className="text-xs text-muted-foreground border-t border-border pt-3">
            Status comes from the end-to-end result only (last hop). Loss on a middle hop while the target is reached is the
            router&apos;s own rate limit: shown as information, never counted as loss. The break point is named from the
            collector&apos;s hop.net tag. Only admin-curated, enabled paths are read.
          </p>
        </>
      )}

      {showAdd ? <AddSeriesModal onClose={() => setShowAdd(false)} onAdded={() => mutate()} /> : null}
      {editing ? (
        <EditSeriesModal
          series={editing}
          onClose={() => setEditId(null)}
          onSaved={() => mutate()}
          onDeleted={() => {
            setEditId(null);
            if (seriesId === editing.id) openSeries(null);
            mutate();
          }}
        />
      ) : null}
    </div>
  );
}
