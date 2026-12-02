import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("workloads_fill", Path(__file__).parents[1] / "workloads.py")
workloads = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workloads)


@pytest.mark.parametrize("status", [0, 400, 401, 404, 500])
def test_fill_stops_on_errors_that_are_not_capacity_refusals(monkeypatch, tmp_path, status):
    calls = []

    def create(template):
        calls.append(template)
        if len(calls) > 1:
            raise AssertionError("retried a permanent error")
        return None, status, "bad template or credentials", 0.1

    monkeypatch.setattr(workloads.time, "sleep", lambda _: None)
    args = SimpleNamespace(tokens=tmp_path / "tokens.jsonl", template="web", count=1, rate=10)
    out = SimpleNamespace(write=lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match=str(status)):
        workloads.cmd_fill(SimpleNamespace(create=create), out, args)
    assert calls == ["web"]


def test_capacity_refusal_can_still_recover(monkeypatch, tmp_path):
    replies = iter([(None, 503, "full", 0.1), ({"id": "one", "token": "t", "node_id": "n", "gateway_port": 1234}, 201, None, 0.1)])
    monkeypatch.setattr(workloads.time, "sleep", lambda _: None)
    args = SimpleNamespace(tokens=tmp_path / "tokens.jsonl", template="web", count=1, rate=10)
    workloads.cmd_fill(SimpleNamespace(create=lambda _: next(replies)), SimpleNamespace(write=lambda *args, **kwargs: None), args)
    assert json.loads(args.tokens.read_text())["id"] == "one"
