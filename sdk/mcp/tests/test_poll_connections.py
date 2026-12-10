"""Repeated log polls should share one authenticated keep-alive connection."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import httpx

from sandstorm_mcp import server


def test_log_polls_reuse_their_connection(monkeypatch):
    peers, tokens = [], []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            peers.append(self.client_address)
            tokens.append(self.headers.get("x-sandstorm-sandbox-token"))
            body = json.dumps({"stdout": "ready", "exit_code": 0 if len(peers) == 3 else 1}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        monkeypatch.setattr(server, "SANDSTORM_URL", f"http://127.0.0.1:{httpd.server_port}")
        monkeypatch.setattr(server, "SSL_CONTEXT", None)
        client = httpx.Client
        monkeypatch.setattr(server.httpx, "Client", lambda **kwargs: client(**kwargs, trust_env=False))
        try:
            result = server.wait_for_text("one", "/log", "ready", timeout_secs=2,
                                          poll_interval_ms=0, sandbox_token="sandbox-secret")
        finally:
            httpd.shutdown()
            thread.join()
    assert result["found"] is True
    assert len(peers) == 3
    assert len(set(peers)) == 1
    assert tokens == ["sandbox-secret"] * 3
