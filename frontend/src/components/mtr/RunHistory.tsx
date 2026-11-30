"use client";

import { Fragment, useEffect, useState } from "react";
import { apiFetch, getErrorMessage } from "@/lib/api";
import { cn } from "@/lib/utils";
import { formatDateTime } from "@/lib/constants";
import type { Envelope } from "@/components/network-devices/types";
import type { MtrAnalysis, MtrEvent, MtrRun, MtrRunsPage } from "./types";
import { fmtMs, fmtPct } from "./types";
import { HopTable } from "./HopTable";

type Filter = "all" | "unreached" | "loss" | "isp";

// Run history (plan §2.1): one row per run, newest first, 50 per page via search_after.
// Row expand → that run's hop table ("what did the path look like at 03:20").
export function RunHistory({ seriesId, gteMs, lteMs, variantColor, events, pathHash }: {
  seriesId: string;
  gteMs: number;
  lteMs: number;
  variantColor: (hash: string | null) => string;
  events: MtrEvent[];
  pathHash: string | null;   // focused path variant: only its runs
}) {
  // "Changed" column: the run where a confirmed change was first seen / confirmed.
  const eventOf = new Map<string, string>();
  for (const e of events.filter((x) => x.kind === "change")) {
    if (e.first_run_id) eventOf.set(e.first_run_id, "new path first seen");
    if (e.confirm_run_id) eventOf.set(e.confirm_run_id, `change confirmed (5/5)${e.asn_changed ? " · AS path" : ""}`);
  }
  const [runs, setRuns] = useState<MtrRun[]>([]);
  const [next, setNext] = useState<[number, string] | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [open, setOpen] = useState<string | null>(null);
  const [hops, setHops] = useState<Record<string, MtrAnalysis | "loading" | "error">>({});

  async function load(cursor: [number, string] | null) {
    setLoading(true);
    setErr(null);
    try {
      const qs = new URLSearchParams({ gte_ms: String(gteMs), lte_ms: String(lteMs) });
      if (cursor) { qs.set("after_ts", String(cursor[0])); qs.set("after_id", cursor[1]); }
      if (pathHash) qs.set("path_hash", pathHash);
      const res = await apiFetch<Envelope<MtrRunsPage>>(`/api/v1/mtr/series/${seriesId}/runs?${qs}`);
      setRuns((prev) => (cursor ? [...prev, ...res.data.runs] : res.data.runs));
      setNext(res.data.next);
    } catch (e) {
      setErr(getErrorMessage(e));
    } finally {
      setLoading(false);
    }
  }

  // A new range starts the history over.
  useEffect(() => {
    setOpen(null);
    load(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seriesId, gteMs, lteMs, pathHash]);

  async function toggle(run: MtrRun) {
    if (open === run.run_id) { setOpen(null); return; }
    setOpen(run.run_id);
    if (hops[run.run_id] && hops[run.run_id] !== "error") return;
    setHops((h) => ({ ...h, [run.run_id]: "loading" }));
    try {
      const ts = new Date(run.ts).getTime();
      const res = await apiFetch<Envelope<MtrAnalysis>>(`/api/v1/mtr/series/${seriesId}/runs/${run.run_id}/hops?ts_ms=${ts}`);
      setHops((h) => ({ ...h, [run.run_id]: res.data }));
    } catch {
      setHops((h) => ({ ...h, [run.run_id]: "error" }));
    }
  }

  const shown = runs.filter((r) =>
    filter === "all" ? true
      : filter === "unreached" ? r.reached === false
        : filter === "loss" ? (r.loss_pct ?? 0) > 0
          : r.isp_match === false);

  return (
    <div className="bg-card border rounded-lg p-4">
      <div className="flex flex-wrap items-center gap-2 mb-3">
        <h3 className="text-sm font-semibold">Run history{pathHash ? <span className="font-normal text-muted-foreground"> · variant <span className="font-mono">{pathHash}</span></span> : null}</h3>
        <span className="text-[11px] text-muted-foreground">one row per run · click a row for its hops</span>
        <div className="ml-auto inline-flex rounded-md border border-border overflow-hidden text-xs">
          {([["all", "All"], ["unreached", "Unreached"], ["loss", "With loss"], ["isp", "Other ISP"]] as const).map(([k, l]) => (
            <button key={k} onClick={() => setFilter(k)}
              className={`px-3 py-1 transition ${filter === k ? "bg-foreground text-background" : "hover:bg-muted/50"}`}>{l}</button>
          ))}
        </div>
      </div>
      <div className="rounded-md border border-border overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="bg-muted/40 text-muted-foreground">
            <tr>
              <th className="text-left px-3 py-2 font-medium">Time (WIB)</th>
              <th className="text-left px-3 py-2 font-medium">run_id</th>
              <th className="text-left px-3 py-2 font-medium">Reached</th>
              <th className="text-right px-3 py-2 font-medium">Loss</th>
              <th className="text-right px-3 py-2 font-medium">Avg</th>
              <th className="text-right px-3 py-2 font-medium">Worst</th>
              <th className="text-right px-3 py-2 font-medium">Jitter</th>
              <th className="text-right px-3 py-2 font-medium">Hops</th>
              <th className="text-left px-3 py-2 font-medium">Uplink</th>
              <th className="text-left px-3 py-2 font-medium">Path</th>
              <th className="text-left px-3 py-2 font-medium">AS path</th>
              <th className="text-left px-3 py-2 font-medium">Event</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((r) => {
              const h = hops[r.run_id];
              return (
                <Fragment key={r.run_id}>
                  <tr onClick={() => toggle(r)}
                    className={cn("border-t border-border cursor-pointer hover:bg-muted/30", open === r.run_id && "bg-primary/5")}>
                    <td className="px-3 py-1.5 tabular-nums whitespace-nowrap">
                      {open === r.run_id ? "▾" : "▸"} {formatDateTime(r.ts, { seconds: true, timeZone: "Asia/Jakarta" })}
                    </td>
                    <td className="px-3 py-1.5 font-mono text-muted-foreground">{r.run_id}</td>
                    <td className={cn("px-3 py-1.5", r.reached === false && "text-red-600 dark:text-red-400 font-medium")}>
                      {r.reached ? "yes" : "no"}
                    </td>
                    <td className={cn("px-3 py-1.5 text-right tabular-nums", (r.loss_pct ?? 0) > 0 && "text-amber-600 dark:text-amber-400")}>
                      {fmtPct(r.loss_pct)}
                    </td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(r.avg_ms)}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(r.worst_ms)}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(r.jitter_ms)}</td>
                    <td className="px-3 py-1.5 text-right tabular-nums">
                      {r.hop_count ?? "—"}{r.silent_hops ? <span className="text-muted-foreground"> ({r.silent_hops})</span> : null}
                    </td>
                    <td className={cn("px-3 py-1.5", r.isp_match === false && "text-amber-600 dark:text-amber-400 font-medium")}>
                      {r.isp ?? "—"}{r.isp_match === true ? <span className="text-emerald-600 dark:text-emerald-400"> ✓</span> : null}
                    </td>
                    <td className="px-3 py-1.5 whitespace-nowrap">
                      <span className="inline-block w-2 h-2 rounded-full mr-1.5 align-middle" style={{ backgroundColor: variantColor(r.path_hash) }} />
                      <span className="font-mono text-muted-foreground">{r.path_hash ?? "—"}</span>
                    </td>
                    <td className="px-3 py-1.5 font-mono text-muted-foreground truncate max-w-[240px]">{r.as_path ?? "—"}</td>
                    <td className="px-3 py-1.5 whitespace-nowrap text-blue-600 dark:text-blue-400 font-medium">{eventOf.get(r.run_id) ?? ""}</td>
                  </tr>
                  {open === r.run_id ? (
                    <tr className="border-t border-border">
                      <td colSpan={12} className="px-3 py-2 bg-muted/10">
                        {h === "loading" || h === undefined ? (
                          <p className="text-xs text-muted-foreground py-3 text-center">Loading hops…</p>
                        ) : h === "error" ? (
                          <p className="text-xs text-red-500 py-3 text-center">Couldn&apos;t load hops.</p>
                        ) : (
                          <HopTable hops={h.hops} />
                        )}
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
            {!loading && shown.length === 0 ? (
              <tr><td colSpan={12} className="px-3 py-6 text-center text-muted-foreground">
                {runs.length ? "No runs match the filter." : "No runs in this range."}
              </td></tr>
            ) : null}
          </tbody>
        </table>
      </div>
      <div className="flex items-center justify-between mt-2">
        <span className="text-[11px] text-muted-foreground">{runs.length} runs loaded{filter !== "all" ? ` · ${shown.length} shown` : ""}</span>
        {err ? <span className="text-xs text-red-500">{err}</span> : null}
        {next ? (
          <button onClick={() => load(next)} disabled={loading}
            className="px-2.5 py-1 text-xs rounded border bg-background hover:bg-muted disabled:opacity-40">
            {loading ? "Loading…" : "Load 50 more"}
          </button>
        ) : loading ? <span className="text-xs text-muted-foreground">Loading…</span> : null}
      </div>
    </div>
  );
}
