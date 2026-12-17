"""Reading a broken HTTP error body must not retain its response stream."""
import io
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from sandstorm import Controller, ControllerError


@pytest.mark.parametrize("fails", [False, True])
def test_http_error_response_is_closed_even_if_its_body_read_fails(fails):
    class Body(io.BytesIO):
        def read(self, *args):
            if fails:
                raise TimeoutError("error body stalled")
            return super().read(*args)

    body = Body(b'{"error":"unavailable"}')
    error = HTTPError("http://master.invalid/v1/templates", 503, "Unavailable", {}, body)

    def open_request(*_args, **_kwargs):
        raise error

    controller = Controller(base_url="http://master.invalid")
    controller._opener = SimpleNamespace(open=open_request)
    try:
        with pytest.raises(TimeoutError if fails else ControllerError) as raised:
            controller.list_templates()
        if not fails:
            assert raised.value.status == 503
            assert raised.value.body == {"error": "unavailable"}
        assert body.closed
    finally:
        body.close()
