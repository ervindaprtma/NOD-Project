"use client";

import { useMemo, useState } from "react";
import useSWR from "swr";
import { apiFetch, getErrorMessage, swrFetcher } from "@/lib/api";
import type { Envelope } from "@/components/network-devices/types";
import { PingModal } from "@/components/ping/PingModal";
import type { DiscoveredSeries } from "./types";
import { fmtAge } from "./types";

const keyOf = (d: DiscoveredSeries) => `${d.source_name}|${d.label}`;

interface Draft { checked: boolean; name: string; group: string }

// Add-path picker (plan §1.1a, Ping AddTargetModal pattern): paths mtr-network-* reported in the
// last 15 minutes that are not curated yet. Name and group default to targets.json label / group.
export function AddSeriesModal({ onClose, onAdded }: { onClose: () => void; onAdded: () => void }) {
  const { data, isLoading, error } = useSWR<Envelope<DiscoveredSeries[]>>(
    "/api/v1/mtr/discover", swrFetcher, { revalidateOnFocus: false },
  );
  const found = useMemo(() => data?.data ?? [], [data]);
  const [search, setSearch] = useState("");
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const draftOf = (d: DiscoveredSeries): Draft =>
    drafts[keyOf(d)] ?? { checked: false, name: d.label, group: d.group ?? "" };
  const setDraft = (d: DiscoveredSeries, patch: Partial<Draft>) =>
    setDrafts((prev) => ({ ...prev, [keyOf(d)]: { ...draftOf(d), ...patch } }));

  const q = search.trim().toLowerCase();
  const rows = found.filter((d) =>
    !q || [d.label, d.target_name, d.source_name, d.source_site].some((v) => (v || "").toLowerCase().includes(q)));
  const selected = found.filter((d) => drafts[keyOf(d)]?.checked);

  async function addSelected() {
    setSaving(true);
    setErr(null);
    const failed: string[] = [];
    for (const d of selected) {
      const dr = draftOf(d);
      try {
        await apiFetch("/api/v1/mtr/series", {
          method: "POST",
          body: JSON.stringify({
            cluster: d.cluster, source_name: d.source_name, source_site: d.source_site ?? "",
            label: d.label, target_name: d.target_name ?? d.label, protocol: d.protocol ?? "icmp",
            port: d.port, tos: d.tos, source_ip: d.source_ip, expect_isp: d.expect_isp,
            display_name: dr.name.trim() && dr.name.trim() !== d.label ? dr.name.trim() : null,
            group_name: dr.group.trim() || null,
          }),
        });
      } catch (e) {
        failed.push(`${d.label}: ${getErrorMessage(e)}`);
      }
    }
    setSaving(false);
    onAdded();
    if (failed.length) setErr(failed.join(" · "));
    else onClose();
  }

  return (
    <PingModal title="Add MTR path" maxWidth="max-w-2xl" onClose={onClose}>
      <p className="text-xs text-muted-foreground mb-3">
        Detected in <span className="font-mono">mtr-network-*</span> in the last 15 minutes, not yet monitored.
        A path is one <span className="font-mono">targets.json</span> entry on one probe.
      </p>
      <input
        value={search}
        onChange={(e) => setSearch(e.target.value)}
        placeholder="Search label, target or probe…"
        className="px-2.5 py-1 text-xs rounded-md border border-border bg-background w-56 mb-3"
      />

      <div className="rounded-md border border-border max-h-[50vh] overflow-y-auto divide-y divide-border">
        {isLoading ? (
          <p className="text-sm text-muted-foreground py-6 text-center">Loading detected paths…</p>
        ) : error ? (
          <p className="text-sm text-red-500 py-6 text-center">Couldn&apos;t load detected paths.</p>
        ) : found.length === 0 ? (
          <p className="text-sm text-muted-foreground py-6 text-center">All detected paths are already monitored.</p>
        ) : rows.length === 0 ? (
          <p className="text-sm text-muted-foreground py-6 text-center">No paths match.</p>
        ) : (
          rows.map((d) => {
            const dr = draftOf(d);
            const steer = [d.tos != null ? `ToS ${d.tos}` : null, d.source_ip ? `src ${d.source_ip}` : null].filter(Boolean).join(" · ");
            return (
              <div key={keyOf(d)} className="flex flex-wrap items-center gap-2 px-3 py-2">
                <label className="flex items-center gap-2 min-w-0 flex-1 cursor-pointer">
                  <input type="checkbox" checked={dr.checked} onChange={(e) => setDraft(d, { checked: e.target.checked })} />
                  <span className="min-w-0">
                    <span className="block text-sm font-medium truncate">{d.label}</span>
                    <span className="block text-xs text-muted-foreground">
                      <span className="font-mono">{d.target_name}</span> · {(d.protocol ?? "").toUpperCase()}{d.port ? ` ${d.port}` : ""}
                      {steer ? ` · ${steer}` : ""}{d.expect_isp ? ` · expects ${d.expect_isp}` : ""}
                    </span>
                    <span className="block text-xs text-muted-foreground">
                      {d.source_name} · {d.source_site} · {d.cluster.toUpperCase()} · seen {fmtAge(d.last_seen)} ago
                    </span>
                  </span>
                </label>
                <input
                  value={dr.name}
                  disabled={!dr.checked}
                  onChange={(e) => setDraft(d, { name: e.target.value })}
                  aria-label="Display name"
                  placeholder="Display name"
                  className="px-2 py-1 text-xs rounded-md border border-border bg-background w-44 disabled:opacity-50"
                />
                <input
                  value={dr.group}
                  disabled={!dr.checked}
                  onChange={(e) => setDraft(d, { group: e.target.value })}
                  aria-label="Group"
                  placeholder="Group"
                  className="px-2 py-1 text-xs rounded-md border border-border bg-background w-28 disabled:opacity-50"
                />
              </div>
            );
          })
        )}
      </div>

      {err ? <p className="text-xs text-red-500 mt-2">{err}</p> : null}
      <div className="flex items-center justify-between gap-2 mt-3">
        <span className="text-xs text-muted-foreground">{found.length} detected · {selected.length} selected</span>
        <div className="flex gap-2">
          <button onClick={onClose} className="px-3 py-1.5 text-xs rounded-md border border-border hover:bg-muted/50">Cancel</button>
          <button
            onClick={addSelected}
            disabled={saving || selected.length === 0}
            className="px-3 py-1.5 text-xs rounded-md bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50"
          >
            {saving ? "Adding…" : "Add selected"}
          </button>
        </div>
      </div>
    </PingModal>
  );
}
