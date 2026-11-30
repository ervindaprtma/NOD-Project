"use client";

import type { MtrSeries } from "./types";
import { fmtMs } from "./types";

// KPI strip (plan §1.2) — same tile markup as PingKpis / OverviewCards.Kpi. Expected-down and
// disabled paths are excluded from every incident count.
export function MtrKpis({ series }: { series: MtrSeries[] }) {
  const monitored = series.filter((s) => s.enabled && !s.expected_down);
  const reachable = monitored.filter((s) => s.status === "up" || s.status === "degraded" || s.status === "path_changed");
  const unreachable = monitored.filter((s) => s.status === "unreachable");
  const degraded = monitored.filter((s) => s.status === "degraded").length;
  const failover = monitored.filter((s) => s.failover_isp);
  const lats = reachable.map((s) => s.quality.avg_ms).filter((v): v is number => v != null);
  const avg = lats.length ? lats.reduce((a, b) => a + b, 0) / lats.length : null;
  const first = unreachable[0];
  const changes = monitored.reduce((n, s) => n + s.changes_24h, 0);
  const asChanges = monitored.reduce((n, s) => n + s.as_changes_24h, 0);
  const flapping = monitored.filter((s) => s.flapping).length;

  return (
    <div className="grid grid-cols-2 lg:grid-cols-6 gap-3 mb-5">
      <Kpi label="Reachable" value={`${reachable.length} / ${monitored.length}`} hint="end-to-end" />
      <Kpi
        label="Unreachable"
        value={String(unreachable.length)}
        hint={first ? `${first.display_name}${first.analysis?.break_point ? ` · ${first.analysis.break_point.cls}` : ""}` : undefined}
      />
      <Kpi label="Degraded" value={String(degraded)} hint="loss or latency over threshold" />
      <Kpi
        label="Failover"
        value={String(failover.length)}
        hint={failover[0] ? `${failover[0].display_name} → ${failover[0].failover_isp}` : "left via the expected ISP"}
      />
      <Kpi
        label="Path changes (24h)"
        value={String(changes)}
        hint={[asChanges ? `${asChanges} AS-path change${asChanges > 1 ? "s" : ""}` : "ECMP ignored",
          flapping ? `${flapping} unstable` : null].filter(Boolean).join(" · ")}
      />
      <Kpi label="Avg latency" value={fmtMs(avg)} hint="reachable paths" />
    </div>
  );
}

function Kpi({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-lg border border-border p-3">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-2xl font-semibold tabular-nums mt-1">{value}</div>
      {hint ? <div className="text-[11px] text-muted-foreground mt-0.5 truncate">{hint}</div> : null}
    </div>
  );
}
