import { expect, it } from "vitest";
import { Controller, type TemplatePull } from "../src/index.js";

it("imports an image without overriding server defaults and reads per-node progress", async () => {
  const progress: TemplatePull[] = [{ name: "worker", image: "python:3.12", ready: true, nodes: [
    { node_id: "a", state: "ready" }, { node_id: "b", state: "failed", error: "registry unavailable" },
  ] }];
  const paths: string[] = [];
  const controller = new Controller({ fetch: async (url, init) => {
    paths.push(new URL(String(url)).pathname);
    if (init?.method === "POST") {
      expect(JSON.parse(String(init.body))).toEqual({ name: "worker", image: "python:3.12" });
      return Response.json({ name: "worker", image: "python:3.12" }, { status: 202 });
    }
    return Response.json(progress);
  } });
  expect(await controller.pullTemplate({ name: "worker", image: "python:3.12" }))
    .toEqual({ name: "worker", image: "python:3.12" });
  expect(await controller.listTemplatePulls()).toEqual(progress);
  expect(paths).toEqual(["/v1/templates/from-image", "/v1/templates/pulls"]);
});

it("preserves optional image overrides", async () => {
  const controller = new Controller({ fetch: async (_url, init) => {
    expect(JSON.parse(String(init?.body))).toEqual({
      name: "worker", image: "python:3.12", memory_max_mib: 1024,
      args: ["python3"], env: [], port: 8080,
    });
    return Response.json({ name: "worker", image: "python:3.12" }, { status: 202 });
  } });
  await controller.pullTemplate({ name: "worker", image: "python:3.12", memoryMaxMib: 1024,
    args: ["python3"], env: [], port: 8080 });
});

it("preserves a template collision", async () => {
  const controller = new Controller({ fetch: async () => Response.json({ error: "already exists" }, { status: 409 }) });
  await expect(controller.pullTemplate({ name: "worker", image: "python:3.12" }))
    .rejects.toMatchObject({ status: 409 });
});
