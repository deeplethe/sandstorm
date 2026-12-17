"""Failed warmup sandboxes must not disappear from the teardown inventory."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("workloads_cleanup", Path(__file__).parents[1] / "workloads.py")
workloads = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workloads)


class Fleet:
    def __init__(self, ready=True):
        self.ready = ready
        self.deleted = []

    def create(self, template):
        return {"id": "created", "node_id": "node", "token": "secret"}, 201, None, 0.1

    def wait_ready(self, sandbox, deadline):
        return self.ready

    def delete(self, sandbox):
        self.deleted.append(sandbox["id"])


@pytest.mark.parametrize("ready,status", [(False, 200), (True, 503), (True, 200)])
def test_only_successful_sandboxes_are_retained(monkeypatch, ready, status):
    fleet = Fleet(ready)
    ticks = iter(range(100))
    monkeypatch.setattr(workloads, "time", SimpleNamespace(time=lambda: next(ticks)))
    monkeypatch.setattr(workloads, "request", lambda *args, **kwargs: (status, 0.1, None))
    out = SimpleNamespace(write=lambda *args, **kwargs: None)
    made = workloads.make(fleet, out, "web", 1, workers=1, ready_secs=1)
    succeeded = ready and status == 200
    assert len(made) == int(succeeded)
    assert fleet.deleted == ([] if succeeded else ["created"])


def test_request_exception_still_releases_the_created_sandbox(monkeypatch):
    fleet = Fleet()

    def fail(*args, **kwargs):
        raise RuntimeError("gateway failed")

    monkeypatch.setattr(workloads, "request", fail)
    with pytest.raises(RuntimeError, match="gateway failed"):
        workloads.make(fleet, SimpleNamespace(write=lambda *args, **kwargs: None), "web", 1, workers=1)
    assert fleet.deleted == ["created"]


def test_cleanup_refusal_records_the_id_for_recovery(monkeypatch):
    fleet = Fleet(False)
    fleet.delete = lambda sb: (_ for _ in ()).throw(RuntimeError("delete refused"))
    events = []
    workloads.make(fleet, SimpleNamespace(write=lambda kind, **row: events.append((kind, row))), "web", 1, workers=1)
    assert ("cleanup_failed", {"id": "created", "error": "delete refused"}) in events


def test_batch_exception_releases_successful_siblings_too(monkeypatch):
    fleet = Fleet()
    ids = iter(["successful", "failed"])
    fleet.create = lambda _: ({"id": next(ids), "node_id": "node"}, 201, None, 0.1)

    def request(_fleet, sandbox, **kwargs):
        if sandbox["id"] == "failed":
            raise RuntimeError("second sandbox failed")
        return 200, 0.1, None

    monkeypatch.setattr(workloads, "request", request)
    with pytest.raises(RuntimeError, match="second sandbox failed"):
        workloads.make(fleet, SimpleNamespace(write=lambda *args, **kwargs: None), "web", 2, workers=1)
    assert sorted(fleet.deleted) == ["failed", "successful"]


@pytest.mark.parametrize("status", [204, 404, 503])
def test_real_delete_reports_refusals(status):
    fleet = workloads.Fleet.__new__(workloads.Fleet)
    fleet.c = SimpleNamespace(call=lambda *args: (status, {"error": "unavailable"}, 0))
    if status == 503:
        with pytest.raises(RuntimeError, match="could not delete sandbox created"):
            fleet.delete({"id": "created"})
    else:
        fleet.delete({"id": "created"})
