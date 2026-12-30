#!/usr/bin/env python3
"""Agent builds as jobs, and the host-wide boot token (stdlib only).

Agent builds run as jobs: `run --kind interactive|worker|maintenance
--units N [--max-wait S] -- <cmd>` submits <cmd> to the job store (job_executor.py beside this file; FACCI_JOB_STORE, else
`paths.data_folder()`), streams its log and exits with its exit. The executor admits it on the host budget. A job started
inside a job (FACCI_JOB_ID) is its child; a nested `run` inside a build (HEAVY_LEASE_HELD) or a CI job (GITHUB_ACTIONS)
runs the command at once. The job's declared cores reach its tool as the tool's own limit (tool_limit). A signal to a
waiting `run` cancels its job. An interactive build still queued at its wait limit (100 s, or `--max-wait S`) stays queued and
`run` exits 75 with the line that names the command re-attaching to it: `attach JOB [--max-wait S]` waits for it again, streams
its log from where the last waiter stopped and exits with the job's exit. A queued job no waiter has refreshed
for job_executor.WAITER_STALE_SECONDS is cancelled by the executor.

The boot token: one holder at a time host-wide (up to two devices per grant), in heavy-slots/sim-token.json
under its own sim-token.lock. A test suite may hold it while its simulators are up; a job's
device grant holds it only while they boot. See BootToken below. `status` reads it.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional
if str(Path(__file__).resolve().parent) not in sys.path:  # a test loads this file by path: job_env.py sits beside it
    sys.path.append(str(Path(__file__).resolve().parent))
import job_options  # noqa: E402
import messages  # noqa: E402
import paths  # noqa: E402
from hooks import asked  # noqa: E402
from job_env import (
    FACCI_JOBS, FACCI_JOB_CORES, FACCI_JOB_ID, FACCI_JOB_STORE, FACCI_JOB_TICKET, FACCI_LEASE_AT_LIMIT, FACCI_SERVICE_RUN, secret_env,
)  # noqa: E402

POLL_SECONDS = 5
REPORT_SECONDS = 60
RUNNER_BASE = paths.executor_folder()
STATE_DIR = RUNNER_BASE / "heavy-slots"
LOG_PATH = RUNNER_BASE / "logs" / "heavy-slots.log"
# Agent builds as jobs: `run` submits one job per build to the job store (job_executor.py beside this file).
HERE = Path(__file__).resolve().parent
BUILD_KINDS = ("worker", "interactive", "maintenance")
KIND_PRIORITY = {"worker": "child", "interactive": "checks", "maintenance": "maintenance"}  # `worker`: the build of a job already started
BUILD_CORES = 4  # declared cores per unit: a capped Gradle home runs 4 workers
BUILD_MEM_GB = 6  # declared memory per unit: a 3 GB Gradle heap, its Kotlin daemon and test forks
GRADLE_MAINS = ("org.gradle.wrapper.GradleWrapperMain", "org.gradle.launcher.GradleMain")
JOB_POLL_SECONDS = 0.5
CANCEL_SETTLE_SECONDS = 30  # a cancelled job's supervisor ends its group within its 10 s grace and a poll
INTERACTIVE_MAX_WAIT_SECONDS = 100  # inside the 120 s a coding agent gives a command; the other kinds have none
MAX_WAIT_EXIT = 75  # EX_TEMPFAIL: the wait ran out with the job still queued; it keeps its place
WAITER_NOTE_SECONDS = 10  # a waiting `run` or `attach` refreshes its note on the job this often (job_executor WAITER_STALE_SECONDS)
TAIL_LINES = 40  # what `attach` shows of the log of a job that already ended


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def status(state_dir=STATE_DIR, clock=time.time):
    """Read-only view of the boot token: {"boot_token"}; a token that cannot be read is {"error": ...}."""
    try:
        boot_token = BootToken(state_dir=state_dir, clock=clock).status()
    except (OSError, ValueError, TypeError) as exc:
        boot_token = {"error": str(exc)}
    return {"boot_token": boot_token}


def child_code(code):
    return 128 - code if code < 0 else code


@contextlib.contextmanager
def signals_waited_out():
    """Keep `run` alive through SIGINT, SIGTERM and SIGHUP while a build it runs in place runs.

    A signal to the group reaches the build too, so `run` forwards nothing and waits for the build. Exec resets
    caught signals, so the build gets the default dispositions."""
    previous = {s: signal.signal(s, lambda *_: None) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


def spawn_child(cmd, env, pass_fds):
    """Run the build as a plain child in the caller's process group and return its exit code; 127 when it cannot
    start."""
    with signals_waited_out():
        try:
            proc = subprocess.Popen(cmd, env=env, pass_fds=pass_fds)
        except OSError as exc:
            print("heavy_slots: cannot start %s: %s" % (cmd[0], exc), file=sys.stderr, flush=True)
            return 127
        return child_code(proc.wait())


# --- agent builds run as jobs (docs/spec.md, Job record; Messages) -----------------------------------

_executor = []


def executor_module():
    """job_executor.py from beside this file, loaded once; raises when it cannot be loaded."""
    if not _executor:
        module = sys.modules.get("job_executor")
        if module is None:
            spec = importlib.util.spec_from_file_location("job_executor", HERE / "job_executor.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules["job_executor"] = module  # its dataclasses look their module up while it loads
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop("job_executor", None)
                raise
        _executor.append(module)
    return _executor[0]


def store_dir(environ):
    """The job store `run` submits to: FACCI_JOB_STORE, else job_executor's default, under the caller's home."""
    return Path(environ.get(FACCI_JOB_STORE) or paths.data_folder(environ.get("HOME")))


def is_gradle(cmd):
    """A Gradle start: a wrapper or `gradle` by name, or the `java` that a wrapper runs (the wrapper's own java)."""
    return Path(cmd[0]).name in ("gradlew", "gradle") or any(
        part.endswith("/gradle-wrapper.jar") or part in GRADLE_MAINS for part in cmd[1:])


def tool_limit(cmd, env, cores):
    """(command, environment) with the job's declared `cores` as the tool's own limit: Gradle's
    `--max-workers`, xcodebuild's `-jobs`, and FACCI_JOBS for a test runner. A limit the caller
    already set is kept."""
    limit, cmd, env = str(max(1, int(cores))), list(cmd), dict(env)
    if is_gradle(cmd) and not any(p.startswith(("--max-workers", "-Dorg.gradle.workers.max")) for p in cmd[1:]):
        cmd.append("--max-workers=" + limit)
    elif Path(cmd[0]).name == "xcodebuild" and "-jobs" not in cmd[1:]:
        cmd += ["-jobs", limit]
    env.setdefault(FACCI_JOBS, limit)
    return cmd, env


def job_type(cmd):
    """The job's type, its tool, which the page compares a job's time with: `gradlew` for any Gradle start,
    `xcodebuild`, `helper-tests` for a runner of small tests, else the command's name."""
    if is_gradle(cmd):
        return "gradlew"
    if any(Path(part).name in ("run_helper_tests.py", "test-facci.sh") for part in cmd[:3]):
        return "helper-tests"
    return Path(cmd[0]).name


DIRTY_PATHS_MAX = 200  # more changed paths than this and the list is left out: a run that cannot say what it ran is no evidence


def build_state(cwd=None, run=subprocess.run):
    """{"branch", "head", "dirty"} of the checkout a build runs in, read once at submit: `dirty` lists the
    paths that differ from `head`, tracked or untracked, so a later reader can tell whether the code under test had its
    change when the build ran. Keys git cannot give are left out; {} outside a repository. The status read takes no
    optional lock: the cwd is often a checkout an agent works in, and a plain `git status` killed by the
    timeout mid-refresh left its index.lock behind, which stopped the agent's next `git add`."""
    state: dict = {}
    for key, args in (("branch", ["rev-parse", "--abbrev-ref", "HEAD"]), ("head", ["rev-parse", "HEAD"]),
                      ("dirty", ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all"])):
        try:
            done = run(["git", *args], cwd=cwd or None, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return state
        if done.returncode != 0:
            continue
        if key != "dirty":
            text = (done.stdout or "").strip()
            state.update({key: text} if text and text != "HEAD" else {})
            continue
        entries = [part for part in (done.stdout or "").split("\0") if part]
        paths, skip = [], False
        for part in entries:
            if skip:  # the old name of a rename follows its entry
                skip = False
                paths.append(part)
                continue
            paths.append(part[3:])
            skip = "R" in part[:2] or "C" in part[:2]  # either column: staged or not
        if len(paths) <= DIRTY_PATHS_MAX:
            state["dirty"] = paths
    return state




def job_limit(cmd, env):
    """(command, environment) for a build that runs in place inside a job (FACCI_JOB_ID): the job's declared cores
    (FACCI_JOB_CORES) are the tool's limit, as tool_limit sets them. Outside a job both are returned unchanged."""
    try:
        cores = float(env.get(FACCI_JOB_CORES) or "")
    except ValueError:
        cores = 0
    if not (env.get(FACCI_JOB_ID) and cores > 0):
        return list(cmd), dict(env)
    return tool_limit(cmd, env, cores)


def build_figures(units: int, cores: Optional[float], mem_gb: Optional[float]) -> tuple:
    """(cores, GB) a build declares: the ones given, else `units` times BUILD_CORES and BUILD_MEM_GB."""
    return (units * BUILD_CORES if cores is None else cores), (units * BUILD_MEM_GB if mem_gb is None else mem_gb)


class Interrupted(Exception):
    """A signal reached `run` while its job was queued or running; `code` is the exit `run` returns."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@contextlib.contextmanager
def signals_cancel():
    """SIGINT, SIGTERM and SIGHUP raise Interrupted (130, 143, 129) while `run` waits for its job, so a killed caller
    (a worker's timeout, a Ctrl-C) cancels the job it submitted. Off the main thread nothing is installed."""
    fired = []

    def handler(number, _frame):
        if not fired:  # a second signal while the job is cancelled is ignored: the cancel finishes
            fired.append(number)
            raise Interrupted(128 + number)
    try:
        previous = {s: signal.signal(s, handler) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    except ValueError:  # not the main thread
        previous = {}
    try:
        yield
    finally:
        for s, old in previous.items():
            signal.signal(s, old)


class BuildRun:
    """One agent build as a job: `run` submits it to the job store, streams its log and returns its exit."""

    def __init__(self, environ=None, out=None, err=None, clock=time.time, sleep=time.sleep, poll=JOB_POLL_SECONDS,
                 spawn=spawn_child, executor=None):
        self.environ = os.environ if environ is None else environ
        self.out = out or getattr(sys.stdout, "buffer", sys.stdout)
        self.err = err or (lambda text: print("heavy_slots: " + text, file=sys.stderr, flush=True))
        self.tell = err or (lambda text: print("executor: " + text, file=sys.stderr, flush=True))
        self.clock, self.sleep, self.poll, self.spawn = clock, sleep, poll, spawn
        self.executor = executor

    def report(self, copied: Optional[str], call: Any, *args: Any) -> None:
        """Print the lines a `messages` call answers, else the copied line, when there is one."""
        lines = asked(self.err, [], call, *args)
        for line in lines:
            self.tell(line)
        if copied and not lines:
            self.err(copied)

    def in_place(self, cmd: list, env: dict, reason: Optional[str] = None) -> int:
        """The build runs here, as before the job queue, with the enclosing job's cores as its limit when there is one;
        `reason` is its one warning line."""
        if reason:
            self.err("warning: %s; the build runs outside a job" % reason)
        cmd, env = job_limit(cmd, env)
        return self.spawn(cmd, {**env, "HEAVY_LEASE_HELD": "1"}, ())

    def run(self, cmd, kind, units=1, max_wait=None, cores=None, mem_gb=None, priority=None, type_name=None, **submit):
        """Submit `cmd` as a job and wait for it; returns its exit code. `max_wait` None takes the kind's default (100 s
        interactive, none for the other kinds) and 0 means none: a job still queued then stays queued and `run` exits 75 with the
        command that re-attaches to it (`attach`); the executor cancels it when no waiter comes back.
        The command runs at once, here, in three cases. HEAVY_LEASE_HELD marks a job that already holds this build's
        admission: the child job a `run` submitted sets it, and so does a submitter whose job's own command is the
        build (a job that declared the build's cores and memory). GITHUB_ACTIONS marks a CI job, whose own heavy
        units count the build. And a job that is itself a child runs it in place, since nesting stops at two levels.
        Inside a job the declared cores (FACCI_JOB_CORES) become the tool's limit. `submit` passes Store.submit's
        other keywords through (resources, cancel_key, after, meta); a `meta` adds to run's own. `type_name` names the
        job's type where the command would name another."""
        if kind not in BUILD_KINDS:
            raise ValueError("kind must be one of %s" % ", ".join(BUILD_KINDS))
        if units < 1:
            raise ValueError("units must be at least 1")
        env = dict(self.environ)
        cores, mem_gb = build_figures(units, cores, mem_gb)
        if env.get("HEAVY_LEASE_HELD") or env.get("GITHUB_ACTIONS"):
            # an enclosing job, or the CI job's own units, already counts this build
            return self.spawn(*job_limit(cmd, env), ())
        held = [name for name in secret_env() if env.get(name)]
        if held:  # a job's environment is stored until it ends, so these builds do not become jobs
            return self.in_place(cmd, env, "the environment holds %s (names only), which the job store would keep, so no "
                                 "secret is stored: the build ran outside the job queue" % ", ".join(held))
        if (env.get("HEAVY_LEASE") or "").strip():
            self.err("HEAVY_LEASE=%s is ignored: the build runs as a job"
                     % env["HEAVY_LEASE"].strip())
        try:
            jobs = self.executor or executor_module()
            store = jobs.Store(store_dir(env), clock=self.clock)
            parent = int(env[FACCI_JOB_ID]) if env.get(FACCI_JOB_ID, "").isdigit() else None
            if parent is not None:
                outer = store.job(parent)
                if outer is None:  # an old id, or another store's: the build is a root job of this one
                    self.err("warning: FACCI_JOB_ID=%d names no job in %s; the build is a root job" % (parent, store.dir))
                    parent = None
                elif outer["parent"] is not None:
                    return self.in_place(cmd, env)  # the enclosing job is a child: nesting stops at two levels
        except Exception as exc:  # noqa: BLE001 - failure policy: the build still runs, with one warning
            return self.in_place(cmd, env, "the job store is unusable (%s: %s)" % (type(exc).__name__, exc))
        command, job_env = tool_limit(cmd, jobs.session_env(env), cores)
        job_env["HEAVY_LEASE_HELD"] = "1"  # a nested `run` inside this build runs in place, inside this job
        meta = dict(submit.pop("meta", None) or {}, kind=kind, tool=Path(cmd[0]).name, type=type_name or job_type(cmd))
        for name, value in build_state(submit.get("cwd")).items():  # what the build ran against
            meta.setdefault(name, value)
        self.note_ticket(jobs, env, submit)
        submitter = "job %d" % parent if parent is not None else "session"
        if max_wait is None:
            max_wait = INTERACTIVE_MAX_WAIT_SECONDS if kind == "interactive" else 0
        at_limit_cancel = (env.get(FACCI_LEASE_AT_LIMIT) or "").strip() == "cancel"  # a caller with no one to attach
        if at_limit_cancel:
            meta["unattended"] = True  # no session waits on it: place() puts it ahead of the sessions' runs
        if (env.get(FACCI_SERVICE_RUN) or "").strip() == "1":
            meta["service"] = True  # the caller's word that it goes ahead of the sessions' runs (place)
        if max_wait and not at_limit_cancel:
            meta["waiter"] = True  # the job may outlive this waiter: the executor cancels it when none is attached
        number = None
        with signals_cancel():
            try:
                try:
                    number = store.submit(command, priority=priority or KIND_PRIORITY[kind], cores=cores, mem_gb=mem_gb,
                                          parent=parent, submitter=submitter, env=job_env, meta=meta, **submit)
                except ValueError as exc:  # a request the store refuses (a class, a resource): the caller's to fix
                    self.err("error: %s" % exc)
                    return 2
                except Exception as exc:  # noqa: BLE001 - failure policy, as above
                    return self.in_place(cmd, env, "the job could not be submitted (%s: %s)" % (type(exc).__name__, exc))
                job = store.job(number)
                self.report("job %d queued (%s, %g cores, %g GB); `job_executor.py show %d` has its record" % (
                    number, job["priority"], job["cores"], job["mem_gb"], number), messages.queued, store, job)
                if not jobs.executor_running(store):
                    self.err("warning: no executor runs on %s; the job starts when one does" % store.dir)
                return self.wait(store, number, max_wait, cancel_at_limit=at_limit_cancel)
            except Interrupted as stop:
                if number is not None:
                    self.cancel(store, number)
                return stop.code

    def note_ticket(self, jobs: Any, env: dict, submit: dict) -> None:
        """FACCI_JOB_TICKET (owner/repo#N) becomes the job's `ticket` column unless the caller named one; a bad value is a warning."""
        ticket = (env.get(FACCI_JOB_TICKET) or "").strip() or None
        if ticket is not None and "ticket" not in submit:
            try:
                submit["ticket"] = jobs.check_ticket(ticket)
            except ValueError as exc:  # a job with no ticket still runs
                self.err("warning: FACCI_JOB_TICKET is ignored: %s" % exc)

    def attach(self, store, number, max_wait=None):
        """Wait again for a job `run` left queued: stream its log from where the last waiter stopped and
        return its exit. The limit is `run`'s (100 s, 0 for none) and holds while the job is queued; a job already ended
        returns its exit at once with the tail of its log. A signal cancels the job, as for `run`. Any build job can be
        attached (`job_executor.py show` already shows any job); a job that is no build is refused, exit 2."""
        job = store.job(number)
        if job is None:
            self.err("error: the store %s holds no job %d" % (store.dir, number))
            return 2
        meta = job.get("meta") or {}
        kind = meta.get("kind")
        if kind not in BUILD_KINDS or not meta.get("waiter"):
            self.err("error: job %d is no build a `run` with a wait limit left for a waiter; `job_executor.py show %d` has its "
                     "record" % (number, number))
            return 2
        if job["state"] in ("succeeded", "failed", "cancelled", "lost"):
            return self.ended(store, job)
        if max_wait is None:
            max_wait = INTERACTIVE_MAX_WAIT_SECONDS
        with signals_cancel():
            try:
                self.err("attached to job %d (%s)" % (number, job["state"]))
                if job["state"] == "queued" and not self.executor_up(store):
                    self.err("warning: no executor runs on %s; the job starts when one does" % store.dir)
                return self.wait(store, number, max_wait, offset=store.waiter(number).get("offset", 0), note=True)
            except Interrupted as stop:
                self.cancel(store, number)
                return stop.code

    def ended(self, store: Any, job: dict) -> int:
        """A job that already ended: the tail of its log, one line saying how it ended (and why, for a cancel) and where its
        log is, and its exit code."""
        with contextlib.suppress(OSError):
            data = (self.executor or executor_module()).job_log_bytes(job["log"])  # plain or packed, byte-exact
            self.out.write(b"".join(data.splitlines(keepends=True)[-TAIL_LINES:]))
            self.out.flush()
        code = job["exit_code"] if job["exit_code"] is not None else 1
        why = ""
        if job["state"] in ("cancelled", "lost"):
            details = [e["detail"] for e in store.events(job["id"]) if e["kind"] == "cancelled" and e["detail"]]
            why = " (%s)" % details[-1] if details else ""
        self.report("job %d ended %s%s; exit %d; log: %s" % (job["id"], job["state"], why, code, job["log"]), messages.ended, store, job)
        return code

    def cancel(self, store, number):
        """Cancel the job and wait, at most CANCEL_SETTLE_SECONDS, until its record says it ended, so a caller that
        killed `run` never starts work beside a build still running."""
        with contextlib.suppress(Exception):
            store.cancel(job_id=number)
            end = self.clock() + CANCEL_SETTLE_SECONDS
            while self.clock() < end:
                if store.job(number)["state"] in ("succeeded", "failed", "cancelled", "lost"):
                    self.err("job %d cancelled" % number)
                    return
                self.sleep(self.poll)
            self.err("warning: job %d is still ending after %d s" % (number, CANCEL_SETTLE_SECONDS))

    def wait(self, store, number, max_wait, offset=0, note=False, cancel_at_limit=False):
        """Stream the job's log from `offset` until it ends and return its exit; report its wait reason each REPORT_SECONDS.
        With a limit (`max_wait`) the wait keeps a note on the job each WAITER_NOTE_SECONDS that a waiter is attached, and
        at the limit, while the job is still queued, leaves it queued and returns MAX_WAIT_EXIT."""
        start = self.clock()
        started, report_at = False, start  # the first reason is told as soon as a pass gives one
        noted = None
        while True:
            job = store.job(number)
            state, now = job["state"], self.clock()
            if (max_wait or note) and state == "queued" and (noted is None or now - noted >= WAITER_NOTE_SECONDS):
                store.note_waiter(number, offset)
                noted = now
            if state != "queued" and not started and job["started_at"] is not None:  # a job cancelled in the queue never started
                started = True
                self.report("job %d started after %d s" % (number, round(now - job["queued_at"])), messages.started, store, job)
            offset = self.stream(job["log"], offset)  # after the lines that say it started, before those that say it ended
            if state in ("succeeded", "failed", "cancelled", "lost"):
                code = job["exit_code"] if job["exit_code"] is not None else 1
                self.report("job %d ended %s, not by its own exit; exit %d" % (number, state, code) if state in ("cancelled", "lost")
                            else None, messages.ended, store, job)
                return code
            if state == "queued" and max_wait and now - start >= max_wait and cancel_at_limit:
                store.cancel(job_id=number, queued_only=True)  # FACCI_LEASE_AT_LIMIT=cancel: nobody comes back for this job
                if store.job(number)["state"] == "cancelled":
                    cause = ("host busy (%s)" % (job.get("wait_reason") or "queued") if self.executor_up(store)
                             else "no executor is running on %s" % store.dir)
                    self.err("job %d cancelled after %d s queued (%s): rerun the same command" % (number, round(now - start), cause))  # job first: a cut line keeps it
                    return MAX_WAIT_EXIT
                continue  # it started as the wait ran out
            if state == "queued" and max_wait and now - start >= max_wait:
                store.note_waiter(number, offset)  # the stale time counts from here
                cause = ("host busy (%s)" % (job.get("wait_reason") or "queued") if self.executor_up(store)
                         else "no executor is running on %s" % store.dir)
                again = "python3 %s attach %d" % (Path(__file__).resolve(), number)
                self.report("job %d still queued after %d s and keeps its place (%s): run `%s` to wait for it "
                            "again (exit %d means not finished; with no waiter for %d min the job is cancelled)" % (
                                number, round(now - start), cause, again, MAX_WAIT_EXIT,
                                (self.executor or executor_module()).WAITER_STALE_SECONDS // 60),
                            messages.waiting, store, job, now - start, again)
                return MAX_WAIT_EXIT
            if state == "queued" and now >= report_at and job.get("wait_kind") != "pending":
                self.report("job %d queued %d s; waits: %s" % (number, round(now - start), job.get("wait_reason") or "-"),
                            messages.waiting, store, job, now - start, "")
                report_at = now + REPORT_SECONDS
            self.sleep(self.poll)

    def executor_up(self, store):
        with contextlib.suppress(Exception):
            return (self.executor or executor_module()).executor_running(store)
        return True  # unknown: the queue's own reason stands

    def stream(self, path: str, offset: int) -> int:
        """job_logs.stream_log into this run's output: past a compaction of the cap, a `[log capped]` line and the
        log's last 64 KiB."""
        return (self.executor or executor_module()).stream_log(path, offset, self.out)


class AgentPool:
    """The name an older test script imports (`AgentPool(environ=, spawn=).run(cmd, kind=, units=)`). There is no pool:
    `spawn` runs this file's `run` command for `cmd`, so the build is a job and the caller still reads its
    output."""

    def __init__(self, environ=None, spawn=spawn_child, **_unused):
        self.environ = os.environ if environ is None else environ
        self.spawn = spawn

    def run(self, cmd, kind, units=1, max_wait=None):
        argv = [sys.executable, str(Path(__file__).resolve()), "run", "--kind", kind, "--units", str(units)]
        if max_wait is not None:
            argv += ["--max-wait", str(max_wait)]
        env = {k: v for k, v in self.environ.items() if k != "HEAVY_LEASE_HELD"}
        return self.spawn(argv + ["--"] + list(cmd), env, ())


BOOT_TOKEN_MAX_DEVICES = 2  # one grant covers the two devices of one test suite


def append_log(log_path, clock, message):
    if log_path is None:
        return
    line = "%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(clock())), message)
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


NO_JOB = "-"  # the holder name of a caller with no job: never the same holder as another caller


def describe_token(entry):
    return "%s %s on %s" % (entry.get("kind"), entry.get("udid"), entry.get("job"))


class BootToken:
    """The host-wide boot token: one holder at a time. A test suite may hold it
    while its simulators are up; a job's device grant holds it only while they boot. One grant
    covers up to BOOT_TOKEN_MAX_DEVICES (two) devices of its holder (a suite may deal its cases over two
    simulators); a waiter still waits for the whole grant.

    It lives in sim-token.json under its own flock, sim-token.lock, never in state.json. Waiters are served first come, first served. Stale holders are released by the next take:
    a holder whose owning process is gone (a test suite) or that is past the hold limit
    its caller passed. A holder is named by its job (`job-<id>`, the name
    the executor's device grant passes). A waiter is stale once its process is gone."""

    def __init__(self, state_dir=STATE_DIR, alive=pid_alive, clock=time.time, sleep=time.sleep,
                 log_path=None, echo=None, poll=POLL_SECONDS):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "sim-token.json"
        self.lock_path = self.state_dir / "sim-token.lock"
        self.alive, self.clock, self.sleep, self.poll = alive, clock, sleep, poll
        self.log_path, self.echo = log_path, echo or (lambda text: None)

    def log(self, message):
        self.echo(message)
        append_log(self.log_path, self.clock, message)

    def read(self):
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        holder = data.get("holder") if isinstance(data.get("holder"), dict) else None
        return {"holder": holder, "waiters": [w for w in data.get("waiters") or [] if isinstance(w, dict)]}

    @contextlib.contextmanager
    def locked(self):
        """Yield the state under sim-token.lock; it is written back when the block ends without an error."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                state = self.read()
                yield state
                tmp = self.path.with_name("sim-token.json.%d.tmp" % os.getpid())
                tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
                os.replace(tmp, self.path)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def stale_reason(self, holder):
        """Why `holder` no longer holds the token, or None while it does."""
        if self.clock() >= float(holder.get("expires_at") or 0):
            return "held past its %d s limit" % round(float(holder.get("expires_at") or 0) - float(holder.get("acquired_at") or 0))
        if holder.get("pid") is not None and not self.alive(holder.get("pid")):
            return "process gone"
        return None

    def prune(self, state):
        holder = state["holder"]
        if holder is not None:
            why = self.stale_reason(holder)
            if why:
                self.log("stale boot token released: %s (%s)" % (describe_token(holder), why))
                state["holder"] = None
        kept = []
        for waiter in state["waiters"]:
            if self.alive(waiter.get("pid")):
                kept.append(waiter)
            else:
                self.log("stale boot token waiter removed: %s" % describe_token(waiter))
        state["waiters"] = kept

    def acquire(self, job, udid, kind, hold_seconds, owner_pid=None, stop=None, max_wait=None, simulators=1):
        """Wait for the token; True once held, False after `max_wait` s or once `stop()` is true (the queue left).

        `owner_pid` is the process whose life bounds the hold (a test suite); without it only the hold limit bounds it.
        A take by the job that already holds the token keeps it and restarts its limit. `simulators` is how many
        simulators the grant covers, one or two (ValueError otherwise)."""
        if type(simulators) is not int or not 1 <= simulators <= BOOT_TOKEN_MAX_DEVICES:
            raise ValueError("a boot token covers 1 to %d devices, not %r" % (BOOT_TOKEN_MAX_DEVICES, simulators))
        me = {"job": job, "udid": udid, "kind": kind, "pid": os.getpid(), "since": self.clock()}
        start, report_at, logged = me["since"], me["since"], None
        try:
            while True:
                with self.locked() as state:
                    self.prune(state)
                    holder = state["holder"]
                    if holder is not None and holder.get("job") == job and job != NO_JOB:
                        holder = state["holder"] = None  # this job or process holds it already: take it afresh
                    mine = next((w for w in state["waiters"] if w.get("job") == job and w.get("pid") == me["pid"]), None)
                    if mine is None:
                        state["waiters"].append(me)
                        mine = me
                    queue = sorted(state["waiters"], key=lambda w: (float(w.get("since") or 0), w.get("job") or ""))
                    if holder is None and queue[0] is mine:
                        state["waiters"].remove(mine)
                        now = self.clock()
                        state["holder"] = {"job": job, "udid": udid, "kind": kind, "pid": owner_pid, "simulators": simulators,
                                           "since": start, "acquired_at": now,
                                           "expires_at": now + float(hold_seconds), "waited_s": round(now - start)}
                        self.log("boot token granted after %d s: %s" % (now - start, describe_token(me)))
                        return True
                    ahead = holder or queue[0]
                    why = ("held by %s" % describe_token(holder)) if holder else ("behind %s" % describe_token(ahead))
                now = self.clock()
                if logged != why:
                    self.log("boot token waiting: %s, %s" % (describe_token(me), why))
                    logged = why
                elif now >= report_at:
                    self.echo("boot token waiting %d s: %s" % (now - start, why))
                if now >= report_at:
                    report_at = now + REPORT_SECONDS
                if (max_wait and now - start >= max_wait) or (stop is not None and stop()):
                    self.log("boot token left after %d s: %s, %s" % (now - start, describe_token(me), why))
                    self.leave(job, me["pid"])
                    return False
                self.sleep(self.poll)
        except BaseException:
            self.leave(job, me["pid"])
            raise

    def leave(self, job, pid):
        try:
            with self.locked() as state:
                state["waiters"] = [w for w in state["waiters"] if not (w.get("job") == job and w.get("pid") == pid)]
        except OSError:
            pass

    def release(self, job):
        """Give back the token `job` holds and drop its waiters; returns the released holders (none or one)."""
        with self.locked() as state:
            holder = state["holder"]
            gone = [holder] if holder is not None and holder.get("job") == job else []
            if gone:
                state["holder"] = None
            state["waiters"] = [w for w in state["waiters"] if w.get("job") != job]
        for holder in gone:
            self.log("boot token released after %d s: %s" % (
                self.clock() - float(holder.get("acquired_at") or self.clock()), describe_token(holder)))
        return gone

    def status(self):
        state, now = self.read(), self.clock()
        holder = state["holder"]
        if holder is not None:
            holder = dict(holder, held_s=round(now - float(holder.get("acquired_at") or now)),
                          stale=self.stale_reason(holder) is not None)
        waiters = [dict(w, waited_s=round(now - float(w.get("since") or now)), stale=not self.alive(w.get("pid")))
                   for w in sorted(state["waiters"], key=lambda w: float(w.get("since") or 0))]
        return {"holder": holder, "waiters": waiters}


SimToken = BootToken  # the older name, which an older device provider still asks for


def format_status(view):
    lines = []
    token = view.get("boot_token") or {}
    if "error" in token:
        lines.append("boot token: unreadable (%s)" % token["error"])
    elif token.get("holder") or token.get("waiters"):
        held = token.get("holder")
        lines.append("boot token: %s, %d waiting" % (
            ("held by %s, %d s%s" % (describe_token(held), held["held_s"], " STALE" if held["stale"] else "")) if held else "free",
            len(token.get("waiters") or [])))
        for i, w in enumerate(token.get("waiters") or [], 1):
            lines.append("  wait %d %s, %d s%s" % (i, describe_token(w), w["waited_s"], " STALE (process gone)" if w["stale"] else ""))
    return "\n".join(lines) or "boot token: free"


def pair_arg(text, flag, kind):
    """NAME=VALUE (a resource's count defaults to 1) as (name, value); ValueError names the flag."""
    name, sep, value = text.partition("=")
    if kind is int and not sep:
        value = "1"
    if not name or (kind is int and not value.isdigit()) or (kind is str and not sep):
        raise ValueError("%s takes %s, not %r" % (flag, "NAME[=COUNT]" if kind is int else "KEY=VALUE", text))
    return name, kind(value)


def note_job(job, fields, environ=None):
    """`note JOB KEY=JSON...`: sets fields in the running job's meta, in the store `run` submits to. A
    helper-tests run writes its reused and run module counts to its own job this way, in a process of its own so the runner
    imports no job code. Exit 1 with one line when the store does not exist (it is never created), a value is not JSON or the
    job is not running."""
    store = store_dir(os.environ if environ is None else environ)
    try:
        values = {key: json.loads(value) for key, _, value in (field.partition("=") for field in fields)}
        if not (store / "jobs.sqlite").is_file():
            raise ValueError("no job store in %s" % store)
        if not executor_module().Store(store).note_running(job, **values):
            raise ValueError("job %d is not running in %s" % (job, store))
    except Exception as error:  # noqa: BLE001 - failure policy: one line and exit 1; the caller warns
        print("heavy_slots: note: %s" % error, file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--state-dir", default=str(STATE_DIR), help="state folder (default %(default)s)")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("status", help="the boot token")
    s.add_argument("--json", action="store_true")
    u = sub.add_parser("run", help="an agent build: submit it as a job, stream its log, exit with its exit")
    u.add_argument("--kind", choices=BUILD_KINDS, default="interactive",
                   help="interactive (the default: a session's run, class checks), worker (class child, no wait limit) or maintenance "
                        "(class maintenance, no wait limit)")
    u.add_argument("--units", type=int, default=1,
                   help="what it declares, %d cores and %d GB each, until its class is learned (default 1)" % (BUILD_CORES, BUILD_MEM_GB))
    u.add_argument("--cores", type=float, help="the job's declared cores (default %d per unit)" % BUILD_CORES)
    u.add_argument("--mem", type=float, help="the job's declared memory in GB (default %d per unit)" % BUILD_MEM_GB)
    u.add_argument("--priority", help="the job's priority class (default: the kind's)")
    u.add_argument("--resource", action="append", default=[], metavar="NAME[=COUNT]", help="a named resource it holds")
    u.add_argument("--device", action="append", default=[], metavar="KIND[=COUNT]", help="devices the executor boots for the job")
    u.add_argument("--key", help="the job's cancel key")
    job_options.add_caller_options(u)
    u.add_argument("--ticket", help="the ticket or PR the job works for, owner/repo#N (default $FACCI_JOB_TICKET)")
    u.add_argument("--meta", action="append", default=[], metavar="KEY=VALUE", help="a tag kept with the job")
    u.add_argument("--max-wait", type=float, default=None, metavar="S",
                   help="leave and exit %d when it is still queued after S seconds, the job staying queued for `attach`; default "
                        "%d for interactive, none for the other kinds; 0 means none" % (MAX_WAIT_EXIT, INTERACTIVE_MAX_WAIT_SECONDS))
    u.add_argument("cmd", nargs=argparse.REMAINDER, help="-- the build command")
    a = sub.add_parser("attach", help="wait again for a build job `run` left queued: stream its log, exit with its exit")
    a.add_argument("job", type=int, help="the job number the `run` line named")
    a.add_argument("--max-wait", type=float, default=None, metavar="S",
                   help="leave and exit %d when it is still queued after S seconds, the job staying queued; default %d, 0 means "
                        "none" % (MAX_WAIT_EXIT, INTERACTIVE_MAX_WAIT_SECONDS))
    n = sub.add_parser("note", help="set fields in a running job's meta: note JOB KEY=JSON...")
    n.add_argument("job", type=int)
    n.add_argument("field", nargs="+", metavar="KEY=JSON")
    args = p.parse_args(argv)
    if args.command == "note":
        return note_job(args.job, args.field)
    if args.command == "run":
        cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
        if not cmd:
            p.error("run needs a command after --")
        if args.units < 1:
            p.error("--units must be at least 1")
        if args.max_wait is not None and args.max_wait < 0:
            p.error("--max-wait must be 0 (no limit) or more")
        try:
            resources = dict(pair_arg(text, "--resource", int) for text in args.resource)
            meta = dict(pair_arg(text, "--meta", str) for text in args.meta)
        except ValueError as exc:
            p.error(str(exc))
        extra = job_options.caller_fields(args, os.environ, os.getcwd(), lambda text: print("heavy_slots: " + text, file=sys.stderr))
        if args.device:
            try:
                extra["devices"] = dict(executor_module().parse_device(text) for text in args.device)
            except argparse.ArgumentTypeError as exc:
                p.error(str(exc))
        if args.ticket is not None:
            try:
                extra["ticket"] = executor_module().check_ticket(args.ticket)
            except ValueError as exc:
                p.error(str(exc))
        try:
            return BuildRun().run(cmd, args.kind, args.units, max_wait=args.max_wait, cores=args.cores, mem_gb=args.mem,
                                  priority=args.priority, resources=resources, cancel_key=args.key, meta=meta,
                                  type_name=args.type_name, **extra)
        except KeyboardInterrupt:
            return 130

    if args.command == "attach":
        if args.max_wait is not None and args.max_wait < 0:
            p.error("--max-wait must be 0 (no limit) or more")
        try:
            jobs = executor_module()
            store = jobs.Store(store_dir(os.environ))
            return BuildRun().attach(store, args.job, max_wait=args.max_wait)
        except KeyboardInterrupt:
            return 130
        except Exception as exc:  # noqa: BLE001 - failure policy: one line, no traceback
            print("heavy_slots: error: the job store is unusable (%s: %s)" % (type(exc).__name__, exc), file=sys.stderr)
            return 2

    if args.command == "status":
        view = status(state_dir=args.state_dir)
        print(json.dumps(view, indent=1) if args.json else format_status(view))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
