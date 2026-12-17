import { afterEach, expect, it, vi } from "vitest";
import { api, auth, setToken } from "./api";

afterEach(() => { setToken(null); vi.unstubAllGlobals(); });

it("does not reopen the gate for a dialog request made with an old token", async () => {
  let reply!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(resolve => { reply = resolve; })));
  auth.refused = vi.fn();
  setToken("old");
  const pending = api("/v1/templates");
  setToken("replacement");
  reply(Response.json({ error: "expired" }, { status: 401 }));
  await expect(pending).rejects.toMatchObject({ status: 401 });
  expect(auth.refused).not.toHaveBeenCalled();
});

it("still shows the gate for the current token's refusal", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ error: "expired" }, { status: 401 })));
  auth.refused = vi.fn();
  setToken("current");
  await expect(api("/v1/templates")).rejects.toMatchObject({ status: 401 });
  expect(auth.refused).toHaveBeenCalledOnce();
});
