"use client";

import { cn } from "@/lib/utils";
import type { MtrAnalysis, MtrHop } from "./types";
import { HOP_DOT, HOP_NOTE, buildZones, fmtMs } from "./types";

// Hop map (design "Live path map"): the probe, then one box per zone (site / ISP / transit /
// target, from the collector's hop.net tag and the AS), each listing its hops. Plain flex in
// NOD tokens, no chart library (plan §1.3).
export function HopChain({
  analysis,
  source,
  targetName,
  reached,
  selected,
  onSelect,
}: {
  analysis: MtrAnalysis;
  source: { name: string; site: string };
  targetName: string;
  reached: boolean | null;
  selected?: number | null;
  onSelect?: (n: number) => void;
}) {
  const zones = buildZones(analysis.hops);
  return (
    <div className="flex flex-wrap items-stretch gap-2">
      <div className="rounded-md bg-foreground text-background px-3 py-2 min-w-[110px]">
        <div className="text-[10px] uppercase tracking-wide opacity-70">Probe</div>
        <div className="text-xs font-semibold">{source.name}</div>
        <div className="text-[10px] opacity-70">{source.site}</div>
      </div>
      {zones.map((z) => (
        <div
          key={z.key}
          className={cn(
            "rounded-md border px-2 py-1.5 min-w-0",
            z.kind === "gap" ? "border-dashed border-border bg-transparent" : "border-border bg-muted/20",
          )}
        >
          <div className="text-[11px] font-semibold truncate">{z.label}</div>
          {z.meta ? <div className="text-[10px] text-muted-foreground truncate">{z.meta}</div> : null}
          <div className="flex flex-wrap gap-x-3 gap-y-1 mt-1">
            {z.kind === "gap" ? (
              <span className="text-[11px] text-muted-foreground">{z.hops.length} silent hops</span>
            ) : (
              z.hops.map((h) => (
                <HopNode key={h.number} hop={h} selected={selected === h.number} onSelect={onSelect} />
              ))
            )}
          </div>
        </div>
      ))}
      {!reached ? (
        <div className="rounded-md border border-red-300 dark:border-red-800 px-2 py-1.5">
          <div className="text-[11px] font-semibold text-red-600 dark:text-red-400">✕ Target not reached</div>
          <div className="text-[10px] text-muted-foreground font-mono">{targetName}</div>
        </div>
      ) : null}
    </div>
  );
}

function HopNode({ hop, selected, onSelect }: { hop: MtrHop; selected: boolean; onSelect?: (n: number) => void }) {
  const sub = hop.is_last ? hop.hostname || "target" : hop.hostname || hop.city || "";
  return (
    <button
      type="button"
      onClick={onSelect ? () => onSelect(hop.number) : undefined}
      title={HOP_NOTE[hop.state] ?? undefined}
      className={cn(
        "flex items-start gap-1.5 text-left rounded px-1 -mx-1",
        onSelect ? "hover:bg-muted/50 cursor-pointer" : "cursor-default",
        selected && "bg-primary/10 ring-1 ring-primary/40",
      )}
    >
      <span className="text-[10px] text-muted-foreground tabular-nums w-4 text-right pt-0.5">{hop.number}</span>
      <span className={cn("inline-block w-2 h-2 rounded-full mt-1 shrink-0", HOP_DOT[hop.state])} />
      <span className="min-w-0">
        <span className="block font-mono text-[11px] truncate max-w-[150px]">{hop.ip ?? "???"}</span>
        <span className="block text-[10px] text-muted-foreground truncate max-w-[150px]">
          {hop.responded ? `${sub ? `${sub} · ` : ""}${fmtMs(hop.avg_ms)}` : "no reply"}
          {hop.state === "filtered" && hop.loss_pct ? ` · ${hop.loss_pct.toFixed(0)}% filtered` : ""}
        </span>
      </span>
    </button>
  );
}
