"""Read a snapshot's child count before deciding whether it can be deleted."""
from urllib.parse import quote

import pytest

from sandstorm import ControllerError
from test_sandbox import master, controller  # noqa: F401


@pytest.mark.parametrize("tag", ["checkpoint", "checkpoint#draft", "检查点%one"])
def test_snapshot_details_preserve_the_requested_tag_and_child_count(master, controller, tag):
    detail = {"tag": tag, "children": 3, "size_bytes": 8192, "node_id": "node-a"}
    expected = f"/v1/snapshots/{quote(tag, safe='')}/info"
    master.answer = lambda method, path, body, headers: (200, detail) if path == expected else (404, {})
    assert controller.get_snapshot(tag) == detail
    assert master.seen("GET", "/info")[0][1] == expected


def test_missing_snapshot_retains_the_master_error(master, controller):
    master.answer = lambda *args: (404, {"error": "no snapshot gone"})
    with pytest.raises(ControllerError) as raised:
        controller.get_snapshot("gone")
    assert raised.value.status == 404
    assert raised.value.body == {"error": "no snapshot gone"}
