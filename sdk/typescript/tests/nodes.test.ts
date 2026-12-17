import { expect, it } from "vitest";
import { Controller, type NodeInfo } from "../src/index.js";

it("can choose an admitting node and carry its placement into creation", async () => {
  const node: NodeInfo = {
    id: "ready", pool: "b", connected: true, free_mib: 2048,
    fingerprint: "fp", max_sandboxes: 10, last_seen_at: 1, psi_some_avg10: 0,
  };
  const nodes = [{ ...node, id: "full", not_admitting: "at capacity" }, node];
  let creation: Record<string, unknown> | undefined;
  const controller = new Controller({ baseUrl: "http://master.invalid", token: "secret", fetch: async (url, init) => {
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer secret");
    if (String(url).endsWith("/v1/nodes")) return Response.json(nodes);
    creation = JSON.parse(String(init?.body));
    return Response.json({ id: "one" });
  } });
  const discovered = await controller.listNodes();
  expect(discovered).toEqual(nodes);
  const target = discovered.find((item) => item.connected && !item.not_admitting)!;
  await controller.createSandbox({ template: "py", nodeId: target.id, pool: target.pool });
  expect(creation).toMatchObject({ node_id: "ready", pool: "b" });
});

it("keeps an empty fleet empty", async () => {
  const controller = new Controller({ fetch: async () => Response.json([]) });
  expect(await controller.listNodes()).toEqual([]);
});
