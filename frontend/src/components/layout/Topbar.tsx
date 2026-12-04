"use client";

import { useQuery } from "@tanstack/react-query";
import { Cpu, Menu, Moon, PanelLeftClose, PanelLeftOpen, Send, Sun } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import { NAV } from "@/components/layout/Sidebar";
import { api } from "@/lib/api/client";
import { errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/format";

function useTheme(): [boolean, () => void] {
  const [dark, setDark] = useState<boolean>(true);
  useEffect(() => {
    try {
      const stored = window.localStorage.getItem("theme");
      setDark(stored ? stored === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches);
    } catch {
      /* default dark */
    }
  }, []);
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    try {
      window.localStorage.setItem("theme", dark ? "dark" : "light");
    } catch {
      /* private mode */
    }
  }, [dark]);
  return [dark, () => setDark((d) => !d)];
}

export function ModelChip(): JSX.Element | null {
  const { phase } = useAuth();
  const { data } = useQuery({ queryKey: ["llm-status"], queryFn: api.llmStatus, enabled: phase === "authenticated", refetchInterval: 60_000 });
  if (!data) return null;
  return (
    <Link
      href="/settings"
      className={cn(
        "hidden items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium sm:inline-flex",
        data.enabled
          ? "border-emerald-300 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200"
          : "border-amber-300 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200",
      )}
      title={data.reason}
    >
      <Cpu className="h-3.5 w-3.5" aria-hidden />
      {data.enabled ? data.model : "No model · heuristics"}
    </Link>
  );
}

export function Topbar({ compact, onToggleCompact }: { readonly compact: boolean; readonly onToggleCompact: () => void }): JSX.Element {
  const [dark, toggleTheme] = useTheme();
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const router = useRouter();

  const onKey = useCallback((e: KeyboardEvent) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      document.querySelector<HTMLInputElement>("input[name='ask-noesis']")?.focus();
    }
  }, []);
  useEffect(() => {
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onKey]);

  const onAsk = async (e: FormEvent): Promise<void> => {
    e.preventDefault();
    const text = goal.trim();
    if (text.length < 5) {
      toast.message("Write at least a few words for Noesis to work on.");
      return;
    }
    setBusy(true);
    try {
      const conv = await api.createConversation(text.length > 70 ? `${text.slice(0, 67)}…` : text);
      await api.chat(conv.id, text);
      setGoal("");
      router.push(`/conversations/${conv.id}`);
    } catch (err) {
      toast.error("Could not start the run", { description: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <header className="sticky top-0 z-20 border-b border-ink-200 bg-white/70 backdrop-blur dark:border-ink-800 dark:bg-ink-950/60">
      <div className="flex h-16 items-center gap-3 px-4">
        <button type="button" onClick={() => setMobileOpen((v) => !v)} className="btn-ghost !p-2 md:hidden" aria-label="Open navigation" aria-expanded={mobileOpen}>
          <Menu className="h-[18px] w-[18px]" />
        </button>
        <button type="button" onClick={onToggleCompact} className="btn-ghost hidden !p-2 md:inline-flex" aria-label={compact ? "Expand sidebar" : "Collapse sidebar"} aria-pressed={compact}>
          {compact ? <PanelLeftOpen className="h-[18px] w-[18px]" /> : <PanelLeftClose className="h-[18px] w-[18px]" />}
        </button>

        <form onSubmit={(e) => void onAsk(e)} className="relative max-w-2xl flex-1">
          <input
            name="ask-noesis"
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="Ask Noesis to research, code or plan something…  (⌘K)"
            aria-label="Ask Noesis"
            disabled={busy}
            className="w-full rounded-xl border border-ink-200 bg-ink-50 py-2.5 pl-4 pr-11 text-sm placeholder:text-ink-400 transition focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-500/60 dark:border-ink-800 dark:bg-ink-900/50"
          />
          <button type="submit" disabled={busy} className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded-lg p-2 text-brand-600 transition hover:bg-brand-50 disabled:opacity-50 dark:text-brand-300 dark:hover:bg-brand-950/50" aria-label="Send goal to Noesis">
            <Send className="h-4 w-4" />
          </button>
        </form>

        <div className="ml-auto flex items-center gap-2">
          <ModelChip />
          <button type="button" onClick={toggleTheme} className="btn-ghost !p-2" aria-pressed={dark} aria-label="Toggle theme">
            {dark ? <Sun className="h-[18px] w-[18px]" /> : <Moon className="h-[18px] w-[18px]" />}
          </button>
        </div>
      </div>
      {mobileOpen ? (
        <nav className="grid grid-cols-3 gap-1 border-t border-ink-200 p-2 dark:border-ink-800 md:hidden" aria-label="Mobile">
          {NAV.map(({ href, label, Icon }) => (
            <Link key={href} href={href} onClick={() => setMobileOpen(false)} className="sidebar-link !gap-2 !px-2 !py-2 text-xs">
              <Icon className="h-4 w-4" aria-hidden />
              {label}
            </Link>
          ))}
        </nav>
      ) : null}
    </header>
  );
}
