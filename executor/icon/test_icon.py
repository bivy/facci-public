"""Builds the menu-bar icon and runs it with --print against a local server of the sample states.

`python3 executor/icon/test_icon.py`, on a Mac with swiftc. No window is shown.
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ICON = Path(__file__).resolve().parent
SAMPLES = ICON.parent / "docs" / "sample"


def sample(name):
    return json.loads((SAMPLES / f"{name}.json").read_text())


class Server:
    """`state` is what GET /api/state answers: a dict, or bytes as another program would send. `refuses` is the error a POST gets."""

    def __init__(self, state, refuses=None):
        self.state, self.posts = state, []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, body, status=200):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.reply(server.state) if self.path == "/api/state" else self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.posts.append((self.path, self.headers["Content-Type"], self.headers["Origin"], body))
                if refuses:
                    return self.reply({"error": refuses}, 400)
                server.state["executor"]["state"] = "paused" if body["paused"] else "running"
                self.reply({"ok": True})

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@unittest.skipUnless(shutil.which("swiftc"), "needs swiftc")
class IconTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, folder)
        subprocess.run([str(ICON / "build.sh"), folder], check=True, capture_output=True)
        cls.binary = f"{folder}/ExecutorIcon.app/Contents/MacOS/ExecutorIcon"

    def serve(self, state, refuses=None):
        server = Server(state, refuses)
        self.addCleanup(server.close)
        return server

    def icon(self, url, *args):
        done = subprocess.run([self.binary, "--print", *args], env={**os.environ, "FACCI_EXECUTOR_URL": url},
                              check=True, capture_output=True, text=True, timeout=20)
        return done.stdout.splitlines()

    def shown(self, state):
        return self.icon(self.serve(state).url)

    def test_running_and_waiting(self):
        lines = self.shown(sample("state"))
        self.assertEqual("title: ▶ 2  ⧗ 2", lines[0])
        for line in ("CPU: 7.0 of 10 cores, target 80%", "Memory: 19.5 GB, target 24.5 GB", "Disk: 277 GB free of 926 GB",
                     "Android build · shop-app · 4 min", "iPhone build · shop-app · needs 8 GB, 5 GB is free",
                     "button: Pause new jobs", "button: Open page"):
            self.assertIn(line, lines)

    def test_no_jobs(self):
        lines = self.shown(sample("state-empty"))
        self.assertEqual("title: ▶ 0  ⧗ 0", lines[0])
        self.assertIn("No job is running or waiting", lines)

    def test_low_disk(self):
        lines = self.shown(sample("state-low-disk"))
        self.assertEqual("title: Low disk", lines[0])
        self.assertIn("18.2 GB free; new jobs wait until 35 GB", lines)

    def test_paused_offers_resume_and_goes_before_low_disk(self):
        state = sample("state-low-disk")
        state["executor"]["state"] = "paused"
        lines = self.shown(state)
        self.assertEqual("title: Paused", lines[0])
        self.assertIn("button: Resume new jobs", lines)

    def test_stopped_executor(self):
        lines = self.shown(sample("state-stopped"))
        self.assertEqual("title: Off", lines[0])
        self.assertIn("The executor has stopped", lines)
        self.assertIn("CPU: not known", lines)
        self.assertIn("button: Pause new jobs (disabled)", lines)

    def test_no_answer(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{free.getsockname()[1]}"
        lines = self.icon(url)
        self.assertEqual("title: Off", lines[0])
        self.assertIn(f"No answer from {url}", lines)

    def test_another_program_on_the_port(self):
        for body in (b"<html>hello</html>", {"ok": True}):
            server = self.serve(body)
            lines = self.icon(server.url)
            self.assertEqual("title: Off", lines[0])
            self.assertIn(f"Another program answers at {server.url}", lines)

    def test_pause_outlives_a_restart_and_resume_ends_it(self):
        server = self.serve(sample("state"))
        self.assertEqual("title: Paused", self.icon(server.url, "--press")[0])
        self.assertEqual("title: Paused", self.icon(server.url)[0])
        self.assertEqual("title: ▶ 2  ⧗ 2", self.icon(server.url, "--press")[0])
        self.assertEqual([("/api/pause", "application/json", None, {"paused": True}),
                          ("/api/pause", "application/json", None, {"paused": False})], server.posts)

    def test_a_refused_pause_shows_the_words_and_changes_nothing(self):
        lines = self.icon(self.serve(sample("state"), refuses="the disk is full").url, "--press")
        self.assertEqual("title: ▶ 2  ⧗ 2", lines[0])
        self.assertIn("Not done: the disk is full", lines)
        self.assertIn("button: Pause new jobs", lines)


if __name__ == "__main__":
    unittest.main()
