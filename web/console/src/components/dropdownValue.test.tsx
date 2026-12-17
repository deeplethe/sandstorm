// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Dropdown } from "./Dropdown";

let root: Root;
let container: HTMLElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => { root.unmount(); });
  container.remove();
  vi.unstubAllGlobals();
});

it("reports the first option when the previously selected node is gone", async () => {
  const onChange = vi.fn();
  await act(async () => { root.render(<Dropdown options={[
    { value: "", label: "All nodes" }, { value: "new-node", label: "New node" },
  ]} value="removed-node" onChange={onChange} />); });
  await act(async () => { container.querySelector<HTMLButtonElement>("button")!.click(); });
  await act(async () => { document.querySelector<HTMLButtonElement>('[role="option"]')!.click(); });
  expect(onChange).toHaveBeenCalledExactlyOnceWith("");
});

it("does not notify when the actual selected option is picked again", async () => {
  const onChange = vi.fn();
  await act(async () => { root.render(<Dropdown options={[
    { value: "", label: "All nodes" },
  ]} value="" onChange={onChange} />); });
  await act(async () => { container.querySelector<HTMLButtonElement>("button")!.click(); });
  await act(async () => { document.querySelector<HTMLButtonElement>('[role="option"]')!.click(); });
  expect(onChange).not.toHaveBeenCalled();
});
