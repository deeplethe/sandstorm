import httpx
import pytest

from sandstorm_mcp import server


def test_snapshot_tool_reads_children_and_encodes_literal_tags(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"tag": "checkpoint#draft", "children": 2})

    client = httpx.Client
    monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handle)))
    assert server.get_snapshot("checkpoint#draft") == {"tag": "checkpoint#draft", "children": 2}
    assert requests[0].url.raw_path == b"/v1/snapshots/checkpoint%23draft/info"


def test_snapshot_tool_surfaces_a_missing_tag(monkeypatch):
    client = httpx.Client
    monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(404, json={"error": "gone"}))))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        server.get_snapshot("gone")
    assert raised.value.response.status_code == 404
