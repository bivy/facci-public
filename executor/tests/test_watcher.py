"""What a job writes outside its folders (docs/spec.md, Write watcher). RealTest needs macOS's sandbox and its system
log, and is skipped where they cannot be used, as inside another sandbox. The other classes use a stand-in for both."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
import messages  # noqa: E402 - from the folder load_module put on the path
import watcher  # noqa: E402

HOME = os.path.realpath(Path.home())
REFUSAL = "sandbox-exec: sandbox_apply: Operation not permitted\n"
BURST = """
import os, sys
for n in range(3000):
    folder = os.path.join(sys.argv[1], 'part%d' % (n % 7))
    os.makedirs(folder, exist_ok=True)
    open(os.path.join(folder, 'file%d' % n), 'w').close()
"""


def works_here() -> bool:
    try:
        reports = watcher.MacReports("executor-test-%d." % os.getpid(), ["/dev"], lambda path: None)
        try:
            return reports.mark(watcher.START_SECONDS)
        finally:
            reports.close()
    except watcher.FAILURES:
        return False


class Written:
    """Reports of the paths a test names."""
    answers = True

    def __init__(self, tag: str, allowed: List[str], seen: Callable[[str], None]) -> None:
        self.prefix, self.tag, self.allowed, self.seen, self.closed = ["watching"], tag, allowed, seen, False

    def mark(self, seconds: float) -> bool:
        return self.answers

    def close(self) -> None:
        self.closed = True


class Silent(Written):
    answers = False


class Case(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()
        self.store = jx.Store(self.dir / "store")
        self.copy = self.dir / "shop"
        self.copy.mkdir()

    def job(self, *command: str, env: Optional[Dict[str, str]] = None, **given: Any) -> dict:
        """A claimed job with an empty log."""
        number = self.store.submit(list(command) or ["true"], cwd=str(self.copy), priority="checks", mem_gb=0,
                                   env={"PATH": os.environ["PATH"]} if env is None else env, **given)
        self.store.claim(number)
        job = self.store.job(number)
        Path(job["log"]).parent.mkdir(parents=True, exist_ok=True)
        Path(job["log"]).touch()
        return job

    def start(self, job: dict, reports: Any = Written) -> Any:
        return watcher.start(self.store, job, job["command"], [str(self.copy)], reports)

    def watched(self, job: dict) -> Optional[str]:
        return self.store.job(job["id"])["watched"]


class PlaceTest(unittest.TestCase):
    def test_a_path_is_cut_to_its_tools_folder(self) -> None:
        for path, place in {
                "/Users/x/.npm/_cacache/index/5a": "~/.npm",
                "/Users/x/.gitconfig": "~/.gitconfig",
                "/Users/x/.cache/uv/wheels/a": "~/.cache/uv",
                "/Users/x/.local/share/pnpm/store/a": "~/.local/share/pnpm",
                "/Users/x/Library/Caches/org.swift.swiftpm/a/b": "~/Library/Caches/org.swift.swiftpm",
                "/Users/x/Library/Application Support/Google/Chrome/a": "~/Library/Application Support/Google",
                "/Users/x/Library/Preferences/com.shop.plist": "~/Library/Preferences",
                "/Users/x/Pictures/import/2026/a.png": "~/Pictures/import",
                "/Users/x/Downloads/a.zip": "~/Downloads",
                "/Users/x/notes.txt": "~",
                "/Users/xy/a/b": "/Users/xy",
                "/private/tmp/shop-db.x81/data": "/private/tmp",
                "/private/tmpfiles/a/b": "/private/tmpfiles/a",
                "/private/var/tmp/a": "/private/var/tmp",
                "/private/var/folders/yt/8f/T/pip-1/a": "/private/var/folders/yt/8f/T",
                "/private/var/folders/yt/8f/C/com.shop/a": "/private/var/folders/yt/8f/C/com.shop",
                "/Users/x/projects/shop/.git/worktrees/two/index.lock": "~/projects/shop/.git",
                "/Users/x/projects/shop/.github/a": "~/projects/shop",
                "/opt/homebrew/lib/a": "/opt/homebrew",
                "/a": "/"}.items():
            with self.subTest(path=path):
                self.assertEqual(watcher.place_of(path, "/Users/x"), place)

    def test_a_folder_made_is_a_place_itself(self) -> None:
        self.assertEqual(watcher.place_of("/Users/x/Pictures/import", "/Users/x", folder=True), "~/Pictures/import")


class StartTest(Case):
    """What `start` and `finish` record, whatever the system."""

    def test_a_watched_job_records_each_place_once(self) -> None:
        job = self.job()
        watch = self.start(job)
        self.assertEqual(watch.command, ["watching", "true"])
        for n in range(3000):
            watch.reports.seen("%s/.npm/file%d" % (HOME, n))
        watch.reports.seen("/private/tmp/a")
        watch.finish(0)
        self.assertEqual((self.watched(job), self.store.places(job["id"])), ("watched", ["/private/tmp", "~/.npm"]))
        self.assertTrue(watch.reports.closed)

    def test_two_attempts_of_a_job_have_two_tags(self) -> None:
        job = self.job()
        tags = [self.start(job).reports.tag for _ in range(2)]
        self.assertNotEqual(*tags)

    def test_the_jobs_folders_the_store_and_dev_are_allowed(self) -> None:
        self.assertEqual(self.start(self.job()).reports.allowed, [str(self.copy), str(self.dir / "store"), "/dev"])

    def test_a_job_may_ask_to_go_unwatched(self) -> None:
        job = self.job(watch=False)
        self.assertIsNone(self.start(job))
        self.assertEqual(self.watched(job), "not watched: the caller asked for it")

    def test_a_watcher_that_cannot_start_leaves_the_job_unwatched(self) -> None:
        def broken(*_: Any) -> Any:
            raise FileNotFoundError(2, "No such file or directory", "/usr/bin/log")
        for reports, why in ((broken, "No such file or directory: '/usr/bin/log'"), (Silent, "the system log did not answer in 5 s")):
            with self.subTest(why=why):
                job = self.job()
                self.assertIsNone(self.start(job, reports))
                self.assertRegex(self.watched(job) or "", "^not watched: .*%s$" % why)

    def test_a_log_that_stops_during_the_job_is_said_and_its_places_stay(self) -> None:
        job = self.job()
        watch = self.start(job)
        watch.reports.seen("/private/tmp/a")
        watch.reports.answers = False
        watch.finish(0)
        self.assertEqual((self.watched(job), self.store.places(job["id"])),
                         ("not watched: the system log stopped answering during the job", ["/private/tmp"]))

    def test_a_command_that_is_not_there_fails_as_it_does_unwatched(self) -> None:
        job = self.job("./gone.sh")
        self.assertIsNone(self.start(job))
        self.assertEqual(self.watched(job), "not watched: its command is not found")

    def test_builds_browsers_and_codex_run_unwatched_from_the_start(self) -> None:
        for command, name, why in (
                (["true"], "iphone-build", "Xcode"),
                (["xcrun", "xcodebuild", "build"], None, "Xcode"),
                (["./gradlew", "assembleDebug"], None, "Gradle's daemon"),
                (["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--headless"], "web-tests", "Chromium"),
                (["codex", "exec", "go"], "script", "Codex"),
                (["bash", "-o", "pipefail", "-c", "cd android && ./gradlew assembleDebug|tail -5"], None, "Gradle's daemon"),
                (["bash", "-c", "(swift test)"], "checks", "Swift"),
                (["scripts/build.sh"], "gradlew", "Gradle's daemon")):
            with self.subTest(command=command):
                job = self.job(*command, type=name)
                self.assertIsNone(self.start(job))
                self.assertRegex(self.watched(job) or "", "^not watched: .*%s" % why)
        self.assertEqual([row["type"] for row in self.store.unwatched()],
                         ["android-build", "browser", "codex", "iphone-build", "swift-tests"])


class RefusedTest(Case):
    """A job whose own sandbox macOS refused."""

    def end(self, output: str, exit_code: int, **given: Any) -> dict:
        job = self.job(**given)
        watch = self.start(job)
        Path(job["log"]).write_text("building\n" + output)
        watch.finish(exit_code)
        self.store.finish(job["id"], job["attempt"], "failed" if exit_code else "succeeded", exit_code)
        return self.store.job(job["id"])

    def test_its_type_joins_the_list_and_the_session_is_told(self) -> None:
        for name, output in (("evaluation", REFUSAL), ("web-tests", "sandbox initialization failed: Operation not permitted\n")):
            with self.subTest(output=output):
                job = self.end(output, 1, type=name)
                self.assertIn("job %d failed under the write watcher (%s); this type now runs unwatched: run it again"
                              % (job["id"], watcher.REFUSED_REASON), messages.ended(self.store, job))
                again = self.job(type=name)
                self.assertIsNone(self.start(again))
                self.assertEqual(self.watched(again), "not watched: " + watcher.REFUSED_REASON)
                self.assertEqual(self.store.job(job["id"])["state"], "failed")

    def test_a_job_that_passed_or_failed_for_another_reason_stays_watched(self) -> None:
        self.end(REFUSAL, 0, type="evaluation")
        self.end("rm: /x: Operation not permitted\n", 1, type="evaluation")
        self.assertNotIn("evaluation", [row["type"] for row in self.store.unwatched()])


@unittest.skipUnless(works_here(), "no sandbox or system log to use here")
class RealTest(Case):
    """macOS's sandbox and system log."""

    def begin(self, *command: str) -> Any:
        """(the job, its watch, its process), started."""
        job = self.job(*command)
        watch = self.start(job, watcher.MacReports)
        self.assertIsNotNone(watch, self.watched(job))
        return job, watch, subprocess.Popen(watch.command, cwd=self.copy, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def end(self, job: dict, watch: Any, process: Any) -> str:
        output, _ = process.communicate(timeout=30)
        Path(job["log"]).write_text(output)
        watch.finish(process.returncode)
        self.assertEqual(self.watched(job), "watched")
        return output

    def run_job(self, *command: str) -> Any:
        begun = self.begin(*command)
        return begun[0], self.end(*begun)

    def test_two_jobs_at_once_are_told_apart(self) -> None:
        one, two = (self.begin("sh", "-c", "mkdir -p ~/%s/a; touch ~/%s/a/b" % (name, name)) for name in (".one", ".two"))
        self.end(*one)
        self.end(*two)
        self.assertEqual([self.store.places(begun[0]["id"]) for begun in (one, two)], [["~/.one"], ["~/.two"]])

    def test_a_folder_of_the_job_is_never_reported(self) -> None:
        job, _ = self.run_job("sh", "-c", "touch a; mkdir b; touch b/c; mv a b; xattr -w x y b/c; rm -r b; echo > /dev/null")
        self.assertEqual(self.store.places(job["id"]), [])

    def test_three_thousand_files_are_one_place(self) -> None:
        job, _ = self.run_job(sys.executable, "-c", BURST, HOME + "/.burst")
        self.assertEqual(self.store.places(job["id"]), ["~/.burst"])

    def test_an_attribute_is_a_write(self) -> None:
        (Path(HOME) / ".marked").mkdir()
        (Path(HOME) / ".marked/a").touch()
        job, _ = self.run_job("sh", "-c", "xattr -w com.shop.x 'a xattr:b' ~/.marked/a")
        self.assertEqual(self.store.places(job["id"]), ["~/.marked"])

    def test_a_set_uid_program_still_runs(self) -> None:
        self.assertEqual(self.run_job("sh", "-c", "[ $(ps -o pid= -p $$) = $$ ] && echo same")[1], "same\n")

    def test_a_set_gid_program_still_runs(self) -> None:
        self.assertNotIn("not permitted", self.run_job("/bin/sh", "-c", "/usr/bin/write 2>&1; exit 0")[1])

    def test_the_commands_exit_code_is_the_jobs(self) -> None:
        self.assertEqual([subprocess.run(self.start(self.job("sh", "-c", text), watcher.MacReports).command).returncode
                          for text in ("exit 3", "kill -9 $$")], [3, -9])

    def test_a_long_job_is_read_while_it_runs_so_its_end_is_quick(self) -> None:
        job, watch, process = self.begin("sh", "-c", "touch ~/.early; echo done; sleep 60")
        self.addCleanup(process.stdout.close)
        self.assertEqual(process.stdout.readline(), "done\n")
        self.assertTrue(watch.reports.mark(watcher.START_SECONDS))
        self.assertEqual(watch.places, {"~/.early"})  # known an hour before the end as well
        process.kill()
        process.wait()
        began = time.monotonic()
        watch.finish(137)
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual(self.store.places(job["id"]), ["~/.early"])

    def test_a_script_whose_own_sandbox_is_refused_joins_the_list(self) -> None:
        job = self.job("sh", "-c", "sandbox-exec -p '(version 1)(allow default)' true", type="evaluation")
        watch = self.start(job, watcher.MacReports)
        with open(job["log"], "wb") as log:
            code = subprocess.run(watch.command, stdout=log, stderr=log).returncode
        watch.finish(code)
        self.assertIn("evaluation", [row["type"] for row in self.store.unwatched()])
