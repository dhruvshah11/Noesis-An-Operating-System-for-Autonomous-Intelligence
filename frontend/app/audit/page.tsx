"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { Download, ShieldAlert, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, PageHeader, Select, Spinner, Stat } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { AuditEntry } from "@/lib/api/types";
import { actionLabel, actorLabel } from "@/lib/audit";
import { useAuth } from "@/lib/auth";
import { cn, formatDurationMs } from "@/lib/format";

const PAGE = 100;

const OUTCOME_STYLE: Record<AuditEntry["outcome"], string> = {
  ok: "bg-emerald-50 text-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300",
  denied: "bg-rose-50 text-rose-800 dark:bg-rose-950/40 dark:text-rose-300",
  error: "bg-amber-50 text-amber-900 dark:bg-amber-950/40 dark:text-amber-200",
};
const OUTCOME_LABEL: Record<AuditEntry["outcome"], string> = { ok: "Allowed", denied: "Denied", error: "Error" };

export default function AuditPage(): JSX.Element {
  const { user, phase } = useAuth();
  const ready = phase === "authenticated";
  const [everyone, setEveryone] = useState(false);
  const [outcome, setOutcome] = useState("");
  const [older, setOlder] = useState<AuditEntry[]>([]);
  const [cursor, setCursor] = useState<number | null>(null);

  const reset = (): void => {
    setOlder([]);
    setCursor(null);
  };
  const latest = useQuery({
    queryKey: ["audit", everyone, outcome],
    queryFn: () => api.listAudit({ everyone, outcome: outcome || undefined, limit: PAGE }),
    enabled: ready,
    refetchInterval: 5000,
  });
  const more = useMutation({
    mutationFn: (beforeSeq: number) => api.listAudit({ everyone, outcome: outcome || undefined, limit: PAGE, beforeSeq }),
    onSuccess: (page) => {
      setOlder((prev) => [...prev, ...page.entries]);
      setCursor(page.nextBeforeSeq ?? -1);
    },
    onError: (err) => toast.error("Could not load older entries", { description: errorMessage(err) }),
  });
  const verify = useMutation({
    mutationFn: api.verifyAudit,
    onError: (err) => toast.error("Verification failed to run", { description: errorMessage(err) }),
  });
  const download = useMutation({
    mutationFn: () => api.exportAudit(everyone),
    onSuccess: (blob) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "noesis-audit-log.jsonl";
      a.click();
      URL.revokeObjectURL(url);
    },
    onError: (err) => toast.error("Export failed", { description: errorMessage(err) }),
  });

  const first = latest.data?.entries ?? [];
  const oldestFirst = first.at(-1)?.seq ?? Infinity;
  const entries = [...first, ...older.filter((e) => e.seq < oldestFirst)];
  const nextBefore = cursor === null ? latest.data?.nextBeforeSeq ?? null : cursor > 0 ? cursor : null;
  const summary = latest.data?.summary;
  const result = verify.data;

  return (
    <DashboardShell>
      <PageHeader
        eyebrow="Audit log"
        title="Audit log"
        description="A permanent record of what agents and API keys did: every model call, tool call, document search and memory access, allowed or denied. Entries are chained by hash, so a later edit or deletion shows up when the chain is verified."
      />

      <div className="grid gap-4 sm:grid-cols-3">
        <Stat label="Entries" value={summary ? summary.total.toLocaleString() : "—"} hint={everyone ? "all users" : "your activity"} />
        <Stat label="Denied" value={summary ? summary.denied.toLocaleString() : "—"} hint="refused by the kernel or by a key's scopes" />
        <Stat label="Errors" value={summary ? summary.error.toLocaleString() : "—"} hint="calls that were allowed but failed" />
      </div>

      <Card
        className="mt-6"
        title="Integrity"
        actions={
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn-ghost border border-ink-200 !py-1.5 text-xs dark:border-ink-800" onClick={() => download.mutate()} disabled={download.isPending}>
              <Download className="h-3.5 w-3.5" aria-hidden /> Export JSONL
            </button>
            <button type="button" className="btn-primary !py-1.5 text-xs" onClick={() => verify.mutate()} disabled={verify.isPending}>
              <ShieldCheck className="h-3.5 w-3.5" aria-hidden /> {verify.isPending ? "Verifying…" : "Verify chain"}
            </button>
          </div>
        }
      >
        {result ? (
          <div
            role="status"
            className={cn(
              "flex items-start gap-3 rounded-xl p-3 text-sm",
              result.ok ? "bg-emerald-50 text-emerald-900 dark:bg-emerald-950/30 dark:text-emerald-200" : "bg-rose-50 text-rose-900 dark:bg-rose-950/30 dark:text-rose-200",
            )}
          >
            {result.ok ? <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0" aria-hidden /> : <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0" aria-hidden />}
            <div className="min-w-0">
              {result.ok ? (
                <>
                  <p className="font-semibold">Chain intact: {result.entries_checked.toLocaleString()} entries verified.</p>
                  {result.head_hash ? (
                    <>
                      <p className="mt-1 text-xs">
                        Head hash (entry {result.last_seq}): <code className="break-all font-mono">{result.head_hash}</code>
                      </p>
                      <p className="mt-1 text-xs">
                        Keep a copy of this hash outside this machine. If a later export still contains it at entry {result.last_seq}, nothing up to that entry has been rewritten.
                      </p>
                    </>
                  ) : null}
                </>
              ) : (
                <>
                  <p className="font-semibold">Chain broken at entry {result.broken_at}.</p>
                  <p className="mt-1 text-xs">
                    {result.reason}. {result.entries_checked.toLocaleString()} earlier entries verified.
                  </p>
                </>
              )}
            </div>
          </div>
        ) : (
          <p className="text-sm text-ink-600 dark:text-ink-300">
            “Verify chain” recomputes every entry’s hash from the first entry to the last and checks that each one links to the one before it.
          </p>
        )}
      </Card>

      <Card
        className="mt-6"
        padded={false}
        title="Entries"
        actions={
          <div className="flex flex-wrap items-center gap-3 pr-5 pt-5 text-xs">
            {user?.is_admin ? (
              <label className="inline-flex items-center gap-2">
                <input type="checkbox" checked={everyone} onChange={(e) => { setEveryone(e.target.checked); reset(); }} /> All users
              </label>
            ) : null}
            <Select aria-label="Filter by outcome" className="!w-auto !py-1.5 text-xs" value={outcome} onChange={(e) => { setOutcome(e.target.value); reset(); }}>
              <option value="">All outcomes</option>
              <option value="ok">Allowed</option>
              <option value="denied">Denied</option>
              <option value="error">Errors</option>
            </Select>
          </div>
        }
      >
        {latest.isLoading ? (
          <div className="p-5"><Spinner /></div>
        ) : latest.isError ? (
          <div className="p-5"><ErrorBox error={latest.error} onRetry={() => void latest.refetch()} /></div>
        ) : entries.length === 0 ? (
          <div className="p-5">
            <EmptyState title="Nothing recorded yet" hint="Start a chat or a run, or use an API key: each agent action appears here." />
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="border-y border-ink-200 bg-ink-50 text-xs text-ink-500 dark:border-ink-800 dark:bg-ink-900/40">
                <tr>
                  <th scope="col" className="px-5 py-2 font-medium">#</th>
                  <th scope="col" className="px-3 py-2 font-medium">Time</th>
                  <th scope="col" className="px-3 py-2 font-medium">Who</th>
                  <th scope="col" className="px-3 py-2 font-medium">Action</th>
                  <th scope="col" className="px-3 py-2 font-medium">Target</th>
                  <th scope="col" className="px-3 py-2 font-medium">Outcome</th>
                  <th scope="col" className="px-5 py-2 text-right font-medium">Took</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-ink-100 dark:divide-ink-900">
                {entries.map((e) => (
                  <tr key={e.seq} className={e.outcome === "denied" ? "bg-rose-50/40 dark:bg-rose-950/10" : undefined}>
                    <td className="px-5 py-2 font-mono text-xs text-ink-500" title={`hash ${e.hash}`}>{e.seq}</td>
                    <td className="whitespace-nowrap px-3 py-2 text-xs text-ink-600 dark:text-ink-300">{new Date(e.ts).toLocaleString()}</td>
                    <td className="px-3 py-2">
                      <span className="block text-xs font-medium">{actorLabel(e.actor)}</span>
                      {e.agent_id ? <span className="block font-mono text-[11px] text-ink-500">{e.agent_id}</span> : null}
                    </td>
                    <td className="px-3 py-2 text-xs">{actionLabel(e)}</td>
                    <td className="max-w-[18rem] px-3 py-2 text-xs">
                      <span className="block truncate font-mono" title={e.target ?? undefined}>{e.target ?? "—"}</span>
                      {e.detail ? <span className="block truncate text-[11px] text-ink-500" title={e.detail}>{e.detail}</span> : null}
                    </td>
                    <td className="px-3 py-2">
                      <span className={cn("inline-flex rounded-full px-2 py-0.5 text-xs font-medium", OUTCOME_STYLE[e.outcome])}>{OUTCOME_LABEL[e.outcome]}</span>
                    </td>
                    <td className="whitespace-nowrap px-5 py-2 text-right text-xs text-ink-500">{e.latency_ms === null ? "—" : formatDurationMs(e.latency_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {nextBefore ? (
              <div className="p-4 text-center">
                <button type="button" className="btn-ghost border border-ink-200 text-xs dark:border-ink-800" onClick={() => more.mutate(nextBefore)} disabled={more.isPending}>
                  {more.isPending ? "Loading…" : "Load older entries"}
                </button>
              </div>
            ) : null}
          </div>
        )}
      </Card>
    </DashboardShell>
  );
}
