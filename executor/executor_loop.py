"""The executor: the one process that starts queued jobs, watches the running ones and prunes the finished ones, one pass
at a time (docs/spec.md, Parts). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List

import folders
import job_devices
import learned_needs
from admission import CLEANUP_ENTRY, admit, is_cleanup
from hooks import asked
from host_budget import (
    CRITICAL_PRESSURE, LOAD_PATH, Budget, cpu_demand, declares_docker, fresh, read_docker_vm_gb, read_host, relief,
)
from job_logs import RECORDS_DAYS, log_packs, log_removals, pack_log, remove_entry, zstd
from job_needs import sized
from job_sample import JobSample, read_processes
from job_store import PENDING_KIND, PENDING_REASON, StoreError, private_files
from supervisor import GIB, end_orphan_group

SCRIPT = Path(__file__).resolve().with_name("job_executor.py")  # what starts a job's supervisor
PASS_FILE = "executor.pass"  # touched at the end of each completed pass: a live executor's evidence
READING_STARTS_SECONDS = 60  # the one-job rule starts at most READING_STARTS jobs in this time
POLL_SECONDS = 2.0  # the executor's pass interval
SAMPLE_SECONDS = 5.0  # the executor's whole-job sample reads the process table at most this often

# An on-finish handler still running this long gets SIGTERM, and SIGKILL WAKE_GRACE_SECONDS later, so a hung one stops no
# later wake. It is above the 853 s the longest known handler took.
WAKE_LIMIT_SECONDS = 1800
WAKE_GRACE_SECONDS = 10
MAX_UNLAUNCHED = 3  # attempts whose supervisor never launched the command before the job is lost
FORGET_SLICE = 2000  # job rows one store-prune transaction deletes
PACK_SECONDS = 10  # one prune packs logs for at most this long: tens of thousands of logs take a few prunes
PRUNE_SECONDS = 3600

# An interactive build left queued at its waiter's limit is cancelled when no waiter has been attached for this
# long. It outlives the gap between a session's calls (a `run` that exits 75 and the `attach` after it: minutes of reading and
# thinking) and ends an abandoned build well before it could start an hour later.
WAITER_STALE_SECONDS = 900
EXECUTOR_LOCK_SECONDS = 1.0  # a starting executor's wait for a lock a probe holds for a moment

# The disk hold: each pass reads the data volume's free space.
# Below DISK_HOLD_GB the hold begins: build jobs (every class but `maintenance`) wait with a `disk` reason, the queued
# `cleanup` job starts first without the CPU test, and running jobs finish. It ends at DISK_RESUME_GB. DISK_HOLD_FILE in
# the store keeps it across a restart.
DISK_HOLD_GB = 25
DISK_RESUME_GB = 35
DISK_HOLD_FILE = "disk-hold.json"
HELD_AHEAD = re.compile(r"; held for (?:raised )?job \d+ ahead\b")  # `held_line`'s ending
NEED_REFRESH_SECONDS = 60  # the executor computes the needs again at most this often, and after each finish
IDLE_SHARE = 0.7  # a CPU wait while the reading is under this share of the target is capacity left idle
WAIT_STEP_MAX = 60  # a pass's wait time counts at most this many seconds, so a stopped executor adds no wait
PAUSE_KIND = "paused"


class ExecutorBusy(Exception):
    """Another executor holds this store's executor lock."""


class Executor:
    """The one executor of a store: each pass recovers, relieves critical pressure, plans and starts jobs."""

    def __init__(self, store, read=None, budget=None, load_path=LOAD_PATH, clock=time.time, python=sys.executable,
                 devices=None, tick=None, on_finish=None, on_finish_log=None, disk_free=None, schedule_path=None):
        self.schedule_path = schedule_path  # the schedule whose `cleanup` entry a new disk hold queues
        self.disk_free = disk_free  # bytes free on the data volume (data_volume_free); None reads no disk and holds nothing
        self.tick = tick  # called after each pass of run(), such as the schedule's sweep
        self.on_finish = list(on_finish) if on_finish else None  # the command a new finish event starts
        self.on_finish_log = on_finish_log
        self.waker, self.woken_at, self.woken, self.termed_at = None, None, 0, None
        self.store = store
        self.make_driver = devices or job_devices.driver  # a device kind's driver (job_devices.driver; tests fake it)
        self.read = read or (lambda: read_host(load_path))
        self.fixed_budget = budget
        self.clock = clock
        self.python = python
        self.children = []
        self.seen = set()
        self.since = clock()
        self.relieved_at = None
        self.one_job_starts = []  # the clock times of the one-job rule's starts, the last READING_STARTS_SECONDS kept
        self.pruned_at = 0.0
        self.sample, self.sampled_at = JobSample(), float("-inf")
        self.needs, self.needs_key, self.needs_at, self.sampled_runs = {}, None, float("-inf"), {}  # measured()
        self.docker_vm, self.docker_vm_at, self.docker_warned = None, float("-inf"), False  # docker_budget()
        self.waited, self.waits_at = {}, None  # add_waits: {queued id: [CPU s, memory s, idle CPU s, held-behind s, last kind, last reason]}
        self.warned = set()  # the texts warn_hook has said
        store.make_dir(store.dir)
        self.lock_fd = os.open(store.dir / "executor.lock", os.O_RDWR | os.O_CREAT, 0o600)
        end = time.monotonic() + EXECUTOR_LOCK_SECONDS  # executor_running's probe holds the lock for an instant
        while True:
            try:
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    os.close(self.lock_fd)
                    raise ExecutorBusy("another executor runs on %s" % store.dir)
                time.sleep(0.02)
        os.utime(self.lock_fd)  # the lock file's time is when this executor started

    def wake(self):
        """Start the on-finish command when an attempt has ended since its last start: the command's handlers
        read the store's finish events past their own cursor, so the executor knows nothing of what ended. One child
        at a time: while it runs no second one starts, and a newer finish starts the next one after it ends. A child
        still running after WAKE_LIMIT_SECONDS gets SIGTERM to its process group, and SIGKILL WAKE_GRACE_SECONDS later.
        It never waits on the child, so a failing or hanging command delays no pass and no start. A command that cannot
        start is one warning: the next try waits for a newer finish. Returns True when it started one."""
        if not self.on_finish:
            return False
        if self.waker is not None:
            if self.waker.poll() is None:
                if self.clock() - self.woken_at < WAKE_LIMIT_SECONDS:
                    return False
                if self.termed_at is None:
                    print("job-executor: warning: the on-finish command ran over %d s; its process group is ended"
                          % WAKE_LIMIT_SECONDS, file=sys.stderr, flush=True)
                    self.termed_at = self.clock()
                    with contextlib.suppress(OSError):
                        os.killpg(self.waker.pid, signal.SIGTERM)
                    return False
                if self.clock() - self.termed_at < WAKE_GRACE_SECONDS:
                    return False
                with contextlib.suppress(OSError):
                    os.killpg(self.waker.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self.waker.wait(timeout=1)
            self.waker, self.termed_at = None, None
        latest = self.store.last_finish()
        if latest <= self.woken:
            return False
        out = subprocess.DEVNULL
        try:
            if self.on_finish_log:
                out = open(self.on_finish_log, "a")
            self.waker = subprocess.Popen(self.on_finish, start_new_session=True, stdin=subprocess.DEVNULL,
                                          stdout=out, stderr=subprocess.STDOUT if self.on_finish_log else out)
        except OSError as exc:
            print("job-executor: warning: the on-finish command did not start (%s); it is tried at the next finish" % exc,
                  file=sys.stderr, flush=True)
            self.woken, self.woken_at = latest, self.clock()
            return False
        finally:
            if out is not subprocess.DEVNULL:
                out.close()
        self.woken, self.woken_at = latest, self.clock()
        return True

    def close(self):
        self.reap()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def reap(self):
        self.children = [child for child in self.children if child.poll() is None]

    def pass_once(self):
        """One pass; returns the ids it started."""
        self.reap()
        budget = self.fixed_budget or self.store.budget()
        self.recover(budget)
        reading = self.read()
        live = self.sized_jobs(self.store.jobs(states=("queued", "running")), budget)
        gone = self.drop_abandoned([j for j in live if j["state"] == "queued"])
        gone |= self.drop_stranded([j for j in live if j["state"] == "queued" and j["id"] not in gone])
        live = [j for j in live if j["id"] not in gone]
        queued = [j for j in live if j["state"] == "queued"]
        running = [j for j in live if j["state"] == "running"]
        again = self.store.pressure_requeues(j["id"] for j in queued if j.get("attempt"))  # the idle rule's bound
        queued = [dict(j, pressure_requeues=again[j["id"]]) if j["id"] in again else j for j in queued]
        rows = {}
        for row in self.store.devices(live=True):
            rows.setdefault(row["job"], []).append(row)
        for job in running:
            job["device_rows"] = rows.get(job["id"], [])
        try:
            self.sample_jobs(running, budget)
        except Exception as exc:  # noqa: BLE001 - a failed sample is one warning; the pass goes on
            print("job-executor: warning: the job sample failed (%s)" % exc, file=sys.stderr, flush=True)
        self.relieve(reading, running)
        states = self.store.states(n for j in queued for n in j["after"])
        pool = self.pool_free(budget, {k for j in queued for k in j["devices"]})
        now = self.clock()
        self.one_job_starts = [at for at in self.one_job_starts if now - at < READING_STARTS_SECONDS]
        disk = self.disk_hold(live)
        paused = self.store.paused()
        held = {} if paused else asked(self.warn_hook, {}, folders.waits, self.store, queued, running)  # before plan: they take nothing
        result = admit([j for j in queued if j["id"] not in held], running, reading,
                       self.docker_budget(live, budget), now, states, pool=pool, spent=len(self.one_job_starts), disk=disk)
        if paused:  # running jobs go on, none starts; the pass completes
            result = result._replace(start=[], grants={}, one_job=None, idle=None,
                                     waits={j["id"]: (PAUSE_KIND, "new jobs are paused (by %s)" % paused["by"]) for j in queued})
        elif held:  # a held job's own dependency or resource wait is not planned
            result = result._replace(waits={**result.waits, **held})
        self.store.set_fallback(result.fallback)
        self.store.set_waits(result.waits, [j for j in queued if j["id"] not in result.start])
        self.add_waits(result.waits, queued, cpu_demand(reading, budget, now), budget, now)
        by_id = {j["id"]: j for j in queued}
        started = [number for number in result.start if self.start(
            number, result.grants.get(number), budget, result.notes.get(number),
            self.counted(by_id[number], result.counted.get(number), reading, budget, now))]
        if result.one_job in started:
            self.one_job_starts.append(now)
        failed = [j for j in queued if j["id"] in result.start and j["id"] not in started]
        self.store.set_waits({j["id"]: (PENDING_KIND, PENDING_REASON) for j in failed}, failed)  # no stale reason stays
        if self.clock() - self.pruned_at >= PRUNE_SECONDS:
            self.prune_logs()
        asked(self.warn_hook, None, folders.sweep, self.store)
        with contextlib.suppress(OSError):  # owner-only, like every file in the store
            marker = self.store.dir / PASS_FILE
            os.close(os.open(marker, os.O_WRONLY | os.O_CREAT, 0o600))
            os.utime(marker)
        return started

    def warn_hook(self, text: str) -> None:
        """One line per text for a part's call that raised: a pass every few seconds would repeat it."""
        if text not in self.warned:
            self.warned.add(text)
            print("job-executor: " + text, file=sys.stderr, flush=True)

    def sized_jobs(self, jobs: List[dict], budget: Budget) -> List[dict]:
        """`jobs` as the planner sees them: by their learned class (learned_needs.planned), else by their type (sized)."""
        planned = asked(self.warn_hook, None, learned_needs.planned, self.store, jobs, budget, self.clock())
        if planned is not None:
            return planned
        needs = self.measured(budget)
        return [sized(j, needs) for j in jobs]

    def disk_hold(self, live):
        """The disk hold's reason text while it lasts, else None. Below DISK_HOLD_GB free it
        begins; it ends at DISK_RESUME_GB. It follows the first `cleanup` job it sees queued or running: once that job
        has finished with free space still under DISK_RESUME_GB, one log line names what the cleanup freed. An unreadable disk is one warning and keeps the last state."""
        if self.disk_free is None:
            return None
        path = self.store.dir / DISK_HOLD_FILE
        try:
            hold = json.loads(path.read_text())
        except (OSError, ValueError):
            hold = None
        try:
            free = self.disk_free() / GIB
        except OSError as exc:
            print("job-executor: warning: free disk space not read (%s); the disk hold stays as it was" % exc,
                  file=sys.stderr, flush=True)
            return None if hold is None else self.disk_reason(hold.get("free_gb", 0.0))
        if hold is None:
            if free >= DISK_HOLD_GB:
                return None
            hold = {"since": self.clock(), "free_gb": round(free, 1)}
            self.store.journal("disk-hold", free_gb=round(free, 1), hold_gb=DISK_HOLD_GB, resume_gb=DISK_RESUME_GB)
            job = self.queue_cleanup(free)
            if job is not None:  # `live` was read before this submit: the job counts as live in this pass
                hold.update(cleanup=job, cleanup_free_gb=round(free, 1))
                live = list(live) + [{"id": job, "priority": "maintenance", "meta": {"schedule": CLEANUP_ENTRY}}]
        elif free >= DISK_RESUME_GB:
            with contextlib.suppress(OSError):
                path.unlink()
            self.store.journal("disk-resume", free_gb=round(free, 1))
            return None
        cleanup = [j for j in live if is_cleanup(j)]
        if hold.get("cleanup") is None and cleanup:
            hold.update(cleanup=cleanup[0]["id"], cleanup_free_gb=round(free, 1))
        elif hold.get("cleanup") is not None and not hold.get("cleanup_done") \
                and hold["cleanup"] not in {j["id"] for j in live}:
            hold["cleanup_done"] = True
            freed = free - hold["cleanup_free_gb"]
            print("job-executor: disk hold: the cleanup freed %.1f GB; %.1f GB free, jobs wait until %d GB"
                  % (freed, free, DISK_RESUME_GB), file=sys.stderr, flush=True)
        hold["free_gb"] = round(free, 1)
        try:
            self.store.make_dir(self.store.dir)
            with private_files():
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(hold))
                tmp.replace(path)
        except OSError as exc:
            print("job-executor: warning: the disk hold not saved (%s)" % exc, file=sys.stderr, flush=True)
        return self.disk_reason(free)

    def queue_cleanup(self, free):
        """Submit the schedule's `cleanup` entry as a new hold begins (job_schedule.queue_entry: none while one is queued
        or running); a failure is one warning line. Returns the job id, or None."""
        if self.schedule_path is None:
            print("job-executor: warning: no schedule file; the disk hold queues no cleanup", file=sys.stderr, flush=True)
            return None
        try:
            import job_schedule
            job, note = job_schedule.queue_entry(self.store, self.schedule_path, CLEANUP_ENTRY, clock=self.clock)
        except Exception as exc:  # noqa: BLE001 - the pass goes on; the guard's pause queues one too
            print("job-executor: warning: the disk hold queued no cleanup (%s: %s)" % (type(exc).__name__, exc),
                  file=sys.stderr, flush=True)
            return None
        if job is not None:
            self.store.journal("cleanup-queued", job=job, free_gb=round(free, 1), mark_gb=DISK_HOLD_GB, by="disk hold")
        else:
            print("job-executor: disk hold: %s" % note, file=sys.stderr, flush=True)
        return job

    @staticmethod
    def disk_reason(free):
        return "disk: %.1f GB free, held below %d GB; build jobs start at %d GB" % (free, DISK_HOLD_GB, DISK_RESUME_GB)

    def drop_abandoned(self, queued):
        """Cancel the queued jobs whose waiter left: a job whose meta carries `waiter` (a `run` with a wait
        limit set it) and that no waiter has refreshed for WAITER_STALE_SECONDS, counted from its last note or its queueing.
        The cancel's event says why. Returns the ids cancelled; a job already running is left to run."""
        now, gone = self.clock(), set()
        for job in queued:
            if not (job.get("meta") or {}).get("waiter"):
                continue
            try:
                noted = self.store.waiter(job["id"]).get("at") or 0
                if noted > now:  # dated ahead (the clock stepped back): no reading, the queueing time stands
                    noted = 0
                if now - max(job["queued_at"], noted) >= WAITER_STALE_SECONDS:
                    by = "the executor: no waiter attached for %d s" % WAITER_STALE_SECONDS
                    if self.store.cancel(job_id=job["id"], by=by, queued_only=True)["queued"]:
                        gone.add(job["id"])
            except Exception as exc:  # noqa: BLE001 - one job's failure is one warning; the pass goes on
                print("job-executor: warning: job %d's waiter was not checked (%s: %s)" % (job["id"], type(exc).__name__, exc),
                      file=sys.stderr, flush=True)
        return gone

    def drop_stranded(self, queued):
        """End the queued jobs whose dependency ended failed or cancelled: such a job would wait for a
        success that no one has asked for, so it is cancelled, its event naming the dependency, and the jobs behind it
        end the same way. A dependency that is queued, running, lost or succeeded keeps today's wait. A rerun of the
        dependency does not restart the ended job; whoever reruns one reruns the other, the dependency first. Returns the
        ids ended."""
        gone, left = set(), list(queued)
        while left:
            states = self.store.states(n for j in left for n in j["after"])
            ended = []
            for job in left:
                dep = next((d for d in job["after"] if states.get(d) in ("failed", "cancelled")), None)
                if dep is not None:
                    try:
                        if self.store.end_stranded(job["id"], dep, states[dep]):
                            gone.add(job["id"])
                    except Exception as exc:  # noqa: BLE001 - one job's failure is one warning; the pass goes on
                        print("job-executor: warning: job %d was not ended behind job %d (%s: %s)"
                              % (job["id"], dep, type(exc).__name__, exc), file=sys.stderr, flush=True)
                        continue
                    ended.append(job)
            left = [j for j in left if j not in ended]
            if not ended:
                break
        return gone

    def docker_budget(self, live, budget):
        """The budget for this pass: `budget` with `docker_vm_gb` set to the Docker VM's configured memory while any live job
        declares `docker`, else 0. The size is read at most every NEED_REFRESH_SECONDS. An
        unreadable size is one warning (again after a good read) and the largest declared `mem_gb` of the docker jobs stands
        in. A measured need never changes it."""
        docker = [j for j in live if declares_docker(j)]
        if not docker:
            return budget
        now = self.clock()
        if now - self.docker_vm_at >= NEED_REFRESH_SECONDS:
            self.docker_vm, self.docker_vm_at = read_docker_vm_gb(), now
            if self.docker_vm is None and not self.docker_warned:
                print("job-executor: warning: the Docker VM's memory was not read (docker info); a docker job reserves its "
                      "declared memory instead", file=sys.stderr, flush=True)
            self.docker_warned = self.docker_vm is None
        size = self.docker_vm if self.docker_vm is not None else max(float(j["mem_gb"]) for j in docker)
        return dataclasses.replace(budget, docker_vm_gb=size)

    def measured(self, budget):
        """The job types' measured needs (Store.needs), computed again after a finish, a change of the switch or the
        device kinds, and at least every NEED_REFRESH_SECONDS so the window moves; a failed read is one warning and the
        last needs stand."""
        key = (self.store.last_finish(), budget.measured_needs,
               tuple(sorted((k, v.cores, v.mem_gb) for k, v in budget.devices.items())))
        now = self.clock()
        if self.needs_key != key or now - self.needs_at >= NEED_REFRESH_SECONDS:
            try:
                self.needs = self.store.needs(now, budget, self.sampled_runs)
            except (OSError, sqlite3.Error, ValueError) as exc:
                print("job-executor: warning: measured needs not read (%s)" % exc, file=sys.stderr, flush=True)
            self.needs_key, self.needs_at = key, now
        return self.needs

    def add_waits(self, waits, queued, cpu_now, budget, now):
        """Add the time since the last pass to each queued job waiting on CPU or memory, to its CPU wait while the reading is
        under IDLE_SHARE of the target (capacity left idle) and to its wait held behind a job ahead, and keep every waiting
        job's last kind and reason; the counts live in memory until the job starts."""
        step = 0 if self.waits_at is None else min(max(now - self.waits_at, 0), WAIT_STEP_MAX)
        self.waits_at = now
        live = {j["id"] for j in queued}
        self.waited = {n: w for n, w in self.waited.items() if n in live}
        idle = cpu_now is not None and cpu_now < IDLE_SHARE * budget.cpu_target
        for number, (kind, reason) in waits.items():
            spent = self.waited.setdefault(number, [0.0, 0.0, 0.0, 0.0, None, None])
            spent[4:] = [kind, reason]
            if kind in ("cpu", "memory"):
                spent[0 if kind == "cpu" else 1] += step
                spent[2] += step if kind == "cpu" and idle else 0
                spent[3] += step if HELD_AHEAD.search(reason) else 0  # inherited from a job ahead (`held_line`), not its own test

    def counted(self, job, need, reading, budget, now):
        """The `admission` event's figures for a start: the CPU reading, the CPU target, used memory, the job's
        counted cores and memory and whether they are its measured need, and its waits on CPU and memory."""
        spent = self.waited.pop(job["id"], [0.0, 0.0, 0.0, 0.0, None, None])
        need = need or (job["cores"], job["mem_gb"])
        cpu_now = cpu_demand(reading, budget, now)
        return {"cpu_cores": None if cpu_now is None else round(cpu_now, 2), "cpu_target": round(budget.cpu_target, 2),
                "mem_used_gb": reading.mem_used_gb if fresh(reading, now) else None,
                "cores": round(need[0], 2), "mem_gb": round(need[1], 2),
                "need": "measured" if job.get("need") is not None else "declared",
                "cpu_wait_s": round(spent[0], 1), "mem_wait_s": round(spent[1], 1), "idle_cpu_wait_s": round(spent[2], 1),
                "ahead_wait_s": round(spent[3], 1), "wait_kind": spent[4], "wait_reason": spent[5]}

    def sample_jobs(self, running, budget):
        """At most every SAMPLE_SECONDS, read the process table once and add it to each running attempt's whole-job
        sample file, which its supervisor folds into the figures it records (JobSample)."""
        if time.monotonic() - self.sampled_at < SAMPLE_SECONDS:
            return
        self.sampled_at = time.monotonic()
        jobs = [j for j in running if j.get("pid")]
        keys = {(j["id"], j["attempt"]) for j in jobs}
        for key in [k for k in self.sample.state if k not in keys]:
            del self.sample.state[key]
        if not jobs:
            return
        procs = read_processes()
        if not procs:
            return
        for job in jobs:
            key = (job["id"], job["attempt"])
            if key not in self.sample.state:
                self.sample.state[key] = self.store.read_sample(*key) or JobSample.blank()
        self.sample.unread = 0
        self.sample.take(jobs, self.device_pids(jobs, procs, budget), procs, self.clock())
        warning = self.sample.unread_warning()
        if warning:
            print("job-executor: warning: %s" % warning, file=sys.stderr, flush=True)
        for job in jobs:
            with contextlib.suppress(OSError, StoreError):
                self.store.write_sample(job["id"], job["attempt"], self.sample.state[(job["id"], job["attempt"])])

    def device_pids(self, jobs, procs, budget):
        """{job id: pids} of the devices each job holds, picked out by their kind's driver as its supervisor does."""
        rows = [(p.pid, p.mem_kb, p.cpu_s, p.command) for p in procs.values()]
        drivers, found = {}, {}
        for job in jobs:
            for device in job.get("device_rows") or ():
                kind = device["kind"]
                try:
                    if kind not in drivers:
                        drivers[kind] = self.make_driver(budget.devices[kind], self.store.dir)
                    found.setdefault(job["id"], set()).update(drivers[kind].pids(device["name"], device["ident"], rows))
                except Exception:  # noqa: BLE001 - a device that cannot be read counts through its parent chain only
                    continue
        return found

    def pool_free(self, budget, wanted):
        """{kind: how many of its devices no run holds} for the device kinds queued jobs want, or the text of why a
        kind's devices cannot be read. A pool device that another program has locked is not free (job_devices)."""
        return job_devices.pool_free(budget.devices, wanted, self.make_driver, self.store.dir)

    def recover(self, budget=None):
        """Re-adopt running jobs whose lock is held; settle those whose lock is free. A lost job's devices are shut
        down before it is recorded as lost, so its budget and devices go to another job only once they are down."""
        budget = budget or self.fixed_budget or self.store.budget()
        for job in self.store.jobs(states=("running",)):
            held = self.store.lock_held(job["id"])
            if held:
                if job["id"] not in self.seen:
                    self.seen.add(job["id"])
                    if job["started_at"] is not None and job["started_at"] < self.since:
                        self.store.adopted(job["id"])
            elif held is False:
                if job["pid"] is None and job["attempt"] < MAX_UNLAUNCHED:
                    self.store.requeue(job["id"], job["attempt"], "its supervisor never launched the command")
                else:
                    detail = "the lock was free with no finish recorded"
                    ended = end_orphan_group(job)  # its resources and budget must not go to another job while it runs
                    if ended:
                        detail += "; " + ended
                    notes = job_devices.shut_down_orphans(
                        self.store, job, {k: v.settings() for k, v in budget.devices.items()}, self.make_driver)
                    if notes:
                        detail += "; devices: " + ", ".join(notes)
                    self.store.finish(job["id"], job["attempt"], "cancelled" if job["cancel_requested"] else "lost",
                                      detail=detail)

    def relieve(self, reading, running):
        """At critical memory pressure, queue again the job `relief` picks."""
        now = self.clock()
        newest = relief(reading, running, now, self.relieved_at)
        if newest:
            self.store.request_requeue(newest["id"], "memory pressure critical (%d)" % CRITICAL_PRESSURE)
            self.relieved_at = now

    def start(self, number, devices=None, budget=None, note=None, counted=None):
        """Take the job's lock, claim it with the devices it was granted, and hand the lock to its supervisor, which
        boots them. The supervisor gets the granted kinds' settings, so it boots what this pass counted."""
        self.store.make_dir(self.store.locks)
        fd = os.open(self.store.lock_path(number), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            attempt = self.store.claim(number, devices, note, counted)
            if attempt is None:
                return False
            extra = []
            if devices:
                kinds = (budget or self.fixed_budget or self.store.budget()).devices
                extra = ["--devices", json.dumps({k: kinds[k].settings() for k in devices})]
            try:
                self.children.append(subprocess.Popen(
                    [self.python, str(SCRIPT), "--store", str(self.store.dir), "supervise", str(number), str(attempt)]
                    + extra,
                    pass_fds=(fd,), start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL))
            except OSError as exc:
                self.store.launching(number, attempt, os.getpid())
                self.store.finish(number, attempt, "failed", 127, detail="supervisor did not start: %s" % exc)
                return False
            return True
        finally:
            os.close(fd)

    def prune_logs(self) -> None:
        """Remove what log_removals names, forget the jobs past RECORDS_DAYS and pack the logs that stay."""
        self.pruned_at = self.clock()
        for path in log_removals(self.store, self.clock()):
            remove_entry(path)
        self.forget_jobs()
        self.pack_logs()

    def forget_jobs(self) -> None:
        """Delete the rows of finished jobs past RECORDS_DAYS whose log folder is gone: a row stays while its folder does, so the next prune finds the folder by it. No VACUUM."""
        ids = [i for i in self.store.expired_ids(self.clock() - RECORDS_DAYS * 86400)
               if not self.store.log_folder(i).exists()]
        for start in range(0, len(ids), FORGET_SLICE):  # one short write lock per slice, not one over the first prune's thousands
            self.store.forget(ids[start:start + FORGET_SLICE])

    def pack_logs(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Pack what log_packs names, starting no pack once PACK_SECONDS have passed on `clock` (a pack under way
        finishes; the next prune goes on). A log that cannot be packed stays plain and is one warning line, and the rest
        go on; a Python without compression.zstd packs nothing, with one warning line."""
        end = clock() + PACK_SECONDS
        if zstd is None:
            print("job-executor: warning: no log is packed: this Python %d.%d has no compression.zstd"
                  % sys.version_info[:2], file=sys.stderr, flush=True)
            return
        for path in log_packs(self.store, self.clock()):
            if clock() >= end:
                return
            try:
                pack_log(path)
            except OSError as exc:
                print("job-executor: warning: %s not packed: %s" % (path, exc), file=sys.stderr, flush=True)

    def run(self, poll=POLL_SECONDS):
        """Pass until SIGTERM or SIGINT. A failed pass is one warning line and the next pass goes on."""
        stop = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.append(True))
        while not stop:
            try:
                self.pass_once()
                if self.tick is not None:
                    self.tick()
            except (OSError, sqlite3.Error, ValueError) as exc:
                print("job-executor: warning: pass failed (%s)" % exc, file=sys.stderr, flush=True)
            try:
                self.wake()
            except (OSError, sqlite3.Error, ValueError) as exc:
                print("job-executor: warning: the wake failed (%s)" % exc, file=sys.stderr, flush=True)
            time.sleep(poll)
        self.close()
