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

async function open() {
  const button = container.querySelector<HTMLButtonElement>("button")!;
  button.focus();
  await act(async () => { button.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); });
}

it.each(["unavailable", "missing"])("focuses an enabled option when %s is selected", async (value) => {
  await act(async () => { root.render(<Dropdown options={[
    { value: "unavailable", label: "Unavailable", disabled: true },
    { value: "ready", label: "Ready" }, { value: "another", label: "Another" },
  ]} value={value} onChange={() => {}} />); });
  await open();
  expect(document.activeElement?.textContent).toBe("Ready");
  await act(async () => { document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); });
  expect(document.activeElement?.textContent).toBe("Another");
});

it("keeps Escape available when every option is disabled", async () => {
  await act(async () => { root.render(<Dropdown options={[
    { value: "unavailable", label: "Unavailable", disabled: true },
  ]} value="unavailable" onChange={() => {}} />); });
  await open();
  expect(document.activeElement?.getAttribute("role")).toBe("listbox");
  await act(async () => { document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  expect(document.querySelector('[role="listbox"]')).toBeNull();
  expect(document.activeElement).toBe(container.querySelector("button"));
});
