"""heavy_slots.py: agent builds as jobs, and the boot token."""
import importlib.util
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
import support

support.private_facci_root()  # the run slots are under the root: each test has its own

RUNNER = Path(__file__).resolve().parents[1]
SCRIPT = RUNNER / "heavy_slots.py"
spec = importlib.util.spec_from_file_location("heavy_slots", SCRIPT)
heavy_slots = importlib.util.module_from_spec(spec)
sys.modules["heavy_slots"] = heavy_slots
spec.loader.exec_module(heavy_slots)
import host_budget  # noqa: E402
import job_env  # noqa: E402
import job_logs  # noqa: E402


class StillWaiting(Exception):
    """Raised by a test's sleep: the wait reached its first sleep instead of a grant."""


def still_waiting(seconds):
    raise StillWaiting


jx = heavy_slots.executor_module()  # job_executor.py beside heavy_slots.py, as `run` loads it
BUDGET = host_budget.Budget(cpu_count=10, cpu_target_pct=80, target_line_gb=49, stop_line_gb=51, resources={})
CLEAN = ("HEAVY_LEASE_HELD", "GITHUB_ACTIONS", "HEAVY_LEASE", "FACCI_JOB_ID", "FACCI_JOB_STORE", "FACCI_JOBS",
         "FACCI_WORKER", "FACCI_TICKET", "FACCI_ATTEMPT", "FACCI_REPORT_BY", "FACCI_TYPE_CHECKER", "FACCI_CHANGED_BASE",
         "FACCI_TEST_STATE", "TRACE_OUT", "FACCI_HELPERS_WHOLE_SUITE",
         "FACCI_JOB_TICKET", "HELPER_TIMEOUT")  # each changes what a run records


def reading(cpu=0.0, mem=0.0):
    return host_budget.Host(time.time(), cpu, mem, 1)


class BuildJobTest(unittest.TestCase):
    """`heavy_slots.py run` submits the build as a job, waits for it and exits with its exit; real processes on a
    temporary store, with an executor over it driven by the test at a reading the test sets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = jx.Store(self.tmp / "jobs")
        self.reading = reading()
        support.hold_store(self, self.store)
        self.executor = jx.Executor(self.store, read=lambda: self.reading, budget=BUDGET)
        self.addCleanup(self.end)
        self.env = {k: v for k, v in os.environ.items() if k not in CLEAN}
        self.env["FACCI_JOB_STORE"] = str(self.store.dir)

    def end(self):
        for row in self.store.jobs():
            for pid in filter(None, (row.get("pgid"), row.get("pid"))):
                for kill in (os.killpg, os.kill):
                    try:
                        kill(pid, 9)
                    except OSError:
                        pass
        self.executor.close()

    def start(self, *args, **env):
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "run", *args], env=dict(self.env, **env),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        return proc

    def until(self, check, what, bound=30.0):
        end = time.monotonic() + bound
        while time.monotonic() < end:
            self.executor.pass_once()
            value = check()
            if value:
                return value
            time.sleep(0.1)
        self.fail("%s not within %.0f s" % (what, bound))

    def finish(self, proc):
        self.until(lambda: proc.poll() is not None, "run's exit")
        out, err = proc.communicate()
        return proc.returncode, out, err

    def occupy(self):
        """Start a long job that declares a core, so the executor's one-job rule starts no build; only_job and
        builds leave it out."""
        self.occupant = self.store.submit(["/bin/sh", "-c", "exec sleep 600"], priority="checks", cores=1, mem_gb=0)
        self.until(lambda: self.store.job(self.occupant)["state"] == "running", "the occupant's start")

    def builds(self):
        return [j for j in self.store.jobs() if j["id"] != getattr(self, "occupant", None)]

    def only_job(self):
        jobs = self.builds()
        self.assertEqual(len(jobs), 1, jobs)
        return jobs[0]

    def test_a_build_stores_only_named_variables_never_a_session_secret(self):
        self.occupy()
        secrets = {"GEMINI_API_KEY": "stand-in", "CLAUDE_CODE_MESSAGING_TOKEN": "stand-in", "SSH_AUTH_SOCK": "stand-in",
                   "UNKNOWN_SERVICE_TOKEN": "stand-in", "GH_TOKEN": "stand-in", "ANTHROPIC_API_KEY": "stand-in"}
        proc = self.start("--kind", "interactive", "--units", "1", "--max-wait", "0", "--", "/bin/sh", "-c", "true",
                          PATH="/bin:/usr/bin", FACCI_JOBS="4", **secrets)
        self.until(lambda: self.builds(), "the build's submit")
        stored = self.store.env(self.only_job()["id"])
        self.assertEqual(set(stored) & set(secrets), set())
        self.assertLessEqual(set(stored), job_env.SESSION_ENV | {"FACCI_JOBS", "HEAVY_LEASE_HELD"})
        self.assertEqual(stored["PATH"], "/bin:/usr/bin")
        self.assertEqual(stored["HEAVY_LEASE_HELD"], "1")
        proc.kill()

    def site(self, **values):
        """The environment of a home whose site file holds `values`."""
        path = self.tmp / "home/.config/facci/site.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(values))
        return {"HOME": str(self.tmp / "home")}

    def test_a_name_the_site_file_lists_reaches_the_job_and_another_does_not(self):
        self.occupy()
        proc = self.start("--kind", "interactive", "--units", "1", "--max-wait", "0", "--", "/bin/sh", "-c", "true",
                          SHOP_BACKEND_URL="stand-in", SHOP_OTHER="stand-in", JAVA_HOME="stand-in", **self.site(session_env=["SHOP_BACKEND_URL"]))
        self.until(lambda: self.builds(), "the build's submit")
        stored = self.store.env(self.only_job()["id"])
        self.assertEqual({k for k in stored if k.startswith("SHOP_") or k == "JAVA_HOME"}, {"SHOP_BACKEND_URL", "JAVA_HOME"})
        proc.kill()

    def test_a_build_whose_environment_holds_a_listed_secret_runs_in_place_and_stores_nothing(self):
        proc = self.start("--kind", "interactive", "--units", "1", "--", "/bin/sh", "-c", "echo ran-here",
                          SHOP_SIGNING_PASSWORD="stand-in-value", **self.site(secret_env=["SHOP_SIGNING_PASSWORD"]))
        code, out, err = self.finish(proc)
        self.assertEqual((code, out.strip()), (0, "ran-here"), err)
        self.assertEqual(self.store.jobs(), [], "no job: nothing was stored")
        warnings = [line for line in err.splitlines() if "outside the job queue" in line]
        self.assertEqual(len(warnings), 1, err)
        self.assertIn("SHOP_SIGNING_PASSWORD", warnings[0])
        self.assertNotIn("stand-in-value", err)

    def test_a_worker_build_runs_as_a_child_class_job_and_returns_its_log_and_exit(self):
        proc = self.start("--kind", "worker", "--units", "1", "--", "/bin/sh", "-c", "echo built; exit 3",
                          FACCI_JOB_TICKET="acme/shop#12")
        code, out, err = self.finish(proc)
        self.assertEqual(code, 3)
        self.assertIn("built", out)
        job = self.only_job()
        self.assertEqual((job["state"], job["exit_code"], job["priority"], job["cores"], job["mem_gb"], job["submitter"]),
                         ("failed", 3, "child", heavy_slots.BUILD_CORES, heavy_slots.BUILD_MEM_GB, "session"))
        # the build also records the branch, head and changed files of the checkout it ran in, when it is one
        self.assertEqual({k: v for k, v in job["meta"].items() if k not in ("branch", "head", "dirty")},
                         {"kind": "worker", "tool": "sh", "type": "sh"})
        self.assertEqual(Path(job["log"]).parts[-4:-2], ("jobs", "logs"), "a ticket's build logs in the store, as any job")
        self.assertEqual(job["ticket"], "acme/shop#12", "the ticket column, not a meta copy")
        self.assertIn("job %d queued: sh; 4 cores, 6 GB declared" % job["id"], err)

    def repo(self, name, *files):
        """A git repository with one commit per file name; returns (path, [commit ids])."""
        path = self.tmp / name
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        commits = []
        for one in files:
            (path / one).write_text(one)
            for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                                         "commit", "-q", "-m", one]):
                subprocess.run(["git", *args], cwd=path, check=True)
            commits.append(subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True,
                                          text=True).stdout.strip())
        return path, commits

    def test_a_build_over_the_cpu_target_waits_with_a_cpu_reason_and_starts_when_it_clears(self):
        self.occupy()
        self.reading = reading(cpu=95)
        proc = self.start("--kind", "interactive", "--units", "1", "--max-wait", "0", "--", "/bin/sh", "-c", "echo ran")
        # the executor first records `pending` (not yet considered) and then admission's own kind: wait for the cpu one, not the first
        job = self.until(lambda: next((j for j in self.builds() if j["wait_kind"] == "cpu"), None), "a cpu wait reason")
        self.assertEqual((job["state"], job["wait_kind"], job["priority"]), ("queued", "cpu", "checks"))
        self.assertIn("cores busy", job["wait_reason"])
        self.assertIn("HEAVY_LEASE_HELD", job["env_keys"], "a nested run inside the build runs in place")
        self.assertIn("FACCI_JOBS", job["env_keys"], "the declared cores reach a test runner")
        self.reading = reading(cpu=10)
        code, out, _ = self.finish(proc)
        self.assertEqual((code, out.strip(), self.only_job()["state"]), (0, "ran", "succeeded"))

    def test_a_build_started_inside_a_job_is_its_child(self):
        parent = self.store.submit(["true"], priority="worker")
        proc = self.start("--kind", "worker", "--units", "1", "--", "true", FACCI_JOB_ID=str(parent))
        self.assertEqual(self.finish(proc)[0], 0)
        child = [j for j in self.store.jobs() if j["id"] != parent][0]
        self.assertEqual((child["parent"], child["priority"], child["submitter"]), (parent, "child", "job %d" % parent))

    def test_inside_a_build_or_a_childs_command_it_runs_in_place_with_no_second_job(self):
        root = self.store.submit(["true"], priority="worker")
        child = self.store.submit(["true"], parent=root)
        for env in ({"HEAVY_LEASE_HELD": "1"}, {"GITHUB_ACTIONS": "true"}, {"FACCI_JOB_ID": str(child)}):
            with self.subTest(env=env):
                proc = self.start("--kind", "worker", "--units", "1", "--", "/bin/sh", "-c", "echo here", **env)
                out, _ = proc.communicate(timeout=30)
                self.assertEqual((proc.returncode, out.strip()), (0, "here"))
        self.assertEqual(len(self.store.jobs()), 2, "nesting stops at two levels: the child's build runs inside it")

    def wrapper_build(self):
        """A project's own build script: it itself calls
        `heavy_slots.py run -- ./gradlew`, and a gradlew that prints the arguments it got."""
        gradlew = self.tmp / "gradlew"
        gradlew.write_text("#!/bin/sh\necho \"gradle $*\"\n")
        gradlew.chmod(0o755)
        script = self.tmp / "android.sh"
        script.write_text('#!/bin/sh\nexec "%s" "%s" run --kind "${FACCI_LEASE_KIND:-interactive}" --units 1 -- "%s" test\n'
                          % (sys.executable, SCRIPT, gradlew))
        script.chmod(0o755)
        return str(script)

    def test_a_wrapper_scripts_inner_run_inside_the_child_job_runs_in_place_with_the_jobs_cores(self):
        # (a) the agent's build was submitted as a child; its command reaches `run` again: no second job, no failure
        root = self.store.submit(["true"], priority="worker")
        proc = self.start("--kind", "worker", "--units", "1", "--cores", "3", "--", self.wrapper_build(),
                          FACCI_JOB_ID=str(root), FACCI_LEASE_KIND="worker")
        code, out, err = self.finish(proc)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "gradle test --max-workers=3")
        self.assertEqual(len(self.store.jobs()), 2, "the root and its one child; the inner run submitted nothing")

    def test_a_root_job_that_already_holds_its_builds_admission_runs_the_inner_run_in_place(self):
        # (b) a job whose own command is the build declared its cores and memory, and marks it with HEAVY_LEASE_HELD
        suite = self.store.submit([self.wrapper_build()], priority="checks", cores=5, mem_gb=6,
                                 env=dict(self.env, HEAVY_LEASE_HELD="1"))
        job = self.until(lambda: self.store.job(suite)["state"] in jx.FINISHED and self.store.job(suite), "the suite's end")
        self.assertEqual((job["state"], job["exit_code"]), ("succeeded", 0))
        log = Path(job["log"]).read_text()
        self.assertIn("gradle test --max-workers=5", log)
        self.assertEqual(len(self.store.jobs()), 1, "the build was admitted once, as the job")

    def test_sigterm_to_a_waiting_run_cancels_its_job_and_ends_the_build(self):
        proc = self.start("--kind", "worker", "--units", "1", "--", "/bin/sh", "-c", "echo up; exec sleep 600")
        job = self.until(lambda: next((j for j in self.store.jobs() if j["state"] == "running" and j["pgid"]), None),
                         "the build's start")
        os.kill(proc.pid, signal.SIGTERM)
        self.until(lambda: self.store.job(job["id"])["state"] == "cancelled", "the cancel")
        code, _, err = self.finish(proc)
        self.assertEqual(code, 143)
        self.assertIn("job %d cancelled" % job["id"], err)
        self.until(lambda: not heavy_slots.pid_alive(job["pgid"]), "the build's exit")

    def test_max_wait_leaves_a_still_queued_job_in_place_and_exits_75(self):  # it no longer cancels
        self.occupy()
        self.reading = reading(cpu=95)
        proc = self.start("--kind", "interactive", "--units", "1", "--max-wait", "1", "--", "true")
        code, _, err = self.finish(proc)
        job = self.only_job()
        self.assertEqual((code, job["state"]), (heavy_slots.MAX_WAIT_EXIT, "queued"))
        self.assertRegex(err, r"job %d waits, 1st in the queue: .*cores busy" % job["id"])
        self.assertIn("job %d still waits after 1 s and keeps its place" % job["id"], err)
        self.assertIn("heavy_slots.py attach %d\n" % job["id"], err)

    def test_max_wait_with_no_executor_running_says_so(self):  # not "host busy"
        idle = self.tmp / "idle-store"
        proc = self.start("--kind", "interactive", "--units", "1", "--max-wait", "1", "--", "true",
                          FACCI_JOB_STORE=str(idle))
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, heavy_slots.MAX_WAIT_EXIT)
        self.assertRegex(err, r"no executor runs on \S+; the job starts when one does")
        self.assertIn("still waits after 1 s and keeps its place", err)
        self.assertNotIn("waits, ", err)

    def test_the_attach_command_returns_a_finished_builds_exit_with_its_log_tail(self):
        proc = self.start("--kind", "interactive", "--units", "1", "--", "/bin/sh", "-c", "echo built; exit 5")
        self.assertEqual(self.finish(proc)[0], 5)
        number = self.only_job()["id"]
        again = subprocess.run([sys.executable, str(SCRIPT), "attach", str(number)], env=self.env, capture_output=True,
                               text=True, timeout=60)
        self.assertEqual((again.returncode, again.stdout), (5, "built\n"))
        self.assertIn("job %d failed in 0 s; exit 5; log: " % number, again.stderr)
        missing = subprocess.run([sys.executable, str(SCRIPT), "attach", "999"], env=self.env, capture_output=True,
                                 text=True, timeout=60)
        self.assertEqual(missing.returncode, 2)

    def test_a_job_id_the_store_does_not_hold_submits_a_root_job_with_one_warning(self):
        proc = self.start("--kind", "worker", "--units", "1", "--", "true", FACCI_JOB_ID="9999")
        code, _, err = self.finish(proc)
        self.assertEqual(code, 0, err)
        job = self.only_job()
        self.assertEqual((job["parent"], job["priority"], job["state"]), (None, "child", "succeeded"))
        self.assertEqual(len([line for line in err.splitlines() if "warning" in line]), 1, err)
        self.assertIn("FACCI_JOB_ID=9999 names no job", err)

    def test_a_maintenance_build_is_its_own_kind_and_class(self):
        proc = self.start("--kind", "maintenance", "--units", "1", "--", "true")
        self.assertEqual(self.finish(proc)[0], 0)
        job = self.only_job()
        self.assertEqual((job["priority"], job["meta"]["kind"]), ("maintenance", "maintenance"))

    def test_a_job_cancelled_while_queued_is_named_as_cancelled_not_a_plain_exit(self):
        self.occupy()
        self.reading = reading(cpu=95)
        proc = self.start("--kind", "worker", "--units", "1", "--", "true")
        job = self.until(lambda: next(iter(self.builds()), None), "the submit")
        self.store.cancel(job_id=job["id"])
        code, _, err = self.finish(proc)
        self.assertEqual(code, 1)
        self.assertIn("job %d was cancelled" % job["id"], err)

    def test_an_unusable_store_runs_the_build_in_place_with_one_warning(self):
        blocker = self.tmp / "file"
        blocker.write_text("")
        proc = self.start("--kind", "interactive", "--units", "1", "--", "/bin/sh", "-c", "exit 4",
                          FACCI_JOB_STORE=str(blocker / "jobs"))
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(len([line for line in err.splitlines() if "warning" in line]), 1, err)
        self.assertIn("the build runs outside a job", err)

    def test_a_class_the_store_refuses_is_an_error(self):
        proc = self.start("--kind", "interactive", "--units", "1", "--priority", "urgent", "--", "true")
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("priority class must be one of", err)
        self.assertEqual(self.store.jobs(), [])

    def test_submit_options_pass_through_to_the_job(self):
        proc = self.start("--kind", "interactive", "--units", "2", "--cores", "3", "--mem", "2", "--key", "pr-9@abc",
                          "--meta", "raised=1", "--", "true")
        self.assertEqual(self.finish(proc)[0], 0)
        job = self.only_job()
        self.assertEqual((job["cores"], job["mem_gb"], job["cancel_key"], job["meta"]["raised"]), (3, 2, "pr-9@abc", "1"))


    def test_type_names_the_job_and_its_dashboard_type_where_the_command_would_name_python3(self):
        proc = self.start("--kind", "interactive", "--units", "1", "--type", "install-proof", "--resource", "install-proof",
                          "--resource", "whole-suite", "--cores", "4", "--mem", "8", "--priority", "checks", "--",
                          sys.executable, "-c", "pass")
        self.assertEqual(self.finish(proc)[0], 0)
        job = self.only_job()
        self.assertEqual((job["meta"]["type"], job["meta"]["tool"]), ("install-proof", Path(sys.executable).name))
        self.assertEqual((job["priority"], job["cores"], job["mem_gb"]), ("checks", 4, 8))
        self.assertEqual(job["resources"], {"install-proof": 1, "whole-suite": 1})

    def test_without_type_the_command_names_the_type_as_before(self):
        self.assertEqual(self.finish(self.start("--kind", "interactive", "--units", "1", "--", "true"))[0], 0)
        self.assertEqual(self.only_job()["meta"]["type"], "true")

    def test_run_help_names_type_so_an_installer_can_tell_an_older_copy_without_it(self):
        done = subprocess.run([sys.executable, str(SCRIPT), "run", "--help"], capture_output=True, text=True)
        self.assertIn("--type", done.stdout)

    def test_a_session_names_its_run_s_ticket(self):
        proc = self.start("--kind", "interactive", "--units", "1", "--ticket", "acme/shop#7", "--", "true")
        self.assertEqual(self.finish(proc)[0], 0)
        self.assertEqual(self.only_job()["ticket"], "acme/shop#7")

    def test_a_run_is_normal_by_default_and_a_ticket_in_any_other_form_is_refused(self):
        self.assertEqual(self.finish(self.start("--kind", "interactive", "--units", "1", "--", "true"))[0], 0)
        self.assertFalse(self.only_job()["raised"])
        proc = self.start("--kind", "interactive", "--units", "1", "--ticket", "7", "--", "true")
        _, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("owner/repo#N", err)


class NoteJobTest(unittest.TestCase):
    """`heavy_slots.py note JOB KEY=JSON...` sets fields in a running job's meta; a helper-tests run writes its
    module counts to its own job this way."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name) / "jobs"
        self.store = heavy_slots.executor_module().Store(self.folder)
        self.number = self.store.submit(["true"], priority="checks", cores=1, mem_gb=1, meta={"type": "helper-tests"})

    def note(self, *fields, folder=None):
        env = dict(os.environ, FACCI_JOB_STORE=str(folder or self.folder))
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "note", str(self.number), *fields],
                              capture_output=True, text=True, timeout=60, env=env)

    def test_a_running_job_takes_json_fields_beside_its_meta(self):
        self.assertIsNotNone(self.store.claim(self.number))
        done = self.note('module_counts={"reused": 2, "ran": 3}', "note=1")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        meta = self.store.job(self.number)["meta"]
        self.assertEqual((meta["module_counts"], meta["note"], meta["type"]), ({"reused": 2, "ran": 3}, 1, "helper-tests"))

    def test_a_job_that_is_not_running_is_one_line_and_exit_1(self):
        done = self.note('module_counts={"reused": 0, "ran": 1}')
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stderr.strip(), "heavy_slots: note: job %d is not running in %s" % (self.number, self.folder))
        self.assertNotIn("module_counts", self.store.job(self.number)["meta"])

    def test_a_missing_store_is_never_created_and_a_value_that_is_not_json_is_refused(self):
        missing = Path(self.temporary.name) / "no-store"
        done = self.note("a=1", folder=missing)
        self.assertEqual((done.returncode, done.stderr.strip()), (1, "heavy_slots: note: no job store in %s" % missing))
        self.assertFalse(missing.exists())
        bad = self.note("a=not json")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("heavy_slots: note:", bad.stderr)


class RefusingStore:
    """A store a sandboxed worker reaches: it opens, and its submit cannot write jobs.sqlite."""

    def __init__(self, folder, clock=None):
        self.dir = Path(folder)

    def job(self, number):
        return None

    def submit(self, *args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")


def unopenable_store(folder, clock=None):
    """The store as the Codex sandbox opens it: jobs.sqlite cannot be opened."""
    raise sqlite3.OperationalError("unable to open database file")


class FakeClock:
    """A controlled clock: `sleep` moves it, and runs `hook` (the test's executor pass, a signal) first."""

    def __init__(self, start=1_000_000.0):
        self.now, self.hook = start, None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        if self.hook:
            self.hook()
        self.now += seconds


class AttachTest(unittest.TestCase):
    """An interactive build still queued at the wait limit keeps its place, `attach` comes back for it, and
    the executor cancels a queued job nobody has waited for during WAITER_STALE_SECONDS. In-process, on a controlled clock;
    the test holds the queue with a pause."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.clock = FakeClock()
        self.store = jx.Store(self.tmp / "jobs", clock=self.clock)
        support.hold_store(self, self.store)
        self.executor = jx.Executor(self.store, read=lambda: host_budget.Host(self.clock(), 0, 0, 1), budget=BUDGET, clock=self.clock)
        self.addCleanup(self.executor.close)
        self.addCleanup(self.end)
        self.store.pause("the test")
        self.out, self.lines = io.BytesIO(), []
        self.env = {"FACCI_JOB_STORE": str(self.store.dir)}

    def end(self):
        for row in self.store.jobs():
            for pid in filter(None, (row.get("pgid"), row.get("pid"))):
                for kill in (os.killpg, os.kill):
                    try:
                        kill(pid, 9)
                    except OSError:
                        pass

    def runner(self, poll=1):
        return heavy_slots.BuildRun(environ=dict(self.env), out=self.out, err=self.lines.append, clock=self.clock,
                                    sleep=self.clock.sleep, poll=poll, executor=jx)

    def release(self):
        """Open the queue: from now on each sleep of the waiter is one executor pass."""
        self.store.resume("the test")
        self.clock.hook = lambda: (self.executor.pass_once(), time.sleep(0.05))

    def submit(self, command=("true",), **kw):
        return self.runner().run(list(command), "interactive", **kw)

    def job(self):
        return max(self.store.jobs(), key=lambda j: j["id"])

    def leave(self, **kw):
        """A run that reaches its limit while the queue is held; returns (exit, job)."""
        code = self.submit(**kw)
        return code, self.job()

    def test_a_queued_interactive_build_at_the_limit_stays_queued_and_run_says_how_to_come_back(self):
        code, job = self.leave()
        self.assertEqual((code, job["state"]), (heavy_slots.MAX_WAIT_EXIT, "queued"))
        line = [t for t in self.lines if "keeps its place" in t]
        self.assertEqual(len(line), 1, self.lines)
        self.assertIn("job %d still waits after %d s" % (job["id"], heavy_slots.INTERACTIVE_MAX_WAIT_SECONDS), line[0])
        self.assertIn("%d min" % (jx.WAITER_STALE_SECONDS // 60), line[0])
        self.assertEqual(self.lines[-1], "wait again with: python3 %s attach %d" % (heavy_slots.HERE / "heavy_slots.py", job["id"]))
        self.assertEqual(self.clock() - 1_000_000.0, heavy_slots.INTERACTIVE_MAX_WAIT_SECONDS)

    def test_an_explicit_max_wait_is_that_many_seconds_then_leaves_the_job_queued(self):
        code = self.submit(max_wait=7)
        self.assertEqual((code, self.job()["state"], self.clock() - 1_000_000.0), (heavy_slots.MAX_WAIT_EXIT, "queued", 7))

    def test_attach_after_the_job_started_streams_its_log_and_returns_the_jobs_exit_code(self):
        _, job = self.leave(command=("/bin/sh", "-c", "echo one; echo two; exit 3"))
        self.release()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 3)
        self.assertEqual(self.out.getvalue(), b"one\ntwo\n")

    def test_a_stream_still_shows_the_jobs_last_lines_written_just_before_the_final_compaction(self):
        path = self.tmp / "capped.log"
        log = job_logs.JobLog(path, head=1000, tail=1000)
        log.output(b"a" * 2500)
        runner = self.runner()
        self.assertEqual(runner.stream(str(path), 0), 2500)
        log.output(b"SUMMARY: 3 passed\n")
        log.settle()  # the file is now shorter than the stream's place
        log.__exit__()
        self.out.seek(0), self.out.truncate()
        runner.stream(str(path), 2500)
        self.assertTrue(self.out.getvalue().startswith(b"[log capped]\n"), self.out.getvalue()[:40])
        self.assertTrue(self.out.getvalue().endswith(b"SUMMARY: 3 passed\n"), self.out.getvalue()[-40:])

    def test_attach_streams_from_where_the_last_waiter_stood(self):
        go = self.tmp / "go"  # the job ends only after this file exists, so it is still running when attach starts
        _, job = self.leave(command=("/bin/sh", "-c", "echo one; while [ ! -e %s ]; do sleep 0.02; done; echo two" % go))
        self.store.note_waiter(job["id"], 4)  # "one\n" was already shown
        self.release()
        self.clock.hook = None
        for _ in range(200):  # run passes until the job is started and has written "one\n"
            self.executor.pass_once()
            if Path(job["log"]).is_file() and Path(job["log"]).stat().st_size >= 4:
                break
            time.sleep(0.05)
        self.assertEqual(self.store.job(job["id"])["state"], "running")
        def release_and_pass():
            go.touch()
            self.executor.pass_once()
            time.sleep(0.05)
        self.clock.hook = release_and_pass
        self.assertEqual(self.runner().attach(self.store, job["id"]), 0)
        self.assertEqual(self.out.getvalue(), b"two\n")

    def test_attach_to_a_finished_job_returns_its_code_at_once_with_the_log_tail_and_place(self):
        _, job = self.leave(command=("/bin/sh", "-c", "echo done; exit 4"))
        self.release()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 4)
        self.out.seek(0), self.out.truncate()
        self.clock.hook = lambda: self.fail("a finished job is not waited for")
        before = self.clock()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 4)
        self.assertEqual((self.out.getvalue(), self.clock() - before), (b"done\n", 0))
        self.assertTrue(any(job["log"] in t for t in self.lines), self.lines)

    def test_attach_to_a_finished_job_whose_log_was_packed_shows_the_same_tail(self):
        _, job = self.leave(command=("/bin/sh", "-c", "printf 'one\\377\\n'; echo two; exit 4"))
        self.release()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 4)
        self.out.seek(0), self.out.truncate()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 4)
        plain = self.out.getvalue()
        job_logs.pack_log(job["log"])
        self.out.seek(0), self.out.truncate()
        self.assertEqual(self.runner().attach(self.store, job["id"]), 4)
        self.assertEqual((plain, self.out.getvalue()), (b"one\xff\ntwo\n", b"one\xff\ntwo\n"), "byte-exact")

    def test_attach_can_be_repeated_and_has_the_same_limit(self):
        _, job = self.leave()
        for _ in range(2):
            before = self.clock()
            self.assertEqual(self.runner().attach(self.store, job["id"]), heavy_slots.MAX_WAIT_EXIT)
            self.assertEqual((self.job()["state"], self.clock() - before), ("queued", heavy_slots.INTERACTIVE_MAX_WAIT_SECONDS))
        self.assertEqual(self.runner().attach(self.store, job["id"], max_wait=5), heavy_slots.MAX_WAIT_EXIT)

    def test_attach_to_no_job_or_to_a_job_that_is_no_build_is_an_error(self):
        self.assertEqual(self.runner().attach(self.store, 99), 2)
        other = self.store.submit(["true"], priority="checks")
        self.assertEqual(self.runner().attach(self.store, other), 2)
        self.assertEqual(self.store.job(other)["state"], "queued")

    def test_a_job_with_no_waiter_for_the_stale_time_is_cancelled_while_queued_with_the_reason(self):
        _, job = self.leave()
        self.clock.now += jx.WAITER_STALE_SECONDS - 1
        self.executor.pass_once()
        self.assertEqual(self.store.job(job["id"])["state"], "queued")
        self.clock.now += 1  # exactly the stale time: a boundary moved by one second fails here
        self.executor.pass_once()
        self.assertEqual(self.store.job(job["id"])["state"], "cancelled")
        detail = " ".join(e["detail"] or "" for e in self.store.events(job["id"]) if e["kind"] == "cancelled")
        self.assertIn("no waiter attached for %d s" % jx.WAITER_STALE_SECONDS, detail)
        self.assertEqual(self.runner().attach(self.store, job["id"]), 1)
        self.assertIn("job %d was cancelled: no waiter for %d min" % (job["id"], jx.WAITER_STALE_SECONDS // 60), self.lines)

    def test_a_job_with_a_live_waiter_is_not_cancelled(self):
        _, job = self.leave()
        hold = self.clock.hook = lambda: self.executor.pass_once()
        # each poll steps to one second short of the stale time: only the waiter's refreshed note keeps the job
        self.assertEqual(self.runner(poll=jx.WAITER_STALE_SECONDS - 1).attach(self.store, job["id"], max_wait=jx.WAITER_STALE_SECONDS * 3),
                         heavy_slots.MAX_WAIT_EXIT)
        self.assertEqual(self.job()["state"], "queued")
        self.assertIsNotNone(hold)

    def test_a_job_without_a_waiter_mark_is_never_cancelled_for_having_none(self):
        number = self.store.submit(["true"], priority="checks", meta={"kind": "worker"})
        self.clock.now += jx.WAITER_STALE_SECONDS * 5
        self.executor.pass_once()
        self.assertEqual(self.store.job(number)["state"], "queued")

    def test_a_job_already_running_when_its_waiter_left_is_not_cancelled_by_the_stale_rule(self):
        code, job = self.leave(command=("/bin/sh", "-c", "exec sleep 600"))
        self.release()
        self.clock.hook = None
        for _ in range(100):
            self.executor.pass_once()
            if self.store.job(job["id"])["state"] == "running":
                break
            time.sleep(0.05)
        self.clock.now += jx.WAITER_STALE_SECONDS * 2
        self.executor.pass_once()
        self.assertEqual(self.store.job(job["id"])["state"], "running")

    def test_an_interrupt_to_a_waiting_run_or_attach_still_cancels_the_job(self):
        for sig, code in ((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)):
            with self.subTest(signal=sig.name):
                self.clock.hook = lambda sig=sig: os.kill(os.getpid(), sig)
                self.assertEqual(self.submit(), code)
                self.assertEqual(self.job()["state"], "cancelled")
                self.clock.hook = None
                _, queued = self.leave()
                self.clock.hook = lambda sig=sig: os.kill(os.getpid(), sig)
                self.assertEqual(self.runner().attach(self.store, queued["id"]), code)
                self.assertEqual(self.job()["state"], "cancelled")
                self.clock.hook = None

    def test_a_caller_with_no_one_to_attach_cancels_at_the_limit_as_before(self):  # a program that runs a check and goes on
        self.env["FACCI_LEASE_AT_LIMIT"] = "cancel"
        code = self.submit()
        job = self.job()
        self.assertEqual((code, job["state"], "waiter" in job["meta"]), (heavy_slots.MAX_WAIT_EXIT, "cancelled", False))
        self.assertTrue(any(re.search(r"job \d+ cancelled after \d+ s queued \(.*\): rerun the same command", t) for t in self.lines), self.lines)

    def test_a_run_whose_caller_never_re_attaches_is_marked_unattended_and_an_attended_one_is_not(self):
        self.env["FACCI_LEASE_AT_LIMIT"] = "cancel"
        self.submit()
        self.assertIs(self.job()["meta"].get("unattended"), True)
        del self.env["FACCI_LEASE_AT_LIMIT"]
        self.submit()
        self.assertNotIn("unattended", self.job()["meta"])

    def test_a_run_with_FACCI_SERVICE_RUN_is_marked_service_and_one_without_is_not(self):
        self.env["FACCI_SERVICE_RUN"] = "1"
        self.submit()
        self.assertIs(self.job()["meta"].get("service"), True)
        del self.env["FACCI_SERVICE_RUN"]
        self.submit()
        self.assertNotIn("service", self.job()["meta"])

    def test_attach_refuses_an_unmarked_build_and_leaves_it_alone_on_a_signal(self):  # a worker's build
        number = self.store.submit(["true"], priority="child", meta={"kind": "worker"})
        self.clock.hook = lambda: os.kill(os.getpid(), signal.SIGTERM)
        self.assertEqual(self.runner().attach(self.store, number), 2)
        self.assertEqual(self.store.job(number)["state"], "queued")

    def test_the_stale_cancel_touches_a_queued_job_only(self):
        _, job = self.leave(command=("/bin/sh", "-c", "exec sleep 600"))
        self.release()
        self.clock.hook = None
        for _ in range(100):
            self.executor.pass_once()
            if self.store.job(job["id"])["state"] == "running":
                break
            time.sleep(0.05)
        self.assertEqual(self.store.cancel(job_id=job["id"], queued_only=True), {"queued": 0, "running": 0})
        self.assertEqual(self.store.job(job["id"])["cancel_requested"], 0)

    def test_a_note_dated_ahead_is_no_reading_and_the_queueing_time_stands(self):  # a clock stepped back
        _, job = self.leave()
        self.clock.now += 5000
        self.store.note_waiter(job["id"], 0)  # written by a clock that then stepped back
        self.clock.now -= 5000
        self.clock.now = job["queued_at"] + jx.WAITER_STALE_SECONDS + 1
        self.executor.pass_once()
        self.assertEqual(self.store.job(job["id"])["state"], "cancelled")

    def test_one_job_whose_check_fails_is_a_warning_and_the_pass_goes_on(self):
        _, job = self.leave()
        with mock.patch.object(self.store, "waiter", side_effect=jx.StoreError("boom")), \
                mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertEqual(self.executor.drop_abandoned([dict(job)]), set())
        self.assertIn("job %d's waiter was not checked (StoreError: boom)" % job["id"], err.getvalue())

    def test_a_worker_build_is_unchanged_it_marks_no_waiter_and_waits_without_a_limit(self):
        self.clock.hook = lambda: self.release() if self.clock() - 1_000_000.0 > 5000 else None
        code = self.runner(poll=5001).run(["true"], "worker")
        self.assertEqual(code, 0)
        job = self.job()
        self.assertNotIn("waiter", job["meta"])
        self.assertGreater(self.clock() - 1_000_000.0, 5000, "a worker's wait had no limit")

    def test_a_worker_build_with_an_explicit_max_wait_leaves_it_queued_like_a_session(self):
        code = self.runner().run(["true"], "worker", max_wait=3)
        self.assertEqual((code, self.job()["state"], self.job()["meta"].get("waiter")), (heavy_slots.MAX_WAIT_EXIT, "queued", True))


class ShortestCallTest(unittest.TestCase):
    def test_a_type_and_a_command_are_enough(self):
        with mock.patch.object(heavy_slots.BuildRun, "run", return_value=0) as run:
            self.assertEqual(heavy_slots.main(["run", "--type", "python-tests", "--", "true"]), 0)
        self.assertEqual((run.call_args.args, run.call_args.kwargs["type_name"]), ((["true"], "interactive", 1), "python-tests"))


class ToolLimitTest(unittest.TestCase):
    """A job's declared cores reach its tool as the tool's own limit."""

    def test_the_job_type_is_the_tool(self):  # the Now tab compares a job's time with its type's usual time
        for cmd, kind in ((["./gradlew", "test"], "gradlew"),
                          (["/jdk/bin/java", "-cp", "gradle/wrapper/gradle-wrapper.jar", "org.gradle.wrapper.GradleWrapperMain"], "gradlew"),
                          (["/usr/bin/xcodebuild", "test"], "xcodebuild"),
                          (["/usr/bin/python3", "/x/scripts/run_helper_tests.py", "--module", "test_x"], "helper-tests"),
                          (["/bin/bash", "scripts/test-facci.sh", "a", "b"], "helper-tests"),
                          (["git", "repack", "-a", "-d"], "git")):
            with self.subTest(cmd=cmd):
                self.assertEqual(heavy_slots.job_type(cmd), kind)

    def test_in_place_inside_a_job_the_jobs_cores_are_the_limit_and_outside_one_nothing_changes(self):
        inside = {"FACCI_JOB_ID": "7", "FACCI_JOB_CORES": "2.5"}
        self.assertEqual(heavy_slots.job_limit(["./gradlew", "test"], inside),
                         (["./gradlew", "test", "--max-workers=2"], dict(inside, FACCI_JOBS="2")))
        for env in ({}, {"FACCI_JOB_CORES": "4"}, {"FACCI_JOB_ID": "7"}, {"FACCI_JOB_ID": "7", "FACCI_JOB_CORES": "x"},
                    {"GITHUB_ACTIONS": "true", "HEAVY_LEASE_HELD": "1"}):
            with self.subTest(env=env):
                self.assertEqual(heavy_slots.job_limit(["./gradlew", "test"], env), (["./gradlew", "test"], env))

    def limit(self, cmd, cores=4, env=None):
        return heavy_slots.tool_limit(cmd, env or {}, cores)

    def test_gradle_gets_max_workers(self):
        for cmd in (["./gradlew", "assembleDebug"], ["/opt/gradle/bin/gradle", "test"],
                    ["/jdk/bin/java", "-Xmx64m", "-jar", "/r/gradle/wrapper/gradle-wrapper.jar", "test"],
                    ["java", "-cp", "x.jar", "org.gradle.wrapper.GradleWrapperMain", "lint"]):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.limit(cmd)[0], cmd + ["--max-workers=4"])

    def test_xcodebuild_gets_jobs(self):
        self.assertEqual(self.limit(["xcodebuild", "build"], cores=6)[0], ["xcodebuild", "build", "-jobs", "6"])

    def test_a_limit_the_caller_set_is_kept(self):
        for cmd in (["./gradlew", "--max-workers=2", "test"], ["./gradlew", "-Dorg.gradle.workers.max=2"],
                    ["xcodebuild", "-jobs", "2"]):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.limit(cmd)[0], cmd)
        self.assertEqual(self.limit(["make"], env={"FACCI_JOBS": "1"})[1]["FACCI_JOBS"], "1")

    def test_a_test_runner_gets_facci_jobs_and_another_tool_is_unchanged(self):
        cmd, env = self.limit(["python3", "scripts/run_helper_tests.py"], cores=2.5)
        self.assertEqual((cmd, env), (["python3", "scripts/run_helper_tests.py"], {"FACCI_JOBS": "2"}))


class AgentPoolAdapterTest(unittest.TestCase):
    """The name an older test script imports: its spawn runs `heavy_slots.py run` for the command."""

    def test_spawn_runs_the_run_command_without_the_held_marker(self):
        calls = []
        pool = heavy_slots.AgentPool(environ={"HEAVY_LEASE_HELD": "", "PATH": "/bin"},
                                     spawn=lambda cmd, env, fds: calls.append((cmd, env, fds)) or 7)
        self.assertEqual(pool.run(["xcodebuild", "test"], kind="interactive", units=1), 7)
        cmd, env, fds = calls[0]
        self.assertEqual(cmd[1:], [str(SCRIPT), "run", "--kind", "interactive", "--units", "1", "--", "xcodebuild", "test"])
        self.assertEqual((env, fds), ({"PATH": "/bin"}, ()))


UDID_A = "194E7DCF-0000-4000-8000-00000000000A"
UDID_B = "194E7DCF-0000-4000-8000-00000000000B"
UDID_C = "194E7DCF-0000-4000-8000-00000000000C"


class BootTokenTest(unittest.TestCase):
    """One simulator up at a time host-wide. A layout step takes the token before its boot and keeps it
    while its simulator is up; a test suite holds it while its simulator is up. The token lives in
    sim-token.json under sim-token.lock, never in state.json."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = self.dir / "heavy-slots.log"
        self.now = [1000.0]
        self.dead = set()

    def tick(self, seconds):
        self.now[0] += seconds

    def token(self, **kw):
        kw.setdefault("alive", lambda pid: pid is not None and pid not in self.dead)
        kw.setdefault("clock", lambda: self.now[0])
        kw.setdefault("sleep", self.tick)
        return heavy_slots.BootToken(state_dir=self.dir, log_path=self.log, **kw)

    def text(self):
        return self.log.read_text() if self.log.exists() else ""

    def holder(self):
        return self.token().status()["holder"]

    def test_a_take_with_no_holder_is_granted_at_once_and_kept_in_its_own_file(self):
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        holder = self.holder()
        self.assertEqual((holder["job"], holder["udid"], holder["kind"], holder["stale"]),
                         ("job-2", UDID_A, "layout", False))
        self.assertTrue((self.dir / "sim-token.json").exists())
        self.assertTrue((self.dir / "sim-token.lock").exists())
        self.assertFalse((self.dir / "state.json").exists())  # old code never sees it
        self.assertIn("boot token granted after 0 s: layout %s on job-2" % UDID_A, self.text())

    def test_one_grant_covers_up_to_two_simulators_and_a_waiter_still_waits_for_both(self):
        self.assertTrue(self.token().acquire("job-1", "ci-ios-1,ci-ios-2", "device", 15000, owner_pid=501, simulators=2))
        holder = self.holder()
        self.assertEqual((holder["simulators"], holder["udid"]), (2, "ci-ios-1,ci-ios-2"))
        self.assertFalse(self.token().acquire("job-2", UDID_A, "layout", 3600, max_wait=10))
        self.token().release("job-1")
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.assertEqual(self.holder()["simulators"], 1)  # a take without the argument holds one

    def test_a_take_of_more_than_two_simulators_is_refused(self):
        for count in (0, 3, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.token().acquire("job-1", "ci-ios-1", "device", 15000, owner_pid=501, simulators=count)
        self.assertIsNone(self.holder())

    def test_a_second_take_waits_while_the_first_holds_and_is_granted_after_its_release(self):
        self.assertTrue(self.token().acquire("job-1", "ci-ios-1", "device", 15000, owner_pid=501))
        released = []

        def tick(seconds):
            self.now[0] += seconds
            if self.now[0] >= 1030 and not released:
                released.append(self.token().release("job-1"))
        self.assertTrue(self.token(sleep=tick).acquire("job-2", UDID_A, "layout", 3600))
        self.assertEqual(len(released[0]), 1)
        self.assertEqual(self.holder()["job"], "job-2")
        text = self.text()
        self.assertIn("boot token waiting: layout %s on job-2, held by device ci-ios-1 on job-1" % UDID_A, text)
        self.assertIn("boot token released after 30 s: device ci-ios-1 on job-1", text)
        self.assertIn("boot token granted after 30 s: layout %s on job-2" % UDID_A, text)

    def test_waiters_are_served_first_come_first_served(self):
        self.assertTrue(self.token().acquire("job-1", "ci-ios-1", "device", 15000, owner_pid=501))
        state = json.loads((self.dir / "sim-token.json").read_text())
        state["waiters"] = [{"job": "job-3", "udid": UDID_B, "kind": "layout", "pid": 777, "since": 990.0}]
        (self.dir / "sim-token.json").write_text(json.dumps(state))
        self.token().release("job-1")
        with self.assertRaises(StillWaiting):  # the earlier waiter goes first
            self.token(sleep=still_waiting).acquire("job-2", UDID_A, "layout", 3600)
        self.assertIsNone(self.holder())
        self.assertEqual([w["job"] for w in self.token().status()["waiters"]], ["job-3"])  # a signal left the queue

    def test_a_holder_past_its_hold_limit_is_released_as_stale(self):
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.now[0] += 3599
        with self.assertRaises(StillWaiting):
            self.token(sleep=still_waiting).acquire("job-3", UDID_B, "layout", 3600)
        self.now[0] += 2
        self.assertTrue(self.token().acquire("job-3", UDID_B, "layout", 3600))
        self.assertIn("stale boot token released: layout %s on job-2 (held past its 3600 s limit)" % UDID_A,
                      self.text())

    def test_a_device_suite_holder_ends_with_its_process(self):
        self.assertTrue(self.token().acquire("local-501", "ci-ios-1", "device", 15000, owner_pid=501))
        self.dead.add(501)
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.assertIn("stale boot token released: device ci-ios-1 on local-501 (process gone)", self.text())

    def test_a_dead_waiter_is_removed(self):
        state = {"holder": None, "waiters": [{"job": "job-3", "udid": UDID_B, "kind": "layout", "pid": 777,
                                              "since": 990.0}]}
        self.dir.mkdir(exist_ok=True)
        (self.dir / "sim-token.json").write_text(json.dumps(state))
        self.dead.add(777)
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.assertIn("stale boot token waiter removed: layout %s on job-3" % UDID_B, self.text())

    def test_the_same_job_taking_again_keeps_its_token(self):
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.now[0] += 50
        self.assertTrue(self.token(sleep=still_waiting).acquire("job-2", UDID_A, "layout", 3600))
        self.assertEqual(self.holder()["acquired_at"], 1050.0)

    def test_a_wait_past_max_wait_or_a_stop_leaves_without_the_token(self):
        self.assertTrue(self.token().acquire("job-1", "ci-ios-1", "device", 15000, owner_pid=501))
        self.assertFalse(self.token().acquire("job-2", UDID_A, "layout", 3600, max_wait=12))
        self.assertIn("boot token left after", self.text())
        stops = iter([False, True])
        self.assertFalse(self.token().acquire("job-3", UDID_B, "layout", 3600, stop=lambda: next(stops)))
        self.assertEqual(self.token().status()["waiters"], [])
        self.assertEqual(self.holder()["job"], "job-1")

    def test_a_caller_with_no_job_is_named_by_the_dash_and_never_keeps_another_dash_holders_token(self):
        self.assertTrue(self.token().acquire(heavy_slots.NO_JOB, UDID_A, "layout", 3600))
        with self.assertRaises(StillWaiting):
            self.token(sleep=still_waiting).acquire(heavy_slots.NO_JOB, UDID_B, "layout", 3600)

    def test_release_of_a_job_without_the_token_is_a_no_op(self):
        self.assertEqual(self.token().release("job-3"), [])
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        self.assertEqual(self.token().release("job-3"), [])
        self.assertEqual(self.holder()["job"], "job-2")

    def test_status_carries_the_token_until_its_release(self):
        self.assertTrue(self.token().acquire("job-2", UDID_A, "layout", 3600))
        view = heavy_slots.status(state_dir=self.dir)
        self.assertEqual(view["boot_token"]["holder"]["job"], "job-2")
        self.assertIn("boot token: held by layout %s on job-2" % UDID_A, heavy_slots.format_status(view))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(heavy_slots.main(["--state-dir", str(self.dir), "status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["boot_token"]["holder"]["job"], "job-2")
        self.assertEqual(self.token().release("job-2")[0]["job"], "job-2")
        self.assertIsNone(self.holder())

    def test_the_old_class_name_is_the_same_class_and_the_lock_file_is_unchanged(self):
        """An older device provider finds the class by `SimToken`; the lock and
        state files keep their names so two versions share one token."""
        self.assertIs(heavy_slots.SimToken, heavy_slots.BootToken)
        token = heavy_slots.BootToken(state_dir=self.dir)
        self.assertEqual((token.lock_path, token.path), (self.dir / "sim-token.lock", self.dir / "sim-token.json"))


if __name__ == "__main__":
    unittest.main()
