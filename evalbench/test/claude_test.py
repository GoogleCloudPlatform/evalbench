import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from generators.models.claude import ClaudeGenerator


class _StubApi(BaseHTTPRequestHandler):
    """Records the request body and answers with `server.content`."""

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.server.bodies.append(json.loads(self.rfile.read(length)))
        reply = json.dumps({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "content": self.server.content,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


class ClaudeGeneratorTest(unittest.TestCase):
    """Goes through the real SDK: a mocked `create` accepts any argument."""

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _StubApi)
        self.server.bodies = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _generate(self, content):
        self.server.content = content
        url = f"http://127.0.0.1:{self.server.server_port}/v1"
        env = {
            "ANTHROPIC_VERTEX_BASE_URL": url,
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        }
        with patch.dict(os.environ, env):
            generator = ClaudeGenerator({
                "gcp_project_id": "test-project",
                "gcp_region": "us-east5",
                "vertex_model": "test-model",
                "base_prompt": "Write SQL: ",
                "max_tokens": 64,
            })
        generator.client.access_token = "test-token"
        return generator.generate("count users")

    def test_returns_sql_and_sends_no_sampling_parameters(self):
        sql = self._generate([{"type": "text", "text": "SELECT 1;"}])

        self.assertEqual(sql, "SELECT 1;")
        [body] = self.server.bodies
        self.assertEqual(
            body["messages"],
            [{"role": "user", "content": "Write SQL: count users"}])
        self.assertFalse({"temperature", "top_p", "top_k"} & body.keys())

    def test_reads_the_text_after_a_thinking_block(self):
        sql = self._generate([
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": "SELECT 1;"},
        ])

        self.assertEqual(sql, "SELECT 1;")

    def test_reply_without_text_is_an_error(self):
        """Scorers skip `None`, but would score an empty string."""
        thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
        blank = {"type": "text", "text": " "}
        for content in ([], [thinking], [blank], [thinking, blank]):
            with self.subTest(content=content):
                with self.assertLogs(level="ERROR") as logs:
                    sql = self._generate(content)

                self.assertIsNone(sql)
                self.assertIn("no text in the reply", logs.output[0])


if __name__ == "__main__":
    unittest.main()
