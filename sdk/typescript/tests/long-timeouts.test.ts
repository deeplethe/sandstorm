import { afterEach, expect, it, vi } from "vitest";
import { Controller } from "../src/controller.js";

afterEach(() => vi.useRealTimers());

it.each([NaN, Infinity, -1])("rejects an invalid HTTP budget %s before sending", async (timeoutMs) => {
  const fetch = vi.fn(async () => new Response("[]")) as unknown as typeof globalThis.fetch;
  await expect(new Controller({ fetch, timeoutMs }).listTemplates()).rejects.toThrow("finite and non-negative");
  expect(fetch).not.toHaveBeenCalled();
});

it("does not turn a long request timeout into a one-millisecond abort", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
  const maximumDelay = 2 ** 31 - 1;
  let signal: AbortSignal | undefined;
  let finish: ((response: Response) => void) | undefined;
  const fetch = vi.fn((_url, init) => {
    signal = init.signal;
    return new Promise<Response>((resolve) => { finish = resolve; });
  }) as unknown as typeof globalThis.fetch;
  const pending = new Controller({ fetch, timeoutMs: maximumDelay + 50 }).listTemplates();
  await vi.advanceTimersByTimeAsync(1);
  expect(signal?.aborted).toBe(false);
  await vi.advanceTimersByTimeAsync(maximumDelay - 1);
  expect(signal?.aborted).toBe(false);
  await vi.advanceTimersByTimeAsync(50);
  expect(signal?.aborted).toBe(true);
  finish!(new Response("[]"));
  await pending;
  expect(vi.getTimerCount()).toBe(0);
});

it("clears the current long-timeout timer after an early response", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn(async () => new Response("[]")) as unknown as typeof globalThis.fetch;
  await new Controller({ fetch, timeoutMs: 2 ** 31 + 100 }).listTemplates();
  expect(vi.getTimerCount()).toBe(0);
});
