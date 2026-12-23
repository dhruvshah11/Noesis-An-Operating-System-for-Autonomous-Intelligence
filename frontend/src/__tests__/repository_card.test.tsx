import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { DiffView, lineKind } from "@/components/runs/DiffView";
import { RepositoryCard, shortRepo } from "@/components/runs/RepositoryCard";

const mocks = vi.hoisted(() => ({ getRepository: vi.fn(), attachRepository: vi.fn(), detachRepository: vi.fn(), repositoryPatch: vi.fn(), uploadRepository: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: mocks }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const ATTACHED = {
  attached: true,
  url: "https://github.com/acme/shop.git",
  branch: "main",
  head: "0123456789abcdef0123456789abcdef01234567",
  files_changed: 2,
  insertions: 7,
  deletions: 2,
  files: [
    { path: "pricing.py", added: 1, removed: 1 },
    { path: "tests/test_pricing.py", added: 6, removed: 1 },
  ],
};

function renderCard(running = false): void {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RepositoryCard conversationId="c1" running={running} />
    </QueryClientProvider>,
  );
}

describe("<RepositoryCard />", () => {
  beforeEach(() => {
    mocks.getRepository.mockReset().mockResolvedValue({ info: { attached: false }, allowedHosts: ["github.com", "gitlab.com"], localRoots: ["/repos"] });
    mocks.uploadRepository.mockReset().mockResolvedValue({ attached: true, url: "uploaded: shop.zip", branch: "main", head: "abc", files_changed: 0, files: [] });
    mocks.attachRepository.mockReset().mockResolvedValue({ ...ATTACHED, files_changed: 0, files: [] });
    mocks.detachRepository.mockReset().mockResolvedValue({ attached: false });
  });

  it("offers to attach a repository and names the allowed hosts", async () => {
    renderCard();
    expect(await screen.findByLabelText("Repository address")).toBeTruthy();
    expect(screen.getByText("Allowed hosts: github.com, gitlab.com.")).toBeTruthy();
    const attach = screen.getByRole<HTMLButtonElement>("button", { name: "Attach" });
    expect(attach.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Repository address"), { target: { value: " https://github.com/acme/shop " } });
    fireEvent.change(screen.getByLabelText("Branch or tag (optional)"), { target: { value: "develop" } });
    fireEvent.click(attach);
    await waitFor(() => expect(mocks.attachRepository).toHaveBeenCalledWith("c1", "https://github.com/acme/shop", "develop", false));
  });

  it("takes a project as a zip for working offline, and names the allowed local folders", async () => {
    renderCard();
    const input = await screen.findByLabelText<HTMLInputElement>("Project zip file");
    expect(screen.getByText("Or type the path of a folder on the server under: /repos.")).toBeTruthy();
    const file = new File(["zip-bytes"], "shop.zip", { type: "application/zip" });
    fireEvent.change(input, { target: { files: [file] } });
    await waitFor(() => expect(mocks.uploadRepository).toHaveBeenCalledWith("c1", file, false));
  });

  it("shows an uploaded project by its file name", async () => {
    mocks.getRepository.mockResolvedValue({ info: { ...ATTACHED, url: "uploaded: shop.zip" }, allowedHosts: [], localRoots: [] });
    renderCard();
    expect(await screen.findByText("uploaded: shop.zip")).toBeTruthy();
  });

  it("shows what changed and lets the patch be downloaded", async () => {
    mocks.getRepository.mockResolvedValue({ info: ATTACHED, allowedHosts: [], localRoots: [] });
    renderCard();
    expect(await screen.findByText("github.com/acme/shop")).toBeTruthy();
    expect(screen.getByText("01234567")).toBeTruthy();
    expect(screen.getByText(/2 files changed:/)).toBeTruthy();
    expect(screen.getByText("+7 added")).toBeTruthy();
    expect(screen.getByText("−2 removed")).toBeTruthy();
    expect(screen.getByText("tests/test_pricing.py")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Download patch/ })).toBeTruthy();
  });

  it("removes the repository only after confirmation and never during a run", async () => {
    mocks.getRepository.mockResolvedValue({ info: ATTACHED, allowedHosts: [], localRoots: [] });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    renderCard();
    const remove = await screen.findByRole("button", { name: "Remove the repository from this conversation" });
    fireEvent.click(remove);
    expect(mocks.detachRepository).not.toHaveBeenCalled();
    fireEvent.click(remove);
    await waitFor(() => expect(mocks.detachRepository).toHaveBeenCalledWith("c1"));
    confirm.mockRestore();
  });

  it("locks its controls while a run is in progress", async () => {
    renderCard(true);
    expect((await screen.findByLabelText<HTMLInputElement>("Repository address")).disabled).toBe(true);
  });
});

describe("<DiffView />", () => {
  const diff = ["diff --git a/pricing.py b/pricing.py", "--- a/pricing.py", "+++ b/pricing.py", "@@ -9,3 +9,3 @@", " def with_tax(amount):", "-    return amount - tax", "+    return amount + tax", ""].join("\n");

  it("classifies each line", () => {
    expect(diff.split("\n").slice(0, 7).map(lineKind)).toEqual(["file", "file", "file", "hunk", "context", "remove", "add"]);
  });

  it("marks additions and removals in words as well as colour", () => {
    render(<DiffView diff={diff} />);
    expect(screen.getByText("added:").className).toContain("sr-only");
    expect(screen.getByText("removed:").className).toContain("sr-only");
    expect(screen.getByText("+ return amount + tax", { exact: false })).toBeTruthy();
  });

  it("says when a long diff is cut", () => {
    render(<DiffView diff={Array.from({ length: 30 }, (_, i) => `+line ${i}`).join("\n")} maxLines={10} />);
    expect(screen.getByText("Showing the first 10 of 30 lines. Download the patch for the rest.")).toBeTruthy();
  });
});

describe("shortRepo", () => {
  it("drops the scheme and the .git suffix", () => {
    expect(shortRepo("https://github.com/psf/requests.git")).toBe("github.com/psf/requests");
    expect(shortRepo(undefined)).toBe("repository");
  });
});
