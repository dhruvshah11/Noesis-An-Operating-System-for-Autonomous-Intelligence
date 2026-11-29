"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, BrainCircuit, Plus, Search, Trash2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, PageHeader, Select, Spinner, TextArea, TextInput } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { Badge } from "@/components/ui/Badge";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { MemoryItem } from "@/lib/api/types";
import { useAuth } from "@/lib/auth";
import { cn, timeAgo } from "@/lib/format";

const TYPES = ["semantic", "episodic", "instruction", "project", "working"] as const;
const TYPE_HINT: Record<string, string> = {
  semantic: "Facts and preferences",
  episodic: "What happened in past runs (written automatically)",
  instruction: "Standing instructions for the agents",
  project: "Project-specific context",
  working: "Short-lived scratch notes",
};
const TYPE_COLOR: Record<string, "brand" | "violet" | "amber" | "cyan" | "default"> = {
  semantic: "brand",
  episodic: "violet",
  instruction: "amber",
  project: "cyan",
  working: "default",
};

function MemoryRow({ m, onDelete }: { readonly m: MemoryItem; readonly onDelete: (id: string) => void }): JSX.Element {
  return (
    <li className="group flex gap-3 py-3">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={TYPE_COLOR[m.memory_type] ?? "default"}>{m.memory_type}</Badge>
          {m.is_compressed ? <Badge>compressed</Badge> : null}
          <span className="text-xs text-ink-500">importance {m.importance.toFixed(2)} · recalled {m.access_count}× · {timeAgo(m.created_at)}</span>
          {m.score !== undefined ? <span className="ml-auto text-xs font-medium tabular-nums text-brand-600 dark:text-brand-300">match {m.score.toFixed(2)}</span> : null}
        </div>
        <p className="mt-1.5 line-clamp-4 whitespace-pre-wrap text-sm">{m.content}</p>
      </div>
      <button type="button" className="btn-ghost !p-2 self-start opacity-0 transition group-hover:opacity-100 focus:opacity-100" aria-label="Delete memory" onClick={() => onDelete(m.id)}>
        <Trash2 className="h-4 w-4" />
      </button>
    </li>
  );
}

export default function MemoryPage(): JSX.Element {
  const { phase } = useAuth();
  const qc = useQueryClient();
  const [filter, setFilter] = useState<string>("");
  const [query, setQuery] = useState("");
  const [content, setContent] = useState("");
  const [kind, setKind] = useState<string>("semantic");
  const [importance, setImportance] = useState(0.6);
  const list = useQuery({ queryKey: ["memory", filter], queryFn: () => api.listMemory(filter || undefined), enabled: phase === "authenticated" });
  const search = useMutation({ mutationFn: (q: string) => api.queryMemory(q, 10) });
  const add = useMutation({
    mutationFn: () => api.addMemory(content.trim(), kind, importance),
    onSuccess: () => {
      setContent("");
      toast.success("Memory stored");
      void qc.invalidateQueries({ queryKey: ["memory"] });
    },
    onError: (err) => toast.error("Could not store memory", { description: errorMessage(err) }),
  });
  const del = useMutation({
    mutationFn: (id: string) => api.deleteMemory(id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["memory"] });
      search.reset();
    },
  });
  const compress = useMutation({
    mutationFn: () => api.compressMemory(30),
    onSuccess: (r) => {
      toast.success(`Compressed ${r.compressed_count} old memories`);
      void qc.invalidateQueries({ queryKey: ["memory"] });
    },
  });

  const onSearch = (e: FormEvent): void => {
    e.preventDefault();
    if (query.trim()) search.mutate(query.trim());
  };
  const items = search.data ?? list.data ?? [];
  const counts = (list.data ?? []).reduce<Record<string, number>>((acc, m) => ({ ...acc, [m.memory_type]: (acc[m.memory_type] ?? 0) + 1 }), {});

  return (
    <DashboardShell>
      <PageHeader
        eyebrow="Memory"
        title="Long-term memory"
        description="Noesis recalls relevant memories when planning a run and stores an episodic memory after every run. Recall ranks by relevance, importance and recency."
        actions={
          <button type="button" className="btn-ghost border border-ink-200 dark:border-ink-800" onClick={() => compress.mutate()} disabled={compress.isPending}>
            <Archive className="h-4 w-4" aria-hidden /> Compress &gt;30 days
          </button>
        }
      />
      <div className="grid gap-6 xl:grid-cols-[minmax(0,1fr)_360px]">
        <Card padded={false}>
          <div className="space-y-3 p-5 pb-0">
            <form onSubmit={onSearch} className="flex gap-2">
              <div className="relative flex-1">
                <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-400" aria-hidden />
                <TextInput value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Recall memories about…" className="pl-9" aria-label="Recall query" />
              </div>
              <button type="submit" className="btn-primary" disabled={!query.trim() || search.isPending}>Recall</button>
              {search.data ? <button type="button" className="btn-ghost" onClick={() => { search.reset(); setQuery(""); }}>Clear</button> : null}
            </form>
            {!search.data ? (
              <div className="flex flex-wrap gap-2" role="tablist" aria-label="Memory type">
                {["", ...TYPES].map((t) => (
                  <button key={t || "all"} type="button" role="tab" aria-selected={filter === t} onClick={() => setFilter(t)} className={cn("chip", filter === t && "!border-brand-400 !bg-brand-50 !text-brand-700 dark:!bg-brand-950/50 dark:!text-brand-200")}>
                    {t || "all"}{t && counts[t] ? ` · ${counts[t]}` : ""}
                  </button>
                ))}
              </div>
            ) : (
              <p className="text-xs text-ink-500">{items.length} memories ranked for “{query}”</p>
            )}
          </div>
          <div className="px-5 pb-5">
            {list.isLoading || search.isPending ? (
              <Spinner className="mt-4" />
            ) : list.isError ? (
              <ErrorBox error={list.error} />
            ) : items.length === 0 ? (
              <div className="mt-4">
                <EmptyState icon={<BrainCircuit className="h-6 w-6" />} title={search.data ? "Nothing recalled" : "No memories yet"} hint={search.data ? undefined : "Add one on the right, or finish a run — each run is remembered."} />
              </div>
            ) : (
              <ul className="divide-y divide-ink-100 dark:divide-ink-900">{items.map((m) => <MemoryRow key={m.id} m={m} onDelete={(id) => del.mutate(id)} />)}</ul>
            )}
          </div>
        </Card>
        <Card title="Remember something">
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              if (content.trim()) add.mutate();
            }}
          >
            <TextArea rows={4} value={content} onChange={(e) => setContent(e.target.value)} placeholder="e.g. Always write Python with type hints and pytest tests." aria-label="Memory content" />
            <label className="block text-xs font-medium text-ink-500">
              Type
              <Select value={kind} onChange={(e) => setKind(e.target.value)} className="mt-1">
                {TYPES.map((t) => <option key={t} value={t}>{t} — {TYPE_HINT[t]}</option>)}
              </Select>
            </label>
            <label className="block text-xs font-medium text-ink-500">
              Importance: {importance.toFixed(1)}
              <input type="range" min={0} max={1} step={0.1} value={importance} onChange={(e) => setImportance(Number(e.target.value))} className="mt-1 w-full accent-brand-600" />
            </label>
            <button type="submit" className="btn-primary w-full" disabled={!content.trim() || add.isPending}>
              <Plus className="h-4 w-4" aria-hidden /> Store memory
            </button>
          </form>
        </Card>
      </div>
    </DashboardShell>
  );
}
