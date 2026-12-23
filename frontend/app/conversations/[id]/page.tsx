"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Bot, ChevronDown, ChevronRight, FileCode2, Pencil, Send, Square, Trash2, User } from "lucide-react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, Spinner, StatusPill, TextArea } from "@/components/common";
import { Markdown } from "@/components/common/Markdown";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { FileViewer } from "@/components/runs/FileViewer";
import { OrchestrationPanel } from "@/components/runs/OrchestrationPanel";
import { RepositoryCard } from "@/components/runs/RepositoryCard";
import { RunProgress } from "@/components/runs/RunProgress";
import { VerdictCard } from "@/components/runs/VerdictCard";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { Message } from "@/lib/api/types";
import { groupTurns, type Turn } from "@/lib/chat";
import { useAuth } from "@/lib/auth";
import { useRunStream } from "@/lib/hooks/useRunStream";
import { cn, formatNumber, timeAgo } from "@/lib/format";

const ACTIVE = new Set(["queued", "planning", "running"]);

function StepsDisclosure({ steps }: { readonly steps: readonly Message[] }): JSX.Element | null {
  const [open, setOpen] = useState(false);
  if (!steps.length) return null;
  return (
    <div className="rounded-xl border border-ink-200 bg-ink-50/60 dark:border-ink-800 dark:bg-ink-950/40">
      <button type="button" onClick={() => setOpen((v) => !v)} className="flex w-full items-center gap-2 px-3 py-2 text-xs font-medium text-ink-600 dark:text-ink-300" aria-expanded={open}>
        {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        {steps.length} agent step{steps.length === 1 ? "" : "s"}
      </button>
      {open ? (
        <ol className="space-y-1.5 px-3 pb-3">
          {steps.map((s) => (
            <li key={s.id} className="flex gap-2 text-xs">
              <span className="chip shrink-0 !py-0">{s.name ?? s.role}</span>
              <span className="min-w-0 break-words text-ink-600 dark:text-ink-300">{(s.content ?? "").replace(/^\[[A-Za-z]+\]\s*/, "")}</span>
            </li>
          ))}
        </ol>
      ) : null}
    </div>
  );
}

function TurnView({ turn }: { readonly turn: Turn }): JSX.Element {
  return (
    <div className="space-y-3">
      {turn.user ? (
        <div className="flex justify-end gap-3">
          <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-brand-600 px-4 py-2.5 text-sm text-white shadow-soft">
            <p className="whitespace-pre-wrap break-words">{turn.user.content}</p>
            <p className="mt-1 text-right text-[10px] text-brand-100">{timeAgo(turn.user.created_at)}</p>
          </div>
          <div className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-ink-200 text-ink-600 dark:bg-ink-800 dark:text-ink-300">
            <User className="h-4 w-4" aria-hidden />
          </div>
        </div>
      ) : null}
      {turn.steps.length || turn.answer ? (
        <div className="flex gap-3">
          <div className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-gradient-to-br from-brand-500 to-brand-700 text-white">
            <Bot className="h-4 w-4" aria-hidden />
          </div>
          <div className="min-w-0 flex-1 space-y-2">
            <StepsDisclosure steps={turn.steps} />
            {turn.answer ? (
              <div className="card px-4 py-3">
                <Markdown>{turn.answer.content ?? ""}</Markdown>
                <p className="mt-2 text-[10px] text-ink-500">
                  {timeAgo(turn.answer.created_at)}
                  {turn.answer.prompt_tokens + turn.answer.completion_tokens > 0
                    ? ` · ${formatNumber(turn.answer.prompt_tokens + turn.answer.completion_tokens)} tokens`
                    : ""}
                </p>
              </div>
            ) : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

export default function ConversationDetailPage(): JSX.Element {
  const params = useParams<{ id: string }>();
  const id = params.id;
  const router = useRouter();
  const qc = useQueryClient();
  const { phase } = useAuth();
  const ready = phase === "authenticated" && Boolean(id);
  const conv = useQuery({ queryKey: ["conversation", id], queryFn: () => api.getConversation(id), enabled: ready });
  const runs = useQuery({ queryKey: ["runs", id], queryFn: () => api.listRuns(id), enabled: ready });
  const [runId, setRunId] = useState<string | null>(null);
  const [text, setText] = useState("");
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState("");
  const [openFile, setOpenFile] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const latestRun = runs.data?.[0];
  useEffect(() => {
    if (!runId && latestRun) setRunId(latestRun.run_id);
  }, [latestRun, runId]);

  const stream = useRunStream(runId);
  const running = ACTIVE.has(stream.status) || (stream.status === "connecting" && Boolean(latestRun && ACTIVE.has(latestRun.status) && runId === latestRun.run_id));

  useEffect(() => {
    if (["succeeded", "needs_review", "failed", "cancelled"].includes(stream.status)) {
      void qc.invalidateQueries({ queryKey: ["conversation", id] });
      void qc.invalidateQueries({ queryKey: ["runs"] });
      void qc.invalidateQueries({ queryKey: ["run-files", runId] });
      void qc.invalidateQueries({ queryKey: ["repository", id] });
    }
  }, [stream.status, qc, id, runId]);

  const turns = useMemo(() => groupTurns(conv.data?.messages ?? []), [conv.data?.messages]);
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns.length, stream.steps.length, stream.status]);

  const files = useQuery({
    queryKey: ["run-files", runId],
    queryFn: () => api.runFiles(runId ?? ""),
    enabled: ready && Boolean(runId) && !running,
  });

  const send = useMutation({
    mutationFn: (content: string) => api.chat(id, content),
    onSuccess: (res) => {
      setText("");
      setRunId(res.run.run_id);
      void qc.invalidateQueries({ queryKey: ["conversation", id] });
      void qc.invalidateQueries({ queryKey: ["runs"] });
    },
    onError: (err) => toast.error("Message not sent", { description: errorMessage(err) }),
  });
  const cancel = useMutation({
    mutationFn: () => api.cancelRun(runId ?? ""),
    onSuccess: () => toast.message("Cancelling the run…"),
    onError: (err) => toast.error("Could not cancel", { description: errorMessage(err) }),
  });
  const rename = useMutation({
    mutationFn: (t: string) => api.renameConversation(id, t),
    onSuccess: () => {
      setRenaming(false);
      void qc.invalidateQueries({ queryKey: ["conversation", id] });
    },
  });
  const remove = useMutation({
    mutationFn: () => api.deleteConversation(id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["conversations"] });
      router.push("/conversations");
    },
  });

  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    const content = text.trim();
    if (content.length < 5 || running) return;
    send.mutate(content);
  };

  if (conv.isError) {
    return (
      <DashboardShell>
        <ErrorBox error={conv.error} onRetry={() => void conv.refetch()} />
        <Link href="/conversations" className="btn-ghost">
          <ArrowLeft className="h-4 w-4" /> Back to conversations
        </Link>
      </DashboardShell>
    );
  }

  return (
    <DashboardShell>
      <div className="flex flex-wrap items-center gap-3">
        <Link href="/conversations" className="btn-ghost !p-2" aria-label="Back to conversations">
          <ArrowLeft className="h-4 w-4" />
        </Link>
        {renaming ? (
          <form
            className="flex flex-1 items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              if (title.trim()) rename.mutate(title.trim());
            }}
          >
            <input autoFocus value={title} onChange={(e) => setTitle(e.target.value)} className="min-w-0 flex-1 rounded-lg border border-ink-200 bg-transparent px-2 py-1 text-lg font-semibold dark:border-ink-800" aria-label="Conversation title" />
            <button type="submit" className="btn-primary !py-1.5">Save</button>
            <button type="button" className="btn-ghost !py-1.5" onClick={() => setRenaming(false)}>Cancel</button>
          </form>
        ) : (
          <>
            <h1 className="min-w-0 flex-1 truncate text-xl font-semibold">{conv.data?.title ?? "…"}</h1>
            {conv.data ? <StatusPill status={running ? "running" : conv.data.status} /> : null}
            <button type="button" className="btn-ghost !p-2" aria-label="Rename" onClick={() => { setTitle(conv.data?.title ?? ""); setRenaming(true); }}>
              <Pencil className="h-4 w-4" />
            </button>
            <button type="button" className="btn-ghost !p-2" aria-label="Delete conversation" onClick={() => { if (window.confirm("Delete this conversation?")) remove.mutate(); }}>
              <Trash2 className="h-4 w-4" />
            </button>
          </>
        )}
      </div>

      <div className="grid gap-6 xl:grid-cols-[1fr_360px]">
        <div className="flex min-h-[60vh] flex-col">
          <div className="flex-1 space-y-6 pb-4">
            {conv.isLoading ? (
              <Spinner />
            ) : turns.length === 0 && !running ? (
              <EmptyState title="No messages yet" hint="Describe what you want; Noesis will plan and run it." />
            ) : (
              turns.map((t, i) => <TurnView key={t.user?.id ?? t.answer?.id ?? i} turn={t} />)
            )}
            {running ? (
              <div className="flex gap-3">
                <div className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-gradient-to-br from-brand-500 to-brand-700 text-white">
                  <Bot className="h-4 w-4" aria-hidden />
                </div>
                <div className="min-w-0 flex-1">
                  <OrchestrationPanel stages={stream.stages} live stacked waitingText={stream.status === "queued" ? "Queued: waiting for the model to be free…" : "Starting the agents…"} />
                </div>
              </div>
            ) : null}
            <div ref={bottomRef} />
          </div>

          <form onSubmit={onSubmit} className="sticky bottom-0 -mx-1 border-t border-ink-200 bg-ink-50/95 px-1 pt-3 backdrop-blur dark:border-ink-800 dark:bg-ink-950/95">
            <div className="flex items-end gap-2">
              <TextArea
                rows={2}
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) onSubmit(e);
                }}
                placeholder={running ? "A run is in progress…" : "Ask a follow-up (Enter to send, Shift+Enter for a new line)"}
                disabled={running || send.isPending}
                aria-label="Message"
                className="resize-none"
              />
              {running ? (
                <button type="button" className="btn-ghost border border-ink-200 dark:border-ink-800" onClick={() => cancel.mutate()} disabled={!runId || cancel.isPending}>
                  <Square className="h-4 w-4" aria-hidden /> Stop
                </button>
              ) : (
                <button type="submit" className="btn-primary" disabled={send.isPending || text.trim().length < 5}>
                  <Send className="h-4 w-4" aria-hidden /> Send
                </button>
              )}
            </div>
          </form>
        </div>

        <aside className="space-y-4">
          {runId ? (
            <>
              {!running && stream.outcome ? <VerdictCard outcome={stream.outcome} /> : null}
              {!running && stream.stages.length ? (
                <Card title="Agents on this run" actions={<Link href={`/runs/${runId}`} className="text-xs font-medium text-brand-600 dark:text-brand-300">Details</Link>}>
                  <OrchestrationPanel stages={stream.stages} live={false} compact />
                </Card>
              ) : null}
              {!running && stream.steps.length ? (
                <Card title="Last run" actions={<Link href={`/runs/${runId}`} className="text-xs font-medium text-brand-600 dark:text-brand-300">Details</Link>}>
                  <RunProgress stream={stream} compact />
                </Card>
              ) : null}
              <Card title="Workspace files">
                {running ? (
                  <p className="text-sm text-ink-500">Available when the run finishes.</p>
                ) : files.isLoading ? (
                  <Spinner />
                ) : (files.data ?? []).length === 0 ? (
                  <p className="text-sm text-ink-500">No files. Coding steps write their output here.</p>
                ) : (
                  <ul className="space-y-1">
                    {(files.data ?? []).map((f) => (
                      <li key={f.path}>
                        <button type="button" onClick={() => setOpenFile(f.path)} className={cn("flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm hover:bg-ink-100 dark:hover:bg-ink-900/60", openFile === f.path && "bg-ink-100 dark:bg-ink-900/60")}>
                          <FileCode2 className="h-4 w-4 shrink-0 text-ink-400" aria-hidden />
                          <span className="min-w-0 flex-1 truncate font-mono text-xs">{f.path}</span>
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </Card>
            </>
          ) : (
            <Card title="Runs">
              <p className="text-sm text-ink-500">The plan, agent steps, verdict and any files written will appear here.</p>
            </Card>
          )}
          <RepositoryCard conversationId={id} running={running} />
        </aside>
      </div>
      {openFile && runId ? <FileViewer runId={runId} path={openFile} onClose={() => setOpenFile(null)} /> : null}
    </DashboardShell>
  );
}
