import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiKeysCard, publicApiBase, snippet } from "@/components/settings/ApiKeysCard";
import type { ApiKey } from "@/lib/api/types";

const EXISTING: ApiKey = { id: "k1", name: "laptop", prefix: "nsk_abcd1234", created_at: "2026-12-01T10:00:00Z", last_used_at: null };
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
    mocks.listApiKeys.mockReset().mockResolvedValue([EXISTING]);
    mocks.createApiKey.mockReset().mockResolvedValue({ id: "k2", name: "ci", prefix: "nsk_live_sec", created_at: "2026-12-22T10:00:00Z", last_used_at: null, key: SECRET });
    mocks.revokeApiKey.mockReset().mockResolvedValue({ revoked: true });
  });

  it("lists keys by prefix, never by secret", async () => {
    renderCard();
    expect(await screen.findByText("laptop")).toBeTruthy();
    expect(screen.getByText("nsk_abcd1234…")).toBeTruthy();
    expect(screen.getByText(/last used never/)).toBeTruthy();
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
    expect(mocks.createApiKey).toHaveBeenCalledWith("ci");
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
