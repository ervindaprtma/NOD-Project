"use client";

import { cn } from "@/lib/utils";
import type { ByteSplit } from "@/types";

/** Traffic* Overview "View": Total (default) or one direction only. Upload = client bytes,
 *  Download = server bytes — the same counters the Sankey tab splits on. */
export type ByteView = "total" | "upload" | "download";

const VIEWS: { value: ByteView; label: string }[] = [
  { value: "total", label: "Total" },
  { value: "upload", label: "Upload" },
  { value: "download", label: "Download" },
];

/** Chart-title suffix for the active view, e.g. "Total Throughput Over Time (upload)". */
export const BYTE_VIEW_SUFFIX: Record<ByteView, string> = {
  total: "up + down",
  upload: "upload",
  download: "download",
};

/** `&metric=…` for summary/chart keys — empty for Total so those keys stay unchanged. */
export function metricQS(view: ByteView): string {
  return view === "total" ? "" : `&metric=${view}`;
}

/** The bytes a Top-N item shows in the active view. */
export function pickBytes(item: ByteSplit, view: ByteView): number {
  if (view === "upload") return item.upload_bytes ?? 0;
  if (view === "download") return item.download_bytes ?? 0;
  return item.total_bytes;
}

/** Flow-records table row bytes (`bytes` is the row total) for the active view. */
export function pickRowBytes(r: { bytes: number; upload_bytes?: number; download_bytes?: number }, view: ByteView): number {
  if (view === "upload") return r.upload_bytes ?? 0;
  if (view === "download") return r.download_bytes ?? 0;
  return r.bytes;
}

/** Flow-records rows to show: the fetched page re-ranked by the active view's bytes, top `n`.
 *  (The table endpoint pages a composite agg in key order, so rows aren't byte-ranked as served.) */
export function topRowsByView<T extends { bytes: number; upload_bytes?: number; download_bytes?: number }>(
  records: T[], view: ByteView, n: number,
): T[] {
  return [...records].sort((a, b) => pickRowBytes(b, view) - pickRowBytes(a, view)).slice(0, n);
}

/** Segmented control, styled like the header time-preset group. */
export function ByteViewToggle({ value, onChange }: { value: ByteView; onChange: (v: ByteView) => void }) {
  return (
    <div className="flex items-center gap-2">
      <span className="text-xs text-muted-foreground">View</span>
      <div className="flex gap-1 bg-muted rounded-md p-1">
        {VIEWS.map((v) => (
          <button
            key={v.value}
            type="button"
            onClick={() => onChange(v.value)}
            className={cn(
              "px-2.5 py-1 text-xs rounded-sm transition-colors",
              value === v.value
                ? "bg-background text-foreground shadow ring-1 ring-black/5 dark:ring-white/20"
                : "text-muted-foreground hover:text-foreground hover:bg-background/50 dark:hover:bg-background/20"
            )}
          >
            {v.label}
          </button>
        ))}
      </div>
    </div>
  );
}
