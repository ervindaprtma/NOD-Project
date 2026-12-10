"use client";

import { useState } from "react";
import useSWR from "swr";
import { swrFetcher } from "@/lib/api";
import { cn } from "@/lib/utils";
import { formatDateTime } from "@/lib/constants";
import type { Envelope } from "@/components/network-devices/types";
import type { MtrEvent, MtrEventsPage } from "./types";

const PAGE = 25;
const wib = (iso: string | null) => (iso ? formatDateTime(iso, { timeZone: "Asia/Jakarta" }) : "—");

function lasted(e: MtrEvent): string {
  if (!e.ended_at) return "ongoing";
  const start = new Date(e.confirmed_at ?? e.detected_at).getTime();
  const m = Math.max(0, Math.round((new Date(e.ended_at).getTime() - start) / 60_000));
  return m < 60 ? `${m}m` : m < 1440 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${Math.floor(m / 1440)}d ${Math.floor((m % 1440) / 60)}h`;
}

// One path, from → to, with the hops that changed highlighted (silent hops shown as "*").
function PathDiff({ path, changed }: { path: string[] | null; changed: number[] }) {
  if (!path?.length) return <span className="text-muted-foreground">—</span>;
  return (
    <span className="font-mono text-[10.5px]">
      {path.map((ip, i) => (
        <span key={i}>
          {i > 0 ? <span className="text-muted-foreground"> › </span> : null}
          <span className={cn(changed.includes(i + 1) ? "text-blue-600 dark:text-blue-400 font-semibold" : "text-muted-foreground")}>
            {ip === "T" ? "target" : ip}
          </span>
        </span>
      ))}
    </span>
  );
}

// Path change log (plan §2.2): every confirmed change and flapping period, newest first, paged.
export function ChangeLog({ seriesId, refreshMs }: { seriesId: string; refreshMs: number }) {
  const [offset, setOffset] = useState(0);
  const { data, isLoading } = useSWR<Envelope<MtrEventsPage>>(
    `/api/v1/mtr/series/${seriesId}/events?limit=${PAGE}&offset=${offset}`,
    swrFetcher,
    { keepPreviousData: true, refreshInterval: refreshMs },
  );
  const page = data?.data;
  const total = page?.total ?? 0;

  return (
    <div className="bg-card border rounded-lg p-4 mb-4">
      <div className="flex flex-wrap items-center gap-2 mb-3">
        <h3 className="text-sm font-semibold">Path change log</h3>
        <span className="text-[11px] text-muted-foreground">
          confirmed after 5 runs · ECMP, silent hops and target DNS rotation ignored · kept 180 days
        </span>
      </div>
      <div className="rounded-md border border-border overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="bg-muted/40 text-muted-foreground">
            <tr>
              <th className="text-left px-3 py-2 font-medium">Time (WIB)</th>
              <th className="text-left px-3 py-2 font-medium">Event</th>
              <th className="text-left px-3 py-2 font-medium">From → To</th>
              <th className="text-right px-3 py-2 font-medium">Diverges</th>
              <th className="text-left px-3 py-2 font-medium">AS path</th>
              <th className="text-left px-3 py-2 font-medium">Uplink</th>
              <th className="text-right px-3 py-2 font-medium">Lasted</th>
            </tr>
          </thead>
          <tbody>
            {(page?.events ?? []).map((e) => (
              <tr key={e.id} className="border-t border-border align-top">
                <td className="px-3 py-1.5 tabular-nums whitespace-nowrap">
                  {wib(e.confirmed_at ?? e.detected_at)}
                  {e.kind === "change" ? <div className="text-[10px] text-muted-foreground">first seen {wib(e.detected_at)}</div> : null}
                </td>
                <td className="px-3 py-1.5 whitespace-nowrap">
                  {e.kind === "flapping" ? (
                    <span className="inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium badge-warning">
                      ⇋ unstable · {e.switches} switches / 30 min
                    </span>
                  ) : (
                    <span className={cn("inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium",
                      e.asn_changed || e.isp_changed ? "badge-warning" : "badge-info")}>
                      {e.isp_changed ? "uplink change" : e.asn_changed ? "AS-path change" : "IP-level change"}
                    </span>
                  )}
                </td>
                <td className="px-3 py-1.5">
                  {e.kind === "change" ? (
                    <>
                      <div><PathDiff path={e.from_path} changed={e.changed_hops ?? []} /></div>
                      <div><PathDiff path={e.to_path} changed={e.changed_hops ?? []} /></div>
                    </>
                  ) : <span className="text-muted-foreground">changes held while unstable</span>}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">{e.diverge_hop ? `hop ${e.diverge_hop}` : "—"}</td>
                <td className="px-3 py-1.5 font-mono text-[10.5px]">
                  {e.asn_changed ? <><div className="text-muted-foreground">{e.from_as_path}</div><div className="text-blue-600 dark:text-blue-400">{e.to_as_path}</div></>
                    : <span className="text-muted-foreground">{e.to_as_path ?? "—"}</span>}
                </td>
                <td className={cn("px-3 py-1.5", e.isp_changed && "text-amber-600 dark:text-amber-400 font-medium")}>
                  {e.isp_changed ? `${e.from_isp ?? "?"} → ${e.to_isp ?? "?"}` : e.to_isp ?? "—"}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">{lasted(e)}</td>
              </tr>
            ))}
            {!isLoading && total === 0 ? (
              <tr><td colSpan={7} className="px-3 py-6 text-center text-muted-foreground">No path changes recorded yet.</td></tr>
            ) : null}
          </tbody>
        </table>
      </div>
      {total > PAGE ? (
        <div className="flex items-center justify-end gap-2 mt-2 text-xs">
          <span className="text-muted-foreground">{offset + 1}–{Math.min(offset + PAGE, total)} of {total}</span>
          <button onClick={() => setOffset(Math.max(0, offset - PAGE))} disabled={offset === 0}
            className="px-2.5 py-1 rounded border bg-background hover:bg-muted disabled:opacity-40">Newer</button>
          <button onClick={() => setOffset(offset + PAGE)} disabled={offset + PAGE >= total}
            className="px-2.5 py-1 rounded border bg-background hover:bg-muted disabled:opacity-40">Older</button>
        </div>
      ) : null}
    </div>
  );
}
