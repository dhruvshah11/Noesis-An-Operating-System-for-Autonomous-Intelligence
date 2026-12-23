import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { UsersCard } from "@/components/settings/UsersCard";
import type { AdminUser } from "@/lib/api/types";

const ME: AdminUser = { id: "u1", email: "owner@example.com", full_name: "Owner", is_admin: true, is_active: true, created_at: "2026-12-01T10:00:00Z" };
const ASHA: AdminUser = { id: "u2", email: "asha@example.com", full_name: null, is_admin: false, is_active: true, created_at: "2026-12-02T10:00:00Z" };
const GONE: AdminUser = { id: "u3", email: "left@example.com", full_name: "Left", is_admin: false, is_active: false, created_at: "2026-12-03T10:00:00Z" };

const mocks = vi.hoisted(() => ({ listUsers: vi.fn(), createUser: vi.fn(), updateUser: vi.fn(), downloadBackup: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: mocks }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() } }));

function at(items: HTMLElement[], index: number): HTMLElement {
  const item = items[index];
  if (!item) throw new Error(`no row ${index}`);
  return item;
}

function renderCard(): void {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <UsersCard />
    </QueryClientProvider>,
  );
}

describe("UsersCard", () => {
  beforeEach(() => {
    mocks.listUsers.mockReset().mockResolvedValue({ users: [ME, ASHA, GONE], you: "u1" });
    mocks.createUser.mockReset().mockResolvedValue({ ...ASHA, id: "u4", email: "new@example.com" });
    mocks.updateUser.mockReset().mockResolvedValue(ASHA);
    mocks.downloadBackup.mockReset();
  });

  it("lists accounts in words and offers no way to lock yourself out", async () => {
    renderCard();
    const list = await screen.findByRole("list", { name: "Accounts" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]?.textContent).toContain("owner@example.com (you)");
    expect(rows[0]?.textContent).toContain("Owner · Administrator");
    expect(within(at(rows, 0)).queryByRole("button")).toBeNull();
    expect(rows[1]?.textContent).toContain("Member");
    expect(rows[2]?.textContent).toContain("Left · Member · Disabled");
    expect(within(at(rows, 2)).getByRole("button", { name: "Enable" })).toBeTruthy();
  });

  it("creates an account only once the email and password are usable", async () => {
    renderCard();
    await screen.findByRole("list", { name: "Accounts" });
    const submit = screen.getByRole<HTMLButtonElement>("button", { name: "Create account" });
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: " new@example.com " } });
    fireEvent.change(screen.getByLabelText("Initial password"), { target: { value: "short" } });
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Initial password"), { target: { value: "Correct-Horse-42!" } });
    fireEvent.click(screen.getByLabelText("Administrator"));
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() =>
      expect(mocks.createUser).toHaveBeenCalledWith({ email: "new@example.com", password: "Correct-Horse-42!", full_name: null, is_admin: true }),
    );
    await waitFor(() => expect(screen.getByLabelText<HTMLInputElement>("Initial password").value).toBe(""));
  });

  it("asks before disabling someone, and promotes without asking", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    renderCard();
    const list = await screen.findByRole("list", { name: "Accounts" });
    const asha = at(within(list).getAllByRole("listitem"), 1);
    fireEvent.click(within(asha).getByRole("button", { name: "Disable" }));
    expect(mocks.updateUser).not.toHaveBeenCalled();
    fireEvent.click(within(asha).getByRole("button", { name: "Disable" }));
    await waitFor(() => expect(mocks.updateUser).toHaveBeenCalledWith("u2", { is_active: false }));
    expect(confirm.mock.calls[0]?.[0]).toContain("sessions and API keys stop working at once");
    fireEvent.click(within(asha).getByRole("button", { name: "Make admin" }));
    await waitFor(() => expect(mocks.updateUser).toHaveBeenCalledWith("u2", { is_admin: true }));
    confirm.mockRestore();
  });
});
