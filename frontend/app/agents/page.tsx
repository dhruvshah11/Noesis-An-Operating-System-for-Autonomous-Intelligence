"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { Bot, Play, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";

import { Card, ErrorBox, PageHeader, Spinner, StatusPill, TextArea } from "@/components/common";
import { Markdown } from "@/components/common/Markdown";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import type { AgentInfo } from "@/lib/api/types";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/format";

const EXAMPLE_STATE: Record<string, Record<string, unknown>> = {
  planner: { goal: "Build a URL shortener with an API and tests" },
  research: { query: "What is retrieval-augmented generation?", goal: "Explain RAG" },
  coding: { goal: "Write a fizzbuzz.py module with pytest tests", step_description: "Implement fizzbuzz(n) and tests" },
  rag: { query: "What does my handbook say about power?" },
  memory: { goal: "recall what I said about preferred languages", operation: "recall" },
  tool: { calls: [{ name: "python_sandbox", args: { code: "sum(range(10))" } }] },
  reflection: { goal: "Explain TCP", answer: "TCP is a connection-oriented protocol. It guarantees ordering." },
  judge: { prompt: "Best summary of HTTP/2", candidates: ["HTTP/2 multiplexes streams over one connection.", "It is a protocol."] },
  critic: { goal: "Explain DNS", draft: "DNS maps names to IP addresses.\nResolvers cache answers for the TTL." },
  executor: { final_answer: "The service is deployed and health checks pass on all three nodes." },
  supervisor: { goal: "Ship v1 of the billing service" },
  orchestrator: { goal: "Research and code a rate limiter", join_policy: "all" },
};

const STATUS_NAME: Record<number, string> = { 0: "pending", 1: "queued", 2: "running", 3: "success", 4: "failed", 5: "skipped", 6: "awaiting_input", 7: "cancelled" };

function Playground({ agent }: { readonly agent: AgentInfo }): JSX.Element {
  const [state, setState] = useState("");
  const [parseError, setParseError] = useState<string | null>(null);
  useEffect(() => {
    setState(JSON.stringify(EXAMPLE_STATE[agent.name] ?? { goal: "" }, null, 2));
    setParseError(null);
  }, [agent.name]);
  const run = useMutation({ mutationFn: (s: Record<string, unknown>) => api.invokeAgent(agent.name, s) });
  const onRun = (): void => {
    try {
      const parsed = JSON.parse(state) as unknown;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("State must be a JSON object");
      setParseError(null);
      run.mutate(parsed as Record<string, unknown>);
    } catch (err) {
      setParseError(err instanceof Error ? err.message : String(err));
    }
  };
  const out = run.data?.data;
  const report = out?.report as Record<string, unknown> | undefined;
  const summary = report ? [report.summary, report.overall, report.final_answer].find((v): v is string => typeof v === "string" && v.length > 0) ?? "" : "";
  const meta = run.data?.meta as { llm_calls?: number; tokens_in?: number; tokens_out?: number } | undefined;

  return (
    <Card title={`Invoke ${agent.name}`} actions={<span className="text-xs text-ink-500">{agent.report_type}</span>}>
      <p className="mb-3 text-sm text-ink-600 dark:text-ink-300">{agent.description}</p>
      <label className="mb-1 block text-xs font-medium text-ink-500" htmlFor="agent-state">State (JSON)</label>
      <TextArea id="agent-state" rows={8} value={state} onChange={(e) => setState(e.target.value)} className="font-mono text-xs" spellCheck={false} />
      {parseError ? <p className="mt-1 text-xs text-rose-600">{parseError}</p> : null}
      <div className="mt-3 flex items-center gap-3">
        <button type="button" className="btn-primary" onClick={onRun} disabled={run.isPending}>
          <Play className="h-4 w-4" aria-hidden /> {run.isPending ? "Running…" : "Run agent"}
        </button>
        {meta ? <span className="text-xs text-ink-500">{meta.llm_calls ?? 0} model call(s) · {(meta.tokens_in ?? 0) + (meta.tokens_out ?? 0)} tokens</span> : null}
      </div>
      {run.isError ? <div className="mt-4"><ErrorBox error={run.error} /></div> : null}
      {out ? (
        <div className="mt-4 space-y-3 border-t border-ink-100 pt-4 dark:border-ink-900">
          <div className="flex items-center gap-2">
            <StatusPill status={STATUS_NAME[Number(out.status)] ?? String(out.status)} />
            {typeof report?.mode === "string" ? <span className="text-xs text-ink-500">mode: {report.mode}</span> : null}
          </div>
          {summary ? <Markdown>{summary}</Markdown> : null}
          <details>
            <summary className="cursor-pointer text-xs text-ink-500">Full report JSON</summary>
            <pre className="mt-2 max-h-96 overflow-auto rounded-xl bg-ink-950 p-3 font-mono text-[11px] text-ink-100">{JSON.stringify(report ?? out, null, 2)}</pre>
          </details>
        </div>
      ) : null}
    </Card>
  );
}

export default function AgentsPage(): JSX.Element {
  const { phase } = useAuth();
  const agents = useQuery({ queryKey: ["agents"], queryFn: api.listAgents, enabled: phase === "authenticated" });
  const [selected, setSelected] = useState<string>("planner");
  const current = agents.data?.find((a) => a.name === selected) ?? agents.data?.[0];

  return (
    <DashboardShell>
      <PageHeader
        eyebrow="Agents"
        title="Agent roster"
        description="Twelve specialist agents. In a run each one is spawned by the kernel with only the capabilities listed here; any other model, tool or memory call is denied and logged."
      />
      {agents.isLoading ? (
        <Spinner />
      ) : agents.isError ? (
        <ErrorBox error={agents.error} onRetry={() => void agents.refetch()} />
      ) : (
        <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
          <div className="grid gap-3 sm:grid-cols-2">
            {(agents.data ?? []).map((a) => (
              <button
                key={a.name}
                type="button"
                onClick={() => setSelected(a.name)}
                className={cn("card p-4 text-left transition hover:border-brand-300 dark:hover:border-brand-800", current?.name === a.name && "!border-brand-500 ring-1 ring-brand-500")}
                aria-pressed={current?.name === a.name}
              >
                <div className="flex items-center gap-2">
                  <Bot className="h-4 w-4 text-brand-600 dark:text-brand-300" aria-hidden />
                  <span className="text-sm font-semibold capitalize">{a.name}</span>
                </div>
                <p className="mt-1.5 line-clamp-2 text-xs text-ink-500 dark:text-ink-400">{a.description}</p>
                <div className="mt-2 flex flex-wrap gap-1">
                  {a.required_capabilities.map((c) => (
                    <span key={c} className="inline-flex items-center gap-1 rounded-md bg-ink-100 px-1.5 py-0.5 font-mono text-[10px] text-ink-600 dark:bg-ink-900 dark:text-ink-300">
                      <ShieldCheck className="h-3 w-3" aria-hidden /> {c}
                    </span>
                  ))}
                </div>
              </button>
            ))}
          </div>
          <div className="xl:sticky xl:top-24 xl:self-start">{current ? <Playground agent={current} /> : null}</div>
        </div>
      )}
    </DashboardShell>
  );
}
