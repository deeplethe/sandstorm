"""An incomplete warmup handshake must not prevent the agent from serving."""
import importlib.util
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent_warmup_start", Path(__file__).parents[1] / "sandstorm-agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class WarmupStart(unittest.TestCase):
    def start(self, line, expected_ready=False):
        code = f"import json,sys,time\nsys.stdout.write({line!r})\nsys.stdout.flush()\n"
        if expected_ready:
            code += "for raw in sys.stdin:\n req=json.loads(raw)\n print(json.dumps({'id':req['id'],'result':req['code']}),flush=True)\n"
        else:
            code += "time.sleep(30)"
        recipe = {"SANDSTORM_WARMUP_CMD": shlex.join([sys.executable, "-c", code]), "SANDSTORM_WARMUP_TIMEOUT": "1" if expected_ready else "0.05"}
        processes, errors, replies = [], [], []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            proc = popen(*args, **kwargs)
            processes.append(proc)
            return proc

        def start():
            try:
                agent._start_warmup()
                if expected_ready:
                    replies.append(agent._bridge_eval("ping"))
            except Exception as exc:
                errors.append(exc)

        with patch.object(agent, "RECIPE_ENV", recipe), patch.object(agent, "_warmup_ready", False), \
             patch.object(agent, "_warmup_proc", None), patch.object(agent.subprocess, "Popen", spawn):
            thread = threading.Thread(target=start, daemon=True)
            thread.start()
            thread.join(timeout=1.5)
            completed = not thread.is_alive()
            discarded = agent._warmup_proc is None
            ready = agent._warmup_ready
            stopped = all(proc.poll() is not None for proc in processes)
            # Always release baseline processes, including an incomplete
            # readline, so a failing regression cannot leave children behind.
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            thread.join(timeout=2)
            for proc in processes:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    stream.close()
        self.assertTrue(completed, "startup blocked on the ready line")
        self.assertEqual(errors, [])
        self.assertEqual(ready, expected_ready)
        self.assertEqual(discarded, not expected_ready)
        self.assertEqual(stopped, not expected_ready)
        if expected_ready:
            self.assertEqual(replies, [{"result_json": '"ping"', "exit_code": 0}])

    def test_partial_handshake_has_a_deadline(self):
        self.start('{"ready":')

    def test_invalid_handshake_discards_the_helper(self):
        self.start('[]\n')

    def test_valid_handshake_retains_a_usable_helper(self):
        self.start('{"ready":true}\n', expected_ready=True)


if __name__ == "__main__":
    unittest.main()
