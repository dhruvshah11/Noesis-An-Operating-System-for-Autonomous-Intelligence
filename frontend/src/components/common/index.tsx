"use client";

import { AlertTriangle, Inbox, Loader2 } from "lucide-react";
import { forwardRef, type ReactNode } from "react";

import { Badge } from "@/components/ui/Badge";
import { errorMessage } from "@/lib/api/http";
import { cn } from "@/lib/format";

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
}: {
  readonly eyebrow?: string;
  readonly title: string;
  readonly description?: ReactNode;
  readonly actions?: ReactNode;
}): JSX.Element {
  return (
    <header className="flex flex-col gap-3 md:flex-row md:items-end md:justify-between">
      <div className="min-w-0">
        {eyebrow ? <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-brand-600 dark:text-brand-300">{eyebrow}</p> : null}
        <h1 className="mt-1 text-2xl font-semibold tracking-tight text-ink-900 dark:text-ink-50">{title}</h1>
        {description ? <p className="mt-1 max-w-3xl text-sm text-ink-500 dark:text-ink-400">{description}</p> : null}
      </div>
      {actions ? <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div> : null}
    </header>
  );
}

export function Card({ className, children, title, actions, padded = true }: {
  readonly className?: string;
  readonly children: ReactNode;
  readonly title?: ReactNode;
  readonly actions?: ReactNode;
  readonly padded?: boolean;
}): JSX.Element {
  return (
    <section className={cn("card", padded && "p-5", className)}>
      {title || actions ? (
        <div className={cn("mb-4 flex items-center justify-between gap-3", !padded && "px-5 pt-5")}>
          {title ? <h2 className="text-sm font-semibold text-ink-900 dark:text-ink-100">{title}</h2> : <span />}
          {actions}
        </div>
      ) : null}
      {children}
    </section>
  );
}

export function Spinner({ className, label }: { readonly className?: string; readonly label?: string }): JSX.Element {
  return (
    <span role="status" className={cn("inline-flex items-center gap-2 text-sm text-ink-500 dark:text-ink-400", className)}>
      <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
      {label ?? "Loading…"}
    </span>
  );
}

export function EmptyState({ title, hint, action, icon }: {
  readonly title: string;
  readonly hint?: ReactNode;
  readonly action?: ReactNode;
  readonly icon?: ReactNode;
}): JSX.Element {
  return (
    <div className="flex flex-col items-center justify-center gap-2 rounded-2xl border border-dashed border-ink-200 px-6 py-10 text-center dark:border-ink-800">
      <div className="text-ink-400">{icon ?? <Inbox className="h-6 w-6" aria-hidden />}</div>
      <p className="text-sm font-semibold text-ink-800 dark:text-ink-100">{title}</p>
      {hint ? <p className="max-w-md text-sm text-ink-500 dark:text-ink-400">{hint}</p> : null}
      {action ? <div className="mt-2">{action}</div> : null}
    </div>
  );
}

export function ErrorBox({ error, onRetry }: { readonly error: unknown; readonly onRetry?: () => void }): JSX.Element {
  return (
    <div role="alert" className="flex items-start gap-3 rounded-2xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800 dark:border-rose-900/60 dark:bg-rose-950/30 dark:text-rose-200">
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
      <div className="min-w-0 flex-1">
        <p className="font-semibold">Something went wrong</p>
        <p className="mt-0.5 break-words">{errorMessage(error)}</p>
      </div>
      {onRetry ? (
        <button type="button" className="btn-ghost !px-3 !py-1 text-xs" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}

const STATUS_VARIANT: Record<string, "emerald" | "amber" | "rose" | "brand" | "default" | "violet" | "cyan"> = {
  succeeded: "emerald",
  success: "emerald",
  completed: "emerald",
  ready: "emerald",
  signoff: "emerald",
  pass: "emerald",
  needs_review: "amber",
  awaiting_input: "amber",
  replan: "amber",
  degraded: "amber",
  paused: "amber",
  processing: "cyan",
  pending: "default",
  queued: "default",
  planning: "violet",
  running: "brand",
  active: "brand",
  failed: "rose",
  reject: "rose",
  fail: "rose",
  cancelled: "default",
  archived: "default",
  disabled: "default",
};

const STATUS_LABEL: Record<string, string> = {
  needs_review: "Needs review",
  awaiting_input: "Needs input",
  signoff: "Signed off",
  disabled: "Not configured",
};

export function StatusPill({ status, className }: { readonly status: string | null | undefined; readonly className?: string }): JSX.Element {
  const key = (status ?? "unknown").toLowerCase();
  const live = key === "running" || key === "planning" || key === "queued";
  return (
    <Badge variant={STATUS_VARIANT[key] ?? "default"} className={className}>
      {live ? <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" aria-hidden /> : null}
      {STATUS_LABEL[key] ?? key.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase())}
    </Badge>
  );
}

export function Stat({ label, value, hint, icon }: {
  readonly label: string;
  readonly value: ReactNode;
  readonly hint?: ReactNode;
  readonly icon?: ReactNode;
}): JSX.Element {
  return (
    <div className="card p-4">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-medium text-ink-500 dark:text-ink-400">{label}</p>
        {icon ? <span className="text-ink-400">{icon}</span> : null}
      </div>
      <p className="mt-2 text-2xl font-semibold tabular-nums text-ink-900 dark:text-ink-50">{value}</p>
      {hint ? <p className="mt-1 text-xs text-ink-500 dark:text-ink-400">{hint}</p> : null}
    </div>
  );
}

const FIELD =
  "w-full rounded-xl border border-ink-200 bg-white px-3 py-2 text-sm placeholder:text-ink-400 focus:border-brand-400 focus:outline-none focus:ring-2 focus:ring-brand-500/50 disabled:opacity-60 dark:border-ink-800 dark:bg-ink-900/50";

export const TextInput = forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(function TextInput({ className, ...rest }, ref) {
  return <input ref={ref} {...rest} className={cn(FIELD, className)} />;
});

export const TextArea = forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(function TextArea({ className, ...rest }, ref) {
  return <textarea ref={ref} {...rest} className={cn(FIELD, className)} />;
});

export const Select = forwardRef<HTMLSelectElement, React.SelectHTMLAttributes<HTMLSelectElement>>(function Select({ className, ...rest }, ref) {
  return <select ref={ref} {...rest} className={cn(FIELD, "pr-8", className)} />;
});
