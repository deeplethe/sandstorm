"""The template's relative PATH belongs to its configured working directory."""
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "agent_app_cwd", Path(__file__).parents[1] / "sandstorm-agent.py"
)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class AppWorkingDirectory(unittest.TestCase):
    def test_relative_path_starts_the_program_in_its_own_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            command = root / "bin" / "start-app"
            command.write_text("#!/bin/sh\nprintf started > result\n")
            command.chmod(0o700)
            app = {"args": ["start-app"], "env": ["PATH=bin"], "cwd": directory}
            cmdline = "sandstorm.app=" + json.dumps(app).encode().hex()
            original_open = open
            original_spawn = os.posix_spawn
            children = []

            def read(path, *args, **kwargs):
                return io.StringIO(cmdline) if path == "/proc/cmdline" else original_open(path, *args, **kwargs)

            def spawn(*args, **kwargs):
                try:
                    pid = original_spawn(*args, **kwargs)
                except NotImplementedError:
                    # Some test hosts lack POSIX_SPAWN_SETSID. Session
                    # isolation is unchanged here; still run the real app.
                    kwargs.pop("setsid")
                    pid = original_spawn(*args, **kwargs)
                children.append(pid)
                return pid

            before = os.getcwd()
            with patch("builtins.open", read), patch.object(agent.os, "posix_spawn", spawn):
                agent._start_app()
            for pid in children:
                self.assertEqual(os.waitpid(pid, 0)[1], 0)
            self.assertEqual(os.getcwd(), before)
            self.assertTrue((root / "result").exists(), "relative PATH program never started")
            self.assertEqual((root / "result").read_text(), "started")

    def test_missing_program_restores_the_agents_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            app = {"args": ["missing"], "env": ["PATH=bin"], "cwd": directory}
            cmdline = "sandstorm.app=" + json.dumps(app).encode().hex()
            before = os.getcwd()
            with patch("builtins.open", return_value=io.StringIO(cmdline)):
                agent._start_app()
            self.assertEqual(os.getcwd(), before)


if __name__ == "__main__":
    unittest.main()
