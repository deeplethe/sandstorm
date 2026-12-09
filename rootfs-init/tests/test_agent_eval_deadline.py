"""A stalled warm runtime must not hold every later evaluation indefinitely."""
import importlib.util
from contextlib import contextmanager
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent_eval_deadline", Path(__file__).parents[1] / "sandstorm-agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class EvaluationDeadline(unittest.TestCase):
    def request(self, code="query", **options):
        replies = []
        request = json.dumps({"action": "eval", "code": code, **options}).encode()
        conn = SimpleNamespace(sendall=lambda data: replies.append(json.loads(data)))
        reader = SimpleNamespace(readline=lambda: request)
        agent._handle_request(conn, reader)
        self.assertEqual(len(replies), 1)
        return replies[0]

    @contextmanager
    def recipe(self, restart_mode="ready"):
        processes = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            proc = popen(*args, **kwargs)
            processes.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "helper.py"
            script.write_text(
                "import json,os,sys,time\n"
                "from pathlib import Path\n"
                "state = Path(sys.argv[1])\n"
                "count = int(state.read_text()) if state.exists() else 0\n"
                "state.write_text(str(count + 1))\n"
                "if count and sys.argv[2] != 'ready':\n"
                "    sys.stdout.write('[]\\n' if sys.argv[2] == 'invalid' else '{\"ready\":')\n"
                "    sys.stdout.flush(); time.sleep(30)\n"
                "else:\n"
                "    print(json.dumps({'ready': True}), flush=True)\n"
                "    for line in sys.stdin:\n"
                "        request = json.loads(line)\n"
                "        if request['code'] == 'stall': time.sleep(30)\n"
                "        print(json.dumps({'id': request['id'], 'result': {'pid': os.getpid(), 'code': request['code']}}), flush=True)\n"
            )
            recipe = {"SANDSTORM_WARMUP_CMD": shlex.join([sys.executable, "-u", str(script), str(Path(directory) / "starts"), restart_mode]),
                      "SANDSTORM_WARMUP_TIMEOUT": "120"}
            with patch.object(agent, "RECIPE_ENV", recipe), patch.object(agent, "AGENT_LANG", "node"), \
                    patch.object(agent, "_warmup_proc", None), patch.object(agent, "_warmup_ready", False), \
                    patch.object(agent.subprocess, "Popen", spawn):
                try:
                    agent._start_warmup()
                    self.assertTrue(agent._warmup_ready)
                    yield processes
                finally:
                    for proc in processes:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait()
                        for stream in (proc.stdin, proc.stdout, proc.stderr):
                            stream.close()

    def test_eval_after_timeout_starts_a_fresh_ready_helper(self):
        with self.recipe() as processes:
            first = processes[0]
            reply = self.request("stall", timeout=0.05)
            self.assertIn("timed out", reply["error"])
            self.assertEqual(reply["exit_code"], 1)
            self.assertIsNotNone(first.poll())
            self.assertIsNone(agent._warmup_proc)
            reply = self.request("recovered", timeout=2)
            self.assertEqual(reply.get("exit_code"), 0, reply)
            self.assertEqual(len(processes), 2)
            self.assertNotEqual(processes[1].pid, first.pid)
            self.assertEqual(json.loads(reply["result_json"]), {"pid": processes[1].pid, "code": "recovered"})

    def test_restart_handshake_failure_never_returns_a_result(self):
        for mode in ("partial", "invalid"):
            with self.subTest(mode=mode), self.recipe(mode) as processes:
                self.assertIn("timed out", self.request("stall", timeout=0.05)["error"])
                started = time.monotonic()
                reply = self.request("recovered", timeout=0.1)
                self.assertLess(time.monotonic() - started, 0.8)
                self.assertEqual(reply["exit_code"], 1)
                self.assertNotIn("result_json", reply)
                self.assertIn("timed out" if mode == "partial" else "restart did not become ready", reply["error"])
                self.assertEqual(len(processes), 2)
                self.assertTrue(all(proc.poll() is not None for proc in processes))
                self.assertIsNone(agent._warmup_proc)
                self.assertFalse(agent._warmup_ready)

    def test_null_and_omitted_timeouts_use_the_default(self):
        with self.recipe() as processes:
            for options in ({}, {"timeout": None}):
                with self.subTest(options=options):
                    reply = self.request("default", **options)
                    self.assertEqual(reply.get("exit_code"), 0, reply)
                    self.assertEqual(json.loads(reply["result_json"]), {"pid": processes[0].pid, "code": "default"})
            self.assertEqual(len(processes), 1)

    def test_invalid_timeouts_leave_the_healthy_helper_usable(self):
        values = ["5", True, False, 0, -1, float("inf"), float("nan"), 10 ** 1000,
                  threading.TIMEOUT_MAX * 2, [], {}]
        with self.recipe() as processes:
            for value in values:
                with self.subTest(value=value):
                    reply = self.request(timeout=value)
                    self.assertEqual(reply.get("exit_code"), 1, reply)
                    self.assertTrue(reply.get("error", "").startswith("warmup timeout must be"), reply)
                    self.assertNotIn("traceback", reply)
            reply = self.request("still ready", timeout=2)
            self.assertEqual(reply.get("exit_code"), 0, reply)
            self.assertEqual(json.loads(reply["result_json"]), {"pid": processes[0].pid, "code": "still ready"})
            self.assertEqual(len(processes), 1)

    def run_helper(self, script, code="query", held_lock=False, success=False):
        proc = subprocess.Popen([sys.executable, "-u", "-c", script], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
        replies, errors = [], []

        def evaluate():
            try:
                request = json.dumps({"action": "eval", "code": code, "timeout": 0.1 if not success else 2}).encode()
                conn = SimpleNamespace(sendall=lambda data: replies.append(json.loads(data)))
                reader = SimpleNamespace(readline=lambda: request)
                agent._handle_request(conn, reader)
            except Exception as error:
                errors.append(error)

        if held_lock:
            agent._warmup_lock.acquire()
        with patch.object(agent, "_warmup_proc", proc), patch.object(agent, "_warmup_ready", True), \
                patch.object(agent, "AGENT_LANG", "node"):
            worker = threading.Thread(target=evaluate, daemon=True)
            started = time.monotonic()
            worker.start()
            worker.join(1.0 if not success else 3)
            completed = not worker.is_alive()
            elapsed = time.monotonic() - started
            discarded = agent._warmup_proc is None and not agent._warmup_ready
            stopped = proc.poll() is not None
            if held_lock:
                agent._warmup_lock.release()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            worker.join(2)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
        self.assertEqual(errors, [])
        self.assertTrue(completed, "evaluation remained blocked beyond its deadline")
        if success:
            self.assertEqual(json.loads(replies[0]["result_json"]), code)
            self.assertFalse(discarded)
        else:
            self.assertLess(elapsed, 0.8)
            self.assertEqual(replies[0]["exit_code"], 1)
            self.assertIn("timed out", replies[0]["error"])
            self.assertEqual(discarded, not held_lock)
            self.assertEqual(stopped, not held_lock)

    def test_a_partial_reply_has_a_deadline(self):
        self.run_helper("import sys,time; sys.stdin.readline(); sys.stdout.write('{'); sys.stdout.flush(); time.sleep(30)")

    def test_a_helper_that_does_not_read_input_has_a_deadline(self):
        self.run_helper("import time; time.sleep(30)", code="x" * (1024 * 1024))

    def test_waiting_for_another_evaluation_uses_the_same_budget(self):
        self.run_helper("import time; time.sleep(30)", held_lock=True)

    def test_a_healthy_helper_keeps_its_full_unicode_result(self):
        script = ("import json,sys\nfor line in sys.stdin:\n"
                  " request=json.loads(line); print(json.dumps({'id':request['id'],'result':request['code']}),flush=True)\n")
        self.run_helper(script, code="你好😀" * 1000, success=True)


if __name__ == "__main__":
    unittest.main()
