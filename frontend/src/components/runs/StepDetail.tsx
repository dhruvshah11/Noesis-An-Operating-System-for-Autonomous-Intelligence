"use client";

import { ChevronDown, ChevronRight } from "lucide-react";
import { useState } from "react";

import { StatusPill } from "@/components/common";
import { Markdown } from "@/components/common/Markdown";
import type { StepResult } from "@/lib/api/types";
import { formatDurationMs, formatNumber } from "@/lib/format";

function reportText(report: Record<string, unknown> | null): string {
  if (!report) return "";
  for (const key of ["final_answer", "summary", "overall"]) {
    const v = report[key];
    if (typeof v === "string" && v.trim()) return v;
  }
  return "";
}

export function StepDetail({ step }: { readonly step: StepResult }): JSX.Element {
  const [open, setOpen] = useState(false);
  const text = reportText(step.report);
  const tests = step.report?.test_result as { ok?: boolean; passed?: number; failed?: number; output?: string } | null | undefined;
  const files = (step.report?.files_written as string[] | undefined) ?? [];
  const chunks = (step.report?.chunks as { chunk_id: string; source_id: string; text: string; score: number }[] | undefined) ?? [];
  const mistakes = (step.report?.mistakes as { kind: string; severity: string; description: string }[] | undefined) ?? [];
  return (
    <li className="card p-4">
      <button type="button" className="flex w-full items-start gap-3 text-left" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <span className="mt-0.5 text-ink-400">{open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}</span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-semibold tabular-nums text-ink-500">#{step.index + 1}</span>
            <span className="chip !py-0">{step.agent_type}</span>
            <StatusPill status={step.status} />
            {step.mode ? <span className="text-[11px] text-ink-500">{step.mode}</span> : null}
            <span className="ml-auto text-xs tabular-nums text-ink-500">
              {formatDurationMs(step.duration_ms)}
              {step.tokens_in + step.tokens_out > 0 ? ` · ${formatNumber(step.tokens_in + step.tokens_out)} tok` : ""}
            </span>
          </div>
          <p className="mt-1 text-sm">{step.description}</p>
          {!open && step.result_preview ? <p className="mt-1 line-clamp-2 text-xs text-ink-500 dark:text-ink-400">{step.result_preview}</p> : null}
        </div>
      </button>
      {open ? (
        <div className="mt-3 space-y-3 border-t border-ink-100 pt-3 dark:border-ink-900">
          {text ? <Markdown>{text}</Markdown> : <p className="text-sm text-ink-500">{step.result_preview}</p>}
          {files.length ? <p className="text-xs"><span className="font-medium">Files written:</span> <span className="font-mono">{files.join(", ")}</span></p> : null}
          {tests ? (
            <div className={`rounded-xl p-3 text-xs ${tests.ok ? "bg-emerald-50 text-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-200" : "bg-rose-50 text-rose-800 dark:bg-rose-950/30 dark:text-rose-200"}`}>
              <p className="font-semibold">pytest: {tests.ok ? "passed" : "failing"} ({tests.passed ?? 0} passed, {tests.failed ?? 0} failed)</p>
              {tests.output ? <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap font-mono text-[11px]">{tests.output}</pre> : null}
            </div>
          ) : null}
          {chunks.length ? (
            <div className="space-y-2">
              <p className="text-xs font-medium">Retrieved passages</p>
              {chunks.map((c, i) => (
                <blockquote key={c.chunk_id} className="rounded-lg border border-ink-200 p-2 text-xs dark:border-ink-800">
                  <p className="mb-1 font-medium text-ink-500">[{i + 1}] {c.source_id} · score {c.score.toFixed(2)}</p>
                  <p className="line-clamp-4 whitespace-pre-wrap">{c.text}</p>
                </blockquote>
              ))}
            </div>
          ) : null}
          {mistakes.length ? (
            <ul className="space-y-1 text-xs">
              {mistakes.map((m, i) => (
                <li key={i}>
                  <span className="font-medium">{m.severity}</span> · {m.kind}: {m.description}
                </li>
              ))}
            </ul>
          ) : null}
          {step.error ? <pre className="whitespace-pre-wrap rounded-lg bg-rose-50 p-2 font-mono text-[11px] text-rose-800 dark:bg-rose-950/30 dark:text-rose-200">{step.error}</pre> : null}
          {step.tool_calls?.length ? (
            <details className="text-xs">
              <summary className="cursor-pointer text-ink-500">{step.tool_calls.length} tool call(s)</summary>
              <pre className="mt-1 overflow-auto font-mono text-[11px]">{JSON.stringify(step.tool_calls, null, 2)}</pre>
            </details>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}
