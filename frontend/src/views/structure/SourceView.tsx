import { useLayoutEffect, useRef } from "react";

/** The uploaded file, read-only, one numbered line per row, with the line a refusal names
 *  marked and scrolled into view: the reader sees what "line 14" is without opening the
 *  file elsewhere. Each line is anchored (`#source-line-14`). */
export function SourceView({ text, line, label }: { text: string; line: number; label: string }) {
  const marked = useRef<HTMLLIElement>(null);
  useLayoutEffect(() => {
    marked.current?.scrollIntoView?.({ block: "center" });
  }, [line, text]);
  const lines = text.split("\n");
  return (
    <ol
      aria-label={label}
      className="m-0 max-h-64 list-none overflow-auto rounded border border-border p-0 font-mono text-xs"
    >
      {lines.map((l, i) => {
        const n = i + 1;
        const at = n === line;
        return (
          <li
            key={n}
            id={`source-line-${n}`}
            ref={at ? marked : undefined}
            aria-current={at ? "location" : undefined}
            className={`flex gap-3 whitespace-pre px-2 ${at ? "bg-surface-2 font-semibold" : ""}`}
          >
            <span aria-hidden className="w-8 shrink-0 select-none text-right text-text-muted">
              {n}
            </span>
            <span>{l || " "}</span>
          </li>
        );
      })}
    </ol>
  );
}
