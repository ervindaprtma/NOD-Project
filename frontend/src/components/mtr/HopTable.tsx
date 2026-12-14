"use client";

import { cn } from "@/lib/utils";
import type { MtrHop } from "./types";
import { HOP_DOT, HOP_NOTE, fmtMs, fmtPct } from "./types";

// Hop table (plan §1.3): one row per hop with the reading-rule note (§1.4). Loss is coloured
// only when it is real (continues to the target); a filtered hop stays muted.
export function HopTable({
  hops,
  selected,
  onSelect,
}: {
  hops: MtrHop[];
  selected?: number | null;
  onSelect?: (n: number) => void;
}) {
  return (
    <div className="rounded-md border border-border overflow-x-auto">
      <table className="w-full text-xs">
        <thead className="bg-muted/40 text-muted-foreground">
          <tr>
            <th className="text-right px-3 py-2 font-medium">#</th>
            <th className="text-left px-3 py-2 font-medium">Host</th>
            <th className="text-left px-3 py-2 font-medium">IP</th>
            <th className="text-left px-3 py-2 font-medium">Net</th>
            <th className="text-left px-3 py-2 font-medium">AS</th>
            <th className="text-left px-3 py-2 font-medium">AS org</th>
            <th className="text-left px-3 py-2 font-medium">Location</th>
            <th className="text-right px-3 py-2 font-medium">Loss</th>
            <th className="text-right px-3 py-2 font-medium">Last</th>
            <th className="text-right px-3 py-2 font-medium">Avg</th>
            <th className="text-right px-3 py-2 font-medium">Best</th>
            <th className="text-right px-3 py-2 font-medium">Worst</th>
            <th className="text-right px-3 py-2 font-medium">StDev</th>
            <th className="text-left px-3 py-2 font-medium">Note</th>
          </tr>
        </thead>
        <tbody>
          {hops.map((h) => {
            const real = h.state === "loss_start" || h.state === "loss";
            return (
              <tr
                key={h.number}
                onClick={onSelect ? () => onSelect(h.number) : undefined}
                className={cn(
                  "border-t border-border",
                  onSelect && "cursor-pointer hover:bg-muted/30",
                  selected === h.number && "bg-primary/5",
                  (h.state === "filtered" || !h.responded) && "text-muted-foreground",
                )}
              >
                <td className="px-3 py-1.5 text-right tabular-nums">
                  <span className={cn("inline-block w-2 h-2 rounded-full mr-1.5", HOP_DOT[h.state])} />
                  {h.number}
                </td>
                <td className="px-3 py-1.5 truncate max-w-[180px]">{h.hostname || ""}</td>
                <td className="px-3 py-1.5 font-mono tabular-nums">{h.ip ?? "???"}</td>
                <td className="px-3 py-1.5">{h.net_type ? `${h.net_type}${h.net_name ? ` · ${h.net_name}` : ""}` : "—"}</td>
                <td className="px-3 py-1.5 font-mono">{h.asn ?? ""}</td>
                <td className="px-3 py-1.5 truncate max-w-[160px]">{h.as_org ?? ""}</td>
                <td className="px-3 py-1.5">{[h.city, h.country_iso].filter(Boolean).join(", ")}</td>
                <td className={cn("px-3 py-1.5 text-right tabular-nums", real && "text-red-600 dark:text-red-400 font-medium")}>
                  {h.responded ? fmtPct(h.loss_pct) : "—"}
                </td>
                <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(h.last_ms)}</td>
                <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(h.avg_ms)}</td>
                <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(h.best_ms)}</td>
                <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(h.worst_ms)}</td>
                <td className="px-3 py-1.5 text-right tabular-nums">{fmtMs(h.stddev_ms)}</td>
                <td className="px-3 py-1.5 text-muted-foreground">{HOP_NOTE[h.state] ?? ""}</td>
              </tr>
            );
          })}
          {hops.length === 0 ? (
            <tr>
              <td colSpan={14} className="px-3 py-6 text-center text-muted-foreground">No hop data for this run.</td>
            </tr>
          ) : null}
        </tbody>
      </table>
    </div>
  );
}
