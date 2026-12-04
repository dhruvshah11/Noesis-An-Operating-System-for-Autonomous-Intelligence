"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileSearch, FileText, Search, Trash2, Upload, X } from "lucide-react";
import { type FormEvent, useRef, useState } from "react";
import { toast } from "sonner";

import { Card, EmptyState, ErrorBox, PageHeader, Spinner, StatusPill, TextArea, TextInput } from "@/components/common";
import { DashboardShell } from "@/components/layout/DashboardShell";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import type { DocumentInfo, SearchHit } from "@/lib/api/types";
import { useAuth } from "@/lib/auth";
import { cn, formatBytes, timeAgo } from "@/lib/format";

const ACCEPT = ".txt,.md,.markdown,.html,.htm,.csv,.tsv,.pdf,.docx";

function AddDocuments(): JSX.Element {
  const qc = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const upload = useMutation({
    mutationFn: async (files: File[]) => {
      const out: DocumentInfo[] = [];
      for (const f of files) out.push(await api.uploadDocument(f));
      return out;
    },
    onSuccess: (docs) => {
      const failed = docs.filter((d) => d.ingestion_status !== "ready");
      if (failed.length) toast.warning(`${failed.length} file(s) had no extractable text`);
      else toast.success(`Indexed ${docs.length} document(s)`, { description: docs.map((d) => `${d.title}: ${d.chunk_count} chunks`).join(" · ") });
      void qc.invalidateQueries({ queryKey: ["documents"] });
    },
    onError: (err) => toast.error("Upload failed", { description: errorMessage(err) }),
  });
  const paste = useMutation({
    mutationFn: () => api.createDocument(title.trim(), content),
    onSuccess: (d) => {
      toast.success(`Indexed “${d.title}”`, { description: `${d.chunk_count} chunks` });
      setTitle("");
      setContent("");
      setPasteOpen(false);
      void qc.invalidateQueries({ queryKey: ["documents"] });
    },
    onError: (err) => toast.error("Could not add text", { description: errorMessage(err) }),
  });
  const onFiles = (list: FileList | null): void => {
    if (list?.length) upload.mutate(Array.from(list));
  };
  return (
    <Card title="Add knowledge">
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          onFiles(e.dataTransfer.files);
        }}
        className={cn(
          "flex flex-col items-center justify-center gap-2 rounded-2xl border-2 border-dashed px-6 py-8 text-center transition",
          dragging ? "border-brand-400 bg-brand-50/60 dark:bg-brand-950/30" : "border-ink-200 dark:border-ink-800",
        )}
      >
        <Upload className="h-6 w-6 text-ink-400" aria-hidden />
        <p className="text-sm font-medium">{upload.isPending ? "Parsing and indexing…" : "Drop files here or choose files"}</p>
        <p className="text-xs text-ink-500">PDF, DOCX, Markdown, text, HTML, CSV · up to 20 MB each</p>
        <div className="mt-2 flex gap-2">
          <button type="button" className="btn-primary" onClick={() => input.current?.click()} disabled={upload.isPending}>
            Choose files
          </button>
          <button type="button" className="btn-ghost border border-ink-200 dark:border-ink-800" onClick={() => setPasteOpen((v) => !v)}>
            Paste text
          </button>
        </div>
        <input ref={input} type="file" multiple accept={ACCEPT} className="hidden" onChange={(e) => onFiles(e.target.files)} aria-label="Upload documents" />
      </div>
      {pasteOpen ? (
        <form
          className="mt-4 space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (title.trim() && content.trim()) paste.mutate();
          }}
        >
          <TextInput placeholder="Title" value={title} onChange={(e) => setTitle(e.target.value)} aria-label="Document title" />
          <TextArea rows={6} placeholder="Paste text…" value={content} onChange={(e) => setContent(e.target.value)} aria-label="Document text" />
          <button type="submit" className="btn-primary" disabled={paste.isPending || !title.trim() || !content.trim()}>
            {paste.isPending ? "Indexing…" : "Add"}
          </button>
        </form>
      ) : null}
    </Card>
  );
}

function SearchBox(): JSX.Element {
  const [q, setQ] = useState("");
  const search = useMutation({ mutationFn: (query: string) => api.searchDocuments(query) });
  const hits: SearchHit[] = search.data?.data ?? [];
  const usesEmbeddings = Boolean((search.data?.meta as { embeddings?: boolean } | undefined)?.embeddings);
  const onSubmit = (e: FormEvent): void => {
    e.preventDefault();
    if (q.trim()) search.mutate(q.trim());
  };
  return (
    <Card title="Search your documents" actions={search.data ? <span className="text-xs text-ink-500">{usesEmbeddings ? "hybrid: BM25 + embeddings" : "BM25 keyword (no embedding model)"}</span> : null}>
      <form onSubmit={onSubmit} className="flex gap-2">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-400" aria-hidden />
          <TextInput value={q} onChange={(e) => setQ(e.target.value)} placeholder="Ask about your documents…" className="pl-9" aria-label="Search query" />
        </div>
        <button type="submit" className="btn-primary" disabled={search.isPending || !q.trim()}>
          Search
        </button>
      </form>
      <div className="mt-4 space-y-3">
        {search.isPending ? <Spinner /> : null}
        {search.isError ? <ErrorBox error={search.error} /> : null}
        {search.isSuccess && hits.length === 0 ? <p className="text-sm text-ink-500">No passages matched.</p> : null}
        {hits.map((h, i) => (
          <article key={h.chunk_id} className="rounded-xl border border-ink-200 p-3 dark:border-ink-800">
            <div className="flex flex-wrap items-center gap-2 text-xs text-ink-500">
              <span className="font-semibold text-ink-700 dark:text-ink-200">[{i + 1}] {h.document_title}</span>
              <span>chunk {h.chunk_index + 1}</span>
              <span>chars {h.start_char}–{h.end_char}</span>
              <span className="ml-auto tabular-nums">score {h.score.toFixed(2)}{h.bm25_rank ? ` · bm25 #${h.bm25_rank}` : ""}{h.vector_rank ? ` · vec #${h.vector_rank}` : ""}</span>
            </div>
            <p className="mt-2 line-clamp-5 whitespace-pre-wrap text-sm">{h.text}</p>
          </article>
        ))}
      </div>
    </Card>
  );
}

function DocumentDrawer({ id, onClose }: { readonly id: string; readonly onClose: () => void }): JSX.Element {
  const q = useQuery({ queryKey: ["document", id], queryFn: () => api.getDocument(id) });
  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-ink-950/50" onClick={onClose} role="dialog" aria-modal="true" aria-label="Document details">
      <div className="h-full w-full max-w-xl overflow-y-auto bg-white p-6 shadow-card dark:bg-ink-950" onClick={(e) => e.stopPropagation()}>
        <div className="mb-4 flex items-center gap-2">
          <h2 className="min-w-0 flex-1 truncate text-lg font-semibold">{q.data?.title ?? "Document"}</h2>
          <button type="button" className="btn-ghost !p-2" onClick={onClose} aria-label="Close"><X className="h-4 w-4" /></button>
        </div>
        {q.isLoading ? <Spinner /> : q.isError ? <ErrorBox error={q.error} /> : q.data ? (
          <div className="space-y-3">
            <p className="text-xs text-ink-500">
              {q.data.mime_type} · {formatBytes(q.data.byte_size)} · {q.data.chunk_count} chunks · {q.data.metadata.embedded ? "embedded" : "keyword-indexed"}
            </p>
            {(q.data.chunks ?? []).map((c) => (
              <div key={c.id} className="rounded-xl border border-ink-200 p-3 text-sm dark:border-ink-800">
                <p className="mb-1 text-xs text-ink-500">Chunk {c.index + 1} · chars {c.start_char}–{c.end_char}</p>
                <p className="whitespace-pre-wrap">{c.text}</p>
              </div>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default function DocumentsPage(): JSX.Element {
  const { phase } = useAuth();
  const qc = useQueryClient();
  const docs = useQuery({ queryKey: ["documents"], queryFn: api.listDocuments, enabled: phase === "authenticated" });
  const [open, setOpen] = useState<string | null>(null);
  const del = useMutation({
    mutationFn: (id: string) => api.deleteDocument(id),
    onSuccess: () => {
      toast.success("Document removed");
      void qc.invalidateQueries({ queryKey: ["documents"] });
    },
    onError: (err) => toast.error("Delete failed", { description: errorMessage(err) }),
  });

  return (
    <DashboardShell>
      <PageHeader eyebrow="Knowledge" title="Documents" description="Files you add are split into passages and indexed for the RAG agent. Answers cite the document and passage they came from. Documents are private to your account." />
      <div className="grid gap-6 xl:grid-cols-2">
        <AddDocuments />
        <SearchBox />
      </div>
      <Card title={`Library${docs.data ? ` (${docs.data.length})` : ""}`} padded={false}>
        <div className="px-5 pb-5">
          {docs.isLoading ? (
            <Spinner />
          ) : docs.isError ? (
            <ErrorBox error={docs.error} onRetry={() => void docs.refetch()} />
          ) : (docs.data ?? []).length === 0 ? (
            <EmptyState icon={<FileSearch className="h-6 w-6" />} title="No documents yet" hint="Add files above; then ask questions about them in a chat." />
          ) : (
            <ul className="divide-y divide-ink-100 dark:divide-ink-900">
              {(docs.data ?? []).map((d) => (
                <li key={d.id} className="group flex items-center gap-3 py-3">
                  <FileText className="h-5 w-5 shrink-0 text-ink-400" aria-hidden />
                  <button type="button" className="min-w-0 flex-1 text-left" onClick={() => setOpen(d.id)}>
                    <p className="truncate text-sm font-medium group-hover:text-brand-600 dark:group-hover:text-brand-300">{d.title}</p>
                    <p className="truncate text-xs text-ink-500">
                      {d.source_uri.replace(/^upload:\/\//, "")} · {formatBytes(d.byte_size)} · {d.chunk_count} chunks · {timeAgo(d.created_at)}
                    </p>
                  </button>
                  <StatusPill status={d.ingestion_status} />
                  <button
                    type="button"
                    className="btn-ghost !p-2 opacity-0 transition group-hover:opacity-100 focus:opacity-100"
                    aria-label={`Delete ${d.title}`}
                    onClick={() => {
                      if (window.confirm(`Remove “${d.title}” and its passages?`)) del.mutate(d.id);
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
      {open ? <DocumentDrawer id={open} onClose={() => setOpen(null)} /> : null}
    </DashboardShell>
  );
}
