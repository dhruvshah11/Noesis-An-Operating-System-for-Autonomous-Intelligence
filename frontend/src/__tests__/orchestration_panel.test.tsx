import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { agentStates, currentPhase, OrchestrationPanel, RING, ringPosition } from "@/components/runs/OrchestrationPanel";
import type { OrchestrationStage, RunEvent } from "@/lib/api/types";
import { reduceEvents } from "@/lib/hooks/useRunStream";

const stage = (id: string, agent: string, phase: OrchestrationStage["phase"], over: Partial<OrchestrationStage> = {}): OrchestrationStage => ({
  id,
  agent,
  phase,
  title: `${agent} works`,
  kind: "stage",
  status: "done",
  summary: `${agent} finished`,
  duration_ms: 12,
  ...over,
});

const MID_RUN: OrchestrationStage[] = [
  stage("s1", "memory", "context", { title: "Recall what is already known", summary: "Nothing relevant is remembered yet." }),
  stage("s2", "rag", "context", { status: "skipped", summary: "No uploaded document matches this goal." }),
  stage("s3", "planner", "plan", { summary: "3 step(s): research → coding → reflection." }),
  stage("s4", "orchestrator", "plan"),
  stage("s5", "research", "work", { kind: "step" }),
  stage("s6", "coding", "work", { kind: "step", status: "running", summary: "", title: "Write mathx.py with tests", duration_ms: 0 }),
];

const node = (agent: string): HTMLElement => {
  const el = document.querySelector<HTMLElement>(`[data-agent="${agent}"]`);
  if (!el) throw new Error(`no node for ${agent}`);
  return el;
};

/** Array element that must exist (keeps the tests free of non-null assertions). */
function at<T>(items: readonly T[], index: number): T {
  const item = items[index];
  if (item === undefined) throw new Error(`no element at ${index}`);
  return item;
}

describe("orchestration helpers", () => {
  it("places the eleven ring agents apart from each other and inside the box", () => {
    const points = RING.map((_, i) => ringPosition(i));
    expect(points).toHaveLength(11);
    for (const p of points) {
      expect(p.x).toBeGreaterThan(5);
      expect(p.x).toBeLessThan(95);
      expect(p.y).toBeGreaterThan(5);
      expect(p.y).toBeLessThan(95);
    }
    const closest = Math.min(...points.flatMap((a, i) => points.slice(i + 1).map((b) => Math.hypot(a.x - b.x, a.y - b.y))));
    expect(closest).toBeGreaterThan(15);
  });

  it("derives each agent's state from all of its stages", () => {
    const states = agentStates([...MID_RUN, stage("s7", "memory", "close", { status: "failed" })]);
    expect(states).toMatchObject({ memory: "failed", rag: "skipped", planner: "done", coding: "running" });
    expect(states.judge).toBeUndefined();
    expect(currentPhase(MID_RUN)).toBe("work");
    expect(currentPhase([])).toBeNull();
  });

  it("builds the stage list from live events and prefers the final outcome", () => {
    const events: RunEvent[] = [
      { type: "planning" },
      { type: "agent_started", stage: { ...at(MID_RUN, 0), status: "running", summary: "" } },
      { type: "agent_finished", stage: at(MID_RUN, 0) },
      { type: "agent_started", stage: { ...at(MID_RUN, 2), status: "running", summary: "" } },
    ];
    const live = reduceEvents(events);
    expect(live.stages.map((s) => [s.id, s.status])).toEqual([["s1", "done"], ["s3", "running"]]);
    const finished = reduceEvents([
      ...events,
      { type: "run_finished", outcome: { run_id: "r", status: "succeeded", goal: "g", steps: [], final_answer: "a", verdict: { decision: "signoff" }, orchestration: MID_RUN } as never },
    ]);
    expect(finished.stages).toHaveLength(MID_RUN.length);
  });
});

describe("<OrchestrationPanel />", () => {
  it("draws all twelve agents and shows who is working", () => {
    render(<OrchestrationPanel stages={MID_RUN} live />);
    expect(document.querySelectorAll("[data-agent]")).toHaveLength(12);
    expect(node("coding").dataset.state).toBe("running");
    expect(node("planner").dataset.state).toBe("done");
    expect(node("rag").dataset.state).toBe("skipped");
    expect(node("judge").dataset.state).toBe("idle");
    expect(node("orchestrator").dataset.state).toBe("done");
    expect(screen.getByRole("img").getAttribute("aria-label")).toBe("Agent graph: 6 of 12 agents have taken part; working now: Coding.");
    expect(screen.getByText("Coding: Write mathx.py with tests")).toBeTruthy();
    expect(document.querySelectorAll(".orch-packet")).toHaveLength(1);
    expect(document.querySelectorAll(".orch-edge-active")).toHaveLength(1);
  });

  it("says the same thing in words in the activity list", () => {
    render(<OrchestrationPanel stages={MID_RUN} live />);
    const feed = screen.getByRole("list", { name: "What each agent did" });
    const items = within(feed).getAllByRole("listitem");
    expect(items).toHaveLength(MID_RUN.length);
    expect(within(at(items, 0)).getByText("Memory")).toBeTruthy();
    expect(within(at(items, 0)).getByText("Nothing relevant is remembered yet.")).toBeTruthy();
    expect(within(at(items, 1)).getByLabelText("nothing to do")).toBeTruthy();
    expect(within(at(items, 5)).getByLabelText("working")).toBeTruthy();
    expect(within(at(items, 2)).getByLabelText("done")).toBeTruthy();
  });

  it("marks the current phase and the ones already passed", () => {
    render(<OrchestrationPanel stages={MID_RUN} live />);
    const phases = within(screen.getByRole("list", { name: "Phases of the run" })).getAllByRole("listitem");
    expect(phases.map((p) => p.textContent)).toEqual(["Context", "Plan", "Work", "Review", "Close"]);
    expect(phases.map((p) => p.getAttribute("aria-current"))).toEqual([null, null, "step", null, null]);
  });

  it("summarises a finished run without animation", () => {
    const done = MID_RUN.map((s) => ({ ...s, status: s.status === "running" ? ("done" as const) : s.status }));
    render(<OrchestrationPanel stages={done} live={false} />);
    expect(screen.getByText("6 of 12 agents took part")).toBeTruthy();
    expect(document.querySelectorAll(".orch-packet, .orch-edge-active, .orch-halo")).toHaveLength(0);
  });

  it("shows a waiting state before any agent has started, and a compact form", () => {
    const { unmount } = render(<OrchestrationPanel stages={[]} live waitingText="Queued: waiting for the model to be free…" />);
    expect(screen.getAllByText("Queued: waiting for the model to be free…").length).toBeGreaterThan(0);
    expect(node("orchestrator").dataset.state).toBe("idle");
    unmount();
    render(<OrchestrationPanel stages={MID_RUN} live={false} compact />);
    expect(document.querySelectorAll("[data-agent]")).toHaveLength(12);
    expect(screen.queryByRole("list", { name: "What each agent did" })).toBeNull();
  });

  it("flags a failed agent", () => {
    render(<OrchestrationPanel stages={[...MID_RUN.slice(0, 5), stage("s6", "coding", "work", { status: "failed", summary: "tests failed: 1 failed" })]} live={false} />);
    expect(node("coding").dataset.state).toBe("failed");
    expect(screen.getByText("tests failed: 1 failed").className).toContain("text-rose");
  });
});
