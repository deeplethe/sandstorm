"""MCP server for Sandstorm sandboxes.

Wraps a Sandstorm master's HTTP API (docs/API.md) as MCP tools, so any
MCP-aware client (Claude Desktop, Claude Code, etc.) can use sandstorm as
a code-execution backend.

Config via environment:
- SANDSTORM_URL    — master base URL (default: https://127.0.0.1:8080)
- SANDSTORM_TOKEN  — the master's API token
- SANDSTORM_CA     — PEM bundle to verify an https:// master, usually its
                     pki/ca.pem. A master signs its certificate with a CA of
                     its own, so the public trust store cannot verify it.
                     There is deliberately no way to turn verification off:
                     an unverified control plane carries the API token and
                     every command run inside a sandbox.

Run:
    sandstorm-mcp                       # stdio transport, the MCP default

The server is stateless: each tool call hits the master fresh. The master
owns sandbox state.
"""

from __future__ import annotations

import os
import math
import ssl
import time
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP

SANDSTORM_URL = os.environ.get("SANDSTORM_URL", "https://127.0.0.1:8080").rstrip("/")
SANDSTORM_TOKEN = os.environ.get("SANDSTORM_TOKEN", "").strip()
SANDSTORM_CA = os.environ.get("SANDSTORM_CA") or None
HTTP_TIMEOUT = float(os.environ.get("SANDSTORM_HTTP_TIMEOUT", "60"))

# The master answers 504 when a node takes longer than 180 s to branch.
BRANCH_TIMEOUT = 185.0
# The master stops retrying a sandbox that has failed to start this many
# times (MAX_FAILURES in master/api.rs), so waiting longer is futile.
MAX_START_FAILURES = 5

mcp = FastMCP("sandstorm")


def _ssl_context() -> ssl.SSLContext | None:
    if not SANDSTORM_URL.lower().startswith("https://"):
        return None
    # As the Python SDK's Controller. A context rather than verify=<path>,
    # which httpx deprecated, and cafile= replaces the default trust store
    # rather than adding to it, which is what we want: the master's CA is
    # the only issuer that should be able to sign for it.
    return ssl.create_default_context(cafile=SANDSTORM_CA)


# Built once: loading a PEM per tool call is wasted work.
# A bad SANDSTORM_CA stops the server here.
SSL_CONTEXT = _ssl_context()


def _headers(sandbox_token: str | None = None) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if SANDSTORM_TOKEN:
        h["Authorization"] = f"Bearer {SANDSTORM_TOKEN}"
    if sandbox_token is not None:
        h["x-sandstorm-sandbox-token"] = sandbox_token
    return h


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return body["error"]
    if isinstance(body, str):
        return body
    return ""


def _raise_for_status(response: httpx.Response) -> None:
    """Raise as httpx does, but keep the master's error message on it.

    FastMCP shows a tool failure as str(exception), and httpx's
    HTTPStatusError contains only the status line and URL. The API puts why
    it refused in {"error": "..."}, so without that text an agent sees a
    status and has to guess the cause.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        detail = _error_detail(error.response)
        if not detail:
            raise
        first, newline, rest = str(error).partition("\n")
        message = f"{first}: {detail}" + (newline + rest if newline else "")
        raise httpx.HTTPStatusError(
            message, request=error.request, response=error.response,
        ) from error


def _client(sandbox_token: str | None = None, timeout: float = HTTP_TIMEOUT) -> httpx.Client:
    return httpx.Client(
        base_url=SANDSTORM_URL,
        headers=_headers(sandbox_token),
        timeout=max(timeout, HTTP_TIMEOUT),
        verify=SSL_CONTEXT if SSL_CONTEXT is not None else True,
    )


def _command_timeout(timeout_secs: float) -> float:
    """How long to wait for a command the sandbox may run for this long.

    The master gives the node timeout_secs plus 20 s and then answers 504, so
    waiting a little longer gets its answer rather than our own.
    """
    return timeout_secs + 25


def _wait_until_running(c: httpx.Client, sandbox_id: str, deadline: float) -> dict[str, Any]:
    """Block until a node reports this sandbox running, and return it.

    The master answers a create before any node has acted on it, and an exec
    that arrives first fails. A node reports the address only for a sandbox
    with processes, so that is the signal. ping is not: its ok also needs
    something listening inside.
    """
    pause = 0.05
    reason = "no reason recorded"
    timeout_cause = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            r = c.get(f"/v1/sandboxes/{quote(sandbox_id, safe='')}", timeout=min(HTTP_TIMEOUT, remaining))
        except httpx.TimeoutException as exc:
            if time.monotonic() < deadline:
                raise
            timeout_cause = exc
            break
        _raise_for_status(r)
        if time.monotonic() >= deadline:
            break
        seen = r.json()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if seen.get("ip"):
            return seen
        reason = seen.get("last_error") or "no reason recorded"
        if seen.get("error_attempts", 0) >= MAX_START_FAILURES:
            raise RuntimeError(f"sandbox {sandbox_id} failed to start: {reason}")
        time.sleep(min(pause, remaining))
        pause = min(pause * 2, 1.0)

    raise RuntimeError(
        f"sandbox {sandbox_id} did not start in time; last error: {reason}"
    ) from timeout_cause


@mcp.tool()
def list_templates() -> list[str]:
    """List the registered templates, which spawn_sandboxes can start from."""
    with _client() as c:
        r = c.get("/v1/templates")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def list_snapshots() -> list[dict[str, Any]]:
    """List snapshot tags, which spawn_sandboxes can fork from.

    A tag is a checkpoint made by branch_sandbox, so a new deployment has
    none. Returns Snapshot objects: tag, node_id, template, from_sandbox,
    dir, size_bytes, created_at.
    """
    with _client() as c:
        r = c.get("/v1/snapshots")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def get_snapshot(tag: str) -> dict[str, Any]:
    """Read one snapshot, including how many sandboxes still depend on it.

    The children count explains why delete_snapshot refuses a tag in use.
    It is a current observation; another caller may create a child later.
    """
    with _client() as c:
        r = c.get(f"/v1/snapshots/{quote(tag, safe='')}/info")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def delete_snapshot(tag: str) -> dict[str, Any]:
    """Delete a snapshot tag. Refused with 409 while sandboxes are forked from it."""
    with _client() as c:
        r = c.delete(f"/v1/snapshots/{quote(tag, safe='')}")
        _raise_for_status(r)
        return {"tag": tag, "deleted": True}


@mcp.tool()
def spawn_sandboxes(
    template: str | None = None,
    snapshot_tag: str | None = None,
    n: int = 1,
    memory_limit_mib: int | None = None,
    start_timeout_secs: float = 60,
) -> list[dict[str, Any]]:
    """Start N sandboxes from a template, or fork them from a snapshot tag.

    Waits until each one is running, so it can be used straight away.

    Args:
        template: Template to start from (see list_templates). Give this or
            snapshot_tag, not both.
        snapshot_tag: Tag to fork from (see list_snapshots).
        n: Number of sandboxes, 1..256.
        memory_limit_mib: Memory ceiling for each, overriding the template's.
            Leave unset to use the template's.
        start_timeout_secs: How long to wait for all of them to start.

    Returns the Sandbox objects (one per child). Retain each one's token for
    exec_command, eval_code, ping_sandbox, and wait_for_text: only this
    response carries it. If any fails to start, all are removed and this
    raises with the reason.
    """
    if (template is None) == (snapshot_tag is None):
        raise ValueError("give a template or a snapshot_tag, not both or neither")
    if not math.isfinite(start_timeout_secs) or start_timeout_secs < 0:
        raise ValueError("start_timeout_secs must be finite and non-negative")
    body: dict[str, Any] = {"n": n}
    if template is not None:
        body["template"] = template
    if snapshot_tag is not None:
        body["snapshot_tag"] = snapshot_tag
    if memory_limit_mib is not None:
        body["memory_limit_mib"] = memory_limit_mib
    with _client() as c:
        r = c.post("/v1/sandboxes", json=body)
        _raise_for_status(r)
        created = r.json()
        deadline = time.monotonic() + start_timeout_secs
        try:
            # The read has no token, so keep the create response's.
            return [{**s, **_wait_until_running(c, s["id"], deadline)} for s in created]
        except BaseException:
            # Their tokens exist only here, so nothing could reach them later.
            for s in created:
                try:
                    c.delete(f"/v1/sandboxes/{quote(s['id'], safe='')}")
                except httpx.HTTPError:
                    pass  # Keep the original error.
            raise


@mcp.tool()
def touch_sandbox(sandbox_id: str) -> dict[str, Any]:
    """Mark a sandbox used, which brings it back to hot.

    branch_sandbox needs a hot sandbox and answers 409 otherwise, and an idle
    one is moved to a colder tier.
    """
    with _client() as c:
        r = c.post(f"/v1/sandboxes/{quote(sandbox_id, safe='')}/touch")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def branch_sandbox(sandbox_id: str, tag: str) -> dict[str, Any]:
    """Checkpoint a running sandbox into a new snapshot tag.

    The parent keeps running, after a short pause. Any later spawn_sandboxes
    call can use the tag as its snapshot_tag, to fan out N children that all
    inherit the source's exact state at branch time.

    This is sandstorm's core primitive.

    Args:
        sandbox_id: Id of the source sandbox (see list_sandboxes). It must be
            hot; touch_sandbox wakes it.
        tag: Name for the new snapshot: no slashes, no leading dots.

    Returns a Snapshot: tag, node_id, template, from_sandbox, dir,
    size_bytes, created_at.
    """
    with _client(timeout=BRANCH_TIMEOUT) as c:
        r = c.post(f"/v1/sandboxes/{quote(sandbox_id, safe='')}/branch", json={"tag": tag})
        _raise_for_status(r)
        return r.json()


# Return the match as the command's exit status and keep stdout for the
# excerpt. grep treats a multiline pattern as separate alternatives, so
# use a rolling window of whole lines for that case or when grep is absent.
_POLL_LOG = """\
path=$1
marker=$2
[ -f "$path" ] && [ -r "$path" ] || exit 1
newline='
'
contains_marker() {
    case "$marker" in
        '') return 0 ;;
        *"$newline"*) ;;
        *)
            if command -v grep >/dev/null 2>&1; then
                LC_ALL=C grep -Fq -e "$marker"
                return
            fi
            ;;
    esac

    lines=1
    rest=$marker
    while [ "${rest#*"$newline"}" != "$rest" ]; do
        rest=${rest#*"$newline"}
        lines=$((lines + 1))
    done
    window=
    count=0
    while :; do
        if IFS= read -r line; then
            line=$line$newline
        elif [ -z "$line" ]; then
            break
        fi
        window=$window$line
        case "$window" in *"$marker"*) return 0 ;; esac
        count=$((count + 1))
        if [ "$count" -eq "$lines" ]; then
            window=${window#*"$newline"}
            count=$((count - 1))
        fi
    done
    return 1
}

found=1
contains_marker 2>/dev/null < "$path" && found=0
tail -c 256 2>/dev/null < "$path"
exit "$found"
"""


@mcp.tool()
def wait_for_text(
    sandbox_id: str,
    path: str,
    marker: str,
    timeout_secs: float = 60,
    poll_interval_ms: int = 200,
    sandbox_token: str | None = None,
) -> dict[str, Any]:
    """Poll a file inside a sandbox until it contains a marker string.

    Common pattern: agent writes its progress to a stdout log inside
    the guest; the orchestrator (you, the MCP client) polls until a
    marker like "READY_TO_BRANCH" appears, then triggers branch.
    Avoids busy-waiting from outside the master's exec round-trip.

    Args:
        sandbox_id: Target sandbox.
        path: Absolute path inside the guest of the file to poll.
        marker: Literal substring to find anywhere in the file.
        timeout_secs: Max wall-clock seconds to wait. Default 60.
        poll_interval_ms: How often to re-check. Default 200 ms.
        sandbox_token: Token from the creation response; required by v0.6.

    Returns: {"found": bool, "elapsed_ms": int, "last_excerpt": str}.
    last_excerpt contains up to the last 256 bytes of the file for context.
    A file that has not been created yet is treated as a miss.
    """
    if "\0" in marker:
        raise ValueError("marker must not contain a NUL byte")
    if not math.isfinite(timeout_secs) or timeout_secs < 0:
        raise ValueError("timeout_secs must be finite and non-negative")
    if not math.isfinite(poll_interval_ms) or poll_interval_ms < 0:
        raise ValueError("poll_interval_ms must be finite and non-negative")
    last_excerpt = ""
    started = time.monotonic()
    deadline = started + timeout_secs
    with _client(sandbox_token) as c:
        while time.monotonic() < deadline:
            # Reuse the connection while searching for the marker in the guest.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                r = c.post(
                    f"/v1/sandboxes/{quote(sandbox_id, safe='')}/exec",
                    json={
                        "args": ["sh", "-c", _POLL_LOG, "wait_for_text", path, marker],
                        "timeout_secs": min(5, max(1, math.ceil(remaining))),
                    },
                    timeout=min(HTTP_TIMEOUT, remaining),
                )
            except httpx.TimeoutException:
                if time.monotonic() < deadline:
                    raise
                break
            _raise_for_status(r)
            result = r.json()
            last_excerpt = result.get("stdout", "") or ""
            if time.monotonic() >= deadline:
                break
            if result.get("exit_code") == 0:
                return {
                    "found": True,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "last_excerpt": last_excerpt[-256:],
                }
            time.sleep(min(poll_interval_ms / 1000, max(0, deadline - time.monotonic())))
    return {
        "found": False,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "last_excerpt": last_excerpt[-256:],
    }


@mcp.tool()
def list_sandboxes() -> list[dict[str, Any]]:
    """List every sandbox, on whichever tier it is. Tokens are not included."""
    with _client() as c:
        r = c.get("/v1/sandboxes")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def get_sandbox(sandbox_id: str) -> dict[str, Any]:
    """Fetch metadata about one sandbox by id. Its token is not included."""
    with _client() as c:
        r = c.get(f"/v1/sandboxes/{quote(sandbox_id, safe='')}")
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def kill_sandbox(sandbox_id: str) -> dict[str, Any]:
    """Delete one sandbox, on whichever tier it is."""
    with _client() as c:
        r = c.delete(f"/v1/sandboxes/{quote(sandbox_id, safe='')}")
        _raise_for_status(r)
        return {"id": sandbox_id, "killed": True}


@mcp.tool()
def exec_command(
    sandbox_id: str,
    args: list[str],
    timeout_secs: int = 30,
    sandbox_token: str | None = None,
) -> dict[str, Any]:
    """Run a subprocess inside a sandbox.

    Example:
        exec_command("sb-abc-0000", ["python3", "-c", "print(2+2)"],
                     sandbox_token="<token-from-creation>")

    sandbox_token: Token from the creation response; required by v0.6.

    Returns: {stdout, stderr, exit_code}.
    """
    body = {"args": args, "timeout_secs": timeout_secs}
    with _client(sandbox_token, _command_timeout(timeout_secs)) as c:
        r = c.post(f"/v1/sandboxes/{quote(sandbox_id, safe='')}/exec", json=body)
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def eval_code(
    sandbox_id: str,
    code: str,
    sandbox_token: str | None = None,
    timeout_secs: int = 30,
) -> dict[str, Any]:
    """Run a code snippet in a sandbox and return what it printed.

    The snippet runs with the template's eval_argv, python3 -c by default, in
    a fresh process. Only printed output comes back, so use print(2+2), not a
    bare expression.

    sandbox_token: Token from the creation response; required by v0.6.

    Returns: {result, exit_code}, or {error, exit_code} if it failed.
    """
    body = {"code": code, "timeout_secs": timeout_secs}
    with _client(sandbox_token, _command_timeout(timeout_secs)) as c:
        r = c.post(f"/v1/sandboxes/{quote(sandbox_id, safe='')}/eval", json=body)
        _raise_for_status(r)
        return r.json()


@mcp.tool()
def ping_sandbox(sandbox_id: str, sandbox_token: str | None = None) -> dict[str, Any]:
    """Check a sandbox answers.

    sandbox_token: Token from the creation response; required by v0.6.

    Returns: {ok, tier, guest_addr, latency_ms}. ok says whether something
    accepts connections on the sandbox's port, so it stays false in a running
    sandbox that serves nothing.
    """
    with _client(sandbox_token) as c:
        r = c.post(f"/v1/sandboxes/{quote(sandbox_id, safe='')}/ping")
        _raise_for_status(r)
        return r.json()


def main() -> None:
    """Entrypoint for the `sandstorm-mcp` console script."""
    mcp.run()


if __name__ == "__main__":
    main()
