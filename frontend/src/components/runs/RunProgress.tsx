"use client";

import { CheckCircle2, Circle, Clock, Loader2, XCircle } from "lucide-react";

import { StatusPill } from "@/components/common";
import { cn, formatDurationMs } from "@/lib/format";
import type { LiveStep, RunStreamState } from "@/lib/hooks/useRunStream";

function StepIcon({ step }: { readonly step: LiveStep }): JSX.Element {
  if (step.state === "running") return <Loader2 className="h-4 w-4 animate-spin text-brand-500" aria-label="running" />;
  if (step.state === "pending") return <Circle className="h-4 w-4 text-ink-300 dark:text-ink-700" aria-label="pending" />;
  const st = step.result?.status;
  if (st === "SUCCESS") return <CheckCircle2 className="h-4 w-4 text-emerald-500" aria-label="succeeded" />;
  if (st === "FAILED") return <XCircle className="h-4 w-4 text-rose-500" aria-label="failed" />;
  return <Clock className="h-4 w-4 text-amber-500" aria-label="needs input" />;
}

const PHASE_TEXT: Record<string, string> = {
  connecting: "Connecting to the run…",
  queued: "Queued — waiting for the model to be free…",
  planning: "Planning: breaking the goal into steps…",
  running: "Running agents…",
};

export function RunProgress({ stream, compact = false }: { readonly stream: RunStreamState; readonly compact?: boolean }): JSX.Element {
  const done = stream.steps.filter((s) => s.state === "done").length;
  const total = stream.steps.length;
  const pct = total ? Math.round((done / total) * 100) : 0;
  const live = ["connecting", "queued", "planning", "running"].includes(stream.status);
  return (
    <div className={cn(!compact && "card p-4", "space-y-3")}>
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-medium text-ink-700 dark:text-ink-200">{live ? PHASE_TEXT[stream.status] : "Run finished"}</p>
        <StatusPill status={stream.status === "connecting" ? "queued" : stream.status} />
      </div>
      {total ? (
        <div className="h-1.5 overflow-hidden rounded-full bg-ink-200 dark:bg-ink-800" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
          <div className="h-full rounded-full bg-brand-500 transition-[width] duration-500" style={{ width: `${pct}%` }} />
        </div>
      ) : null}
      <ol className="space-y-2">
        {stream.steps.map((s) => (
          <li key={s.step_id} className="flex gap-2.5">
            <span className="mt-0.5 shrink-0">
              <StepIcon step={s} />
            </span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="chip !py-0 text-[11px]">{s.agent_type}</span>
                <span className="min-w-0 truncate text-sm">{s.description}</span>
                {s.result ? <span className="ml-auto shrink-0 text-[11px] tabular-nums text-ink-500">{formatDurationMs(s.result.duration_ms)}</span> : null}
              </div>
              {s.result?.result_preview && !compact ? <p className="mt-1 line-clamp-2 text-xs text-ink-500 dark:text-ink-400">{s.result.result_preview}</p> : null}
              {s.result?.status === "FAILED" && s.result.error ? <p className="mt-1 line-clamp-2 text-xs text-rose-600 dark:text-rose-300">{s.result.error.split("\n")[0]}</p> : null}
            </div>
          </li>
        ))}
      </ol>
      {stream.error ? <p className="text-xs text-rose-600 dark:text-rose-300">{stream.error}</p> : null}
    </div>
  );
}
