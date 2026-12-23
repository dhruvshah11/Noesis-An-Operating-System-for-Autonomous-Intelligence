"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Cpu, Database, DatabaseBackup, LogOut, RefreshCw, UserCircle } from "lucide-react";
import { toast } from "sonner";

import { Card, ErrorBox, PageHeader, Spinner, StatusPill } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { ApiKeysCard } from "@/components/settings/ApiKeysCard";
import { api } from "@/lib/api/client";
import { API_BASE, errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";

function Row({ label, children }: { readonly label: string; readonly children: React.ReactNode }): JSX.Element {
  return (
    <div className="flex flex-col gap-1 border-b border-ink-100 py-2.5 last:border-0 dark:border-ink-900 sm:flex-row sm:items-center sm:gap-4">
      <dt className="w-44 shrink-0 text-xs font-medium text-ink-500">{label}</dt>
      <dd className="min-w-0 flex-1 break-words text-sm">{children}</dd>
    </div>
  );
}

export default function SettingsPage(): JSX.Element {
  const { user, status, logout, phase } = useAuth();
  const qc = useQueryClient();
  const ready = phase === "authenticated";
  const llm = useQuery({ queryKey: ["llm-status"], queryFn: api.llmStatus, enabled: ready });
  const health = useQuery({ queryKey: ["health"], queryFn: api.health, enabled: ready, refetchInterval: 15_000 });
  const probe = useMutation({
    mutationFn: api.llmProbe,
    onSuccess: (st) => {
      qc.setQueryData(["llm-status"], st);
      void qc.invalidateQueries({ queryKey: ["health"] });
      if (st.enabled) toast.success(`Model ready: ${st.model}`);
      else toast.warning("Model still unavailable", { description: st.reason });
    },
    onError: (err) => toast.error("Probe failed", { description: errorMessage(err) }),
  });
  const backup = useMutation({
    mutationFn: api.downloadBackup,
    onSuccess: ({ blob, filename }) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
      toast.success("Backup downloaded", { description: "Keep it somewhere safe: it holds every account, conversation and the audit log." });
    },
    onError: (err) => toast.error("Could not create a backup", { description: errorMessage(err) }),
  });
  const checks = ((health.data?.data ?? health.data?.meta) as { checks?: Record<string, { status: string; required?: boolean; latency_ms?: number; error?: string | null; detail?: string }> } | undefined)?.checks;

  return (
    <DashboardShell>
      <PageHeader eyebrow="Settings" title="Settings & system" description="Model connection, account, API keys for your own tools, and service health. Server-side configuration lives in environment variables (see the README)." />
      <div className="grid gap-6 xl:grid-cols-2">
        <Card title={<span className="inline-flex items-center gap-2"><Cpu className="h-4 w-4" /> Language model</span>} actions={
          <button type="button" className="btn-ghost border border-ink-200 !py-1.5 text-xs dark:border-ink-800" onClick={() => probe.mutate()} disabled={probe.isPending}>
            <RefreshCw className={`h-3.5 w-3.5 ${probe.isPending ? "animate-spin" : ""}`} aria-hidden /> Re-check model
          </button>
        }>
          {llm.isLoading ? <Spinner /> : llm.isError ? <ErrorBox error={llm.error} /> : llm.data ? (
            <dl>
              <Row label="Status"><StatusPill status={llm.data.enabled ? "pass" : "degraded"} /> <span className="ml-2 text-ink-600 dark:text-ink-300">{llm.data.reason}</span></Row>
              <Row label="Mode (LLM_MODE)"><code className="font-mono">{llm.data.mode}</code></Row>
              <Row label="Provider / model"><code className="font-mono">{llm.data.provider}:{llm.data.model}</code></Row>
              <Row label="Embeddings">
                {llm.data.embeddings ? (
                  <span><StatusPill status={llm.data.embeddings.enabled ? "pass" : "degraded"} /> <span className="ml-2 text-ink-600 dark:text-ink-300">{llm.data.embeddings.reason}</span></span>
                ) : "—"}
              </Row>
              {llm.data.available_models.length ? <Row label="Models on the server"><span className="font-mono text-xs">{llm.data.available_models.join(", ")}</span></Row> : null}
              <Row label="Checked">{new Date(llm.data.checked_at).toLocaleString()}</Row>
            </dl>
          ) : null}
          {llm.data && !llm.data.enabled ? (
            <div className="mt-4 rounded-xl bg-ink-100 p-3 text-xs dark:bg-ink-900">
              <p className="font-semibold">Connect a local model (laptop or Jetson)</p>
              <pre className="mt-2 overflow-x-auto font-mono">ollama serve{"\n"}ollama pull {llm.data.model}{"\n"}ollama pull nomic-embed-text</pre>
              <p className="mt-2 text-ink-500">Then press “Re-check model”. Without a model, agents run deterministic heuristics and coding steps are skipped.</p>
            </div>
          ) : null}
        </Card>

        <Card title={<span className="inline-flex items-center gap-2"><UserCircle className="h-4 w-4" /> Account</span>}>
          {user ? (
            <dl>
              <Row label="Email">{user.email}</Row>
              <Row label="Name">{user.full_name ?? "—"}</Row>
              <Row label="Authentication">{status?.auth_mode === "disabled" ? "Disabled (single-user local mode)" : "Required (JWT)"}</Row>
              <Row label="Registration">{status?.registration_open ? "Open" : "Closed (set ALLOW_REGISTRATION=true on the server to let more people register)"}</Row>
            </dl>
          ) : <Spinner />}
          {status?.auth_mode !== "disabled" ? (
            <button type="button" className="btn-ghost mt-4 border border-ink-200 dark:border-ink-800" onClick={logout}>
              <LogOut className="h-4 w-4" aria-hidden /> Sign out
            </button>
          ) : null}
        </Card>

        {ready ? <ApiKeysCard authDisabled={status?.auth_mode === "disabled"} /> : null}

        <Card
          title={<span className="inline-flex items-center gap-2"><Database className="h-4 w-4" /> Services</span>}
          actions={
            <button type="button" className="btn-ghost border border-ink-200 !py-1.5 text-xs dark:border-ink-800" onClick={() => backup.mutate()} disabled={backup.isPending} title="A copy of the whole database: every account's conversations, runs, memory and the audit log">
              <DatabaseBackup className="h-3.5 w-3.5" aria-hidden /> {backup.isPending ? "Preparing…" : "Download backup"}
            </button>
          }
        >
          {health.isLoading ? <Spinner /> : checks ? (
            <dl>
              {Object.entries(checks).map(([name, c]) => (
                <Row key={name} label={`${name}${c.required ? " (required)" : " (optional)"}`}>
                  <StatusPill status={c.status === "fail" && !c.required ? "degraded" : c.status} />
                  <span className="ml-2 text-xs text-ink-500">
                    {c.latency_ms ? `${Math.round(c.latency_ms)} ms` : ""} {c.error ? `· ${c.error.slice(0, 120)}` : c.detail ? `· ${c.detail}` : ""}
                  </span>
                </Row>
              ))}
            </dl>
          ) : <p className="text-sm text-ink-500">Health endpoint unavailable.</p>}
        </Card>

        <Card title="Client">
          <dl>
            <Row label="API base"><code className="font-mono">{API_BASE}</code></Row>
            <Row label="Theme">Use the sun/moon button in the top bar.</Row>
            <Row label="Shortcuts"><kbd className="chip">⌘/Ctrl K</kbd> focus “Ask Noesis”</Row>
          </dl>
        </Card>
      </div>
    </DashboardShell>
  );
}
