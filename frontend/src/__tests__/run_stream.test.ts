import { describe, expect, it } from "vitest";

import type { Message, RunEvent } from "@/lib/api/types";
import { groupTurns } from "@/lib/chat";
import { formatBytes, timeAgo } from "@/lib/format";
import { parseSseChunk, reduceEvents } from "@/lib/hooks/useRunStream";

const plan = {
  id: "p1",
  goal: "g",
  reasoning: "r",
  steps: [
    { id: "s1", index: 0, description: "research it", assigned_agent: "research", dependencies: [], status: 0, confidence: 0.7 },
    { id: "s2", index: 1, description: "code it", assigned_agent: "coding", dependencies: ["s1"], status: 0, confidence: 0.7 },
  ],
};

describe("parseSseChunk", () => {
  it("splits complete frames and keeps the partial remainder", () => {
    const text = 'event: queued\ndata: {"type":"queued"}\n\n: keep-alive\n\nevent: planning\ndata: {"type":"plan';
    const { events, rest } = parseSseChunk(text);
    expect(events.map((e) => e.type)).toEqual(["queued"]);
    expect(rest).toBe('event: planning\ndata: {"type":"plan');
  });

  it("ignores malformed frames", () => {
    expect(parseSseChunk("data: not-json\n\n").events).toEqual([]);
  });
});

describe("reduceEvents", () => {
  it("tracks plan, step progress and the final outcome", () => {
    const events: RunEvent[] = [
      { type: "queued" },
      { type: "planning" },
      { type: "run_started", plan },
      { type: "step_started", step_id: "s1", index: 0, agent_type: "research", description: "research it" },
    ];
    let state = reduceEvents(events);
    expect(state.status).toBe("running");
    expect(state.steps.map((s) => s.state)).toEqual(["running", "pending"]);

    events.push({
      type: "step_finished",
      step: { step_id: "s1", index: 0, agent_type: "research", description: "research it", status: "SUCCESS", duration_ms: 5, tokens_in: 1, tokens_out: 2, result_preview: "ok", report_type: "ResearchReport", report: null, error: null },
    });
    events.push({ type: "run_finished", outcome: { run_id: "r", status: "needs_review", goal: "g", steps: [], final_answer: "done", verdict: { decision: "replan" } } });
    events.push({ type: "status", status: "needs_review" });
    state = reduceEvents(events);
    expect(state.steps[0]?.state).toBe("done");
    expect(state.steps[0]?.result?.status).toBe("SUCCESS");
    expect(state.outcome?.final_answer).toBe("done");
    expect(state.status).toBe("needs_review");
  });

  it("surfaces failures", () => {
    const state = reduceEvents([{ type: "run_failed", error: "boom" }, { type: "status", status: "failed" }]);
    expect(state.status).toBe("failed");
    expect(state.error).toBe("boom");
  });
});

describe("groupTurns", () => {
  const msg = (id: string, role: Message["role"], content: string): Message => ({
    id,
    conversation_id: "c",
    role,
    content,
    name: role === "tool" ? "research" : null,
    prompt_tokens: 0,
    completion_tokens: 0,
    latency_ms: null,
    created_at: "2026-01-15T12:00:00Z",
  });

  it("groups user → steps → answer", () => {
    const turns = groupTurns([msg("1", "user", "q1"), msg("2", "tool", "s"), msg("3", "assistant", "a1"), msg("4", "user", "q2")]);
    expect(turns).toHaveLength(2);
    expect(turns[0]?.steps).toHaveLength(1);
    expect(turns[0]?.answer?.content).toBe("a1");
    expect(turns[1]?.user?.content).toBe("q2");
    expect(turns[1]?.answer).toBeNull();
  });
});

describe("formatters", () => {
  it("formats bytes and relative time", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2.0 KB");
    const now = Date.parse("2026-01-15T12:00:00Z");
    expect(timeAgo("2026-01-15T11:59:50Z", now)).toBe("just now");
    expect(timeAgo("2026-01-15T11:50:00Z", now)).toBe("10 min ago");
    expect(timeAgo("2026-01-15T09:00:00", now)).toBe("3 h ago");
    expect(timeAgo(null, now)).toBe("—");
  });
});
