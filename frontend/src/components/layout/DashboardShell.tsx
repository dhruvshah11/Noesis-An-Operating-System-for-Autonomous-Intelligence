"use client";

import { ServerOff } from "lucide-react";
import { useCallback, useState } from "react";

import { Spinner } from "@/components/common";
import { ApprovalsBanner } from "@/components/layout/ApprovalsBanner";
import { Sidebar } from "@/components/layout/Sidebar";
import { Topbar } from "@/components/layout/Topbar";
import { useRequireAuth } from "@/lib/auth";

export function DashboardShell({ children }: { readonly children: React.ReactNode }): JSX.Element {
  const [compact, setCompact] = useState<boolean>(false);
  const onToggle = useCallback(() => setCompact((v) => !v), []);
  const auth = useRequireAuth();

  let body: React.ReactNode = children;
  if (auth.phase === "loading" || auth.phase === "anonymous") {
    body = (
      <div className="grid min-h-[50vh] place-items-center">
        <Spinner label={auth.phase === "loading" ? "Connecting to Noesis…" : "Redirecting to sign in…"} />
      </div>
    );
  } else if (auth.phase === "offline") {
    body = (
      <div className="mx-auto mt-16 max-w-lg card p-8 text-center">
        <ServerOff className="mx-auto h-8 w-8 text-ink-400" aria-hidden />
        <h1 className="mt-3 text-lg font-semibold">Can’t reach the Noesis API</h1>
        <p className="mt-2 text-sm text-ink-500 dark:text-ink-400">
          The dashboard is running but the backend did not answer. Start it (for example <code className="font-mono">docker compose up</code> or{" "}
          <code className="font-mono">uvicorn noesis.api.main:app</code>) and check <code className="font-mono">BACKEND_BASE_URL</code>.
        </p>
        <button type="button" className="btn-primary mt-5" onClick={() => void auth.reload()}>
          Try again
        </button>
      </div>
    );
  }

  return (
    <div className="flex min-h-screen w-full bg-ink-50 text-ink-900 dark:bg-ink-950 dark:text-ink-100">
      <Sidebar compact={compact} />
      <div className="flex min-w-0 flex-1 flex-col">
        <Topbar compact={compact} onToggleCompact={onToggle} />
        <main className="min-w-0 flex-1 animate-fade-in space-y-6 p-4 md:p-6 xl:p-8">
          {auth.phase === "authenticated" ? <ApprovalsBanner /> : null}
          {body}
        </main>
      </div>
    </div>
  );
}
