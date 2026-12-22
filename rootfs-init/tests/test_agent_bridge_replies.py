"""Do not attribute another warmup request's result to the current caller."""
import importlib.util
import io
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("agent_bridge_replies", Path(__file__).parents[1] / "sandstorm-agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class BridgeReplies(unittest.TestCase):
    def reply(self, response):
        with tempfile.TemporaryFile() as stdin:
            proc = SimpleNamespace(stdin=stdin, stdout=io.BytesIO(json.dumps(response).encode() + b"\n"))
            with patch.object(agent, "_warmup_ready", True), patch.object(agent, "_warmup_proc", proc), \
                 patch.object(agent, "_req_id_counter", itertools.count(1)):
                return agent._bridge_eval("1 + 1")

    def test_mismatched_request_id_is_not_returned_as_success(self):
        result = self.reply({"id": "previous", "result": "wrong caller's output"})
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("id", result["error"])

    def test_missing_id_is_not_returned_as_success(self):
        self.assertEqual(self.reply({"result": 2})["exit_code"], 1)

    def test_non_object_reply_is_a_protocol_failure(self):
        self.assertEqual(self.reply([2])["exit_code"], 1)

    def test_matching_reply_without_result_preserves_empty_value(self):
        self.assertEqual(self.reply({"id": "1"}), {"result_json": "null", "exit_code": 0})

    def test_matching_null_result_is_valid(self):
        self.assertEqual(self.reply({"id": "1", "result": None}), {"result_json": "null", "exit_code": 0})

    def test_matching_error_keeps_the_diagnostic(self):
        self.assertEqual(self.reply({"id": "1", "error": "invalid code", "stack": "trace"}),
                         {"error": "invalid code", "stack": "trace", "exit_code": 1})


if __name__ == "__main__":
    unittest.main()
