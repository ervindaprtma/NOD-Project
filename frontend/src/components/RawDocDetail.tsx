"use client";

import { useState } from "react";
import useSWR from "swr";
import { swrFetcher } from "@/lib/api";
import { formatDateTime } from "@/lib/constants";
import { cn } from "@/lib/utils";

type FieldValue = string | number | boolean | null | (string | number | boolean | null)[];

interface RawFlowDocument {
  index: string;
  id: string;
  fields: Record<string, FieldValue>;
}

/** Fields the Raw Data filter panel can filter on → its filter key (⊕ / ⊖ buttons). */
const FIELD_FILTER: Record<string, string> = {
  "flow.client.ip.addr": "client_ip",
  "flow.server.ip.addr": "server_ip",
  "flow.application.name": "application",
  "flow.application.category": "category",
  "flow.application.risk": "risk",
  "flow.application.vendor": "vendor",
  "flow.application.tech": "tech",
  "flow.application.behavior": "behavior",
  "l4.proto.name": "protocol",
  "flow.server.l4.port.id": "dst_port",
  "flow.in.netif.alias": "ingress_interface",
  "flow.in.netif.name": "ingress_interface",
  "flow.out.netif.alias": "egress_interface",
  "flow.out.netif.name": "egress_interface",
  "flow.correlation_id": "correlation_id",
};

/** Date fields (ISO) and epoch-ms fields — shown as dd-mm-yyyy HH:mm:ss, raw value on hover. */
const DATE_FIELDS = new Set([
  "@timestamp", "timestamp_export", "flow.correlation_bucket", "flow.appid.enriched_at",
  "flow.start.ms", "flow.end.ms",
]);

const TAB = "px-2.5 py-1 text-xs rounded-sm transition-colors";
const TAB_ON = "bg-background text-foreground shadow ring-1 ring-black/5 dark:ring-white/20";
const TAB_OFF = "text-muted-foreground hover:text-foreground hover:bg-background/50 dark:hover:bg-background/20";
const BTN = "px-2 py-1 text-xs rounded-md border border-border/60 bg-background hover:bg-muted transition-colors";

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // navigator.clipboard needs a secure context; the dashboard is often served over plain http.
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  }
}

/**
 * Discover-style detail of one Raw Data row, opened under it: every field of the flow document
 * as a Field / Value table or as JSON, with Copy and Download .json. ⊕ / ⊖ add the value to the
 * page filters (include / exclude) on the fields the filter panel supports.
 */
export function RawDocDetail({
  docId, tsMs, siteName, onFilter, onClose,
}: {
  docId: string;
  tsMs: number;
  siteName: string;
  onFilter: (field: string, value: string, exclude: boolean) => void;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<"table" | "json">("table");
  const [copied, setCopied] = useState(false);
  const { data, error, isLoading } = useSWR<{ data: RawFlowDocument }>(
    `/api/v1/traffic/raw/doc/${encodeURIComponent(docId)}?ts_ms=${tsMs}&site_name=${encodeURIComponent(siteName)}`,
    swrFetcher,
    { revalidateOnFocus: false, shouldRetryOnError: false },
  );
  const doc = data?.data;
  const json = doc ? JSON.stringify({ _index: doc.index, _id: doc.id, _source: doc.fields }, null, 2) : "";

  function download() {
    const url = URL.createObjectURL(new Blob([json], { type: "application/json" }));
    const a = document.createElement("a");
    a.href = url;
    const ts = String(doc?.fields["@timestamp"] ?? "").slice(0, 19).replace(/:/g, "-");
    a.download = `flow-${ts || doc?.id}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div className="px-4 py-3 bg-muted/20 border-t border-border/60 cursor-default" onClick={(e) => e.stopPropagation()}>
      <div className="flex items-center gap-2 flex-wrap mb-2">
        <span className="text-xs font-semibold">Expanded document</span>
        <div className="flex gap-1 bg-muted/40 dark:bg-muted/30 rounded-md p-1 ml-2">
          <button className={cn(TAB, tab === "table" ? TAB_ON : TAB_OFF)} onClick={() => setTab("table")}>Table</button>
          <button className={cn(TAB, tab === "json" ? TAB_ON : TAB_OFF)} onClick={() => setTab("json")}>JSON</button>
        </div>
        <div className="ml-auto flex items-center gap-1.5">
          <button
            className={BTN}
            disabled={!doc}
            onClick={async () => {
              if (await copyText(json)) {
                setCopied(true);
                setTimeout(() => setCopied(false), 1500);
              }
            }}
          >
            {copied ? "Copied ✓" : "Copy JSON"}
          </button>
          <button className={BTN} disabled={!doc} onClick={download}>⤓ Download .json</button>
          <button className={BTN} onClick={onClose} aria-label="Close detail" title="Close">✕</button>
        </div>
      </div>

      {isLoading ? (
        <p className="text-xs text-muted-foreground py-4">Loading document…</p>
      ) : error || !doc ? (
        <p className="text-xs text-destructive py-4">
          {(error as { status?: number } | undefined)?.status === 404
            ? "Document not found — it may have rolled out of the index."
            : "Failed to load the document."}
        </p>
      ) : (
        <>
          <div className="flex gap-6 text-[11px] font-mono text-muted-foreground mb-2 flex-wrap">
            <span><span className="font-semibold text-foreground">_index</span> {doc.index}</span>
            <span><span className="font-semibold text-foreground">_id</span> {doc.id}</span>
            <span>{Object.keys(doc.fields).length} fields</span>
          </div>
          {tab === "json" ? (
            <pre className="max-h-[28rem] overflow-auto rounded-md border border-border/60 bg-background p-3 text-[11px] leading-relaxed font-mono whitespace-pre">
              {json}
            </pre>
          ) : (
            <div className="max-h-[28rem] overflow-auto rounded-md border border-border/60 bg-background">
              <table className="w-full text-[11px]">
                <thead className="sticky top-0 bg-muted/80 backdrop-blur">
                  <tr className="text-muted-foreground">
                    <th className="text-left py-1.5 px-3 font-medium w-72">Field</th>
                    <th className="text-left py-1.5 px-3 font-medium">Value</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(doc.fields).map(([field, value]) => (
                    <tr key={field} className="border-t border-border/40 hover:bg-muted/30 align-top">
                      <td className="py-1 px-3 font-mono text-muted-foreground whitespace-nowrap">{field}</td>
                      <td className="py-1 px-3 font-mono">
                        <FieldValueCell field={field} value={value} onFilter={onFilter} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}

function FieldValueCell({ field, value, onFilter }: {
  field: string;
  value: FieldValue;
  onFilter: (field: string, value: string, exclude: boolean) => void;
}) {
  const filterKey = FIELD_FILTER[field];
  const items = Array.isArray(value) ? value : [value];
  return (
    <span className="flex flex-wrap gap-x-3 gap-y-0.5">
      {items.map((v, i) => {
        const raw = v === null ? "null" : String(v);
        const shown = DATE_FIELDS.has(field) && v !== null ? formatDateTime(v as string | number, { seconds: true }) : raw;
        // dst_port 0 = the flow had no server port; nothing to filter on.
        const canFilter = !!filterKey && v !== null && raw !== "" && !(filterKey === "dst_port" && raw === "0");
        return (
          <span key={i} className="group inline-flex items-center gap-1 break-all">
            {field === "flow.application.url" && /^https?:\/\//i.test(raw) ? (
              // Same link style as the table's URL column, but showing the URL itself.
              <a
                href={raw}
                target="_blank"
                rel="noopener noreferrer"
                className="text-blue-600 dark:text-blue-400 hover:underline"
              >
                {raw}
              </a>
            ) : (
              <span title={shown !== raw ? raw : undefined}>{shown}</span>
            )}
            {canFilter && (
              <span className="inline-flex gap-0.5 opacity-40 group-hover:opacity-100 transition-opacity">
                <button
                  className="px-1 rounded hover:bg-muted text-green-700 dark:text-green-400"
                  title={`Filter for value (${filterKey})`}
                  onClick={() => onFilter(filterKey, raw, false)}
                >
                  ⊕
                </button>
                <button
                  className="px-1 rounded hover:bg-muted text-red-600 dark:text-red-400"
                  title={`Filter out value (${filterKey})`}
                  onClick={() => onFilter(filterKey, raw, true)}
                >
                  ⊖
                </button>
              </span>
            )}
          </span>
        );
      })}
    </span>
  );
}
