"""Custom sandbox names remain one URL component in every operation."""
from contextlib import nullcontext
from io import BytesIO
from urllib.parse import quote

import pytest

from sandstorm import Controller


@pytest.mark.parametrize("name", ["build #3?debug", "café%ready", "a/b"])
@pytest.mark.parametrize("method,args,suffix", [
    ("get_sandbox", [], ""),
    ("kill_sandbox", [], ""),
    ("touch_sandbox", [], "/touch"),
    ("branch_sandbox", ["saved"], "/branch"),
    ("exec_command", [["true"]], "/exec"),
    ("eval_code", ["print(1)"], "/eval"),
    ("ping_sandbox", [], "/ping"),
])
def test_custom_names_are_encoded(monkeypatch, name, method, args, suffix):
    controller = Controller(base_url="http://master.test")
    requests = []

    def open_request(request, **_kwargs):
        requests.append(request)
        return nullcontext(BytesIO(b"{}"))

    monkeypatch.setattr(controller._opener, "open", open_request)
    getattr(controller, method)(name, *args)
    assert requests[0].full_url == (
        "http://master.test/v1/sandboxes/" + quote(name, safe="") + suffix
    )
