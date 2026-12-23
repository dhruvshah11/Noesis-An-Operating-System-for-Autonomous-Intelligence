"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, FileCode2, MessageSquare, Square } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Card, ErrorBox, PageHeader, Spinner, StatusPill } from "@/components/common";
import { Markdown } from "@/components/common/Markdown";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { FileViewer } from "@/components/runs/FileViewer";
import { DiffView } from "@/components/runs/DiffView";
import { OrchestrationPanel } from "@/components/runs/OrchestrationPanel";
import { RunProgress } from "@/components/runs/RunProgress";
import { StepDetail } from "@/components/runs/StepDetail";
import { VerdictCard } from "@/components/runs/VerdictCard";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";
import { formatBytes, timeAgo } from "@/lib/format";
import { useRunStream } from "@/lib/hooks/useRunStream";

export default function RunDetailPage(): JSX.Element {
  const params = useParams<{ id: string }>();
  const id = params.id;
  const { phase } = useAuth();
  const qc = useQueryClient();
  const ready = phase === "authenticated" && Boolean(id);
  const detail = useQuery({ queryKey: ["run", id], queryFn: () => api.getRun(id), enabled: ready });
  const live = detail.data && detail.data.status !== "archived";
  const stream = useRunStream(live ? id : null);
  const running = ["connecting", "queued", "planning", "running"].includes(stream.status) && Boolean(live);
  const outcome = stream.outcome ?? detail.data?.outcome ?? null;
  const stages = stream.stages.length ? stream.stages : outcome?.orchestration ?? [];
  const files = useQuery({ queryKey: ["run-files", id], queryFn: () => api.runFiles(id), enabled: ready && !running && Boolean(live) });
  const [openFile, setOpenFile] = useState<string | null>(null);
  const cancel = useMutation({
    mutationFn: () => api.cancelRun(id),
    onSuccess: () => toast.message("Cancelling…"),
    onError: (err) => toast.error("Could not cancel", { description: errorMessage(err) }),
  });

  useEffect(() => {
    if (["succeeded", "needs_review", "failed", "cancelled"].includes(stream.status)) {
      void qc.invalidateQueries({ queryKey: ["run", id] });
      void qc.invalidateQueries({ queryKey: ["run-files", id] });
    }
  }, [stream.status, qc, id]);

  if (detail.isError) {
    return (
      <DashboardShell>
        <ErrorBox error={detail.error} />
        <Link href="/runs" className="btn-ghost"><ArrowLeft className="h-4 w-4" /> Back to runs</Link>
      </DashboardShell>
    );
  }
  if (!detail.data) {
    return (
      <DashboardShell>
        <Spinner />
      </DashboardShell>
    );
  }
  const d = detail.data;
  const steps = outcome?.steps ?? [];
  const reasoning = (stream.plan ?? d.plan)?.reasoning;
  const rawMode = (stream.plan ?? d.plan)?.metadata?.planner_mode;
  const plannerMode = typeof rawMode === "string" ? rawMode : "";

  return (
    <DashboardShell>
      <Link href="/runs" className="inline-flex items-center gap-1 text-xs font-medium text-ink-500 hover:text-ink-800 dark:hover:text-ink-200">
        <ArrowLeft className="h-3.5 w-3.5" /> Runs
      </Link>
      <PageHeader
        eyebrow={`Run · ${timeAgo(d.created_at)}`}
        title={d.goal}
        actions={
          <>
            <StatusPill status={running ? stream.status : (outcome?.status ?? d.status)} />
            {d.conversation_id ? (
              <Link href={`/conversations/${d.conversation_id}`} className="btn-ghost border border-ink-200 dark:border-ink-800">
                <MessageSquare className="h-4 w-4" /> Chat
              </Link>
            ) : null}
            {running ? (
              <button type="button" className="btn-ghost border border-ink-200 dark:border-ink-800" onClick={() => cancel.mutate()}>
                <Square className="h-4 w-4" /> Stop
              </button>
            ) : null}
          </>
        }
      />
      {d.status === "archived" ? (
        <p className="rounded-xl bg-ink-100 px-3 py-2 text-xs text-ink-600 dark:bg-ink-900 dark:text-ink-300">
          This run finished before the backend last restarted; its stored step results are shown below.
        </p>
      ) : null}

      {stages.length || running ? (
        <div className="mb-6">
          <OrchestrationPanel stages={stages} live={running} />
        </div>
      ) : null}

      <div className="grid gap-6 xl:grid-cols-[1fr_360px]">
        <div className="space-y-6">
          {running && !stages.length ? <RunProgress stream={stream} /> : null}
          {outcome?.diff ? (
            <Card title={`Changes to the repository (${outcome.diff_stat?.files_changed ?? 0} file${outcome.diff_stat?.files_changed === 1 ? "" : "s"}, +${outcome.diff_stat?.insertions ?? 0} −${outcome.diff_stat?.deletions ?? 0})`}>
              <DiffView diff={outcome.diff} />
            </Card>
          ) : null}
          {outcome?.final_answer ? (
            <Card title="Final answer">
              <Markdown>{outcome.final_answer}</Markdown>
            </Card>
          ) : null}
          {reasoning ? (
            <Card title={`Plan${plannerMode ? ` (${plannerMode})` : ""}`}>
              <p className="whitespace-pre-wrap text-sm text-ink-600 dark:text-ink-300">{reasoning}</p>
            </Card>
          ) : null}
          {steps.length ? (
            <section className="space-y-3">
              <h2 className="text-sm font-semibold">Steps</h2>
              <ol className="space-y-3">
                {steps.map((s) => (
                  <StepDetail key={s.step_id} step={s} />
                ))}
              </ol>
            </section>
          ) : null}
        </div>
        <aside className="space-y-4">
          {outcome && !running && outcome.verdict.decision ? <VerdictCard outcome={outcome} /> : null}
          {live ? (
            <Card title="Workspace files">
              {running ? (
                <p className="text-sm text-ink-500">Available when the run finishes.</p>
              ) : (files.data ?? []).length === 0 ? (
                <p className="text-sm text-ink-500">No files written.</p>
              ) : (
                <ul className="space-y-1">
                  {(files.data ?? []).map((f) => (
                    <li key={f.path}>
                      <button type="button" onClick={() => setOpenFile(f.path)} className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-ink-100 dark:hover:bg-ink-900/60">
                        <FileCode2 className="h-4 w-4 shrink-0 text-ink-400" aria-hidden />
                        <span className="min-w-0 flex-1 truncate font-mono text-xs">{f.path}</span>
                        <span className="text-[11px] text-ink-500">{formatBytes(f.size)}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </Card>
          ) : null}
        </aside>
      </div>
      {openFile ? <FileViewer runId={id} path={openFile} onClose={() => setOpenFile(null)} /> : null}
    </DashboardShell>
  );
}
