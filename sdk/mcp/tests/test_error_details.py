"""A refused tool call should tell the caller what the master said."""
import httpx
import pytest

from sandstorm_mcp import server


def use_master(monkeypatch, response):
    client = httpx.Client
    monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(lambda request: response)))


def test_a_json_refusal_keeps_its_error_message(monkeypatch):
    use_master(monkeypatch, httpx.Response(409, json={"error": "the tag exists"}))

    with pytest.raises(httpx.HTTPStatusError) as error:
        server.branch_sandbox("sb-0", "taken")

    assert error.value.response.status_code == 409
    assert "the tag exists" in str(error.value)


def test_a_guest_refusal_keeps_the_missing_token_reason(monkeypatch):
    use_master(monkeypatch, httpx.Response(403, json={
        "error": "this sandbox requires its own access token",
    }))

    with pytest.raises(httpx.HTTPStatusError) as error:
        server.exec_command("sb-0", ["true"])

    assert error.value.response.status_code == 403
    assert "requires its own access token" in str(error.value)


def test_a_non_json_refusal_keeps_its_body(monkeypatch):
    use_master(monkeypatch, httpx.Response(503, text="proxy: upstream unavailable\n"))

    with pytest.raises(httpx.HTTPStatusError) as error:
        server.list_templates()

    assert error.value.response.status_code == 503
    assert "proxy: upstream unavailable" in str(error.value)
