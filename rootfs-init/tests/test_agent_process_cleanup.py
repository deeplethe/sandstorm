"""Termination should not wait on the process leader's own zombie."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import time
import unittest

spec = importlib.util.spec_from_file_location(
    "agent_process_cleanup", Path(__file__).parents[1] / "sandstorm-agent.py"
)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class ProcessCleanup(unittest.TestCase):
    def process(self, ignore_term=False):
        code = "import signal, time; "
        if ignore_term:
            code += "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        code += "print('ready', flush=True); time.sleep(60)"
        child = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE,
            start_new_session=True,
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)
        self.assertEqual(child.stdout.readline(), b"ready\n")
        return child

    def test_cooperative_process_does_not_use_the_kill_grace_period(self):
        child = self.process()
        started = time.monotonic()
        agent._kill_process_group(child, grace=0.6)
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertIsNotNone(child.returncode)

    def test_process_ignoring_term_is_still_killed_and_reaped(self):
        child = self.process(ignore_term=True)
        agent._kill_process_group(child, grace=0.05)
        self.assertEqual(child.returncode, -9)


if __name__ == "__main__":
    unittest.main()
