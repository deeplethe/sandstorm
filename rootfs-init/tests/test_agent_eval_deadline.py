"""A stalled warm runtime must not hold every later evaluation indefinitely."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent_eval_deadline", Path(__file__).parents[1] / "sandstorm-agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class EvaluationDeadline(unittest.TestCase):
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
