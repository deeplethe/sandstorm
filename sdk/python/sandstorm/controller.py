"""HTTP client for a Sandstorm master's REST API.

The `Controller` class wraps `/v1/snapshots` and `/v1/sandboxes` endpoints
(docs/API.md) so Python agent code can manage snapshots, fork sandboxes,
branch running sandboxes, and tear things down.

`sandstorm.Sandbox` is built on this class: it holds one sandbox and its
token, which is the easier way to drive a single sandbox. Use Controller
directly for the fleet-wide calls, fan-out and branching.

Example
-------

>>> from sandstorm import Controller, Sandbox
>>> c = Controller()  # $SANDSTORM_URL, $SANDSTORM_TOKEN and $SANDSTORM_CA
>>> [s["tag"] for s in c.list_snapshots()]
['pyagent']
>>> children = c.spawn_sandboxes("pyagent", n=1, per_child_netns=True)
>>> sb_id = children[0]["id"]
>>> sb = Sandbox.connect(sb_id, children[0]["token"], controller=c)
>>> branch = c.branch_sandbox(sb_id, tag="checkpoint-1")
>>> branch["tag"]
'checkpoint-1'
>>> branch["branched_from"]
'sb-...'
>>> grandchildren = c.spawn_sandboxes(branch["tag"], n=5)
>>> c.kill_sandbox(sb_id)
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

#: The master answers 504 when a node takes longer than 180 s to branch.
_BRANCH_TIMEOUT = 185.0

#: Header carrying a sandbox's own access token (RFC 16.5 layer two).
SANDBOX_TOKEN_HEADER = "X-Sandstorm-Sandbox-Token"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Both the API bearer and sandbox token belong to this master.
        # urllib otherwise copies these headers to redirected hosts.
        return None


class ControllerError(RuntimeError):
    """Raised on non-2xx responses from the master.

    Carries the HTTP status code and the master's parsed error body
    (when it returned JSON). Inspect ``status`` and ``body`` to
    distinguish 404 (sandbox/snapshot missing) from 409 (tag
    collision) from 500 (internal).
    """

    def __init__(self, status: int, body: Any, url: str) -> None:
        self.status = status
        self.body = body
        self.url = url
        snippet = body if isinstance(body, str) else json.dumps(body)
        super().__init__(f"controller {url}: HTTP {status}: {snippet}")


class Controller:
    """Client for a Sandstorm master's REST API.

    Parameters
    ----------
    base_url:
        Master base URL. Defaults to ``$SANDSTORM_URL`` then
        ``https://127.0.0.1:8080``, where a master listens by default.
    token:
        The master's API token. Defaults to ``$SANDSTORM_TOKEN``.
    timeout:
        Per-request timeout in seconds. Exec, eval and branch wait longer
        when the master may legitimately take longer.
    ca_file:
        PEM bundle to verify an ``https://`` master against. Defaults to
        ``$SANDSTORM_CA``.

        A v0.6 master serves TLS by default under a CA it generates
        itself, so the public trust store cannot verify it and every
        call fails with ``CERTIFICATE_VERIFY_FAILED``. Point this at the
        master's ``pki/ca.pem``, or fetch it -- the master serves it
        unauthenticated for exactly this reason::

            curl -k https://master:8080/ca.pem -o ca.pem

        and check it against the fingerprint in a registration token
        before you trust it. There is deliberately no way to turn
        verification off: an unverified control plane carries the API
        token and every command run inside a sandbox.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: float = 60.0,
        ca_file: Optional[str] = None,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("SANDSTORM_URL")
            or "https://127.0.0.1:8080"
        ).rstrip("/")
        self.token = token if token is not None else os.environ.get("SANDSTORM_TOKEN")
        self.timeout = timeout
        self.ca_file = ca_file if ca_file is not None else os.environ.get("SANDSTORM_CA")
        # Built once: loading a PEM per request is wasted work, and the
        # context is what carries the private CA.
        self._ssl_context: Optional[ssl.SSLContext] = None
        if self.base_url.lower().startswith("https://"):
            # cafile= replaces the default trust store rather than adding
            # to it, which is what we want: the master's CA is the only
            # issuer that should be able to sign for it.
            self._ssl_context = ssl.create_default_context(cafile=self.ca_file)
        self._opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=self._ssl_context),
        )

    def list_nodes(self) -> list[dict]:
        """Discover fleet nodes and their current placement availability.

        ``connected`` and optional ``not_admitting`` describe availability;
        ``pool`` and ``id`` can be passed to sandbox creation. Placement is
        still checked by the master when the sandbox is created.
        """
        return self._request("GET", "/v1/nodes")

    # --- templates ------------------------------------------------

    def list_templates(self) -> list[str]:
        """``GET /v1/templates`` — the names of the registered templates."""
        return self._request("GET", "/v1/templates")

    def pull_template(
        self, name: str, image: str, *, memory_max_mib: Optional[int] = None,
        args: Optional[list[str]] = None, env: Optional[list[str]] = None,
        port: Optional[int] = None,
    ) -> dict:
        """Ask nodes to import a public image as a template, without waiting.

        Omitted overrides use the master's defaults and the image's config.
        Use ``list_template_pulls`` to observe readiness and node failures.
        Repeating an image template request starts another pull attempt.
        """
        body: dict[str, Any] = {"name": name, "image": image}
        for key, value in {"memory_max_mib": memory_max_mib, "args": args,
                           "env": env, "port": port}.items():
            if value is not None:
                body[key] = value
        return self._request("POST", "/v1/templates/from-image", body)

    def list_template_pulls(self) -> list[dict]:
        """Read template readiness and each node's pulling/ready/failed state."""
        return self._request("GET", "/v1/templates/pulls")

    # --- snapshots ------------------------------------------------

    def list_snapshots(self) -> list[dict]:
        """``GET /v1/snapshots`` — every snapshot known to the daemon."""
        return self._request("GET", "/v1/snapshots")

    def get_snapshot(self, tag: str) -> dict:
        """Read one snapshot and the number of sandboxes still forked from it.

        A snapshot with children cannot be deleted. The count is a current
        observation; a later delete can still report a concurrent change.
        """
        encoded_tag = urllib.parse.quote(tag, safe="")
        return self._request("GET", f"/v1/snapshots/{encoded_tag}/info")

    def delete_snapshot(self, tag: str) -> None:
        """``DELETE /v1/snapshots/:tag`` — drop both registry and disk files."""
        encoded_tag = urllib.parse.quote(tag, safe="")
        self._request("DELETE", f"/v1/snapshots/{encoded_tag}")

    # --- sandboxes ------------------------------------------------

    def create_sandbox(
        self,
        template: Optional[str] = None,
        snapshot_tag: Optional[str] = None,
        memory_limit_mib: Optional[int] = None,
        egress: Optional[dict] = None,
        *,
        sandbox_id: Optional[str] = None,
        pool: Optional[str] = None,
        node_id: Optional[str] = None,
        backend: Optional[str] = None,
        port: Optional[int] = None,
        volume: Optional[str] = None,
    ) -> dict:
        """``POST /v1/sandboxes`` — one sandbox from a template or a tag.

        Give exactly one of ``template`` (start cold) and ``snapshot_tag``
        (fork). Returns a SandboxInfo dict, the only response that carries
        the sandbox's ``token``. The master answers before any node has
        started it, so ``ip`` is absent until one reports it running.
        """
        body: dict[str, Any] = {}
        if template is not None:
            body["template"] = template
        if snapshot_tag is not None:
            body["snapshot_tag"] = snapshot_tag
        if memory_limit_mib is not None:
            body["memory_limit_mib"] = memory_limit_mib
        if egress is not None:
            body["egress"] = egress
        for key, value in {
            "id": sandbox_id, "pool": pool, "node_id": node_id,
            "backend": backend, "port": port, "volume": volume,
        }.items():
            if value is not None:
                body[key] = value
        return self._request("POST", "/v1/sandboxes", body)

    def spawn_sandboxes(
        self,
        snapshot_tag: str,
        n: int = 1,
        per_child_netns: bool = False,
        memory_limit_mib: Optional[int] = None,
        egress: Optional[dict] = None,
    ) -> list[dict]:
        """``POST /v1/sandboxes`` — fork N children from a snapshot tag.

        ``per_child_netns`` is accepted and ignored: every sandbox has its own
        network namespace. Each child carries its ``token`` this one time.
        ``ip`` and ``guest_addr`` are absent until a node reports it running.
        """
        body: dict[str, Any] = {
            "snapshot_tag": snapshot_tag,
            "n": n,
            "per_child_netns": per_child_netns,
        }
        if memory_limit_mib is not None:
            body["memory_limit_mib"] = memory_limit_mib
        if egress is not None:
            body["egress"] = egress
        return self._request("POST", "/v1/sandboxes", body)

    def list_sandboxes(
        self, *, tier: Optional[str] = None, node_id: Optional[str] = None,
        query: Optional[str] = None, failing: Optional[bool] = None,
        limit: Optional[int] = None, offset: Optional[int] = None,
    ) -> list[dict]:
        """List sandboxes, optionally filtering and paging on the master.

        With no arguments this returns the full list as before. ``query``
        matches an id or template name; ``failing`` selects rows with errors.
        ``limit`` and ``offset`` avoid transferring the entire fleet.
        """
        params = {
            key: value for key, value in {
                "tier": tier, "node": node_id, "q": query,
                "failing": str(failing).lower() if failing is not None else None,
                "limit": limit, "offset": offset,
            }.items() if value is not None
        }
        suffix = "?" + urllib.parse.urlencode(params) if params else ""
        return self._request("GET", "/v1/sandboxes" + suffix)

    def get_sandbox(self, sandbox_id: str, *, timeout: Optional[float] = None) -> dict:
        """``GET /v1/sandboxes/:id`` — one sandbox's metadata.

        ``timeout``, in seconds, overrides the controller's HTTP timeout for
        this request.
        """
        return self._request("GET", f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}", timeout=timeout)

    def kill_sandbox(self, sandbox_id: str) -> None:
        """``DELETE /v1/sandboxes/:id`` — terminate one sandbox."""
        self._request("DELETE", f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}")

    def touch_sandbox(self, sandbox_id: str) -> dict:
        """``POST /v1/sandboxes/:id/touch`` — mark it used, which brings it back to hot."""
        return self._request("POST", f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/touch")

    def branch_sandbox(self, sandbox_id: str, tag: str) -> dict:
        """``POST /v1/sandboxes/:id/branch`` — checkpoint it into a new tag.

        ``tag`` is a plain name: no slashes, no leading dots. The parent keeps
        running after a short pause, and this returns once the node has
        written the image. The sandbox must be hot: the master answers 409
        otherwise, and :meth:`touch_sandbox` wakes it.

        Returns a Snapshot dict; pass its ``tag`` to ``spawn_sandboxes`` to
        fork children from the branch.
        """
        return self._request(
            "POST",
            f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/branch",
            {"tag": tag},
            timeout=max(self.timeout, _BRANCH_TIMEOUT),
        )

    def set_sandbox_tier(self, sandbox_id: str, tier: str) -> dict:
        """Request ``hot``, ``frozen``, ``snapshot`` or ``detached``.

        The response records desired state; the node performs the transition
        asynchronously. The master validates the requested tier.
        """
        encoded_id = urllib.parse.quote(sandbox_id, safe="")
        return self._request("POST", f"/v1/sandboxes/{encoded_id}/tier", {"tier": tier})

    def retry_sandbox(self, sandbox_id: str) -> dict:
        """Clear a failed sandbox's quarantine so its node can try again."""
        encoded_id = urllib.parse.quote(sandbox_id, safe="")
        return self._request("POST", f"/v1/sandboxes/{encoded_id}/retry")

    def exec_command(
        self,
        sandbox_id: str,
        args: list[str],
        timeout_secs: int = 30,
        sandbox_token: Optional[str] = None,
    ) -> dict:
        """``POST /v1/sandboxes/:id/exec`` — run a subprocess in the sandbox.

        Returns ``{stdout, stderr, exit_code}``.

        ``sandbox_token`` is the ``token`` field of the response that created
        the sandbox. From v0.6 the daemon requires it on every call that
        reaches into a sandbox: the bearer token says you may talk to the
        API, this says you may enter *this* sandbox. Omitting it gets a 403.
        """
        return self._request(
            "POST",
            f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/exec",
            {"args": args, "timeout_secs": timeout_secs},
            sandbox_token=sandbox_token,
            timeout=self._command_timeout(timeout_secs),
        )

    def eval_code(
        self,
        sandbox_id: str,
        code: str,
        sandbox_token: Optional[str] = None,
        timeout_secs: int = 30,
    ) -> dict:
        """``POST /v1/sandboxes/:id/eval`` — run a snippet in the sandbox.

        Returns ``{result, error, exit_code}``. See ``exec_command`` for
        ``sandbox_token``.
        """
        return self._request(
            "POST",
            f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/eval",
            {"code": code, "timeout_secs": timeout_secs},
            sandbox_token=sandbox_token,
            timeout=self._command_timeout(timeout_secs),
        )

    def ping_sandbox(self, sandbox_id: str, sandbox_token: Optional[str] = None) -> dict:
        """``POST /v1/sandboxes/:id/ping`` — round-trip to the guest agent.

        See ``exec_command`` for ``sandbox_token``.
        """
        return self._request(
            "POST",
            f"/v1/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}/ping",
            sandbox_token=sandbox_token,
        )

    # --- network policy --------------------------------------------------

    def get_default_egress(self) -> dict:
        """Read the network policy used by new sandboxes without an override."""
        return self._request("GET", "/v1/egress")

    def set_default_egress(self, changes: dict) -> dict:
        """Replace only the named policy fields, for future sandboxes."""
        return self._request("POST", "/v1/egress", changes)

    def set_sandbox_egress(self, sandbox_id: str, changes: dict) -> dict:
        """Replace only named policy fields on an existing sandbox."""
        encoded_id = urllib.parse.quote(sandbox_id, safe="")
        return self._request("POST", f"/v1/sandboxes/{encoded_id}/egress", changes)

    # --- internals ------------------------------------------------

    def _command_timeout(self, timeout_secs: int) -> float:
        """How long to wait for a command the sandbox may run for this long.

        The master gives the node ``timeout_secs`` plus 20 s and then answers
        504, so waiting a little longer gets its answer rather than our own.
        """
        return max(self.timeout, timeout_secs + 25)

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        sandbox_token: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8", "backslashreplace") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if sandbox_token:
            # A header, not the path or query: this is a secret, and a query
            # string ends up in logs and in Referer.
            headers[SANDBOX_TOKEN_HEADER] = sandbox_token
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(
                req, timeout=self.timeout if timeout is None else timeout,
            ) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            with e:
                raw = e.read()
            parsed: Any
            try:
                parsed = json.loads(raw) if raw else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                parsed = raw.decode(errors="replace")
            raise ControllerError(e.code, parsed, url) from e
