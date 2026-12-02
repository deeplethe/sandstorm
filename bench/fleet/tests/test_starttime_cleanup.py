import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("starttime_cleanup", Path(__file__).parents[1] / "starttime.py")
starttime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(starttime)


@pytest.mark.parametrize("mode", ["no-port", "probe-error", "success"])
def test_every_created_probe_is_deleted(monkeypatch, tmp_path, mode):
    calls = []

    class Api:
        def __init__(self, *args):
            pass

        def call(self, method, path, body=None):
            calls.append((method, path))
            if method == "POST":
                return 201, {"id": "probe", "token": "only-token", "gateway_port": None if mode == "no-port" else 1234}
            if method == "DELETE":
                return 204, None
            raise AssertionError("a placement without a gateway cannot acquire one by polling")

    def answer(url, token, deadline):
        assert token == "only-token"
        if mode == "probe-error":
            raise RuntimeError("probe interrupted")
        return True

    out = tmp_path / "timings.jsonl"
    monkeypatch.setattr(starttime, "Api", Api)
    monkeypatch.setattr(starttime, "answer", answer)
    monkeypatch.setattr(starttime.time, "sleep", lambda _: None)
    monkeypatch.setattr("sys.argv", ["starttime", "--master", "http://test", "--pki", "unused", "--templates", "web", "--count", "1", "--out", str(out)])
    if mode == "probe-error":
        with pytest.raises(RuntimeError, match="probe interrupted"):
            starttime.main()
    else:
        starttime.main()
        row = json.loads(out.read_text())
        assert row["ok"] is (mode == "success")
        if mode == "no-port":
            assert "gateway" in row["error"]
    assert calls == [("POST", "/v1/sandboxes"), ("DELETE", "/v1/sandboxes/probe")]
