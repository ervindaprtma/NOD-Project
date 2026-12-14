"use client";

import { useState } from "react";
import { apiFetch, getErrorMessage } from "@/lib/api";
import { PingModal } from "@/components/ping/PingModal";
import type { MtrSeries } from "./types";
import { probeLabel } from "./types";

const FIELD = "w-full px-3 py-1.5 text-sm rounded-md border bg-background mt-1";

// Edit-path modal (plan §1.1a). (probe, label) is the identity and the probe settings come from
// targets.json, so both are read-only here.
export function EditSeriesModal({ series, onClose, onSaved, onDeleted }: {
  series: MtrSeries;
  onClose: () => void;
  onSaved: () => void;
  onDeleted: () => void;
}) {
  const [name, setName] = useState(series.custom_name ?? "");
  const [group, setGroup] = useState(series.group_name ?? "");
  const [expectedDown, setExpectedDown] = useState(series.expected_down);
  const [enabled, setEnabled] = useState(series.enabled);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function save() {
    setBusy(true);
    setErr(null);
    try {
      await apiFetch(`/api/v1/mtr/series/${series.id}`, {
        method: "PATCH",
        body: JSON.stringify({ display_name: name, group_name: group, expected_down: expectedDown, enabled }),
      });
      onSaved();
      onClose();
    } catch (e) {
      setErr(getErrorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!confirm(`Delete MTR path "${series.display_name}"?`)) return;
    setBusy(true);
    setErr(null);
    try {
      await apiFetch(`/api/v1/mtr/series/${series.id}`, { method: "DELETE" });
      onDeleted();
    } catch (e) {
      setErr(getErrorMessage(e));
      setBusy(false);
    }
  }

  const info = [
    ["Probe", `${series.source_name} · ${series.source_site} (${series.cluster.toUpperCase()})`],
    ["Label", series.label],
    ["Target", series.target_name],
    ["Protocol", probeLabel(series)],
    ["ToS / source IP", `${series.tos ?? "—"} / ${series.source_ip ?? "—"}`],
    ["Expected ISP", series.expect_isp ?? "—"],
  ];

  return (
    <PingModal title="Edit MTR path" onClose={onClose}>
      <div className="space-y-3">
        <div className="rounded-md border border-border bg-muted/20 px-3 py-2 space-y-0.5">
          {info.map(([k, v]) => (
            <div key={k} className="flex justify-between gap-3 text-xs">
              <span className="text-muted-foreground">{k}</span>
              <span className="font-mono text-right truncate">{v}</span>
            </div>
          ))}
          <p className="text-[10px] text-muted-foreground pt-1">From targets.json — change it on the collector.</p>
        </div>
        <div>
          <label className="text-xs font-medium">Display name</label>
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder={series.label} className={FIELD} />
          <p className="text-[10px] text-muted-foreground mt-1">Leave blank to use the targets.json label.</p>
        </div>
        <div>
          <label className="text-xs font-medium">Group</label>
          <input value={group} onChange={(e) => setGroup(e.target.value)} placeholder="e.g. pinned-IX" className={FIELD} />
        </div>
        <label className="flex items-center gap-2 cursor-pointer text-sm">
          <input type="checkbox" checked={expectedDown} onChange={(e) => setExpectedDown(e.target.checked)} />
          Expected down <span className="text-xs text-muted-foreground">(excluded from incident counts)</span>
        </label>
        <label className="flex items-center gap-2 cursor-pointer text-sm">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
          Enabled
        </label>
        {err ? <p className="text-xs text-red-500">{err}</p> : null}
        <div className="flex items-center justify-between pt-1">
          <button onClick={remove} disabled={busy} className="text-xs text-red-600 dark:text-red-400 hover:underline disabled:opacity-50">
            Delete
          </button>
          <div className="flex gap-2">
            <button onClick={onClose} className="px-3 py-1.5 text-xs rounded-md border border-border hover:bg-muted/50">Cancel</button>
            <button onClick={save} disabled={busy}
              className="px-3 py-1.5 text-xs rounded-md bg-primary text-primary-foreground hover:bg-primary/90 disabled:opacity-50">
              {busy ? "Saving…" : "Save"}
            </button>
          </div>
        </div>
      </div>
    </PingModal>
  );
}
