import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AssetPreview } from "../src/components/Candidates";
import { ContentRevealProvider } from "../src/components/ContentReveal";
import { I18nProvider } from "../src/i18n";

const en = JSON.parse(readFileSync(join(__dirname, "..", "..", "storyagent", "locales", "en.json"), "utf-8")) as Record<string, string>;

const restricted = { name: "restricted", label_key: "content.rating.restricted", restricted: true, mask_ui: true, vault: true, allow_export: false, min_age: 18, allowed: true };
const general = { name: "general", label_key: "content.rating.general", restricted: false, mask_ui: false, vault: false, allow_export: true, min_age: 0, allowed: true };
const asset = { id: "a1", kind: "upload.image", slot: "main", locked: false, rating: "restricted", path: "x", project_id: 1 } as never;

const status = (unlocked: boolean) => ({
  unlocked, expires_at: null, ttl_sec: 0, needs_password: false, vault_ready: true, encryption: "volume",
  default_rating: "general", min_adult_age: 18, viewer_age: null, age_status: "off", ratings: [general, restricted],
});

let unlocked = true;

beforeEach(() => {
  unlocked = true;
  localStorage.setItem("storyagent.locale", "en");
  vi.stubGlobal("fetch", async (url: string) => {
    const json = url.includes("/api/content/status") ? status(unlocked) : url.includes("/api/i18n") ? en : {};
    return { ok: true, status: 200, statusText: "", json: async () => json, text: async () => "" };
  });
});
afterEach(() => vi.unstubAllGlobals());

const mount = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <I18nProvider>
        <ContentRevealProvider>
          <AssetPreview asset={asset} />
        </ContentRevealProvider>
      </I18nProvider>
    </QueryClientProvider>,
  );

describe("a restricted preview stays masked until it is opened on purpose", () => {
  it("shows the blurred tile and the file only after the reveal button, even while unlocked", async () => {
    mount();
    await screen.findByRole("button", { name: en["web.content.reveal"]! });
    expect(document.querySelector("img")?.getAttribute("src")).toBe("/api/assets/a1/mask");
    expect(document.querySelector('[src="/api/assets/a1/file"]')).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: en["web.content.reveal"]! }));
    await waitFor(() => expect(document.querySelector("img")?.getAttribute("src")).toBe("/api/assets/a1/file"));
  });

  it("offers no reveal button while the content lock is closed", async () => {
    unlocked = false;
    mount();
    await screen.findByRole("img", { name: en["web.content.masked"]! });
    expect(screen.queryByRole("button", { name: en["web.content.reveal"]! })).toBeNull();
    expect(document.querySelector('[src="/api/assets/a1/file"]')).toBeNull();
  });
});
