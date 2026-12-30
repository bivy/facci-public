"""What the page reads of a real store: the shapes of docs/sample/, and the figures behind them (docs/spec.md, Page and data)."""
import fcntl
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXECUTOR))
import data  # noqa: E402
import job_executor as JE  # noqa: E402
import paths  # noqa: E402

SAMPLES = EXECUTOR / "docs" / "sample"
NOON = datetime(2026, 12, 30, 12, 0).timestamp()
Usage = namedtuple("Usage", "total used free")


def sample(name):
    return json.loads((SAMPLES / (name + ".json")).read_text())


def missing(expected, got, where=""):
    """The names the sample `expected` has and the answer `got` lacks, at any depth; a null on either side says nothing."""
    if isinstance(expected, dict) and isinstance(got, dict):
        return [name for key in expected for name in
                (missing(expected[key], got[key], where + "/" + key) if key in got else [where + "/" + key])]
    if isinstance(expected, list) and isinstance(got, list):
        return missing(expected[0], got[0], where + "[]") if expected and got else []
    if expected is None or got is None or isinstance(expected, (int, float)) and isinstance(got, (int, float)):
        return []
    return [] if type(expected) is type(got) else ["%s is %s" % (where, type(got).__name__)]


class DataTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        change = mock.patch.dict(os.environ, HOME=str(self.home))
        change.start()
        self.addCleanup(change.stop)
        self.folder = paths.data_folder()
        self.now, self.free_gb = NOON, 277
        self.folder.mkdir(parents=True)
        (self.folder / "budget.json").write_text('{"target_line_gb": 6, "stop_line_gb": 7}')  # lines any Mac may have
        self.store = JE.Store(self.folder, clock=lambda: self.now)
        self.data = data.Data(self.folder, paths.load_folder() / "load.jsonl", clock=lambda: self.now,
                              disk=lambda path: Usage(926 * JE.GIB, 0, self.free_gb * JE.GIB))

    def submit(self, kind="python-tests", command=("python3", "-m", "unittest"), project="tools", **more):
        folder = self.home / project
        (folder / ".git").mkdir(parents=True, exist_ok=True)
        return self.store.submit(list(command), type=kind, priority="checks", cwd=str(folder), env={}, **more)

    def run_job(self, seconds, state="succeeded", waits=0, **more):
        number = self.submit(**more)
        self.now += waits
        attempt = self.store.claim(number)
        self.now += seconds
        self.store.finish(number, attempt, state, 0 if state == "succeeded" else 1, cpu_seconds=2.0 * seconds, peak_mem_gb=1.25,
                          detail="why it ended")
        return number

    def start_executor(self):
        """Hold the lock a running executor holds."""
        lock = os.open(self.folder / "executor.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (self.folder / JE.PASS_FILE).touch()

    def read_load(self, ago=5, **figures):
        folder = paths.load_folder()
        folder.mkdir(parents=True, exist_ok=True)
        line = dict({"at": JE.iso(self.now - ago), "cpu_busy": 70.0, "mem_used_gb": 19.5, "pressure": 1}, **figures)
        with open(folder / "load.jsonl", "a") as log:
            log.write(json.dumps(line) + "\n")

    def test_every_answer_has_the_shape_of_its_sample(self):
        self.run_job(60, state="failed", project="tools", labels=[{"name": "ticket", "text": "Ticket 1", "url": None}],
                     resource_key="full", added_by={"agent": "Claude", "session": "Review"})
        running = self.submit(project="tools", added_by={"agent": "Claude", "session": "Review"}, devices={"emulator": 1})
        self.store.claim(running)
        self.store.add_folder(running, "work", self.home)
        self.store.add_places(running, ["~/.npm"])
        self.store.add_unwatched("web-tests", "a sandbox of its own")
        self.data.put_first(self.submit(project="notes", devices={"simulator": 1}))
        (self.folder / "schedule.json").write_text(json.dumps([{"name": "cleanup", "command": ["true"], "daily": "04:00"}]))
        self.start_executor()
        self.read_load()
        for name, got in (("state", self.data.state()), ("load", self.data.load()), ("job", self.data.job(running)),
                          ("types", self.data.types()), ("disk", self.data.disk_use()), ("settings", self.data.settings())):
            self.assertEqual([], missing(sample(name), got), name)
            json.dumps(got)
        self.assertEqual((self.folder / "executor.lock").stat().st_mtime, self.data.state()["executor"]["since"])

    def test_before_any_executor_ran_everything_is_empty_and_stopped(self):
        nowhere = data.Data(self.home / "none" / "data", self.home / "none" / "load.jsonl", clock=lambda: self.now)
        state = nowhere.state()
        self.assertEqual(("stopped", None, [], [], []), (state["executor"]["state"], state["load"], state["running"], state["queued"], state["recent"]))
        self.assertEqual("Not known: no reading", state["guards"]["low_disk"]["text"])
        self.assertEqual(([], [], [], None), (nowhere.load()["points"], nowhere.types()["types"], nowhere.disk_use()["largest"], nowhere.job(1)))
        self.assertEqual([], nowhere.settings()["admission"]["classes"])
        with self.assertRaisesRegex(ValueError, "no executor has run"):
            nowhere.pause({"paused": True})
        self.assertFalse((self.home / "none").exists())

    def test_the_lists_hold_the_jobs_in_their_order(self):
        done = [self.run_job(60), self.run_job(30, state="cancelled")]
        first, second, third = self.submit("iphone-build"), self.submit("script", ["/usr/bin/python3", "-u", "tools/import_photos.py", "x"]), self.submit()
        self.store.claim(first)
        self.now += 20
        state = self.data.state()
        self.assertEqual(([first], [second, third], done[::-1]), tuple([job["id"] for job in state[name]] for name in ("running", "queued", "recent")))
        self.assertEqual({"running": 1, "queued": 2}, state["counts"])
        self.assertEqual(["iPhone build", "Script: import_photos.py"], [state["running"][0]["title"], state["queued"][0]["title"]])
        self.assertEqual([(20, 1), (20, 2)], [(job["wait"]["seconds"], job["wait"]["place"]) for job in state["queued"]])
        self.assertEqual("stopped", state["executor"]["state"])

    def test_the_guards_and_the_load_follow_the_reading_and_the_hold(self):
        self.submit()
        self.start_executor()
        self.assertEqual((None, 277.0), tuple(self.data.state()["load"][name] for name in ("cpu_cores", "disk_free_gb")))  # no reading yet
        self.read_load(ago=400, cpu_busy=10.0)
        self.assertIsNone(self.data.state()["load"]["cpu_cores"])  # too old to count
        self.read_load(pressure=4)
        self.free_gb = 18.2
        (self.folder / JE.DISK_HOLD_FILE).write_text("{}")
        state = self.data.state()
        self.assertEqual(round(0.7 * state["load"]["cpu_total"], 1), state["load"]["cpu_cores"])
        self.assertEqual((True, "18.2 GB free; new jobs wait until 35 GB"), (state["guards"]["low_disk"]["active"], state["guards"]["low_disk"]["text"]))
        self.assertTrue(state["guards"]["memory_pressure"]["active"])

    def test_a_job_in_full_says_what_it_used_and_what_can_be_done(self):
        waiting, done = self.submit(), self.run_job(100, state="failed", cores=4, mem_gb=6)
        own = paths.executor_folder() / "out" / str(done)
        self.store.add_folder(done, "output", self.home / "mine")
        self.assertEqual({"cancel": False, "free": False, "raise": False, "lower": False}, self.data.job(done)["can"])  # the caller's own folder is never freed
        self.store.add_folder(done, "output", own)
        job = self.data.job(done)
        self.assertEqual(({"cancel": False, "free": True, "raise": False, "lower": False}, "why it ended", 2.0, 4), (job["can"], job["detail"], job["cores"]["used"], job["cores"]["declared"]))
        self.store.note_folder(own, freed_at=self.now)
        self.assertFalse(self.data.job(done)["can"]["free"])
        self.assertEqual(({"cancel": True, "free": False, "raise": True, "lower": False}, 1, None), (self.data.job(waiting)["can"], self.data.job(waiting)["wait"]["place"],
                                                                     self.data.job(waiting)["cores"]["used"]))
        self.assertIsNone(self.data.job(999))

    def test_a_row_says_what_the_job_holds_used_and_belongs_to(self):
        parent = self.submit("script", cores=4, mem_gb=6)
        self.store.claim(parent)
        child = self.submit(parent=parent)
        done = self.run_job(100, cores=3, mem_gb=2)
        state = self.data.state()
        self.assertEqual(("checks", None, {"declared": 4.0, "planned": 4.0, "used": None}, {}),
                         tuple(state["running"][0][name] for name in ("class", "parent", "cores", "devices")))
        self.assertEqual((child, parent), (state["queued"][0]["id"], state["queued"][0]["parent"]))
        self.assertEqual((done, 2.0, {"declared": 2.0, "planned": 2.0, "used": 1.2}, None),
                         (state["recent"][0]["id"], state["recent"][0]["cores"]["used"], state["recent"][0]["memory_gb"], state["recent"][0]["detail"]))

    def test_an_ended_job_says_why(self):
        by_page, plain, silent = self.submit(), self.submit(), self.submit()
        self.data.cancel(by_page)
        for number, text in ((plain, "one\nNo module named shop\n\n"), (silent, None)):
            attempt, log = self.store.claim(number), Path(self.data.job(number)["log"])
            if text:
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text(text)
            self.store.finish(number, attempt, "failed", 3)
        self.assertEqual({by_page: "by page", plain: "exit code 3: No module named shop", silent: "exit code 3"},
                         {job["id"]: job["detail"] for job in self.data.state()["recent"]})

    def test_what_happened_leaves_out_the_events_kept_for_programs(self):
        number = self.submit()
        self.store.claim(number)
        with self.store.transaction() as con:
            self.store.event(con, number, "admission", '{"cores": 1}')
            self.store.event(con, number, "decision", '{"rule": "a::b"}')
        self.assertEqual(["submitted", "claimed"], [event["kind"] for event in self.data.job(number)["events"]])

    def test_the_finished_jobs_are_the_last_fifty(self):
        done = [self.run_job(1) for _ in range(52)]
        self.assertEqual(done[:1:-1], [job["id"] for job in self.data.state()["recent"]])

    def test_a_job_put_first_goes_first_and_back_again(self):
        first, second = self.submit(project="notes"), self.submit()
        order = lambda: [job["id"] for job in self.data.state()["queued"]]  # noqa: E731
        self.data.put_first(second)
        self.assertEqual(([second, first], {"by": "page", "at": self.now}), (order(), self.data.state()["queued"][0]["raised"]))
        self.assertEqual((False, True), tuple(self.data.job(second)["can"][name] for name in ("raise", "lower")))
        self.data.put_back(second)
        self.assertEqual(([first, second], None), (order(), self.data.job(second)["raised"]))
        self.data.cancel(second)
        for change in (self.data.put_first, self.data.put_back):
            with self.assertRaisesRegex(ValueError, "job %d is finished" % second):
                change(second)

    def test_a_device_names_the_job_that_holds_it(self):
        (self.folder / "budget.json").write_text(json.dumps({"target_line_gb": 6, "stop_line_gb": 7, "devices": {
            "board": {"cap": 2, "cores": 1, "mem_gb": 1, "boot": ["true"], "shutdown": ["true"]}}}))
        holder = self.submit("simulator", devices={"board": 2})  # it asks for two and gets one
        self.store.claim(holder, devices={"board": 1})
        self.submit("simulator", devices={"board": 1})  # it waits, so it holds none
        board = {"kind": "board", "title": "Board", "count": 2, "held": 1, "holders": [{"job": holder, "title": "Simulator"}]}
        self.assertIn(board, self.data.state()["devices"])
        self.assertEqual([1], [row["running"] for row in self.data.settings()["devices"] if row["kind"] == "board"])

    def waits(self, *shares):
        """What the page says of the wait for a core after one reading a minute, each with this many threads for a core."""
        cores = self.store.budget().cpu_count
        for ago, share in zip(range(60 * (len(shares) - 1), -1, -60), shares):
            self.read_load(ago=ago, cpu_busy=99.0, runnable=share * cores)
        return self.data.state()["load"]["core_wait"]

    def test_work_that_waits_for_a_core_shows_once_it_lasts_two_minutes(self):
        self.start_executor()
        self.assertIsNone(self.data.state()["load"]["core_wait"])  # no reading
        self.assertEqual({"ratio": 4.0, "source": "runnable", "level": None}, self.waits(1, 4, 4))
        self.now += 60
        self.assertEqual({"ratio": 3.0, "source": "runnable", "level": "warning"}, self.waits(3))
        self.now += 300
        self.assertEqual("problem", self.waits(1, 7, 6, 9)["level"])
        self.now += 60
        self.assertIsNone(self.waits(2.9)["level"])  # one reading under the line ends it

    def test_disk_work_is_no_wait_for_a_core(self):
        self.start_executor()
        for ago in (180, 120, 60, 0):
            self.read_load(ago=ago, cpu_busy=99.0, runnable=900, disk_xfrs=20000)
        self.assertEqual(("disk", None), tuple(self.data.state()["load"]["core_wait"][name] for name in ("source", "level")))

    def test_the_day_has_the_free_disk_space_and_what_the_lines_are_measured_against(self):
        self.read_load(disk_free_gb=281.5)
        got = self.data.load()
        self.assertEqual((281.5, 926.0, JE.host_memory_gb()), (got["points"][0]["disk_free_gb"], got["disk_total_gb"], got["memory_total_gb"]))

    def test_a_schedule_entry_has_its_needs_and_how_long_its_last_run_took(self):
        (self.folder / "schedule.json").write_text(json.dumps([{"name": "cleanup", "command": ["true"], "daily": "04:00", "cores": 2, "mem_gb": 3}]))
        self.run_job(90, submitter="schedule", meta={"schedule": "cleanup"})
        [row] = self.data.settings()["schedule"]
        self.assertEqual((2, 3, 90, ["succeeded"]), (row["cores"], row["memory_gb"], row["last"]["seconds"], row["last_runs"]))

    def test_a_log_is_read_from_where_the_last_read_ended(self):
        number = self.submit()
        self.assertEqual({"text": "", "next": 0, "ended": False}, self.data.log(number, 0))
        attempt, log = self.store.claim(number), Path(self.data.job(number)["log"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes("one\ntwo é".encode()[:-1])  # cut inside a letter
        self.assertEqual({"text": "one\ntwo ", "next": 8, "ended": False}, self.data.log(number, 0))
        log.write_bytes("one\ntwo é\n".encode())
        self.store.finish(number, attempt, "succeeded", 0)
        self.assertEqual({"text": "é\n", "next": 11, "ended": True}, self.data.log(number, 8))
        self.assertEqual("é\n", self.data.log(number, -3)["text"])
        self.assertIsNone(self.data.log(999, 0))

    def test_pause_and_cancel_reach_the_store(self):
        number = self.submit()
        self.start_executor()
        self.data.pause({"paused": True})
        self.assertEqual(("paused", "page"), tuple(self.data.state()["executor"][name] for name in ("state", "paused_by")))
        self.data.pause({"paused": False})
        self.assertEqual("running", self.data.state()["executor"]["state"])
        self.data.cancel(number)
        self.assertEqual("cancelled", self.store.job(number)["state"])
        with self.assertRaisesRegex(ValueError, "not queued or running"):
            self.data.cancel(number)
        with self.assertRaises(ValueError):
            self.data.pause({"paused": "yes"})

    def test_settings_are_changed_through_the_store(self):
        self.run_job(60)
        self.data.change_settings({"capacity": {"cpu_target_pct": 70}})
        got = self.data.settings()
        self.assertEqual(70, got["capacity"][0]["value"])
        self.assertNotIn("order", got)
        for bad in ({"capacity": {"cpu_target_pct": 0}}, {"order": {"mode": "equal"}}, {"devices": {"toaster": {"count": 1}}},
                    {"other": 1}, {}, []):
            with self.assertRaises(ValueError, msg=bad):
                self.data.change_settings(bad)

    def test_admission_counts_runs_by_kind_and_work_by_day(self):
        self.run_job(600, waits=30, project="tools", resource_key="full", cores=4, mem_gb=6)
        self.run_job(300, project="tools", resource_key="full", cores=4, mem_gb=6)
        self.run_job(60, project="tools", resource_key="200")
        got = self.data.settings()["admission"]
        self.assertEqual([("full", 2, {"cores": 4.0, "memory_gb": 6.0}), ("200", 1, {"cores": 1.0, "memory_gb": 1.0})],
                         [(row["resource_key"], row["runs"], row["declared"]) for row in got["classes"]])
        self.assertEqual([{"day": "2026-12-30", "jobs": 3, "busy_seconds": 960, "wait_seconds": 30}], got["days"])

    def test_disk_counts_what_the_executor_holds_and_not_the_callers_folders(self):
        number, held = self.submit(), paths.executor_folder()
        for kind, path, size in (("build", held / "build" / "a", 5), ("cache", held / "cache" / "gradle", 3), ("output", self.home / "mine", 100),
                                 ("temporary", held / "tmp" / "9", 7)):
            self.store.add_folder(number, kind, path, name="gradle" if kind == "cache" else None, project_root=str(self.home) if kind == "build" else None)
            self.store.note_folder(path, bytes=size, freed_at=self.now if kind == "temporary" else None)
        got = self.data.disk_use()
        self.assertEqual([5, 3], [row["bytes"] for row in got["largest"]])
        self.assertEqual([], missing(sample("disk")["largest"][0], got["largest"][0]))
        self.assertEqual((8, {"build": 5, "cache": 3, "output": 0, "temporary": 0}), (got["held_bytes"], {row["kind"]: row["bytes"] for row in got["totals"]}))


class FiguresTest(unittest.TestCase):
    def test_the_graph_is_a_mean_per_step_and_a_gap_stays_a_gap(self):
        line = lambda at, **figures: json.dumps(dict(figures, at=JE.iso(NOON + at)))  # noqa: E731
        got = data.graph([line(-10, cpu_busy=99), line(0, cpu_busy=40, mem_used_gb=10), line(60, cpu_busy=60), '{"at": "2026-', "7", line(900, mem_used_gb=12)],
                         NOON, cores=10)
        self.assertEqual([{"at": NOON, "cpu_cores": 5.0, "memory_gb": 10.0, "disk_free_gb": None},
                          {"at": NOON + 900, "cpu_cores": None, "memory_gb": 12.0, "disk_free_gb": None}], got)

    def test_busy_time_counts_two_jobs_at_once_one_time(self):
        self.assertEqual(35, data.busy_seconds([(0, 20), (10, 30), (12, 15), (50, 70)], 5, 60))

    def test_a_scheduled_job_is_named_by_its_entry(self):
        self.assertEqual("Cleanup", data.job_title({"type": None, "command": ["true"], "meta": {"schedule": "cleanup"}}))
        self.assertEqual("Script: make", data.job_title({"type": None, "command": ["make", "all"], "meta": {}}))
        self.assertEqual("Script: bash", data.job_title({"type": "script", "command": ["/bin/bash", "-c", "a/b; c"], "meta": {}}))


if __name__ == "__main__":
    unittest.main()
