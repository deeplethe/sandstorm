"""MCP tools must not interpret sandbox names as query or fragment syntax."""
from urllib.parse import quote

import httpx
import pytest

from sandstorm_mcp import server


@pytest.mark.parametrize("method,args,suffix", [
    ("get_sandbox", [], ""),
    ("kill_sandbox", [], ""),
    ("touch_sandbox", [], "/touch"),
    ("branch_sandbox", ["saved"], "/branch"),
    ("exec_command", [["true"]], "/exec"),
    ("eval_code", ["print(1)"], "/eval"),
    ("ping_sandbox", [], "/ping"),
    ("wait_for_text", ["/tmp/log", "ready"], "/exec"),
])
def test_tools_encode_custom_names(monkeypatch, method, args, suffix):
    name = "build #3?café%ready"
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"exit_code": 0, "stdout": "ready"})

    monkeypatch.setattr(server, "_client", lambda *_args, **_kwargs: httpx.Client(
        base_url="http://master.test", transport=httpx.MockTransport(handle),
    ))
    getattr(server, method)(name, *args)
    assert requests[0].url.raw_path == (
        "/v1/sandboxes/" + quote(name, safe="") + suffix
    ).encode()


@pytest.mark.parametrize("ready", [True, False])
def test_spawn_encodes_polling_and_cleanup_paths(monkeypatch, ready):
    name = "build #3?café%ready"
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(201, json=[{"id": name, "token": "secret"}])
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"ip": "10.0.0.2"} if ready else {
            "error_attempts": 5, "last_error": "failed",
        })

    monkeypatch.setattr(server, "_client", lambda *_args, **_kwargs: httpx.Client(
        base_url="http://master.test", transport=httpx.MockTransport(handle),
    ))
    if ready:
        assert server.spawn_sandboxes(template="python")[0]["token"] == "secret"
    else:
        with pytest.raises(RuntimeError, match="failed"):
            server.spawn_sandboxes(template="python")
    expected = ("/v1/sandboxes/" + quote(name, safe="")).encode()
    assert all(request.url.raw_path == expected for request in requests[1:])
