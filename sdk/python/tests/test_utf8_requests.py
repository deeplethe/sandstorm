"""Unicode code and command input need not be expanded to ASCII escapes."""
import io
import json
from types import SimpleNamespace

import pytest

from sandstorm import Controller


@pytest.mark.parametrize("operation", ["exec", "eval"])
def test_multilingual_input_is_sent_as_compact_utf8(operation):
    controller = Controller(base_url="http://master.invalid")
    sent = []

    def open_request(request, **_kwargs):
        sent.append(request.data)
        return io.BytesIO(b'{}')

    controller._opener = SimpleNamespace(open=open_request)
    text = "你好😀" * 1000
    if operation == "exec":
        controller.exec_command("one", ["echo", text])
    else:
        controller.eval_code("one", text)
    body = json.loads(sent[0])
    assert (body["args"][1] if operation == "exec" else body["code"]) == text
    assert len(sent[0]) < len(json.dumps(body).encode()) / 2


def test_isolated_surrogates_still_round_trip():
    controller = Controller(base_url="http://master.invalid")
    sent = []

    def open_request(request, **_kwargs):
        sent.append(request.data)
        return io.BytesIO(b'{}')

    controller._opener = SimpleNamespace(open=open_request)
    controller.exec_command("one", ["echo", "name-\udcff"])
    assert json.loads(sent[0])["args"][1] == "name-\udcff"
