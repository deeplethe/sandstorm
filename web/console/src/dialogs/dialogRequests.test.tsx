// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Network } from "./Network";
import { FromImage } from "./FromImage";
import { SwitchBackend } from "./SwitchBackend";
import type { ConsoleNode } from "../types";

vi.mock("../state", () => ({ refresh: vi.fn() }));
let root: Root;
let container: HTMLElement;
let respond: (r: Response) => void;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { respond = resolve; })));
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.unstubAllGlobals();
});

async function submit(selector: string) {
  await act(async () => {
    document.querySelector(selector)!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
}

it.each([true, false])("preserves completion without changing a newer network target (success=%s)", async (success) => {
  const onSaved = vi.fn(), onClose = vi.fn();
  const target = (path: string) => ({ title: path, intro: "", path, egress: { internet: true } });
  await act(async () => { root.render(<Network target={target("/first")} onSaved={onSaved} onClose={onClose} />); });
  await submit("#netDlg form");
  await act(async () => { root.render(<Network target={target("/second")} onSaved={onSaved} onClose={onClose} />); });
  await act(async () => { respond(success ? Response.json({ internet: false }) : new Response("old failure", { status: 503 })); });
  expect(onSaved).toHaveBeenCalledTimes(success ? 1 : 0);
  if (success) expect(onSaved).toHaveBeenCalledWith({ internet: false });
  expect(onClose).not.toHaveBeenCalled();
  expect(document.querySelector("#netDlg")?.textContent).not.toContain("old failure");
  expect(document.querySelector("#netDlg h1")?.textContent).toBe("/second");
});

it.each([true, false])("does not close or show an old error in a reopened image dialog (success=%s)", async (success) => {
  const onStarted = vi.fn(), onClose = vi.fn();
  const render = (open: boolean) => root.render(<FromImage open={open} onStarted={onStarted} onClose={onClose} />);
  await act(async () => { render(true); });
  await submit("#tplDlg form");
  await act(async () => { render(false); });
  await act(async () => { render(true); });
  await act(async () => { respond(success ? Response.json({}) : new Response("old failure", { status: 503 })); });
  expect(onClose).not.toHaveBeenCalled();
  expect(document.querySelector("#tplDlg")?.textContent).not.toContain("old failure");
});

const node = (id: string): ConsoleNode => ({
  id, pool: "default", fingerprint: "fp", connected: true, last_seen_age: 0,
  free_mib: 1024, psi: 0, max_sandboxes: 10, tiers: {}, features: ["backend-switch"],
  host: { engine: "runsc version release-test", kernel: "test", cpu_vendor: "test", cpu_model: "test", cpu_flags: "" },
});

it.each([true, false])("does not show another node's backend result (success=%s)", async (success) => {
  const onClose = vi.fn();
  await act(async () => { root.render(<SwitchBackend node={node("first")} onClose={onClose} />); });
  await act(async () => { document.querySelector<HTMLButtonElement>("#swDlg .go")!.click(); });
  await act(async () => { root.render(<SwitchBackend node={node("second")} onClose={onClose} />); });
  await act(async () => { respond(success ? Response.json({ message: "first switched" }) : new Response("first failed", { status: 503 })); });
  expect(document.querySelector("#swDlg")?.textContent).not.toContain(success ? "first switched" : "first failed");
  expect(document.querySelector("#swDlg .go")).not.toBeNull();
});
