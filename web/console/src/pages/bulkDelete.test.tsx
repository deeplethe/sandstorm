// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setToken } from "../api";
import { setTab, st } from "../state";
import { Sandboxes } from "./Sandboxes";

let root: Root;
let container: HTMLElement;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  setToken("test-master-token");
  setTab("sandboxes");
  st.refreshed = 0;
  st.gate = { ...st.gate, open: false };
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  setToken(null);
  localStorage.clear();
  vi.unstubAllGlobals();
});

async function click(selector: string) {
  const element = container.querySelector<HTMLElement>(selector);
  expect(element).not.toBeNull();
  await act(async () => { element!.click(); });
}

it("keeps failed deletions selected so only those sandboxes are retried", async () => {
  const remaining = new Set(["deleted", "retry"]);
  const deletions: string[] = [];
  let fail = true;
  vi.stubGlobal("fetch", vi.fn(async (path: string, init?: RequestInit) => {
    const url = new URL(path, "http://test");
    if (init?.method === "DELETE") {
      const id = url.pathname.split("/").at(-1)!;
      deletions.push(id);
      if (id === "retry" && fail) return new Response("temporarily unavailable", { status: 503 });
      remaining.delete(id);
      return new Response(null, { status: 204 });
    }
    if (url.pathname === "/v1/egress") return Response.json({ internet: true });
    return Response.json([...remaining].map((id) => ({
      id, tier: "hot", egress: { internet: true }, last_active_at: 0,
    })), { headers: { "x-total-count": String(remaining.size) } });
  }));
  await act(async () => { root.render(<Sandboxes />); });
  await click('input[aria-label="Select this page"]');
  await click('.selbar button.danger');
  await click('.selbar button.danger');

  expect(container.querySelector<HTMLInputElement>('input[aria-label="Select retry"]')?.checked).toBe(true);
  expect(container.querySelector('.selbar b')?.textContent).toBe("1 selected");
  expect(container.textContent).toContain("1 failed");

  fail = false;
  await click('.selbar button.danger');
  await click('.selbar button.danger');
  expect(deletions).toEqual(["deleted", "retry", "retry"]);
  expect(container.querySelector<HTMLElement>('.selbar')?.hidden).toBe(true);
});
