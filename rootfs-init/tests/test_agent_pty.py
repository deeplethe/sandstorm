"""PTY streams must give commands a controlling terminal and preserve exec semantics."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import threading
import unittest


spec = importlib.util.spec_from_file_location(
    "agent_pty", Path(__file__).parents[1] / "sandstorm-agent.py"
)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class PtyStream(unittest.TestCase):
    def stream(self, args, **options):
        server, client = socket.socketpair()
        client.settimeout(3)
        worker = threading.Thread(target=agent.handle, args=(server, ("test",)), daemon=True)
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
        reader = agent.BufferedLineReader(client)

        def receive():
            line = reader.readline()
            self.assertTrue(line, "stream closed without an exit status")
            return json.loads(line)

        return send, receive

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


if __name__ == "__main__":
    unittest.main()
