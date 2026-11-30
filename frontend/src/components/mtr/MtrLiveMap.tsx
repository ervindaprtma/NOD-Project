"use client";

import { cn } from "@/lib/utils";
import type { MtrSeries } from "./types";
import { STATUS_STYLE, fmtAge, fmtMs, fmtPct, probeLabel, statusNote } from "./types";
import { HopChain } from "./HopChain";
import { LabelMarker, uplinkOf } from "./MtrSeriesTable";

// Map view (design "Live path map"): one card per path, grouped by source site, each drawing
// the latest run as a hop map. Card click → detail.
export function MtrLiveMap({ series, onSelect }: { series: MtrSeries[]; onSelect: (id: string) => void }) {
  const sites = [...new Set(series.map((s) => s.source_site))].sort();
  if (series.length === 0) {
    return <p className="text-sm text-muted-foreground py-8 text-center">No paths match.</p>;
  }
  return (
    <div className="space-y-5">
      {sites.map((site) => {
        const rows = series.filter((s) => s.source_site === site);
        return (
          <section key={site}>
            <h2 className="text-sm font-semibold mb-2">
              {site}{" "}
              <span className="text-muted-foreground font-normal">
                · {[...new Set(rows.map((r) => r.source_name))].join(", ")} → {rows[0].cluster.toUpperCase()} cluster ({rows.length})
              </span>
            </h2>
            <div className="space-y-3">
              {rows.map((s) => <PathCard key={s.id} s={s} onSelect={onSelect} />)}
            </div>
          </section>
        );
      })}
    </div>
  );
}

function PathCard({ s, onSelect }: { s: MtrSeries; onSelect: (id: string) => void }) {
  const st = STATUS_STYLE[s.status];
  const note = statusNote(s);
  const up = uplinkOf(s);
  return (
    <div
      onClick={() => onSelect(s.id)}
      className={cn(
        "bg-card border rounded-lg p-4 cursor-pointer hover:bg-muted/20 transition-colors",
        s.status === "unreachable" ? "border-red-300 dark:border-red-800" : s.status === "degraded" ? "border-amber-300 dark:border-amber-800" : "border-border",
      )}
    >
      <div className="flex flex-wrap items-center gap-2 mb-1">
        <span className={`inline-block w-2 h-2 rounded-full ${st.dot}`} />
        <span className="text-sm font-semibold">{s.display_name}</span>
        <span className="text-xs text-muted-foreground">
          <span className="font-mono">{s.target_name}</span> · {probeLabel(s)}{s.group_name ? ` · ${s.group_name}` : ""}
        </span>
        <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${st.badge}`}>{st.label}</span>
        <LabelMarker s={s} />
        {note ? (
          <span className={cn("text-[11px]",
            note.tone === "danger" ? "text-red-600 dark:text-red-400" : note.tone === "warn" ? "text-amber-600 dark:text-amber-400" : "text-muted-foreground")}>
            {note.text}
          </span>
        ) : null}
        <span className="ml-auto text-xs tabular-nums">
          {fmtMs(s.quality.avg_ms)} <span className="text-muted-foreground">· loss</span> {fmtPct(s.quality.loss_pct)}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] text-muted-foreground mb-3">
        <span>
          Uplink{" "}
          <b className={cn("font-semibold", up.tone === "warn" ? "text-amber-600 dark:text-amber-400" : "text-foreground")}>{up.text}</b>
          {up.sub ? ` · ${up.sub}` : ""}
        </span>
        <span>AS path <span className="font-mono text-foreground">{s.latest?.as_path || "—"}</span></span>
        {s.latest?.path_hash ? <span>path <span className="font-mono">{s.latest.path_hash}</span></span> : null}
        <span>seen {fmtAge(s.latest?.ts)} ago</span>
      </div>
      {s.analysis && s.latest ? (
        <HopChain
          analysis={s.analysis}
          source={{ name: s.source_name, site: s.source_site }}
          targetName={s.target_name}
          reached={s.latest.reached}
        />
      ) : (
        <p className="text-xs text-muted-foreground">No run in the last 5 minutes.</p>
      )}
    </div>
  );
}
