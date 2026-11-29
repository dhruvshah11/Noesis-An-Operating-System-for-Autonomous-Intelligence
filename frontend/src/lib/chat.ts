import type { Message } from "@/lib/api/types";

export interface Turn {
  readonly user: Message | null;
  readonly steps: Message[];
  readonly answer: Message | null;
}

/** Group the flat message list into user → agent steps → assistant answer turns. */
export function groupTurns(messages: readonly Message[]): Turn[] {
  const turns: Turn[] = [];
  let current: { user: Message | null; steps: Message[]; answer: Message | null } | null = null;
  for (const m of messages) {
    if (m.role === "user") {
      if (current) turns.push(current);
      current = { user: m, steps: [], answer: null };
    } else {
      current ??= { user: null, steps: [], answer: null };
      if (m.role === "assistant") {
        current.answer = m;
        turns.push(current);
        current = null;
      } else {
        current.steps.push(m);
      }
    }
  }
  if (current) turns.push(current);
  return turns;
}
