#!/usr/bin/env python3
"""sandstorm guest agent — runs as PID 1, warms state into memory, accepts
commands from the host via TCP on port 8888.

Protocol: each request is one JSON object terminated by '\n'. Response is
one JSON object terminated by '\n'. Multiple non-stream requests may share
a connection. A stream owns its connection until the process exits.

Actions:
  {"action": "ping"}
    → {"pong": true, "numpy_version": "1.26.4", "pid": 1}

  {"action": "exec", "args": ["python3", "-c", "print(1+1)"], "timeout": 10}
    → {"stdout": "2\n", "stderr": "", "exit_code": 0}

  {"action": "set_time", "unix": 1793289195.25}
    → {"ok": true}

  {"action": "eval", "code": "1 + numpy.zeros(3).sum()"}
    → {"result": "1.0", "exit_code": 0}

  {"action": "stream", "args": ["bash"], "pty": true, "rows": 24, "cols": 80}
    → {"stream": "started", "pid": 1234, "pty": true}
      then {"out": "$ "} chunks as output arrives
      client sends {"in": "ls\n"} to write to stdin
      client sends {"action": "resize", "rows": 37, "cols": 91} to resize a PTY
      client sends {"action": "close_stdin"} for input EOF in non-PTY mode
      client sends {"action": "stop"} to terminate
      final message: {"exit_code": 0}

Stream stdin pauses socket reads at a 1 MiB unwritten UTF-8 high-water mark,
resuming as the child drains input instead of failing a large upload. The
already received JSON frame can cross that mark; buffered control frames
are still handled, while later frames share the socket's backpressure.

In non-PTY mode, close_stdin waits for accepted input to drain, closes the
pipe once, and ignores later input while continuing to return output and
the exit status. In PTY mode close_stdin is intentionally ignored: the
master is bidirectional, not a half-closeable input pipe. Clients may send
the terminal's configured EOF character as ordinary input when its terminal
mode interprets it, or use stop to terminate the session.

`eval` semantics depend on the recipe. By default the code is evaluated
as a Python expression against the agent's interpreter (numpy is in
scope when available). If /etc/sandstorm-recipe.env declares
`SANDSTORM_AGENT_LANG=node`, the same action routes to a warm-up subprocess
(launched per `SANDSTORM_WARMUP_CMD`) over a line-JSON bridge, so a rootfs can
evaluate JS against a warmed runtime.

This file is copied to / in a Firecracker rootfs, then launched by
/sandstorm-init.sh after the kernel finishes mounting
/proc /sys /dev.
"""

import json
import os

# ---------------------------------------------------------------------------
# Container environment
#
# sandstorm-agent runs as PID 1 inside the sandbox VM.  Its own environment is
# inherited from the kernel boot / init script, which may leak host PATH
# values (e.g. /opt/homebrew/bin, /Users/.../.cargo/bin) into the guest.
# Every exec/stream command would then resolve binaries against the host
# PATH instead of the container's, causing "command not found" or silent
# wrong-binary usage.
#
# To fix this we read /etc/environment (the standard Linux system-wide
# env file, written by pam_env and most Docker/base images) at startup
# and use its PATH as the default for all subprocess calls.  If the file
# is missing or has no PATH, we fall back to a sane Linux default.
# ---------------------------------------------------------------------------

_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _load_container_env(path: str = "/etc/environment") -> dict:
    """Parse /etc/environment for KEY=VALUE pairs (pam_env format).

    Unlike shell scripts, /etc/environment has no `export` keyword and
    no command substitution — just simple KEY=VALUE lines, optionally
    quoted.  This is the canonical source of system-wide environment
    defaults on Linux.
    """
    env: dict = {}
    try:
        with open(path) as f:
            for raw in f:
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                key, sep, val = s.partition("=")
                if not sep:
                    continue
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                env[key] = val
    except OSError:
        pass
    return env


# Base environment for all subprocess calls: start from the agent's own
# environ (to keep HOME, USER, etc.) but override PATH with the
# container's value.  Callers can still override individual vars per
# command — see _subprocess_env() below.
_CONTAINER_ENV = _load_container_env()
_CONTAINER_PATH = _CONTAINER_ENV.get("PATH") or _DEFAULT_PATH
GUEST_ENV = dict(os.environ)
GUEST_ENV["PATH"] = _CONTAINER_PATH
# Carry over any other /etc/environment vars not already in environ.
for _k, _v in _CONTAINER_ENV.items():
    if _k not in GUEST_ENV:
        GUEST_ENV[_k] = _v


def _app_from_cmdline(cmdline: str) -> "dict | None":
    """The template's program, as the Firecracker backend passes it:
    `sandstorm.app=<hex of {"args", "env", "cwd"}>` on the kernel command line.
    None when there is none, which is every guest the v0.5 CLI booted."""
    for word in cmdline.split():
        if word.startswith("sandstorm.app="):
            try:
                app = json.loads(bytes.fromhex(word.split("=", 1)[1]))
            except ValueError as e:
                print(f"sandstorm: ignoring an unreadable sandstorm.app: {e}", flush=True)
                return None
            return app if isinstance(app, dict) and app.get("args") else None
    return None


def _which(name: str, path: str) -> "str | None":
    if "/" in name:
        return name
    for d in path.split(":"):
        full = os.path.join(d or ".", name)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None


def _start_app() -> None:
    """Start the template's program beside the agent, in its own session so
    a stop aimed at it does not reach PID 1. Its output goes to the console,
    which the host keeps in the sandbox's log.

    Called before the agent imports anything it does not need for this, and
    with posix_spawn rather than subprocess: the program is what a caller is
    waiting for, and the agent's own start (pty, socket, threading and the
    rest) used to come first, on the same single vCPU."""
    try:
        with open("/proc/cmdline") as f:
            app = _app_from_cmdline(f.read())
    except OSError:
        return
    if app is None:
        return
    env = dict(GUEST_ENV)
    for kv in app.get("env") or []:
        k, _, v = kv.partition("=")
        env[k] = v
    args = app["args"]
    out = "/dev/console" if os.path.exists("/dev/console") else "/dev/null"
    actions = [
        (os.POSIX_SPAWN_OPEN, 0, "/dev/null", os.O_RDONLY, 0),
        (os.POSIX_SPAWN_OPEN, 1, out, os.O_WRONLY, 0),
        (os.POSIX_SPAWN_DUP2, 1, 2),
    ]
    # posix_spawn takes no working directory, so PID 1 lends it its own.
    here = os.getcwd()
    try:
        os.chdir(app.get("cwd") or "/")
        # Relative PATH entries, including an empty entry, are relative to
        # the application's working directory rather than PID 1's.
        exe = _which(args[0], env.get("PATH", _DEFAULT_PATH))
        if exe is None:
            print(f"sandstorm: could not start the template's program: {args[0]} not found", flush=True)
            return
        pid = os.posix_spawn(exe, args, env, file_actions=actions, setsid=True)
        print(f"sandstorm: started the template's program, pid {pid}", flush=True)
    except Exception as e:
        print(f"sandstorm: could not start the template's program: {e}", flush=True)
    finally:
        os.chdir(here)


if __name__ == "__main__":
    _start_app()

import codecs
import fcntl
import itertools
import math
import pty
import select
import shlex
import signal
import socket
import subprocess
import sys
import struct
import termios
import threading
import time
import traceback
from typing import Optional

_STREAM_INPUT_LIMIT = 1024 * 1024


def _subprocess_env(caller_env: dict | None = None) -> dict:
    """Build the env dict for a subprocess call.

    If the caller provides an env, it is merged on top of GUEST_ENV so
    that PATH (and other container defaults) are still present unless
    the caller explicitly overrides them.  If the caller provides
    nothing, a copy of GUEST_ENV is returned.
    """
    if caller_env is None:
        return dict(GUEST_ENV)
    merged = dict(GUEST_ENV)
    merged.update(caller_env)
    return merged

# numpy for `eval`, imported the first time it is asked for. It used to be
# imported here, as a demo of forking from warmed state, which held the
# template's program back until PID 1 had loaded it: about 300 ms of every
# cold Firecracker start on a 2013 Xeon. The version is read from the
# package metadata instead, which imports nothing.
_np = None
try:
    import importlib.metadata as _md

    NUMPY_VERSION = _md.version("numpy")
except Exception:
    NUMPY_VERSION = "not-installed"


def _numpy():
    """numpy, imported on first use; None where the image has none."""
    global _np
    if _np is None and NUMPY_VERSION != "not-installed":
        try:
            import numpy as np

            _np = np
        except ImportError:
            pass
    return _np


def _load_recipe_env(path: str = "/etc/sandstorm-recipe.env") -> dict:
    """Parse a minimal KEY=VALUE env file. Supports quoted values and # comments.

    Recipes drop this file into the rootfs to declare per-recipe agent
    behaviour without code changes to sandstorm-agent itself. Currently
    consumed keys:

      SANDSTORM_WARMUP_CMD   shell-tokenised command to spawn before serving
      SANDSTORM_WARMUP_TIMEOUT ready handshake budget in seconds (default 120)
      SANDSTORM_AGENT_LANG   "node" routes the `eval` action to the warmup
                         subprocess via a stdin/stdout JSON bridge.
                         Anything else (or absent) keeps the default
                         Python eval path.
    """
    env: dict = {}
    try:
        with open(path) as f:
            for raw in f:
                s = raw.strip()
                if not s or s.startswith("#"):
                    continue
                key, sep, val = s.partition("=")
                if not sep:
                    continue
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                env[key] = val
    except FileNotFoundError:
        pass
    return env


RECIPE_ENV = _load_recipe_env()
# Allow process env vars to override the recipe file. Useful for dev
# smoke tests on the host before baking a real rootfs, and for kernel
# cmdline-injected overrides at boot.
for _override_key in ("SANDSTORM_WARMUP_CMD", "SANDSTORM_AGENT_LANG", "SANDSTORM_WARMUP_TIMEOUT"):
    if _override_key in os.environ:
        RECIPE_ENV[_override_key] = os.environ[_override_key]
AGENT_LANG = RECIPE_ENV.get("SANDSTORM_AGENT_LANG", "python")

# Warm-up subprocess state. None on default Python recipes.
_warmup_proc: "subprocess.Popen | None" = None
_warmup_lock = threading.Lock()
_warmup_ready = False
_req_id_counter = itertools.count(1)


def _drain_stderr(proc: subprocess.Popen) -> None:
    """Forward warmup subprocess stderr to agent stdout for visibility."""
    assert proc.stderr is not None
    for raw in iter(proc.stderr.readline, b""):
        sys.stdout.buffer.write(b"sandstorm-warmup: " + raw)
        sys.stdout.flush()


def _kill_process_group(proc: subprocess.Popen, grace: float = 2.0) -> None:
    """Terminate a stream command and every descendant via its process group.

    Stream commands are spawned with start_new_session=True, which makes
    the child the leader of a fresh process group (pgid == proc.pid).
    Signalling the NEGATIVE pgid reaches the shell AND all descendants it
    spawned, so e.g. `sh -c "sleep 30"` cannot leave `sleep` running after
    a stop or disconnect.
    """
    pgid = proc.pid

    def _group_gone() -> bool:
        # A terminated but unreaped leader still makes killpg(pgid, 0)
        # succeed. Reap it before deciding whether descendants remain.
        proc.poll()
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        return False

    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            break
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if _group_gone():
                return
            time.sleep(0.05)
    # Reap the leader so it doesn't linger as a zombie.
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


# Run after Popen has made the child a session leader. A separate interpreter
# avoids preexec_fn, which is unsafe in this multithreaded agent. exec preserves
# the PID/process group used by stream replies and cleanup.
_PTY_EXEC = """\
import fcntl, os, signal, sys, termios
error_fd = int(sys.argv[1])
try:
    os.set_inheritable(error_fd, False)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    # Python ignores these signals again after Popen restores them. Preserve
    # restore_signals=True for the actual command across the final exec.
    for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, signal.SIG_DFL)
    os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
except OSError as error:
    os.write(error_fd, str(error.errno).encode('ascii'))
    os._exit(255)
"""


def _resize_pty(fd: int, rows: int, cols: int) -> None:
    if any(type(size) is not int or not 1 <= size <= 65535 for size in (rows, cols)):
        raise ValueError("terminal rows and cols must be integers from 1 to 65535")
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _spawn_pty(args, slave: int, **kwargs) -> subprocess.Popen:
    """Start a command with its PTY as controlling terminal, including signals."""
    command = [args] if isinstance(args, str) else list(args)
    executable = command[0]
    error_read, error_write = os.pipe()
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _PTY_EXEC, str(error_write), *command],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
            start_new_session=True,
            pass_fds=(error_write,),
            **kwargs,
        )
        proc.args = args
        os.close(error_write)
        error_write = None
        # The launcher closes this descriptor on exec. Wait for success or
        # an errno so a missing executable still gets an error reply rather
        # than a misleading stream-started message.
        with os.fdopen(error_read, "rb") as errors:
            error_read = None
            error = errors.read()
        if error:
            proc.wait()
            proc = None
            number = int(error)
            raise OSError(number, os.strerror(number), executable)
        return proc
    except BaseException:
        if proc is not None:
            _kill_process_group(proc)
        raise
    finally:
        for fd in (error_read, error_write):
            if fd is not None:
                os.close(fd)


def _start_warmup(deadline: Optional[float] = None) -> None:
    """If SANDSTORM_WARMUP_CMD is set, spawn it and wait for the ready handshake.

    The warmup process speaks a line-JSON protocol on stdin/stdout. First
    line on stdout MUST be {"ready": true} once the workload (e.g.
    headless Chromium) has finished initialising; after that, the agent
    can send {"id", "code"} requests and read replies.
    """
    global _warmup_proc, _warmup_ready
    cmd = RECIPE_ENV.get("SANDSTORM_WARMUP_CMD")
    if not cmd:
        return
    _warmup_ready = False
    try:
        timeout = float(RECIPE_ENV.get("SANDSTORM_WARMUP_TIMEOUT", "120"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
    except ValueError as e:
        print(f"sandstorm: invalid warmup timeout: {e}", flush=True)
        return
    ready_deadline = time.monotonic() + timeout
    if deadline is not None:
        ready_deadline = min(ready_deadline, deadline)
        timeout = ready_deadline - time.monotonic()
        if timeout <= 0:
            return
    print(f"sandstorm: starting warmup (lang={AGENT_LANG}): {cmd}", flush=True)
    try:
        _warmup_proc = subprocess.Popen(
            shlex.split(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=GUEST_ENV,
            start_new_session=True,
        )
    except Exception as e:
        print(f"sandstorm: failed to spawn warmup: {e}", flush=True)
        return

    threading.Thread(target=_drain_stderr, args=(_warmup_proc,), daemon=True).start()

    # Read only one byte after each readiness check: readline() can block
    # forever after select notices an incomplete JSON line.
    try:
        ready_line = bytearray()
        while not ready_line.endswith(b"\n"):
            remaining = ready_deadline - time.monotonic()
            if remaining <= 0 or not select.select([_warmup_proc.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"ready handshake exceeded {timeout:g} s")
            chunk = os.read(_warmup_proc.stdout.fileno(), 1)
            if not chunk:
                raise ValueError("warmup exited before ready")
            ready_line.extend(chunk)
        msg = json.loads(ready_line)
        if not isinstance(msg, dict) or msg.get("ready") is not True:
            raise ValueError("warmup did not send a ready object")
    except Exception as e:
        print(f"sandstorm: warmup handshake failed: {e}", flush=True)
        _kill_process_group(_warmup_proc, grace=0.1)
        for stream in (_warmup_proc.stdin, _warmup_proc.stdout, _warmup_proc.stderr):
            stream.close()
        _warmup_proc = None
        return
    _warmup_ready = True
    print("sandstorm: warmup ready", flush=True)


def _write_all(fd: int, data: bytes) -> None:
    """Raw pipes and PTYs may accept only a prefix of a write."""
    pending = memoryview(data)
    while pending:
        written = os.write(fd, pending)
        if written <= 0:
            raise BrokenPipeError("input write made no progress")
        pending = pending[written:]


def _warmup_exchange(proc: subprocess.Popen, payload: bytes, deadline: float) -> bytes:
    """Use one deadline for both pipe backpressure and a complete reply line."""
    fd = proc.stdin.fileno()
    os.set_blocking(fd, False)
    pending = memoryview(payload)
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
            raise TimeoutError("warmup input deadline")
        try:
            written = os.write(fd, pending)
        except BlockingIOError:
            continue
        if written <= 0:
            raise BrokenPipeError("input write made no progress")
        pending = pending[written:]

    # Keep bytes after a delimiter for the next request, just as readline
    # does, while reading available chunks instead of blocking on a line.
    if not hasattr(proc, "_sandstorm_reply_buffer"):
        proc._sandstorm_reply_buffer = bytearray()
    buffer = proc._sandstorm_reply_buffer
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("warmup reply deadline")
        newline = buffer.find(b"\n")
        if newline >= 0:
            line = bytes(buffer[:newline + 1])
            del buffer[:newline + 1]
            return line
        if not select.select([proc.stdout], [], [], remaining)[0]:
            raise TimeoutError("warmup reply deadline")
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            line = bytes(buffer)
            buffer.clear()
            return line
        buffer.extend(chunk)


def _bridge_eval(code: str, timeout: Optional[float] = 30) -> dict:
    """Route an `eval` action to the warmup subprocess and return the reply.

    Serialised by _warmup_lock so concurrent connections within one VM
    don't interleave on the shared stdin/stdout. Cross-VM concurrency
    is unaffected since each child VM has its own agent + warmup pair.
    """
    global _warmup_proc, _warmup_ready
    if timeout is None:
        timeout = 30
    invalid_timeout = {"error": "warmup timeout must be a finite positive number within the platform timeout range", "exit_code": 1}
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return invalid_timeout
    try:
        timeout = float(timeout)
    except (OverflowError, ValueError):
        return invalid_timeout
    if not math.isfinite(timeout) or timeout <= 0 or timeout > threading.TIMEOUT_MAX:
        return invalid_timeout
    deadline = time.monotonic() + timeout
    timed_out = {"error": f"warmup evaluation timed out after {timeout:g}s", "exit_code": 1}
    if not _warmup_lock.acquire(timeout=timeout):
        return timed_out
    try:
        # Restart only after acquiring the lock: a waiting caller must not
        # disturb its owner, and startup shares this request's deadline.
        if not _warmup_ready or _warmup_proc is None:
            if not RECIPE_ENV.get("SANDSTORM_WARMUP_CMD"):
                return {"error": "warmup not ready", "exit_code": 1}
            _start_warmup(deadline=deadline)
            if not _warmup_ready or _warmup_proc is None:
                if time.monotonic() >= deadline:
                    return timed_out
                return {"error": "warmup restart did not become ready", "exit_code": 1}
        proc = _warmup_proc
        req_id = str(next(_req_id_counter))
        payload = json.dumps({"id": req_id, "code": code}).encode() + b"\n"
        try:
            resp_line = _warmup_exchange(proc, payload, deadline)
        except TimeoutError:
            # An eventual late reply cannot safely be reused by the next
            # caller. Retire this helper before releasing the shared lock.
            _warmup_ready = False
            _warmup_proc = None
            _kill_process_group(proc, grace=0.1)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
            return timed_out
        except (BrokenPipeError, OSError) as e:
            return {"error": f"warmup pipe: {e}", "exit_code": 1}
    finally:
        _warmup_lock.release()
    if not resp_line:
        return {"error": "warmup closed stdout", "exit_code": 1}
    try:
        resp = json.loads(resp_line)
    except Exception as e:
        return {
            "error": f"bridge parse: {e}",
            "raw": resp_line.decode(errors="replace"),
            "exit_code": 1,
        }
    if "error" in resp:
        return {
            "error": resp["error"],
            "stack": resp.get("stack", ""),
            "exit_code": 1,
        }
    # Distinct field name from the Python eval path's `result` (which is
    # a Python repr() string). `result_json` is a JSON-encoded value; the
    # SDK json.loads it back into a native Python object. This keeps the
    # two eval paths cleanly distinguishable on the wire.
    return {"result_json": json.dumps(resp.get("result")), "exit_code": 0}


print(
    f"sandstorm: numpy={NUMPY_VERSION} agent starting in PID {os.getpid()} "
    f"({sys.executable})",
    flush=True,
)
_start_warmup()
print("sandstorm: parent VM ready for snapshot. children inherit this state.", flush=True)


class BufferedLineReader:
    """Persistent buffered line reader for socket connections.

    Unlike _recv_line which discards bytes after the first newline,
    this class preserves leftover bytes between calls so that coalesced
    TCP frames (multiple messages in one read) are handled correctly.
    """

    def __init__(self, conn: socket.socket):
        self._conn = conn
        self._buf = bytearray()
        self._scan_from = 0

    def _newline(self) -> int:
        # Previously checked bytes cannot acquire a delimiter when recv
        # appends a fragment. Scan each new byte once until a line is used.
        position = self._buf.find(b"\n", self._scan_from)
        self._scan_from = position if position >= 0 else len(self._buf)
        return position

    def readline(self) -> bytes:
        """Read one complete line (terminated by \\n). Returns empty bytes on EOF."""
        while True:
            nl = self._newline()
            if nl >= 0:
                line = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                self._scan_from = 0
                return line
            chunk = self._conn.recv(4096)
            if not chunk:
                # Return any remaining buffered data (partial line without newline)
                if self._buf:
                    remaining = bytes(self._buf)
                    self._buf.clear()
                    self._scan_from = 0
                    return remaining
                return b""
            self._buf.extend(chunk)

    def has_complete_line(self) -> bool:
        """Return True if the buffer already contains a complete line.

        Used by relay loops to consume buffered lines before selecting
        the socket — without this, a coalesced request+input frame is
        never delivered because the socket is not readable after the
        first recv() consumed both messages into the buffer.
        """
        return self._newline() >= 0

    def try_readline(self) -> Optional[bytes]:
        """Return the next complete line from the buffer, or None if
        no complete line is currently buffered (no socket recv performed).

        Unlike readline(), this never blocks on the socket — it only
        returns a line if one is already present in the buffer.
        """
        nl = self._newline()
        if nl < 0:
            return None
        line = bytes(self._buf[: nl + 1])
        del self._buf[: nl + 1]
        self._scan_from = 0
        return line

    def receive(self) -> bool:
        """Buffer one socket read; do not wait for the rest of a JSON line."""
        chunk = self._conn.recv(4096)
        self._buf.extend(chunk)
        return bool(chunk)


def _recv_line(conn: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        chunk = conn.recv(4096)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        nl = buf.find(b"\n")
        if nl >= 0:
            return bytes(buf[: nl + 1])


def _send_json(conn: socket.socket, obj) -> None:
    conn.sendall((json.dumps(obj) + "\n").encode())


def _exec_command(args, timeout, env) -> subprocess.CompletedProcess:
    """Reap the whole command on timeout, including a shell's children."""
    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, env=env,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            _kill_process_group(proc)
            raise
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _handle_request(conn: socket.socket, line_reader: BufferedLineReader) -> bool:
    try:
        line = line_reader.readline()
        if not line:
            return False
        cmd = json.loads(line)
        action = cmd.get("action")

        if action == "ping":
            _send_json(
                conn,
                {
                    "pong": True,
                    "numpy_version": NUMPY_VERSION,
                    "pid": os.getpid(),
                    "agent_lang": AGENT_LANG,
                    "warmup_ready": _warmup_ready,
                    "path": _CONTAINER_PATH,
                },
            )

        elif action == "set_time":
            # The host sets a restored guest's clock, which is wherever it
            # was when the image was taken. In this process rather than by
            # exec'ing `date`, which was most of a warm start's 15 ms here.
            time.clock_settime(time.CLOCK_REALTIME, float(cmd["unix"]))
            _send_json(conn, {"ok": True})

        elif action == "exec":
            args = cmd["args"]
            timeout = cmd.get("timeout", 30)
            r = _exec_command(
                args,
                timeout=timeout,
                env=_subprocess_env(cmd.get("env")),
            )
            _send_json(
                conn,
                {
                    "stdout": r.stdout.decode("utf-8", "replace"),
                    "stderr": r.stderr.decode("utf-8", "replace"),
                    "exit_code": r.returncode,
                },
            )

        elif action == "eval":
            if AGENT_LANG == "node":
                _send_json(conn, _bridge_eval(cmd["code"], timeout=cmd.get("timeout", 30)))
            else:
                try:
                    eval_globals = {}
                    np = _numpy()
                    if np is not None:
                        eval_globals["numpy"] = np
                        eval_globals["np"] = np
                    result = eval(cmd["code"], eval_globals)
                    _send_json(conn, {"result": repr(result), "exit_code": 0})
                except Exception as e:
                    _send_json(
                        conn,
                        {
                            "error": f"{type(e).__name__}: {e}",
                            "traceback": traceback.format_exc(),
                            "exit_code": 1,
                        },
                    )

        elif action == "stream":
            args = cmd["args"]
            cwd = cmd.get("cwd") or None
            env = _subprocess_env(cmd.get("env"))
            use_pty = cmd.get("pty", True)

            kwargs = {}
            if cwd:
                kwargs["cwd"] = cwd
            if env:
                kwargs["env"] = env

            if use_pty:
                master, slave = pty.openpty()
                try:
                    _resize_pty(master, cmd.get("rows", 24), cmd.get("cols", 80))
                    proc = _spawn_pty(args, slave, **kwargs)
                except Exception:
                    os.close(master)
                    os.close(slave)
                    raise
                os.close(slave)
                out_fd = master
                in_fd = master
                err_fd = None
            else:
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    close_fds=True,
                    start_new_session=True,
                    **kwargs,
                )
                out_fd = proc.stdout.fileno()
                err_fd = proc.stderr.fileno()
                in_fd = proc.stdin.fileno()

            def close_stream():
                if use_pty:
                    try:
                        os.close(out_fd)
                    except OSError:
                        pass
                else:
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        try:
                            pipe.close()
                        except (OSError, ValueError):
                            pass

            try:
                _send_json(conn, {"stream": "started", "pid": proc.pid, "pty": use_pty})
            except BaseException:
                # No reader/relay loop exists yet to own this process. A
                # disconnect during the handshake must not orphan it.
                _kill_process_group(proc)
                close_stream()
                raise

            # Event to signal that the reader thread has finished and sent
            # the exit code. The main loop uses select.select on the socket
            # with a timeout so it can check reader_done periodically.
            reader_done = threading.Event()
            stop_reader = threading.Event()

            # Reader thread: forward process output as JSON chunks.
            # In PTY mode, stdout and stderr are multiplexed on the master fd.
            # In non-PTY mode, stdout and stderr are separate pipes that must
            # both be drained — a child writing more than the pipe capacity
            # to stderr would block forever if stderr is never read.
            def _stream_reader():
                decoders = {fd: codecs.getincrementaldecoder("utf-8")("replace")
                            for fd in (out_fd, err_fd) if fd is not None}

                def forward(fd, data, final=False):
                    text = decoders[fd].decode(data, final=final)
                    if text:
                        _send_json(conn, {"out" if fd == out_fd else "err": text})

                try:
                    if use_pty:
                        while not stop_reader.is_set():
                            r, _, _ = select.select([out_fd], [], [], 0.5)
                            if not r:
                                if proc.poll() is not None:
                                    # Drain any remaining output.
                                    while True:
                                        try:
                                            data = os.read(out_fd, 65536)
                                            if not data:
                                                break
                                            forward(out_fd, data)
                                        except OSError:
                                            break
                                    break
                                continue
                            try:
                                data = os.read(out_fd, 65536)
                            except BlockingIOError:
                                continue
                            except OSError:
                                break
                            if not data:
                                break
                            forward(out_fd, data)
                        forward(out_fd, b"", final=True)
                    else:
                        # Non-PTY: multiplex stdout and stderr via select.
                        # Track which fds are still open to avoid busy-looping
                        # on EOF'd pipes (which select reports as readable).
                        watched = [out_fd, err_fd]
                        eof_count = 0
                        while watched and not stop_reader.is_set():
                            readable, _, _ = select.select(watched, [], [], 0.5)
                            if not readable:
                                if proc.poll() is not None and eof_count == len(watched):
                                    break
                                continue
                            for fd in readable:
                                try:
                                    data = os.read(fd, 65536)
                                except OSError:
                                    data = b""
                                if not data:
                                    forward(fd, b"", final=True)
                                    # EOF on this stream — remove from watched
                                    # to prevent busy-looping.
                                    watched.remove(fd)
                                    eof_count += 1
                                    continue
                                forward(fd, data)
                        # All streams EOF'd — wait for process to exit.
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        _send_json(conn, {"exit_code": proc.wait()})
                    except Exception:
                        pass
                    reader_done.set()

            reader_thread = threading.Thread(target=_stream_reader, daemon=True)
            reader_thread.start()

            # Main loop: relay stdin lines from the client to the process.
            # Uses the same BufferedLineReader from the initial request so
            # coalesced TCP frames are handled correctly throughout.
            # Uses select.select on the socket with a timeout so reader_done
            # can interrupt the loop even when the client is idle.
            stdin_closed = False
            stdin_close_requested = False
            # A full input pipe must not prevent stop or disconnect handling.
            # Keep unwritten bytes in order while selecting both descriptors.
            pending_input = bytearray()
            input_offset = 0
            try:
                os.set_blocking(in_fd, False)
                while not reader_done.is_set():
                    if pending_input and not stdin_closed:
                        try:
                            written = os.write(in_fd, memoryview(pending_input)[input_offset:])
                            if written <= 0:
                                raise BrokenPipeError("input write made no progress")
                            input_offset += written
                            if input_offset == len(pending_input):
                                pending_input.clear()
                                input_offset = 0
                        except BlockingIOError:
                            pass
                        except BrokenPipeError:
                            stdin_closed = True
                            in_fd = None
                            pending_input.clear()
                            input_offset = 0
                        except (OSError, ValueError):
                            break
                    if stdin_close_requested and not pending_input and not stdin_closed:
                        try:
                            proc.stdin.close()
                        except BrokenPipeError:
                            pass
                        stdin_closed = True
                        in_fd = None
                    # Consume complete lines already buffered from a
                    # previous recv() before selecting the socket. If
                    # the initial request and first input arrived in
                    # one TCP read, the input is in the buffer but the
                    # socket is not readable — select would block and
                    # the buffered input would never be delivered.
                    if line_reader.has_complete_line():
                        line = line_reader.try_readline()
                    else:
                        # No buffered line — select the socket for the
                        # next recv, with a timeout so reader_done can
                        # interrupt the loop.
                        # Stop accepting more socket data at the high-water
                        # mark. Keep draining stdin so the sender can resume.
                        accepting_input = len(pending_input) - input_offset < _STREAM_INPUT_LIMIT
                        r, _, _ = select.select(
                            [conn] if accepting_input else [],
                            [in_fd] if pending_input else [], [], 0.5,
                        )
                        if not r:
                            continue  # No data; loop re-checks reader_done.
                        # Readability promises bytes, not a complete JSON
                        # line. Keep checking reader_done between fragments.
                        if not line_reader.receive():
                            break
                        line = line_reader.try_readline()
                        if line is None:
                            continue
                    if not line:
                        break
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # Skip malformed input, don't kill session.
                    if not isinstance(msg, dict):
                        continue  # Valid JSON is not necessarily a command.
                    action_in = msg.get("action")
                    if action_in == "stop":
                        _kill_process_group(proc)
                        break
                    if action_in == "resize":
                        if use_pty:
                            try:
                                _resize_pty(out_fd, msg.get("rows"), msg.get("cols"))
                            except ValueError:
                                pass  # Invalid dimensions must not stop a session.
                        continue
                    if action_in == "close_stdin":
                        if not use_pty:
                            stdin_close_requested = True
                        continue
                    data = msg.get("in")
                    if data is not None and isinstance(data, str) and not stdin_closed and not stdin_close_requested:
                        if data:
                            encoded = data.encode("utf-8")
                            if input_offset:
                                del pending_input[:input_offset]
                                input_offset = 0
                            pending_input.extend(encoded)
            except Exception:
                pass
            finally:
                # Terminate the WHOLE process group (shell + descendants),
                # not just the direct child.
                _kill_process_group(proc)
                # Close stdin so processes waiting for EOF can exit gracefully.
                if not use_pty:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                # A detached descendant may still hold the output pipes open.
                stop_reader.set()
                reader_thread.join(timeout=3)
                if reader_thread.is_alive():
                    # Unblock a pending send to a client that stopped reading.
                    try:
                        conn.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    reader_thread.join()
                close_stream()

        else:
            _send_json(conn, {"error": f"unknown action: {action}", "exit_code": 1})
        # A stream owns its connection until the process exits. Ordinary
        # request/reply actions can reuse the same buffered connection.
        return action != "stream"

    except Exception as e:
        try:
            _send_json(
                conn,
                {
                    "error": f"{type(e).__name__}: {e}",
                    "traceback": traceback.format_exc(),
                    "exit_code": 1,
                },
            )
        except OSError:
            pass
        return False


def handle(conn: socket.socket, addr) -> None:
    try:
        reader = BufferedLineReader(conn)
        while _handle_request(conn, reader):
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def bind_address(cmdline: str = "/proc/cmdline") -> str:
    """The guest's own address, from the kernel's `ip=` argument.

    The host reaches the agent there, so nothing needs every interface. With
    no network there is no one to answer, and loopback is enough.
    """
    try:
        with open(cmdline) as f:
            words = f.read().split()
    except OSError:
        return "127.0.0.1"
    for word in words:
        if word.startswith("ip="):
            addr = word[len("ip="):].split(":")[0]
            try:
                socket.inet_aton(addr)
            except OSError:
                continue
            if addr.count(".") == 3:
                return addr
    return "127.0.0.1"


def serve() -> None:
    addr = bind_address()
    # Retry bind — eth0 might not be fully up at startup.
    last_err = None
    for _ in range(30):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((addr, 8888))
            s.listen(128)
            break
        except OSError as e:
            last_err = e
            time.sleep(0.2)
    else:
        print(f"sandstorm: failed to bind {addr}:8888 after retries: {last_err}", flush=True)
        sys.exit(1)

    print(f"sandstorm: agent listening on {addr}:8888", flush=True)

    while True:
        try:
            conn, peer = s.accept()
            threading.Thread(target=handle, args=(conn, peer), daemon=True).start()
        except Exception as e:
            print(f"sandstorm: accept error: {e}", flush=True)
            time.sleep(0.1)


if __name__ == "__main__":
    serve()
