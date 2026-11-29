"use client";

import { useQuery } from "@tanstack/react-query";
import { Copy, X } from "lucide-react";
import { useEffect } from "react";
import { toast } from "sonner";

import { ErrorBox, Spinner } from "@/components/common";
import { api } from "@/lib/api/client";

export function FileViewer({ runId, path, onClose }: { readonly runId: string; readonly path: string; readonly onClose: () => void }): JSX.Element {
  const q = useQuery({ queryKey: ["run-file", runId, path], queryFn: () => api.runFile(runId, path) });
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-ink-950/60 p-4" role="dialog" aria-modal="true" aria-label={path} onClick={onClose}>
      <div className="card flex max-h-[85vh] w-full max-w-4xl flex-col overflow-hidden" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2 border-b border-ink-200 px-4 py-3 dark:border-ink-800">
          <p className="min-w-0 flex-1 truncate font-mono text-sm">{path}</p>
          <button
            type="button"
            className="btn-ghost !p-2"
            aria-label="Copy file contents"
            disabled={!q.data}
            onClick={() => {
              if (q.data) void navigator.clipboard.writeText(q.data.content).then(() => toast.success("Copied"));
            }}
          >
            <Copy className="h-4 w-4" />
          </button>
          <button type="button" className="btn-ghost !p-2" aria-label="Close" onClick={onClose}>
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto bg-ink-950 p-4">
          {q.isLoading ? <Spinner /> : q.isError ? <ErrorBox error={q.error} /> : <pre className="font-mono text-[12.5px] leading-5 text-ink-100">{q.data?.content}</pre>}
        </div>
      </div>
    </div>
  );
}
