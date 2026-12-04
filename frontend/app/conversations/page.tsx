"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { MessageSquare, Search, Send, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, PageHeader, Spinner, StatusPill, TextArea, TextInput } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";
import { formatNumber, timeAgo } from "@/lib/format";

const EXAMPLES = [
  "Write a Python module that parses ISO-8601 durations, with pytest tests",
  "Summarise what my uploaded documents say about deployment",
  "Research the trade-offs between SQLite and PostgreSQL for an edge device",
  "Plan a two-week sprint to add OAuth login to a FastAPI service",
];

function NewChat(): JSX.Element {
  const router = useRouter();
  const params = useSearchParams();
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (params.get("new")) ref.current?.focus();
  }, [params]);

  const start = useMutation({
    mutationFn: async (goal: string) => {
      const conv = await api.createConversation(goal.length > 70 ? `${goal.slice(0, 67)}…` : goal);
      await api.chat(conv.id, goal);
      return conv;
    },
    onSuccess: (conv) => {
      void qc.invalidateQueries({ queryKey: ["conversations"] });
      router.push(`/conversations/${conv.id}`);
    },
    onError: (err) => toast.error("Could not start the chat", { description: errorMessage(err) }),
  });

  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    const goal = text.trim();
    if (goal.length < 5) return;
    start.mutate(goal);
  };

  return (
    <Card title="Start a new chat">
      <form onSubmit={onSubmit} className="space-y-3">
        <TextArea
          ref={ref}
          rows={3}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) onSubmit(e);
          }}
          placeholder="Describe a goal — Noesis plans it, runs the agents and reports back."
          aria-label="New chat goal"
        />
        <div className="flex flex-wrap items-center gap-2">
          {EXAMPLES.map((ex) => (
            <button key={ex} type="button" className="chip hover:border-brand-300" onClick={() => setText(ex)}>
              {ex}
            </button>
          ))}
          <button type="submit" className="btn-primary ml-auto" disabled={start.isPending || text.trim().length < 5}>
            <Send className="h-4 w-4" aria-hidden /> {start.isPending ? "Starting…" : "Start"}
          </button>
        </div>
      </form>
    </Card>
  );
}

function ConversationList(): JSX.Element {
  const { phase } = useAuth();
  const qc = useQueryClient();
  const [search, setSearch] = useState("");
  const q = useQuery({ queryKey: ["conversations", search], queryFn: () => api.listConversations(search || undefined), enabled: phase === "authenticated" });
  const del = useMutation({
    mutationFn: (id: string) => api.deleteConversation(id),
    onSuccess: () => {
      toast.success("Conversation deleted");
      void qc.invalidateQueries({ queryKey: ["conversations"] });
    },
    onError: (err) => toast.error("Delete failed", { description: errorMessage(err) }),
  });

  return (
    <Card
      title="Conversations"
      padded={false}
      actions={
        <div className="relative w-56">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ink-400" aria-hidden />
          <TextInput value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search" className="!py-1.5 pl-8 text-xs" aria-label="Search conversations" />
        </div>
      }
    >
      <div className="px-5 pb-5">
        {q.isLoading ? (
          <Spinner />
        ) : q.isError ? (
          <ErrorBox error={q.error} onRetry={() => void q.refetch()} />
        ) : (q.data ?? []).length === 0 ? (
          <EmptyState icon={<MessageSquare className="h-6 w-6" />} title={search ? "No matches" : "No conversations yet"} hint={search ? undefined : "Start one above."} />
        ) : (
          <ul className="divide-y divide-ink-100 dark:divide-ink-900">
            {(q.data ?? []).map((c) => (
              <li key={c.id} className="group flex items-center gap-3 py-3">
                <Link href={`/conversations/${c.id}`} className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span className="truncate text-sm font-medium text-ink-900 group-hover:text-brand-600 dark:text-ink-100 dark:group-hover:text-brand-300">{c.title}</span>
                    <StatusPill status={c.status} />
                  </div>
                  <p className="mt-0.5 truncate text-xs text-ink-500 dark:text-ink-400">{c.preview || "No messages yet"}</p>
                </Link>
                <div className="hidden shrink-0 text-right text-xs text-ink-500 sm:block">
                  <p>{timeAgo(c.updated_at)}</p>
                  <p className="tabular-nums">
                    {c.message_count} msgs · {formatNumber(c.token_count)} tok
                  </p>
                </div>
                <button
                  type="button"
                  className="btn-ghost !p-2 opacity-0 transition group-hover:opacity-100 focus:opacity-100"
                  aria-label={`Delete ${c.title}`}
                  onClick={() => {
                    if (window.confirm(`Delete “${c.title}”? Its messages are removed; workspace files stay on disk.`)) del.mutate(c.id);
                  }}
                >
                  <Trash2 className="h-4 w-4" />
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </Card>
  );
}

export default function ConversationsPage(): JSX.Element {
  return (
    <DashboardShell>
      <PageHeader eyebrow="Chat" title="Conversations" description="Each message starts a run. Follow-ups in the same conversation share context and the same code workspace." />
      <Suspense fallback={<Spinner />}>
        <NewChat />
      </Suspense>
      <ConversationList />
    </DashboardShell>
  );
}
