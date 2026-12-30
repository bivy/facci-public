"""The schedule: due times, the overlap rule, the latest start, the file's format
and a real executor running two short entries."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

RUNNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER))
spec = importlib.util.spec_from_file_location("job_executor", RUNNER / "job_executor.py")
jx = importlib.util.module_from_spec(spec)
sys.modules["job_executor"] = jx
spec.loader.exec_module(jx)
import job_schedule as js  # noqa: E402
import admission  # noqa: E402
import host_budget  # noqa: E402
import job_logs  # noqa: E402

LOCAL_NOON = datetime(2026, 11, 12, 12, 0, 0).timestamp()
def entry(**more):
    base = {"name": "tidy", "command": ["true"]}
    if "daily" not in more:
        base["every_s"] = 3600
    return js.parse_entry(dict(base, **more))


class DueTimeTest(unittest.TestCase):
    def test_an_interval_entry_that_never_ran_is_due_now_and_after_a_run_one_interval_later(self):
        self.assertEqual(js.due_time(entry(), None, LOCAL_NOON), LOCAL_NOON)
        self.assertEqual(js.due_time(entry(), LOCAL_NOON - 100, LOCAL_NOON), LOCAL_NOON + 3500)

    def test_a_time_of_day_entry_that_never_ran_waits_for_its_first_time_after_it_was_first_seen(self):
        due = js.due_time(entry(daily="04:00"), None, LOCAL_NOON)
        self.assertEqual(datetime.fromtimestamp(due), datetime(2026, 11, 13, 4, 0))
        later = js.due_time(entry(daily="04:00"), None, LOCAL_NOON + 20 * 3600, first_seen=LOCAL_NOON)
        self.assertEqual(datetime.fromtimestamp(later), datetime(2026, 11, 13, 4, 0), "the pass's own time does not move it")

    def test_a_time_of_day_the_host_slept_through_is_due_once_at_the_next_sweep(self):
        daily = entry(daily="04:00")
        last_run = datetime(2026, 11, 11, 4, 0, 5).timestamp()
        due = js.due_time(daily, last_run, LOCAL_NOON)
        self.assertEqual(datetime.fromtimestamp(due), datetime(2026, 11, 12, 4, 0))
        self.assertLessEqual(due, LOCAL_NOON)
        after = js.due_time(daily, LOCAL_NOON, LOCAL_NOON + 60)
        self.assertEqual(datetime.fromtimestamp(after), datetime(2026, 11, 13, 4, 0))

    def test_a_daily_entry_with_two_times_is_due_at_the_first_of_them_after_its_last_submit(self):
        twice = entry(daily=["08:00", "16:00"])
        for last, expected in ((datetime(2026, 11, 12, 7, 59), datetime(2026, 11, 12, 8, 0)),
                               (datetime(2026, 11, 12, 8, 35), datetime(2026, 11, 12, 16, 0)),
                               (datetime(2026, 11, 12, 16, 35), datetime(2026, 11, 13, 8, 0))):
            self.assertEqual(datetime.fromtimestamp(js.due_time(twice, last.timestamp(), LOCAL_NOON + 86400)), expected, last)
        first = js.due_time(twice, None, LOCAL_NOON)
        self.assertEqual(datetime.fromtimestamp(first), datetime(2026, 11, 12, 16, 0))

    def test_daily_takes_one_time_or_a_list_of_distinct_times_and_nothing_else(self):
        self.assertEqual(entry(daily=["16:00", "08:00"])["daily"], ["16:00", "08:00"])
        for bad in ([], ["08:00", "08:00"], ["08:00", "8:00"], ["08:00", 16], "08:00,16:00", 8):
            with self.assertRaises(js.ScheduleError, msg=repr(bad)):
                entry(daily=bad)


class ScheduleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [LOCAL_NOON]
        self.store = jx.Store(Path(self.tmp.name) / "jobs", clock=lambda: self.now[0])
        self.warnings = []

    def schedule(self, *entries):
        return js.Schedule(self.store, list(entries), clock=lambda: self.now[0],
                           warn=self.warnings.append)

    def end(self, number, state, exit_code=None):
        """Run a queued job to its end by hand: claim it and record how it ended."""
        attempt = self.store.claim(number)
        self.store.finish(number, attempt, state, exit_code, cpu_seconds=1.5, peak_mem_gb=0.1, bytes_written=4096)


class FirstStartTest(ScheduleCase):
    """A time-of-day entry that never ran starts at its first time of day after it was first held."""

    def test_a_time_of_day_entry_that_never_ran_is_submitted_once_at_the_first_pass_after_its_time(self):
        schedule = self.schedule(entry(daily="04:00"))
        self.assertEqual(schedule.sweep(force=True), [], "no start at install")
        for hours in (3, 5, 7):  # 15:00, 20:00, 03:00 the next day
            self.now[0] += hours * 3600
            self.assertEqual(schedule.sweep(force=True), [], "before the time of day")
        self.now[0] = datetime(2026, 11, 13, 4, 0, 30).timestamp()
        (number,) = schedule.sweep(force=True)
        self.assertEqual(self.store.job(number)["meta"]["due_at"], datetime(2026, 11, 13, 4, 0).timestamp())
        self.end(number, "succeeded", 0)
        for minutes in (1, 60, 600):
            self.now[0] += minutes * 60
            self.assertEqual(schedule.sweep(force=True), [], "no second start the same day")
        self.now[0] = datetime(2026, 11, 14, 4, 1).timestamp()
        self.assertEqual(len(schedule.sweep(force=True)), 1, "the next day")

    def test_an_executor_restart_before_the_time_changes_nothing(self):
        self.schedule(entry(daily="04:00")).sweep(force=True)
        self.now[0] = datetime(2026, 11, 13, 3, 0).timestamp()
        restarted = self.schedule(entry(daily="04:00"))
        self.assertEqual(restarted.sweep(force=True), [], "a new Schedule must not count from its own first pass")
        self.now[0] = datetime(2026, 11, 13, 4, 0, 30).timestamp()
        self.assertEqual(len(self.schedule(entry(daily="04:00")).sweep(force=True)), 1)

    def test_a_never_run_entry_held_after_it_was_seen_waits_for_its_time_after_the_release(self):
        daily = entry(daily="04:00")
        self.schedule(daily).sweep(force=True)  # seen at noon, 2026-11-12
        self.now[0] = datetime(2026, 11, 14, 12, 0).timestamp()
        self.assertEqual(self.schedule(entry(daily="04:00", held="paused")).sweep(force=True), [])
        self.now[0] = datetime(2026, 11, 15, 12, 0).timestamp()
        released = self.schedule(daily)
        self.assertEqual(released.sweep(force=True), [], "its anchor is the release, not the first sighting")
        self.now[0] = datetime(2026, 11, 16, 4, 0, 30).timestamp()
        self.assertEqual(len(released.sweep(force=True)), 1)

    def test_an_entry_first_seen_five_seconds_before_its_time_is_submitted_at_the_next_pass(self):
        self.now[0] = datetime(2026, 11, 13, 3, 59, 55).timestamp()
        schedule = self.schedule(entry(daily="04:00"))
        self.assertEqual(schedule.sweep(force=True), [])
        self.now[0] = datetime(2026, 11, 13, 4, 0, 0).timestamp()
        self.assertEqual(len(schedule.sweep(force=True)), 1)

    def test_an_entry_first_seen_just_after_its_time_waits_for_the_next_day(self):
        self.now[0] = datetime(2026, 11, 13, 4, 0, 5).timestamp()
        schedule = self.schedule(entry(daily="04:00"))
        self.assertEqual(schedule.sweep(force=True), [])
        self.now[0] = datetime(2026, 11, 13, 23, 0).timestamp()
        self.assertEqual(schedule.sweep(force=True), [])
        self.now[0] = datetime(2026, 11, 14, 4, 0, 1).timestamp()
        self.assertEqual(len(schedule.sweep(force=True)), 1)


class SweepTest(ScheduleCase):
    def test_a_due_entry_is_submitted_as_a_maintenance_job_with_its_needs_and_a_latest_start(self):
        schedule = self.schedule(entry(cores=2, mem_gb=3, time_limit_s=90, latest_start_s=600, cwd="/tmp",
                                       env={"A": "1"}))
        with mock.patch.dict(os.environ):
            os.environ.pop("FACCI_ROOT", None)  # a root named in the suite's own environment would join the job's
            (number,) = schedule.sweep()
        record = self.store.job(number)
        self.assertEqual((record["priority"], record["cores"], record["mem_gb"], record["time_limit"],
                          record["submitter"], record["cwd"]), ("maintenance", 2, 3, 90, "schedule", "/tmp"))
        self.assertEqual(record["latest_start"], LOCAL_NOON + 600)
        self.assertEqual(record["meta"], {"schedule": "tidy", "due_at": LOCAL_NOON})
        self.assertIn("A", record["env_keys"])
        self.assertEqual(set(record["env_keys"]), {"HOME", "PATH", "USER", "LOGNAME", "A"},
                         "the job's environment is HOME, PATH, the account's USER and LOGNAME and the entry's own")

    def test_the_root_the_install_named_reaches_a_scheduled_job_and_without_it_the_environment_is_as_before(self):
        with mock.patch.dict(os.environ, {"FACCI_ROOT": "/data/f"}):
            (number,) = self.schedule(entry(env={"A": "1"})).sweep()
        self.assertEqual(self.store.env(number)["FACCI_ROOT"], "/data/f")
        self.assertEqual(self.store.env(number)["A"], "1")
        with mock.patch.dict(os.environ, {"FACCI_ROOT": "/data/f"}):
            (own,) = self.schedule(entry(name="own", env={"FACCI_ROOT": "/entry/own"})).sweep()
        self.assertEqual(self.store.env(own)["FACCI_ROOT"], "/entry/own", "an entry's own env wins")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FACCI_ROOT", None)
            (plain,) = self.schedule(entry(name="plain", env={"A": "1"})).sweep()
        self.assertEqual(set(self.store.env(plain)), {"HOME", "PATH", "USER", "LOGNAME", "A"})

    def test_a_name_the_site_file_lists_reaches_a_scheduled_job_and_an_entrys_own_wins(self):
        home = Path(self.tmp.name) / "home"
        (home / ".config/facci").mkdir(parents=True)
        (home / ".config/facci/site.json").write_text(json.dumps({"session_env": ["SHOP_GRADLE_HOME"]}))
        with mock.patch.dict(os.environ, {"SHOP_GRADLE_HOME": "/shop", "SHOP_OTHER": "x", "HOME": str(home)}):
            (number,) = self.schedule(entry(env={"A": "1"})).sweep()
            (own,) = self.schedule(entry(name="own", env={"SHOP_GRADLE_HOME": "/entry/own"})).sweep()
        self.assertEqual(self.store.env(number)["SHOP_GRADLE_HOME"], "/shop")
        self.assertNotIn("SHOP_OTHER", self.store.env(number))
        self.assertEqual(self.store.env(own)["SHOP_GRADLE_HOME"], "/entry/own")

    def test_an_entry_marked_waits_for_jobs_submits_a_job_the_idle_rule_does_not_count(self) -> None:
        (number,) = self.schedule(entry(waits_for_jobs=True)).sweep()
        record = self.store.job(number)
        self.assertEqual(record["meta"], {"schedule": "tidy", "due_at": LOCAL_NOON, "waits_for_jobs": True})
        self.assertFalse(admission.works(dict(record, priority="maintenance")))
        with self.assertRaises(js.ScheduleError):
            entry(waits_for_jobs="yes")

    def test_an_entry_whose_last_run_is_still_going_is_not_submitted_again(self):
        schedule = self.schedule(entry(every_s=60))
        (number,) = schedule.sweep(force=True)
        self.now[0] += 3600
        self.assertEqual(schedule.sweep(force=True), [], "queued")
        attempt = self.store.claim(number)
        self.assertEqual(schedule.sweep(force=True), [], "running")
        self.store.finish(number, attempt, "succeeded", 0)
        self.assertEqual(len(schedule.sweep(force=True)), 1, "finished and due again")

    def test_an_entry_is_not_due_before_its_interval_has_passed(self):
        schedule = self.schedule(entry(every_s=3600))
        (number,) = schedule.sweep(force=True)
        self.end(number, "succeeded", 0)
        self.now[0] += 3599
        self.assertEqual(schedule.sweep(force=True), [])
        self.now[0] += 2
        self.assertEqual(len(schedule.sweep(force=True)), 1)

    def test_a_held_entry_is_never_submitted(self):
        self.end(self.schedule(entry()).sweep(force=True)[0], "succeeded", 0)
        held = self.schedule(entry(held="paused by hand"), entry(name="other", every_s=60))
        tidy = len(js.entry_jobs(self.store, "tidy"))
        self.now[0] += 7 * 86400
        submitted = held.sweep(force=True)
        self.assertNotIn("tidy", [self.store.job(n)["meta"]["schedule"] for n in submitted])
        self.assertEqual(len(js.entry_jobs(self.store, "tidy")), tidy, "a week later the held entry has no new job")
        self.assertEqual(self.warnings, [])

    def test_an_unknown_entry_key_refuses_the_entry_so_a_misspelt_held_never_releases_it(self):
        for key in ("hold", "Held", "held_reason"):
            with self.subTest(key=key), self.assertRaisesRegex(js.ScheduleError, "unknown key %s" % key):
                entry(**{key: "paused by hand"})

    def test_a_held_key_must_give_its_reason(self):
        for bad in ("", "  ", True, ["x"]):
            with self.assertRaises(js.ScheduleError):
                entry(held=bad)
        self.assertIsNone(entry()["held"])

    def test_sweeps_are_throttled(self):
        schedule = self.schedule(entry(every_s=10))
        self.assertEqual(len(schedule.sweep()), 1)
        self.end(1, "succeeded", 0)
        self.now[0] += 11
        self.assertEqual(schedule.sweep(), [])
        self.now[0] += js.SWEEP_SECONDS
        self.assertEqual(len(schedule.sweep()), 1)


class FileTest(unittest.TestCase):
    def write(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "schedule.json"
        path.write_text(text)
        return path

    def test_a_bad_entry_is_one_warning_and_the_rest_still_load(self):
        warnings = []
        good = {"name": "ok", "command": ["true"], "every_s": 60}
        path = self.write(json.dumps([good, {"name": "Bad Name", "command": ["x"], "every_s": 1},
                                      {"name": "both", "command": ["x"], "every_s": 1, "daily": "04:00"},
                                      {"name": "nocmd", "every_s": 1}, dict(good)]))
        entries = js.load_entries(path, warn=warnings.append)
        self.assertEqual([e["name"] for e in entries], ["ok"])
        self.assertEqual(len(warnings), 4)

    def test_an_unreadable_file_schedules_nothing_with_one_warning(self):
        warnings = []
        self.assertEqual(js.load_entries(Path("/nonexistent/schedule.json"), warn=warnings.append), [])
        self.assertEqual(len(warnings), 1)


class ReloadTest(ScheduleCase):
    """The executor reads the schedule file again when it changes, so a hold set or released in the live
    file takes effect without a restart; a file that changed into one that is not valid leaves the last good schedule."""

    def setUp(self):
        super().setUp()
        self.path = Path(self.tmp.name) / "schedule.json"
        self.writes = 0

    def write(self, entries):
        self.path.write_text(entries if isinstance(entries, str) else json.dumps(entries))
        self.writes += 1
        stamp = time.time() + self.writes  # a new mtime each write, however fast the writes come
        os.utime(self.path, (stamp, stamp))

    def from_file(self):
        return js.Schedule.from_file(self.store, self.path, clock=lambda: self.now[0],
                                     warn=self.warnings.append)

    def test_a_changed_schedule_file_is_reloaded_at_the_next_sweep(self):
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60, "held": "until the move is done"}])
        schedule = self.from_file()
        self.assertEqual(schedule.sweep(force=True), [])
        self.now[0] += 1
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60}])
        (number,) = schedule.sweep(force=True)
        self.assertEqual(self.store.job(number)["meta"]["schedule"], "tidy")
        self.assertEqual(self.warnings, [])
        self.now[0] += 1
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60, "held": "a person's hold"}])
        schedule.sweep(force=True)
        self.assertEqual(schedule.status()[0]["held"], "a person's hold")

    def test_an_unchanged_file_is_not_read_again(self):
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60}])
        schedule = self.from_file()
        with mock.patch.object(js, "load_entries", side_effect=AssertionError("read again")):
            schedule.sweep(force=True)
            schedule.sweep(force=True)

    def test_a_malformed_file_leaves_the_last_good_schedule_in_force_with_one_warning(self):
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60, "held": "until the move is done"}])
        schedule = self.from_file()
        for bad in ('[{"name": "tidy", "held": ', '{"not": "a list"}',
                    [{"name": "tidy", "command": ["true"], "every_s": 60, "helds": "misspelt"}]):
            with self.subTest(bad):
                before = len(self.warnings)
                self.now[0] += 1
                self.write(bad)
                self.assertEqual(schedule.sweep(force=True), [], "the held entry stays held")
                schedule.sweep(force=True)
                self.assertEqual(len(self.warnings), before + 1, self.warnings)
                self.assertIn("last good schedule", self.warnings[-1])
                self.assertEqual(schedule.status()[0]["held"], "until the move is done")

    def test_a_missing_file_leaves_the_last_good_schedule_in_force(self):
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60}])
        schedule = self.from_file()
        self.path.unlink()
        self.assertEqual(len(schedule.sweep(force=True)), 1)
        self.assertEqual(len(self.warnings), 1)

    def test_the_executor_service_hands_its_schedule_the_file_to_watch(self):
        self.write([{"name": "tidy", "command": ["true"], "every_s": 60}])
        with mock.patch.object(js.Schedule, "from_file", wraps=js.Schedule.from_file) as made, \
                mock.patch.object(jx.Executor, "run", lambda executor: executor.close()):
            self.assertEqual(jx.main(["--store", str(self.store.dir), "executor", "--schedule", str(self.path)]), 0)
        self.assertEqual(made.call_args.args[1], self.path)


class HoldOfTest(unittest.TestCase):  # a running slot reads its entry's hold with this
    def read(self, text, name="device-main"):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "schedule.json"
            path.write_text(text)
            return js.hold_of(path, name)

    def test_the_hold_is_the_entrys_held_reason_or_none(self):
        text = json.dumps([{"name": "device-main", "every_s": 60, "command": ["/bin/true"], "held": "paused by hand"},
                           {"name": "git-gc", "daily": "03:00", "command": ["/bin/true"]}])
        self.assertEqual(self.read(text), "paused by hand")
        self.assertIsNone(self.read(text, "git-gc"))
        self.assertIsNone(self.read(text, "no-such-entry"))

    def test_a_file_or_entry_that_cannot_be_read_raises(self):
        for text in ("{nope", '{"a": 1}', '[{"name": "device-main", "held": ""}]'):
            with self.subTest(text=text), self.assertRaises(js.ScheduleError):
                self.read(text)
        with self.assertRaises(js.ScheduleError):
            js.hold_of("/nonexistent/schedule.json", "device-main")


class StatusTest(ScheduleCase):
    def test_status_lists_each_entry_with_its_last_runs_result_and_next_due_time(self):
        schedule = self.schedule(entry(every_s=3600), entry(name="other", every_s=60))
        (first, other) = schedule.sweep(force=True)
        self.end(first, "failed", 3)
        self.now[0] += 60
        shown = {row["name"]: row for row in schedule.status()}
        row = shown["tidy"]
        self.assertEqual((row["state"], row["last_result"], row["cadence"]), ("idle", "failed", "every 3600 s"))
        self.assertEqual(row["next_due"], jx.iso(LOCAL_NOON + 3600))
        run = row["runs"][0]
        self.assertEqual((run["job"], run["state"], run["exit_code"], run["cpu_seconds"], run["bytes_written"]),
                         (first, "failed", 3, 1.5, 4096))
        self.assertIsNotNone(run["ran_s"])
        self.assertEqual((shown["other"]["state"], shown["other"]["next_due"], shown["other"]["last_result"]),
                         ("queued", None, None))

    def test_status_gives_what_an_entry_needs_its_last_14_runs_and_which_started_after_its_latest_start(self):
        schedule = self.schedule(entry(every_s=60, cores=4, mem_gb=7, latest_start_s=600))
        for late in range(16):
            (number,) = schedule.sweep(force=True)
            self.now[0] += 700 if late == 15 else 1
            self.end(number, "succeeded", 0)
            self.now[0] += 60
        (row,) = schedule.status()
        self.assertEqual((row["cores"], row["mem_gb"], len(row["runs"])), (4, 7, 14))
        self.assertEqual([run["late"] for run in row["runs"]], [True] + [False] * 13, "newest first; only the last one began past its latest start")

    def test_a_passed_run_that_warned_shows_its_last_warning_line(self):  # the unplugged disk
        schedule = self.schedule(entry(every_s=60))
        (older,) = schedule.sweep(force=True)
        self.end(older, "succeeded", 0)
        self.now[0] += 120
        (newer,) = schedule.sweep(force=True)
        self.end(newer, "succeeded", 0)
        for number, text in ((older, "warning: older\n"), (newer, "backup: 6 calls\nwarning: backup: "
                             "the disk /Volumes/Backup is not mounted; nothing was copied\ndone\n")):
            log = Path(self.store.job(number)["log"])
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(text)
        (row,) = schedule.status()
        self.assertEqual(row["runs"][0]["warning"],
                         "warning: backup: the disk /Volumes/Backup is not mounted; nothing was copied")
        self.assertNotIn("warning", row["runs"][1], "only the newest passed run's log is read")

    def test_a_passed_run_without_a_warning_or_a_log_shows_none(self):
        schedule = self.schedule(entry(every_s=60))
        (number,) = schedule.sweep(force=True)
        self.end(number, "succeeded", 0)
        (row,) = schedule.status()
        self.assertIsNone(row["runs"][0]["warning"])

    def test_status_reads_every_entrys_runs_in_one_query(self):  # a query per entry was 0.77 of a status read's 1.08 CPU-s
        schedule = self.schedule(entry(every_s=60), entry(name="other", every_s=60), entry(name="third", every_s=60))
        for number in schedule.sweep(force=True):
            self.end(number, "succeeded", 0)
        self.now[0] += 120
        (again,) = [n for n in schedule.sweep(force=True) if self.store.job(n)["meta"]["schedule"] == "other"] or [None]
        self.store.submit(["true"], env={}, priority="checks")  # a job of no entry
        statements: list[str] = []
        real = self.store.connect

        def connect(*args, **kwargs):
            con = real(*args, **kwargs)
            con.set_trace_callback(statements.append)
            return con
        with mock.patch.object(self.store, "connect", connect):
            rows = {row["name"]: row for row in schedule.status()}
        self.assertEqual({name: len(row["runs"]) for name, row in rows.items()}, {"tidy": 2, "other": 2, "third": 2})
        self.assertEqual(rows["other"]["runs"][0]["job"], again, "newest first")
        self.assertEqual(rows["other"]["state"], "queued")
        self.assertEqual(len([s for s in statements if "FROM jobs" in s]), 1, statements)

    def test_a_held_entry_shows_its_reason_and_no_due_time(self):
        (row,) = self.schedule(entry(held="paused by hand")).status()
        self.assertEqual((row["state"], row["held"], row["next_due"]), ("held", "paused by hand", None))

    def test_an_entry_that_never_ran_shows_no_runs_and_is_due(self):
        (row,) = self.schedule(entry()).status()
        self.assertEqual((row["runs"], row["last_result"], row["state"]), ([], None, "idle"))


class RealRunTest(unittest.TestCase):
    """A real executor and the schedule on a scratch store: a passing entry, a failing one and the overlap."""

    def test_a_failing_entry_runs_again_and_a_running_one_is_not_submitted_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = jx.Store(Path(tmp) / "jobs")
            entries = [js.parse_entry({"name": "passes", "command": ["/bin/sh", "-c", "echo fine"], "every_s": 0.2}),
                       js.parse_entry({"name": "fails", "command": ["/bin/sh", "-c", "echo broke; exit 7"],
                                       "every_s": 0.2, "time_limit_s": 30}),
                       js.parse_entry({"name": "slow", "command": ["/bin/sh", "-c", "sleep 3"], "every_s": 0.2})]
            schedule = js.Schedule(store, entries)
            executor = jx.Executor(store, read=lambda: host_budget.Host(time.time(), 0.0, 0.0, 1),
                                   budget=host_budget.Budget(cpu_count=10, resources={"phone": 1}), tick=None)
            try:
                end = time.time() + 60
                while time.time() < end:
                    schedule.sweep(force=True)
                    executor.pass_once()
                    runs = js.entry_jobs(store, "fails")
                    if len([r for r in runs if r["state"] == "failed"]) >= 4:
                        break
                    time.sleep(0.1)
                else:
                    self.fail("timed out")
                failed = js.entry_jobs(store, "fails")
                self.assertEqual([r["exit_code"] for r in failed if r["state"] == "failed"][:3], [7, 7, 7])
                passes = [r for r in js.entry_jobs(store, "passes") if r["state"] == "succeeded"]
                self.assertTrue(passes)
                self.assertGreater(passes[0]["cpu_seconds"], 0)
                self.assertEqual(passes[0]["priority"], "maintenance")
                slow = js.entry_jobs(store, "slow")
                live = [r for r in slow if r["state"] in ("queued", "running")]
                self.assertLessEqual(len(live), 1)
                self.assertEqual(len([r for r in slow if r["queued_at"] <= slow[-1]["queued_at"] + 2.5]), 1,
                                 "no second submit while the first run is going")
                shown = {row["name"]: row for row in schedule.status()}
                self.assertEqual(shown["fails"]["last_result"], "failed")
                self.assertIn("exit_code", shown["fails"]["runs"][0])
            finally:
                for job in store.jobs(states=("queued", "running")):
                    store.cancel(job_id=job["id"])
                end = time.time() + 20
                while store.jobs(states=("running",)) and time.time() < end:
                    executor.pass_once()
                    time.sleep(0.1)
                executor.close()


class PackedLogTest(unittest.TestCase):
    """A run's last warning reads the same from a packed log (`log.zst`) as from the plain `log`."""

    def test_the_last_warning_is_the_same_from_log_zst_as_from_the_plain_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            log.write_text("backup: 6 calls\nwarning: the disk is not mounted\ndone\n")
            plain = js.last_warning(str(log))
            job_logs.pack_log(log)
            self.assertFalse(log.exists())
            self.assertEqual((plain, js.last_warning(str(log))), ("warning: the disk is not mounted",) * 2)


if __name__ == "__main__":
    unittest.main()

