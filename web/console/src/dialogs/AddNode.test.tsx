// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AddNode } from "./AddNode";

vi.mock("../state", () => ({ refresh: vi.fn() }));
let root: Root;
let container: HTMLElement;
let replies: Array<(response: Response) => void>;

beforeEach(async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  replies = [];
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(resolve => replies.push(resolve))));
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
  await act(async () => { root.render(<AddNode open onClose={() => {}} />); });
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

async function click(text: string) {
  const button = [...document.querySelectorAll("button")].find(button => button.textContent === text)!;
  expect(button).toBeDefined();
  await act(async () => button.click());
}
async function reply(index: number, command: string) {
  await act(async () => replies[index](Response.json({ install_command: command, expires_at: 100 })));
}

it("does not display an old backend's command after the selection changes", async () => {
  await click("Make the command");
  await click("gVisor");
  await reply(0, "obsolete-auto-command");
  expect(document.body.textContent).not.toContain("obsolete-auto-command");
  await click("Make the command");
  await reply(1, "selected-gvisor-command");
  expect(document.body.textContent).toContain("selected-gvisor-command");
});

it("keeps the latest command when requests finish out of order", async () => {
  await click("Make the command");
  await click("Make the command");
  await reply(1, "new-command");
  await reply(0, "old-command");
  expect(document.body.textContent).toContain("new-command");
  expect(document.body.textContent).not.toContain("old-command");
});

it("discards a command from a previous dialog opening", async () => {
  await click("Make the command");
  await act(async () => root.render(<AddNode open={false} onClose={() => {}} />));
  await act(async () => root.render(<AddNode open onClose={() => {}} />));
  await reply(0, "previous-opening-command");
  expect(document.body.textContent).not.toContain("previous-opening-command");
});
