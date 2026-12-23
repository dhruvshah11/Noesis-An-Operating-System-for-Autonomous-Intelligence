"use client";

/**
 * The twelve agents of a run, drawn as a hub and ring that lights up as they
 * work, next to a feed of what each one did.
 *
 * The graph is decoration for sighted users; the feed says the same thing in
 * words (it is an ordered list with every stage's agent, title and result),
 * so nothing is available only as colour or motion.
 */
import {
  BadgeCheck,
  BrainCircuit,
  Check,
  Code2,
  FileSearch,
  Gauge,
  ListTree,
  Loader2,
  Minus,
  Network,
  Radar,
  Scale,
  ScanSearch,
  Telescope,
  Wrench,
  X,
} from "lucide-react";
import type { ComponentType, CSSProperties, SVGProps } from "react";

import type { OrchestrationStage } from "@/lib/api/types";
import { cn, formatDurationMs } from "@/lib/format";

type Icon = ComponentType<SVGProps<SVGSVGElement>>;
type Phase = OrchestrationStage["phase"];
export type AgentState = "idle" | "running" | "done" | "skipped" | "failed";

interface AgentInfo {
  readonly id: string;
  readonly label: string;
  readonly role: string;
  readonly phase: Phase;
  readonly Icon: Icon;
}

/** Ring order follows a run: gather context, plan, work, review, close. */
export const RING: readonly AgentInfo[] = [
  { id: "memory", label: "Memory", role: "Recalls what is known and remembers the run", phase: "context", Icon: BrainCircuit },
  { id: "rag", label: "RAG", role: "Finds passages in your documents", phase: "context", Icon: FileSearch },
  { id: "planner", label: "Planner", role: "Breaks the goal into steps", phase: "plan", Icon: ListTree },
  { id: "research", label: "Research", role: "Works out the approach", phase: "work", Icon: Telescope },
  { id: "coding", label: "Coding", role: "Writes files and runs their tests", phase: "work", Icon: Code2 },
  { id: "tool", label: "Tool", role: "Uses workspace tools", phase: "work", Icon: Wrench },
  { id: "reflection", label: "Reflection", role: "Reviews the results for gaps", phase: "review", Icon: ScanSearch },
  { id: "judge", label: "Judge", role: "Checks the answer against the evidence", phase: "review", Icon: Scale },
  { id: "critic", label: "Critic", role: "Scores the answer", phase: "review", Icon: Gauge },
  { id: "executor", label: "Executor", role: "Writes the answer and signs off", phase: "close", Icon: BadgeCheck },
  { id: "supervisor", label: "Supervisor", role: "Reports on the whole run", phase: "close", Icon: Radar },
];
export const HUB: AgentInfo = { id: "orchestrator", label: "Orchestrator", role: "Dispatches the plan to the specialists", phase: "plan", Icon: Network };
const ALL_AGENTS: readonly AgentInfo[] = [HUB, ...RING];

export const PHASES: readonly { readonly id: Phase; readonly label: string }[] = [
  { id: "context", label: "Context" },
  { id: "plan", label: "Plan" },
  { id: "work", label: "Work" },
  { id: "review", label: "Review" },
  { id: "close", label: "Close" },
];

/**
 * Static class names per phase (Tailwind cannot see computed ones).
 *
 * Contrast was measured, not estimated: white on every ``solid`` fill is at
 * least 4.5:1, each ``text`` colour is at least 4.5:1 on its ``soft`` fill and
 * on the card in both themes, and ``rgb`` (edges, packets, pulses) is at least
 * 3:1 on the light background.
 */
const TONE: Record<Phase, { rgb: string; solid: string; soft: string; text: string; border: string; dot: string }> = {
  context: { rgb: "3 105 161", solid: "bg-sky-700 text-white border-sky-700", soft: "bg-sky-50 dark:bg-sky-950/40", text: "text-sky-700 dark:text-sky-300", border: "border-sky-500 dark:border-sky-500", dot: "bg-sky-700 dark:bg-sky-400" },
  plan: { rgb: "124 58 237", solid: "bg-violet-600 text-white border-violet-600", soft: "bg-violet-50 dark:bg-violet-950/40", text: "text-violet-700 dark:text-violet-300", border: "border-violet-500 dark:border-violet-500", dot: "bg-violet-600 dark:bg-violet-400" },
  work: { rgb: "31 67 245", solid: "bg-brand-600 text-white border-brand-600", soft: "bg-brand-50 dark:bg-brand-950/40", text: "text-brand-700 dark:text-brand-300", border: "border-brand-500 dark:border-brand-500", dot: "bg-brand-600 dark:bg-brand-400" },
  review: { rgb: "180 83 9", solid: "bg-amber-700 text-white border-amber-700", soft: "bg-amber-50 dark:bg-amber-950/40", text: "text-amber-800 dark:text-amber-300", border: "border-amber-600 dark:border-amber-500", dot: "bg-amber-700 dark:bg-amber-400" },
  close: { rgb: "4 120 87", solid: "bg-emerald-700 text-white border-emerald-700", soft: "bg-emerald-50 dark:bg-emerald-950/40", text: "text-emerald-700 dark:text-emerald-300", border: "border-emerald-600 dark:border-emerald-500", dot: "bg-emerald-700 dark:bg-emerald-400" },
};

const STATE_WORD: Record<AgentState, string> = { idle: "waiting", running: "working", done: "done", skipped: "nothing to do", failed: "failed" };

/** Where each ring agent sits, in percent of the graph box. */
export function ringPosition(index: number, total: number = RING.length): { x: number; y: number } {
  const angle = (-90 - 360 / total / 2 + (360 / total) * index) * (Math.PI / 180);
  return { x: 50 + 41 * Math.cos(angle), y: 50 + 39 * Math.sin(angle) };
}

/** What an agent is doing, from all of its stages. */
export function agentStates(stages: readonly OrchestrationStage[]): Record<string, AgentState> {
  const out: Record<string, AgentState> = {};
  const rank: Record<AgentState, number> = { idle: 0, skipped: 1, done: 2, failed: 3, running: 4 };
  for (const stage of stages) {
    const prev = out[stage.agent] ?? "idle";
    if (rank[stage.status] > rank[prev]) out[stage.agent] = stage.status;
  }
  return out;
}

export function currentPhase(stages: readonly OrchestrationStage[]): Phase | null {
  const running = stages.find((s) => s.status === "running");
  return (running ?? stages[stages.length - 1])?.phase ?? null;
}

function nodeClass(state: AgentState, phase: Phase): string {
  const tone = TONE[phase];
  switch (state) {
    case "running":
      return cn(tone.solid, "orch-node-active scale-110 shadow-lg");
    case "done":
      return cn(tone.soft, tone.text, tone.border);
    case "failed":
      return "border-rose-400 bg-rose-50 text-rose-700 dark:border-rose-600 dark:bg-rose-950/40 dark:text-rose-300";
    case "skipped":
      return "border-dashed border-ink-400 bg-white text-ink-500 dark:border-ink-600 dark:bg-ink-900 dark:text-ink-400";
    default:
      return "border-ink-300 bg-white text-ink-500 dark:border-ink-700 dark:bg-ink-900 dark:text-ink-400";
  }
}

function StateBadge({ state }: { readonly state: AgentState }): JSX.Element | null {
  if (state === "done") return <span className="absolute -right-1 -top-1 grid h-4 w-4 place-items-center rounded-full bg-emerald-600 text-white ring-2 ring-white dark:ring-ink-950"><Check className="h-2.5 w-2.5" aria-hidden /></span>;
  if (state === "failed") return <span className="absolute -right-1 -top-1 grid h-4 w-4 place-items-center rounded-full bg-rose-600 text-white ring-2 ring-white dark:ring-ink-950"><X className="h-2.5 w-2.5" aria-hidden /></span>;
  return null;
}

export function OrchestrationGraph({ stages, live, compact = false }: { readonly stages: readonly OrchestrationStage[]; readonly live: boolean; readonly compact?: boolean }): JSX.Element {
  const states = agentStates(stages);
  const anyRunning = live && stages.some((s) => s.status === "running");
  const working = RING.filter((a) => states[a.id] === "running").map((a) => a.label);
  const used = ALL_AGENTS.filter((a) => (states[a.id] ?? "idle") !== "idle").length;
  const hubState: AgentState = states[HUB.id] ?? "idle";
  const size = compact ? "h-9 w-9" : "h-11 w-11 sm:h-12 sm:w-12";
  const label = `Agent graph: ${used} of ${ALL_AGENTS.length} agents have taken part${working.length ? `; working now: ${working.join(", ")}` : ""}.`;

  return (
    <div role="img" aria-label={label} className={cn("relative mx-auto w-full select-none", compact ? "aspect-[10/9] max-w-sm" : "aspect-[5/4] max-w-xl")}>
      <svg className="absolute inset-0 h-full w-full" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden>
        {RING.map((agent, i) => {
          const { x, y } = ringPosition(i);
          const state = states[agent.id] ?? "idle";
          const active = state === "running";
          return (
            <line
              key={agent.id}
              x1={50}
              y1={50}
              x2={x}
              y2={y}
              vectorEffect="non-scaling-stroke"
              strokeWidth={active ? 2 : 1.25}
              strokeLinecap="round"
              stroke="currentColor"
              className={cn(
                // currentColor so the edge follows the theme: the phase colour is dark on light and light on dark.
                state === "idle" || state === "skipped" ? "text-ink-300 dark:text-ink-700" : TONE[agent.phase].text,
                active ? "orch-edge-active" : state === "idle" || state === "skipped" ? "" : "opacity-60",
              )}
              strokeDasharray={state === "skipped" ? "3 5" : undefined}
            />
          );
        })}
      </svg>

      {RING.map((agent, i) => {
        const { x, y } = ringPosition(i);
        const state = states[agent.id] ?? "idle";
        const style = { "--orch-x": `${x}%`, "--orch-y": `${y}%`, "--orch-rgb": TONE[agent.phase].rgb } as CSSProperties;
        return (
          <div key={agent.id} style={style}>
            {state === "running" ? <span className={cn("orch-packet absolute z-10 h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full", TONE[agent.phase].dot)} aria-hidden /> : null}
            <div className="absolute z-20 flex -translate-x-1/2 -translate-y-1/2 flex-col items-center" style={{ left: `${x}%`, top: `${y}%` }} data-agent={agent.id} data-state={state} title={`${agent.label}: ${agent.role} (${STATE_WORD[state]})`}>
              <span className={cn("relative grid place-items-center rounded-full border-2 transition-all duration-300", size, nodeClass(state, agent.phase))}>
                <agent.Icon className={compact ? "h-4 w-4" : "h-5 w-5"} aria-hidden />
                <StateBadge state={state} />
              </span>
              <span
                className={cn(
                  "mt-1 whitespace-nowrap rounded bg-white/85 px-1 py-0.5 font-medium leading-none dark:bg-ink-950/75",
                  compact ? "text-[10px]" : "text-[11px] sm:text-xs",
                  state === "idle" ? "text-ink-500 dark:text-ink-400" : "text-ink-700 dark:text-ink-200",
                )}
              >
                {agent.label}
              </span>
            </div>
          </div>
        );
      })}

      <div className="absolute left-1/2 top-1/2 z-20 flex -translate-x-1/2 -translate-y-1/2 flex-col items-center" data-agent={HUB.id} data-state={hubState} title={`${HUB.label}: ${HUB.role} (${STATE_WORD[hubState]})`}>
        <span className="relative grid place-items-center">
          {anyRunning ? <span className={cn("orch-halo absolute rounded-full border-2 border-dashed border-brand-400/70 dark:border-brand-500/60", compact ? "h-[4.25rem] w-[4.25rem]" : "h-24 w-24")} aria-hidden /> : null}
          <span
            className={cn(
              "relative grid place-items-center rounded-full text-white shadow-lg transition-all duration-300",
              compact ? "h-14 w-14" : "h-[4.5rem] w-[4.5rem] sm:h-20 sm:w-20",
              hubState === "idle" ? "bg-ink-300 dark:bg-ink-700" : "bg-gradient-to-br from-brand-500 via-brand-600 to-[#6E56CF]",
            )}
          >
            <HUB.Icon className={compact ? "h-6 w-6" : "h-8 w-8"} aria-hidden />
          </span>
        </span>
        <span className={cn("mt-1.5 rounded bg-white/85 px-1 py-0.5 font-semibold leading-none text-ink-800 dark:bg-ink-950/75 dark:text-ink-100", compact ? "text-[10px]" : "text-xs")}>
          {HUB.label}
        </span>
      </div>
    </div>
  );
}

function PhaseStrip({ stages, live }: { readonly stages: readonly OrchestrationStage[]; readonly live: boolean }): JSX.Element {
  const now = currentPhase(stages);
  const nowIndex = now ? PHASES.findIndex((p) => p.id === now) : -1;
  return (
    <ol className="flex flex-wrap items-center gap-1 text-[11px] font-semibold" aria-label="Phases of the run">
      {PHASES.map((p, i) => {
        const reached = i < nowIndex || (i === nowIndex && !live);
        const current = i === nowIndex && live;
        return (
          <li key={p.id} className="flex items-center gap-1" aria-current={current ? "step" : undefined}>
            <span
              className={cn(
                "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 transition-colors",
                current ? cn(TONE[p.id].solid) : reached ? cn(TONE[p.id].soft, TONE[p.id].text, "border-transparent") : "border-ink-300 text-ink-500 dark:border-ink-700 dark:text-ink-400",
              )}
            >
              {reached ? <Check className="h-3 w-3" aria-hidden /> : current ? <Loader2 className="h-3 w-3 animate-spin motion-reduce:animate-none" aria-hidden /> : null}
              {p.label}
            </span>
            {i < PHASES.length - 1 ? <span className="h-px w-3 bg-ink-200 dark:bg-ink-800" aria-hidden /> : null}
          </li>
        );
      })}
    </ol>
  );
}

function StageIcon({ status }: { readonly status: OrchestrationStage["status"] }): JSX.Element {
  if (status === "running") return <Loader2 className="h-3.5 w-3.5 animate-spin text-brand-500 motion-reduce:animate-none" aria-label="working" />;
  if (status === "done") return <Check className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" aria-label="done" />;
  if (status === "failed") return <X className="h-3.5 w-3.5 text-rose-600 dark:text-rose-400" aria-label="failed" />;
  return <Minus className="h-3.5 w-3.5 text-ink-500 dark:text-ink-400" aria-label="nothing to do" />;
}

export function OrchestrationFeed({ stages, className }: { readonly stages: readonly OrchestrationStage[]; readonly className?: string }): JSX.Element {
  return (
    <ol className={cn("space-y-1.5", className)} aria-label="What each agent did">
      {stages.map((stage) => {
        const info = ALL_AGENTS.find((a) => a.id === stage.agent);
        const tone = TONE[stage.phase];
        return (
          <li key={stage.id} className={cn("flex gap-2.5 rounded-xl border border-transparent px-2.5 py-2", stage.status === "running" ? cn(tone.soft, "border-ink-200/60 dark:border-ink-800") : "")}>
            <span className={cn("mt-0.5 grid h-6 w-6 shrink-0 place-items-center rounded-full", tone.soft, tone.text)} aria-hidden>
              {info ? <info.Icon className="h-3.5 w-3.5" /> : null}
            </span>
            <div className="min-w-0 flex-1">
              <p className="flex items-center gap-2 text-sm">
                <span className={cn("shrink-0 font-semibold", tone.text)}>{info?.label ?? stage.agent}</span>
                <span className="min-w-0 truncate text-ink-700 dark:text-ink-200" title={stage.title}>{stage.title}</span>
                <span className="ml-auto flex shrink-0 items-center gap-1.5 text-[11px] tabular-nums text-ink-500 dark:text-ink-400">
                  {stage.status !== "running" && stage.duration_ms >= 1 ? formatDurationMs(stage.duration_ms) : null}
                  <StageIcon status={stage.status} />
                </span>
              </p>
              {stage.summary ? <p className={cn("mt-0.5 line-clamp-2 text-xs", stage.status === "failed" ? "text-rose-600 dark:text-rose-300" : "text-ink-500 dark:text-ink-400")}>{stage.summary}</p> : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

export function OrchestrationPanel({
  stages,
  live,
  compact = false,
  stacked = false,
  waitingText = "Waiting for the run to start…",
}: {
  readonly stages: readonly OrchestrationStage[];
  readonly live: boolean;
  /** Graph only, for a narrow side card. */
  readonly compact?: boolean;
  /** Graph above the activity list instead of beside it, for a narrow column. */
  readonly stacked?: boolean;
  readonly waitingText?: string;
}): JSX.Element {
  const states = agentStates(stages);
  const used = ALL_AGENTS.filter((a) => (states[a.id] ?? "idle") !== "idle").length;
  const running = stages.filter((s) => s.status === "running");
  const headline = !stages.length
    ? waitingText
    : live && running.length
      ? `${ALL_AGENTS.find((a) => a.id === running[0]?.agent)?.label ?? running[0]?.agent}: ${running[0]?.title}`
      : live
        ? "Handing over to the next agent…"
        : `${used} of ${ALL_AGENTS.length} agents took part`;

  if (compact) {
    return (
      <div className="space-y-3">
        <OrchestrationGraph stages={stages} live={live} compact />
        <p className="text-center text-xs text-ink-600 dark:text-ink-300" aria-live="polite">{headline}</p>
      </div>
    );
  }
  return (
    <section className="card overflow-hidden" aria-label="Agent orchestration">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-ink-200 px-5 py-3.5 dark:border-ink-800">
        <div className="min-w-0">
          <h2 className="text-sm font-semibold text-ink-900 dark:text-ink-100">Agent orchestration</h2>
          <p className="truncate text-xs text-ink-500 dark:text-ink-400" aria-live="polite">{headline}</p>
        </div>
        <PhaseStrip stages={stages} live={live} />
      </div>
      <div className={cn("grid", stacked ? "" : "lg:grid-cols-[minmax(0,1.05fr)_minmax(0,1fr)]")}>
        <div className="flex items-center bg-gradient-to-br from-ink-50 via-white to-brand-50/60 p-4 dark:from-ink-950/40 dark:via-transparent dark:to-brand-950/30 sm:p-6">
          <OrchestrationGraph stages={stages} live={live} />
        </div>
        <div
          className={cn(
            "overflow-y-auto border-ink-200 p-3 dark:border-ink-800",
            stacked ? "max-h-64 border-t" : "max-h-[30rem] border-t lg:border-l lg:border-t-0",
          )}
          tabIndex={0}
          aria-label="Activity, scrollable"
        >
          {stages.length ? <OrchestrationFeed stages={stages} /> : <p className="p-3 text-sm text-ink-500">{waitingText}</p>}
        </div>
      </div>
    </section>
  );
}
