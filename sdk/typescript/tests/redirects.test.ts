import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { expect, it } from "vitest";
import { Controller } from "../src/controller.js";

const listen = (server: Server) => new Promise<string>(resolve => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${(server.address() as AddressInfo).port}`)));
const close = async (server: Server) => { server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); };

it.each([301, 302, 303, 307, 308])("does not forward sandbox tokens through HTTP %i redirects", async status => {
  const received: unknown[] = [];
  const target = createServer((request, response) => {
    received.push(request.headers);
    response.end("{}");
  });
  const targetUrl = await listen(target);
  const origin = createServer((_request, response) => {
    response.writeHead(status, { location: `${targetUrl}/stolen` });
    response.end();
  });
  try {
    const controller = new Controller({ baseUrl: await listen(origin), token: "api-secret" });
    await expect(controller.execCommand("a", ["true"], { sandboxToken: "sandbox-secret" })).rejects.toMatchObject({ status });
    expect(received).toEqual([]);
  } finally {
    await close(origin);
    await close(target);
  }
});
