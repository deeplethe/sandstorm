"""An upstream/proxy error body must not hide its HTTP status."""
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading

import pytest
from sandstorm import Controller, ControllerError

spec = importlib.util.spec_from_file_location("benchmark_error_encoding", Path(__file__).parents[3] / "bench/fleet/loadtest.py")
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


@pytest.mark.parametrize("raw,expected", [(b"proxy: \xff unavailable", "proxy: \ufffd unavailable"), (b'{"error":"\xff"}', '{"error":"\ufffd"}'), (b'{"error":"unavailable"}', {"error": "unavailable"})])
@pytest.mark.parametrize("client_kind", ["sdk", "benchmark"])
def test_non_utf8_http_errors_keep_the_original_status(raw, expected, client_kind):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(502)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            if client_kind == "sdk":
                with pytest.raises(ControllerError) as error:
                    Controller(base_url=url).list_templates()
                assert (error.value.status, error.value.body) == (502, expected)
            else:
                status, body, _ = benchmark.Client(url, "", None, 1).call("GET", "/v1/templates")
                assert (status, body) == (502, expected)
        finally:
            server.shutdown()
            thread.join()
