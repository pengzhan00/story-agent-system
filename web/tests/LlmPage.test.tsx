import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, expect, it, vi } from "vitest";
import { I18nProvider } from "../src/i18n";
import { LlmPage } from "../src/pages/LlmPage";

const catalog = JSON.parse(readFileSync(join(__dirname, "../../storyagent/locales/en.json"), "utf-8"));
const model = "Qwen4-35B-A3B-Uncensored-oQ6e-mtp";
afterEach(() => vi.unstubAllGlobals());

it("offers a registered model for lazy use and saves the selection without testing inference", async () => {
  const calls: { method: string; url: string; body: string }[] = [];
  const role = { name: "default", group: "other", backend: "ollama", model: "old", source: "config",
    config_backend: "ollama", config_model: "old" };
  const state = { project_id: null, roles: [role], backends: [
    { name: "omlx", kind: "openai_compat", url: "http://engine.test", state: "ok", models: [],
      configured_models: [model], error: "" },
  ] };
  localStorage.setItem("storyagent.locale", "en");
  vi.stubGlobal("fetch", async (url: string, init?: { method?: string; body?: string }) => {
    const method = init?.method ?? "GET";
    calls.push({ method, url, body: init?.body ?? "" });
    if (method === "PUT") Object.assign(role, { backend: "omlx", model, source: "global" });
    const data = url.includes("/api/i18n") ? catalog : url.startsWith("/api/projects") ? [] : state;
    return { ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) };
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <I18nProvider><LlmPage /></I18nProvider>
  </QueryClientProvider>);
  const option = await screen.findByRole("option", { name: `${model} · Registered; loads on inference` });
  expect(option).toBeInTheDocument();
  expect(screen.getByText(`Registered (not runtime verified): ${model}`)).toBeInTheDocument();
  fireEvent.change(screen.getByRole("combobox", { name: catalog["web.llm.model"] }), {
    target: { value: `omlx|${model}` },
  });
  await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));
  expect(JSON.parse(calls.find((c) => c.method === "PUT")!.body)).toEqual({ backend: "omlx", model, project_id: null });
  expect(calls.some((c) => c.url.includes("/llm/test"))).toBe(false);
});
