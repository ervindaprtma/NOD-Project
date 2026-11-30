"use client";

import { useEffect, useState } from "react";
import { cn } from "@/lib/utils";

/**
 * 24h "dd-mm-yyyy HH:mm" text input. Replaces <input type="datetime-local">, whose display
 * (AM/PM, mm/dd/yyyy) follows the browser locale and cannot be set from code.
 * `value` / `onChange` keep the datetime-local string "yyyy-mm-ddTHH:mm" (local time), so callers
 * parse it exactly as before; an incomplete or invalid entry emits "".
 */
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

interface DateTimeInputProps {
  value: string;
  onChange: (value: string) => void;
  className?: string;
  "aria-label"?: string;
}

export default function DateTimeInput({ value, onChange, className, ...rest }: DateTimeInputProps) {
  const [text, setText] = useState(() => toDisplay(value));

  // Follow outside changes of `value`, but keep what the user is typing while it is still invalid.
  useEffect(() => {
    setText((prev) => (value === (toValue(prev) ?? "") ? prev : toDisplay(value)));
  }, [value]);

  const invalid = text.trim() !== "" && toValue(text) === null;

  return (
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
      className={cn(className, "tabular-nums", invalid && "border-destructive")}
      {...rest}
    />
  );
}
