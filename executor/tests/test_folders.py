"""The folders a job uses and what it holds (docs/spec.md, Folders)."""
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import support

jx = support.load_module("job_executor", support.EXECUTOR / "job_executor.py")
import folders  # noqa: E402 - from the folder load_module put on the path
import paths  # noqa: E402
import host_budget  # noqa: E402

DAY = 86400.0


class Case(unittest.TestCase):
    """A store in a scratch folder with a clock the test sets, and a project copy."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()
        self.now = 1000.0
        self.store = jx.Store(self.dir / "store", clock=lambda: self.now)
        self.copy = self.project("shop")
        folders._swept.clear()

    def project(self, name: str, declared: Optional[dict] = None) -> Path:
        copy = self.dir / name
        (copy / ".git").mkdir(parents=True)
        if declared is not None:
            (copy / ".executor.json").write_text(json.dumps(declared))
        return copy

    def submit(self, *command: str, cwd: Optional[Path] = None, **given: Any) -> int:
        return self.store.submit(list(command) or ["./run.sh"], cwd=str(cwd or self.copy), priority="checks", env={}, **given)

    def begin(self, number: int, env: Optional[Dict[str, str]] = None) -> folders.Prepared:
        attempt = self.store.claim(number)
        ready = folders.prepare(self.store, self.store.job(number), attempt, {"HOME": "/home/sam", **(env or {})})
        assert ready is not None
        return ready

    def begin_again(self, number: int) -> None:
        """Another attempt of a job that memory pressure stopped."""
        folders.prepare(self.store, self.store.job(number), 2, {"HOME": "/home/sam"})

    def end(self, number: int, state: str = "succeeded") -> None:
        job = self.store.job(number)
        folders.settle(self.store, job, job["attempt"])
        self.store.finish(number, job["attempt"], state)

    def own(self, kind: str, name: Any) -> Path:
        return self.dir / "store" / kind / str(name)


class DeclarationTest(Case):
    def test_a_script_gets_its_folder_a_temporary_and_an_output(self) -> None:
        number = self.submit("/bin/sh", "-c", "true")
        ready = self.begin(number)
        self.assertEqual(ready.command, ["/bin/sh", "-c", "true"])
        self.assertEqual(ready.env, {"TMPDIR": str(self.own("tmp", number)), "FACCI_JOB_OUTPUT": str(self.own("out", number))})
        self.assertEqual(ready.allowed, [str(self.copy), self.store.job(number)["artifacts"], str(self.own("out", number)), str(self.own("tmp", number))])
        self.assertEqual(self.own("tmp", number).stat().st_mode & 0o777, 0o700)
        self.assertEqual([row["kind"] for row in self.store.folder_rows(job=number)], ["work", "temporary", "output"])

    def test_two_jobs_of_one_type_have_two_folders(self) -> None:
        one, two = (self.begin(self.submit(type="script")).env for _ in range(2))
        self.assertFalse(set(one.values()) & set(two.values()))

    def test_gradle_gets_a_shared_home_and_a_daemon_folder_that_outlives_the_job(self) -> None:
        number = self.submit("env", "A=1", "./gradlew", "assembleDebug")
        ready = self.begin(number, {"GRADLE_OPTS": "-Xmx1g"})
        self.assertEqual(ready.env["GRADLE_USER_HOME"], str(self.own("cache", "gradle")))
        self.assertEqual(ready.env["GRADLE_OPTS"], "-Xmx1g -Djava.io.tmpdir=%s" % self.own("cache", "gradle-tmp"))
        self.end(number)
        self.assertTrue(self.own("cache", "gradle-tmp").is_dir())
        self.assertFalse(self.own("tmp", number).exists())

    def test_a_worktree_s_job_may_write_its_repository_s_git_folder(self) -> None:
        own = self.copy / ".git/worktrees/second"
        own.mkdir(parents=True)
        (own / "commondir").write_text("../..\n")
        second = self.dir / "second"
        second.mkdir()
        (second / ".git").write_text("gitdir: %s\n" % own)
        self.assertIn(str(self.copy / ".git"), self.begin(self.submit(cwd=second)).allowed)

    def test_a_variable_the_caller_set_stays_and_its_path_is_allowed(self) -> None:
        ready = self.begin(self.submit("./gradlew"), {"GRADLE_USER_HOME": "/given/home"})
        self.assertNotIn("GRADLE_USER_HOME", ready.env)
        self.assertIn("/given/home", ready.allowed)

    def test_xcode_builds_in_the_copys_build_folder(self) -> None:
        shell = self.begin(self.submit("bash", "xcodebuild", "build", "-scheme", "App"))
        [build] = self.own("build", "").iterdir()
        self.assertEqual(shell.command, ["bash", "xcodebuild", "-derivedDataPath", str(build / "xcode"), "build", "-scheme", "App"])
        self.assertIn(str(build), shell.allowed)
        other = self.begin(self.submit("xcodebuild", "-scheme", "App", cwd=self.project("shop-2")))
        self.assertNotIn(str(build / "xcode"), other.command)

    def test_xcode_keeps_the_callers_own_path_and_takes_none_without_a_scheme(self) -> None:
        for command in (["xcodebuild", "-scheme", "App", "-derivedDataPath", "/given"], ["xcodebuild", "-version"]):
            with self.subTest(command=command):
                self.assertEqual(self.begin(self.submit(*command)).command, command)
        self.assertFalse(self.own("build", "").exists())

    def test_a_project_adds_its_own_declaration_and_changes_a_ready_one(self) -> None:
        copy = self.project("own", {"xcode": {"tools": ["xcodebuild.sh"]},
                                    "site": {"tools": ["site.py"], "env": {"SITE": "{cache:site}/x"}, "writes": ["{project}/../up"]}})
        self.assertIn("-derivedDataPath", self.begin(self.submit("scripts/xcodebuild.sh", "-scheme", "App", cwd=copy)).command)
        ready = self.begin(self.submit("./site.py", cwd=copy))
        self.assertEqual(ready.env["SITE"], str(self.own("cache", "site/x")))
        self.assertIn(str(self.dir / "up"), ready.allowed)

    def test_the_callers_words_come_first(self) -> None:
        number = self.submit("./x", folders={"declaration": "npm", "caches": ["models"], "writes": ["w"], "output": "result"})
        ready = self.begin(number)
        self.assertEqual(ready.env["npm_config_cache"], str(self.own("cache", "npm")))
        self.assertEqual(ready.env["FACCI_JOB_CACHES"], str(self.own("cache", "models").parent))
        self.assertTrue(self.own("cache", "models").is_dir())
        self.assertEqual(ready.env["FACCI_JOB_OUTPUT"], str(self.copy / "result"))
        self.assertLessEqual({str(self.copy / "result"), str(self.copy / "w"), str(self.own("cache", "models"))}, set(ready.allowed))

    def test_a_wrong_name_is_refused(self) -> None:
        for given, why in (({"declaration": "make"}, "no declaration 'make'"), ({"caches": ["../out"]}, "one lower-case word"), ({"caches": [".."]}, "one lower-case word")):
            with self.subTest(given=given), self.assertRaisesRegex(ValueError, why):
                self.begin(self.submit(folders=given))

    def test_a_socket_path_in_the_temporary_folder_stays_under_104_bytes(self) -> None:
        folder = paths.executor_folder("/Users/name-of-20-character") / "tmp" / "9999999"
        self.assertLess(len(str(folder / "com.apple.launchd.AbCdEfGhIj" / "Listeners")), 104)


class WaitsTest(Case):
    def waits(self) -> Dict[int, Any]:
        return folders.waits(self.store, self.store.jobs(states=("queued",)), self.store.jobs(states=("running",)))

    def test_a_second_build_in_the_same_copy_waits_for_the_first(self) -> None:
        first, second = self.submit("./gradlew"), self.submit("xcodebuild", "-scheme", "App")
        self.submit("./gradlew", cwd=self.project("other"))
        self.submit("python3", "x.py")
        why = {second: ("folder", "job %d comes first in the project copy %s" % (first, self.copy))}
        self.assertEqual(self.waits(), why, "both queued: the earlier goes first")
        self.begin(first)
        self.assertEqual(self.waits(), why)
        self.end(first)
        self.assertEqual(self.waits(), {})

    def test_a_child_does_not_wait_for_its_parent(self) -> None:
        parent = self.submit("./gradlew")
        self.begin(parent)
        self.submit("./gradlew", parent=parent)
        self.assertEqual(self.waits(), {})

    def test_a_running_jobs_child_goes_before_an_earlier_queued_build(self) -> None:
        parent = self.submit("./suite.sh")
        self.begin(parent)
        queued = self.submit("./gradlew", after=[parent])
        child = self.submit("./gradlew", parent=parent)
        self.assertEqual({number: why[1].split(" comes")[0] for number, why in self.waits().items()}, {queued: "job %d" % child})

    def test_a_project_file_that_cannot_be_read_holds_nobody(self) -> None:
        self.submit("./gradlew")
        second = self.submit("./gradlew")
        for name, text in (("cut", "{"), ("list", "[1]"), ("flat", '{"gradle": 1}')):
            (self.project(name) / ".executor.json").write_text(text)
            self.submit("./gradlew", cwd=self.dir / name)
        self.assertEqual(list(self.waits()), [second])


class EndTest(Case):
    def test_the_temporary_folder_goes_and_the_output_a_day_later(self) -> None:
        number = self.submit()
        ready = self.begin(number)
        (Path(ready.env["TMPDIR"]) / "left").write_bytes(b"x" * 5000)
        (Path(ready.env["FACCI_JOB_OUTPUT"]) / "result").write_bytes(b"x" * 5000)
        self.end(number)
        self.assertFalse(self.own("tmp", number).exists())
        rows = {row["kind"]: row for row in self.store.folder_rows(job=number)}
        self.assertEqual((rows["temporary"]["freed_at"], rows["output"]["delete_at"]), (1000.0, 1000.0 + DAY))
        self.assertGreaterEqual(min(rows["temporary"]["bytes"], rows["output"]["bytes"]), 5000)
        for now, there in ((999.0 + DAY, True), (1100.0 + DAY, False)):
            self.now = now
            folders.sweep(self.store)
            self.assertEqual(self.own("out", number).exists(), there)

    def test_an_earlier_databases_output_of_the_same_number_stays_and_is_not_this_jobs(self) -> None:
        old = self.own("out", 1)
        old.mkdir(parents=True)
        (old / "kept").write_text("always")
        number = self.submit(folders={"keep_output": 0})
        ready = self.begin(number)
        self.assertEqual((number, os.listdir(ready.env["FACCI_JOB_OUTPUT"])), (1, []))
        self.begin_again(number)
        self.end(number)
        self.now += 9 * DAY
        folders.sweep(self.store)
        self.assertEqual((self.own("out", "1.before-1000") / "kept").read_text(), "always")

    def test_an_output_kept_longer_than_its_jobs_record_goes_at_its_time_and_can_be_freed(self) -> None:
        for keep in (60 * DAY, "always"):
            number = self.submit(folders={"keep_output": keep})
            (Path(self.begin(number).env["FACCI_JOB_OUTPUT"]) / "result").write_text("x")
            self.end(number)
            with self.store.transaction() as con:
                con.execute("DELETE FROM jobs WHERE id = ?", (number,))
        self.now += 61 * DAY
        folders.sweep(self.store)
        self.assertEqual([self.own("out", n).exists() for n in (1, 2)], [False, True])
        self.assertTrue(folders.holds(self.store)[0]["can_free"])
        self.assertGreater(folders.free(self.store, 2), 0)
        self.assertFalse(self.own("out", 2).exists())

    def test_the_caller_says_how_long_the_output_stays(self) -> None:
        for keep, delete_at, there in ((0, None, False), (3 * 86400, 1000.0 + 3 * DAY, True), ("always", None, True)):
            with self.subTest(keep=keep):
                number = self.submit(folders={"keep_output": keep})
                (Path(self.begin(number).env["FACCI_JOB_OUTPUT"]) / "result").touch()
                self.end(number)
                [row] = self.store.folder_rows(job=number, kind="output")
                self.assertEqual((row["delete_at"], self.own("out", number).exists()), (delete_at, there))

    def test_an_empty_output_goes_at_once(self) -> None:
        number = self.submit()
        self.begin(number)
        self.end(number)
        self.assertFalse(self.own("out", number).exists())

    def test_a_lost_jobs_folders_are_ended_by_the_sweep_and_a_running_ones_stay(self) -> None:
        lost, runs = self.submit(), self.submit()
        for number in (lost, runs):
            (Path(self.begin(number).env["FACCI_JOB_OUTPUT"]) / "part").touch()
        self.store.finish(lost, 1, "lost")
        folders.sweep(self.store)  # as after a restart: this process has not seen the jobs
        self.assertEqual((self.own("tmp", lost).exists(), self.own("tmp", runs).exists()), (False, True))
        [row] = self.store.folder_rows(job=lost, kind="output")
        self.assertEqual(row["delete_at"], 1000.0 + DAY)

    def test_the_sweep_passes_over_a_job_queued_again(self) -> None:
        number = self.submit()
        out = Path(self.begin(number).env["FACCI_JOB_OUTPUT"])
        (out / "part").touch()
        folders.settle(self.store, self.store.job(number), 1)
        self.store.requeue(number, 1, "memory pressure critical")
        self.now += 2 * DAY
        folders.sweep(self.store)
        self.assertTrue(out.exists())
        self.begin(number)
        self.assertEqual([row["delete_at"] for row in self.store.folder_rows(job=number, kind="output")], [None])

    def test_one_folder_that_cannot_go_stops_no_other(self) -> None:
        stuck, other = self.submit(), self.submit()
        for number in (stuck, other):
            self.begin(number)
            self.store.finish(number, 1, "lost")
        real = folders.shutil.rmtree
        with mock.patch.object(folders.shutil, "rmtree", lambda path: real(path) if path != self.own("tmp", stuck) else self.fail_with(path)):
            with self.assertRaisesRegex(RuntimeError, "busy"):
                folders.sweep(self.store)
        self.assertFalse(self.own("tmp", other).exists())
        self.now += folders.SWEEP_SECONDS
        folders.sweep(self.store)
        self.assertFalse(self.own("tmp", stuck).exists(), "tried again")

    def fail_with(self, path: Path) -> None:
        raise OSError("busy")

    def test_what_the_caller_named_and_the_project_stay(self) -> None:
        ticket = self.project("tickets-12")
        (ticket / "mine").write_text("x")
        result = self.dir / "result"
        result.mkdir()
        number = self.submit(cwd=ticket, folders={"output": str(result), "writes": [str(ticket)], "keep_output": 0})
        self.begin(number)
        (ticket / "new").write_text("x")
        self.end(number)
        self.now += 30 * DAY
        folders.sweep(self.store)
        self.assertEqual(folders.free(self.store, number), 0)
        folders.clean_unused(self.store)
        self.assertEqual(sorted(path.name for path in ticket.iterdir()), [".git", "mine", "new"])
        self.assertTrue(result.is_dir())

    def test_another_jobs_output_named_by_a_caller_stays(self) -> None:
        first = self.submit()
        kept = Path(self.begin(first).env["FACCI_JOB_OUTPUT"])
        (kept / "result").touch()
        self.end(first)
        second = self.submit(folders={"output": str(kept), "keep_output": 0})
        self.begin(second)
        self.end(second)
        folders.free(self.store, second)
        self.assertTrue((kept / "result").exists())

    def test_a_link_is_never_followed(self) -> None:
        outside = self.dir / "outside"
        outside.mkdir()
        (outside / "mine").touch()
        inside, replaced = self.submit(), self.submit()
        (Path(self.begin(inside).env["TMPDIR"]) / "link").symlink_to(outside)
        temporary = Path(self.begin(replaced).env["TMPDIR"])
        temporary.rmdir()
        temporary.symlink_to(outside)
        for number in (inside, replaced):
            self.end(number)
            self.assertFalse(os.path.lexists(self.own("tmp", number)))
        self.assertTrue((outside / "mine").exists())
        self.own("tmp", "").rmdir()
        self.own("tmp", "").symlink_to(outside)
        (outside / "7").mkdir()
        with self.assertRaisesRegex(ValueError, "not the executor's own"):
            folders._delete(folders._base(self.store), "temporary", "7")
        self.assertTrue((outside / "7").exists())

    def test_a_mounted_volume_inside_stops_the_deletion(self) -> None:
        number = self.submit()
        self.begin(number)
        with mock.patch.object(folders, "_measure", return_value=(5, True)), self.assertRaisesRegex(ValueError, "mounted volume"):
            self.end(number)
        self.assertTrue(self.own("tmp", number).exists())

    def test_another_store_never_reaches_the_executors_own_folder(self) -> None:
        self.assertEqual(folders._base(self.store), self.dir / "store")
        self.assertEqual(folders._base(jx.Store(paths.data_folder())), paths.executor_folder())


class HoldsTest(Case):
    def test_holds_lists_what_is_there_largest_first_as_du_counts_it(self) -> None:
        build = self.submit("xcodebuild", "-scheme", "App")
        into = Path(self.begin(build).command[2])
        into.mkdir()
        (into / "big").write_bytes(b"x" * 300_000)
        os.link(into / "big", into / "same")
        self.end(build)
        output = self.submit("bash", "import.py")
        (Path(self.begin(output).env["FACCI_JOB_OUTPUT"]) / "some").write_bytes(b"x" * 100_000)
        self.end(output)
        running = self.submit()
        (Path(self.begin(running).env["TMPDIR"]) / "few").write_bytes(b"x" * 20_000)
        rows = folders.holds(self.store)
        self.assertEqual([(row["title"], row["job"], row["in_use"], row["can_free"]) for row in rows], [
            ("Build folder: shop", None, False, False), ("Output of job %d, import.py" % output, output, False, True),
            ("Temporary files of job %d, run.sh" % running, running, True, False), ("Output of job %d, run.sh" % running, running, True, False)])
        for row in rows:
            counted = subprocess.run(["du", "-sk", row["path"]], capture_output=True, text=True, check=True).stdout.split()[0]
            self.assertEqual(-(-row["bytes"] // 1024), int(counted), row["title"])
        self.assertFalse(rows[0]["unused_copy"])
        self.copy.rename(self.dir / "gone")
        self.assertTrue(folders.holds(self.store)[0]["unused_copy"])

    def test_the_rows_have_the_keys_of_the_sample(self) -> None:
        self.begin(self.submit())
        [sample, *_] = json.loads((support.EXECUTOR / "docs/sample/disk.json").read_text())["largest"]
        self.assertEqual(set(folders.holds(self.store)[0]), set(sample))

    def test_free_deletes_one_finished_jobs_own_files(self) -> None:
        one, two = self.submit(folders={"keep_output": "always"}), self.submit()
        for number in (one, two):
            (Path(self.begin(number).env["FACCI_JOB_OUTPUT"]) / "some").write_bytes(b"x" * 5000)
        with self.assertRaisesRegex(ValueError, "is running"):
            folders.free(self.store, one)
        self.end(one)
        self.assertGreaterEqual(folders.free(self.store, one), 5000)
        self.assertEqual((self.own("out", one).exists(), self.own("out", two).exists()), (False, True))
        self.assertEqual(folders.free(self.store, one), 0)
        with self.assertRaisesRegex(ValueError, "no job 99"):
            folders.free(self.store, 99)


class CleanTest(Case):
    def names(self) -> List[str]:
        return sorted(path.name for kind in ("build", "cache") for path in self.own(kind, "").glob("*"))

    def test_build_folders_and_caches_unused_for_7_days_go_and_a_held_one_never(self) -> None:
        ended, runs = self.submit("./x", folders={"caches": ["old", "held"]}), self.submit("./x", folders={"caches": ["held"]})
        for number in (ended, runs):
            self.begin(number)
        self.end(ended)
        self.now += 7 * DAY
        self.assertEqual(folders.unused(self.store), [], "7 days are not over")
        self.now += 1
        command = [sys.executable, str(support.EXECUTOR / "clean_folders.py"), "--store", str(self.dir / "store")]
        listed = subprocess.run(command, capture_output=True, text=True)  # by the real clock, long after
        self.assertIn("would delete 1,", listed.stdout, listed.stderr)
        self.assertEqual(self.names(), ["held", "old"])
        done = subprocess.run([*command, "--apply"], capture_output=True, text=True)
        self.assertIn("Shared cache: old", done.stdout, done.stderr)
        self.assertEqual(self.names(), ["held"])
        self.assertEqual([row["name"] for row in self.store.folder_rows(kind="cache") if row["freed_at"]], ["old"])

    def test_a_caches_name_has_one_case(self) -> None:
        number = self.submit(folders={"caches": ["Models"]})
        with self.assertRaisesRegex(ValueError, "one lower-case word"):
            self.begin(number)

    def test_what_a_stopped_run_left_goes_and_one_that_cannot_go_stops_no_other(self) -> None:
        for name in ("a", "b"):
            number = self.submit(folders={"caches": [name]})
            self.begin(number)
            self.end(number)
        left = self.own("cache", ".going-a")
        left.mkdir()
        (left / "x").write_text("x")
        self.now += 8 * DAY
        real = folders._delete

        def refuse(base: Path, kind: str, name: str) -> int:
            if name.endswith("-b") and self.own("cache", name).exists():
                raise OSError("busy")
            return real(base, kind, name)
        with mock.patch.object(folders, "_delete", refuse), mock.patch("sys.stderr"):
            self.assertEqual([Path(row["path"]).name for row in folders.clean_unused(self.store)], ["a"])
        self.assertEqual(sorted(path.name for path in self.own("cache", "").iterdir()), [".going-b"])

    def test_a_job_that_starts_meanwhile_keeps_its_cache(self) -> None:
        self.begin(first := self.submit("./x", folders={"caches": ["one"]}))
        self.end(first)
        self.now += 8 * DAY
        real, late = folders.unused, self.submit("./x", folders={"caches": ["one"]})

        def then_start(store: Any) -> List[dict]:
            rows = real(store)
            self.begin(late)
            return rows
        with mock.patch.object(folders, "unused", then_start):
            self.assertEqual(folders.clean_unused(self.store), [])
        self.assertEqual(self.names(), ["one"])


class RunTest(Case):
    """Real jobs, through the executor and its supervisor."""

    def run_jobs(self, *numbers: int, until: str = "ended", seconds: float = 40) -> None:
        idle = lambda: host_budget.Host(at=time.time(), cpu_busy_pct=0, mem_used_gb=0, pressure=1, load1=None, runnable=None, cpu_sys=None, disk_xfrs=None)
        executor = jx.Executor(self.store, read=idle, budget=host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={}))
        end = time.monotonic() + seconds
        try:
            while time.monotonic() < end:
                executor.pass_once()
                jobs = [self.store.job(number) for number in numbers]
                if all((self.own("tmp", job["id"]) / "ready").exists() if until == "ready" else job["state"] in jx.FINISHED for job in jobs):
                    return
                select.select([], [], [], 0.1)  # the children run
        finally:
            executor.close()
        self.fail("the jobs are not %s: %s" % (until, [job["state"] for job in jobs]))

    def test_no_job_leaves_a_temporary_folder(self) -> None:
        self.store.clock = time.time
        failed = self.submit("/bin/sh", "-c", 'touch "$TMPDIR/left"; exit 3', mem_gb=0)
        cancelled = self.submit("/bin/sh", "-c", 'touch "$TMPDIR/ready"; sleep 60', mem_gb=0)
        lost = self.submit("/bin/sh", "-c", 'touch "$TMPDIR/ready"; sleep 60', mem_gb=0)
        self.run_jobs(cancelled, lost, until="ready")
        self.store.cancel(job_id=cancelled)
        os.kill(self.store.job(lost)["pid"], 9)  # the supervisor
        folders._swept.clear()  # as a restarted executor has
        self.run_jobs(failed, cancelled, lost)
        self.assertEqual([self.store.job(number)["state"] for number in (failed, cancelled, lost)], ["failed", "cancelled", "lost"])
        folders._swept.clear()
        folders.sweep(self.store)
        self.assertEqual(list(self.own("tmp", "").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
