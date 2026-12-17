from types import SimpleNamespace

import httpx
import pytest

from sandstorm_mcp import server


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=0.0)

    def sleep(seconds):
        value.now += seconds

    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: value.now, sleep=sleep))
    return value


@pytest.mark.parametrize("late_reply", [False, True])
def test_request_cannot_outlive_polling_budget(monkeypatch, clock, late_reply):
    requests = []

    def handle(request):
        requests.append(request)
        clock.now += request.extensions["timeout"]["read"]
        if late_reply:
            return httpx.Response(200, json={"stdout": "ready", "exit_code": 0})
        raise httpx.ReadTimeout("poll expired", request=request)

    client = httpx.Client
    monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(handle)))
    result = server.wait_for_text("a", "/log", "ready", timeout_secs=0.25)
    assert result["found"] is False
    assert result["elapsed_ms"] == 250
    assert len(requests) == 1
    assert requests[0].extensions["timeout"]["read"] == 0.25


def test_sleep_uses_only_remaining_budget(monkeypatch, clock):
    client = httpx.Client
    monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"exit_code": 1}))))
    result = server.wait_for_text("a", "/log", "ready", timeout_secs=0.1, poll_interval_ms=1000)
    assert result["found"] is False
    assert result["elapsed_ms"] == 100


@pytest.mark.parametrize("kwargs", [
    {"timeout_secs": float("nan")}, {"timeout_secs": float("inf")},
    {"timeout_secs": -1}, {"poll_interval_ms": float("nan")},
    {"poll_interval_ms": float("inf")}, {"poll_interval_ms": -1},
])
def test_invalid_budgets_fail_before_sending_requests(kwargs):
    with pytest.raises(ValueError):
        server.wait_for_text("a", "/log", "ready", **kwargs)
