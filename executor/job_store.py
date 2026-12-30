"""The job store: one SQLite file in write-ahead mode (`jobs.sqlite`) with the jobs, their attempts, events, devices and
folders, and the settings files beside it (docs/spec.md, Folders on disk). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import job_devices
import job_options
import paths
import project
from hooks import asked
from host_budget import PRIORITIES, RANK, Budget, apply_device_changes, check_device_changes, host_memory_gb, iso
from job_env import FACCI_HELPER_RUN
from job_needs import IDLE_NOTE, NEED_DAYS, job_type, measured_needs
from job_notes import DECISION_KEY, Decision

STORE_DIR = paths.data_folder()
HELPER_RUN_ENV = FACCI_HELPER_RUN  # set for a test run, which never opens the default store for writing
FINISHED = frozenset({"succeeded", "failed", "cancelled", "lost"})
CPU_TARGET_MIN_PCT, CPU_TARGET_MAX_PCT = 1, 150  # the CPU target's bounds, percent of the cores; above 100 jobs count up to that share
DISK_BOUND_MIN_XFRS, DISK_BOUND_MAX_XFRS = 1000, 50000  # the bounds a budget change sets the line within
WAITER_FILE = "waiter"
READ_TIMEOUT_SECONDS = 2  # a reader's wait for a lock
SETUP_SECONDS = 30  # how long a new store file's set-up retries a locked answer
MEM_LINE_MIN_GB = 4  # a memory line below this starts almost nothing: one test run declares 1 GB and a build 6 GB


def write_owner_json(path: Path, body: dict) -> None:
    """Write `body` to `path` through a temporary file and a rename, owner-only like the rest of the store, so a
    reader never sees half of it."""
    temp = path.with_name(path.name + ".tmp")
    with private_files():
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(body))
    os.replace(temp, path)


SAMPLE_VERSION = 3  # JobSample.blank() writes it as `v`; a sample without it is an older one
ADMISSION_EVENT = "admission"  # a start's event of what admission counted

# The executor's own schema, which starts empty (docs/spec.md, Folders on disk): a file with another version is refused.
# Nothing reads or writes the `ticket_marks` table; it stays so that every file of this version is alike.
SCHEMA_VERSION = 1001  # it starts above the versions of an earlier executor, which would take a file of a lower one as its own
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command TEXT NOT NULL, cwd TEXT NOT NULL, env TEXT NOT NULL,
  priority TEXT NOT NULL, cores REAL NOT NULL, mem_gb REAL NOT NULL, resources TEXT NOT NULL, after TEXT NOT NULL,
  cancel_key TEXT, submitter TEXT NOT NULL, parent INTEGER, machine TEXT NOT NULL,
  state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
  queued_at REAL NOT NULL, started_at REAL, finished_at REAL,
  exit_code INTEGER, cpu_seconds REAL, peak_mem_gb REAL,
  wait_kind TEXT, wait_reason TEXT, pid INTEGER, pgid INTEGER,
  cancel_requested INTEGER NOT NULL DEFAULT 0, requeue_requested INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}',
  devices TEXT NOT NULL DEFAULT '{}', devices_granted TEXT NOT NULL DEFAULT '{}', fallback_since REAL, launched_at REAL,
  ticket TEXT, raised INTEGER, raised_by TEXT, raised_at REAL,
  time_limit REAL, latest_start REAL, bytes_written INTEGER, bytes_read INTEGER,
  type TEXT, resource_key TEXT, project TEXT, project_root TEXT, added_by TEXT NOT NULL, labels TEXT NOT NULL DEFAULT '[]',
  folders TEXT NOT NULL DEFAULT '{}', watch INTEGER NOT NULL DEFAULT 1, watched TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS jobs_ticket ON jobs(ticket);
CREATE TABLE IF NOT EXISTS ticket_marks (
  ticket TEXT PRIMARY KEY, raised INTEGER NOT NULL, by TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_cancel_key ON jobs(cancel_key);
CREATE TABLE IF NOT EXISTS attempts (
  job INTEGER NOT NULL, attempt INTEGER NOT NULL, started_at REAL, finished_at REAL, outcome TEXT NOT NULL,
  exit_code INTEGER, cpu_seconds REAL, peak_mem_gb REAL, PRIMARY KEY (job, attempt));
CREATE TABLE IF NOT EXISTS attempt_bytes (job INTEGER NOT NULL, attempt INTEGER NOT NULL, bytes_written INTEGER,
  PRIMARY KEY (job, attempt));
CREATE TABLE IF NOT EXISTS attempt_reads (job INTEGER NOT NULL, attempt INTEGER NOT NULL, bytes_read INTEGER,
  PRIMARY KEY (job, attempt));
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS events_job ON events(job);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL, attempt INTEGER NOT NULL, kind TEXT NOT NULL,
  name TEXT NOT NULL, ident TEXT, state TEXT NOT NULL, booting_at REAL NOT NULL, up_at REAL, down_at REAL,
  peak_mem_gb REAL, cpu_seconds REAL, detail TEXT);
CREATE INDEX IF NOT EXISTS devices_job ON devices(job);
CREATE INDEX IF NOT EXISTS devices_state ON devices(state);
CREATE TABLE IF NOT EXISTS folders (
  path TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT, project TEXT, project_root TEXT, shared INTEGER NOT NULL,
  bytes INTEGER, measured_at REAL, used_at REAL NOT NULL, delete_at REAL, freed_at REAL);
CREATE TABLE IF NOT EXISTS job_folders (job INTEGER NOT NULL, path TEXT NOT NULL, PRIMARY KEY (job, path));
CREATE TABLE IF NOT EXISTS places (job INTEGER NOT NULL, place TEXT NOT NULL, PRIMARY KEY (job, place));
CREATE TABLE IF NOT EXISTS unwatched_types (type TEXT PRIMARY KEY, reason TEXT NOT NULL, job INTEGER, at REAL NOT NULL)
"""
JSON_FIELDS = ("command", "resources", "after", "meta", "devices", "devices_granted", "added_by", "labels", "folders")

# What a list of many jobs reads of each: `Store.light` gives these fields and `command` only for a job that names no type.
LIGHT_COLUMNS = ("id", "attempt", "state", "queued_at", "started_at", "launched_at", "finished_at", "cores", "mem_gb", "cpu_seconds",
                 "peak_mem_gb", "ticket", "meta", "devices", "devices_granted", "resources", "type", "resource_key", "project")
LIGHT_JSON_FIELDS = ("meta", "devices", "devices_granted", "resources")
LIGHT_SELECT = "SELECT %s FROM jobs" % ", ".join(LIGHT_COLUMNS)
PENDING_REASON = "waiting for the executor's next pass"
PENDING_KIND = "pending"
PAUSE_FILE = "pause.json"  # in the store while new jobs are paused: who paused them and when
TICKET_FORM = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]{0,8}")


def check_ticket(ticket):
    """The one form of a ticket or PR name, `owner/repo#N` (a PR is named by its ticket); else ValueError."""
    if not isinstance(ticket, str) or not TICKET_FORM.fullmatch(ticket):
        raise ValueError("a ticket is written owner/repo#N, such as owner/repo#12, not %r" % (ticket,))
    return ticket


class StoreError(Exception):
    """The store folder or its file cannot be used (a dangling symlink, a file in its place, a newer schema)."""


@contextlib.contextmanager
def private_files():
    """Create files and folders readable by their owner only (umask 077), as a job's environment is stored with it."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


STORE_RETRY_SECONDS = 60


def retrying(call, *args, seconds=None, **kwargs):
    """`call` retried on an SQLite error for up to `seconds` (STORE_RETRY_SECONDS), so a supervisor outlives a
    transiently locked store."""
    end = time.monotonic() + (STORE_RETRY_SECONDS if seconds is None else seconds)
    while True:
        try:
            return call(*args, **kwargs)
        except sqlite3.Error:
            if time.monotonic() >= end:
                raise
            time.sleep(0.5)


# A caller may hand submit, rerun and note_running a Decision: a reason code of its own, the rule that decided and the facts
# it read. The store keeps it as one `decision` event of the job, and the newest one's short form in the job's meta under
# DECISION_KEY. No rule of the executor reads it.
DECISION_EVENT = "decision"  # the events row's kind


class Store:
    """The job store in one folder: jobs.sqlite, locks/, logs/, budget.json and journal.jsonl."""

    def __init__(self, folder=None, clock=time.time, readonly=False, keep=False):
        """`readonly` makes a reader (the page): it opens the existing file query-only (a last-closing reader may checkpoint the WAL into it), never creates it, answers
        StoreError for a missing store or one whose schema version is not SCHEMA_VERSION, and waits at most
        READ_TIMEOUT_SECONDS for a lock. Its write methods raise StoreError. `keep` holds one connection
        per thread until close(); without it a call closes its connection at its end, so a dropped Store or an ended thread
        leaves no open file waiting for the cyclic gc."""
        self.keep = keep
        self.readonly = readonly
        self.dir = Path(STORE_DIR if folder is None else folder)
        self.db_path = self.dir / "jobs.sqlite"
        self.locks = self.dir / "locks"
        self.logs = self.dir / "logs"
        self.journal_path = self.dir / "journal.jsonl"
        self.clock = clock
        self.local = threading.local()  # with `keep`, this thread's connection, kept so a call rebuilds no -shm

    # --- connection --------------------------------------------------------------------

    def make_dir(self, path):
        """Create a store folder owner-only; StoreError when the path cannot be one (a dangling symlink, a file)."""
        try:
            with private_files():
                Path(path).mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError, PermissionError) as exc:
            raise StoreError("the store folder %s cannot be used: %s" % (self.dir, exc)) from None

    def connect_readonly(self):
        if not self.db_path.exists():
            raise StoreError("no job store at %s" % self.dir)
        try:
            # mode=rw never creates the file, and unlike mode=ro it may create the WAL side files, which are absent
            # whenever no writer holds the store open; query_only keeps it from changing a job.
            con = sqlite3.connect("file:%s?mode=rw" % urllib.parse.quote(str(self.db_path)), uri=True,
                                  timeout=READ_TIMEOUT_SECONDS, isolation_level=None)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            version = con.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.OperationalError as exc:
            raise StoreError("the store file %s cannot be read: %s" % (self.db_path, exc)) from None
        if version != SCHEMA_VERSION:
            con.close()
            raise StoreError("the store %s has schema version %d; this code reads %d" % (self.db_path, version, SCHEMA_VERSION))
        return con

    def connect(self):
        """This thread's connection: with `keep`, opened on its first call and kept until close(); else a new one, closed by the call's end."""
        if not self.keep:
            return self.open()
        con = getattr(self.local, "con", None)
        if con is None:
            con = self.local.con = self.open()
        return con

    def close(self):
        """Close the calling thread's connection; its next call opens a new one."""
        con = getattr(self.local, "con", None)
        if con is not None:
            self.local.con = None
            con.close()

    def open(self):
        if self.readonly:
            return self.connect_readonly()
        if os.environ.get(HELPER_RUN_ENV) and self.dir.resolve() == Path(STORE_DIR).resolve():
            raise StoreError("a helper test run opens the default store %s; give the test a folder of its own (the run sets "
                             "FACCI_JOB_STORE for each module)" % self.dir)
        self.make_dir(self.dir)
        try:
            with private_files():
                con = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
                con.row_factory = sqlite3.Row
                con.execute("PRAGMA busy_timeout=30000")
                con.execute("PRAGMA secure_delete=ON")  # a cleared environment leaves no bytes in jobs.sqlite
                con.execute("PRAGMA temp_store=MEMORY")  # a large ORDER BY spilled to temp files, GBs an hour
                if not self.ready:
                    self.set_up(con)
        except sqlite3.OperationalError as exc:
            if "unable to open" in str(exc):
                raise StoreError("the store file %s cannot be opened: %s" % (self.db_path, exc)) from None
            raise
        return con

    ready = False

    def set_up(self, con):
        """Switch the file to write-ahead mode and create a new one's tables, once per Store. The mode switch
        can answer "database is locked" at once, without the busy timeout, while another process opens the same new
        file (seen with a submit beside a starting executor), so a locked answer is retried for
        SETUP_SECONDS."""
        end = time.monotonic() + SETUP_SECONDS
        while True:
            try:
                if con.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                    con.execute("PRAGMA journal_mode=WAL")
                self.create_tables(con)
                break
            except sqlite3.OperationalError as exc:
                with contextlib.suppress(sqlite3.Error):
                    con.execute("ROLLBACK")
                if "locked" not in str(exc) or time.monotonic() >= end:
                    con.close()
                    raise
                time.sleep(0.05)
            except StoreError:  # a refusal (another schema) leaves no open connection behind
                con.close()
                raise
        with contextlib.suppress(OSError):
            os.chmod(self.db_path, 0o600)
        self.ready = True

    def create_tables(self, con):
        """Create an empty file's tables in one transaction; StoreError for a file that holds another schema. A store already
        at SCHEMA_VERSION is only read, so a reader never queues behind a writer."""
        if con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return
        con.execute("BEGIN IMMEDIATE")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION and (version or con.execute("SELECT 1 FROM sqlite_master").fetchone()):
            con.execute("ROLLBACK")
            raise StoreError("the store %s has schema version %d; this code reads %d and migrates none"
                             % (self.db_path, version, SCHEMA_VERSION))
        for statement in SCHEMA.split(";"):
            con.execute(statement)
        con.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
        con.execute("COMMIT")

    @contextlib.contextmanager
    def transaction(self):
        if self.readonly:
            raise StoreError("the store %s is open read-only" % self.dir)
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            if not self.keep:
                con.close()
            elif con.in_transaction:  # a failed COMMIT or ROLLBACK: closing rolls it back and frees the write lock
                self.close()

    @contextlib.contextmanager
    def reading(self):
        con = self.connect()
        try:
            yield con
        finally:
            if not self.keep:
                con.close()

    def record(self, row):
        """A public job record: every column but the environment, whose names are `env_keys`."""
        job = dict(row)
        job["env_keys"] = sorted(json.loads(job.pop("env")))
        for name in JSON_FIELDS:
            job[name] = json.loads(job[name])
        job["after"] = [int(n) for n in job["after"]]
        for name in ("cores", "mem_gb"):
            job[name] = int(job[name]) if float(job[name]).is_integer() else job[name]
        job["watch"] = bool(job["watch"])
        job["raised_own"] = None if job["raised"] is None else bool(job["raised"])
        job["raised"] = bool(job["raised_own"])  # effective once resolve() has read the parent
        folder = self.log_folder(job["id"])
        job["log"], job["artifacts"] = str(folder / "log"), str(folder / "artifacts")
        return job

    def light(self, con, rows):
        """The records of `rows` (read with LIGHT_COLUMNS) for a list of many jobs: each LIGHT_COLUMNS field as `record` gives
        it, and no `command`, `env`, `after`, `raised` or log paths. A job that names no type or name (`meta`) is named by its
        command's first word, so the command of those jobs alone is read, by id. The large columns stay
        unread: `command` holds about 4 KB per job."""
        out = []
        for row in rows:
            job = dict(row)
            for name in LIGHT_JSON_FIELDS:
                job[name] = json.loads(job[name])
            for name in ("cores", "mem_gb"):
                job[name] = int(job[name]) if float(job[name]).is_integer() else job[name]
            out.append(job)
        unnamed = [j for j in out if job_type(j) is None and not any(isinstance((j["meta"] or {}).get(k), str) and j["meta"][k] for k in ("name", "type"))]
        for start in range(0, len(unnamed), 500):
            chunk = unnamed[start:start + 500]
            found = dict(con.execute("SELECT id, command FROM jobs WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                                     [j["id"] for j in chunk]).fetchall())
            for job in chunk:
                job["command"] = json.loads(found[job["id"]])
        return out

    def resolve(self, con: sqlite3.Connection, records: List[dict]) -> List[dict]:
        """Give each record its effective raised mark, who set it and when: its own (1 raised, 0 lowered), else, for a child,
        its parent's."""
        by_id = {r["id"]: r for r in records}
        for number in {r["parent"] for r in records if r["parent"] is not None} - set(by_id):
            row = con.execute("SELECT * FROM jobs WHERE id = ?", (number,)).fetchone()
            if row is not None:
                by_id[number] = dict(row, raised_own=None if row["raised"] is None else bool(row["raised"]))

        def own(r):
            return None if r["raised_own"] is None else (bool(r["raised_own"]), r["raised_by"], r["raised_at"])

        found = {r["id"]: own(r) or (own(by_id[r["parent"]]) if r["parent"] in by_id else None) for r in records}
        for r in records:
            r["raised"], r["raised_by"], r["raised_at"] = found[r["id"]] or (False, None, None)
        return records

    def event(self, con, number, kind, detail=None):
        con.execute("INSERT INTO events (job, at, kind, detail) VALUES (?, ?, ?, ?)",
                    (number, self.clock(), kind, detail))

    def decide(self, con: sqlite3.Connection, number: int, record: Optional[Decision]) -> Optional[int]:
        """Write the caller's note `record` on job `number` in the caller's transaction: a DECISION_EVENT event holding it
        as JSON, and its short form on the job (`meta.decision`: reason, entry, matched and the event's id). Returns the
        event's id; None, and anything that is no Decision, writes nothing."""
        if not isinstance(record, dict) or "::" not in str(record.get("rule")) or not record.get("reason"):
            return None
        cursor = con.execute("INSERT INTO events (job, at, kind, detail) VALUES (?, ?, ?, ?)",
                             (int(number), self.clock(), DECISION_EVENT, json.dumps(record, sort_keys=True)))
        short = {"reason": record["reason"], "entry": record.get("entry") or None, "matched": record.get("matched"), "record": cursor.lastrowid}
        con.execute("UPDATE jobs SET meta = json_set(meta, '$.%s', json(?)) WHERE id = ?" % DECISION_KEY,
                    (json.dumps(short), int(number)))
        return cursor.lastrowid

    def journal(self, event, **fields):
        """One line in journal.jsonl; an unwritable journal is one warning, and the job's record still stands."""
        try:
            self.make_dir(self.dir)
            with private_files(), open(self.journal_path, "a") as handle:
                handle.write(json.dumps(dict({"at": iso(self.clock()), "event": event}, **fields), sort_keys=True) + "\n")
        except (OSError, StoreError) as exc:
            print("job-executor: warning: journal not written (%s)" % exc, file=sys.stderr)

    def budget(self) -> Budget:
        """The host budget: Budget's defaults with budget.json's valid fields over them."""
        budget = Budget()
        try:
            data = json.loads((self.dir / "budget.json").read_text())
        except FileNotFoundError:
            return budget
        except (OSError, ValueError) as exc:
            print("job-executor: warning: budget.json unreadable (%s); the defaults apply" % exc, file=sys.stderr)
            return budget
        for name in ("cpu_count", "cpu_target_pct", "disk_bound_xfrs", "target_line_gb", "stop_line_gb"):
            value = data.get(name) if isinstance(data, dict) else None
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 \
                    and (name != "cpu_target_pct" or CPU_TARGET_MIN_PCT <= value <= CPU_TARGET_MAX_PCT):
                setattr(budget, name, value)
        if isinstance(data, dict) and isinstance(data.get("resources"), dict):
            budget.resources.update({k: v for k, v in data["resources"].items() if isinstance(v, int) and v >= 0})
        if isinstance(data, dict) and "devices" in data:
            budget.devices = job_devices.kinds(data["devices"])
        if isinstance(data, dict) and isinstance(data.get("measured_needs"), bool):
            budget.measured_needs = data["measured_needs"]
        return budget

    def set_resource(self, name, count):
        """Write one named resource's count into budget.json, keeping its other fields; the next pass admits by it. The
        file is replaced whole, owner-only. Returns the count before (Budget.count). ValueError for a bad name or
        count, or a budget.json that is not a JSON object."""
        if not (isinstance(name, str) and name and isinstance(count, int) and not isinstance(count, bool)
                and count >= 0):
            raise ValueError("a named resource needs a name and a count of 0 or more, not %r=%r" % (name, count))
        path = self.dir / "budget.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("budget.json is not a JSON object; fix it by hand")
        previous = self.budget().count(name)
        resources = data.get("resources") if isinstance(data.get("resources"), dict) else {}
        data["resources"] = dict(resources, **{name: count})
        self.make_dir(self.dir)
        tmp = path.with_name(".budget.json.%d" % os.getpid())
        with private_files():
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        tmp.replace(path)
        return previous

    BUDGET_FIELDS = ("cpu_target_pct", "disk_bound_xfrs", "target_line_gb", "stop_line_gb", "measured_needs", "devices")

    def set_budget(self, changes: dict, by: str = "owner") -> dict:
        """The page's settings: `changes` is {field: number} for any of BUDGET_FIELDS (the CPU target in
        percent, the disk line in disk transfers a second from DISK_BOUND_MIN_XFRS to DISK_BOUND_MAX_XFRS, the two memory lines in GB). Every value is checked before anything is written: the CPU
        target is from CPU_TARGET_MIN_PCT to CPU_TARGET_MAX_PCT percent, a memory line is from MEM_LINE_MIN_GB to the host's memory (host_memory_gb), and the stop line is above the target line (as they will stand after
        the change). The file is replaced whole (as set_resource
        does), the next admission pass reads it, and the change is one `budget-change` journal line naming `by` with the
        values before and after. `measured_needs` is true or false. `devices` is {kind: {count?, cores?, mem_gb?}} for the
        kinds the budget knows (check_device_changes); each changed figure is a `devices.<kind>.<figure>` entry in the same journal line.
        Returns {field: [before, after]} for the fields
        that changed. ValueError for a bad field or value, an empty change, or a budget.json that is not a JSON object."""
        if not isinstance(changes, dict) or not changes or not set(changes) <= set(self.BUDGET_FIELDS):
            raise ValueError("a budget change names one or more of %s" % ", ".join(self.BUDGET_FIELDS))
        if "measured_needs" in changes and not isinstance(changes["measured_needs"], bool):
            raise ValueError("measured needs is true or false, not %r" % (changes["measured_needs"],))
        for name, value in changes.items():
            if name in ("measured_needs", "devices"):
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
                raise ValueError("%s is a number, not %r" % (name, value))
        if "cpu_target_pct" in changes and not CPU_TARGET_MIN_PCT <= changes["cpu_target_pct"] <= CPU_TARGET_MAX_PCT:
            raise ValueError("the CPU target is at least %d and at most %d percent of the cores, not %r"
                             % (CPU_TARGET_MIN_PCT, CPU_TARGET_MAX_PCT, changes["cpu_target_pct"]))
        if "disk_bound_xfrs" in changes and not DISK_BOUND_MIN_XFRS <= changes["disk_bound_xfrs"] <= DISK_BOUND_MAX_XFRS:
            raise ValueError("the disk line is at least %d and at most %d disk transfers a second, not %r"
                             % (DISK_BOUND_MIN_XFRS, DISK_BOUND_MAX_XFRS, changes["disk_bound_xfrs"]))
        before = self.budget()
        target = changes.get("target_line_gb", before.target_line_gb)
        stop = changes.get("stop_line_gb", before.stop_line_gb)
        host_gb = host_memory_gb()
        devices = check_device_changes(changes["devices"], before.devices, before.cpu_count, host_gb) if "devices" in changes else {}
        for name, line in (("target", target), ("stop", stop)):
            if line < MEM_LINE_MIN_GB:
                raise ValueError("the %s line is at least %s GB (a lower line starts nothing), not %s" % (name, MEM_LINE_MIN_GB, line))
            if host_gb is not None and line > host_gb:
                raise ValueError("the %s line is at most the host's memory, %s GB (a higher line switches the guard off), not %s" % (name, host_gb, line))
        if stop <= target:
            raise ValueError("the stop line (%s GB) is above the target line (%s GB)" % (stop, target))
        path = self.dir / "budget.json"
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("budget.json is not a JSON object; fix it by hand")
        done, now = {}, {"cpu_target_pct": before.cpu_target_pct, "disk_bound_xfrs": before.disk_bound_xfrs, "target_line_gb": before.target_line_gb,
                         "stop_line_gb": before.stop_line_gb, "measured_needs": before.measured_needs}
        for name, value in changes.items():
            if name == "devices":
                done.update(apply_device_changes(data, devices, before.devices))
            else:
                data[name] = value
            if name != "devices" and now[name] != value:
                done[name] = [now[name], value]
        self.make_dir(self.dir)
        tmp = path.with_name(".budget.json.%d" % os.getpid())
        with private_files():
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        tmp.replace(path)
        if done:
            self.journal("budget-change", by=by, changes=done)
        return done

    # --- submitters' side ----------------------------------------------------------------

    def submit(self, command, *, priority=None, cores=1, mem_gb=1, resources=None, after=(), cancel_key=None,
               parent=None, submitter="session", cwd=None, env=None, meta=None, reused=None, devices=None, ticket=None,
               raised=False, time_limit=None, latest_start=None, queued_at=None, type=None, resource_key=None,
               added_by=None, labels=None, folders=None, watch=True):
        """Queue a job and return its id. `command` is an argv list; `env` defaults to this process's environment and
        `cwd` to its working directory; `meta` is a JSON object the store keeps for the submitter (job type, repo, PR
        head, schedule entry); `devices` maps a device kind to how many the job needs booted (job_devices). A job with a
        `parent` is a child: its class is the highest of the one given, `child` and its parent's, so started work
        finishes first; its parent must be a root job.
        `ticket` names the ticket or PR the job works for, written `owner/repo#N` (a child takes its parent's by
        default): a label the store keeps and shows, which no rule reads. The job is raised when `raised` is true, or when its
        parent is; `raised` records the submitter as who raised it. `time_limit` (seconds) ends an attempt that
        runs longer: its group is killed and the job fails with that reason. `latest_start` (epoch seconds) is the time
        after which the job starts without the CPU test. Raises ValueError for a job the store
        cannot run. `queued_at` (epoch seconds, not in the future) places the job in the queue as if it had waited since then:
        a job that replaces a dropped one keeps its place in line.

        `reused`, a JSON object naming the result that satisfies the job (its machine and time), records
        the job as succeeded in the same transaction, never started, with `meta["reused"]` set and a `reused` event:
        the executor never sees it queued, so it never runs. A Decision in `meta[DECISION_KEY]` is written as the job's
        note in that transaction (Store.decide).

        `type`, `resource_key`, `added_by`, `labels`, `folders` and `watch` are the caller's words on the job (docs/spec.md, Job
        record), kept as given; the type is by default what `meta` names (job_type). The project is found from `cwd`."""
        command = [str(part) for part in command]
        if not command:
            raise ValueError("a job needs a command")
        if queued_at is not None and not (isinstance(queued_at, (int, float)) and not isinstance(queued_at, bool)
                                          and 0 < queued_at <= self.clock()):
            raise ValueError("queued_at must be a time in the past, not %r" % (queued_at,))
        for name, value in (("time_limit", time_limit), ("latest_start", latest_start)):
            if value is not None and not (isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0):
                raise ValueError("%s must be a positive number, not %r" % (name, value))
        if ticket is not None:
            ticket = check_ticket(ticket)
        if priority is None and parent is not None:
            priority = "child"
        if meta is None:
            meta = {}
        if not isinstance(meta, dict):
            raise ValueError("meta must be a JSON object, not %r" % (meta,))
        if reused is not None:
            if not isinstance(reused, dict):
                raise ValueError("reused must be a JSON object, not %r" % (reused,))
            if after:
                raise ValueError("a reused job comes after no job: it is recorded finished")
            meta = dict(meta, reused=reused)
            env = {}
        record = (meta := dict(meta)).pop(DECISION_KEY, None)  # the caller's note this submit writes
        if type is not None:
            meta["type"] = type
        type = job_type({"meta": meta})
        cwd = str(cwd or os.getcwd())
        copy = asked(lambda text: print("job-executor: " + text, file=sys.stderr, flush=True), project.Project(None, None), project.of, cwd)
        if priority not in RANK:
            raise ValueError("priority class must be one of %s, not %r" % (", ".join(PRIORITIES), priority))
        if not (isinstance(cores, (int, float)) and cores >= 0):
            raise ValueError("cores must be 0 or more, not %r" % (cores,))
        if not (isinstance(mem_gb, (int, float)) and mem_gb >= 0):
            raise ValueError("memory must be 0 GB or more, not %r" % (mem_gb,))
        resources = dict(resources or {})
        if not all(isinstance(k, str) and k and isinstance(v, int) and v >= 1 for k, v in resources.items()):
            raise ValueError("each named resource needs a name and a count of 1 or more: %r" % (resources,))
        devices = dict(devices or {})
        if not all(isinstance(k, str) and job_devices.KIND_NAME.match(k) and isinstance(v, int) and v >= 1
                   for k, v in devices.items()):
            raise ValueError("each device needs a kind (lower-case letters and digits) and a count of 1 or more: %r"
                             % (devices,))
        after = [int(n) for n in after]
        with self.transaction() as con:
            for number in after + ([int(parent)] if parent is not None else []):
                if con.execute("SELECT 1 FROM jobs WHERE id = ?", (number,)).fetchone() is None:
                    raise ValueError("no job %d in the store" % number)
            if parent is not None:
                row = con.execute("SELECT parent, priority, ticket FROM jobs WHERE id = ?", (int(parent),)).fetchone()
                if row["parent"] is not None:
                    raise ValueError("job %d is itself a child; nesting stops at two levels" % int(parent))
                priority = min((priority, "child", row["priority"]), key=RANK.__getitem__)
                if ticket is None:
                    ticket = row["ticket"]
            meta = json.dumps(meta)
            cursor = con.execute(
                "INSERT INTO jobs (command, cwd, env, priority, cores, mem_gb, resources, after, cancel_key, submitter,"
                " parent, machine, state, queued_at, wait_kind, wait_reason, meta, devices, ticket, raised, raised_by,"
                " raised_at, time_limit, latest_start, type, resource_key, project, project_root, added_by, labels, folders, watch)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (json.dumps(command), cwd, json.dumps(dict(os.environ if env is None else env)),
                 priority, cores, mem_gb, json.dumps(resources), json.dumps(after), cancel_key, submitter,
                 None if parent is None else int(parent), socket.gethostname(),
                 self.clock() if queued_at is None else queued_at, PENDING_KIND, PENDING_REASON, meta,
                 json.dumps(devices), ticket, 1 if raised else None, submitter if raised else None,
                 self.clock() if raised else None, time_limit, latest_start, type, resource_key, copy.name, copy.root,
                 json.dumps(added_by or job_options.NOBODY), json.dumps(list(labels or [])), json.dumps(folders or {}), int(watch)))
            number = cursor.lastrowid
            self.event(con, number, "submitted", submitter)
            if raised:
                self.event(con, number, "raised", submitter)
            if reused is not None:
                con.execute("UPDATE jobs SET state = 'succeeded', exit_code = 0, finished_at = ?, wait_kind = NULL,"
                            " wait_reason = NULL WHERE id = ?", (self.clock(), number))
                self.event(con, number, "reused", "result from %s at %s" % (reused.get("machine"),
                                                                            reused.get("finished_at")))
            self.decide(con, number, record)
        return number

    def mark(self, raised: bool, job_id: int, by: str = "session") -> None:
        """Raise or lower one unfinished job, keeping who did it and when, as an event. A job's own mark outranks its parent's
        (resolve); a lowered job returns to its place by class and age. ValueError for no such job, or a finished one."""
        with self.transaction() as con:
            row = con.execute("SELECT state FROM jobs WHERE id = ?", (int(job_id),)).fetchone()
            if row is None:
                raise ValueError("no job %d in the store" % int(job_id))
            if row["state"] in FINISHED:
                raise ValueError("job %d is finished (%s); a mark changes only queued and running jobs" % (int(job_id), row["state"]))
            con.execute("UPDATE jobs SET raised = ?, raised_by = ?, raised_at = ? WHERE id = ?",
                        (1 if raised else 0, by, self.clock(), int(job_id)))
            self.event(con, int(job_id), "raised" if raised else "lowered", by)

    def cancel(self, key=None, job_id=None, by=None, queued_only=False):
        """Cancel the queued and running jobs of a cancel key, or one job. A queued job ends at once; a running one's
        supervisor ends its whole process group. Returns {"queued": n, "running": m}. `by` is who asked, recorded in the
        events' detail (`by person` for the CLI's cancel: a caller can tell a person's cancel from its own)."""
        if (key is None) == (job_id is None):
            raise ValueError("cancel takes a cancel key or a job id")
        where, value = ("cancel_key = ?", key) if key is not None else ("id = ?", int(job_id))
        with self.transaction() as con:
            queued = [r["id"] for r in con.execute("SELECT id FROM jobs WHERE state = 'queued' AND " + where, (value,))]
            running = [] if queued_only else [r["id"] for r in con.execute(
                "SELECT id FROM jobs WHERE state = 'running' AND cancel_requested = 0 AND " + where, (value,))]
            now = self.clock()
            for number in queued:
                con.execute("UPDATE jobs SET state = 'cancelled', finished_at = ?, wait_kind = NULL, wait_reason = NULL,"
                            " env = '{}' WHERE id = ?", (now, number))
                self.event(con, number, "cancelled", "while queued" + (" by %s" % by if by else ""))
            for number in running:
                con.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (number,))
                self.event(con, number, "cancel-requested", "by %s" % by if by else None)
        return {"queued": len(queued), "running": len(running)}

    def end_stranded(self, number, dependency, state):
        """End a still-queued job whose dependency `dependency` ended `state` (failed or cancelled), cancelled with an
        event that names it. False when the job is no longer queued."""
        with self.transaction() as con:
            cursor = con.execute("UPDATE jobs SET state = 'cancelled', finished_at = ?, wait_kind = NULL, wait_reason = NULL,"
                                 " env = '{}' WHERE id = ? AND state = 'queued' AND EXISTS (SELECT 1 FROM jobs WHERE id = ?"
                                 " AND state IN ('failed', 'cancelled'))", (self.clock(), int(number), int(dependency)))
            if cursor.rowcount != 1:
                return False
            self.event(con, number, "cancelled", "dependency: after job %d, which is %s" % (dependency, state))
        return True

    def note_running(self, number: int, decisions: Tuple[Decision, ...] = (), **fields: Any) -> bool:
        """Set `fields` in a running job's meta, beside what its submitter set: a helper-tests run's reused and run module
        counts. `decisions` are notes the running job makes (Store.decide), written in the same
        transaction. False when the job is not running."""
        with self.transaction() as con:
            row = con.execute("SELECT meta FROM jobs WHERE id = ? AND state = 'running'", (int(number),)).fetchone()
            if row is None:
                return False
            con.execute("UPDATE jobs SET meta = ? WHERE id = ? AND state = 'running'",
                        (json.dumps(dict(json.loads(row["meta"] or "{}"), **fields)), int(number)))
            for record in decisions:
                self.decide(con, number, record)
        return True

    def rerun(self, number: int, why: str, env: Optional[dict] = None, meta: Optional[dict] = None,
              decision: Optional[Decision] = None) -> bool:
        """Queue a finished job again in place: the same id, whose next claim is its next attempt.
        A dependent that waits for it starts once that attempt succeeds. Its environment is supplied again, this
        process's by default, since a finished job keeps none. It keeps the devices it declares and drops its last
        attempt's grant, launch time and fallback wait, so the new attempt is granted devices afresh. Returns False when
        the job is not finished. `meta` fields are set in its meta in the same transaction, so no claim comes between.
        `decision` is the caller's note (Store.decide), written only when the job is queued again."""
        with self.transaction() as con:
            if meta:
                row = con.execute("SELECT meta FROM jobs WHERE id = ?", (int(number),)).fetchone()
                if row is not None:
                    con.execute("UPDATE jobs SET meta = ? WHERE id = ? AND state IN (%s)" % ",".join("?" * len(FINISHED)),
                                (json.dumps(dict(json.loads(row["meta"] or "{}"), **meta)), int(number),
                                 *sorted(FINISHED)))
            cursor = con.execute(
                "UPDATE jobs SET state = 'queued', queued_at = ?, started_at = NULL, finished_at = NULL, exit_code = NULL,"
                " cpu_seconds = NULL, peak_mem_gb = NULL, pid = NULL, pgid = NULL, launched_at = NULL,"
                " devices_granted = '{}', fallback_since = NULL, wait_kind = ?, wait_reason = ?,"
                " cancel_requested = 0, requeue_requested = 0, env = ? WHERE id = ? AND state IN (%s)"
                % ",".join("?" * len(FINISHED)),
                (self.clock(), PENDING_KIND, PENDING_REASON, json.dumps(dict(os.environ if env is None else env)),
                 int(number), *sorted(FINISHED)))
            if cursor.rowcount != 1:
                return False
            self.event(con, number, "rerun", why)
            self.decide(con, number, decision)
        return True

    # --- what the parts record (docs/spec.md, Database writes) --------------------------------

    def add_folder(self, job: int, kind: str, path: Union[str, Path], name: Optional[str] = None, project: Optional[str] = None,
                   project_root: Optional[str] = None, shared: bool = False) -> None:
        """Record a folder the job uses, and that it uses it now; one that had gone is held again."""
        with self.transaction() as con:
            con.execute("INSERT INTO folders (path, kind, name, project, project_root, shared, used_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT (path) DO UPDATE SET kind = excluded.kind, name = excluded.name, project = excluded.project,"
                        " project_root = excluded.project_root, shared = excluded.shared, used_at = excluded.used_at,"
                        " delete_at = NULL, freed_at = NULL",
                        (str(path), kind, name, project, project_root, int(shared), self.clock()))
            con.execute("INSERT OR IGNORE INTO job_folders (job, path) VALUES (?, ?)", (int(job), str(path)))

    def note_folder(self, path: Union[str, Path], bytes: Optional[int] = None, delete_at: Optional[float] = None,
                    freed_at: Optional[float] = None) -> None:
        """Record what a folder holds, when it goes, or that it went: only the values given."""
        given = {"bytes": bytes, "measured_at": None if bytes is None else self.clock(), "delete_at": delete_at, "freed_at": freed_at}
        given = {column: value for column, value in given.items() if value is not None}
        if given:
            with self.transaction() as con:
                con.execute("UPDATE folders SET %s WHERE path = ?" % ", ".join("%s = ?" % column for column in given),
                            (*given.values(), str(path)))

    def folder_rows(self, job: Optional[int] = None, kind: Optional[str] = None) -> List[dict]:
        """The folders on record, all or those of a job or a kind, in the order they were first recorded."""
        where = (["path IN (SELECT path FROM job_folders WHERE job = ?)"] if job is not None else []) + (["kind = ?"] if kind else [])
        with self.reading() as con:
            rows = con.execute("SELECT * FROM folders%s ORDER BY rowid" % (" WHERE " + " AND ".join(where) if where else ""),
                               [value for value in (job, kind) if value is not None]).fetchall()
        return [dict(row, shared=bool(row["shared"])) for row in rows]

    def set_watched(self, job: int, text: str) -> None:
        """Whether the job ran under the write watcher: `watched`, or `not watched: <why>`."""
        with self.transaction() as con:
            con.execute("UPDATE jobs SET watched = ? WHERE id = ?", (text, int(job)))

    def add_places(self, job: int, places: Iterable[str]) -> None:
        """Record the places the job wrote outside its list, each once."""
        with self.transaction() as con:
            con.executemany("INSERT OR IGNORE INTO places (job, place) VALUES (?, ?)", [(int(job), place) for place in places])

    def places(self, job: int) -> List[str]:
        """The places the job wrote outside its list."""
        with self.reading() as con:
            return [row[0] for row in con.execute("SELECT place FROM places WHERE job = ? ORDER BY rowid", (int(job),))]

    def place_counts(self, since: float) -> List[dict]:
        """[{"type", "place", "jobs"}] of the jobs queued at or after `since`, most jobs first."""
        with self.reading() as con:
            return [dict(row) for row in con.execute(
                "SELECT jobs.type, place, COUNT(*) AS jobs FROM places JOIN jobs ON jobs.id = places.job WHERE queued_at >= ?"
                " GROUP BY jobs.type, place ORDER BY COUNT(*) DESC, jobs.type, place", (float(since),))]

    def add_unwatched(self, type: str, reason: str, job: Optional[int] = None) -> None:
        """Record that jobs of this type run unwatched from now on, why, and which job showed it."""
        with self.transaction() as con:
            con.execute("INSERT OR REPLACE INTO unwatched_types (type, reason, job, at) VALUES (?, ?, ?, ?)",
                        (type, reason, job, self.clock()))

    def unwatched(self) -> List[dict]:
        """The types that run unwatched."""
        with self.reading() as con:
            return [dict(row) for row in con.execute("SELECT * FROM unwatched_types ORDER BY type")]

    def pause(self, by: str) -> None:
        """Start no queued job until resume(); running ones go on."""
        if self.readonly:
            raise StoreError("the store %s is open read-only" % self.dir)
        self.make_dir(self.dir)
        write_owner_json(self.dir / PAUSE_FILE, {"by": by, "at": self.clock()})
        self.journal("pause", by=by)

    def resume(self, by: str) -> None:
        """Start queued jobs again."""
        if self.readonly:
            raise StoreError("the store %s is open read-only" % self.dir)
        with contextlib.suppress(FileNotFoundError):
            (self.dir / PAUSE_FILE).unlink()
        self.journal("resume", by=by)

    def paused(self) -> Optional[dict]:
        """{"by", "at"} while new jobs are paused, else None."""
        try:
            return json.loads((self.dir / PAUSE_FILE).read_text())
        except FileNotFoundError:
            return None

    # --- readers' side ------------------------------------------------------------------------

    def job(self, number):
        """One job's record, or None."""
        with self.reading() as con:
            row = con.execute("SELECT * FROM jobs WHERE id = ?", (int(number),)).fetchone()
            return None if row is None else self.resolve(con, [self.record(row)])[0]

    def jobs(self, states: Optional[Sequence[str]] = None, meta: Optional[Dict[str, Any]] = None, key: Optional[str] = None,
             since: Optional[float] = None, ids: Iterable[int] = ()) -> List[dict]:
        """Job records by id, all or those in `states`; with `meta`, a {key: value} dict, only those whose meta holds
        each key at that value (the store filters, so a caller that needs one kind of job reads no others). `key` (a
        substring of the cancel key), `since` (epoch seconds: queued or finished at or after it, or not yet finished) and `ids` narrow the
        same way."""
        where: List[str] = []
        args: List[Any] = []
        if states:
            where.append("state IN (%s)" % ",".join("?" * len(states)))
            args.extend(states)
        for name, value in sorted((meta or {}).items()):
            where.append("json_extract(meta, ?) = ?")
            args.extend(("$." + name, value))
        narrow_where(where, args, key, since, ids)
        with self.reading() as con:
            rows = con.execute("SELECT * FROM jobs%s ORDER BY id" % (" WHERE " + " AND ".join(where) if where else ""),
                               tuple(args)).fetchall()
            return self.resolve(con, [self.record(row) for row in rows])

    def finished_before(self, cutoff):
        """The finished jobs whose finish is before `cutoff` (epoch seconds), by id: the log prune's candidates."""
        with self.reading() as con:
            rows = con.execute("SELECT * FROM jobs WHERE state IN (%s) AND finished_at IS NOT NULL AND finished_at < ?"
                               " ORDER BY id" % ",".join("?" * len(FINISHED)),
                               (*sorted(FINISHED), float(cutoff))).fetchall()
        return [self.record(row) for row in rows]

    def expired_ids(self, cutoff: float) -> List[int]:
        """The ids of the finished jobs whose finish is before `cutoff` (epoch seconds): the store prune's
        candidates."""
        with self.reading() as con:
            return [row[0] for row in con.execute(
                "SELECT id FROM jobs WHERE state IN (%s) AND finished_at IS NOT NULL AND finished_at < ?" % ",".join("?" * len(FINISHED)),
                (*sorted(FINISHED), float(cutoff)))]

    def forget(self, ids):
        """Delete these jobs' rows with their attempts, byte figures, events, devices, folder uses and places."""
        with self.transaction() as con:
            for table, column in (("attempts", "job"), ("attempt_bytes", "job"), ("attempt_reads", "job"), ("events", "job"),
                                  ("devices", "job"), ("job_folders", "job"), ("places", "job"), ("jobs", "id")):
                con.executemany("DELETE FROM %s WHERE %s = ?" % (table, column), [(i,) for i in ids])

    def disk_rows(self, since: float) -> list:
        """What the top disk users line reads of the jobs that finished at or after `since`: the type keys
        of `meta` (job_type's), the command's first word, `finished_at` and the two byte figures, selected one by one so no
        whole record, `command` or `meta` text is read."""
        keys = ("type", "job_type", "schedule")
        with self.reading() as con:
            rows = con.execute("SELECT %s, json_extract(command, '$[0]') AS first, finished_at, bytes_read, bytes_written"
                               " FROM jobs WHERE state IN ('succeeded', 'failed') AND finished_at >= ?"
                               " AND (bytes_read IS NOT NULL OR bytes_written IS NOT NULL)"
                               % ", ".join("json_extract(meta, '$.%s') AS m_%s" % (k, k) for k in keys),
                               (float(since),)).fetchall()
        return [{"meta": {k: r["m_" + k] for k in keys if isinstance(r["m_" + k], str)}, "command": [r["first"] or ""],
                 "finished_at": r["finished_at"], "bytes_read": r["bytes_read"], "bytes_written": r["bytes_written"]}
                for r in rows]

    def finished_runs(self, since, light=False, states=("succeeded", "failed")):
        """The jobs that ended in one of `states` (succeeded or failed unless asked) at or after `since`, newest first
        (measured_needs' runs). `light` gives the records `light` builds, for a list of many jobs."""
        marks = ",".join("?" * len(states))
        with self.reading() as con:
            if light:
                rows = con.execute(LIGHT_SELECT + " WHERE state IN (%s) AND finished_at >= ? ORDER BY finished_at DESC" % marks,
                                   (*states, float(since))).fetchall()
                return self.light(con, rows)
            rows = con.execute("SELECT * FROM jobs WHERE state IN (%s) AND finished_at >= ? ORDER BY finished_at DESC" % marks,
                               (*states, float(since))).fetchall()
        return [self.record(row) for row in rows]

    def sampled(self, number, attempt):
        """Whether an attempt's whole-job sample carries SAMPLE_VERSION, so its figures count toward measured needs."""
        version = (self.read_sample(number, attempt) or {}).get("v")
        return isinstance(version, int) and not isinstance(version, bool) and version >= SAMPLE_VERSION

    def needs(self, now, budget, seen=None, light=False):
        """{class: Need} of every job type from this store's finished runs (measured_needs), with budget's device kinds
        and its measured-needs switch. `seen`, a dict kept by the caller, keeps each run's sample verdict, since a
        finished run's sample does not change."""
        seen = {} if seen is None else seen

        def counted(run):
            key = (run["id"], run["attempt"])
            if key not in seen:
                seen[key] = self.sampled(*key)
            return seen[key]
        return measured_needs(self.finished_runs(now - NEED_DAYS * 86400, light), budget.devices, now, counted,
                              on=budget.measured_needs)

    def pressure_requeues(self, numbers):
        """{job id: how many times critical memory pressure queued it again after the idle rule started it} for the given
        jobs that were: a `requeued` event whose detail starts `memory pressure critical` counts when the
        job's `claimed` event before it carries IDLE_NOTE."""
        numbers = sorted(set(int(n) for n in numbers))
        if not numbers:
            return {}
        with self.reading() as con:
            rows = con.execute("SELECT job, kind, detail FROM events WHERE kind IN ('claimed', 'requeued') AND job IN (%s)"
                               " ORDER BY id" % ",".join("?" * len(numbers)), numbers).fetchall()
        idle, found = {}, {}
        for row in rows:
            if row["kind"] == "claimed":
                idle[row["job"]] = IDLE_NOTE in (row["detail"] or "")
            elif idle.get(row["job"]) and (row["detail"] or "").startswith("memory pressure critical"):
                found[row["job"]] = found.get(row["job"], 0) + 1
        return found

    def keyed(self, key):
        """The records of every job of one cancel key, in any state, by id."""
        with self.reading() as con:
            rows = con.execute("SELECT * FROM jobs WHERE cancel_key = ? ORDER BY id", (key,)).fetchall()
        return [self.record(row) for row in rows]

    def keys(self, prefix):
        """The cancel keys that start with `prefix` (taken literally), in any state, sorted."""
        with self.reading() as con:
            return [r["cancel_key"] for r in con.execute(
                "SELECT DISTINCT cancel_key FROM jobs WHERE substr(cancel_key, 1, ?) = ? ORDER BY cancel_key",
                (len(prefix), prefix))]

    def states(self, numbers):
        """{id: state} for the given job ids that exist."""
        numbers = sorted(set(int(n) for n in numbers))
        if not numbers:
            return {}
        with self.reading() as con:
            return {r["id"]: r["state"] for r in con.execute(
                "SELECT id, state FROM jobs WHERE id IN (%s)" % ",".join("?" * len(numbers)), numbers)}

    def events(self, number):
        with self.reading() as con:
            return [dict(r) for r in con.execute(
                "SELECT at, kind, detail FROM events WHERE job = ? ORDER BY id", (int(number),))]

    def decisions(self, jobs: Optional[List[int]] = None, ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
        """The callers' notes (Store.decide) on the jobs `jobs`, or the notes `ids`, oldest first: each Decision with its
        event's `id`, `job` and `at`. A detail that is not a JSON object reads as no record."""
        column, wanted = ("job", jobs) if jobs is not None else ("id", ids or [])
        numbers = sorted(set(int(n) for n in wanted))
        if not numbers:
            return []
        with self.reading() as con:
            rows = con.execute("SELECT id, job, at, detail FROM events WHERE kind = ? AND %s IN (%s) ORDER BY id"
                               % (column, ",".join("?" * len(numbers))), (DECISION_EVENT, *numbers)).fetchall()
        found = []
        for row in rows:
            try:
                record = json.loads(row["detail"] or "")
            except ValueError:
                continue
            if isinstance(record, dict):
                found.append(dict(record, id=row["id"], job=row["job"], at=row["at"]))
        return found

    def last_finish(self):
        """The id of the newest event that ends an attempt (FINISHED kinds), or 0: what starts the on-finish command."""
        with self.reading() as con:
            row = con.execute("SELECT id FROM events WHERE kind IN (%s) ORDER BY id DESC LIMIT 1"
                              % ",".join("?" * len(FINISHED)), sorted(FINISHED)).fetchone()
        return row["id"] if row else 0

    def finishes_since(self, after, limit=1000):
        """[(event id, kind, at, job record)] of the events that ended an attempt after event `after`, oldest first:
        an on-finish command reads them past its own cursor. A job whose record is gone is left out."""
        with self.reading() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT id, job, kind, at FROM events WHERE id > ? AND kind IN (%s) ORDER BY id LIMIT ?"
                % ",".join("?" * len(FINISHED)), [int(after)] + sorted(FINISHED) + [int(limit)])]
        jobs = {}
        for row in rows:
            if row["job"] not in jobs:
                jobs[row["job"]] = self.job(row["job"])
        return [(row["id"], row["kind"], row["at"], jobs[row["job"]]) for row in rows if jobs[row["job"]] is not None]

    def attempts(self, number):
        with self.reading() as con:
            return [dict(r) for r in con.execute(
                "SELECT a.*, b.bytes_written, r.bytes_read FROM attempts a"
                " LEFT JOIN attempt_bytes b ON b.job = a.job AND b.attempt = a.attempt"
                " LEFT JOIN attempt_reads r ON r.job = a.job AND r.attempt = a.attempt"
                " WHERE a.job = ? ORDER BY a.attempt", (int(number),))]

    # --- the executor's side --------------------------------------------------------------------

    def env(self, number):
        """The environment a job runs with: the supervisor's accessor, never printed. Empty once the job finished."""
        with self.reading() as con:
            row = con.execute("SELECT env FROM jobs WHERE id = ?", (int(number),)).fetchone()
        return {} if row is None else json.loads(row["env"])

    def log_folder(self, number: int) -> Path:
        """Job `number`'s folder of its log and artifacts."""
        return self.logs / str(int(number))

    def waiter_path(self, number: int) -> Path:
        return self.log_folder(number) / WAITER_FILE

    def note_waiter(self, number, offset=0):
        """A waiter is attached to the job now, and has shown its log up to byte `offset`. The note is a
        file in the job's log folder, replaced whole, so no schema changes; a failed write is no failure of the wait."""
        path = self.waiter_path(number)
        with contextlib.suppress(OSError, StoreError):
            self.make_dir(path.parent)
            temp = path.with_name("%s.%d" % (WAITER_FILE, os.getpid()))
            with private_files(), open(temp, "w") as handle:
                json.dump({"at": self.clock(), "offset": int(offset)}, handle)
            os.replace(temp, path)

    def waiter(self, number):
        """{"at": when a waiter last attached or refreshed, "offset": how much log it showed}, or {} when none ever did."""
        try:
            note = json.loads(self.waiter_path(number).read_text())
            return {"at": float(note["at"]), "offset": int(note["offset"])}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def lock_path(self, number):
        return self.locks / ("%d.lock" % int(number))

    def lock_held(self, number):
        """True while a process holds job `number`'s lock, False once none does, None when it cannot be probed."""
        try:
            fd = os.open(self.lock_path(number), os.O_RDONLY)
        except FileNotFoundError:
            return False
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        finally:
            os.close(fd)
        return False

    def claim(self, number, devices=None, note=None, counted=None):
        """Move a queued job to running as a new attempt with the devices it was granted ({kind: count}); returns the
        attempt, or None when it was not queued. The claim's event says how many devices of each kind it got, and
        `note`, how it was admitted when that was not by its declaration alone (admitted). `counted`, what
        admission counted for the start, is an `admission` event whose detail is that JSON object."""
        devices = dict(devices or {})
        with self.transaction() as con:
            cursor = con.execute(
                "UPDATE jobs SET state = 'running', attempt = attempt + 1, started_at = ?, pid = NULL, pgid = NULL,"
                " launched_at = NULL, devices_granted = ?,"
                " wait_kind = NULL, wait_reason = NULL, cancel_requested = 0, requeue_requested = 0"
                " WHERE id = ? AND state = 'queued'", (self.clock(), json.dumps(devices), int(number)))
            if cursor.rowcount != 1:
                return None
            row = con.execute("SELECT attempt, devices FROM jobs WHERE id = ?", (int(number),)).fetchone()
            attempt, wanted = row["attempt"], json.loads(row["devices"])
            detail = "attempt %d" % attempt
            if wanted:
                detail += ", devices " + ", ".join("%s %d of %d" % (k, devices.get(k, 0), n) for k, n in sorted(wanted.items()))
            if note:
                detail += "; " + note
            self.event(con, number, "claimed", detail)
            if counted:
                self.event(con, number, ADMISSION_EVENT, json.dumps(counted, sort_keys=True))
        return attempt

    def admissions(self, since):
        """[(at, job, {figures})] of the `admission` events at or after `since`, oldest first."""
        with self.reading() as con:
            rows = con.execute("SELECT at, job, detail FROM events WHERE kind = ? AND at >= ? ORDER BY id",
                               (ADMISSION_EVENT, float(since))).fetchall()
        out = []
        for row in rows:
            try:
                figures = json.loads(row["detail"] or "")
            except ValueError:
                continue
            if isinstance(figures, dict):
                out.append((row["at"], row["job"], figures))
        return out

    def set_fallback(self, marks):
        """Record when each job ({id: time}) could first have started with fewer devices; a time once set stays."""
        if marks:
            with self.transaction() as con:
                con.executemany("UPDATE jobs SET fallback_since = ? WHERE id = ? AND fallback_since IS NULL",
                                [(at, number) for number, at in marks.items()])

    # --- devices ---------------------------------------------------------------------------------

    def device_booting(self, number, attempt, kind, name):
        """A device taken for a job's attempt starts booting; returns its row id."""
        with self.transaction() as con:
            cursor = con.execute("INSERT INTO devices (job, attempt, kind, name, state, booting_at)"
                                 " VALUES (?, ?, ?, ?, 'booting', ?)", (int(number), attempt, kind, name, self.clock()))
            self.event(con, number, "device-booting", "%s %s" % (kind, name))
        return cursor.lastrowid

    def device_up(self, row, ident):
        with self.transaction() as con:
            con.execute("UPDATE devices SET state = 'up', up_at = ?, ident = ? WHERE id = ?", (self.clock(), ident, row))
            device = con.execute("SELECT * FROM devices WHERE id = ?", (row,)).fetchone()
            self.event(con, device["job"], "device-up", "%s %s %s" % (device["kind"], device["name"], ident))
        self.journal("device-up", job=device["job"], kind=device["kind"], device=device["name"],
                     boot_s=round(device["up_at"] - device["booting_at"], 1))

    def device_down(self, row, state, peak_mem_gb=None, cpu_seconds=None, detail=None):
        """A device is shut down (`down`), or its boot or shutdown failed (`failed`), with what it measured while up."""
        with self.transaction() as con:
            con.execute("UPDATE devices SET state = ?, down_at = ?, peak_mem_gb = ?, cpu_seconds = ?, detail = ?"
                        " WHERE id = ? AND state IN ('booting', 'up')",
                        (state, self.clock(), peak_mem_gb, cpu_seconds, detail, row))
            device = con.execute("SELECT * FROM devices WHERE id = ?", (row,)).fetchone()
            self.event(con, device["job"], "device-" + state, "%s %s%s" % (
                device["kind"], device["name"], "; " + detail if detail else ""))
        up = (device["down_at"] or 0) - device["booting_at"]
        self.journal("device-down", job=device["job"], kind=device["kind"], device=device["name"], state=state,
                     up_s=round(up, 1), peak_mem_gb=peak_mem_gb, cpu_seconds=cpu_seconds,
                     cores=round(cpu_seconds / up, 2) if cpu_seconds and up > 0 else None)

    def sample_path(self, number: int, attempt: int) -> Path:
        return self.log_folder(number) / ("sample-%d.json" % int(attempt))

    def read_sample(self, number, attempt):
        """An attempt's whole-job sample (JobSample.state's entry), or None when the executor wrote none."""
        try:
            data = json.loads(self.sample_path(number, attempt).read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_sample(self, number, attempt, state):
        """Replace an attempt's whole-job sample file, owner-only, in the job's log folder."""
        path = self.sample_path(number, attempt)
        self.make_dir(path.parent)
        spare = path.with_name(path.name + ".new")
        with private_files():
            spare.write_text(json.dumps(state))
        os.replace(spare, path)

    def devices(self, job=None, live=False):
        """Device records, oldest first: one job's, or every one; with `live`, only those booting or up."""
        where, args = [], []
        if job is not None:
            where.append("job = ?")
            args.append(int(job))
        if live:
            where.append("state IN ('booting', 'up')")
        with self.reading() as con:
            return [dict(r) for r in con.execute(
                "SELECT * FROM devices" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id", args)]

    def device_figures(self):
        """What each device kind measured while up, from its shut-down devices: {kind: {devices, peak_mem_gb (the
        largest), mean_peak_mem_gb, cores (CPU-seconds over seconds up, the mean), mean_up_s}}. The declared figures
        in budget.json's `devices` are corrected from these."""
        with self.reading() as con:
            rows = con.execute("SELECT kind, peak_mem_gb, cpu_seconds, down_at - booting_at AS up FROM devices"
                               " WHERE state = 'down' AND peak_mem_gb IS NOT NULL").fetchall()
        figures = {}
        for row in rows:
            figures.setdefault(row["kind"], []).append(row)
        out = {}
        for kind, found in sorted(figures.items()):
            ups = [r["up"] for r in found if r["up"] and r["up"] > 0]
            cores = [r["cpu_seconds"] / r["up"] for r in found if r["cpu_seconds"] is not None and r["up"] and r["up"] > 0]
            out[kind] = {"devices": len(found), "peak_mem_gb": max(r["peak_mem_gb"] for r in found),
                         "mean_peak_mem_gb": round(sum(r["peak_mem_gb"] for r in found) / len(found), 3),
                         "cores": round(sum(cores) / len(cores), 3) if cores else None,
                         "mean_up_s": round(sum(ups) / len(ups), 1) if ups else None}
        return out

    def set_waits(self, waits, queued):
        """Write each queued job's wait reason where it changed."""
        changed = [(kind, text, job["id"]) for job in queued
                   for kind, text in [waits.get(job["id"], (None, None))]
                   if (job.get("wait_kind"), job.get("wait_reason")) != (kind, text)]
        if changed:
            with self.transaction() as con:
                con.executemany("UPDATE jobs SET wait_kind = ?, wait_reason = ? WHERE id = ? AND state = 'queued'",
                                changed)

    def launching(self, number, attempt, pid):
        """The supervisor's mark before it starts the command; False when this attempt is no longer the job's."""
        with self.transaction() as con:
            return con.execute("UPDATE jobs SET pid = ? WHERE id = ? AND attempt = ? AND state = 'running'",
                               (pid, int(number), attempt)).rowcount == 1

    def launched(self, number, attempt, pgid):
        with self.transaction() as con:
            con.execute("UPDATE jobs SET pgid = ?, launched_at = ? WHERE id = ? AND attempt = ?",
                        (pgid, self.clock(), int(number), attempt))
            self.event(con, number, "started", "attempt %d, process group %d" % (attempt, pgid))
            row = con.execute("SELECT * FROM jobs WHERE id = ?", (int(number),)).fetchone()
        job = self.record(row)
        self.journal("job-start", job=job["id"], attempt=attempt, priority=job["priority"], cores=job["cores"],
                     mem_gb=job["mem_gb"], cancel_key=job["cancel_key"], submitter=job["submitter"],
                     waited_s=round(job["started_at"] - job["queued_at"], 1), ticket=job["ticket"], meta=job["meta"])

    def flags(self, number):
        with self.reading() as con:
            row = con.execute("SELECT cancel_requested, requeue_requested FROM jobs WHERE id = ?",
                              (int(number),)).fetchone()
        return (bool(row["cancel_requested"]), bool(row["requeue_requested"])) if row else (True, False)

    def request_requeue(self, number, why):
        with self.transaction() as con:
            con.execute("UPDATE jobs SET requeue_requested = 1 WHERE id = ? AND state = 'running'", (int(number),))
            self.event(con, number, "requeue-requested", why)

    def finish(self, number, attempt, state, exit_code=None, cpu_seconds=None, peak_mem_gb=None, detail=None,
               bytes_written=None):
        """Record the end of a running attempt; False when this attempt is no longer the job's."""
        now = self.clock()
        with self.transaction() as con:
            cursor = con.execute(
                "UPDATE jobs SET state = ?, finished_at = ?, exit_code = ?, cpu_seconds = ?, peak_mem_gb = ?, bytes_written = ?,"
                " bytes_read = NULL, env = '{}' WHERE id = ? AND attempt = ? AND state = 'running'",
                (state, now, exit_code, cpu_seconds, peak_mem_gb, bytes_written, int(number), attempt))
            if cursor.rowcount != 1:
                return False
            row = con.execute("SELECT * FROM jobs WHERE id = ?", (int(number),)).fetchone()
            con.execute("INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (int(number), attempt, row["started_at"], now, state, exit_code, cpu_seconds, peak_mem_gb))
            con.execute("INSERT OR REPLACE INTO attempt_bytes VALUES (?, ?, ?)", (int(number), attempt, bytes_written))
            self.event(con, number, state, detail)
        job = self.record(row)
        self.journal("job-finish", job=job["id"], attempt=attempt, state=state, exit=exit_code,
                     cpu_seconds=cpu_seconds, peak_mem_gb=peak_mem_gb, priority=job["priority"],
                     cancel_key=job["cancel_key"], ran_s=round(now - job["started_at"], 1) if job["started_at"] else None)
        return True

    def requeue(self, number, attempt, why, exit_code=None, cpu_seconds=None, peak_mem_gb=None, bytes_written=None):
        """Put a running attempt back in the queue; it keeps its place by age."""
        now = self.clock()
        with self.transaction() as con:
            row = con.execute("SELECT started_at FROM jobs WHERE id = ? AND attempt = ? AND state = 'running'",
                              (int(number), attempt)).fetchone()
            if row is None:
                return False
            con.execute("UPDATE jobs SET state = 'queued', started_at = NULL, pid = NULL, pgid = NULL, launched_at = NULL,"
                        " bytes_read = NULL, devices_granted = '{}', cancel_requested = 0, requeue_requested = 0,"
                        " wait_kind = ?, wait_reason = ? WHERE id = ?", (PENDING_KIND, PENDING_REASON, int(number)))
            con.execute("INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, 'requeued', ?, ?, ?)",
                        (int(number), attempt, row["started_at"], now, exit_code, cpu_seconds, peak_mem_gb))
            con.execute("INSERT OR REPLACE INTO attempt_bytes VALUES (?, ?, ?)", (int(number), attempt, bytes_written))
            self.event(con, number, "requeued", why)
        return True

    def record_reads(self, number: int, attempt: int, bytes_read: int) -> None:
        """Record the bytes an attempt read from disk, after its `finish` or `requeue`: on the attempt's
        own row, and on the job's while it is still that attempt."""
        with self.transaction() as con:
            con.execute("UPDATE jobs SET bytes_read = ? WHERE id = ? AND attempt = ? AND state != 'running'",
                        (bytes_read, int(number), attempt))
            con.execute("INSERT OR REPLACE INTO attempt_reads VALUES (?, ?, ?)", (int(number), attempt, bytes_read))

    def adopted(self, number):
        with self.transaction() as con:
            self.event(con, number, "adopted", "re-adopted by a restarted executor")


def narrow_where(where: List[str], args: List[Any], key: Optional[str], since: Optional[float], ids: Iterable[int]) -> None:
    """Add `jobs`' key, since and id conditions to `where` and `args`."""
    if key:
        where.append("instr(cancel_key, ?) > 0")
        args.append(key)
    if since is not None:
        where.append("(queued_at >= ? OR finished_at >= ? OR finished_at IS NULL)")
        args.extend((float(since), float(since)))
    ids = list(ids)
    if ids:
        where.append("id IN (%s)" % ",".join("?" * len(ids)))
        args.extend(int(n) for n in ids)
