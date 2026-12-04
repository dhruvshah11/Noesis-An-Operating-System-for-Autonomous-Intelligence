"use client";

import { ShieldCheck, ShieldQuestion, ShieldX } from "lucide-react";

import { Card } from "@/components/common";
import type { RunOutcome } from "@/lib/api/types";
import { formatDurationMs, formatNumber } from "@/lib/format";

const AXIS_LABEL: Record<string, string> = {
  structure: "Structure",
  clarity: "Clarity",
  citation_support: "Citations",
  completeness: "Completeness",
  correctness: "Correctness",
  grammar: "Grammar",
};

export function VerdictCard({ outcome }: { readonly outcome: RunOutcome }): JSX.Element {
  const decision = outcome.verdict.decision;
  const Icon = decision === "signoff" ? ShieldCheck : decision === "replan" ? ShieldQuestion : ShieldX;
  const tone =
    decision === "signoff"
      ? "text-emerald-600 dark:text-emerald-300"
      : decision === "replan"
        ? "text-amber-600 dark:text-amber-300"
        : "text-rose-600 dark:text-rose-300";
  const violations = outcome.verdict.tristate?.violations ?? [];
  const scores = outcome.critic?.quality_scores ?? {};
  return (
    <Card title="Executor verdict">
      <div className="flex items-center gap-3">
        <Icon className={`h-8 w-8 ${tone}`} aria-hidden />
        <div>
          <p className={`text-sm font-semibold ${tone}`}>{decision === "signoff" ? "Signed off" : decision === "replan" ? "Needs review" : "Rejected"}</p>
          <p className="text-xs text-ink-500">confidence {(outcome.verdict.confidence ?? 0).toFixed(2)}</p>
        </div>
      </div>
      {violations.length ? (
        <ul className="mt-3 space-y-1 text-xs text-ink-600 dark:text-ink-300">
          {violations.map((v) => (
            <li key={v}>• {v.replace(/_/g, " ")}</li>
          ))}
        </ul>
      ) : null}
      {Object.keys(scores).length ? (
        <div className="mt-4 space-y-1.5">
          <p className="text-xs font-medium text-ink-500">Critic{outcome.critic?.mode === "llm" ? " (model)" : " (heuristic)"}</p>
          {Object.entries(scores).map(([axis, v]) => (
            <div key={axis} className="flex items-center gap-2 text-xs">
              <span className="w-24 shrink-0 text-ink-500">{AXIS_LABEL[axis] ?? axis}</span>
              <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-ink-200 dark:bg-ink-800">
                <div className="h-full rounded-full bg-brand-500" style={{ width: `${Math.round(v * 100)}%` }} />
              </div>
              <span className="w-8 text-right tabular-nums">{v.toFixed(2)}</span>
            </div>
          ))}
        </div>
      ) : null}
      <dl className="mt-4 grid grid-cols-3 gap-2 border-t border-ink-100 pt-3 text-xs dark:border-ink-900">
        <div>
          <dt className="text-ink-500">Duration</dt>
          <dd className="tabular-nums">{formatDurationMs(outcome.duration_ms ?? 0)}</dd>
        </div>
        <div>
          <dt className="text-ink-500">Tokens</dt>
          <dd className="tabular-nums">{formatNumber((outcome.tokens_in ?? 0) + (outcome.tokens_out ?? 0))}</dd>
        </div>
        <div>
          <dt className="text-ink-500">Model</dt>
          <dd className="truncate" title={outcome.llm_model ?? "none"}>{outcome.llm_model ?? "heuristic"}</dd>
        </div>
      </dl>
    </Card>
  );
}
