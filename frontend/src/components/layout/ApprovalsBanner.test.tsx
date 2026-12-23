import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApprovalsBanner, prettyArguments } from "@/components/layout/ApprovalsBanner";
import type { ApprovalRequest } from "@/lib/api/types";

const REQUEST: ApprovalRequest = {
  id: "a1",
  user_id: "u1",
  actor: "api_key:nsk_abcd1234",
  run_id: "11111111-2222-3333-4444-555555555555",
  agent_id: "coding-1a2b3c4d",
  agent_type: "coding",
  syscall: "tool_invoke",
  target: "files",
  operation: "write",
  summary: "The coding agent wants to use the files tool (write).",
  arguments: '{"operation": "write", "path": "mathx.py"}',
  status: "pending",
  created_at: "2026-12-23T10:00:00Z",
  expires_in_s: 300,
};

const mocks = vi.hoisted(() => ({ listApprovals: vi.fn(), decideApproval: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: mocks }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

function renderBanner(): void {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ApprovalsBanner />
    </QueryClientProvider>,
  );
}

describe("<ApprovalsBanner />", () => {
  beforeEach(() => {
    mocks.listApprovals.mockReset().mockResolvedValue({ enabled: true, rules: ["tool_invoke:files:write"], pending: [REQUEST] });
    mocks.decideApproval.mockReset().mockResolvedValue({ ...REQUEST, status: "approved" });
  });

  it("shows what the agent wants to do, who started it and what happens without an answer", async () => {
    renderBanner();
    expect(await screen.findByText("An agent is waiting for your approval")).toBeTruthy();
    expect(screen.getByText("The coding agent wants to use the files tool (write).")).toBeTruthy();
    expect(screen.getByText(/Started by: API key nsk_abcd1234…/)).toBeTruthy();
    expect(screen.getByText(/no answer in 5 min counts as “deny”/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "open the run" }).getAttribute("href")).toBe(`/runs/${REQUEST.run_id}`);
    expect(screen.getByText(/"path": "mathx.py"/)).toBeTruthy();
    expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("sends the person's decision", async () => {
    renderBanner();
    fireEvent.click(await screen.findByRole("button", { name: /^Approve:/ }));
    await waitFor(() => expect(mocks.decideApproval).toHaveBeenCalledWith("a1", true));
    mocks.decideApproval.mockResolvedValue({ ...REQUEST, status: "denied" });
    fireEvent.click(screen.getByRole("button", { name: /^Deny:/ }));
    await waitFor(() => expect(mocks.decideApproval).toHaveBeenLastCalledWith("a1", false));
  });

  it("counts several requests", async () => {
    mocks.listApprovals.mockResolvedValue({ enabled: true, rules: [], pending: [REQUEST, { ...REQUEST, id: "a2", summary: "The tool agent wants to use the web_fetch tool." }] });
    renderBanner();
    expect(await screen.findByText("2 agent actions are waiting for your approval")).toBeTruthy();
    expect(screen.getAllByRole("button", { name: /^Approve:/ })).toHaveLength(2);
  });

  it("renders nothing when gates are off or nothing is waiting", async () => {
    mocks.listApprovals.mockResolvedValue({ enabled: true, rules: ["x"], pending: [] });
    const { unmount } = render(
      <QueryClientProvider client={new QueryClient()}>
        <ApprovalsBanner />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(mocks.listApprovals).toHaveBeenCalled());
    expect(screen.queryByRole("alert")).toBeNull();
    unmount();
    mocks.listApprovals.mockResolvedValue({ enabled: false, rules: [], pending: [REQUEST] });
    renderBanner();
    await waitFor(() => expect(mocks.listApprovals).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("prettyArguments", () => {
  it("indents valid JSON and leaves cut-off text alone", () => {
    expect(prettyArguments('{"a": 1}')).toBe('{\n  "a": 1\n}');
    expect(prettyArguments('{"content": "def add(a, b')).toBe('{"content": "def add(a, b');
  });
});
