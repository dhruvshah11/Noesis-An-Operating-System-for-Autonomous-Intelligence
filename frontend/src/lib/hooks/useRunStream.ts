"use client";

/**
 * Follow a run's Server-Sent Events stream.
 *
 * EventSource cannot send an Authorization header, so this reads the stream
 * with fetch() and parses the SSE frames itself.  The backend replays past
 * events first, so (re)connecting mid-run reconstructs the full state.
 */
import { useEffect, useMemo, useRef, useState } from "react";

import { apiUrl, getAccessToken } from "@/lib/api/http";
import type { ExecutionPlan, OrchestrationStage, RunEvent, RunOutcome, RunStatus, StepResult } from "@/lib/api/types";

export interface LiveStep {
  readonly step_id: string;
  readonly index: number;
  readonly agent_type: string;
  readonly description: string;
  readonly state: "pending" | "running" | "done";
  readonly result?: StepResult;
}

export interface RunStreamState {
  readonly status: RunStatus | "connecting";
  readonly plan: ExecutionPlan | null;
  readonly steps: LiveStep[];
  /** Every agent stage announced so far, in order. */
  readonly stages: OrchestrationStage[];
  readonly outcome: RunOutcome | null;
  readonly error: string | null;
  readonly events: RunEvent[];
  readonly connected: boolean;
}

const TERMINAL = new Set(["succeeded", "needs_review", "failed", "cancelled"]);

export function parseSseChunk(buffer: string): { events: RunEvent[]; rest: string } {
  const events: RunEvent[] = [];
  const frames = buffer.split("\n\n");
  const rest = frames.pop() ?? "";
  for (const frame of frames) {
    const dataLines = frame
      .split("\n")
      .filter((l) => l.startsWith("data: "))
      .map((l) => l.slice(6));
    if (!dataLines.length) continue;
    try {
      const ev = JSON.parse(dataLines.join("\n")) as RunEvent;
      if (typeof ev.type === "string") events.push(ev);
    } catch {
      /* keep-alive or malformed frame */
    }
  }
  return { events, rest };
}

export function reduceEvents(events: readonly RunEvent[]): Omit<RunStreamState, "connected"> {
  let status: RunStreamState["status"] = "connecting";
  let plan: ExecutionPlan | null = null;
  let outcome: RunOutcome | null = null;
  let error: string | null = null;
  const steps = new Map<string, LiveStep>();
  const stages = new Map<string, OrchestrationStage>();
  for (const ev of events) {
    switch (ev.type) {
      case "agent_started":
      case "agent_finished":
        if (ev.stage) stages.set(ev.stage.id, ev.stage);
        break;
      case "queued":
        status = "queued";
        break;
      case "planning":
        status = "planning";
        break;
      case "run_started":
        status = "running";
        plan = ev.plan ?? null;
        for (const s of plan?.steps ?? []) {
          steps.set(s.id, { step_id: s.id, index: s.index, agent_type: s.assigned_agent, description: s.description, state: "pending" });
        }
        break;
      case "step_started":
        if (ev.step_id) {
          const prev = steps.get(ev.step_id);
          steps.set(ev.step_id, {
            step_id: ev.step_id,
            index: ev.index ?? prev?.index ?? 0,
            agent_type: ev.agent_type ?? prev?.agent_type ?? "",
            description: ev.description ?? prev?.description ?? "",
            state: "running",
          });
        }
        break;
      case "step_finished":
        if (ev.step) {
          steps.set(ev.step.step_id, {
            step_id: ev.step.step_id,
            index: ev.step.index,
            agent_type: ev.step.agent_type,
            description: ev.step.description,
            state: "done",
            result: ev.step,
          });
        }
        break;
      case "run_finished":
        outcome = ev.outcome ?? null;
        status = outcome?.status ?? "succeeded";
        break;
      case "run_failed":
        status = "failed";
        error = ev.error ?? "run failed";
        break;
      case "run_cancelled":
        status = "cancelled";
        break;
      case "status":
        if (ev.status) status = ev.status;
        break;
      default:
        break;
    }
  }
  // A finished run carries the authoritative list; until then use what was announced.
  const finalStages = outcome?.orchestration;
  return {
    status,
    plan,
    outcome,
    error,
    steps: [...steps.values()].sort((a, b) => a.index - b.index),
    stages: finalStages?.length ? [...finalStages] : [...stages.values()],
    events: [...events],
  };
}

export function useRunStream(runId: string | null | undefined): RunStreamState {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [streamError, setStreamError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setEvents([]);
    setStreamError(null);
    if (!runId) return undefined;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const flags = { cancelled: false };
    // A function (not a local read) so TS does not narrow across the awaits below.
    const isCancelled = (): boolean => flags.cancelled;

    async function connect(attempt: number): Promise<void> {
      try {
        const headers: Record<string, string> = { Accept: "text/event-stream" };
        const token = getAccessToken();
        if (token) headers.Authorization = `Bearer ${token}`;
        const res = await fetch(apiUrl(`/v1/runs/${runId}/events`), { headers, signal: ctrl.signal });
        if (!res.ok || !res.body) throw new Error(`stream HTTP ${res.status}`);
        setConnected(true);
        setEvents([]); // the server replays history on every connection
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let finished = false;
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const parsed = parseSseChunk(buffer);
          buffer = parsed.rest;
          if (parsed.events.length) {
            setEvents((prev) => [...prev, ...parsed.events]);
            if (parsed.events.some((e) => e.type === "status" && e.status && TERMINAL.has(e.status))) finished = true;
          }
        }
        setConnected(false);
        if (!finished && !isCancelled() && attempt < 5) {
          await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
          if (!isCancelled()) await connect(attempt + 1);
        }
      } catch (err) {
        setConnected(false);
        if (isCancelled() || ctrl.signal.aborted) return;
        if (attempt < 5) {
          await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
          if (!isCancelled()) await connect(attempt + 1);
        } else {
          setStreamError(err instanceof Error ? err.message : String(err));
        }
      }
    }
    void connect(0);
    return () => {
      flags.cancelled = true;
      ctrl.abort();
    };
  }, [runId]);

  return useMemo(() => {
    const reduced = reduceEvents(events);
    return { ...reduced, error: reduced.error ?? streamError, connected };
  }, [events, connected, streamError]);
}
