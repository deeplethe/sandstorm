"""Sandbox against a stand-in master.

No daemon or CLI needed: `FakeMaster` is a small HTTP server in this process
that answers the way `crates/sandstorm-core/src/master/api.rs` does, including
creating a sandbox before any node has started it, and refusing exec, eval
and ping without that sandbox's token.
"""
import json
import http.client
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

import sandstorm
import sandstorm.sandbox
from sandstorm import Controller, ControllerError, Sandbox
from sandstorm.controller import SANDBOX_TOKEN_HEADER

API_TOKEN = "api-secret"


class FakeMaster:
    """One sandbox id per create; `reports_until_running` polls to come up."""

    def __init__(self):
        self.requests = []
        self.sandboxes = {}
        self.snapshots = set()
        self.reports_until_running = 0
        self.last_error = None
        self.error_attempts = 0
        self.exec_delay = 0.0
        self.eval_reply = {"result": "4\n", "exit_code": 0}
        master = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, status, body=None):
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                master.requests.append((self.command, self.path, body, self.headers))
                if self.headers.get("Authorization") != f"Bearer {API_TOKEN}":
                    return self._reply(401, {"error": "bad bearer token"})
                self._reply(*master.answer(self.command, self.path, body, self.headers))

            do_GET = do_POST = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(
            target=self.server.serve_forever, args=(0.01,), daemon=True
        ).start()

    def answer(self, method, path, body, headers):
        parts = urlsplit(path).path.split("/")[2:]
        if method == "POST" and parts == ["sandboxes"]:
            return self.create(body)
        if method == "GET" and parts == ["templates"]:
            return 200, ["python"]
        if method == "GET" and parts == ["snapshots"]:
            return 200, [{"tag": tag} for tag in sorted(self.snapshots)]
        if method == "DELETE" and len(parts) == 2 and parts[0] == "snapshots":
            tag = unquote(parts[1])
            if tag not in self.snapshots:
                return 404, {"error": f"no snapshot {tag}"}
            self.snapshots.remove(tag)
            return 204, None
        sandbox_id = parts[1]
        sb = self.sandboxes.get(sandbox_id)
        if sb is None:
            return 404, {"error": "no such sandbox"}
        if method == "GET":
            return 200, self.view(sb)
        if method == "DELETE":
            del self.sandboxes[sandbox_id]
            return 204, None
        if parts[2] == "touch":
            sb["tier"] = "hot"
            return 200, self.view(sb)
        if parts[2] == "tier":
            if body["tier"] not in ("hot", "frozen", "snapshot", "detached"):
                return 400, {"error": "invalid tier"}
            sb["tier"] = body["tier"]
            return 200, self.view(sb)
        if parts[2] == "retry":
            self.error_attempts = 0
            return 200, self.view(sb)
        if parts[2] == "branch":
            return 201, {"tag": body["tag"], "from_sandbox": sandbox_id}
        if headers.get(SANDBOX_TOKEN_HEADER) != sb["token"]:
            return 403, {"error": "this sandbox requires its own access token"}
        if parts[2] == "exec":
            time.sleep(self.exec_delay)
            return 200, {"stdout": "ok\n", "stderr": "", "exit_code": 0}
        if parts[2] == "eval":
            return 200, self.eval_reply
        return 200, {"ok": True, "tier": "hot", "guest_addr": "10.86.0.2:8080", "latency_ms": 1}

    def create(self, body):
        if ("template" in body) == ("snapshot_tag" in body):
            return 400, {"error": "one of template or snapshot_tag is required"}
        n = len(self.sandboxes) + 1
        sb = {"id": f"sb-{n}", "token": f"token-{n}", "reports": 0, "tier": "hot"}
        self.sandboxes[sb["id"]] = sb
        # As the master does: the token only here, and no address yet.
        return 201, {"id": sb["id"], "token": sb["token"], "tier": "hot"}

    def view(self, sb):
        sb["reports"] += 1
        seen = {"id": sb["id"], "tier": sb["tier"], "error_attempts": self.error_attempts}
        if self.last_error:
            seen["last_error"] = self.last_error
        if self.reports_until_running is not None and sb["reports"] > self.reports_until_running:
            seen["ip"] = "10.86.0.2"
            seen["guest_addr"] = "10.86.0.2:8080"
        return seen

    def seen(self, method, suffix=""):
        return [r for r in self.requests if r[0] == method and r[1].endswith(suffix)]


@pytest.fixture
def master():
    m = FakeMaster()
    yield m
    m.server.shutdown()
    m.server.server_close()


@pytest.fixture
def controller(master):
    return Controller(base_url=master.url, token=API_TOKEN)


@pytest.fixture(autouse=True)
def no_defaults(monkeypatch):
    monkeypatch.delenv("SANDSTORM_TEMPLATE", raising=False)
    monkeypatch.delenv("SANDSTORM_TAG", raising=False)


# ---- the package ------------------------------------------------------------


def test_the_default_address_is_where_a_master_listens(monkeypatch):
    monkeypatch.delenv("SANDSTORM_URL", raising=False)
    monkeypatch.delenv("SANDSTORM_CA", raising=False)
    assert Controller().base_url == "https://127.0.0.1:8080"


def test_the_package_reports_the_version_it_is_published_as():
    pyproject = Path(__file__).parent.parent / "pyproject.toml"
    version = re.search(r'^version = "(.+)"$', pyproject.read_text(), re.MULTILINE)
    assert sandstorm.__version__ == version.group(1)


# ---- creating ---------------------------------------------------------------


def test_creates_from_a_template_with_no_cli_on_path(master, controller, monkeypatch):
    monkeypatch.setenv("PATH", "")
    sb = Sandbox("py", controller=controller)
    assert (sb.id, sb.sandbox_id, sb.token) == ("sb-1", "sb-1", "token-1")
    _, _, body, headers = master.seen("POST", "/v1/sandboxes")[0]
    # No `n`: that selects the v0.5 list response.
    assert body == {"template": "py"}
    assert headers.get(SANDBOX_TOKEN_HEADER) is None


def test_creates_from_a_tag(master, controller):
    Sandbox(tag="checkpoint-1", memory_limit_mib=256, controller=controller)
    assert master.seen("POST", "/v1/sandboxes")[0][2] == {
        "snapshot_tag": "checkpoint-1",
        "memory_limit_mib": 256,
    }


def test_create_is_an_alias(controller):
    assert Sandbox.create("py", controller=controller).id == "sb-1"


@pytest.mark.parametrize(
    ("variable", "field"),
    [("SANDSTORM_TEMPLATE", "template"), ("SANDSTORM_TAG", "snapshot_tag")],
)
def test_defaults_come_from_the_environment(master, controller, monkeypatch, variable, field):
    monkeypatch.setenv(variable, "from-env")
    Sandbox(controller=controller)
    assert master.seen("POST", "/v1/sandboxes")[0][2] == {field: "from-env"}


def test_an_explicit_source_beats_the_environment(master, controller, monkeypatch):
    monkeypatch.setenv("SANDSTORM_TEMPLATE", "from-env")
    Sandbox(tag="explicit", controller=controller)
    assert master.seen("POST", "/v1/sandboxes")[0][2] == {"snapshot_tag": "explicit"}


def test_needs_a_template_or_a_tag(master, controller):
    with pytest.raises(ValueError, match="template or a tag"):
        Sandbox(controller=controller)
    with pytest.raises(ValueError, match="template or a tag"):
        Sandbox("py", tag="t", controller=controller)
    assert master.requests == []


def test_a_refused_create_raises_with_the_masters_status(master, controller):
    master.create = lambda body: (404, {"error": "no snapshot gone"})
    with pytest.raises(ControllerError) as e:
        Sandbox(tag="gone", controller=controller)
    assert e.value.status == 404


# ---- waiting for it to start ------------------------------------------------


def test_waits_for_a_node_to_report_it_running(master, controller):
    master.reports_until_running = 2
    sb = Sandbox("py", controller=controller)
    assert len(master.seen("GET", "/v1/sandboxes/sb-1")) == 3
    # What it learned is merged in, and the token survives the merge.
    assert sb.info["guest_addr"] == "10.86.0.2:8080"
    assert sb.info["token"] == "token-1"


def test_a_start_the_master_gave_up_on_is_reported_and_removed(master, controller):
    master.reports_until_running = None
    master.error_attempts = 5
    master.last_error = "runsc: no such template"
    with pytest.raises(RuntimeError, match="failed to start: runsc: no such template"):
        Sandbox("py", start_timeout=30, controller=controller)
    assert master.sandboxes == {}


def test_a_start_that_never_finishes_times_out_and_is_removed(master, controller):
    master.reports_until_running = None
    master.last_error = "still pulling"
    with pytest.raises(RuntimeError, match="did not start.*still pulling"):
        Sandbox("py", start_timeout=0.2, controller=controller)
    assert master.sandboxes == {}


@pytest.fixture
def readiness_clock(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(sandstorm.sandbox, "time", clock)
    return clock


@pytest.mark.parametrize("create", [True, False], ids=["create", "connect"])
def test_ready_response_after_deadline_is_rejected(
    master, controller, readiness_clock, monkeypatch, create
):
    urlopen = controller._opener.open

    def late_status(request, **kwargs):
        reply = urlopen(request, **kwargs)
        if request.get_method() == "GET":
            readiness_clock.now = 0.2
        return reply

    monkeypatch.setattr(controller._opener, "open", late_status)
    existing = controller.create_sandbox(template="py")
    if create:
        with pytest.raises(RuntimeError, match="did not start"):
            Sandbox("py", controller=controller, start_timeout=0.1)
        assert [request[1] for request in master.seen("DELETE")] == ["/v1/sandboxes/sb-2"]
    else:
        with pytest.raises(RuntimeError, match="did not start"):
            Sandbox.connect(
                existing["id"], existing["token"], controller=controller, start_timeout=0.1
            )
        assert master.seen("DELETE") == []
    assert list(master.sandboxes) == [existing["id"]]


def test_status_requests_and_backoff_use_remaining_budget(
    master, controller, readiness_clock, monkeypatch
):
    master.reports_until_running = None
    controller.timeout = 0.09
    urlopen = controller._opener.open
    status_timeouts = []

    def observe_status(request, **kwargs):
        if request.get_method() == "GET":
            status_timeouts.append(kwargs["timeout"])
        return urlopen(request, **kwargs)

    monkeypatch.setattr(controller._opener, "open", observe_status)
    with pytest.raises(RuntimeError, match="did not start"):
        Sandbox("py", controller=controller, start_timeout=0.12)

    assert status_timeouts == pytest.approx([0.09, 0.07])
    assert readiness_clock.now == pytest.approx(0.12)
    assert master.sandboxes == {}


@pytest.mark.parametrize("controller_timeout", [0.05, 1.0])
def test_transport_timeout_is_reported_as_start_timeout_only_at_deadline(
    master, controller, readiness_clock, monkeypatch, controller_timeout
):
    controller.timeout = controller_timeout
    urlopen = controller._opener.open

    def time_out(request, **kwargs):
        if request.get_method() == "GET":
            readiness_clock.now += kwargs["timeout"]
            raise urllib.error.URLError(socket.timeout("timed out"))
        return urlopen(request, **kwargs)

    monkeypatch.setattr(controller._opener, "open", time_out)
    if controller_timeout < 0.1:
        with pytest.raises(urllib.error.URLError, match="timed out"):
            Sandbox("py", controller=controller, start_timeout=0.1)
    else:
        with pytest.raises(RuntimeError, match="did not start.*no reason recorded"):
            Sandbox("py", controller=controller, start_timeout=0.1)
    assert master.sandboxes == {}


def test_a_failed_cleanup_keeps_the_start_error(master, controller, monkeypatch):
    master.reports_until_running = None

    def refuse(_id):
        raise ControllerError(500, {"error": "down"}, "url")

    monkeypatch.setattr(controller, "kill_sandbox", refuse)
    with pytest.raises(RuntimeError, match="did not start"):
        Sandbox("py", start_timeout=0.1, controller=controller)


@pytest.mark.parametrize(
    "cleanup_error",
    [json.JSONDecodeError("Expecting value", "not json", 0), http.client.IncompleteRead(b"")],
    ids=["non-json-delete-response", "truncated-delete-response"],
)
def test_a_broken_cleanup_response_keeps_the_start_error(
    master, controller, monkeypatch, cleanup_error
):
    master.reports_until_running = None

    def refuse(_id):
        raise cleanup_error

    monkeypatch.setattr(controller, "kill_sandbox", refuse)
    with pytest.raises(RuntimeError, match="did not start") as error:
        Sandbox("py", start_timeout=0.1, controller=controller)
    assert error.value is not cleanup_error


# ---- the sandbox's token ----------------------------------------------------


def test_exec_eval_and_ping_carry_the_token(master, controller):
    sb = Sandbox("py", controller=controller)
    assert sb.commands.run("true").exit_code == 0
    sb.eval("print(2 + 2)")
    assert sb.ping()["ok"] is True
    for suffix in ("/exec", "/eval", "/ping"):
        assert master.seen("POST", suffix)[0][3].get(SANDBOX_TOKEN_HEADER) == "token-1"


def test_two_sandboxes_keep_their_own_tokens(master, controller):
    a = Sandbox("py", controller=controller)
    b = Sandbox("py", controller=controller)
    a.commands.run("true")
    b.commands.run("true")
    assert [r[3].get(SANDBOX_TOKEN_HEADER) for r in master.seen("POST", "/exec")] == [
        "token-1",
        "token-2",
    ]


def test_the_wrong_token_surfaces_as_a_403(master, controller):
    Sandbox("py", controller=controller)
    sb = Sandbox.connect("sb-1", "not-the-token", controller=controller)
    with pytest.raises(ControllerError) as e:
        sb.commands.run("true")
    assert e.value.status == 403


# ---- commands and eval ------------------------------------------------------


def test_a_string_runs_through_the_shell(master, controller):
    sb = Sandbox("py", controller=controller)
    r = sb.commands.run("echo ok")
    assert (r.stdout, r.stderr, r.exit_code) == ("ok\n", "", 0)
    assert master.seen("POST", "/exec")[0][2] == {
        "args": ["/bin/sh", "-c", "echo ok"],
        "timeout_secs": 30,
    }


def test_a_list_runs_directly_and_the_timeout_overrides(master, controller):
    sb = Sandbox("py", timeout=7, controller=controller)
    sb.commands.run(["echo", "ok"])
    sb.commands.run(("echo", "ok"), timeout=3)
    assert [r[2] for r in master.seen("POST", "/exec")] == [
        {"args": ["echo", "ok"], "timeout_secs": 7},
        {"args": ["echo", "ok"], "timeout_secs": 3},
    ]


def test_a_command_may_outlast_the_controllers_own_timeout(master):
    # Controller.timeout is for quick calls. A command has its own limit.
    master.exec_delay = 0.3
    quick = Controller(base_url=master.url, token=API_TOKEN, timeout=0.1)
    sb = Sandbox("py", controller=quick)
    assert sb.commands.run("sleep 0.3").exit_code == 0


def test_eval_returns_what_the_snippet_printed(master, controller):
    sb = Sandbox("py", timeout=9, controller=controller)
    assert sb.eval("print(2 + 2)") == "4\n"
    assert master.seen("POST", "/eval")[0][2] == {"code": "print(2 + 2)", "timeout_secs": 9}


@pytest.mark.parametrize("message", ["NameError: name 'x' is not defined", ""])
def test_a_failing_snippet_raises(master, controller, message):
    master.eval_reply = {"error": message, "exit_code": 1}
    sb = Sandbox("py", controller=controller)
    with pytest.raises(RuntimeError, match="sandstorm eval"):
        sb.eval("x")


# ---- ending -----------------------------------------------------------------


def test_kill_deletes_it_and_can_be_repeated(master, controller):
    sb = Sandbox("py", controller=controller)
    sb.kill()
    sb.kill()
    assert len(master.seen("DELETE", "/v1/sandboxes/sb-1")) == 1
    assert master.sandboxes == {}


def test_a_with_block_kills_it_even_on_an_error(master, controller):
    with pytest.raises(KeyError):
        with Sandbox("py", controller=controller):
            raise KeyError("boom")
    assert master.sandboxes == {}


# ---- connecting to one that exists -------------------------------------------


def test_connect_drives_an_existing_sandbox(master, controller):
    created = controller.create_sandbox(template="py")
    sb = Sandbox.connect(created["id"], created["token"], controller=controller)
    assert sb.commands.run("true").exit_code == 0
    assert len(master.seen("POST", "/v1/sandboxes")) == 1
    sb.kill()
    assert master.sandboxes == {}


def test_connect_waits_but_does_not_remove_what_it_did_not_create(master, controller):
    master.reports_until_running = None
    created = controller.create_sandbox(template="py")
    with pytest.raises(RuntimeError, match="did not start"):
        Sandbox.connect(
            created["id"], created["token"], start_timeout=0.1, controller=controller
        )
    assert created["id"] in master.sandboxes


def test_connect_to_nothing_raises(controller):
    with pytest.raises(ControllerError) as e:
        Sandbox.connect("sb-none", "t", controller=controller)
    assert e.value.status == 404


# ---- the Controller's own calls ----------------------------------------------


@pytest.mark.parametrize(
    ("tag", "other_tag"),
    [
        ("checkpoint#draft", "checkpoint"),
        ("checkpoint?draft", "checkpoint"),
        ("checkpoint%23draft", "checkpoint#draft"),
        ("周报 #1", "周报"),
        ("checkpoint-draft", "checkpoint"),
    ],
)
def test_delete_snapshot_removes_only_the_requested_tag(master, controller, tag, other_tag):
    master.snapshots.update([tag, other_tag])

    controller.delete_snapshot(tag)

    assert controller.list_snapshots() == [{"tag": other_tag}]


def test_branch_sends_the_tag_and_nothing_else(master, controller):
    sb = controller.create_sandbox(template="python")
    assert controller.branch_sandbox(sb["id"], "checkpoint-1")["tag"] == "checkpoint-1"
    assert master.seen("POST", "/branch")[0][2] == {"tag": "checkpoint-1"}


def test_branch_needs_a_tag(controller):
    with pytest.raises(TypeError):
        controller.branch_sandbox("sb-1")


def test_branch_waits_as_long_as_the_master_may_take(controller, monkeypatch):
    seen = {}

    def request(method, path, body=None, sandbox_token=None, timeout=None):
        seen["timeout"] = timeout

    monkeypatch.setattr(controller, "_request", request)
    controller.branch_sandbox("sb-1", "t")
    assert seen["timeout"] == 185


def test_spawn_sends_only_what_a_master_reads(master, controller):
    controller.spawn_sandboxes("checkpoint-1", n=2, memory_limit_mib=512)
    assert master.seen("POST", "/sandboxes")[0][2] == {
        "snapshot_tag": "checkpoint-1",
        "n": 2,
        "per_child_netns": False,
        "memory_limit_mib": 512,
    }


@pytest.mark.parametrize("removed", ["prewarm", "live_fork", "hugepages"])
def test_what_v0_6_removed_is_not_offered(controller, removed):
    with pytest.raises(TypeError):
        controller.spawn_sandboxes("checkpoint-1", **{removed: True})


def test_templates_and_touch(master, controller):
    assert controller.list_templates() == ["python"]
    sb = controller.create_sandbox(template="python")
    assert controller.touch_sandbox(sb["id"])["tier"] == "hot"


def test_context_preserves_work_error_when_cleanup_also_fails(controller, monkeypatch):
    sb = Sandbox('py', controller=controller)
    original = ValueError('work failed')

    def failed_cleanup():
        raise ControllerError(503, 'cleanup unavailable', 'http://test')

    monkeypatch.setattr(sb, 'kill', failed_cleanup)
    with pytest.raises(ValueError) as error:
        with sb:
            raise original
    assert error.value is original


def test_context_reports_cleanup_error_after_successful_work(controller, monkeypatch):
    sb = Sandbox('py', controller=controller)

    def failed_cleanup():
        raise ControllerError(503, 'cleanup unavailable', 'http://test')

    monkeypatch.setattr(sb, 'kill', failed_cleanup)
    with pytest.raises(ControllerError) as error:
        with sb:
            pass
    assert error.value.status == 503



@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
def test_redirects_cannot_forward_master_or_sandbox_credentials(status):
    received = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        do_POST = do_GET

        def log_message(self, *args):
            pass

    target = ThreadingHTTPServer(('127.0.0.1', 0), Target)
    location = f'http://127.0.0.1:{target.server_port}/stolen'

    class Redirect(Target):
        def do_GET(self):
            self.send_response(status)
            self.send_header('Location', location)
            self.end_headers()

        do_POST = do_GET

    origin = ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
    for server in (target, origin):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        controller = Controller(base_url=f'http://127.0.0.1:{origin.server_port}', token='api-secret')
        with pytest.raises(ControllerError) as error:
            controller.exec_command('a', ['true'], sandbox_token='sandbox-secret')
        assert error.value.status == status
        assert received == []
    finally:
        for server in (origin, target):
            server.shutdown()
            server.server_close()



def test_controller_forwards_placement_and_attachment_options(master, controller):
    controller.create_sandbox(
        template='python', memory_limit_mib=256, sandbox_id='worker',
        node_id='node-a', pool='gpu', backend='gvisor', port=9000, volume='data',
    )
    assert master.seen('POST', '/v1/sandboxes')[0][2] == {
        'template': 'python', 'memory_limit_mib': 256, 'id': 'worker',
        'node_id': 'node-a', 'pool': 'gpu', 'backend': 'gvisor', 'port': 9000, 'volume': 'data',
    }


def test_sandbox_forwards_placement_without_losing_readiness_or_token(master, controller):
    sb = Sandbox('python', controller=controller, node_id='node-a', backend='gvisor', port=9000, volume='data')
    assert master.seen('POST', '/v1/sandboxes')[0][2] == {
        'template': 'python', 'node_id': 'node-a', 'backend': 'gvisor', 'port': 9000, 'volume': 'data',
    }
    assert sb.info['ip'] == '10.86.0.2'
    assert sb.token == 'token-1'



def test_tier_control_and_touch_preserve_the_sandbox_token(master, controller):
    sb = Sandbox('python', controller=controller)
    sb.set_tier('snapshot')
    assert sb.info['tier'] == 'snapshot'
    assert master.seen('POST', '/tier')[0][2] == {'tier': 'snapshot'}
    sb.touch()
    assert sb.info['tier'] == 'hot'
    assert sb.info['token'] == sb.token
    assert sb.commands.run('true').exit_code == 0


def test_retry_clears_a_quarantine(master, controller):
    created = controller.create_sandbox(template='python')
    master.error_attempts = 5
    assert controller.retry_sandbox(created['id'])['error_attempts'] == 0


def test_tier_rejection_keeps_server_error(master, controller):
    sb = Sandbox('python', controller=controller)
    with pytest.raises(ControllerError) as error:
        sb.set_tier('invalid')
    assert error.value.status == 400
    assert sb.info['tier'] == 'hot'



@pytest.mark.parametrize('options, expected', [
    ({}, {}),
    ({'tier': 'frozen', 'node_id': 'node-a', 'query': 'worker & + space', 'failing': True, 'limit': 20, 'offset': 40},
     {'tier': ['frozen'], 'node': ['node-a'], 'q': ['worker & + space'], 'failing': ['true'], 'limit': ['20'], 'offset': ['40']}),
    ({'failing': False, 'limit': 0, 'offset': 0}, {'failing': ['false'], 'limit': ['0'], 'offset': ['0']}),
])
def test_list_sandboxes_sends_server_filters_without_losing_false_or_zero(master, controller, options, expected):
    from urllib.parse import urlsplit, parse_qs

    master.answer = lambda method, path, body, headers: (200, [{'id': 'selected'}])
    assert controller.list_sandboxes(**options) == [{'id': 'selected'}]
    path = master.requests[-1][1]
    assert urlsplit(path).path == '/v1/sandboxes'
    assert parse_qs(urlsplit(path).query) == expected
    if not options:
        assert path == '/v1/sandboxes'



@pytest.mark.parametrize('budget', [float('nan'), float('inf'), float('-inf'), -1])
@pytest.mark.parametrize('connect', [False, True])
def test_invalid_readiness_budget_makes_no_requests(master, controller, budget, connect):
    with pytest.raises(ValueError, match='finite and non-negative'):
        if connect:
            Sandbox.connect('existing', 'token', controller=controller, start_timeout=budget)
        else:
            Sandbox('python', controller=controller, start_timeout=budget)
    assert master.requests == []
