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
  setToken("original-token");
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

it("stops queued mutations when the signed-in token changes", async () => {
  const actions: Array<{ token: string; respond: (r: Response) => void }> = [];
  vi.stubGlobal("fetch", vi.fn((path: string, init?: RequestInit) => {
    if (init?.method === "POST") return new Promise<Response>((respond) => {
      actions.push({ token: new Headers(init.headers).get("authorization")!, respond });
    });
    if (path === "/v1/egress") return Promise.resolve(Response.json({ internet: true }));
    return Promise.resolve(Response.json(Array.from({ length: 6 }, (_, n) => ({
      id: `sandbox-${n}`, tier: "hot", egress: { internet: true }, last_active_at: 0,
    })), { headers: { "x-total-count": "6" } }));
  }));
  await act(async () => { root.render(<Sandboxes />); });
  await act(async () => { container.querySelector<HTMLInputElement>('input[aria-label="Select this page"]')!.click(); });
  const freeze = [...container.querySelectorAll<HTMLButtonElement>(".selbar button")].find((b) => b.textContent === "Freeze")!;
  await act(async () => { freeze.click(); });
  expect(actions).toHaveLength(4);
  await act(async () => {
    setToken("replacement-token");
    for (const action of actions.slice()) action.respond(Response.json({}));
  });
  expect(actions).toHaveLength(4);
  expect(actions.every((a) => a.token === "Bearer original-token")).toBe(true);
  expect(freeze.disabled).toBe(false);
});
