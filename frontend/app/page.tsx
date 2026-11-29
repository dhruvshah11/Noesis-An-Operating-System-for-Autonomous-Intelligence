"use client";

import { useQuery } from "@tanstack/react-query";
import { Activity, ArrowRight, Bot, BrainCircuit, Coins, FileSearch, MessageSquare, Plus, Workflow } from "lucide-react";
import Link from "next/link";

import { Card, EmptyState, ErrorBox, PageHeader, Spinner, Stat, StatusPill } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import type { RunSummary } from "@/lib/api/types";
import { useAuth } from "@/lib/auth";
import { formatDurationMs, formatNumber, timeAgo } from "@/lib/format";

function ModelBanner(): JSX.Element | null {
  const { data } = useQuery({ queryKey: ["llm-status"], queryFn: api.llmStatus });
  if (!data || data.enabled) return null;
  return (
    <div className="rounded-2xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-100">
      <p className="font-semibold">No language model connected — agents are running their deterministic fallbacks.</p>
      <p className="mt-1">{data.reason}</p>
      <p className="mt-1">
        For a local model run <code className="font-mono">ollama pull {data.model}</code>, then use <Link className="underline" href="/settings">Settings → Re-check model</Link>.
      </p>
    </div>
  );
}

function RunRow({ run }: { readonly run: RunSummary }): JSX.Element {
  const href = run.conversation_id ? `/conversations/${run.conversation_id}` : `/runs/${run.run_id}`;
  return (
    <li>
      <Link href={href} className="flex items-center gap-3 rounded-xl px-3 py-2.5 transition hover:bg-ink-50 dark:hover:bg-ink-900/50">
        <StatusPill status={run.status} />
        <span className="min-w-0 flex-1 truncate text-sm">{run.goal}</span>
        <span className="hidden shrink-0 text-xs tabular-nums text-ink-500 sm:inline">
          {run.steps_done}/{run.steps_total || "?"} steps
        </span>
        <span className="w-20 shrink-0 text-right text-xs text-ink-500">{timeAgo(run.created_at)}</span>
      </Link>
    </li>
  );
}

export default function DashboardPage(): JSX.Element {
  const { user, phase } = useAuth();
  const ready = phase === "authenticated";
  const runs = useQuery({ queryKey: ["runs"], queryFn: () => api.listRuns(), enabled: ready, refetchInterval: 5000 });
  const convs = useQuery({ queryKey: ["conversations", ""], queryFn: () => api.listConversations(), enabled: ready });
  const docs = useQuery({ queryKey: ["documents"], queryFn: api.listDocuments, enabled: ready });
  const mems = useQuery({ queryKey: ["memory", ""], queryFn: () => api.listMemory(), enabled: ready });
  const kernel = useQuery({ queryKey: ["kernel-state"], queryFn: api.kernelState, enabled: ready, refetchInterval: 10_000 });

  const allRuns = runs.data ?? [];
  const finished = allRuns.filter((r) => ["succeeded", "needs_review", "failed"].includes(r.status));
  const succeeded = finished.filter((r) => r.status === "succeeded").length;
  const tokens = allRuns.reduce((acc, r) => acc + (r.tokens_in ?? 0) + (r.tokens_out ?? 0), 0);
  const active = allRuns.filter((r) => ["queued", "planning", "running"].includes(r.status)).length;
  const chunks = (docs.data ?? []).reduce((acc, d) => acc + d.chunk_count, 0);

  return (
    <DashboardShell>
      <PageHeader
        eyebrow="Dashboard"
        title={`Welcome${user?.full_name ? `, ${user.full_name.split(" ")[0]}` : ""}`}
        description="Give Noesis a goal; the planner splits it into steps, specialist agents execute them under kernel-enforced capabilities, and the executor signs off the result."
        actions={
          <Link href="/conversations?new=1" className="btn-primary">
            <Plus className="h-4 w-4" aria-hidden /> New chat
          </Link>
        }
      />
      <ModelBanner />

      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Stat label="Runs (this session)" value={formatNumber(allRuns.length, 0)} hint={active ? `${active} active now` : finished.length ? `${succeeded}/${finished.length} signed off` : "No runs yet"} icon={<Workflow className="h-4 w-4" />} />
        <Stat label="Model tokens" value={formatNumber(tokens)} hint="prompt + completion, all runs" icon={<Coins className="h-4 w-4" />} />
        <Stat label="Documents" value={formatNumber(docs.data?.length ?? 0, 0)} hint={`${formatNumber(chunks, 0)} searchable chunks`} icon={<FileSearch className="h-4 w-4" />} />
        <Stat label="Memories" value={formatNumber(mems.data?.length ?? 0, 0)} hint="long-term, per user" icon={<BrainCircuit className="h-4 w-4" />} />
      </div>

      <div className="grid gap-6 xl:grid-cols-3">
        <Card
          className="xl:col-span-2"
          title="Recent runs"
          actions={
            <Link href="/runs" className="inline-flex items-center gap-1 text-xs font-medium text-brand-600 dark:text-brand-300">
              All runs <ArrowRight className="h-3.5 w-3.5" />
            </Link>
          }
        >
          {runs.isLoading ? (
            <Spinner />
          ) : runs.isError ? (
            <ErrorBox error={runs.error} onRetry={() => void runs.refetch()} />
          ) : allRuns.length === 0 ? (
            <EmptyState
              title="No runs yet"
              hint="Type a goal into “Ask Noesis” above, or start a chat. Run history lives in memory until the backend restarts; step results are stored permanently."
            />
          ) : (
            <ul className="-mx-3 divide-y divide-ink-100 dark:divide-ink-900">{allRuns.slice(0, 8).map((r) => <RunRow key={r.run_id} run={r} />)}</ul>
          )}
        </Card>

        <div className="space-y-6">
          <Card title="Quick actions">
            <div className="grid grid-cols-2 gap-2">
              {[
                { href: "/conversations?new=1", label: "New chat", Icon: MessageSquare },
                { href: "/documents", label: "Add documents", Icon: FileSearch },
                { href: "/agents", label: "Agent playground", Icon: Bot },
                { href: "/metrics", label: "Kernel traces", Icon: Activity },
              ].map(({ href, label, Icon }) => (
                <Link key={href} href={href} className="flex items-center gap-2 rounded-xl border border-ink-200 px-3 py-3 text-sm font-medium transition hover:border-brand-300 hover:bg-brand-50/50 dark:border-ink-800 dark:hover:border-brand-800 dark:hover:bg-brand-950/30">
                  <Icon className="h-4 w-4 text-brand-600 dark:text-brand-300" aria-hidden /> {label}
                </Link>
              ))}
            </div>
          </Card>

          <Card title="Kernel">
            {kernel.data ? (
              <dl className="grid grid-cols-2 gap-3 text-sm">
                <div>
                  <dt className="text-xs text-ink-500">State</dt>
                  <dd className="mt-0.5"><StatusPill status={kernel.data.kernel_state === "running" ? "pass" : typeof kernel.data.kernel_state === "string" ? kernel.data.kernel_state : "unknown"} /></dd>
                </div>
                <div>
                  <dt className="text-xs text-ink-500">Uptime</dt>
                  <dd className="mt-0.5 tabular-nums">{formatDurationMs(Number(kernel.data.uptime_s ?? 0) * 1000)}</dd>
                </div>
                <div>
                  <dt className="text-xs text-ink-500">Syscall handlers</dt>
                  <dd className="mt-0.5 tabular-nums">{Array.isArray(kernel.data.handlers_registered) ? kernel.data.handlers_registered.length : "—"}</dd>
                </div>
                <div>
                  <dt className="text-xs text-ink-500">Spans captured</dt>
                  <dd className="mt-0.5 tabular-nums">{formatNumber(Number(kernel.data.spans_captured ?? 0), 0)}</dd>
                </div>
              </dl>
            ) : kernel.isError ? (
              <ErrorBox error={kernel.error} />
            ) : (
              <Spinner />
            )}
          </Card>

          <Card title="Recent chats" actions={<Link href="/conversations" className="text-xs font-medium text-brand-600 dark:text-brand-300">All</Link>}>
            {(convs.data ?? []).length === 0 ? (
              <p className="text-sm text-ink-500">No conversations yet.</p>
            ) : (
              <ul className="space-y-1">
                {(convs.data ?? []).slice(0, 5).map((c) => (
                  <li key={c.id}>
                    <Link href={`/conversations/${c.id}`} className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-sm hover:bg-ink-50 dark:hover:bg-ink-900/50">
                      <span className="truncate">{c.title}</span>
                      <span className="shrink-0 text-xs text-ink-500">{timeAgo(c.updated_at)}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </div>
      </div>
    </DashboardShell>
  );
}
