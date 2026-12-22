import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiKeysCard, publicApiBase, scopeSummary, snippet } from "@/components/settings/ApiKeysCard";
import type { ApiKey } from "@/lib/api/types";

const EXISTING: ApiKey = {
  id: "k1",
  name: "laptop",
  prefix: "nsk_abcd1234",
  created_at: "2026-12-01T10:00:00Z",
  last_used_at: null,
  scopes: ["documents:read", "chat"],
  expires_at: "2027-03-01T10:00:00Z",
};
const SCOPES = [
  { name: "documents:read", description: "Search and list your documents" },
  { name: "memory:read", description: "Recall your long-term memories" },
  { name: "memory:write", description: "Store new long-term memories" },
  { name: "chat", description: "Ask the model" },
  { name: "runs", description: "Start agent runs" },
  { name: "api", description: "Full access" },
];
const SECRET = "nsk_live_secret_value_0123456789";

const mocks = vi.hoisted(() => ({ listApiKeys: vi.fn(), createApiKey: vi.fn(), revokeApiKey: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: mocks }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));

function renderCard(authDisabled = false): void {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ApiKeysCard authDisabled={authDisabled} />
    </QueryClientProvider>,
  );
}

describe("<ApiKeysCard />", () => {
  beforeEach(() => {
    mocks.listApiKeys.mockReset().mockResolvedValue({ keys: [EXISTING], scopes: SCOPES });
    mocks.createApiKey
      .mockReset()
      .mockResolvedValue({ id: "k2", name: "ci", prefix: "nsk_live_sec", created_at: "2026-12-22T10:00:00Z", last_used_at: null, scopes: ["api"], expires_at: null, key: SECRET });
    mocks.revokeApiKey.mockReset().mockResolvedValue({ revoked: true });
  });

  it("lists keys by prefix, never by secret", async () => {
    renderCard();
    expect(await screen.findByText("laptop")).toBeTruthy();
    expect(screen.getByText("nsk_abcd1234…")).toBeTruthy();
    expect(screen.getByText(/last used never/)).toBeTruthy();
    expect(screen.getByText("documents:read, chat")).toBeTruthy();
    expect(screen.getByText(/expires Mar 1, 2027/)).toBeTruthy();
  });

  it("creates a full-access key that never expires by default", async () => {
    renderCard();
    await screen.findByText("laptop");
    fireEvent.change(screen.getByLabelText("Key name"), { target: { value: "ci" } });
    fireEvent.click(screen.getByRole("button", { name: /create key/i }));
    await waitFor(() => expect(mocks.createApiKey).toHaveBeenCalledWith("ci", null, null));
  });

  it("creates a limited key with the chosen permissions and expiry", async () => {
    renderCard();
    await screen.findByText("laptop");
    fireEvent.change(screen.getByLabelText("Key name"), { target: { value: "editor" } });
    fireEvent.click(screen.getByLabelText("Limited"));
    expect(screen.queryByLabelText(/Full access api/)).toBeNull(); // full access is not offered as a checkbox
    fireEvent.click(screen.getByLabelText(/Recall your long-term memories/)); // on by default: switch off
    fireEvent.click(screen.getByLabelText(/Ask the model/)); // on by default: switch off
    fireEvent.change(screen.getByLabelText("Key expiry"), { target: { value: "90" } });
    fireEvent.click(screen.getByRole("button", { name: /create key/i }));
    await waitFor(() => expect(mocks.createApiKey).toHaveBeenCalledWith("editor", ["documents:read"], 90));
  });

  it("does not create a limited key without any permission", async () => {
    renderCard();
    await screen.findByText("laptop");
    fireEvent.change(screen.getByLabelText("Key name"), { target: { value: "nothing" } });
    fireEvent.click(screen.getByLabelText("Limited"));
    for (const label of [/Search and list your documents/, /Recall your long-term memories/, /Ask the model/]) fireEvent.click(screen.getByLabelText(label));
    expect(screen.getByText("Choose at least one permission.")).toBeTruthy();
    expect(screen.getByRole<HTMLButtonElement>("button", { name: /create key/i }).disabled).toBe(true);
  });

  it("shows a new key once and puts it in the examples", async () => {
    renderCard();
    await screen.findByText("laptop");
    expect(screen.getByRole("tabpanel").textContent).toContain("nsk_your_key_here");

    const create = screen.getByRole<HTMLButtonElement>("button", { name: /create key/i });
    expect(create.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Key name"), { target: { value: "  ci  " } });
    fireEvent.click(create);

    await waitFor(() => expect(screen.getByTestId("new-key").textContent).toBe(SECRET));
    expect(mocks.createApiKey).toHaveBeenCalledWith("ci", null, null);
    expect(screen.getByText(/it is not shown again/)).toBeTruthy();
    expect(screen.getByRole("tabpanel").textContent).toContain(SECRET);
    expect(screen.getByLabelText<HTMLInputElement>("Key name").value).toBe("");
  });

  it("revokes a key only after confirmation", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    renderCard();
    const button = await screen.findByRole("button", { name: "Revoke key laptop" });
    fireEvent.click(button);
    expect(mocks.revokeApiKey).not.toHaveBeenCalled();
    fireEvent.click(button);
    await waitFor(() => expect(mocks.revokeApiKey).toHaveBeenCalledWith("k1"));
    confirm.mockRestore();
  });

  it("switches between connection examples", async () => {
    renderCard();
    await screen.findByText("laptop");
    expect(screen.getByRole("tabpanel").textContent).toContain("from openai import OpenAI");
    fireEvent.click(screen.getByRole("tab", { name: "MCP client" }));
    expect(screen.getByRole("tab", { name: "MCP client" }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tabpanel").textContent).toContain('"mcpServers"');
    fireEvent.click(screen.getByRole("tab", { name: "Claude Code" }));
    expect(screen.getByRole("tabpanel").textContent).toContain("claude mcp add --transport http noesis");
  });

  it("explains that keys are optional when authentication is disabled", async () => {
    renderCard(true);
    expect(await screen.findByText(/Authentication is disabled on this server/)).toBeTruthy();
  });
});

describe("scopeSummary", () => {
  it("names full access and lists limited scopes", () => {
    expect(scopeSummary(["api"])).toBe("Full access");
    expect(scopeSummary(["chat", "runs"])).toBe("chat, runs");
  });
});

describe("connection examples", () => {
  it("point at the address the dashboard itself uses", () => {
    expect(publicApiBase("http://jetson.local:3000")).toBe("http://jetson.local:3000/api/backend");
  });

  it("produce a valid MCP config and a runnable curl command", () => {
    const base = "http://jetson.local:3000/api/backend";
    const config = JSON.parse(snippet("mcp", base, "nsk_k")) as { mcpServers: { noesis: { url: string; headers: { Authorization: string } } } };
    expect(config.mcpServers.noesis.url).toBe(`${base}/mcp`);
    expect(config.mcpServers.noesis.headers.Authorization).toBe("Bearer nsk_k");
    expect(snippet("curl", base, "nsk_k")).toContain(`curl ${base}/v1/chat/completions`);
    expect(snippet("python", base, "nsk_k")).toContain(`base_url="${base}/v1",\n    api_key="nsk_k",`);
  });
});
