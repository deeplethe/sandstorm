import { expect, it } from "vitest";
import { Controller, Sandbox } from "../src/index.js";

function client() {
  const calls: Array<{ path: string; body: unknown }> = [];
  const controller = new Controller({ baseUrl: "http://test", fetch: async (url, init) => {
    const path = new URL(String(url)).pathname;
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    calls.push({ path, body });
    if (path.endsWith("/egress")) return Response.json({ internet: false, deny: ["203.0.113.0/24"] });
    return Response.json({ id: "one", token: "secret", ip: "10.86.0.2" });
  } });
  return { controller, calls };
}

it("forwards creation policy including false and empty lists", async () => {
  const { controller, calls } = client();
  const egress = { internet: false, allow: [], deny: [] };
  await controller.createSandbox({ template: "py", egress });
  await controller.spawnSandboxes({ snapshotTag: "tag", n: 2, egress });
  expect(calls.map((c) => (c.body as { egress: unknown }).egress)).toEqual([egress, egress]);
});

it("updates one sandbox and keeps its metadata", async () => {
  const { controller, calls } = client();
  const sandbox = new Sandbox(controller, await controller.createSandbox({ template: "py" }));
  const policy = await sandbox.setEgress({ allow: [] });
  expect(sandbox.info).toMatchObject({ id: "one", token: "secret", egress: policy });
  expect(calls.at(-1)).toEqual({ path: "/v1/sandboxes/one/egress", body: { allow: [] } });
});

it("reads and patches the default policy without inventing missing fields", async () => {
  const { controller, calls } = client();
  await controller.getDefaultEgress();
  await controller.setDefaultEgress({ internet: false });
  expect(calls).toEqual([{ path: "/v1/egress", body: undefined }, { path: "/v1/egress", body: { internet: false } }]);
});
