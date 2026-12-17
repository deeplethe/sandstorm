"""Image registration answers before nodes finish pulling the image."""
import pytest

from sandstorm import ControllerError
from test_sandbox import master, controller  # noqa: F401


def test_import_then_read_each_nodes_progress(master, controller):
    progress = [{"name": "worker", "image": "python:3.12", "ready": True, "nodes": [
        {"node_id": "a", "state": "ready"},
        {"node_id": "b", "state": "failed", "error": "registry unavailable"},
    ]}]
    master.answer = lambda method, path, body, headers: (202, {"name": body["name"], "image": body["image"]}) \
        if method == "POST" else (200, progress)
    assert controller.pull_template("worker", "python:3.12") == {"name": "worker", "image": "python:3.12"}
    assert master.seen("POST", "/from-image")[0][2] == {"name": "worker", "image": "python:3.12"}
    assert controller.list_template_pulls() == progress


def test_import_preserves_explicit_overrides(master, controller):
    master.answer = lambda *args: (202, {})
    controller.pull_template("worker", "python:3.12", memory_max_mib=1024,
                             args=["python3", "-m", "http.server"], env=[], port=8080)
    assert master.seen("POST", "/from-image")[0][2] == {
        "name": "worker", "image": "python:3.12", "memory_max_mib": 1024,
        "args": ["python3", "-m", "http.server"], "env": [], "port": 8080,
    }


def test_an_existing_non_image_template_conflict_is_not_hidden(master, controller):
    master.answer = lambda *args: (409, {"error": "template already exists, from something else"})
    with pytest.raises(ControllerError) as raised:
        controller.pull_template("worker", "python:3.12")
    assert raised.value.status == 409
