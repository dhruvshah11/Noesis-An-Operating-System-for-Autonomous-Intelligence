import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AuditPage from "../../app/audit/page";
import type { AuditEntry } from "@/lib/api/types";
import { actionLabel, actorLabel } from "@/lib/audit";

const entry = (seq: number, over: Partial<AuditEntry> = {}): AuditEntry => ({
  seq,
  ts: "2026-12-22T10:00:00.000000Z",
  user_id: "u1",
  actor: "api_key:nsk_abcd1234",
  kind: "syscall",
  agent_id: "mcp-1a2b3c4d",
  action: "rag_search",
  target: "*",
  outcome: "ok",
  latency_ms: 12.5,
  detail: null,
  trace_id: "t",
  prev_hash: "0".repeat(64),
  hash: "a".repeat(64),
  ...over,
});

const mocks = vi.hoisted(() => ({ listAudit: vi.fn(), verifyAudit: vi.fn(), exportAudit: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: mocks }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));
vi.mock("@/components/layout/DashboardShell", () => ({ DashboardShell: ({ children }: { children: React.ReactNode }) => <main>{children}</main> }));
const auth = vi.hoisted(() => ({ isAdmin: true }));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ phase: "authenticated", user: { email: "a@example.com", is_admin: auth.isAdmin } }) }));

function renderPage(): void {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AuditPage />
    </QueryClientProvider>,
  );
}

describe("Audit log page", () => {
  beforeEach(() => {
    auth.isAdmin = true;
    mocks.listAudit.mockReset().mockResolvedValue({
      entries: [
        entry(3, { kind: "scope.denied", action: "tools/call", target: "remember", outcome: "denied", detail: "needs memory:write", agent_id: null, latency_ms: null }),
        entry(2),
        entry(1, { kind: "key.created", actor: "session", action: "create", target: "nsk_abcd1234 (laptop)", agent_id: null, latency_ms: null }),
      ],
      summary: { total: 3, ok: 2, denied: 1, error: 0 },
      nextBeforeSeq: null,
    });
    mocks.verifyAudit.mockReset();
  });

  it("shows who did what and how it ended", async () => {
    renderPage();
    expect(await screen.findByText("refused: tools/call")).toBeTruthy();
    expect(screen.getAllByText("API key nsk_abcd1234…").length).toBe(2);
    expect(screen.getByText("Dashboard session")).toBeTruthy();
    expect(screen.getByText("rag search")).toBeTruthy();
    expect(screen.getByText("API key created")).toBeTruthy();
    expect(screen.getByText("needs memory:write")).toBeTruthy();
    expect(screen.getAllByText("Denied").length).toBeGreaterThan(0);
    expect(screen.queryByText("Load older entries")).toBeNull();
  });

  it("filters by outcome and, for administrators, across users", async () => {
    renderPage();
    await screen.findByText("rag search");
    expect(mocks.listAudit).toHaveBeenLastCalledWith({ everyone: false, outcome: undefined, limit: 100 });
    fireEvent.change(screen.getByLabelText("Filter by outcome"), { target: { value: "denied" } });
    await waitFor(() => expect(mocks.listAudit).toHaveBeenLastCalledWith({ everyone: false, outcome: "denied", limit: 100 }));
    fireEvent.click(screen.getByLabelText("All users"));
    await waitFor(() => expect(mocks.listAudit).toHaveBeenLastCalledWith({ everyone: true, outcome: "denied", limit: 100 }));
  });

  it("hides the all-users switch from non-administrators", async () => {
    auth.isAdmin = false;
    renderPage();
    await screen.findByText("rag search");
    expect(screen.queryByLabelText("All users")).toBeNull();
  });

  it("reports an intact chain with its head hash", async () => {
    mocks.verifyAudit.mockResolvedValue({ ok: true, entries_checked: 3, first_seq: 1, last_seq: 3, head_hash: "f".repeat(64), broken_at: null, reason: null, verified_at: "x" });
    renderPage();
    await screen.findByText("rag search");
    fireEvent.click(screen.getByRole("button", { name: /verify chain/i }));
    expect(await screen.findByText("Chain intact: 3 entries verified.")).toBeTruthy();
    expect(screen.getByText("f".repeat(64))).toBeTruthy();
  });

  it("reports where a tampered chain breaks", async () => {
    mocks.verifyAudit.mockResolvedValue({
      ok: false, entries_checked: 1, first_seq: 1, last_seq: 1, head_hash: "e".repeat(64), broken_at: 2, reason: "this entry was changed after it was written", verified_at: "x",
    });
    renderPage();
    await screen.findByText("rag search");
    fireEvent.click(screen.getByRole("button", { name: /verify chain/i }));
    expect(await screen.findByText("Chain broken at entry 2.")).toBeTruthy();
    expect(screen.getByText(/this entry was changed after it was written/)).toBeTruthy();
  });

  it("loads older entries on request", async () => {
    mocks.listAudit.mockResolvedValueOnce({ entries: [entry(5), entry(4)], summary: { total: 4, ok: 4, denied: 0, error: 0 }, nextBeforeSeq: 4 });
    mocks.listAudit.mockResolvedValue({ entries: [entry(3, { action: "memory_search" })], summary: { total: 4, ok: 4, denied: 0, error: 0 }, nextBeforeSeq: null });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Load older entries" }));
    expect(await screen.findByText("memory search")).toBeTruthy();
    expect(mocks.listAudit).toHaveBeenCalledWith({ everyone: false, outcome: undefined, limit: 100, beforeSeq: 4 });
  });
});

describe("labels", () => {
  it("name actors and actions in plain words", () => {
    expect(actorLabel("session")).toBe("Dashboard session");
    expect(actorLabel("api_key:nsk_zz")).toBe("API key nsk_zz…");
    expect(actorLabel("system")).toBe("system");
    expect(actionLabel({ kind: "syscall", action: "model_chat" })).toBe("model chat");
    expect(actionLabel({ kind: "key.revoked", action: "revoke" })).toBe("API key revoked");
  });
});
