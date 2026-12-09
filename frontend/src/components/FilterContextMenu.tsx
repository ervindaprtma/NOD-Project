"use client";

import { useEffect, useState, type MouseEvent, type ReactNode } from "react";

/** One "add to filter" choice: the page's filter field key, its panel label and the value. */
export interface FilterTarget {
  field: string;
  label: string;
  value: string;
}

/** IP values offer both role columns, the one the value came from first. */
export function ipTargets(ip: string, from: "client_ip" | "server_ip"): FilterTarget[] {
  const client = { field: "client_ip", label: "Client IP", value: ip };
  const server = { field: "server_ip", label: "Server IP", value: ip };
  return from === "client_ip" ? [client, server] : [server, client];
}

const MENU_W = 240;

/**
 * Right-click a listed value → add it to the page's existing Filters (include, or exclude via
 * the "-" chip). `onPick` applies it; the page owns its FilterState. Returns `open` for an
 * element's onContextMenu and the `menu` node to render once anywhere in the page.
 */
export function useFilterContextMenu(onPick: (field: string, value: string, exclude: boolean) => void): {
  open: (e: MouseEvent, targets: FilterTarget[]) => void;
  menu: ReactNode;
} {
  const [ctx, setCtx] = useState<{ x: number; y: number; targets: FilterTarget[] } | null>(null);

  function open(e: MouseEvent, targets: FilterTarget[]) {
    const valid = targets.filter((t) => t.value && t.value.trim());
    if (!valid.length) return; // nothing filterable → keep the browser's own menu
    e.preventDefault();
    const h = 36 + valid.length * 2 * 30; // header + include/exclude rows per target (upper bound)
    setCtx({
      x: Math.max(8, Math.min(e.clientX, window.innerWidth - MENU_W - 8)),
      y: Math.max(8, Math.min(e.clientY, window.innerHeight - h - 8)),
      targets: valid,
    });
  }

  const close = () => setCtx(null);
  // The menu is pinned to where it opened: dismiss on Escape, and on scroll/resize so it never
  // ends up beside a different row.
  useEffect(() => {
    if (!ctx) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setCtx(null); };
    const onMove = () => setCtx(null);
    window.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onMove, true);
    window.addEventListener("resize", onMove);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onMove, true);
      window.removeEventListener("resize", onMove);
    };
  }, [ctx]);
  // One value (the usual case) → shown once as the header; several values (a multi-valued
  // cell) → each choice names its own value.
  const oneValue = ctx ? ctx.targets.every((t) => t.value === ctx.targets[0].value) : true;
  const menu = ctx ? (
    // Full-screen backdrop closes the menu on any click / right-click elsewhere
    // (same pattern as the Topology canvas context menu).
    <div className="fixed inset-0 z-50" onClick={close} onContextMenu={(e) => { e.preventDefault(); close(); }}>
      <div
        className="absolute rounded-md border border-border bg-background shadow-lg py-1 text-sm"
        style={{ left: ctx.x, top: ctx.y, width: MENU_W }}
        onClick={(e) => e.stopPropagation()}
      >
        {oneValue && (
          <div className="px-3 py-1.5 text-xs text-muted-foreground truncate font-mono" title={ctx.targets[0].value}>
            {ctx.targets[0].value}
          </div>
        )}
        {ctx.targets.map((t, i) => (
          <div key={`${t.field}:${t.value}`} className={i > 0 || oneValue ? "border-t border-border/60" : ""}>
            <button
              type="button"
              onClick={() => { onPick(t.field, t.value, false); close(); }}
              className="block w-full text-left px-3 py-1.5 hover:bg-muted/60"
            >
              ＋ Filter {t.label}{oneValue ? "" : `: ${t.value}`}
            </button>
            <button
              type="button"
              onClick={() => { onPick(t.field, t.value, true); close(); }}
              className="block w-full text-left px-3 py-1.5 hover:bg-muted/60 text-red-500"
            >
              − Exclude {t.label}{oneValue ? "" : `: ${t.value}`}
            </button>
          </div>
        ))}
      </div>
    </div>
  ) : null;

  return { open, menu };
}
