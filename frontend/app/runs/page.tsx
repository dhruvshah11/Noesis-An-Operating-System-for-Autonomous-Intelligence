"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Play, Workflow } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, PageHeader, Spinner, StatusPill, TextArea } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";
import { formatDurationMs, formatNumber, timeAgo } from "@/lib/format";

export default function RunsPage(): JSX.Element {
  const { phase } = useAuth();
  const router = useRouter();
  const qc = useQueryClient();
  const [goal, setGoal] = useState("");
  const runs = useQuery({ queryKey: ["runs"], queryFn: () => api.listRuns(), enabled: phase === "authenticated", refetchInterval: 4000 });
  const start = useMutation({
    mutationFn: (g: string) => api.startRun(g),
    onSuccess: (r) => {
      void qc.invalidateQueries({ queryKey: ["runs"] });
      router.push(`/runs/${r.run_id}`);
    },
    onError: (err) => toast.error("Could not start the run", { description: errorMessage(err) }),
  });
  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    if (goal.trim().length >= 5) start.mutate(goal.trim());
  };

  return (
    <DashboardShell>
      <PageHeader eyebrow="Runs" title="Run history" description="Every goal becomes a run: plan → agent steps (each a kernel-gated agent) → synthesis → critic → executor sign-off. Standalone runs here have no chat thread." />
      <Card title="Start a standalone run">
        <form onSubmit={onSubmit} className="flex flex-col gap-3 md:flex-row md:items-end">
          <TextArea rows={2} value={goal} onChange={(e) => setGoal(e.target.value)} placeholder="Goal for Noesis…" aria-label="Run goal" className="md:flex-1" />
          <button type="submit" className="btn-primary" disabled={start.isPending || goal.trim().length < 5}>
            <Play className="h-4 w-4" aria-hidden /> {start.isPending ? "Starting…" : "Run"}
          </button>
        </form>
      </Card>
      <Card title="Runs" padded={false}>
        <div className="overflow-x-auto px-5 pb-5">
          {runs.isLoading ? (
            <Spinner />
          ) : runs.isError ? (
            <ErrorBox error={runs.error} onRetry={() => void runs.refetch()} />
          ) : (runs.data ?? []).length === 0 ? (
            <EmptyState icon={<Workflow className="h-6 w-6" />} title="No runs since the backend started" hint="Run history is kept in memory; each step’s result is stored permanently and stays reachable from its run link." />
          ) : (
            <table className="w-full min-w-[720px] text-sm">
              <thead className="text-left text-xs text-ink-500">
                <tr>
                  <th className="py-2 font-medium">Status</th>
                  <th className="py-2 font-medium">Goal</th>
                  <th className="py-2 font-medium">Steps</th>
                  <th className="py-2 font-medium">Tokens</th>
                  <th className="py-2 font-medium">Duration</th>
                  <th className="py-2 text-right font-medium">Started</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-ink-100 dark:divide-ink-900">
                {(runs.data ?? []).map((r) => (
                  <tr key={r.run_id} className="hover:bg-ink-50 dark:hover:bg-ink-900/40">
                    <td className="py-2.5 pr-3"><StatusPill status={r.status} /></td>
                    <td className="max-w-md py-2.5 pr-3">
                      <Link href={`/runs/${r.run_id}`} className="line-clamp-1 font-medium hover:text-brand-600 dark:hover:text-brand-300">{r.goal}</Link>
                      {r.current_step ? <p className="line-clamp-1 text-xs text-ink-500">{r.current_step}</p> : null}
                    </td>
                    <td className="py-2.5 pr-3 tabular-nums">{r.steps_done}/{r.steps_total || "?"}</td>
                    <td className="py-2.5 pr-3 tabular-nums">{formatNumber((r.tokens_in ?? 0) + (r.tokens_out ?? 0))}</td>
                    <td className="py-2.5 pr-3 tabular-nums">{r.duration_ms ? formatDurationMs(r.duration_ms) : "—"}</td>
                    <td className="py-2.5 text-right text-xs text-ink-500">{timeAgo(r.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </Card>
    </DashboardShell>
  );
}
