#!/usr/bin/env python3
"""Tests for the sandstorm-agent.py stream action — coalesced-frame handling
and interactive session lifecycle.

Tests the coalesced-frame regression: when the initial stream request and
first input message arrive in a single TCP read, the BufferedLineReader
returns the request and retains the input in its buffer. The relay loop
must consume buffered lines before selecting the socket, or the buffered
input is never delivered.

Also covers: no-input exit, stderr flood (non-PTY), stop, and
connection-close handler paths.

Run with: python3 -m pytest rootfs-init/tests/test_agent_stream.py -v
Or:      python3 rootfs-init/tests/test_agent_stream.py
"""
import importlib.util
import hashlib
import errno
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


def _load_agent_module():
    """Import sandstorm-agent.py as a module, handling its module-level side effects."""
    orig_env = dict(os.environ)
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.env', delete=False) as f:
            f.write('PATH=/usr/bin:/bin\n')
            env_path = f.name

        spec = importlib.util.spec_from_file_location(
            'sandstorm_agent_stream_test',
            os.path.join(os.path.dirname(__file__), '..', 'sandstorm-agent.py'),
        )
        module = importlib.util.module_from_spec(spec)
        orig_open = open

        def patched_open(path, *args, **kwargs):
            if path == '/etc/environment':
                return orig_open(env_path, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        import builtins

        builtins.open = patched_open
        try:
            spec.loader.exec_module(module)
        finally:
            builtins.open = orig_open

        return module, env_path
    finally:
        os.environ.clear()
        os.environ.update(orig_env)


def _pid_alive(pid: int) -> bool:
    """Return True if the given PID is still alive (signal 0 probe)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class TestBufferedLineReaderCoalesced(unittest.TestCase):
    """Tests for BufferedLineReader.has_complete_line and try_readline."""

    def setUp(self):
        self.module, self.env_path = _load_agent_module()

    def tearDown(self):
        os.unlink(self.env_path)

    def _make_pair(self):
        """Create a connected socketpair for testing."""
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        return a, b

    def test_large_frames_survive_incremental_reads_and_preserve_the_next_frame(self):
        class Chunks:
            def __init__(self, data):
                self.data = data
                self.offset = 0

            def recv(self, size):
                part = self.data[self.offset:self.offset + size]
                self.offset += len(part)
                return part

        first = b'x' * (1024 * 1024) + b'\n'
        second = b'{"action":"ping"}\n'
        reader = self.module.BufferedLineReader(Chunks(first + second))
        self.assertFalse(reader.has_complete_line())
        self.assertEqual(reader.readline(), first)
        self.assertTrue(reader.has_complete_line())
        self.assertEqual(reader.try_readline(), second)
        self.assertIsNone(reader.try_readline())
        self.assertEqual(reader.readline(), b'')

    def test_stream_buffer_retains_partial_lines_across_readiness_checks(self):
        class Chunks:
            def __init__(self):
                self.parts = iter([b'first', b' line\nsecond', b' line\n'])

            def recv(self, size):
                return next(self.parts, b'')

        reader = self.module.BufferedLineReader(Chunks())
        self.assertTrue(reader.receive())
        self.assertFalse(reader.has_complete_line())
        self.assertIsNone(reader.try_readline())
        self.assertTrue(reader.receive())
        self.assertEqual(reader.try_readline(), b'first line\n')
        self.assertFalse(reader.has_complete_line())
        self.assertTrue(reader.receive())
        self.assertEqual(reader.try_readline(), b'second line\n')

    def test_has_complete_line_after_partial_read(self):
        """has_complete_line returns True when buffer contains a newline."""
        a, b = self._make_pair()
        reader = self.module.BufferedLineReader(a)
        # Send two messages in one write (coalesced frame)
        b.sendall(b'{"action":"ping"}\n{"action":"ping"}\n')
        # First readline gets the first message
        line1 = reader.readline()
        self.assertEqual(line1, b'{"action":"ping"}\n')
        # Second message is in the buffer — has_complete_line should detect it
        self.assertTrue(reader.has_complete_line())
        # try_readline returns it without blocking on the socket
        line2 = reader.try_readline()
        self.assertEqual(line2, b'{"action":"ping"}\n')
        # No more complete lines
        self.assertFalse(reader.has_complete_line())
        self.assertIsNone(reader.try_readline())
        a.close()
        b.close()

    def test_try_readline_returns_none_when_no_complete_line(self):
        """try_readline returns None when buffer has no complete line."""
        a, b = self._make_pair()
        reader = self.module.BufferedLineReader(a)
        self.assertFalse(reader.has_complete_line())
        self.assertIsNone(reader.try_readline())
        a.close()
        b.close()

    def test_try_readline_does_not_block(self):
        """try_readline never blocks on the socket — only reads buffer."""
        a, b = self._make_pair()
        reader = self.module.BufferedLineReader(a)
        # Don't send anything — try_readline should return None immediately
        start = time.monotonic()
        result = reader.try_readline()
        elapsed = time.monotonic() - start
        self.assertIsNone(result)
        self.assertLess(elapsed, 0.1, "try_readline should not block")
        a.close()
        b.close()


class TestHandleStreamCoalescedFrame(unittest.TestCase):
    """Full handle() tests using a real socketpair and a simple subprocess.

    Tests that a coalesced request+input frame (both sent in one TCP write)
    is correctly delivered to the subprocess.
    """

    def setUp(self):
        self.module, self.env_path = _load_agent_module()

    def tearDown(self):
        os.unlink(self.env_path)

    def _make_pair(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        a.settimeout(10)
        b.settimeout(10)
        return a, b

    def _start_handle(self, a):
        """Start handle() in a daemon thread with socket 'a' as conn.

        The test uses socket 'b' as the client: writes to 'b' are
        read by handle on 'a', and responses written by handle on 'a'
        are read by the test on 'b'.
        """
        t = threading.Thread(
            target=self.module.handle, args=(a, ("test",)), daemon=True
        )
        t.start()
        return t

    def _read_json_line(self, sock, leftover=None):
        """Read one newline-terminated JSON message from sock.

        Pass leftover bytes from a previous read to handle coalesced
        TCP frames where multiple messages arrive in one recv().
        Returns (parsed_json, remaining_leftover_bytes).
        """
        buf = bytearray(leftover or b'')
        # Check if we already have a complete line from the leftover
        nl = buf.find(b'\n')
        if nl >= 0:
            return json.loads(buf[: nl + 1]), bytes(buf[nl + 1 :])
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            nl = buf.find(b'\n')
            if nl >= 0:
                return json.loads(buf[: nl + 1]), bytes(buf[nl + 1 :])
        return None, bytes(buf)

    def test_split_utf8_is_preserved_on_each_output_stream(self):
        for use_pty in (False, True):
            with self.subTest(pty=use_pty):
                a, b = self._make_pair()
                handler = self._start_handle(a)
                code = (
                    "import os,time; "
                    "os.write(1,b'\\xe4'); os.write(2,b'\\xf0'); time.sleep(.15); "
                    "os.write(1,b'\\xb8\\xad'); os.write(2,b'\\x9f\\x98\\x80'); "
                    "time.sleep(.15); os.write(1,b'\\xe2')"
                )
                if use_pty:
                    # PTY deliberately combines stderr with stdout: write a
                    # single character in separate reads on that byte stream.
                    code = "import os,time; os.write(1,b'\\xe4'); time.sleep(.15); os.write(1,b'\\xb8\\xad\\xe2')"
                b.sendall((json.dumps({"action": "stream", "args": [sys.executable, "-c", code], "pty": use_pty}) + "\n").encode())
                output = {"out": "", "err": ""}
                leftover = b""
                while True:
                    message, leftover = self._read_json_line(b, leftover)
                    self.assertIsNotNone(message)
                    for label in output:
                        output[label] += message.get(label, "")
                    if "exit_code" in message:
                        self.assertEqual(message["exit_code"], 0)
                        break
                self.assertEqual(output["out"], "中\ufffd")
                self.assertEqual(output["err"], "" if use_pty else "😀")
                b.close()
                handler.join(5)

    def test_explicit_stdin_close_allows_a_command_to_finish_its_input(self):
        a, b = self._make_pair()
        b.settimeout(2)
        handler = self._start_handle(a)
        command = {"action": "stream", "args": [sys.executable, "-c",
                   "import sys; print(sys.stdin.read().upper(), end=''); sys.exit(7)"], "pty": False}
        frames = [command, {"in": "hello stdin\n"}, {"action": "close_stdin"},
                  {"action": "close_stdin"}, {"in": "ignored after EOF"}]
        b.sendall("".join(json.dumps(frame) + "\n" for frame in frames).encode())
        output, leftover = "", b""
        try:
            while True:
                message, leftover = self._read_json_line(b, leftover)
                self.assertIsNotNone(message)
                output += message.get("out", "")
                if "exit_code" in message:
                    self.assertEqual(message["exit_code"], 7)
                    break
            self.assertEqual(output, "HELLO STDIN\n")
        finally:
            try:
                b.sendall(b'{"action":"stop"}\n')
            except OSError:
                pass
            b.close()
            handler.join(5)
        self.assertFalse(handler.is_alive())

    def test_large_input_drains_before_stdin_close_without_later_fd_writes(self):
        piece = "payload\n" * (64 * 1024)
        payload = (piece * 16).encode()
        expected = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
        input_fd = None
        input_stream = None
        written_bytes = 0
        closes = []
        writes_after_close = []
        original_popen = self.module.subprocess.Popen
        original_write = self.module.os.write

        class TrackedStdin:
            def fileno(self):
                return input_stream.fileno()

            def close(self):
                if not input_stream.closed:
                    closes.append(written_bytes)
                input_stream.close()

        def popen(*args, **kwargs):
            nonlocal input_fd, input_stream
            proc = original_popen(*args, **kwargs)
            input_stream = proc.stdin
            input_fd = input_stream.fileno()
            proc.stdin = TrackedStdin()
            return proc

        def write(fd, data):
            nonlocal written_bytes
            if fd == input_fd and input_stream.closed:
                writes_after_close.append(len(data))
            count = original_write(fd, data)
            if fd == input_fd:
                written_bytes += count
            return count

        a, b = self._make_pair()
        pid = None
        with patch.object(self.module.subprocess, "Popen", popen), patch.object(self.module.os, "write", write):
            handler = self._start_handle(a)
            code = (
                "import hashlib,json,os,sys,time\n"
                "print('READY', flush=True)\n"
                "digest = hashlib.sha256(); total = 0\n"
                "while True:\n"
                "    data = os.read(0, 4096)\n"
                "    if not data: break\n"
                "    digest.update(data); total += len(data); time.sleep(.001)\n"
                "print(json.dumps({'bytes': total, 'sha256': digest.hexdigest()}), flush=True)\n"
                "sys.exit(7)\n"
            )
            try:
                b.sendall((json.dumps({"action": "stream", "args": [sys.executable, "-c", code], "pty": False}) + "\n").encode())
                started, leftover = self._read_json_line(b)
                pid = started["pid"]
                output = ""
                while "READY" not in output:
                    message, leftover = self._read_json_line(b, leftover)
                    self.assertIsNotNone(message)
                    output += message.get("out", "")
                frame = (json.dumps({"in": piece}) + "\n").encode()
                for _ in range(16):
                    b.sendall(frame)
                frames = [{"action": "close_stdin"}, {"in": "ignored after EOF"}, {"action": "close_stdin"}]
                b.sendall("".join(json.dumps(frame) + "\n" for frame in frames).encode())
                output = ""
                while True:
                    message, leftover = self._read_json_line(b, leftover)
                    self.assertIsNotNone(message)
                    output += message.get("out", "")
                    if "exit_code" in message:
                        self.assertEqual(message, {"exit_code": 7})
                        break
                self.assertEqual(json.loads(output), expected)
            finally:
                if pid is not None and _pid_alive(pid):
                    os.killpg(pid, signal.SIGKILL)
                b.close()
                handler.join(5)
        self.assertFalse(handler.is_alive())
        self.assertEqual(closes, [len(payload)], "stdin must close once, after every accepted byte is written")
        self.assertEqual(writes_after_close, [], "a closed descriptor must never receive a later write")

    def test_partial_input_does_not_hold_an_exited_process_open(self):
        a, b = self._make_pair()
        handler = self._start_handle(a)
        b.sendall((json.dumps({"action": "stream", "args": [sys.executable, "-c", "import time; time.sleep(.2)"], "pty": False}) + "\n").encode())
        try:
            started, leftover = self._read_json_line(b)
            self.assertEqual(started.get("stream"), "started")
            b.sendall(b'{"in":')
            message, _ = self._read_json_line(b, leftover)
            self.assertEqual(message, {"exit_code": 0})
            handler.join(2)
            self.assertFalse(handler.is_alive(), "partial client JSON blocked session cleanup")
        finally:
            b.close()
            handler.join(5)

    def test_backpressured_input_still_stops_or_disconnects(self):
        for use_pty, finish in ((p, f) for p in (False, True) for f in ("stop", "disconnect")):
            with self.subTest(pty=use_pty, finish=finish):
                a, b = self._make_pair()
                handler = self._start_handle(a)
                code = "import time; print('READY', flush=True); time.sleep(60)"
                if use_pty:
                    code = "import tty; tty.setraw(0); " + code
                command = {"action": "stream", "args": [sys.executable, "-c", code], "pty": use_pty}
                b.sendall((json.dumps(command) + "\n").encode())
                pid = None
                try:
                    started, leftover = self._read_json_line(b)
                    pid = started["pid"]
                    output = ""
                    while "READY" not in output:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        output += message.get("out", "")
                    frames = [{"in": "x" * (512 * 1024)}]
                    if finish == "stop":
                        frames.append({"action": "stop"})
                    b.sendall("".join(json.dumps(frame) + "\n" for frame in frames).encode())
                    if finish == "disconnect":
                        b.shutdown(socket.SHUT_WR)
                    b.settimeout(3)
                    while True:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        if "exit_code" in message:
                            self.assertNotEqual(message["exit_code"], 0)
                            self.assertNotIn("error", message)
                            break
                    handler.join(2)
                    self.assertFalse(handler.is_alive(), "blocked stdin write ignored termination")
                    self.assertFalse(_pid_alive(pid))
                finally:
                    if pid is not None and _pid_alive(pid):
                        os.killpg(pid, signal.SIGKILL)
                    b.close()
                    handler.join(5)

    def test_large_upload_to_slow_reader_uses_backpressure(self):
        piece = "a" * (512 * 1024 - 1) + "\n"
        payload = (piece * 16).encode()
        expected = {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
        for use_pty in (False, True):
            with self.subTest(pty=use_pty):
                a, b = self._make_pair()
                handler = self._start_handle(a)
                code = (
                    "import hashlib,json,os,time\n"
                    + ("import tty; tty.setraw(0)\n" if use_pty else "")
                    + "print('READY', flush=True)\n"
                    + f"left = {len(payload)}\n"
                    + "digest = hashlib.sha256(); total = 0\n"
                    + "while left:\n"
                    + "    data = os.read(0, min(left, 4096))\n"
                    + "    if not data: raise RuntimeError('short input')\n"
                    + "    digest.update(data); left -= len(data); total += len(data)\n"
                    + "    time.sleep(.001)\n"
                    + "print(json.dumps({'bytes': total, 'sha256': digest.hexdigest()}), flush=True)\n"
                )
                command = {"action": "stream", "args": [sys.executable, "-c", code], "pty": use_pty}
                b.sendall((json.dumps(command) + "\n").encode())
                pid = None
                try:
                    started, leftover = self._read_json_line(b)
                    pid = started["pid"]
                    output = ""
                    while "READY" not in output:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        output += message.get("out", "")
                    frame = (json.dumps({"in": piece}) + "\n").encode()
                    for _ in range(16):
                        b.sendall(frame)
                    output = ""
                    while True:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        output += message.get("out", "")
                        if "exit_code" in message:
                            self.assertEqual(message, {"exit_code": 0})
                            break
                    self.assertEqual(json.loads(output), expected)
                finally:
                    if pid is not None and _pid_alive(pid):
                        os.killpg(pid, signal.SIGKILL)
                    b.close()
                    handler.join(5)
                self.assertFalse(handler.is_alive())

    def test_backpressured_input_preserves_all_frames_and_utf8(self):
        pieces = ["a" * (128 * 1024), "", "中🙂" * (32 * 1024), "last\n"]
        payload = "".join(pieces).encode()
        expected = hashlib.sha256(payload).hexdigest()
        for use_pty in (False, True):
            with self.subTest(pty=use_pty):
                a, b = self._make_pair()
                handler = self._start_handle(a)
                code = (
                    "import hashlib,os,time\n"
                    + ("import tty; tty.setraw(0)\n" if use_pty else "")
                    + "print('READY', flush=True)\n"
                    + f"left = {len(payload)}\n"
                    + "digest = hashlib.sha256()\n"
                    + "while left:\n"
                    + "    data = os.read(0, min(left, 4096))\n"
                    + "    if not data: raise RuntimeError('short input')\n"
                    + "    digest.update(data); left -= len(data); time.sleep(.001)\n"
                    + "print(digest.hexdigest(), flush=True)\n"
                )
                command = {"action": "stream", "args": [sys.executable, "-c", code], "pty": use_pty}
                b.sendall((json.dumps(command) + "\n").encode())
                pid = None
                try:
                    started, leftover = self._read_json_line(b)
                    pid = started["pid"]
                    output = ""
                    while "READY" not in output:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        output += message.get("out", "")
                    b.sendall("".join(json.dumps({"in": piece}) + "\n" for piece in pieces).encode())
                    output = ""
                    while True:
                        message, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(message)
                        output += message.get("out", "")
                        if "exit_code" in message:
                            self.assertEqual(message["exit_code"], 0)
                            break
                    self.assertEqual(output.strip(), expected)
                finally:
                    if pid is not None and _pid_alive(pid):
                        os.killpg(pid, signal.SIGKILL)
                    b.close()
                    handler.join(5)
                self.assertFalse(handler.is_alive())

    def test_multiple_normal_requests_share_one_connection(self):
        a, b = self._make_pair()
        handler = self._start_handle(a)
        commands = [
            {"action": "ping"},
            {"action": "exec", "args": [sys.executable, "-c", "print('second reply')"]},
            {"action": "ping"},
        ]
        b.sendall("".join(json.dumps(command) + "\n" for command in commands).encode())
        try:
            first, leftover = self._read_json_line(b)
            second, leftover = self._read_json_line(b, leftover)
            third, _ = self._read_json_line(b, leftover)
            self.assertTrue(first["pong"])
            self.assertEqual(second["stdout"], "second reply\n")
            self.assertEqual(second["exit_code"], 0)
            self.assertTrue(third["pong"])
        finally:
            b.close()
            handler.join(2)
        self.assertFalse(handler.is_alive())

    def test_non_object_input_does_not_end_the_stream(self):
        a, b = self._make_pair()
        handler = self._start_handle(a)
        command = {"action": "stream", "args": [sys.executable, "-c", "print(input())"], "pty": False}
        frames = [command, None, [], 123, "invalid", {"in": "still alive\n"}]
        b.sendall("".join(json.dumps(frame) + "\n" for frame in frames).encode())
        output = ""
        leftover = b""
        try:
            while True:
                message, leftover = self._read_json_line(b, leftover)
                self.assertIsNotNone(message)
                output += message.get("out", "")
                if "exit_code" in message:
                    self.assertEqual(message["exit_code"], 0)
                    break
            self.assertEqual(output, "still alive\n")
        finally:
            b.close()
            handler.join(5)

    def test_failed_start_notification_reaps_process_and_closes_streams(self):
        for use_pty in (False, True):
            with self.subTest(pty=use_pty):
                a, b = self._make_pair()
                processes = []
                fds = []
                popen = self.module.subprocess.Popen
                openpty = self.module.pty.openpty

                def spawn(*args, **kwargs):
                    proc = popen(*args, **kwargs)
                    processes.append(proc)
                    return proc

                def allocate_pty():
                    pair = openpty()
                    fds.extend(pair)
                    return pair

                b.sendall((json.dumps({"action": "stream", "args": [sys.executable, "-c", "import time; time.sleep(60)"], "pty": use_pty}) + "\n").encode())
                try:
                    with patch.object(self.module.subprocess, "Popen", side_effect=spawn), \
                         patch.object(self.module.pty, "openpty", side_effect=allocate_pty), \
                         patch.object(self.module, "_send_json", side_effect=BrokenPipeError):
                        self.module.handle(a, ("test",))
                    self.assertEqual(len(processes), 1)
                    proc = processes[0]
                    self.assertIsNotNone(proc.poll(), "handshake failure left process running")
                    if use_pty:
                        for fd in fds:
                            with self.assertRaises(OSError):
                                os.fstat(fd)
                    else:
                        self.assertTrue(all(pipe.closed for pipe in (proc.stdin, proc.stdout, proc.stderr)))
                finally:
                    for proc in processes:
                        if proc.poll() is None:
                            self.module._kill_process_group(proc, grace=0.05)
                        for pipe in (proc.stdin, proc.stdout, proc.stderr):
                            if pipe is not None:
                                pipe.close()
                    b.close()

    def test_coalesced_request_and_input_delivered(self):
        """Request + first input in one send: input must reach the process.

        This is the core regression: if the relay loop selects the socket
        without checking the buffered line first, the input is stuck in
        the BufferedLineReader's buffer and never delivered.
        """
        a, b = self._make_pair()
        self._start_handle(a)
        # Use 'cat' which echoes stdin to stdout (requires PTY off for
        # line-buffered echo, or the PTY will echo it).
        # We use a shell script that reads a line and prints it with a marker.
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "read line; echo GOT:$line; exit 0"],
            "pty": False,
        }) + "\n"
        # The input line, appended in the SAME send (coalesced frame)
        input_msg = json.dumps({"in": "hello-world\n"}) + "\n"
        b.sendall(request.encode() + input_msg.encode())

        # Read the "started" message
        started, leftover = self._read_json_line(b)
        self.assertIsNotNone(started, "Expected 'started' message")
        self.assertEqual(started.get("stream"), "started")

        # Read output until we see GOT:hello-world or exit_code
        got_input = False
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "out" in msg and "GOT:hello-world" in msg["out"]:
                got_input = True
            if "exit_code" in msg:
                break
        self.assertTrue(got_input, "Subprocess did not receive the coalesced input 'hello-world'")
        a.close()
        b.close()

    def test_no_input_exit(self):
        """A stream session that receives no input should exit when the
        process finishes and the connection closes."""
        a, b = self._make_pair()
        self._start_handle(a)
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "echo done; exit 0"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())
        b.shutdown(socket.SHUT_WR)  # Signal EOF — no more input

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        # Read until exit_code or timeout
        exit_code = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "exit_code" in msg:
                exit_code = msg["exit_code"]
                break
        self.assertIsNotNone(exit_code, "Did not receive exit_code")
        a.close()

    def test_stderr_flood_non_pty(self):
        """A child that floods stderr must not deadlock the reader thread."""
        a, b = self._make_pair()
        self._start_handle(a)
        # Write enough to stderr to exceed pipe capacity (64KB on Linux)
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "yes 'error line' | head -10000 >&2; echo done; exit 0"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        # Read until we see "done" in stdout or exit_code
        saw_done = False
        exit_code = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "out" in msg and "done" in msg["out"]:
                saw_done = True
            if "err" in msg:
                pass  # stderr is expected
            if "exit_code" in msg:
                exit_code = msg["exit_code"]
                break
        self.assertTrue(saw_done, "Did not see 'done' in stdout — stderr flood may have deadlocked the reader")
        a.close()
        b.close()

    def test_stop_with_detached_child_holding_output_pipes(self):
        a, b = self._make_pair()
        handler = self._start_handle(a)
        child = None
        try:
            code = ("import os, time; pid = os.fork(); "
                    "pid or os.setsid(); "
                    "pid or print(os.getpid(), flush=True); time.sleep(30)")
            request = {"action": "stream", "args": [sys.executable, "-c", code], "pty": False}
            b.sendall((json.dumps(request) + "\n").encode())
            started, leftover = self._read_json_line(b)
            self.assertEqual(started["stream"], "started")
            output = ""
            while "\n" not in output:
                msg, leftover = self._read_json_line(b, leftover)
                output += msg["out"]
            child = int(output.strip())
            b.sendall(b'{"action":"stop"}\n')
            msg, _ = self._read_json_line(b, leftover)
            self.assertIn("exit_code", msg)
            handler.join(5)
            self.assertFalse(handler.is_alive())
        finally:
            if child is not None:
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            a.close()
            b.close()

    def test_stop_terminates_session(self):
        """A 'stop' action should terminate the process."""
        a, b = self._make_pair()
        self._start_handle(a)
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "sleep 30; echo never"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        # Send stop
        stop_msg = json.dumps({"action": "stop"}) + "\n"
        b.sendall(stop_msg.encode())

        # Read until exit_code
        exit_code = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "exit_code" in msg:
                exit_code = msg["exit_code"]
                break
        self.assertIsNotNone(exit_code, "Did not receive exit_code after stop")
        a.close()
        b.close()

    def test_closed_stdin_does_not_terminate_remaining_work(self):
        """A command can finish reading input before it finishes its work."""
        for expected_exit in (0, 7):
            with self.subTest(exit_code=expected_exit):
                a, b = self._make_pair()
                handler = self._start_handle(a)
                code = (
                    "import os, sys, time; os.close(0); "
                    "print('input closed', flush=True); time.sleep(0.3); "
                    "print('work completed', flush=True); "
                    f"sys.exit({expected_exit})"
                )
                b.sendall(json.dumps({
                    "action": "stream", "args": [sys.executable, "-c", code],
                    "pty": False,
                }).encode() + b"\n")
                output, leftover, exit_code = "", b"", None
                try:
                    while "input closed\n" not in output:
                        msg, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(msg)
                        output += msg.get("out", "")
                    # Additional input is no longer useful, but it must not
                    # turn a closed input pipe into a request to kill the job.
                    b.sendall(b'{"in":"extra input\\n"}\n{"in":"more input\\n"}\n')
                    while exit_code is None:
                        msg, leftover = self._read_json_line(b, leftover)
                        self.assertIsNotNone(msg)
                        output += msg.get("out", "")
                        exit_code = msg.get("exit_code")
                    self.assertEqual(output, "input closed\nwork completed\n")
                    self.assertEqual(exit_code, expected_exit)
                finally:
                    b.close()
                    handler.join(5)
                    a.close()
                self.assertFalse(handler.is_alive())

    def test_connection_close_triggers_cleanup(self):
        """Closing the client socket should trigger process cleanup."""
        a, b = self._make_pair()
        self._start_handle(a)
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "sleep 30; echo never"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())
        b.shutdown(socket.SHUT_WR)  # Signal EOF

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        # The process should be killed; we should get an exit_code
        # (or the socket closes, which also indicates cleanup)
        exit_code = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "exit_code" in msg:
                exit_code = msg["exit_code"]
                break
        # Either we got exit_code or the socket closed (both indicate cleanup)
        a.close()

    def test_stop_kills_descendants(self):
        """A 'stop' action must kill descendant processes, not just the shell.

        Regression: the stream command runs through a shell; cleanup that
        only signals the shell leaves its children (e.g. `sleep`) running.
        The command is started in its own process group
        (start_new_session=True), so stop must TERM/KILL the whole group.
        """
        a, b = self._make_pair()
        self._start_handle(a)
        # Spawn `sleep 30` as a background child, print its PID to stderr
        # (unbuffered) so the test can capture it, then `wait` so the shell
        # stays alive holding the child.
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "sleep 30 & echo CHILD:$! >&2; wait"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        child_pid = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "err" in msg and "CHILD:" in msg["err"]:
                m = re.search(r"CHILD:(\d+)", msg["err"])
                if m:
                    child_pid = int(m.group(1))
                    break
            if "exit_code" in msg:
                break
        self.assertIsNotNone(child_pid, "did not capture the descendant PID")
        self.assertTrue(_pid_alive(child_pid), "descendant should be alive before stop")

        b.sendall(json.dumps({"action": "stop"}).encode() + b"\n")

        exit_code = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "exit_code" in msg:
                exit_code = msg["exit_code"]
                break
        self.assertIsNotNone(exit_code, "no exit_code after stop")

        # The descendant must be gone — the group kill reaches it directly.
        deadline = time.monotonic() + 5
        while _pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(_pid_alive(child_pid), "descendant (sleep) survived stop")
        a.close()
        b.close()

    def test_connection_close_kills_descendants(self):
        """Disconnect must kill descendants, not just the shell."""
        a, b = self._make_pair()
        self._start_handle(a)
        request = json.dumps({
            "action": "stream",
            "args": ["sh", "-c", "sleep 30 & echo CHILD:$! >&2; wait"],
            "pty": False,
        }) + "\n"
        b.sendall(request.encode())

        started, leftover = self._read_json_line(b)
        self.assertEqual(started.get("stream"), "started")

        # Capture the descendant PID FIRST, while the main loop is still
        # waiting for input (the socket is not yet closed).
        child_pid = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            msg, leftover = self._read_json_line(b, leftover)
            if msg is None:
                break
            if "err" in msg and "CHILD:" in msg["err"]:
                m = re.search(r"CHILD:(\d+)", msg["err"])
                if m:
                    child_pid = int(m.group(1))
                    break
            if "exit_code" in msg:
                break
        self.assertIsNotNone(child_pid, "did not capture the descendant PID")
        self.assertTrue(_pid_alive(child_pid), "descendant should be alive before disconnect")

        # Now disconnect — the cleanup path must kill the whole group.
        b.shutdown(socket.SHUT_WR)

        deadline = time.monotonic() + 5
        while _pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(_pid_alive(child_pid), "descendant (sleep) survived disconnect")
        a.close()


class TestPtyStream(unittest.TestCase):
    """Controlling-terminal ownership, signals, and original exec semantics."""

    def setUp(self):
        self.module, self.env_path = _load_agent_module()
        self.addCleanup(os.unlink, self.env_path)

    def stream(self, args, **options):
        server, client = socket.socketpair()
        client.settimeout(3)
        worker = threading.Thread(target=self.module.handle, args=(server, ("test",)), daemon=True)
        worker.start()

        def send(message):
            client.sendall((json.dumps(message) + "\n").encode())

        def cleanup():
            try:
                send({"action": "stop"})
            except OSError:
                pass
            client.close()
            worker.join(5)
            self.assertFalse(worker.is_alive(), "PTY handler did not finish cleanup")

        self.addCleanup(cleanup)
        send({"action": "stream", "args": args, "pty": True, **options})
        reader = self.module.BufferedLineReader(client)

        def receive():
            line = reader.readline()
            self.assertTrue(line, "stream closed without an exit status")
            return json.loads(line)

        return send, receive

    def test_initial_terminal_dimensions_are_available_to_the_command(self):
        _, receive = self.stream([sys.executable, "-c",
                                  "import os; s=os.get_terminal_size(0); print(s.lines, s.columns)"],
                                 rows=37, cols=91)
        output, status = self.output(receive)
        self.assertEqual(status, 0)
        self.assertIn("37 91", output)

    def test_close_stdin_does_not_half_close_a_pty(self):
        code = "import os,tty; tty.setraw(0); print('READY',flush=True); os.write(1,os.read(0,1))"
        send, receive = self.stream([sys.executable, "-c", code])
        output = ""
        while "READY" not in output:
            message = receive()
            output += message.get("out", "")
        send({"action": "close_stdin"})
        send({"in": "K"})
        output, status = self.output(receive)
        self.assertEqual(status, 0)
        self.assertEqual(output, "K")

    def test_resize_updates_dimensions_and_delivers_sigwinch(self):
        code = ("import os,signal,sys\n"
                "def resized(*args):\n"
                " s=os.get_terminal_size(0); print(s.lines,s.columns,flush=True); sys.exit(0)\n"
                "signal.signal(signal.SIGWINCH,resized)\n"
                "print('ready',flush=True)\n"
                "signal.pause()\n")
        send, receive = self.stream([sys.executable, "-c", code])
        output = ""
        while "ready" not in output:
            message = receive()
            output += message.get("out", "")
        send({"action": "resize", "rows": 0, "cols": -1})
        send({"action": "resize", "rows": 37, "cols": 91})
        output, status = self.output(receive)
        self.assertEqual(status, 0)
        self.assertIn("37 91", output)

    def output(self, receive):
        output = ""
        while True:
            message = receive()
            output += message.get("out", "")
            if "exit_code" in message:
                return output, message["exit_code"]

    def test_command_owns_its_terminal_and_process_group(self):
        code = (
            "import json, os; "
            "fd = os.open('/dev/tty', os.O_RDWR); "
            "print(json.dumps([os.getpid(), os.getpgrp(), os.getsid(0), "
            "os.tcgetpgrp(0), os.isatty(fd)])); os.close(fd)"
        )
        _, receive = self.stream([sys.executable, "-c", code])
        started = receive()
        self.assertEqual(started.get("stream"), "started")
        output, status = self.output(receive)
        self.assertEqual(status, 0, output)
        pid = started["pid"]
        self.assertEqual(json.loads(output), [pid, pid, pid, pid, True])

    def test_pty_output_retries_a_nonblocking_read(self):
        original_openpty = self.module.pty.openpty
        original_read = self.module.os.read
        master_fd = None
        interrupted = False

        def openpty():
            nonlocal master_fd
            pair = original_openpty()
            master_fd = pair[0]
            return pair

        def read(fd, count):
            nonlocal interrupted
            if fd == master_fd and not interrupted:
                interrupted = True
                raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")
            return original_read(fd, count)

        with patch.object(self.module.pty, "openpty", openpty), patch.object(self.module.os, "read", read):
            _, receive = self.stream([sys.executable, "-c", "print('preserved')"])
            self.assertEqual(receive().get("stream"), "started")
            output, status = self.output(receive)
        self.assertTrue(interrupted)
        self.assertEqual(status, 0)
        self.assertEqual(output, "preserved\r\n")

    def test_control_c_reaches_the_foreground_command(self):
        code = (
            "import signal, sys; "
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(23)); "
            "print('ready', flush=True); signal.pause()"
        )
        send, receive = self.stream([sys.executable, "-c", code])
        self.assertEqual(receive().get("stream"), "started")
        output = ""
        while "ready" not in output:
            message = receive()
            self.assertNotIn("exit_code", message)
            output += message.get("out", "")
        send({"in": "\u0003"})
        _, status = self.output(receive)
        self.assertEqual(status, 23)

    def test_cwd_environment_input_and_exit_status_are_preserved(self):
        code = (
            "import os, sys; "
            "print(os.getcwd(), flush=True); "
            "print(os.environ['PTY_TEST_VALUE'], flush=True); "
            "print(sys.argv[1], flush=True); "
            "print('read=' + input(), flush=True); sys.exit(7)"
        )
        with tempfile.TemporaryDirectory() as directory:
            commands = Path(directory) / "bin"
            commands.mkdir()
            program = commands / "pty-command"
            program.write_text(f"#!{sys.executable}\n{code}\n")
            program.chmod(0o755)
            send, receive = self.stream(
                ["pty-command", "argument with spaces"],
                cwd=directory,
                env={"PATH": "bin", "PTY_TEST_VALUE": "kept value"},
            )
            self.assertEqual(receive().get("stream"), "started")
            send({"in": "input value\n"})
            output, status = self.output(receive)
            self.assertEqual(status, 7)
            self.assertIn(directory, output)
            self.assertIn("kept value", output)
            self.assertIn("argument with spaces", output)
            self.assertIn("read=input value", output)

    def test_startup_errors_do_not_report_a_started_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            not_executable = Path(directory) / "not-executable"
            not_executable.write_text("cannot execute this file\n")
            cases = [
                ([str(Path(directory) / "missing")], {}, "FileNotFoundError"),
                ([str(not_executable)], {}, "PermissionError"),
                ([sys.executable], {"cwd": str(Path(directory) / "missing")}, "FileNotFoundError"),
            ]
            for args, options, error in cases:
                with self.subTest(args=args, options=options):
                    _, receive = self.stream(args, **options)
                    message = receive()
                    self.assertNotIn("stream", message)
                    self.assertEqual(message["exit_code"], 1)
                    self.assertIn(error, message["error"])

    def test_stop_still_terminates_a_pty_command(self):
        code = "import signal; print('ready', flush=True); signal.pause()"
        send, receive = self.stream([sys.executable, "-c", code])
        self.assertEqual(receive().get("stream"), "started")
        output = ""
        while "ready" not in output:
            output += receive().get("out", "")
        send({"action": "stop"})
        _, status = self.output(receive)
        self.assertEqual(status, -signal.SIGTERM)

    def test_native_command_receives_default_sigpipe(self):
        _, receive = self.stream(["/bin/sh", "-c", "kill -PIPE $$; exit 19"])
        self.assertEqual(receive().get("stream"), "started")
        _, status = self.output(receive)
        self.assertEqual(status, -signal.SIGPIPE)


class TestExecTimeout(unittest.TestCase):
    def test_timeout_stops_descendants_after_the_shell_exits(self):
        module, env_path = _load_agent_module()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                marker = os.path.join(tmp, "orphan-ran")
                child = "import pathlib,time,sys; time.sleep(1); pathlib.Path(sys.argv[1]).touch()"
                parent = (
                    "import subprocess,sys; "
                    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])"
                )
                with self.assertRaises(module.subprocess.TimeoutExpired):
                    module._exec_command(
                        [sys.executable, "-c", parent, child, marker],
                        timeout=0.2, env=module.GUEST_ENV,
                    )
                time.sleep(1.1)
                self.assertFalse(os.path.exists(marker), "timed-out command left a live descendant")
        finally:
            os.unlink(env_path)

    def test_success_keeps_stdout_stderr_and_exit_status(self):
        module, env_path = _load_agent_module()
        try:
            result = module._exec_command(
                [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"],
                timeout=5, env=module.GUEST_ENV,
            )
            self.assertEqual((result.stdout, result.stderr, result.returncode), (b"out\n", b"err\n", 7))
        finally:
            os.unlink(env_path)


if __name__ == '__main__':
    unittest.main(verbosity=2)
