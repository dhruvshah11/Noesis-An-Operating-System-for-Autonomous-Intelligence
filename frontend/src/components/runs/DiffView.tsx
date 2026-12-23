/**
 * A unified diff, line by line.  Added and removed lines keep their leading
 * "+" and "-" and are announced as such, so colour is never the only cue.
 */
import { cn } from "@/lib/format";

type Kind = "add" | "remove" | "hunk" | "file" | "context";

export function lineKind(line: string): Kind {
  if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git") || line.startsWith("index ") || line.startsWith("new file")) return "file";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "remove";
  return "context";
}

const STYLE: Record<Kind, string> = {
  add: "bg-emerald-50 text-emerald-900 dark:bg-emerald-950/40 dark:text-emerald-200",
  remove: "bg-rose-50 text-rose-900 dark:bg-rose-950/40 dark:text-rose-200",
  hunk: "bg-brand-50 text-brand-800 dark:bg-brand-950/40 dark:text-brand-200",
  file: "font-semibold text-ink-900 dark:text-ink-100",
  context: "text-ink-700 dark:text-ink-300",
};
const SPOKEN: Partial<Record<Kind, string>> = { add: "added: ", remove: "removed: " };

export function DiffView({ diff, maxLines = 400, className }: { readonly diff: string; readonly maxLines?: number; readonly className?: string }): JSX.Element {
  const all = diff.replace(/\n$/, "").split("\n");
  const lines = all.slice(0, maxLines);
  return (
    <div className={cn("overflow-hidden rounded-xl border border-ink-200 dark:border-ink-800", className)}>
      <pre tabIndex={0} aria-label="Changes as a unified diff" className="max-h-[32rem] overflow-auto bg-white py-2 font-mono text-xs leading-relaxed dark:bg-ink-950/60">
        {lines.map((line, i) => {
          const kind = lineKind(line);
          return (
            <span key={i} className={cn("block whitespace-pre px-3", STYLE[kind])}>
              {SPOKEN[kind] ? <span className="sr-only">{SPOKEN[kind]}</span> : null}
              {line || " "}
            </span>
          );
        })}
      </pre>
      {all.length > maxLines ? (
        <p className="border-t border-ink-200 px-3 py-2 text-xs text-ink-600 dark:border-ink-800 dark:text-ink-300">
          Showing the first {maxLines} of {all.length} lines. Download the patch for the rest.
        </p>
      ) : null}
    </div>
  );
}
