"use client";

import {
  BarChart3,
  Bot,
  BrainCircuit,
  FileSearch,
  LayoutDashboard,
  LogOut,
  MessageSquare,
  ScrollText,
  Settings2,
  ShieldCheck,
  Sparkles,
  Workflow,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ComponentType, SVGProps } from "react";

import { useAuth } from "@/lib/auth";
import { NOESIS_BRAND } from "@/lib/brand";
import { cn } from "@/lib/format";

type Icon = ComponentType<SVGProps<SVGSVGElement>>;

interface NavItem {
  readonly href: string;
  readonly label: string;
  readonly Icon: Icon;
}

export const NAV: readonly NavItem[] = [
  { href: "/", label: "Dashboard", Icon: LayoutDashboard },
  { href: "/conversations", label: "Chat", Icon: MessageSquare },
  { href: "/runs", label: "Runs", Icon: Workflow },
  { href: "/agents", label: "Agents", Icon: Bot },
  { href: "/documents", label: "Documents", Icon: FileSearch },
  { href: "/memory", label: "Memory", Icon: BrainCircuit },
  { href: "/metrics", label: "Observability", Icon: Sparkles },
  { href: "/audit", label: "Audit log", Icon: ShieldCheck },
  { href: "/benchmarks", label: "Benchmarks", Icon: BarChart3 },
  { href: "/settings", label: "Settings", Icon: Settings2 },
] as const;

function initials(nameOrEmail: string): string {
  const base = nameOrEmail.split("@")[0] ?? nameOrEmail;
  const parts = base.split(/[\s._-]+/).filter(Boolean);
  return ((parts[0]?.[0] ?? "?") + (parts[1]?.[0] ?? "")).toUpperCase();
}

export function Sidebar({ compact = false }: { readonly compact?: boolean }): JSX.Element {
  const pathname = (usePathname() as string | null) ?? "/";
  const { user, status, logout } = useAuth();
  const active = (href: string): boolean => (href === "/" ? pathname === "/" : pathname === href || pathname.startsWith(`${href}/`));
  const display = (user?.full_name ?? "") || (user?.email ?? "Not signed in");

  return (
    <aside
      className={cn(
        "sticky top-0 hidden h-screen shrink-0 flex-col border-r border-ink-200 bg-white/70 backdrop-blur transition-[width] duration-200 dark:border-ink-800 dark:bg-ink-950/60 md:flex",
        compact ? "w-[76px]" : "w-64",
      )}
    >
      <div className="flex items-center gap-3 px-4 py-5">
        <div className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-gradient-to-br from-brand-500 to-brand-700 text-white shadow-card">
          <ScrollText className="h-5 w-5" aria-hidden />
        </div>
        {!compact && (
          <div className="min-w-0">
            <p className="truncate text-sm font-semibold text-ink-900 dark:text-ink-50">{NOESIS_BRAND.product}</p>
            <p className="truncate text-xs text-ink-500 dark:text-ink-400">Autonomous agent OS</p>
          </div>
        )}
      </div>

      <nav className="flex-1 space-y-1 overflow-y-auto px-3 py-2" aria-label="Main">
        {NAV.map(({ href, label, Icon }) => {
          const isActive = active(href);
          return (
            <Link key={href} href={href} className="sidebar-link" data-active={isActive || undefined} aria-current={isActive ? "page" : undefined} title={compact ? label : undefined}>
              <Icon className="h-[18px] w-[18px] shrink-0" aria-hidden />
              {!compact && <span className="flex-1 truncate">{label}</span>}
            </Link>
          );
        })}
      </nav>

      <footer className="border-t border-ink-200 px-4 py-3 dark:border-ink-800">
        <div className="flex items-center gap-3">
          <div className="grid h-8 w-8 shrink-0 place-items-center rounded-full bg-gradient-to-br from-brand-400 to-brand-700 text-xs font-semibold text-white shadow-soft">
            {user ? initials(display) : "?"}
          </div>
          {!compact && (
            <div className="min-w-0 flex-1">
              <p className="truncate text-xs font-semibold text-ink-900 dark:text-ink-100">{display}</p>
              <p className="truncate text-[11px] text-ink-500 dark:text-ink-400">{user ? (user.is_admin ? "Administrator" : "Member") : "Sign in to continue"}</p>
            </div>
          )}
          {!compact && user && status?.auth_mode !== "disabled" ? (
            <button type="button" onClick={logout} className="btn-ghost !p-2" aria-label="Sign out" title="Sign out">
              <LogOut className="h-4 w-4" aria-hidden />
            </button>
          ) : null}
        </div>
        {!compact && <p className="mt-3 text-[11px] text-ink-500 dark:text-ink-400">Created by Dhruv Shah</p>}
      </footer>
    </aside>
  );
}
