"use client";

/**
 * Agent actions that are waiting for a person's decision.
 *
 * Shown at the top of every page so a request is seen wherever the user is,
 * including requests from runs started through an API key.  Renders nothing
 * when approval gates are off or nothing is waiting.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Hand, X } from "lucide-react";
import Link from "next/link";
import { toast } from "sonner";

import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { ApprovalRequest } from "@/lib/api/types";
import { actorLabel } from "@/lib/audit";

const POLL_WAITING_MS = 2000;
const POLL_IDLE_MS = 8000;

/** The JSON arguments, indented when they parse and as-is when they were cut short. */
export function prettyArguments(raw: string): string {
  try {
    return JSON.stringify(JSON.parse(raw), null, 2);
  } catch {
    return raw;
  }
}

function Request({ item, busy, onDecide }: { readonly item: ApprovalRequest; readonly busy: boolean; readonly onDecide: (approve: boolean) => void }): JSX.Element {
  return (
    <li className="rounded-xl border border-amber-300 bg-white p-3 dark:border-amber-700 dark:bg-ink-950/60">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-semibold text-ink-900 dark:text-ink-100">{item.summary}</p>
          <p className="mt-0.5 text-xs text-ink-600 dark:text-ink-300">
            Started by: {actorLabel(item.actor)}
            {item.run_id ? (
              <>
                {" · "}
                <Link href={`/runs/${item.run_id}`} className="font-medium text-brand-700 underline dark:text-brand-300">
                  open the run
                </Link>
              </>
            ) : null}
            {" · "}no answer in {Math.round(item.expires_in_s / 60) || 1} min counts as “deny”
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <button type="button" className="btn-ghost border border-ink-300 !py-1.5 text-xs dark:border-ink-700" disabled={busy} onClick={() => onDecide(false)} aria-label={`Deny: ${item.summary}`}>
            <X className="h-3.5 w-3.5" aria-hidden /> Deny
          </button>
          <button type="button" className="btn-primary !py-1.5 text-xs" disabled={busy} onClick={() => onDecide(true)} aria-label={`Approve: ${item.summary}`}>
            <Check className="h-3.5 w-3.5" aria-hidden /> Approve
          </button>
        </div>
      </div>
      <details className="mt-2">
        <summary className="cursor-pointer text-xs font-medium text-ink-700 dark:text-ink-200">What exactly it wants to do</summary>
        <pre tabIndex={0} className="mt-1.5 max-h-48 overflow-auto rounded-lg bg-ink-100 p-2 font-mono text-[11px] leading-relaxed text-ink-800 dark:bg-ink-900 dark:text-ink-200">
          {prettyArguments(item.arguments)}
        </pre>
      </details>
    </li>
  );
}

export function ApprovalsBanner(): JSX.Element | null {
  const qc = useQueryClient();
  const approvals = useQuery({
    queryKey: ["approvals"],
    queryFn: api.listApprovals,
    // Keep asking while gates are on; stop when the server says they are off.
    refetchInterval: (q) => (q.state.data && !q.state.data.enabled ? false : q.state.data?.pending.length ? POLL_WAITING_MS : POLL_IDLE_MS),
    retry: false,
  });
  const decide = useMutation({
    mutationFn: ({ id, approve }: { id: string; approve: boolean }) => api.decideApproval(id, approve),
    onSuccess: (item) => {
      toast.success(item.status === "approved" ? "Approved" : "Denied", { description: item.summary });
      void qc.invalidateQueries({ queryKey: ["approvals"] });
    },
    onError: (err) => {
      toast.error("Could not record the decision", { description: errorMessage(err) });
      void qc.invalidateQueries({ queryKey: ["approvals"] });
    },
  });

  const pending = approvals.data?.pending ?? [];
  if (!approvals.data?.enabled || pending.length === 0) return null;
  return (
    <section role="alert" aria-label="Actions waiting for your approval" className="rounded-2xl border border-amber-300 bg-amber-50 p-4 dark:border-amber-800 dark:bg-amber-950/30">
      <h2 className="flex items-center gap-2 text-sm font-semibold text-amber-900 dark:text-amber-200">
        <Hand className="h-4 w-4" aria-hidden />
        {pending.length === 1 ? "An agent is waiting for your approval" : `${pending.length} agent actions are waiting for your approval`}
      </h2>
      <ul className="mt-3 space-y-2">
        {pending.map((item) => (
          <Request key={item.id} item={item} busy={decide.isPending} onDecide={(approve) => decide.mutate({ id: item.id, approve })} />
        ))}
      </ul>
    </section>
  );
}
