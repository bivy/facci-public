"""What a caller says about its job: the options, stored on the job and shown (job_options.py)."""
import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
hs = support.load_module("heavy_slots", support.EXECUTOR / "heavy_slots.py")
options = jx.job_options

WORDS = ["--type", "python-tests", "--resource-key", "full", "--agent", "codex", "--session", "night checks",
         "--link", "ticket=https://example.org/12", "--label", "ticket=Ticket 12", "--label", "who=me", "--link", "run=https://example.org/r",
         "--output", "out", "--writes", "a", "--writes", "b", "--cache", "gradle", "--declaration", "gradle", "--keep-output", "3d", "--no-watch"]
STORED = {"type": "python-tests", "resource_key": "full", "added_by": {"agent": "codex", "session": "night checks"},
          "labels": [{"name": "ticket", "text": "Ticket 12", "url": "https://example.org/12"}, {"name": "who", "text": "me", "url": None},
                     {"name": "run", "text": "https://example.org/r", "url": "https://example.org/r"}],
          "folders": {"output": "out", "writes": ["a", "b"], "caches": ["gradle"], "declaration": "gradle", "keep_output": 259200},
          "watch": False}


class JobOptionsTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()

    def cli(self, *argv: str) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jx.main(["--store", str(self.dir / "store"), *argv])
        return code, out.getvalue(), err.getvalue()

    def shown(self, number: int = 1) -> Dict[str, Any]:
        return json.loads(self.cli("show", str(number), "--json")[1])

    def test_submit_stores_each_option_and_show_prints_it(self) -> None:
        code, _, err = self.cli("submit", "--priority", "checks", *WORDS, "--", "true")
        self.assertEqual(code, 0, err)
        shown = self.shown()
        self.assertEqual({name: shown[name] for name in STORED}, STORED)
        self.assertEqual((shown["watched"], shown["places"], shown["folder_rows"]), (None, [], []))

    def test_a_job_with_no_option_says_what_was_not_given(self) -> None:
        self.cli("submit", "--priority", "checks", "--", "true")
        shown = self.shown()
        self.assertEqual({name: shown[name] for name in ("resource_key", "added_by", "labels", "folders", "watch")},
                         {"resource_key": None, "added_by": {"agent": None, "session": None}, "labels": [], "folders": {}, "watch": True})

    def test_the_project_is_the_checkout_the_job_runs_in(self) -> None:
        (self.dir / "shop-app/.git").mkdir(parents=True)
        (self.dir / "shop-app/src").mkdir()
        self.cli("submit", "--priority", "checks", "--cwd", str(self.dir / "shop-app/src"), "--", "true")
        self.cli("submit", "--priority", "checks", "--cwd", str(self.dir), "--", "true")
        inside, alone = self.shown(1), self.shown(2)
        self.assertEqual((inside["project"], inside["project_root"]), ("shop-app", str(self.dir / "shop-app")))
        self.assertEqual((alone["project"], alone["project_root"]), (None, str(self.dir)))

    def test_run_passes_each_option_to_the_job(self) -> None:
        seen: List[dict] = []
        with mock.patch.object(hs, "BuildRun", lambda: mock.Mock(run=lambda cmd, *_, **words: seen.append(words) or 0)):
            self.assertEqual(hs.main(["run", "--kind", "interactive", "--units", "1", *WORDS, "--", "true"]), 0)
        self.assertEqual({name: seen[0]["type_name" if name == "type" else name] for name in STORED}, STORED)

    def test_a_keep_time_is_seconds_or_always(self) -> None:
        self.assertEqual([options.keep_time(text) for text in ("0", "12h", "3d", "always")], [0, 43200, 259200, "always"])
        for text in ("", "3", "3w", "-1d", "1.5h"):
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                options.keep_time(text)

    def test_a_label_without_a_name_or_a_text_is_refused(self) -> None:
        for text in ("ticket", "=x", "ticket="):
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                options.label_part("text")(text)

    def test_a_message_replaces_the_copied_line_and_one_that_raises_does_not(self) -> None:
        def broken(*_: Any) -> List[str]:
            raise RuntimeError("no")
        said: List[str] = []
        run = hs.BuildRun(err=said.append)
        run.report("copied", lambda job: [], 1)
        run.report("copied", lambda job: ["Job %d waits." % job, "Nothing to do."], 1)
        run.report("copied", broken)
        self.assertEqual(said[:3] + said[-1:], ["copied", "Job 1 waits.", "Nothing to do.", "copied"])
        self.assertEqual(len(said), 5)
        self.assertIn("broken failed (RuntimeError: no)", said[3])
