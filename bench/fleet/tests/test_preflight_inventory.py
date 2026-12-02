"""An unreadable inventory is not an empty fleet."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("loadtest_inventory", Path(__file__).parents[1] / "loadtest.py")
loadtest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loadtest)


@pytest.mark.parametrize("status,body", [(503, {"error": "unavailable"}), (401, {"error": "denied"}), (200, {"error": "unexpected shape"})])
def test_refuses_to_load_a_fleet_whose_sandboxes_cannot_be_listed(monkeypatch, status, body):
    calls = []

    class Client:
        def __init__(self, *args):
            pass

        def call(self, method, path, *args, **kwargs):
            calls.append((method, path))
            if path == "/healthz":
                return 200, "ok", 0
            if path == "/v1/nodes":
                return 200, [{"id": "node", "pool": "default", "connected": True, "free_mib": 4096, "psi_some_avg10": 0, "max_sandboxes": None}], 0
            if path == "/v1/sandboxes":
                return status, body, 0
            return 200, "", 0

    monkeypatch.setattr(loadtest, "Client", Client)
    args = SimpleNamespace(master="http://test", token="token", token_file=None, ca=None, timeout=1,
                           pool="default", allow_existing=False, total=0, concurrency=1, template="py",
                           tag=None, rate=None, through_refusals=False, settle_secs=0, hold_secs=0,
                           touch=False, keep=False)
    with pytest.raises(RuntimeError, match="cannot read sandbox inventory"):
        loadtest.run(args)
    assert all(method == "GET" for method, _ in calls)
