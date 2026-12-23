/** Plain-language labels for audit log entries. */
import type { AuditEntry } from "@/lib/api/types";

/** "Dashboard session" or "API key nsk_abcd…" from the stored actor. */
export function actorLabel(actor: string): string {
  if (actor.startsWith("api_key:")) return `API key ${actor.slice("api_key:".length)}…`;
  return actor === "session" ? "Dashboard session" : actor;
}

/** A readable name for what happened: a kernel call, or a key or permission event. */
export function actionLabel(entry: Pick<AuditEntry, "kind" | "action">): string {
  if (entry.kind === "syscall") return entry.action.replace(/_/g, " ");
  if (entry.kind === "key.created") return "API key created";
  if (entry.kind === "key.revoked") return "API key revoked";
  if (entry.kind === "scope.denied") return `refused: ${entry.action}`;
  return `${entry.kind}: ${entry.action}`;
}
