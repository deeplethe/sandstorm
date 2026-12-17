// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { NewSandbox } from "./NewSandbox";

let root: Root;
let container: HTMLElement;
let requests: Array<(r: Response) => void>;
beforeEach(() => {
  requests = [];
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { requests.push(resolve); })));
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.unstubAllGlobals();
});
const render = (seq: number) => root.render(<NewSandbox open seq={seq} internet onClose={() => {}} onCreated={() => {}} />);

it.each([true, false])("keeps the latest opening's templates when an older request settles (success=%s)", async (success) => {
  await act(async () => { render(1); });
  await act(async () => { render(2); });
  expect(requests).toHaveLength(2);
  await act(async () => { requests[1](Response.json(["current-template"])); });
  await act(async () => { requests[0](success ? Response.json(["obsolete-template"]) : new Response("old failure", { status: 503 })); });
  expect(document.querySelector<HTMLSelectElement>("#newTpl")?.value).toBe("current-template");
  expect(document.querySelector("#newDlg")?.textContent).not.toContain("old failure");
});
