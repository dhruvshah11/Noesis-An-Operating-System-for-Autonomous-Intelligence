"use client";

import { useQuery } from "@tanstack/react-query";
import { ShieldAlert } from "lucide-react";
import { useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import { Card, ErrorBox, PageHeader, Spinner, Stat, StatusPill } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import type { Span } from "@/lib/api/types";
import { useAuth } from "@/lib/auth";
import { cn, formatCurrencyUSD, formatDurationMs, formatNumber, timeAgo } from "@/lib/format";

function asText(v: unknown, fallback: string): string {
  return typeof v === "string" || typeof v === "number" ? String(v) : fallback;
}

function SyscallChart({ spans }: { readonly spans: readonly Span[] }): JSX.Element {
  const data = useMemo(() => {
    const by: Record<string, { syscall: string; ok: number; failed: number; denied: number }> = {};
    for (const s of spans) {
      if (!s.syscall) continue;
      const row = (by[s.syscall] ??= { syscall: s.syscall, ok: 0, failed: 0, denied: 0 });
      if (s.denied) row.denied += 1;
      else if (s.success) row.ok += 1;
      else row.failed += 1;
    }
    return Object.values(by).sort((a, b) => b.ok + b.failed + b.denied - (a.ok + a.failed + a.denied));
  }, [spans]);
  if (!data.length) return <p className="text-sm text-ink-500">No syscalls recorded yet — run something.</p>;
  const summary = data.map((d) => `${d.syscall}: ${d.ok} ok, ${d.failed} failed, ${d.denied} denied`).join("; ");
  return (
    <div className="h-64" role="img" aria-label={`Syscall counts by type. ${summary}`}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 8, right: 8, bottom: 8, left: -16 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="currentColor" className="text-ink-200 dark:text-ink-800" />
          <XAxis dataKey="syscall" tick={{ fontSize: 11 }} stroke="currentColor" className="text-ink-500" />
          <YAxis allowDecimals={false} tick={{ fontSize: 11 }} stroke="currentColor" className="text-ink-500" />
          <Tooltip contentStyle={{ borderRadius: 12, fontSize: 12 }} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          <Bar dataKey="ok" stackId="a" fill="#3462ff" name="ok" />
          <Bar dataKey="failed" stackId="a" fill="#f59e0b" name="failed" />
          <Bar dataKey="denied" stackId="a" fill="#ef4444" name="denied" radius={[4, 4, 0, 0]} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

function UsageSummary(): JSX.Element | null {
  const { user } = useAuth();
  const q = useQuery({ queryKey: ["observability"], queryFn: () => api.observability(24 * 3600), enabled: Boolean(user?.is_admin), refetchInterval: 15_000 });
  if (!user?.is_admin) return null;
  if (q.isLoading) return <Spinner />;
  if (q.isError) return <ErrorBox error={q.error} />;
  const d = q.data as { total_requests?: number; total_prompt_tokens?: number; total_completion_tokens?: number; total_token_cost_usd?: number; latency_p50_ms?: number; latency_p95_ms?: number; tools?: { tool_name: string; invocations: number; p95_ms: number; errors: number }[] };
  return (
    <Card title="Model & tool usage (24 h, admin)">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat label="Agent steps" value={formatNumber(d.total_requests ?? 0, 0)} />
        <Stat label="Tokens" value={formatNumber((d.total_prompt_tokens ?? 0) + (d.total_completion_tokens ?? 0))} />
        <Stat label="Step latency p50 / p95" value={`${formatDurationMs(d.latency_p50_ms ?? 0)} / ${formatDurationMs(d.latency_p95_ms ?? 0)}`} />
        <Stat label="Est. cost" value={formatCurrencyUSD(d.total_token_cost_usd ?? 0)} hint="local models cost $0" />
      </div>
      {d.tools?.length ? (
        <table className="mt-4 w-full text-sm">
          <thead className="text-left text-xs text-ink-500">
            <tr><th className="py-1 font-medium">Tool</th><th className="py-1 font-medium">Calls</th><th className="py-1 font-medium">p95</th><th className="py-1 font-medium">Errors</th></tr>
          </thead>
          <tbody>
            {d.tools.map((t) => (
              <tr key={t.tool_name} className="border-t border-ink-100 dark:border-ink-900">
                <td className="py-1.5 font-mono text-xs">{t.tool_name}</td>
                <td className="py-1.5 tabular-nums">{t.invocations}</td>
                <td className="py-1.5 tabular-nums">{formatDurationMs(t.p95_ms)}</td>
                <td className={cn("py-1.5 tabular-nums", t.errors && "text-rose-600")}>{t.errors}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </Card>
  );
}

export default function ObservabilityPage(): JSX.Element {
  const { phase } = useAuth();
  const ready = phase === "authenticated";
  const state = useQuery({ queryKey: ["kernel-state"], queryFn: api.kernelState, enabled: ready, refetchInterval: 5000 });
  const stats = useQuery({ queryKey: ["kernel-stats"], queryFn: api.kernelStats, enabled: ready, refetchInterval: 10_000 });
  const traces = useQuery({ queryKey: ["kernel-traces"], queryFn: () => api.kernelTraces(500), enabled: ready, refetchInterval: 4000 });
  const [deniedOnly, setDeniedOnly] = useState(false);
  const [syscall, setSyscall] = useState("");
  const spans = useMemo(() => (traces.data?.spans ?? []).filter((s) => s.syscall).reverse(), [traces.data]);
  const shown = spans.filter((s) => (!deniedOnly || s.denied) && (!syscall || s.syscall === syscall)).slice(0, 200);
  const denied = spans.filter((s) => s.denied).length;
  const syscalls = [...new Set(spans.map((s) => s.syscall ?? ""))].filter(Boolean).sort();
  const profiles = (stats.data?.model_router?.profiles as Record<string, unknown>[] | undefined) ?? [];
  const scheduler = stats.data?.scheduler ?? {};

  return (
    <DashboardShell>
      <PageHeader eyebrow="Observability" title="Kernel & traces" description="Every model call, tool call and memory/RAG lookup an agent makes is a kernel syscall, checked against that step’s capabilities and recorded here." />
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Stat label="Kernel" value={<StatusPill status={state.data?.kernel_state === "running" ? "pass" : asText(state.data?.kernel_state, "…")} />} hint={state.data ? `up ${formatDurationMs(Number(state.data.uptime_s ?? 0) * 1000)}` : undefined} />
        <Stat label="Syscalls (last 500)" value={formatNumber(spans.length, 0)} hint={`${Array.isArray(state.data?.handlers_registered) ? state.data.handlers_registered.length : "—"} handlers`} />
        <Stat label="Denied by capability check" value={<span className={cn(denied && "text-rose-600 dark:text-rose-300")}>{denied}</span>} icon={<ShieldAlert className="h-4 w-4" />} />
        <Stat label="Active agents" value={formatNumber(Number(state.data?.agents_registered ?? 0), 0)} hint={`${formatNumber(Number(scheduler.tasks_done ?? 0), 0)} scheduler tasks done`} />
      </div>

      <Card title="Syscalls by type">{traces.isLoading ? <Spinner /> : traces.isError ? <ErrorBox error={traces.error} /> : <SyscallChart spans={spans} />}</Card>
      <UsageSummary />

      <Card
        title="Trace log"
        padded={false}
        actions={
          <div className="flex items-center gap-2">
            <select value={syscall} onChange={(e) => setSyscall(e.target.value)} className="rounded-lg border border-ink-200 bg-transparent px-2 py-1 text-xs dark:border-ink-800" aria-label="Filter syscall">
              <option value="">all syscalls</option>
              {syscalls.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
            <label className="flex items-center gap-1.5 text-xs">
              <input type="checkbox" checked={deniedOnly} onChange={(e) => setDeniedOnly(e.target.checked)} className="accent-rose-600" /> denied only
            </label>
          </div>
        }
      >
        <div className="max-h-[480px] overflow-auto px-5 pb-5">
          <table className="w-full min-w-[720px] text-xs">
            <thead className="sticky top-0 bg-white text-left text-ink-500 dark:bg-[rgb(var(--surface))]">
              <tr>
                <th className="py-2 font-medium">When</th>
                <th className="py-2 font-medium">Syscall</th>
                <th className="py-2 font-medium">Agent</th>
                <th className="py-2 font-medium">Target</th>
                <th className="py-2 font-medium">Result</th>
                <th className="py-2 text-right font-medium">Latency</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-ink-100 dark:divide-ink-900">
              {shown.map((s) => (
                <tr key={s.span_id ?? s.ts} className={cn(s.denied && "bg-rose-50/60 dark:bg-rose-950/20")}>
                  <td className="py-1.5 pr-2 text-ink-500">{timeAgo(s.ts)}</td>
                  <td className="py-1.5 pr-2 font-mono">{s.syscall}</td>
                  <td className="py-1.5 pr-2 font-mono">{s.agent_id ?? "—"}</td>
                  <td className="py-1.5 pr-2 font-mono">{s.target ?? "—"}</td>
                  <td className="py-1.5 pr-2">
                    {s.denied ? <span className="font-semibold text-rose-600">denied</span> : s.success ? <span className="text-emerald-600">ok</span> : <span className="text-amber-600" title={s.error ?? ""}>error</span>}
                  </td>
                  <td className="py-1.5 text-right tabular-nums">{formatDurationMs(s.latency_ms ?? 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!shown.length && !traces.isLoading ? <p className="py-6 text-center text-sm text-ink-500">No matching spans.</p> : null}
        </div>
      </Card>

      <Card title="Model router profiles">
        {stats.isLoading ? <Spinner /> : profiles.length === 0 ? <p className="text-sm text-ink-500">No profiles.</p> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[640px] text-xs">
              <thead className="text-left text-ink-500">
                <tr><th className="py-1.5 font-medium">Provider</th><th className="py-1.5 font-medium">Model</th><th className="py-1.5 font-medium">Class</th><th className="py-1.5 font-medium">Context</th><th className="py-1.5 font-medium">$/1K in · out</th><th className="py-1.5 font-medium">GPU</th></tr>
              </thead>
              <tbody className="divide-y divide-ink-100 dark:divide-ink-900">
                {profiles.map((p) => (
                  <tr key={`${String(p.provider)}-${String(p.model_id)}`}>
                    <td className="py-1.5">{String(p.provider)}</td>
                    <td className="py-1.5 font-mono">{String(p.model_id)}</td>
                    <td className="py-1.5">{String(p.model_class)}</td>
                    <td className="py-1.5 tabular-nums">{formatNumber(Number(p.context_tokens), 0)}</td>
                    <td className="py-1.5 tabular-nums">{Number(p.input_cost_per_1k).toFixed(4)} · {Number(p.output_cost_per_1k).toFixed(4)}</td>
                    <td className="py-1.5">{p.requires_gpu ? `${asText(p.vram_gb_required, "?")} GB` : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </DashboardShell>
  );
}
