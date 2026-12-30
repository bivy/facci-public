"""A job's supervisor: a small process in its own session that starts the job's command as its own process group, waits for
it and records its exit, CPU-seconds and peak memory. It outlives the executor. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import contextlib
import fcntl
import itertools
import os
import re
import resource
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

import attempt_runner
import folders
import job_devices
import watcher
from admission import is_cleanup
from hooks import asked
from job_env import FACCI_JOB_ARTIFACTS, FACCI_JOB_ATTEMPT, FACCI_JOB_CORES, FACCI_JOB_ID, FACCI_ROOT
from job_logs import LOG_HEAD_BYTES, LOG_TAIL_BYTES, JobLog, LogRelay
from job_store import Store, private_files, retrying

SUPERVISOR_POLL_SECONDS = 1.0
RSS_EVERY = 5  # supervisor polls between two samples of its devices
CANCEL_GRACE_SECONDS = 10  # SIGTERM to the group, then SIGKILL
LEADER_START_SECONDS = 60  # how long after a job's start its command's leader may start and still be the job's
GIB = 2 ** 30
BLOCK_BYTES = 512  # Linux's ru_oublock counts blocks of this size; macOS keeps it 0 and the poll's figure is used
SLOT_LOCK, SLOT_TMP = "slot.lock", "tmp"  # in a run slot's folder: the lock its run's supervisor holds, and its TMPDIR


def group_disk_io(pgid: int) -> dict:
    """{pid: (bytes read, bytes written)} for each process in group `pgid`, from macOS's proc_pid_rusage
    (ri_diskio_bytesread, ri_diskio_byteswritten); {} elsewhere or when it cannot be read. A process that ends between two
    reads keeps what the last read saw, so the sum is a lower bound for work that ends within a poll."""
    if sys.platform != "darwin":
        return {}
    try:
        import ctypes
        import ctypes.util
        import struct
        lib = ctypes.CDLL(ctypes.util.find_library("proc"), use_errno=True)
        out = subprocess.run(["ps", "-axo", "pgid=,pid="], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError, TypeError):
        return {}
    found = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == str(pgid) and parts[1].isdigit():
            buf = (ctypes.c_uint64 * 40)()
            if lib.proc_pid_rusage(int(parts[1]), 2, ctypes.byref(buf)) == 0:  # flavor 2: rusage_info_v2
                fields = struct.unpack_from("<16s18Q", bytes(buf))
                found[int(parts[1])] = (fields[17], fields[18])
    return found


def boot_time():
    """When the host booted (epoch seconds, `sysctl -n kern.boottime`), or None when it cannot be read."""
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=10).stdout
        return float(out.split("sec =")[1].split(",")[0])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def process_started(pid):
    """When process `pid` started (epoch seconds, whole seconds, `ps -o lstart=`), or None when it cannot be read."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=10, env=dict(os.environ, LC_ALL="C", LANG="C")).stdout.strip()
        return time.mktime(time.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y"))
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


def end_orphan_group(job, booted=boot_time, started=process_started):
    """SIGKILL the recorded process group of a job whose supervisor died, so it does not run on untracked beside the
    job that takes its resources. The group id may have been reused, so the kill is skipped when the host booted after
    the job started, when the group's leader did not start within LEADER_START_SECONDS after the job's command launched, or when either
    time cannot be read. Returns the sentence for the event detail ("" when no group was recorded)."""
    if not job.get("pgid") or not job.get("started_at"):
        return ""
    # The command's own start when recorded: a device job's command starts only once its devices are up, which can be
    # minutes after the claim.
    pgid, since = int(job["pgid"]), job.get("launched_at") or job["started_at"]
    boot = booted()
    if boot is None:
        return "kill skipped: the boot time cannot be read"
    if boot > since:
        return "kill skipped: the host booted after the job started"
    leader = started(pgid)
    if leader is None:
        return "kill skipped: the start of group leader %d cannot be read" % pgid
    if not since - 2 <= leader <= since + LEADER_START_SECONDS:
        return "kill skipped: group leader %d started %+d s from the job, so the id was reused" % (pgid, leader - since)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError as exc:
        return "kill skipped: %s" % exc
    return "its process group %d was killed" % pgid


def shelve_artifacts(folder, attempt):
    """Start an attempt with an empty artifacts folder: what an earlier attempt, or a reused result's
    placed files (attempt 0), left in `folder` moves to `attempt-<n-1>/` beside it, so a receipt the new attempt writes and
    a join that reads it see the same files. The folder is kept for diagnosis and ages out with the job's logs. Returns
    (the new place or None when nothing moved, the error text or None); a failed move is not raised: the attempt runs."""
    folder = Path(folder)
    try:
        if not any(folder.iterdir()):
            return None, None
        target = folder.parent / ("attempt-%d" % (attempt - 1))
        n = 1
        while target.exists():  # a requeued attempt that ran before the rerun left its own
            n += 1
            target = folder.parent / ("attempt-%d-%d" % (attempt - 1, n))
        folder.rename(target)
        with private_files():
            folder.mkdir()
        return target, None
    except OSError as exc:
        return None, str(exc)


@contextlib.contextmanager
def job_tmpdir(job: dict, home: Optional[str] = None) -> "Iterator[str]":
    """The TMPDIR of a job with no temporary folder of its own (folders.prepare) while it runs, made 0700: the `tmp` of its
    type's run slot under the root of `home` (run_slot). The prefix stays short because a Unix socket path is capped at
    104 bytes."""
    named = os.environ.get(FACCI_ROOT) or ""
    with run_slot(Path(named) if os.path.isabs(named) else Path(home or Path.home()) / ".facci", run_type(job)) as slot:
        yield str(slot / SLOT_TMP)


def run_type(job: dict) -> str:
    """The job type that names a job's run slot: its meta's `type` or `job_type`, else `job`, with any
    character a folder name should not hold as `_`."""
    meta = job.get("meta") or {}
    name = next((meta[key] for key in ("type", "job_type") if isinstance(meta.get(key), str) and meta[key]), "job")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


@contextlib.contextmanager
def run_slot(root: Path, job_type: str) -> "Iterator[Path]":
    """Hold the lowest free run slot of `job_type`, `<root>/runs/<job type>-<n>`,
    while the block runs: its SLOT_LOCK's flock, which the supervisor's end frees, keeps two concurrent runs of one type
    in two slots. The slot is reused, so the run first empties the last run's `tmp`."""
    for slot in itertools.count():
        folder = Path(root) / "runs" / ("%s-%d" % (job_type, slot))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = os.open(folder / SLOT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            continue
        try:
            shutil.rmtree(folder / SLOT_TMP, ignore_errors=True)
            (folder / SLOT_TMP).mkdir(mode=0o700)
            yield folder
        finally:
            os.close(lock)
        return


def supervise(store: "Store", number: int, attempt: int, devices: Optional[dict] = None,
              make: Optional[Callable] = None) -> int:
    """Run one attempt of a job as its own process group, holding the job's lock (inherited from the executor), and
    record how it ended. Cancel or a requeue request ends the whole group: SIGTERM, SIGKILL after the grace.

    A job granted devices has them taken, booted and handed to it first (`devices`: the granted kinds' settings), and
    shut down after its command ends, before its end is recorded, on every path: success, failure, cancel, a failed
    boot and a supervisor error. A device another run took since admission requeues the attempt with nothing booted."""
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # A handler, not SIG_IGN: an ignored signal stays ignored across exec, so the command and the device
        # processes the supervisor starts would ignore the SIGTERM of a cancel or a device shutdown.
        signal.signal(sig, lambda *_: None)
    job = retrying(store.job, number)
    if job is None or job["state"] != "running" or job["attempt"] != attempt:
        return 0
    folder = Path(job["artifacts"])
    store.make_dir(folder)
    _, moved = shelve_artifacts(folder, attempt)
    store.make_dir(folder)  # a move that failed after taking the folder away leaves it to make again
    with JobLog(job["log"], LOG_HEAD_BYTES, LOG_TAIL_BYTES) as log:  # the cap as the module holds it at the call
        if moved:
            log.write(("job-executor: earlier artifacts not moved: %s\n" % moved).encode())
        if not retrying(store.launching, number, attempt, os.getpid()):
            return 0
        held = None
        extra = {}
        if job["devices_granted"]:
            held = job_devices.JobDevices(store, number, attempt, job["devices_granted"], devices or {},
                                          make=make or job_devices.driver, retry=retrying)
            try:
                held.take()
            except Exception as exc:  # noqa: BLE001 - nothing is held; the job waits for its devices again
                log.write(("job-executor: devices not taken: %s\n" % exc).encode())
                retrying(store.requeue, number, attempt, "devices not taken: %s" % exc)
                return 0
            try:
                extra = held.boot(stop=lambda: any(requested(store, number)))
            except BaseException as exc:
                cancel, requeue = requested(store, number)
                why = ("cancelled while its devices booted" if cancel else
                       "queued again while its devices booted" if requeue else
                       "device boot failed: %s" % (str(exc) or type(exc).__name__))
                log.write(("job-executor: %s\n" % why).encode())
                problems = held.shutdown(why)
                if requeue and not cancel:  # critical pressure: free the devices, the command never started
                    retrying(store.requeue, number, attempt, "memory pressure critical, while its devices booted")
                else:
                    retrying(store.finish, number, attempt, "cancelled" if cancel else "failed",
                             detail="; ".join([why] + problems))
                if not isinstance(exc, Exception):
                    raise
                return 0
        env = dict(retrying(store.env, number), **{FACCI_JOB_ID: str(number), FACCI_JOB_ARTIFACTS: str(folder),
                                                      FACCI_JOB_CORES: "%g" % job["cores"], FACCI_JOB_ATTEMPT: str(attempt)}, **extra)
        return launch(store, job, attempt, env, held, log)


def launch(store: "Store", job: dict, attempt: int, env: dict, held: "Optional[job_devices.JobDevices]", log: "JobLog") -> int:
    """Start the attempt's command with `env` and its TMPDIR (job_tmpdir, held until it ends) as its own process group,
    its output relayed into `log`, and run it to its recorded end (run_attempt); `held` are its booted devices, shut
    down on every path. A TMPDIR that cannot be made fails the job as one that cannot start."""
    number, cleanup = job["id"], is_cleanup(job)  # cleanup sweeps the `T` folder its entry names and reads Chrome's clones beside it

    def say(text: str) -> None:
        log.write(("job-executor: %s\n" % text).encode())

    watch: Optional[watcher.Watch] = None

    def settle(exit_code: int) -> None:
        """The command ended: what it wrote is recorded, then its folders are, before its end is."""
        if watch is not None:
            asked(say, None, watch.finish, exit_code)
        if not cleanup:
            asked(say, None, folders.settle, store, job, attempt)

    with contextlib.ExitStack() as stack:
        reader, writer = os.pipe()  # the job's output reaches its log through the relay, under the cap
        try:
            command = job["command"]
            if not cleanup:
                ready = asked(say, None, folders.prepare, store, job, attempt, env)
                if ready is not None:
                    env.update(ready.env)
                    command = ready.command
                if ready is None or "TMPDIR" not in ready.env:
                    env["TMPDIR"] = stack.enter_context(job_tmpdir(job, env.get("HOME")))
                allowed = ready.allowed if ready is not None else [job["cwd"], env["TMPDIR"], job["artifacts"]]
                watch = asked(say, None, watcher.start, store, job, command, allowed)
            proc = subprocess.Popen(command if watch is None else watch.command, cwd=job["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=writer,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            os.close(reader)
            log.write(("job-executor: cannot start %s: %s\n" % (job["command"][0], exc)).encode())
            problems = held.shutdown("the command did not start") if held else []
            settle(127)
            retrying(store.finish, number, attempt, "failed", 127, detail="; ".join(["cannot start: %s" % exc] + problems))
            return 0
        finally:
            os.close(writer)
        relay = LogRelay(log, reader)
        try:
            return run_attempt(store, number, attempt, proc, held, job["time_limit"], relay, settle)
        except BaseException:  # a command whose end cannot be recorded must not run on untracked
            attempt_runner.signal_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                relay.end(proc.pid)  # before the log closes: the group is killed, so it ends within a poll
            if held is not None:
                with contextlib.suppress(Exception):
                    held.shutdown("the supervisor failed")
            raise


def requested(store, number):
    """(cancel, requeue): whether the job's cancel or requeue was requested; a store this poll cannot read answers
    (False, False)."""
    try:
        return store.flags(number)
    except sqlite3.Error:
        return (False, False)


def time_limit_detail(time_limit):
    """The detail of a job ended for running past its time limit."""
    return "time limit of %g s exceeded; its process group was killed" % time_limit


def stop_reason(store, number):
    """The supervisor's `should_end` for attempt_runner.run: CANCEL or REQUEUE once the job's cancel or requeue was
    requested, else None. A store this poll cannot read keeps the last answer, and is read again at the next poll."""
    last: list[Optional[str]] = [None]

    def should_end():
        with contextlib.suppress(sqlite3.Error):
            cancel, requeue = store.flags(number)
            last[0] = attempt_runner.CANCEL if cancel else attempt_runner.REQUEUE if requeue else None
        return last[0]
    return should_end


def rusage_figures(usage, sampled):
    """{"cpu_seconds", "peak_mem_gb"} of an attempt: its reaped command's own
    `usage` (os.wait4's struct_rusage, which holds its waited-for descendants') plus the CPU of what the whole-job
    sample (`sampled`, JobSample's state: `cpu_seconds`, `peak_bytes`) counted outside the process group, and the larger
    of the sample's peak memory and the command's own peak resident size."""
    maxrss = usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * 1024
    outside = max(0.0, sampled.get("cpu_seconds") or 0.0)
    return {"cpu_seconds": round(usage.ru_utime + usage.ru_stime + outside, 3),
            "peak_mem_gb": round(max(sampled.get("peak_bytes") or 0, maxrss) / GIB, 3)}


class SupervisorMeter:
    """The supervisor's meter for attempt_runner.run. Each poll samples the job's devices every RSS_EVERY polls and the
    bytes the group wrote. At the end its figures add the executor's whole-job sample (JobSample) to the reaped command's
    own rusage, which the runner hands it, so the supervisor's other children (`ps`, device commands) are not counted.
    A command another wait reaped (rusage None) falls back to the supervisor's children (RUSAGE_CHILDREN)."""

    def __init__(self, store, number, attempt, pgid, devices):
        self.store, self.number, self.attempt, self.pgid, self.devices = store, number, attempt, pgid, devices
        self.polls, self.written, self.read = 0, {}, {}

    def poll(self):
        if self.polls % RSS_EVERY == 0 and self.devices is not None:
            self.devices.sample()
        for pid, (read, wrote) in group_disk_io(self.pgid).items():
            self.read[pid] = max(self.read.get(pid, 0), read)
            self.written[pid] = max(self.written.get(pid, 0), wrote)
        self.polls += 1

    def reaped(self, rusage):
        usage = rusage or resource.getrusage(resource.RUSAGE_CHILDREN)
        sampled = self.store.read_sample(self.number, self.attempt) or {}  # before the devices shut down, while they count
        # The group's own bytes plus the outside processes the job's sample held (a Gradle daemon in its checkout). With
        # no reading at all the read figure is None, and the write figure falls back to the leader's block count.
        outside_read, outside_written = sampled.get("io_read") or 0, sampled.get("io_written") or 0
        return dict(rusage_figures(usage, sampled),
                    bytes_written=(sum(self.written.values()) + outside_written) or usage.ru_oublock * BLOCK_BYTES,
                    bytes_read=(sum(self.read.values()) + outside_read) if self.read or outside_read else None)


def run_attempt(store: "Store", number: int, attempt: int, proc: subprocess.Popen,
                devices: Optional[job_devices.JobDevices] = None, time_limit: Optional[float] = None,
                relay: Optional[LogRelay] = None, settle: Optional[Callable[[int], None]] = None) -> int:
    """Record the started command's group, run it through attempt_runner.run against its time limit and its cancel and
    requeue requests, and record how it ended. The job's `devices` (job_devices.JobDevices) are measured and shut down,
    and its output's `relay` (LogRelay) ended, before its end is recorded, so a finished job's log is whole. Output the
    relay could not write is named in the end's detail (`log: output dropped: <error>`). `settle` gets the command's exit
    code just before the end is recorded."""
    retrying(store.launched, number, attempt, proc.pid)
    ended = attempt_runner.run(proc, time_limit, stop_reason(store, number), CANCEL_GRACE_SECONDS,
                               SupervisorMeter(store, number, attempt, proc.pid, devices), SUPERVISOR_POLL_SECONDS)
    if relay is not None:
        relay.end(proc.pid)
    code, over_limit = ended.code, ended.by == attempt_runner.LIMIT
    # a job that exited before its cancel reached it ended by EXIT, so it keeps its own outcome
    ending = {attempt_runner.CANCEL: "cancelled", attempt_runner.REQUEUE: "requeued"}.get(ended.by)
    figures = dict(exit_code=ended.exit_code, **ended.figures)
    bytes_read = figures.pop("bytes_read", None)  # recorded beside the end (Store.record_reads), not through it
    problems = devices.shutdown("the job " + (ending or "ended")) if devices is not None else []
    if relay is not None and relay.error:
        problems = problems + ["log: output dropped: %s" % relay.error]
    if settle is not None:
        settle(ended.exit_code)
    detail = "; ".join(problems) or None
    if over_limit:
        figures["exit_code"] = figures["exit_code"] or 124
        retrying(store.finish, number, attempt, "failed",
                 detail="; ".join([time_limit_detail(time_limit)] + problems),
                 **figures)
    elif ending == "requeued":
        retrying(store.requeue, number, attempt, "; ".join(["memory pressure critical"] + problems), **figures)
    else:
        retrying(store.finish, number, attempt, ending or ("succeeded" if code == 0 else "failed"), detail=detail,
                 **figures)
    if bytes_read is not None:
        retrying(store.record_reads, number, attempt, bytes_read)
    return 0
