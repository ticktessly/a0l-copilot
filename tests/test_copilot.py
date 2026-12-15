"""Copilot provider against a local server: the exchange, its cache, the host it names, and chat completions.

Run from the repository root:

    uv run python -m unittest discover tests

The tests import A0 Lite's own code (its extension system and loader) from
A0LITE_SRC, which defaults to ~/a0lite/a0lite. Every run uses a temporary
A0LITE_HOME; the plugin under test is copied into it as an installed plugin.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SOURCE = Path(os.environ.get("A0LITE_SRC", Path.home() / "a0lite" / "a0lite"))
sys.path.insert(0, str(SOURCE))

HOME = tempfile.mkdtemp(prefix="a0l-copilot-test-")
os.environ["A0LITE_HOME"] = HOME
os.environ["HOME"] = HOME
installed = Path(HOME) / "config" / ".a0lite" / "plugins" / "ticktessly" / "a0l_copilot"
installed.parent.mkdir(parents=True)
shutil.copytree(REPO, installed, ignore=shutil.ignore_patterns(".git", ".venv", "tests", "__pycache__"))

from core import config, extensions  # noqa: E402

extensions.load([])
from extensions import llm  # noqa: E402
from plugins.ticktessly.a0l_copilot.extensions import copilot  # noqa: E402


class Server(BaseHTTPRequestHandler):
    exchanges = 0
    autos = 0
    auto_tiers = []
    auto_down = False
    asked = []  # (path, headers, body) of the chat requests that arrived

    def log_message(self, *args):  # keep the test output clean
        pass

    def answer(self, body: bytes, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/copilot_internal/v2/token":
            type(self).exchanges += 1
            if self.headers["Authorization"] != "token ghu_test":
                self.send_response(401)
                self.end_headers()
                return
            api = f"http://127.0.0.1:{self.server.server_port}"
            self.answer(json.dumps({"token": "tid_test", "expires_at": int(time.time()) + 1800,
                                    "endpoints": {"api": api}}).encode())
        elif self.path == "/models":
            self.answer(b'{"data": [{"id": "b"}, {"id": "a"}]}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/auto":
            type(self).autos += 1
            type(self).auto_tiers.append(body.get("tier"))
            if type(self).auto_down or self.headers.get("X-GitHub-Api-Version") != "2026-08-01":
                self.send_response(404)
                self.end_headers()
                return
            self.answer(json.dumps({"session_token": "sess_test", "expires_at": int(time.time()) + 86400,
                                    "selected_model": {"id": "picked", "supported_endpoints": ["/chat/completions"]}}).encode())
            return
        if body.get("model") == "picked" and self.headers.get("Copilot-Session-Token") != "sess_test":
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error": {"code": "model_not_supported"}}')
            return
        type(self).asked.append((self.path, dict(self.headers), body))
        lines = b'data: {"choices": [{"delta": {"content": "hello"}}]}\n\ndata: [DONE]\n\n'
        self.answer(lines, "text/event-stream")


class CopilotTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)
        copilot.TOKEN_URL = f"http://127.0.0.1:{cls.server.server_port}/copilot_internal/v2/token"

    def setUp(self):
        config.save({"provider": "copilot", "model": "a"})
        Server.exchanges, Server.autos, Server.asked, Server.auto_tiers = 0, 0, [], []
        Server.auto_down = False
        copilot.exchanged.clear()
        copilot.auto_sessions.clear()

    def test_preset_is_registered(self):
        self.assertIs(llm.PRESETS["copilot"], copilot.PRESET)
        self.assertEqual(config.load()["providers"]["copilot"], copilot.PRESET)

    def test_not_signed_in(self):
        config.set_env(copilot.TOKEN, "")
        with self.assertRaisesRegex(RuntimeError, "Not signed in"):
            asyncio.run(llm.models(llm.current()[0]))

    def test_exchange_is_cached_and_names_the_host(self):
        config.set_env(copilot.TOKEN, "ghu_test")
        provider = llm.current()[0]
        self.assertEqual(asyncio.run(llm.models(provider)),
                         ["auto", "auto/balance", "auto/efficiency", "auto/intelligence", "a", "b"])
        reply = asyncio.run(llm.complete([{"role": "user", "content": "hi"}], lambda text: None))
        self.assertEqual(reply["content"], "hello")
        self.assertEqual(Server.exchanges, 1)  # one exchange served both requests
        path, headers, body = Server.asked[0]
        self.assertEqual(path, "/chat/completions")  # served by the host the exchange named, not the preset's
        self.assertEqual(headers["Authorization"], "Bearer tid_test")
        self.assertEqual(headers["Copilot-Integration-Id"], "vscode-chat")
        self.assertEqual(body["model"], "a")

    def test_models_list_auto_first(self):
        config.set_env(copilot.TOKEN, "ghu_test")
        self.assertEqual(asyncio.run(llm.models(llm.current()[0]))[:4],
                         ["auto", "auto/balance", "auto/efficiency", "auto/intelligence"])

    def test_auto_picks_a_model_and_sends_its_session(self):
        config.set_env(copilot.TOKEN, "ghu_test")
        config.save({"model": "auto"})
        provider = llm.current()[0]
        for _ in range(2):
            reply = asyncio.run(llm.complete([{"role": "user", "content": "hi"}], lambda text: None))
            self.assertEqual(reply["content"], "hello")
        self.assertEqual(Server.autos, 1)  # one pick served both requests
        self.assertEqual(Server.auto_tiers, ["balance"])  # plain `auto` asks at the default tier
        path, headers, body = Server.asked[-1]
        self.assertEqual(body["model"], "picked")
        self.assertEqual(headers["Copilot-Session-Token"], "sess_test")

    def test_auto_tier_asks_for_that_tier(self):
        config.set_env(copilot.TOKEN, "ghu_test")
        config.save({"model": "auto/intelligence"})
        asyncio.run(llm.complete([{"role": "user", "content": "hi"}], lambda text: None))
        self.assertEqual(Server.auto_tiers, ["intelligence"])

    def test_auto_without_a_session_leaves_the_model_out(self):
        config.set_env(copilot.TOKEN, "ghu_test")
        config.save({"model": "auto"})
        Server.auto_down = True
        reply = asyncio.run(llm.complete([{"role": "user", "content": "hi"}], lambda text: None))
        self.assertEqual(reply["content"], "hello")
        self.assertNotIn("model", Server.asked[-1][2])


if __name__ == "__main__":
    unittest.main()
