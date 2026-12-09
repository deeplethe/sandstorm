// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setToken } from "../api";
import { setTab, st } from "../state";
import { Snapshots } from "./Snapshots";

let root: Root;
let container: HTMLElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  setToken("test-token");
  setTab("snapshots");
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

it.each(["constructor", "__proto__", "toString", "ordinary"])("renders and reports deletion errors for snapshot tag %s", async (tag) => {
  vi.stubGlobal("fetch", vi.fn(async (_path: string, init?: RequestInit) => {
    if (init?.method === "DELETE") return new Response("snapshot is busy", { status: 409 });
    return Response.json([{ tag, node_id: "node-1", template: "python", size_bytes: 1024, created_at: 1 }]);
  }));
  await act(async () => { root.render(<Snapshots />); });
  expect(container.querySelector("tbody")?.textContent).toContain(tag);
  await act(async () => { container.querySelector<HTMLButtonElement>("tbody button")!.click(); });
  await act(async () => { container.querySelector<HTMLButtonElement>("tbody button")!.click(); });
  expect(container.querySelector("tbody")?.textContent).toContain("snapshot is busy");
});
