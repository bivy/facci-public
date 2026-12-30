"""The calls between the parts, what a part records, the pause, and the executor started from its folder alone
(docs/spec.md, Calls between the parts; Database writes; Pause, cancel and free)."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
import host_budget  # noqa: E402
import job_store  # noqa: E402
import start_order  # noqa: E402

# Runs in a copy of executor/: submits one job, passes until it ends, prints its record.
DRIVE = """
import json, sys, time
import host_budget
import job_executor as jx
store = jx.Store(sys.argv[1])
read = lambda: host_budget.Host(at=time.time(), cpu_busy_pct=0, mem_used_gb=0, pressure=1, load1=None, runnable=None, cpu_sys=None, disk_xfrs=None)
executor = jx.Executor(store, read=read, budget=host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={}))
number = store.submit(["/bin/sh", "-c", "echo $GREETING; exit 3"], priority="checks", mem_gb=0)
end = time.time() + 30
while time.time() < end and store.job(number)["state"] in ("queued", "running"):
    executor.pass_once()
    time.sleep(0.1)
executor.pass_once()
print(json.dumps(jx.public(store, store.job(number))))
executor.close()
"""
NOTE = "import os\ndef note(text):\n    open(os.environ['NOTES'], 'a').write(text + '\\n')\n"
# Slice modules that note each call.
CALLED = {
    "folders.py": NOTE + """
from typing import NamedTuple
class Prepared(NamedTuple):
    env: dict
    command: list
    allowed: list
def waits(store, queued, running): return {}
def sweep(store): note('sweep')
def prepare(store, job, attempt, env):
    note('prepare')
    return Prepared({'GREETING': 'hello'}, job['command'], ['/given'])
def settle(store, job, attempt):
    note('settle ' + store.job(job['id'])['state'])
""",
    "watcher.py": NOTE + """
class Seen:
    def __init__(self, store, job, command): self.store, self.job, self.command = store, job, ['/usr/bin/env', 'WATCH=1'] + command
    def finish(self, code):
        note('finish %d' % code)
        self.store.set_watched(self.job['id'], 'watched')
        self.store.add_places(self.job['id'], ['~/.npm', '~/.npm'])
def start(store, job, command, allowed):
    note('start ' + ' '.join(allowed))
    return Seen(store, job, command)
""",
}
RAISES = {
    "folders.py": "\n".join("def %s(*args): raise RuntimeError('broken')" % name for name in ("waits", "prepare", "settle", "sweep")),
    "watcher.py": "class Watch: pass\ndef start(*args): raise RuntimeError('broken')",
    "learned_needs.py": "\n".join("def %s(*args): raise RuntimeError('broken')" % name for name in ("planned", "usual", "classes")),
    "callers.py": "", "messages.py": "",
}


class AloneTest(unittest.TestCase):
    """The executor from a copy of executor/, on a home with no other file and no device provider."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()
        (self.dir / "home").mkdir()
        shutil.copytree(support.EXECUTOR, self.dir / "code", ignore=shutil.ignore_patterns("tests", "docs", "__pycache__"))

    def run_code(self, *argv: str) -> "subprocess.CompletedProcess[str]":
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir / "home"), "TMPDIR": str(self.dir), "NOTES": str(self.dir / "notes"),
               "PYTHONPATH": str(self.dir / "code"), "FACCI_ROOT": str(self.dir / "root")}
        return subprocess.run([sys.executable, *argv], cwd=self.dir, env=env, capture_output=True, text=True, timeout=60)

    def drive(self, files: Dict[str, str]) -> Any:
        for name, text in files.items():
            (self.dir / "code" / name).write_text(text)
        done = self.run_code("-c", DRIVE, str(self.dir / "store"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.warnings = done.stderr
        return json.loads(done.stdout)

    def test_a_job_runs_to_its_end_as_copied(self) -> None:
        job = self.drive({})
        self.assertEqual((job["state"], job["exit_code"], job["places"]), ("failed", 3, []))
        self.assertRegex(job["watched"], "^(watched$|not watched: )")
        self.assertEqual(self.warnings, "")

    def test_the_command_line_runs_one_pass_on_an_empty_store(self) -> None:
        done = self.run_code("code/job_executor.py", "executor", "--once")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertTrue((self.dir / "home/.facci/runner/executor/data/jobs.sqlite").is_file())

    def test_the_calls_come_in_order_and_the_end_is_recorded_last(self) -> None:
        job = self.drive(CALLED)
        notes = [line for line in (self.dir / "notes").read_text().splitlines() if line != "sweep"]
        self.assertEqual(notes, ["prepare", "start /given", "finish 3", "settle running"])
        self.assertIn("sweep", (self.dir / "notes").read_text())
        self.assertIn("hello", Path(job["log"]).read_text())
        self.assertEqual((job["exit_code"], job["watched"], job["places"]), (3, "watched", ["~/.npm"]))

    def test_a_call_that_raises_is_one_line_and_changes_nothing(self) -> None:
        job = self.drive({name: text for name, text in RAISES.items() if text})
        self.assertEqual((job["state"], job["exit_code"]), ("failed", 3))
        log = Path(job["log"]).read_text()
        for name in ("folders.prepare", "watcher.start", "folders.settle"):
            self.assertEqual(log.count("warning: %s failed (RuntimeError: broken)" % name), 1, log)
        for name in ("folders.waits", "folders.sweep", "learned_needs.planned"):
            self.assertEqual(self.warnings.count("warning: %s failed" % name), 1, self.warnings)


class RecordsTest(unittest.TestCase):
    """What a part writes through Store, and the pause."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.now = 1000.0
        self.store = jx.Store(self.dir / "store", clock=lambda: self.now)
        self.job, self.other = (self.store.submit(["true"], priority="checks", type="python-tests") for _ in range(2))

    def test_a_folder_is_recorded_measured_and_freed(self) -> None:
        self.store.add_folder(self.job, "output", "/x/out", name="tests", project="shop", project_root="/shop")
        self.store.add_folder(self.other, "cache", "/x/cache", shared=True)
        self.now = 1001.0
        self.store.note_folder("/x/out", bytes=5, delete_at=2000.0)
        self.store.note_folder("/x/out", freed_at=1500.0)
        [row] = self.store.folder_rows(job=self.job)
        self.assertEqual(row, {"path": "/x/out", "kind": "output", "name": "tests", "project": "shop", "project_root": "/shop",
                               "shared": False, "bytes": 5, "measured_at": 1001.0, "used_at": 1000.0, "delete_at": 2000.0, "freed_at": 1500.0})
        self.assertEqual([(one["path"], one["shared"]) for one in self.store.folder_rows(kind="cache")], [("/x/cache", True)])
        self.assertEqual(jx.public(self.store, self.store.job(self.job))["folder_rows"], [row])
        self.store.add_folder(self.other, "output", "/x/out")
        [again] = self.store.folder_rows(job=self.other, kind="output")
        self.assertEqual((again["delete_at"], again["freed_at"], again["used_at"]), (None, None, 1001.0))

    def test_places_are_counted_by_job_and_types_stay_unwatched(self) -> None:
        self.store.add_places(self.job, ["~/.npm", "~/.npm", "/tmp/a"])
        self.store.add_places(self.other, ["~/.npm"])
        self.store.add_unwatched("python-tests", "it broke", job=self.job)
        self.assertEqual(self.store.places(self.job), ["~/.npm", "/tmp/a"])
        self.assertEqual(self.store.place_counts(0), [{"type": "python-tests", "place": "~/.npm", "jobs": 2},
                                                      {"type": "python-tests", "place": "/tmp/a", "jobs": 1}])
        self.assertEqual(self.store.place_counts(1001.0), [])
        self.assertEqual(self.store.unwatched(), [{"type": "python-tests", "reason": "it broke", "job": self.job, "at": 1000.0}])

    def test_a_pause_holds_queued_jobs_through_a_restart_until_resumed(self) -> None:
        def one_pass() -> List[int]:
            executor = jx.Executor(self.store, clock=lambda: self.now, read=lambda: host_budget.Host(at=self.now, cpu_busy_pct=0, mem_used_gb=0, pressure=1, load1=None,
                                                                  runnable=None, cpu_sys=None, disk_xfrs=None),
                                   budget=host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={}))
            executor.start = lambda number, *_: started.append(number) or True
            try:
                return executor.pass_once()
            finally:
                executor.close()
        started: List[int] = []
        self.store.pause("Sam")
        for _ in range(2):  # each pass is a new executor
            self.assertEqual(one_pass(), [])
            waiting = self.store.job(self.job)
            self.assertEqual((waiting["wait_kind"], waiting["wait_reason"]), ("paused", "new jobs are paused (by Sam)"))
        self.assertEqual(self.store.paused(), {"by": "Sam", "at": 1000.0})
        self.store.resume("Sam")
        self.assertIn(self.job, one_pass(), self.store.job(self.job)["wait_reason"])
        self.assertIsNone(self.store.paused())

    def test_a_file_with_another_schema_is_refused_and_left_as_it_is(self) -> None:
        folder = self.dir / "old"
        folder.mkdir()
        with sqlite3.connect(folder / "jobs.sqlite") as con:
            con.execute("CREATE TABLE jobs (id INTEGER)")
            con.execute("PRAGMA user_version = 7")
        con.close()
        with self.assertRaisesRegex(jx.StoreError, "has schema version 7; this code reads 1001 and migrates none"):
            jx.Store(folder).jobs()
        con = sqlite3.connect(folder / "jobs.sqlite")
        self.addCleanup(con.close)
        self.assertEqual([row[0] for row in con.execute("SELECT name FROM sqlite_master")], ["jobs"])

    def test_a_new_store_is_newer_than_any_version_the_old_executor_migrates(self) -> None:
        self.assertGreater(job_store.SCHEMA_VERSION, 1000)
        con = sqlite3.connect(self.store.db_path)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], job_store.SCHEMA_VERSION)

    def test_jobs_of_several_projects_start_by_class_raised_mark_and_age(self) -> None:
        def add(project: str, **more: Any) -> int:
            folder = self.store.dir / project
            (folder / ".git").mkdir(parents=True, exist_ok=True)
            return self.store.submit(["true"], cwd=str(folder), **dict({"priority": "checks"}, **more))
        for older in ({}, {"repo_order": {"mode": "ranked", "rank": ["tools", "shop-app", "notes"], "by": "page", "at": 1}}):
            (self.store.dir / "budget.json").write_text(json.dumps(older))
            first, second, third, raised, landing = (add("notes"), add("tools"), add("shop-app"), add("notes", raised=True),
                                                     add("shop-app", priority="landing"))
            queued = [job for job in start_order.start_order(self.store.jobs(["queued"])) if job["id"] >= first]
            self.assertEqual([landing, raised, first, second, third], [job["id"] for job in queued], older)
            self.assertEqual({"notes", "tools", "shop-app"}, {job["project"] for job in queued})
            for job in queued:
                self.store.cancel(job_id=job["id"])

    def test_a_budget_file_with_the_order_an_older_version_kept_is_read_and_its_jobs_stay(self) -> None:
        kept = [job["id"] for job in self.store.jobs(["queued"])]
        (self.store.dir / "budget.json").write_text(json.dumps(
            {"cpu_target_pct": 70, "target_line_gb": 9, "repo_order": {"mode": "ranked", "rank": ["tools", "notes"], "by": "page", "at": 1}}))
        jx.Executor(jx.Store(self.store.dir), read=lambda: jx.NO_HOST).close()
        budget = jx.Store(self.store.dir).budget()
        self.assertEqual((70, 9), (budget.cpu_target_pct, budget.target_line_gb))
        self.assertTrue(kept)
        self.assertEqual(kept, [job["id"] for job in self.store.jobs(["queued"])])

    def test_the_lock_files_time_is_the_start_of_the_executor(self) -> None:
        lock = self.store.dir / "executor.lock"
        lock.touch()
        os.utime(lock, (1, 1))
        before = time.time()
        jx.Executor(self.store, read=lambda: jx.NO_HOST).close()
        self.assertGreaterEqual(lock.stat().st_mtime, before - 1)


class SamplesTest(unittest.TestCase):
    def test_every_sample_is_one_json_object(self) -> None:
        for path in (support.EXECUTOR / "docs/sample").glob("*.json"):
            with self.subTest(sample=path.name):
                self.assertIsInstance(json.loads(path.read_text()), dict)
