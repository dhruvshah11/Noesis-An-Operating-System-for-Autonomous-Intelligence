"use client";

/**
 * The git repository a conversation works on: attach one, see what the agents
 * changed, download the changes as a patch.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, GitBranch, Trash2, Upload } from "lucide-react";
import { type FormEvent, useRef, useState } from "react";
import { toast } from "sonner";

import { Card, Spinner, TextInput } from "@/components/common";
import { api } from "@/lib/api/client";
import { errorMessage, HttpError } from "@/lib/api/http";

/** "github.com/psf/requests" from a clone address. */
export function shortRepo(url: string | undefined): string {
  return (url ?? "").replace(/^https?:\/\//, "").replace(/\.git$/, "") || "repository";
}

export function RepositoryCard({ conversationId, running }: { readonly conversationId: string; readonly running: boolean }): JSX.Element {
  const qc = useQueryClient();
  const key = ["repository", conversationId];
  const repo = useQuery({ queryKey: key, queryFn: () => api.getRepository(conversationId), enabled: Boolean(conversationId) });
  const [url, setUrl] = useState("");
  const [ref, setRef] = useState("");
  const refresh = (): void => {
    void qc.invalidateQueries({ queryKey: key });
    void qc.invalidateQueries({ queryKey: ["conversation-files", conversationId] });
  };

  const attach = useMutation({
    mutationFn: (replace: boolean) => api.attachRepository(conversationId, url.trim(), ref.trim() || null, replace),
    onSuccess: (info) => {
      toast.success("Repository attached", { description: `${shortRepo(info.url)} at ${info.head?.slice(0, 8) ?? "?"}` });
      setUrl("");
      setRef("");
      refresh();
    },
    onError: (err) => {
      if (err instanceof HttpError && err.status === 409) {
        if (window.confirm("This conversation's workspace already has files. Delete them and attach the repository?")) attach.mutate(true);
        return;
      }
      toast.error("Could not attach the repository", { description: errorMessage(err) });
    },
  });
  const upload = useMutation({
    mutationFn: ({ file, replace }: { file: File; replace: boolean }) => api.uploadRepository(conversationId, file, replace),
    onSuccess: (info) => {
      toast.success("Project uploaded", { description: `${info.url ?? "project"} is ready to work on` });
      refresh();
    },
    onError: (err, vars) => {
      if (err instanceof HttpError && err.status === 409) {
        if (window.confirm("This conversation's workspace already has files. Delete them and use the uploaded project?")) upload.mutate({ file: vars.file, replace: true });
        return;
      }
      toast.error("Could not use that archive", { description: errorMessage(err) });
    },
  });
  const picker = useRef<HTMLInputElement>(null);
  const detach = useMutation({
    mutationFn: () => api.detachRepository(conversationId),
    onSuccess: () => {
      toast.success("Repository removed");
      refresh();
    },
    onError: (err) => toast.error("Could not remove the repository", { description: errorMessage(err) }),
  });
  const download = useMutation({
    mutationFn: () => api.repositoryPatch(conversationId),
    onSuccess: (blob) => {
      const href = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = href;
      a.download = "noesis-changes.patch";
      a.click();
      URL.revokeObjectURL(href);
    },
    onError: (err) => toast.error("Could not download the patch", { description: errorMessage(err) }),
  });
  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    if (url.trim()) attach.mutate(false);
  };

  const info = repo.data?.info;
  const hosts = repo.data?.allowedHosts ?? [];
  const roots = repo.data?.localRoots ?? [];
  const title = <span className="inline-flex items-center gap-2"><GitBranch className="h-4 w-4" aria-hidden /> Repository</span>;

  if (repo.isLoading) return <Card title={title}><Spinner /></Card>;
  if (!info?.attached) {
    return (
      <Card title={title}>
        <p className="text-sm text-ink-600 dark:text-ink-300">Give the agents a project to work on: they read the relevant files, change them, run the tests, and you get the changes as a patch. Nothing is pushed anywhere.</p>
        <form onSubmit={onSubmit} className="mt-3 space-y-2">
          <TextInput aria-label="Repository address" placeholder="https://github.com/owner/project" value={url} onChange={(e) => setUrl(e.target.value)} disabled={running} />
          <div className="flex gap-2">
            <TextInput aria-label="Branch or tag (optional)" placeholder="Branch (optional)" value={ref} onChange={(e) => setRef(e.target.value)} disabled={running} />
            <button type="submit" className="btn-primary shrink-0" disabled={!url.trim() || attach.isPending || running}>
              {attach.isPending ? "Cloning…" : "Attach"}
            </button>
          </div>
        </form>
        {hosts.length ? <p className="mt-2 text-xs text-ink-500 dark:text-ink-400">Allowed hosts: {hosts.join(", ")}.</p> : null}
        {roots.length ? <p className="mt-1 text-xs text-ink-500 dark:text-ink-400">Or type the path of a folder on the server under: {roots.join(", ")}.</p> : null}
        <div className="mt-3 border-t border-ink-200 pt-3 dark:border-ink-800">
          <input
            ref={picker}
            type="file"
            accept=".zip,application/zip"
            className="sr-only"
            aria-label="Project zip file"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) upload.mutate({ file, replace: false });
              e.target.value = "";
            }}
          />
          <button type="button" className="btn-ghost w-full border border-ink-200 !py-1.5 text-xs dark:border-ink-800" disabled={upload.isPending || running} onClick={() => picker.current?.click()}>
            <Upload className="h-3.5 w-3.5" aria-hidden /> {upload.isPending ? "Uploading…" : "Upload a project as a zip (works offline)"}
          </button>
        </div>
      </Card>
    );
  }
  const changed = info.files_changed ?? 0;
  return (
    <Card
      title={title}
      actions={
        <button
          type="button"
          className="btn-ghost !p-2 text-rose-600 dark:text-rose-400"
          aria-label="Remove the repository from this conversation"
          disabled={running || detach.isPending}
          onClick={() => {
            if (window.confirm("Remove the repository and any changes that were not downloaded?")) detach.mutate();
          }}
        >
          <Trash2 className="h-4 w-4" aria-hidden />
        </button>
      }
    >
      <p className="break-all text-sm font-medium">{info.url?.startsWith("uploaded: ") ? info.url : shortRepo(info.url)}</p>
      <p className="mt-0.5 text-xs text-ink-600 dark:text-ink-300">
        {info.branch} at <code className="font-mono">{info.head?.slice(0, 8)}</code>
      </p>
      {changed ? (
        <>
          <p className="mt-3 text-sm">
            {changed} file{changed === 1 ? "" : "s"} changed: <span className="text-emerald-700 dark:text-emerald-300">+{info.insertions ?? 0} added</span>,{" "}
            <span className="text-rose-700 dark:text-rose-300">−{info.deletions ?? 0} removed</span>
          </p>
          <ul className="mt-1.5 space-y-0.5">
            {(info.files ?? []).map((f) => (
              <li key={f.path} className="flex items-center justify-between gap-2 font-mono text-xs">
                <span className="min-w-0 truncate" title={f.path}>{f.path}</span>
                <span className="shrink-0 text-ink-600 dark:text-ink-300">+{f.added} −{f.removed}</span>
              </li>
            ))}
          </ul>
          <button type="button" className="btn-ghost mt-3 w-full border border-ink-200 !py-1.5 text-xs dark:border-ink-800" onClick={() => download.mutate()} disabled={download.isPending}>
            <Download className="h-3.5 w-3.5" aria-hidden /> Download patch
          </button>
        </>
      ) : (
        <p className="mt-3 text-sm text-ink-600 dark:text-ink-300">No changes yet. Ask for one in the chat.</p>
      )}
    </Card>
  );
}
