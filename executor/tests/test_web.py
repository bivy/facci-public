"""The page's server: its addresses, and which writes it takes (docs/spec.md, Page and data)."""
import http.client
import json
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

EXECUTOR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXECUTOR))
import web  # noqa: E402


class Recorder(web.Samples):
    """The samples, and the changes that got through."""

    def __init__(self):
        super().__init__()
        self.taken = []

    def pause(self, change):
        self.taken.append(("pause", change))

    def cancel(self, number):
        if number == 9:
            raise ValueError("job 9 is not queued or running")
        self.taken.append(("cancel", number))

    def put_first(self, number):
        self.taken.append(("raise", number))

    def put_back(self, number):
        self.taken.append(("lower", number))

    def free(self, number):
        self.taken.append(("free", number))

    def change_settings(self, change):
        self.taken.append(("settings", change))


class WebTest(unittest.TestCase):
    def setUp(self):
        self.source = Recorder()
        self.server = web.server(self.source, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.own = "127.0.0.1:%d" % self.server.server_port

    def ask(self, method, path, body=None, **headers):
        """(status, content type, body) of one request; a header given as None is left out."""
        sent = {"Host": self.own, "Content-Type": "application/json" if method == "POST" else None}
        sent.update({name.replace("_", "-"): value for name, value in headers.items()})
        con = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(con.close)
        con.request(method, path, body, {name: value for name, value in sent.items() if value is not None})
        answer = con.getresponse()
        return answer.status, answer.getheader("Content-Type"), answer.read()

    def test_no_other_site_may_frame_the_page(self):
        with urllib.request.urlopen("http://%s/" % self.own) as answer:
            self.assertEqual("frame-ancestors 'self'", answer.headers["Content-Security-Policy"])

    def test_each_read_address_answers_its_sample(self):
        for path, name in (("state", "state"), ("load", "load"), ("types", "types"), ("disk", "disk"), ("settings", "settings")):
            status, kind, body = self.ask("GET", "/api/" + path)
            self.assertEqual((200, "application/json"), (status, kind), path)
            self.assertEqual(json.loads((web.SAMPLES / (name + ".json")).read_text()), json.loads(body), path)
        self.assertEqual(812, json.loads(self.ask("GET", "/api/jobs/812")[2])["id"])
        self.assertEqual({"text", "next", "ended"}, set(json.loads(self.ask("GET", "/api/jobs/812/log?from=0")[2])))

    def test_the_page_and_its_scripts_are_served_and_nothing_else(self):
        self.assertEqual((200, "text/html; charset=utf-8"), self.ask("GET", "/")[:2])
        self.assertEqual((200, "text/javascript; charset=utf-8"), self.ask("GET", "/page/parts.js")[:2])
        for path in ("/page/../web.py", "/page/..%2fweb.py", "/web.py", "/api/jobs/999999", "/api/other"):
            self.assertEqual(404, self.ask("GET", path)[0], path)

    def test_a_read_under_another_sites_name_is_refused(self):
        self.assertEqual(403, self.ask("GET", "/api/state", Host="rebound.example:8791")[0])

    def test_the_pages_own_writes_and_a_command_lines_are_taken(self):
        for path, body in (("/api/pause", '{"paused": true}'), ("/api/jobs/812/cancel", "{}"), ("/api/jobs/808/free", "{}"),
                           ("/api/jobs/817/raise", "{}"), ("/api/jobs/816/lower", "{}"),
                           ("/api/settings", '{"capacity": {"cpu_target_pct": 70}}')):
            status, _, answer = self.ask("POST", path, body, Origin="http://" + self.own)
            self.assertEqual((200, {"ok": True}), (status, json.loads(answer)), path)
        self.assertEqual(200, self.ask("POST", "/api/pause", '{"paused": false}')[0])  # no Origin: the icon, curl
        self.assertEqual([("pause", {"paused": True}), ("cancel", 812), ("free", 808), ("raise", 817), ("lower", 816), ("settings", {"capacity": {"cpu_target_pct": 70}}),
                          ("pause", {"paused": False})], self.source.taken)

    def test_a_write_from_another_page_or_machine_is_refused_in_words(self):
        for headers in ({"Origin": "https://example.com"}, {"Origin": "http://127.0.0.1:1"}, {"Origin": "null"},
                        {"Host": "mac.local:8791"}, {"Content_Type": "text/plain"}, {"Content_Type": None}):
            status, _, answer = self.ask("POST", "/api/pause", '{"paused": true}', **headers)
            self.assertEqual(400, status, headers)
            self.assertTrue(json.loads(answer)["error"], headers)
        self.assertEqual([], self.source.taken)
        self.assertEqual("127.0.0.1", self.server.server_address[0])  # no other machine reaches it

    def test_a_refused_change_says_why(self):
        status, _, answer = self.ask("POST", "/api/jobs/9/cancel", "{}")
        self.assertEqual((400, {"error": "job 9 is not queued or running"}), (status, json.loads(answer)))
        for body in ("", "not json", " " * (web.MAX_BODY + 1)):
            self.assertEqual(400, self.ask("POST", "/api/pause", body)[0])
        self.assertEqual([], self.source.taken)

    def test_a_failed_read_is_one_answer_and_the_server_goes_on(self):
        self.source.disk_use = lambda: 1 / 0
        status, _, answer = self.ask("GET", "/api/disk")
        self.assertEqual(500, status)
        self.assertIn("ZeroDivisionError", json.loads(answer)["error"])
        self.assertEqual(200, self.ask("GET", "/api/state")[0])


if __name__ == "__main__":
    unittest.main()
