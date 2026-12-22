"""Exercise short writes to the unbuffered warmup pipe."""
import importlib.util
import itertools
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent_short_writes", Path(__file__).parents[1] / "sandstorm-agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class ShortWrites(unittest.TestCase):
    def bridge(self, limit):
        read_fd, write_fd = os.pipe()
        original_write = os.write

        def short_write(fd, data):
            return original_write(fd, data[:limit]) if limit else 0

        stdin = SimpleNamespace(
            write=lambda data: short_write(write_fd, data),
            flush=lambda: None,
            fileno=lambda: write_fd,
        )
        reply_read, reply_write = os.pipe()
        os.write(reply_write, b'{"id":"1","result":"ok"}\n')
        os.close(reply_write)
        reply = os.fdopen(reply_read, "rb", buffering=0)
        proc = SimpleNamespace(stdin=stdin, stdout=reply)
        code = "console.log('你好🙂')" * 10
        try:
            with patch.object(agent, "_warmup_ready", True), patch.object(agent, "_warmup_proc", proc), \
                 patch.object(agent, "_req_id_counter", itertools.count(1)), patch.object(agent.os, "write", short_write):
                result = agent._bridge_eval(code)
        finally:
            reply.close()
            os.close(write_fd)
        with os.fdopen(read_fd, "rb") as reader:
            sent = reader.read()
        return result, sent, code

    def test_short_pipe_writes_deliver_the_entire_json_request(self):
        result, sent, code = self.bridge(7)
        self.assertEqual(sent, json.dumps({"id": "1", "code": code}).encode() + b"\n")
        self.assertEqual(result["exit_code"], 0)

    def test_zero_progress_is_reported_as_a_pipe_error(self):
        result, sent, _ = self.bridge(0)
        self.assertEqual(sent, b"")
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("warmup pipe", result["error"])


if __name__ == "__main__":
    unittest.main()
