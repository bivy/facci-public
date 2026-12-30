#!/usr/bin/env python3
"""The job queue and its executor (docs/spec.md; stdlib only, Python 3.9 import-safe): the command, and the names callers take.

Every piece of heavy work on this Mac is a job: one process group with a record. Anyone submits one; the one executor
starts it when the host budget has room, records the one reason it waits until then, and keeps its record. The executor
knows nothing else about a job.

The store (job_store) is one SQLite file in write-ahead mode (`jobs.sqlite`) in the store folder, `paths.data_folder()` by
default (`--store` or FACCI_JOB_STORE). It holds jobs, their attempts and their events. A submit and a claim are each one
transaction, so two submitters or a restart cannot start a job twice. Readers (`list`, `show`, the page) query the same file
while the executor writes.

Whether a job's process is alive is its lock file (`locks/<id>.lock`), never a row: the executor (executor_loop) takes the
lock before it claims a job, and hands it to the job's supervisor (supervisor), a small process in its own session that
starts the command as its own process group, waits for it, and records its exit, CPU-seconds and peak memory. A supervisor
outlives the executor, so a killed executor loses no job: the restarted one re-adopts every running job whose lock is held
and starts none of them again. A running job whose lock is free ended without a record: it is `lost` (exit unknown), or,
when its supervisor never launched the command, it is queued again.

Admission (admission.plan, in the order of start_order) reads the newest reading of the load reader (the
`load_reader.py run` service): its 15-second reading (`load-now.json` in `paths.load_folder()`) or the last sample of `load.jsonl`, written each
minute, whichever is newer: busy CPU and used memory. host_budget.Budget has the settings, which live in `budget.json` in
the store folder. Each start and finish is a line in `journal.jsonl` in the store folder; each job's log and artifacts are
under `logs/<id>/` (job_logs): the prune thins the folder to its Records after EVIDENCE_DAYS, packing its log into `log.zst`
(job_log_text reads either), and removes it with the job's rows after RECORDS_DAYS.

Commands: `submit`, `list`, `show`, `cancel`, `raise`, `lower`, `pause`, `resume`, `holds`, `free`, `devices` and `executor` (the
loop); `supervise` is the executor's own.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import folders  # noqa: E402
import job_devices  # noqa: E402
import job_options  # noqa: E402
from executor_loop import Executor, ExecutorBusy  # noqa: E402
from host_budget import LOAD_PATH, PRIORITIES, data_volume_free, iso  # noqa: E402
from job_env import FACCI_JOB_ID, FACCI_JOB_STORE, session_env  # noqa: E402
from job_logs import LOG_NAME, LOG_PACKED, stream_log  # noqa: E402
from job_needs import job_type  # noqa: E402
from job_store import FINISHED, STORE_DIR, Store, StoreError  # noqa: E402
from start_order import list_order  # noqa: E402
from supervisor import supervise  # noqa: E402
# What the modules beside this one and the callers of the installed executor take from it by name (docs/install.md, Callers).
from job_env import account_env  # noqa: E402
from job_needs import declared_need, sized  # noqa: E402
from host_budget import (
    CRITICAL_PRESSURE, DEVICE_COUNT_MAX, DEVICE_COUNT_MIN, NO_HOST, docker_meta, fresh, host_memory_gb, parse_stamp,
    read_host,
)  # noqa: E402
from start_order import start_order  # noqa: E402
from admission import DISK_KIND, holds_place, is_cleanup  # noqa: E402
from job_notes import DECISION_KEY, CodedReason, Decision, coded, decision, reason_code, step_decision  # noqa: E402
from job_store import CPU_TARGET_MAX_PCT, CPU_TARGET_MIN_PCT, MEM_LINE_MIN_GB, check_ticket, private_files  # noqa: E402
from job_logs import job_log_bytes, job_log_text  # noqa: E402
from supervisor import GIB  # noqa: E402
from executor_loop import DISK_HOLD_FILE, DISK_HOLD_GB, DISK_RESUME_GB, PASS_FILE, WAITER_STALE_SECONDS  # noqa: E402

PERSON = "person"  # Store.cancel's `by` for the CLI's cancel: the job_executor.py command a person types


def wait_for(store: "Store", number: int, log: Optional[BinaryIO] = None, poll: float = 0.5) -> int:
    """Wait for job `number` to finish and return its exit code (1 when it has none: lost, or cancelled while queued).

    `log`, a binary file object, receives the job's log as it grows. An interrupt (KeyboardInterrupt) cancels the job
    and returns 130."""
    offset = 0
    try:
        while True:
            job = store.job(number)
            if job is None:
                raise ValueError("no job %d in the store" % number)
            if log is not None:
                offset = stream_log(job["log"], offset, log)
            if job["state"] in FINISHED:
                return job["exit_code"] if job["exit_code"] is not None else 1
            time.sleep(poll)
    except KeyboardInterrupt:
        store.cancel(job_id=number)
        return 130


def submit_and_wait(store, command, log=None, **needs):
    """Submit a job (Store.submit's keywords) and wait_for it; returns its exit code."""
    return wait_for(store, store.submit(command, **needs), log=log)


DISK_USERS_SECONDS = 3600  # the window of the top disk users line
DISK_USERS_SHOWN = 3


def top_disk_users(jobs: list, now: float, shown: int = DISK_USERS_SHOWN) -> list:
    """The top disk users of the last hour: the job types that finished within DISK_USERS_SECONDS, each with
    its jobs' summed bytes read and written, largest total first, at most `shown`. A job with neither figure recorded is
    left out, and the figures are lower bounds (the line says so). [] when none recorded anything."""
    sums: dict[str, list[int]] = {}
    for job in jobs:
        if (job.get("finished_at") or 0) < now - DISK_USERS_SECONDS or (job.get("bytes_read") is None and job.get("bytes_written") is None):
            continue
        row = sums.setdefault(job_type(job) or " ".join(job["command"][:1]) or "unnamed", [0, 0, 0])
        row[0] += job.get("bytes_read") or 0
        row[1] += job["bytes_written"] or 0
        row[2] += 1
    ranked = sorted(sums.items(), key=lambda item: -(item[1][0] + item[1][1]))
    return [(name, read, wrote, count) for name, (read, wrote, count) in ranked[:shown]]


def disk_users_line(jobs: list, now: float) -> str:
    """The status line naming the top disk users of the last hour, as `top disk users, last hour (bytes at least): type
    R read W written (N jobs), ...`; says none was recorded when no job did."""
    users = top_disk_users(jobs, now)
    if not users:
        return "top disk users, last hour: none recorded"
    return "top disk users, last hour (lower bounds): " + ", ".join(
        "%s %s read %s written (%d job%s)" % (name, byte_text(read), byte_text(wrote), count, "" if count == 1 else "s")
        for name, read, wrote, count in users)


def byte_text(count: int) -> str:
    """Bytes as GB, MB or KB with one decimal; 0 as `0 B`."""
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if count >= size:
            return "%.1f %s" % (count / size, unit)
    return "%d B" % count


def describe(job, now):
    """One line for `list`."""
    line = "%d %s %s %g cores %g GB" % (job["id"], job["state"], job["priority"], job["cores"], job["mem_gb"])
    if job["resources"]:
        line += " " + ",".join("%s=%d" % item for item in sorted(job["resources"].items()))
    if job.get("devices"):
        got = job.get("devices_granted") or {}
        line += " devices " + ",".join(("%s=%d" % (k, n)) if job["state"] == "queued" or got.get(k, 0) == n
                                       else "%s=%d of %d" % (k, got.get(k, 0), n) for k, n in sorted(job["devices"].items()))
    if job["cancel_key"]:
        line += " key=%s" % job["cancel_key"]
    if job["raised"]:
        line += " RAISED by %s" % job["raised_by"]
    if job["state"] == "queued":
        line += " queued %ds" % (now - job["queued_at"])
        if job["wait_reason"]:
            line += " | waits: " + job["wait_reason"]
    elif job["state"] == "running":
        line += " running %ds" % (now - (job["started_at"] or now))
        if job.get("devices_granted") and not job.get("pgid"):
            line += " | booting its devices"
    elif isinstance((job.get("meta") or {}).get("reused"), dict):
        reused = job["meta"]["reused"]
        line += " reused from %s at %s" % (reused.get("machine"), reused.get("finished_at"))
    else:
        line += " exit %s" % ("-" if job["exit_code"] is None else job["exit_code"])
    return line + " | " + " ".join(job["command"])[:120]


def public(store: "Store", job: dict) -> dict:
    """A job's record for `show`: the environment's names, never its values, and the log's path in the form it has."""
    shown = dict(job)
    shown["events"] = store.events(job["id"])
    shown["attempts"] = store.attempts(job["id"])
    shown["device_records"] = store.devices(job=job["id"])
    shown["folder_rows"], shown["places"] = store.folder_rows(job=job["id"]), store.places(job["id"])
    folder = Path(job["log"]).parent
    if not (folder / LOG_NAME).exists() and (folder / LOG_PACKED).exists():
        shown["log"] = str(folder / LOG_PACKED)  # the prune packed it (job_log_text reads it)
    for name in ("queued_at", "started_at", "finished_at"):
        shown[name + "_iso"] = iso(job[name])
    return shown


def lock_held(path):
    """Whether another process holds the lock file `path`. A shared probe, so it never blocks another probe, and a lock
    whose holder died is free."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def executor_running(store):
    try:
        fd = os.open(store.dir / "executor.lock", os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def parse_resource(text):
    name, _, count = text.partition("=")
    if not name or (count and not count.isdigit()):
        raise argparse.ArgumentTypeError("a resource is NAME or NAME=COUNT, not %r" % text)
    return name, int(count or 1)


def parse_device(text):
    kind, _, count = text.partition("=")
    if not job_devices.KIND_NAME.match(kind) or (count and not count.isdigit()) or count == "0":
        raise argparse.ArgumentTypeError("a device is KIND or KIND=COUNT, such as emulator or simulator=2, not %r" % text)
    if kind == job_devices.PHONE_KIND:  # a person's phone: only a program that submits through the store asks for it
        raise argparse.ArgumentTypeError("a job submitted by a command cannot ask for the phone")
    return kind, int(count or 1)


def parse_since(text: str) -> float:
    """argparse type: `list --since`, an ISO time (UTC when it names no zone) or `Nh` hours back, as epoch seconds."""
    hours = re.fullmatch(r"(\d+(?:\.\d+)?)h", text)
    if hours:
        return time.time() - float(hours.group(1)) * 3600
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("not an ISO time or Nh hours: %r" % text) from None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def add_list_filters(parser: argparse.ArgumentParser) -> None:
    """`list`'s narrowing options."""
    parser.add_argument("--key", help="only jobs whose key holds this text, such as shop#12 or a commit")
    parser.add_argument("--since", type=parse_since, metavar="TIME",
                        help="only jobs queued or finished at or after an ISO time or Nh hours back, and any not yet finished")
    parser.add_argument("--id", type=int, action="append", default=[], help="only this job (repeatable)")
    parser.add_argument("--type", help="only jobs of this meta.job_type")


def listed_jobs(store: "Store", args: argparse.Namespace) -> list:
    """The jobs `list` prints: running and queued ones, or all with --all, narrowed by --key, --since, --id and --type."""
    meta = {"job_type": args.type} if args.type else None
    states = None if args.all else ("queued", "running")
    return store.jobs(states=states, meta=meta, key=args.key, since=args.since, ids=args.id)


def parse_meta(text):
    key, sep, value = text.partition("=")
    if not key or not sep:
        raise argparse.ArgumentTypeError("meta is KEY=VALUE, not %r" % text)
    return key, value


def main(argv=None):
    parser = argparse.ArgumentParser(description="The job queue and its executor (docs/spec.md).")
    parser.add_argument("--store", type=Path, default=Path(os.environ.get(FACCI_JOB_STORE) or STORE_DIR),
                        help="the store folder (default FACCI_JOB_STORE or %s)" % STORE_DIR)
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("submit", help="queue a job: submit --priority P [needs] -- COMMAND...")
    s.add_argument("--priority", choices=PRIORITIES, help="the priority class (child when the job has a parent)")
    s.add_argument("--cores", type=float, default=1, help="declared cores (default 1)")
    s.add_argument("--mem", type=float, default=1, help="declared memory in GB (default 1)")
    s.add_argument("--resource", type=parse_resource, action="append", default=[], metavar="NAME[=COUNT]")
    s.add_argument("--device", type=parse_device, action="append", default=[], metavar="KIND[=COUNT]",
                   help="devices the executor boots for the job, such as emulator or simulator=2 (repeatable)")
    s.add_argument("--after", type=int, action="append", default=[], metavar="JOB",
                   help="a job that must succeed first (repeatable)")
    s.add_argument("--key", help="the cancel key, such as pr-12@<head>")
    s.add_argument("--parent", type=int, default=int(os.environ[FACCI_JOB_ID]) if os.environ.get(
        FACCI_JOB_ID, "").isdigit() else None, help="the parent job (default FACCI_JOB_ID, set inside a job)")
    s.add_argument("--submitter", help="who submits (default from the environment)")
    s.add_argument("--cwd", help="the working directory (default this one)")
    s.add_argument("--meta", type=parse_meta, action="append", default=[], metavar="KEY=VALUE",
                   help="a tag kept with the job, such as job_type=backend (repeatable)")
    s.add_argument("--raise", dest="raised", action="store_true",
                   help="raise the job: it starts ahead of the unraised ones of its place in the order")
    s.add_argument("--ticket", help="the ticket or PR the job works for, written owner/repo#N, kept and shown (a "
                                    "child takes its parent's)")
    job_options.add_caller_options(s)
    s.add_argument("--wait", action="store_true", help="stream the log and exit with the job's exit code")
    s.add_argument("argv", nargs=argparse.REMAINDER, help="-- then the command")
    ls = sub.add_parser("list", help="running jobs, then queued ones in start order with their reasons")
    ls.add_argument("--all", action="store_true", help="every job, finished ones too")
    ls.add_argument("--json", action="store_true")
    add_list_filters(ls)
    sh = sub.add_parser("show", help="one job's record, events and attempts")
    sh.add_argument("id", type=int)
    sh.add_argument("--json", action="store_true")
    c = sub.add_parser("cancel", help="cancel a job, or every queued and running job of a cancel key")
    c.add_argument("id", type=int, nargs="?")
    c.add_argument("--key")
    for name, text in (("pause", "start no queued job until `resume`; running ones go on"), ("resume", "start queued jobs again")):
        m = sub.add_parser(name, help=text)
        m.add_argument("--by", default=os.environ.get("USER") or "owner", help="who asks (default $USER)")
    f = sub.add_parser("free", help="delete one finished job's own temporary and output folders")
    f.add_argument("id", type=int)
    h = sub.add_parser("holds", help="what the executor's folders hold, largest first")
    h.add_argument("--json", action="store_true")
    for name, text in (("raise", "raise a job ahead of the unraised ones of its place"), ("lower", "lower a raised job back to normal")):
        m = sub.add_parser(name, help=text)
        m.add_argument("id", type=int)
        m.add_argument("--by", default=os.environ.get("USER") or "owner", help="who marks it (default $USER)")
    d = sub.add_parser("devices", help="devices up for jobs, and what each kind measured while up")
    d.add_argument("--json", action="store_true")
    e = sub.add_parser("executor", help="run the executor loop on the store")
    e.add_argument("--once", action="store_true", help="one pass, then exit")
    e.add_argument("--load", type=Path, default=LOAD_PATH, help="the load sampler's file (default %s)" % LOAD_PATH)
    e.add_argument("--schedule", type=Path, help="a schedule file whose due entries each pass submits (job_schedule.py)")
    e.add_argument("--on-finish", nargs="+", metavar="ARG", help="a command started, one at a time and never waited "
                   "for, after a pass that finds a job ended since its last start; give it last")
    e.add_argument("--on-finish-log", type=Path, help="the file the on-finish command's output is appended to")
    v = sub.add_parser("supervise", help=argparse.SUPPRESS)
    v.add_argument("id", type=int)
    v.add_argument("attempt", type=int)
    v.add_argument("--devices", type=json.loads, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        return command(parser, args, Store(args.store, keep=args.command in ('executor', 'supervise')))  # the two long-lived callers keep a connection
    except StoreError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


def print_list(store: "Store", jobs: list, now: float) -> None:
    """`list`'s lines: one for each job, then the top disk users of the last hour."""
    for job in jobs:
        print(describe(job, now))
    with contextlib.suppress(sqlite3.Error, OSError):
        print(disk_users_line(store.disk_rows(now - DISK_USERS_SECONDS), now))


def mark_command(args: argparse.Namespace, store: "Store") -> int:
    """`raise` and `lower` of one job: 0 marked, 1 a refused mark (Store.mark)."""
    try:
        store.mark(args.command == "raise", args.id, by=args.by)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    print("%sd job %d" % (args.command, args.id))
    return 0


def folder_line(row: dict) -> str:
    """One line for `holds`."""
    return "%s %s | %s" % (byte_text(row["bytes"] or 0), row.get("title") or row["kind"], row["path"])


def folder_command(args: argparse.Namespace, store: "Store") -> int:
    """`free` and `holds`: exit 1 with the reason when the job's folders cannot go."""
    if args.command == "holds":
        rows = folders.holds(store)
        print(json.dumps(rows, indent=1) if args.json else "\n".join(map(folder_line, rows)) or "nothing is held")
        return 0
    try:
        freed = folders.free(store, args.id)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    print("job %d: %s freed" % (args.id, byte_text(freed)))
    return 0


def command(parser, args, store):
    """One subcommand of main()."""
    if args.command == "submit":
        argv_ = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv_:
            parser.error("submit needs -- COMMAND")
        submitter = args.submitter or ("job %s" % os.environ[FACCI_JOB_ID] if os.environ.get(FACCI_JOB_ID) else "session")
        given = job_options.caller_fields(args, os.environ, args.cwd or os.getcwd(), lambda text: print(text, file=sys.stderr))
        try:
            number = store.submit(argv_, type=args.type_name, **given, priority=args.priority, cores=args.cores, mem_gb=args.mem,
                                  resources=dict(args.resource), after=args.after, cancel_key=args.key,
                                  parent=args.parent, submitter=submitter, cwd=args.cwd, env=session_env(), meta=dict(args.meta),
                                  devices=dict(args.device), ticket=args.ticket, raised=args.raised)
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        job = store.job(number)
        print("job %d queued (%s, %g cores, %g GB)" % (number, job["priority"], job["cores"], job["mem_gb"]),
              file=sys.stderr if args.wait else sys.stdout, flush=True)
        if not executor_running(store):
            print("warning: no executor runs on %s; the job starts when one does" % store.dir, file=sys.stderr)
        if not args.wait:
            return 0
        code = wait_for(store, number, log=sys.stdout.buffer)
        job = store.job(number)
        print("job %d %s, exit %s" % (number, job["state"], job["exit_code"]), file=sys.stderr)
        return code
    if args.command == "list":
        now = time.time()
        jobs = list_order(listed_jobs(store, args))
        if args.json:
            print(json.dumps([public(store, j) for j in jobs], indent=1))
            return 0
        if not executor_running(store):
            print("warning: no executor runs on %s; reasons are from its last pass" % store.dir)
        print_list(store, jobs, now)
        return 0
    if args.command == "show":
        job = store.job(args.id)
        if job is None:
            print("error: no job %d" % args.id, file=sys.stderr)
            return 1
        shown = public(store, job)
        if args.json:
            print(json.dumps(shown, indent=1))
        else:
            for key in sorted(shown):
                print("%s: %s" % (key, json.dumps(shown[key])))
        return 0
    if args.command == "cancel":
        if (args.id is None) == (args.key is None):
            parser.error("cancel takes a job id or --key")
        counts = store.cancel(key=args.key, job_id=args.id, by=PERSON)
        print("cancelled %d queued, ending %d running" % (counts["queued"], counts["running"]))
        return 0
    if args.command in ("pause", "resume"):
        (store.pause if args.command == "pause" else store.resume)(args.by)
        print("new jobs are paused" if args.command == "pause" else "queued jobs start again")
        return 0
    if args.command in ("free", "holds"):
        return folder_command(args, store)
    if args.command in ("raise", "lower"):
        return mark_command(args, store)
    if args.command == "executor":
        try:
            import job_schedule
            executor = Executor(store, load_path=args.load, on_finish=args.on_finish, on_finish_log=args.on_finish_log,
                                disk_free=data_volume_free, schedule_path=args.schedule)
            # the schedule is read again whenever its file changes, so a hold set or released there needs no restart
            schedule = (job_schedule.Schedule.from_file(store, args.schedule)
                        if args.schedule is not None else None)
            executor.tick = schedule.sweep if schedule is not None else None
        except ExecutorBusy as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 1
        if args.once:
            executor.pass_once()
            executor.close()
            return 0
        executor.run()
        return 0
    if args.command == "devices":
        live, figures = store.devices(live=True), store.device_figures()
        if args.json:
            print(json.dumps({"up": live, "measured": figures}, indent=1))
            return 0
        for row in live:
            print("%s %s %s for job %d since %s" % (row["kind"], row["name"], row["state"], row["job"],
                                                    iso(row["up_at"] or row["booting_at"])))
        for kind, figure in figures.items():
            print("%s: %d measured, peak %g GB (mean %g GB), %s cores while up" % (
                kind, figure["devices"], figure["peak_mem_gb"], figure["mean_peak_mem_gb"],
                "-" if figure["cores"] is None else "%g" % figure["cores"]))
        return 0
    if args.command == "supervise":
        return supervise(store, args.id, args.attempt, devices=args.devices)
    return 2


if __name__ == "__main__":
    sys.exit(main())
