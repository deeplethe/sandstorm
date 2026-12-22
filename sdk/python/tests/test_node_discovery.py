"""Discover a usable placement target without leaving the SDK."""
from sandstorm import Sandbox
from test_sandbox import master, controller  # noqa: F401


def test_node_discovery_can_drive_explicit_placement(master, controller):
    nodes = [
        {"id": "full", "pool": "a", "connected": True, "not_admitting": "at capacity"},
        {"id": "offline", "pool": "a", "connected": False},
        {"id": "ready", "pool": "b", "connected": True, "free_mib": 2048},
    ]
    original = master.answer
    master.answer = lambda method, path, body, headers: (200, nodes) if path == "/v1/nodes" \
        else original(method, path, body, headers)
    discovered = controller.list_nodes()
    assert discovered == nodes
    target = next(node for node in discovered if node["connected"] and not node.get("not_admitting"))
    with Sandbox("py", node_id=target["id"], pool=target["pool"], controller=controller):
        assert master.seen("POST", "/v1/sandboxes")[0][2]["node_id"] == "ready"


def test_an_empty_fleet_is_returned_without_synthetic_nodes(master, controller):
    master.answer = lambda *args: (200, [])
    assert controller.list_nodes() == []
