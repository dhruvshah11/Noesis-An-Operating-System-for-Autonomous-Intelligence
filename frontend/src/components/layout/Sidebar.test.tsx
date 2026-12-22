import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Sidebar } from "@/components/layout/Sidebar";

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    phase: "authenticated",
    user: { sub: "u1", email: "ada.lovelace@example.com", full_name: "Ada Lovelace", is_admin: true, roles: ["admin", "user"] },
    status: { auth_mode: "required", registration_open: false, has_users: true },
    logout: vi.fn(),
  }),
}));

describe("<Sidebar /> layout (navigation)", () => {
  it("renders every navigation item", () => {
    render(<Sidebar />);
    ["Dashboard", "Chat", "Runs", "Agents", "Documents", "Memory", "Observability", "Audit log", "Benchmarks", "Settings"].forEach((label) => {
      expect(screen.getByText(label)).toBeTruthy();
    });
  });

  it("collapses to the compact width", () => {
    const { container } = render(<Sidebar compact />);
    const aside = container.querySelector("aside");
    expect(aside?.className).toContain("w-[76px]");
    expect(aside?.className).not.toContain("w-64");
  });

  it("shows the signed-in user and their initials", () => {
    render(<Sidebar />);
    expect(screen.getByText("Ada Lovelace")).toBeTruthy();
    expect(screen.getByText("Administrator")).toBeTruthy();
    expect(screen.getByText("AL")).toBeTruthy();
    expect(screen.getByLabelText("Sign out")).toBeTruthy();
  });
});
