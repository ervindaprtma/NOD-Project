"use client";

import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

/**
 * 24h "dd-mm-yyyy HH:mm" date/time field. Replaces <input type="datetime-local">, whose display
 * (AM/PM, mm/dd/yyyy) follows the browser locale and cannot be set from code.
 * Pick from the 📅 popover (calendar + scrollable 00-23 hour / 00-59 minute columns) or type into the field.
 * `value` / `onChange` keep the datetime-local string "yyyy-mm-ddTHH:mm" (local time), so callers
 * parse it exactly as before; an incomplete or invalid typed entry emits "".
 */
const pad = (n: number) => String(n).padStart(2, "0");

const toDisplay = (v: string): string => {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(v);
  return m ? `${m[3]}-${m[2]}-${m[1]} ${m[4]}:${m[5]}` : "";
};

const toValue = (text: string): string | null => {
  const m = /^(\d{2})-(\d{2})-(\d{4}) (\d{2}):(\d{2})$/.exec(text.trim());
  if (!m) return null;
  const [, dd, mm, yyyy, hh, mi] = m;
  const d = new Date(+yyyy, +mm - 1, +dd);
  if (d.getFullYear() !== +yyyy || d.getMonth() !== +mm - 1 || d.getDate() !== +dd) return null;
  if (+hh > 23 || +mi > 59) return null;
  return `${yyyy}-${mm}-${dd}T${hh}:${mi}`;
};

const toParts = (v: string): { y: number; mo: number; d: number; h: number; mi: number } | null => {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(v);
  return m ? { y: +m[1], mo: +m[2] - 1, d: +m[3], h: +m[4], mi: +m[5] } : null;
};

const fromParts = (y: number, mo: number, d: number, h: number, mi: number) =>
  `${y}-${pad(mo + 1)}-${pad(d)}T${pad(h)}:${pad(mi)}`;

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const WEEKDAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];

interface DateTimeInputProps {
  value: string;
  onChange: (value: string) => void;
  className?: string;
  "aria-label"?: string;
}

export default function DateTimeInput({ value, onChange, className, ...rest }: DateTimeInputProps) {
  const [text, setText] = useState(() => toDisplay(value));
  const [open, setOpen] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);

  // Follow outside changes of `value`, but keep what the user is typing while it is still invalid.
  useEffect(() => {
    setText((prev) => (value === (toValue(prev) ?? "") ? prev : toDisplay(value)));
  }, [value]);

  // Close the popover on a click outside it.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open]);

  const invalid = text.trim() !== "" && toValue(text) === null;
  const set = (v: string) => { setText(toDisplay(v)); onChange(v); };

  return (
    <div ref={boxRef} className={cn("relative", className?.includes("w-full") ? "block w-full" : "inline-block")}>
      <input
        type="text"
        inputMode="numeric"
        placeholder="dd-mm-yyyy HH:mm"
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          onChange(toValue(e.target.value) ?? "");
        }}
        aria-invalid={invalid}
        className={cn(className, "tabular-nums pr-8", invalid && "border-destructive")}
        {...rest}
      />
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-label="Pick date and time"
        title="Pick date and time"
        className="absolute right-1.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground text-sm leading-none"
      >
        📅
      </button>
      {open ? <PickerPopover value={value} onPick={set} onClose={() => setOpen(false)} /> : null}
    </div>
  );
}

function PickerPopover({ value, onPick, onClose }: {
  value: string;
  onPick: (v: string) => void;
  onClose: () => void;
}) {
  const now = new Date();
  const cur = toParts(value);
  const [view, setView] = useState(() => ({ y: cur?.y ?? now.getFullYear(), mo: cur?.mo ?? now.getMonth() }));
  const h = cur?.h ?? now.getHours();
  const mi = cur?.mi ?? now.getMinutes();
  // Changing only the time keeps the picked day (or today when nothing is picked yet).
  const day = cur ?? { y: now.getFullYear(), mo: now.getMonth(), d: now.getDate() };

  // Monday-first grid for the month in view.
  const first = new Date(view.y, view.mo, 1);
  const lead = (first.getDay() + 6) % 7;
  const days = new Date(view.y, view.mo + 1, 0).getDate();
  const cells: (number | null)[] = [...Array(lead).fill(null), ...Array.from({ length: days }, (_, i) => i + 1)];
  const shift = (n: number) => setView(({ y, mo }) => {
    const d = new Date(y, mo + n, 1);
    return { y: d.getFullYear(), mo: d.getMonth() };
  });
  const isSel = (d: number) => cur && cur.y === view.y && cur.mo === view.mo && cur.d === d;
  const isToday = (d: number) => now.getFullYear() === view.y && now.getMonth() === view.mo && now.getDate() === d;

  return (
    <div className="absolute left-0 top-full mt-1 z-[80] w-[18.5rem] rounded-md border border-border bg-card shadow-lg p-2 text-xs">
      <div className="flex gap-2">
        <div className="flex-1 min-w-0">
          <div className="flex items-center justify-between mb-1">
            <button type="button" onClick={() => shift(-1)} className="px-2 py-0.5 rounded hover:bg-muted" aria-label="Previous month">‹</button>
            <span className="font-medium">{MONTHS[view.mo]} {view.y}</span>
            <button type="button" onClick={() => shift(1)} className="px-2 py-0.5 rounded hover:bg-muted" aria-label="Next month">›</button>
          </div>
          <div className="grid grid-cols-7 gap-0.5 text-center">
            {WEEKDAYS.map((w) => <span key={w} className="text-[10px] text-muted-foreground py-0.5">{w}</span>)}
            {cells.map((d, i) => d == null ? <span key={`e${i}`} /> : (
              <button
                key={d}
                type="button"
                onClick={() => onPick(fromParts(view.y, view.mo, d, h, mi))}
                className={cn(
                  "h-7 rounded tabular-nums transition-colors",
                  isSel(d) ? "bg-primary text-primary-foreground" : "hover:bg-muted",
                  !isSel(d) && isToday(d) && "ring-1 ring-primary/50",
                )}
              >
                {d}
              </button>
            ))}
          </div>
        </div>
        <div className="flex flex-col border-l border-border pl-2">
          <span className="text-center text-muted-foreground mb-1">Time</span>
          <div className="flex gap-1">
            <TimeColumn label="Hour" count={24} value={h} onPick={(v) => onPick(fromParts(day.y, day.mo, day.d, v, mi))} />
            <TimeColumn label="Minute" count={60} value={mi} onPick={(v) => onPick(fromParts(day.y, day.mo, day.d, h, v))} />
          </div>
        </div>
      </div>
      <div className="flex items-center justify-end gap-1.5 mt-2 pt-2 border-t border-border">
        <button
          type="button"
          onClick={() => onPick(fromParts(now.getFullYear(), now.getMonth(), now.getDate(), now.getHours(), now.getMinutes()))}
          className="px-2 py-1 rounded border border-border hover:bg-muted"
        >
          Now
        </button>
        <button type="button" onClick={onClose} className="px-2 py-1 rounded bg-primary text-primary-foreground hover:bg-primary/90">
          OK
        </button>
      </div>
    </div>
  );
}

/** Scrollable 00..count-1 column; the selected entry is scrolled into view when it changes. */
function TimeColumn({ label, count, value, onPick }: {
  label: string;
  count: number;
  value: number;
  onPick: (v: number) => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const list = listRef.current;
    const sel = list?.querySelector<HTMLElement>(`[data-v="${value}"]`);
    if (list && sel) list.scrollTop = sel.offsetTop - list.clientHeight / 2 + sel.clientHeight / 2;
  }, [value]);

  return (
    <div
      ref={listRef}
      role="listbox"
      aria-label={label}
      className="relative h-52 w-10 overflow-y-auto overscroll-contain rounded border border-border"
    >
      {Array.from({ length: count }, (_, i) => (
        <button
          key={i}
          type="button"
          role="option"
          aria-selected={i === value}
          data-v={i}
          onClick={() => onPick(i)}
          className={cn(
            "block w-full py-1 text-center tabular-nums transition-colors",
            i === value ? "bg-primary text-primary-foreground" : "hover:bg-muted",
          )}
        >
          {pad(i)}
        </button>
      ))}
    </div>
  );
}
