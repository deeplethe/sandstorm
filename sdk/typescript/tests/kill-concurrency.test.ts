import { describe, expect, it } from "vitest";
import { Controller } from "../src/controller.js";
import { Sandbox } from "../src/sandbox.js";
import type { SandboxInfo } from "../src/types.js";

describe("concurrent Sandbox.kill calls", () => {
  it("shares one pending deletion and only marks a completed deletion", async () => {
    let requests = 0;
    let answer!: (response: Response) => void;
    const controller = new Controller({ baseUrl: "http://test", fetch: async () => {
      requests++;
      if (requests > 1) return Response.json({ error: "missing" }, { status: 404 });
      return new Promise<Response>((resolve) => { answer = resolve; });
    } });
    const sandbox = new Sandbox(controller, { id: "one" } as SandboxInfo);
    const results = Promise.allSettled([sandbox.kill(), sandbox.kill()]);
    answer(new Response(null, { status: 204 }));
    expect(await results).toEqual([{ status: "fulfilled", value: undefined }, { status: "fulfilled", value: undefined }]);
    await sandbox.kill();
    expect(requests).toBe(1);
  });

  it("shares a failure but lets a later caller retry", async () => {
    let requests = 0;
    let answer!: (response: Response) => void;
    const controller = new Controller({ baseUrl: "http://test", fetch: async () => {
      requests++;
      if (requests > 1) return new Response(null, { status: 204 });
      return new Promise<Response>((resolve) => { answer = resolve; });
    } });
    const sandbox = new Sandbox(controller, { id: "one" } as SandboxInfo);
    const results = Promise.allSettled([sandbox.kill(), sandbox.kill()]);
    answer(Response.json({ error: "temporarily unavailable" }, { status: 503 }));
    expect((await results).map((result) => result.status)).toEqual(["rejected", "rejected"]);
    await sandbox.kill();
    expect(requests).toBe(2);
  });
});
