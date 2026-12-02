// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setToken } from "../api";
import { setTab, st } from "../state";
import { Templates } from "./Templates";

let container: HTMLElement;
let root: Root;
const pulls = (state = "pulling") => Response.json([
  { name: "python", image: "python:3.12", nodes: [{ node_id: "n1", state }] },
]);

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  setToken("test-token");
  st.refreshed = 0;
  setTab("snapshots");
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  setToken(null);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function tick(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

it("stops pulling-status requests while the templates tab is hidden", async () => {
  const fetch = vi.fn(async () => pulls());
  vi.stubGlobal("fetch", fetch);
  await act(async () => { root.render(<Templates />); });
  await tick(3000);
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { setTab("overview"); });
  expect(container.querySelector("section")?.hidden).toBe(true);
  await tick(9000);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("starts polling on return when a pending pull loaded while hidden", async () => {
  let resolve!: (response: Response) => void;
  const first = new Promise<Response>((done) => { resolve = done; });
  const fetch = vi.fn().mockImplementationOnce(() => first).mockImplementation(async () => pulls());
  vi.stubGlobal("fetch", fetch);
  await act(async () => { root.render(<Templates />); });
  await act(async () => { setTab("overview"); });
  await act(async () => { resolve(pulls()); });
  await tick(9000);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => { setTab("snapshots"); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await tick(3000);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("still stops polling as soon as every pull is ready", async () => {
  const fetch = vi.fn().mockImplementationOnce(async () => pulls()).mockImplementation(async () => pulls("ready"));
  vi.stubGlobal("fetch", fetch);
  await act(async () => { root.render(<Templates />); });
  await tick(3000);
  expect(container.textContent).toContain("Ready");
  await tick(9000);
  expect(fetch).toHaveBeenCalledTimes(2);
});
