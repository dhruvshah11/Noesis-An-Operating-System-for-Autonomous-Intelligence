"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, KeyRound, Plus, Trash2 } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Card, ErrorBox, Select, Spinner, TextInput } from "@/components/common";
import { api } from "@/lib/api/client";
import { API_BASE, errorMessage } from "@/lib/api/http";
import type { ApiKey, ScopeInfo } from "@/lib/api/types";
import { cn } from "@/lib/format";

const PLACEHOLDER_KEY = "nsk_your_key_here";

const FULL_ACCESS = "api";
const EXPIRY_OPTIONS: readonly { readonly days: number; readonly label: string }[] = [
  { days: 0, label: "Never expires" },
  { days: 30, label: "Expires in 30 days" },
  { days: 90, label: "Expires in 90 days" },
  { days: 365, label: "Expires in 1 year" },
];

type SnippetId = "python" | "curl" | "mcp" | "claude-code";

const TABS: readonly { readonly id: SnippetId; readonly label: string }[] = [
  { id: "python", label: "OpenAI SDK" },
  { id: "curl", label: "curl" },
  { id: "mcp", label: "MCP client" },
  { id: "claude-code", label: "Claude Code" },
];

/** Where other programs reach this Noesis: the address the dashboard itself uses. */
export function publicApiBase(origin: string): string {
  return /^https?:\/\//.test(API_BASE) ? API_BASE.replace(/\/$/, "") : `${origin}${API_BASE}`;
}

export function snippet(id: SnippetId, base: string, key: string): string {
  switch (id) {
    case "python":
      return [
        "from openai import OpenAI",
        "",
        "client = OpenAI(",
        `    base_url="${base}/v1",`,
        `    api_key="${key}",`,
        ")",
        "reply = client.chat.completions.create(",
        '    model="noesis-chat",  # or "noesis-agent"',
        '    messages=[{"role": "user", "content": "Summarise my notes"}],',
        ")",
        "print(reply.choices[0].message.content)",
      ].join("\n");
    case "curl":
      return [
        `curl ${base}/v1/chat/completions \\`,
        `  -H "Authorization: Bearer ${key}" \\`,
        '  -H "Content-Type: application/json" \\',
        `  -d '{"model": "noesis-chat", "messages": [{"role": "user", "content": "Hello"}]}'`,
      ].join("\n");
    case "mcp":
      return JSON.stringify({ mcpServers: { noesis: { type: "http", url: `${base}/mcp`, headers: { Authorization: `Bearer ${key}` } } } }, null, 2);
    case "claude-code":
      return `claude mcp add --transport http noesis ${base}/mcp \\\n  --header "Authorization: Bearer ${key}"`;
  }
}

function CopyButton({ text, label }: { readonly text: string; readonly label: string }): JSX.Element {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="btn-ghost border border-ink-200 !px-2.5 !py-1.5 text-xs dark:border-ink-800"
      aria-label={label}
      onClick={() => {
        void navigator.clipboard.writeText(text).then(
          () => {
            setCopied(true);
            setTimeout(() => setCopied(false), 2000);
          },
          () => toast.error("Could not copy", { description: "Select the text and copy it manually." }),
        );
      }}
    >
      {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "never";
}

/** "Full access", or the scopes a limited key has. */
export function scopeSummary(scopes: readonly string[]): string {
  return scopes.includes(FULL_ACCESS) || scopes.length === 0 ? "Full access" : scopes.join(", ");
}

export function ApiKeysCard({ authDisabled = false }: { readonly authDisabled?: boolean }): JSX.Element {
  const qc = useQueryClient();
  const keys = useQuery({ queryKey: ["api-keys"], queryFn: api.listApiKeys });
  const [name, setName] = useState("");
  const [limited, setLimited] = useState(false);
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set(["documents:read", "memory:read", "chat"]));
  const [expiryDays, setExpiryDays] = useState(0);
  const [fresh, setFresh] = useState<ApiKey | null>(null);
  const [tab, setTab] = useState<SnippetId>("python");
  const [origin, setOrigin] = useState("http://localhost:3000");
  useEffect(() => setOrigin(window.location.origin), []);

  const create = useMutation({
    mutationFn: (keyName: string) => api.createApiKey(keyName, limited ? [...picked] : null, expiryDays || null),
    onSuccess: (created) => {
      setFresh(created);
      setName("");
      void qc.invalidateQueries({ queryKey: ["api-keys"] });
    },
    onError: (err) => toast.error("Could not create the key", { description: errorMessage(err) }),
  });
  const revoke = useMutation({
    mutationFn: (id: string) => api.revokeApiKey(id),
    onSuccess: (_res, id) => {
      if (fresh?.id === id) setFresh(null);
      void qc.invalidateQueries({ queryKey: ["api-keys"] });
      toast.success("Key revoked");
    },
    onError: (err) => toast.error("Could not revoke the key", { description: errorMessage(err) }),
  });

  const limitedScopes: readonly ScopeInfo[] = (keys.data?.scopes ?? []).filter((sc) => sc.name !== FULL_ACCESS);
  const canCreate = Boolean(name.trim()) && (!limited || picked.size > 0) && !create.isPending;
  const toggle = (scope: string): void => {
    const next = new Set(picked);
    if (next.has(scope)) next.delete(scope);
    else next.add(scope);
    setPicked(next);
  };
  const base = publicApiBase(origin);
  const code = snippet(tab, base, fresh?.key ?? PLACEHOLDER_KEY);

  return (
    <Card className="xl:col-span-2" title={<span className="inline-flex items-center gap-2"><KeyRound className="h-4 w-4" /> API keys & integrations</span>}>
      <p className="text-sm text-ink-600 dark:text-ink-300">
        Use this Noesis from your own tools. It speaks the OpenAI chat API and the Model Context Protocol, so editors, scripts and agent
        frameworks can query your documents, use your memory and start runs. A key acts as you, sees only your data, and can be limited
        to what a tool needs. Everything a key does is recorded in the{" "}
        <Link href="/audit" className="font-medium text-brand-600 hover:underline dark:text-brand-400">audit log</Link>.
      </p>
      {authDisabled ? (
        <p className="mt-3 rounded-xl bg-amber-50 p-3 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          Authentication is disabled on this server, so requests are accepted without a key. Clients that insist on one can send any value.
        </p>
      ) : null}

      <div className="mt-5 grid gap-6 lg:grid-cols-2">
        <div>
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              if (canCreate) create.mutate(name.trim());
            }}
          >
            <div className="flex gap-2">
              <TextInput aria-label="Key name" placeholder="Name, e.g. laptop or ci" maxLength={100} value={name} onChange={(e) => setName(e.target.value)} />
              <button type="submit" className="btn-primary shrink-0" disabled={!canCreate}>
                <Plus className="h-4 w-4" aria-hidden /> Create key
              </button>
            </div>
            <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-sm">
              <fieldset className="flex items-center gap-4">
                <legend className="sr-only">Access</legend>
                <label className="inline-flex items-center gap-2">
                  <input type="radio" name="key-access" checked={!limited} onChange={() => setLimited(false)} /> Full access
                </label>
                <label className="inline-flex items-center gap-2">
                  <input type="radio" name="key-access" checked={limited} onChange={() => setLimited(true)} /> Limited
                </label>
              </fieldset>
              <Select aria-label="Key expiry" className="!w-auto !py-1.5 text-xs" value={expiryDays} onChange={(e) => setExpiryDays(Number(e.target.value))}>
                {EXPIRY_OPTIONS.map((o) => <option key={o.days} value={o.days}>{o.label}</option>)}
              </Select>
            </div>
            {limited ? (
              <fieldset className="rounded-xl border border-ink-200 p-3 dark:border-ink-800">
                <legend className="px-1 text-xs font-semibold text-ink-600 dark:text-ink-300">This key may</legend>
                <ul className="space-y-1.5">
                  {limitedScopes.map((sc) => (
                    <li key={sc.name}>
                      <label className="flex items-start gap-2 text-sm">
                        <input type="checkbox" className="mt-1" checked={picked.has(sc.name)} onChange={() => toggle(sc.name)} />
                        <span>
                          {sc.description} <code className="ml-1 font-mono text-[11px] text-ink-500">{sc.name}</code>
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
                {picked.size === 0 ? <p className="mt-2 text-xs text-rose-600 dark:text-rose-400">Choose at least one permission.</p> : null}
                <p className="mt-2 text-xs text-ink-500">A limited key works with the OpenAI-compatible API and the MCP server, not with the rest of the REST API.</p>
              </fieldset>
            ) : null}
          </form>

          {fresh?.key ? (
            <div role="status" className="mt-4 rounded-xl border border-emerald-300 bg-emerald-50 p-3 dark:border-emerald-800 dark:bg-emerald-950/30">
              <p className="text-xs font-semibold text-emerald-900 dark:text-emerald-200">
                Key “{fresh.name}” created. Copy it now: it is not shown again.
              </p>
              <div className="mt-2 flex items-center gap-2">
                <code data-testid="new-key" className="min-w-0 flex-1 break-all rounded-lg bg-white px-2 py-1.5 font-mono text-xs dark:bg-ink-950">{fresh.key}</code>
                <CopyButton text={fresh.key} label="Copy the new key" />
              </div>
            </div>
          ) : null}

          <div className="mt-4">
            {keys.isLoading ? <Spinner /> : keys.isError ? <ErrorBox error={keys.error} onRetry={() => void keys.refetch()} /> : keys.data?.keys.length ? (
              <ul className="divide-y divide-ink-100 dark:divide-ink-900">
                {keys.data.keys.map((k) => (
                  <li key={k.id} className="flex items-center gap-3 py-2.5">
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-sm font-medium">{k.name}</p>
                      <p className="text-xs text-ink-500">
                        <code className="font-mono">{k.prefix}…</code> · created {when(k.created_at)} · last used {when(k.last_used_at)}
                        {k.expires_at ? ` · expires ${when(k.expires_at)}` : ""}
                      </p>
                      <p className="mt-0.5 text-xs text-ink-600 dark:text-ink-300">{scopeSummary(k.scopes)}</p>
                    </div>
                    <button
                      type="button"
                      className="btn-ghost !p-2 text-rose-600 dark:text-rose-400"
                      aria-label={`Revoke key ${k.name}`}
                      disabled={revoke.isPending}
                      onClick={() => {
                        if (window.confirm(`Revoke “${k.name}”? Tools using it stop working immediately.`)) revoke.mutate(k.id);
                      }}
                    >
                      <Trash2 className="h-4 w-4" aria-hidden />
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-sm text-ink-500">No keys yet. Create one to connect a tool.</p>
            )}
          </div>
        </div>

        <div className="min-w-0">
          <div role="tablist" aria-label="Connection examples" className="flex flex-wrap gap-1">
            {TABS.map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                id={`snippet-tab-${t.id}`}
                aria-selected={tab === t.id}
                aria-controls="snippet-panel"
                className={cn(
                  "rounded-lg px-3 py-1.5 text-xs font-semibold transition",
                  tab === t.id ? "bg-brand-600 text-white" : "text-ink-600 hover:bg-ink-100 dark:text-ink-300 dark:hover:bg-ink-900/60",
                )}
                onClick={() => setTab(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>
          <div id="snippet-panel" role="tabpanel" aria-labelledby={`snippet-tab-${tab}`} className="mt-2 overflow-hidden rounded-xl border border-ink-200 dark:border-ink-800">
            <div className="flex items-center justify-between gap-2 border-b border-ink-200 bg-ink-50 px-3 py-1.5 dark:border-ink-800 dark:bg-ink-900/50">
              <span className="truncate font-mono text-[11px] text-ink-500">{tab === "mcp" || tab === "claude-code" ? `${base}/mcp` : `${base}/v1`}</span>
              <CopyButton text={code} label="Copy the example" />
            </div>
            <pre tabIndex={0} className="overflow-x-auto bg-white p-3 font-mono text-xs leading-relaxed text-ink-800 dark:bg-ink-950/60 dark:text-ink-200"><code>{code}</code></pre>
          </div>
          <p className="mt-2 text-xs text-ink-500">
            Models: <code className="font-mono">noesis-chat</code> answers from your documents with citations;{" "}
            <code className="font-mono">noesis-agent</code> runs the full plan, code and review pipeline. MCP tools: search_documents, ask,
            recall_memory, remember, run_agent.
          </p>
        </div>
      </div>
    </Card>
  );
}
