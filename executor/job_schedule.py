#!/usr/bin/env python3
"""The schedule: timed work submitted to the job executor as `maintenance` jobs (stdlib only).

`schedule.json` in the store folder is a JSON list of entries:

    {"name": "git-gc", "command": ["/usr/bin/git", "-C", "/path", "gc"],
     "every_s": 3600            # an interval since the last submit, or
     "daily": "04:00",          # a local time of day, or a list of distinct times of day ["08:00", "16:00"] (one of the two)
     "cores": 1, "mem_gb": 1,   # declared needs (default 1 and 1)
     "time_limit_s": 600,       # the executor ends an attempt over this; the job fails with that reason
     "latest_start_s": 1800,    # optional: this long after its due time the job starts despite a busy host
     "cwd": "/path", "env": {"NAME": "value"},   # optional; the job's environment is HOME, PATH, USER, LOGNAME and `env`
     "waits_for_jobs": true,    # optional: the job only waits for jobs it submits, so the idle rule does not count it
     "held": "why"}             # optional: the entry is shown with this reason and never submitted

A name the site file's `session_env` lists reaches the job too, when the executor's own environment has it.

Each sweep submits every due entry as a job of class `maintenance` with `meta {"schedule": name, "due_at": epoch}`,
unless a job of that entry is still queued or running (then it is not submitted again). The first sweep of an
interval entry that never ran submits it at once; a daily entry waits for its next time of day, and a time of day the
host slept through is run once at the next sweep. A daily entry that never ran counts its first time of day from the
first sweep that saw it (`first_seen`, kept in `schedule-state.json` so a restart keeps it).

A held entry is never submitted. An unknown key refuses the entry (one warning), so a misspelt `held` never starts it.
Holds live in the installed file:
- To hold or release an entry, add or delete its `held` key in the schedule file. The executor reads the
  file again when it changes (`Schedule.from_file`), so no restart is needed.
- An entry's job that submits jobs of its own reads its entry's hold with `hold_of` before each, and submits no more once it
  is held.
A file that changed into one that is not valid (unreadable, not a list, or any entry refused) leaves the last good
schedule in force, with one warning.

`status()` is what the page shows: each entry with its last runs and its next due time, or its hold. The sweep is run by the
executor service each pass (job_executor.py executor --schedule FILE), throttled to SWEEP_SECONDS.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
if str(Path(__file__).resolve().parent) not in sys.path:  # a test loads this file by path: job_env.py sits beside it
    sys.path.append(str(Path(__file__).resolve().parent))
from job_env import FACCI_JOB_STORE, FACCI_ROOT, listed_env  # noqa: E402

HERE = Path(__file__).resolve().parent
import job_executor  # noqa: E402
import paths  # noqa: E402

SCHEDULE_PATH = paths.data_folder() / "schedule.json"
STATE_NAME = "schedule-state.json"
SWEEP_SECONDS = 30
RUNS_SHOWN = 14  # the page draws one square for each
GIT_BIN_DIR = str(paths.runner_folder() / "git-bin")  # one link to the Command Line Tools git
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:%s:/usr/bin:/bin:/usr/sbin:/sbin" % GIT_BIN_DIR
FAILED_STATES = ("failed", "lost")


class ScheduleError(ValueError):
    pass


ENTRY_KEYS = ("name", "command", "every_s", "daily", "cores", "mem_gb", "time_limit_s", "latest_start_s", "cwd", "env",
              "held", "waits_for_jobs")


TIME_OF_DAY = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def daily_times_valid(daily):
    """Whether `daily` is one HH:MM or a non-empty list of distinct HH:MM."""
    if isinstance(daily, str):
        return bool(TIME_OF_DAY.fullmatch(daily))
    return (isinstance(daily, list) and bool(daily) and len(set(map(repr, daily))) == len(daily)
            and all(isinstance(t, str) and TIME_OF_DAY.fullmatch(t) for t in daily))


def daily_times(entry):
    """The entry's local times of day as a sorted list, or [] for an interval entry."""
    daily = entry["daily"]
    return [] if not daily else sorted([daily] if isinstance(daily, str) else daily)


def daily_text(entry):
    """The times of day as a person reads them: "04:00", "08:00 and 16:00"."""
    return " and ".join(daily_times(entry))


def parse_entry(raw):
    """A validated entry (a dict with defaults filled in), or ScheduleError naming what is wrong."""
    if not isinstance(raw, dict):
        raise ScheduleError("an entry is a JSON object, not %r" % (raw,))
    name = raw.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ScheduleError("an entry needs a name of lowercase letters, digits and dashes, not %r" % (name,))
    where = "entry %s: " % name
    unknown = sorted(set(raw) - set(ENTRY_KEYS))
    if unknown:  # a misspelt `held` must refuse the entry, never run it
        raise ScheduleError(where + "unknown key %s (the keys are %s)" % (", ".join(unknown), ", ".join(ENTRY_KEYS)))
    command = raw.get("command")
    if not (isinstance(command, list) and command and all(isinstance(p, str) for p in command)):
        raise ScheduleError(where + "command is a non-empty list of strings")
    if any("@" in part and re.search(r"@[A-Z_]+@", part) for part in command):
        raise ScheduleError(where + "command still holds an install placeholder")
    if ("every_s" in raw) == ("daily" in raw):
        raise ScheduleError(where + "give exactly one of every_s and daily")
    if "every_s" in raw and not (isinstance(raw["every_s"], (int, float)) and raw["every_s"] > 0):
        raise ScheduleError(where + "every_s is a positive number")
    if "daily" in raw and not daily_times_valid(raw["daily"]):
        raise ScheduleError(where + "daily is HH:MM, or a list of distinct HH:MM")
    for key in ("time_limit_s", "latest_start_s"):
        if key in raw and not (isinstance(raw[key], (int, float)) and not isinstance(raw[key], bool) and raw[key] > 0):
            raise ScheduleError(where + "%s is a positive number" % key)
    env = raw.get("env", {})
    if not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
        raise ScheduleError(where + "env maps names to strings")
    if "held" in raw and not (isinstance(raw["held"], str) and raw["held"].strip()):
        raise ScheduleError(where + "held is the reason the entry does not run, a non-empty string")
    if not isinstance(raw.get("waits_for_jobs", False), bool):
        raise ScheduleError(where + "waits_for_jobs is true or false")
    return {"name": name, "command": command, "waits_for_jobs": raw.get("waits_for_jobs", False),
            "every_s": raw.get("every_s"), "daily": raw.get("daily"),
            "cores": raw.get("cores", 1), "mem_gb": raw.get("mem_gb", 1), "time_limit_s": raw.get("time_limit_s"),
            "latest_start_s": raw.get("latest_start_s"), "cwd": raw.get("cwd"), "env": env, "held": raw.get("held")}


def load_entries(path=SCHEDULE_PATH, warn=lambda m: print("job-schedule: warning: " + m, file=sys.stderr)):
    """The valid entries of the schedule file. An unreadable file or a bad entry is one warning; the rest still run."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        warn("%s unreadable (%s); nothing is scheduled" % (path, exc))
        return []
    if not isinstance(data, list):
        warn("%s is not a JSON list; nothing is scheduled" % path)
        return []
    entries, seen = [], set()
    for raw in data:
        try:
            entry = parse_entry(raw)
            if entry["name"] in seen:
                raise ScheduleError("entry %s appears twice" % entry["name"])
        except ScheduleError as exc:
            warn(str(exc))
            continue
        seen.add(entry["name"])
        entries.append(entry)
    return entries


def hold_of(path, name):
    """The reason the entry `name` is held in the schedule file `path` (what `load_entries` reads), None when it is not
    held or the file has no such entry. A file or an entry that cannot be read raises ScheduleError: the caller decides
    what no answer means (a slot already running reads this before each job it submits)."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ScheduleError("%s unreadable (%s)" % (path, exc))
    if not isinstance(data, list):
        raise ScheduleError("%s is not a JSON list" % path)
    for raw in data:
        if isinstance(raw, dict) and raw.get("name") == name:
            return parse_entry(raw)["held"]
    return None


def file_key(path):
    """What changes when the file is replaced or rewritten: its inode, modification time and size; None when it is gone."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def occurrence_after(daily, moment):
    """The first local HH:MM strictly after `moment` (epoch seconds), as epoch seconds."""
    hour, minute = (int(part) for part in daily.split(":"))
    base = datetime.fromtimestamp(moment)
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while candidate.timestamp() <= moment:
        candidate = (candidate + timedelta(days=1)).replace(hour=hour, minute=minute)
    return candidate.timestamp()


def due_time(entry, last_queued_at, now, first_seen=None):
    """When the entry is (or was) due: for an interval, its last submit plus the interval, or now when it never ran;
    for a time of day, the first one after its last submit, or when it never ran the first one after `first_seen` (when
    the schedule first held it; `now` without one, which is the next time of day from here)."""
    if entry["every_s"]:
        return now if last_queued_at is None else last_queued_at + entry["every_s"]
    anchor = last_queued_at if last_queued_at is not None else (now if first_seen is None else first_seen)
    return min(occurrence_after(time_of_day, anchor) for time_of_day in daily_times(entry))


def read_state(store_dir):
    """The schedule's state file in the store folder: per entry name, `alerted_streak`, `alerted_job` and `first_seen`."""
    try:
        data = json.loads((Path(store_dir) / STATE_NAME).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def first_seen_of(state, name):
    value = state.get(name, {}).get("first_seen") if isinstance(state.get(name), dict) else None
    return value if isinstance(value, (int, float)) else None


def entry_jobs(store, name, limit=None):
    """The entry's jobs, newest first."""
    with store.reading() as con:
        sql = "SELECT * FROM jobs WHERE json_extract(meta, '$.schedule') = ? ORDER BY id DESC"
        rows = con.execute(sql + (" LIMIT %d" % limit if limit else ""), (name,)).fetchall()
    return [store.record(row) for row in rows]


def entries_jobs(store, names, limit):
    """{name: its newest `limit` jobs, newest first} for each of `names`, in one query: the store has no index on the
    schedule name, so every query scans the whole table (one per entry took 46 ms each over 37,000 jobs)."""
    out: dict[str, list[dict]] = {name: [] for name in names}
    if not out:
        return out
    sql = ("SELECT * FROM (SELECT *, json_extract(meta, '$.schedule') AS entry_name, ROW_NUMBER() OVER "
           "(PARTITION BY json_extract(meta, '$.schedule') ORDER BY id DESC) AS entry_rank FROM jobs "
           "WHERE json_extract(meta, '$.schedule') IN (%s)) WHERE entry_rank <= ? ORDER BY id DESC" % ", ".join("?" * len(out)))
    with store.reading() as con:
        rows = con.execute(sql, (*out, limit)).fetchall()
    for row in rows:
        job = dict(row)
        name = job.pop("entry_name")
        del job["entry_rank"]
        out[name].append(store.record(job))
    return out


def queue_entry(store, path, name, clock=time.time):
    """Submit entry `name` of the schedule file `path` now, through Schedule.submit, so its job is the entry's own
    `maintenance` job that the sweep counts. Nothing is submitted while a job of the entry is queued or running, or when
    the entry is missing or held. Returns (job id, None), or (None, why none was submitted)."""
    entry = next((e for e in load_entries(path, warn=lambda m: None) if e["name"] == name), None)
    if entry is None:
        return None, "the schedule has no %s entry to queue" % name
    if entry.get("held"):
        return None, "the %s entry is held" % name
    live = [j for j in entry_jobs(store, name, limit=20) if j["state"] in ("queued", "running")]
    if live:
        return None, "%s job %d is already %s" % (name, live[0]["id"], live[0]["state"])
    now = clock()
    return Schedule(store, [entry], clock=clock).submit(entry, now, now), None


class Schedule:
    """The entries and the store they submit to."""

    def __init__(self, store, entries, clock=time.time, warn=lambda m: print(
            "job-schedule: warning: " + m, file=sys.stderr, flush=True)):
        self.store, self.entries, self.clock, self.warn = store, entries, clock, warn
        self.swept_at = None
        self.path, self.seen = None, None  # the file from_file watches, and its file_key when last read

    @classmethod
    def from_file(cls, store, path, **kwargs):
        """A schedule read from `path` that reads it again at a sweep once it has changed. The file's
        key is taken before the read, so a change made during it is read at the next sweep."""
        schedule = cls(store, [], **kwargs)
        schedule.path, schedule.seen = Path(path), file_key(path)
        schedule.entries = load_entries(path, warn=schedule.warn)
        return schedule

    def reload(self):
        """Read the watched file again if it changed since the last read. A file that is unreadable, not a list or has any
        refused entry leaves the last good entries in force, with one warning per change."""
        if self.path is None:
            return False
        key = file_key(self.path)
        if key == self.seen:
            return False
        self.seen = key
        problems = []
        entries = load_entries(self.path, warn=problems.append)
        if problems:
            self.warn("%s changed but is not valid (%s%s); the last good schedule stays in force" % (
                self.path, problems[0], "; %d more" % (len(problems) - 1) if len(problems) > 1 else ""))
            return False
        self.entries = entries
        print("job-schedule: %s read again: %d entries, %d held" % (
            self.path, len(entries), sum(1 for e in entries if e.get("held"))), file=sys.stderr, flush=True)
        return True

    def state_path(self):
        return self.store.dir / STATE_NAME

    def read_state(self):
        return read_state(self.store.dir)

    def write_state(self, state):
        path = self.state_path()
        tmp = path.with_suffix(".tmp")
        with job_executor.private_files():
            tmp.write_text(json.dumps(state, sort_keys=True))
        os.replace(tmp, path)

    def due(self, entry, jobs, now):
        """The entry's due time, or None while a job of it is queued or running."""
        if any(j["state"] in ("queued", "running") for j in jobs):
            return None
        first_seen = None
        if not jobs and entry["daily"]:
            first_seen = self.first_seen(entry, now)
        return due_time(entry, jobs[0]["queued_at"] if jobs else None, now, first_seen)

    def first_seen(self, entry, now):
        """When the schedule first held this time-of-day entry that never ran: recorded in the state file at the first
        sweep that sees it, so an executor restart keeps it and the first start is the first time of day after it."""
        state = self.read_state()
        seen = first_seen_of(state, entry["name"])
        if seen is None:
            seen = now
            state.setdefault(entry["name"], {})["first_seen"] = now
            self.write_state(state)
        return seen

    def forget_first_seen(self, entry):
        """A held entry is not held by the schedule: its record is dropped, so on release it waits for its next time of day."""
        try:
            state = self.read_state()
            if isinstance(state.get(entry["name"]), dict) and state[entry["name"]].pop("first_seen", None) is not None:
                self.write_state(state)
        except Exception as exc:  # noqa: BLE001 - as for any entry
            self.warn("entry %s: %s: %s" % (entry["name"], type(exc).__name__, exc))

    def submit(self, entry: dict, due: float, now: float) -> int:
        env = dict({"HOME": str(Path.home()), "PATH": DEFAULT_PATH}, **job_executor.account_env())
        for name in (FACCI_ROOT, *listed_env()):  # the root and the site file's names reach the job; an entry's own env wins
            if os.environ.get(name):
                env[name] = os.environ[name]
        env.update(entry["env"])
        latest = due + entry["latest_start_s"] if entry["latest_start_s"] else None
        return self.store.submit(
            entry["command"], priority="maintenance", cores=entry["cores"], mem_gb=entry["mem_gb"],
            submitter="schedule", cwd=entry["cwd"] or str(Path.home()), env=env, time_limit=entry["time_limit_s"],
            latest_start=latest,
            meta=dict({"schedule": entry["name"], "due_at": due}, **({"waits_for_jobs": True} if entry.get("waits_for_jobs") else {})))

    def sweep(self, force=False):
        """Submit each due entry; returns the ids submitted. Throttled to SWEEP_SECONDS unless
        forced. A failure on one entry is one warning and the others go on."""
        now = self.clock()
        if not force and self.swept_at is not None and now - self.swept_at < SWEEP_SECONDS:
            return []
        self.swept_at = now
        self.reload()
        submitted = []
        for entry in self.entries:
            if entry.get("held"):  # shown with its reason by status(); nothing is submitted
                self.forget_first_seen(entry)
                continue
            try:
                jobs = entry_jobs(self.store, entry["name"], limit=20)
                due = self.due(entry, jobs, now)
                if due is not None and due <= now:
                    submitted.append(self.submit(entry, due, now))
            except Exception as exc:  # noqa: BLE001 - one entry's failure must not stop the others
                self.warn("entry %s: %s: %s" % (entry["name"], type(exc).__name__, exc))
        return submitted

    def status(self):
        return status(self.store, self.entries, self.clock())


def run_view(job):
    """One run for the page: its time, CPU, bytes written and result (with the executor's reason on a failure)."""
    ran = None
    if job["started_at"] is not None and job["finished_at"] is not None:
        ran = round(job["finished_at"] - job["started_at"], 1)
    return {"job": job["id"], "state": job["state"], "queued_at": job_executor.iso(job["queued_at"]),
            "started_at": job_executor.iso(job["started_at"]), "finished_at": job_executor.iso(job["finished_at"]),
            "ran_s": ran, "cpu_seconds": job["cpu_seconds"], "bytes_written": job["bytes_written"], "bytes_read": job.get("bytes_read"),
            "exit_code": job["exit_code"], "wait_reason": job["wait_reason"],
            "late": job.get("latest_start") is not None and job["started_at"] is not None and job["started_at"] >= job["latest_start"]}


WARNING_TAIL_BYTES = 65536


def last_warning(log: Optional[str]) -> Optional[str]:
    """The last `warning:` line in the tail of a job's log, or None: how a run that passes, such as an export whose disk
    is not mounted, still shows its warning on Controls."""
    if not log:
        return None
    try:
        tail = job_executor.job_log_text(log, tail=WARNING_TAIL_BYTES)  # plain or packed
    except OSError:
        return None
    found = [line.strip() for line in tail.splitlines() if re.match(r"\s*(\S+: )?warning:", line)]
    return found[-1][:500] if found else None


def status(store, entries, now):
    """Each entry with its last runs (newest first), last result and next due time. A job of it still queued or running
    has no next due time: its `state` says which."""
    out = []
    state = read_state(store.dir)
    runs_of = entries_jobs(store, [entry["name"] for entry in entries], RUNS_SHOWN)
    for entry in entries:
        jobs = runs_of[entry["name"]]
        live = next((j["state"] for j in jobs if j["state"] in ("queued", "running")), None)
        finished = [j for j in jobs if j["state"] in job_executor.FINISHED]
        due = None if live or entry.get("held") else due_time(
            entry, jobs[0]["queued_at"] if jobs else None, now, first_seen_of(state, entry["name"]))
        runs = []
        newest_done = next((j["id"] for j in jobs if j["state"] == "succeeded"), None)
        for job in jobs:
            view = run_view(job)
            if job["state"] in FAILED_STATES or job["state"] == "cancelled":
                events = store.events(job["id"])
                view["reason"] = next((e["detail"] for e in reversed(events) if e["kind"] == job["state"]
                                       and e["detail"]), None)
            elif job["id"] == newest_done:
                view["warning"] = last_warning(job.get("log"))  # a passed run that warned
            runs.append(view)
        out.append({"name": entry["name"], "command": entry["command"],
                    "cadence": ("every %g s" % entry["every_s"]) if entry["every_s"] else "daily at " + daily_text(entry),
                    "time_limit_s": entry["time_limit_s"], "latest_start_s": entry["latest_start_s"],
                    "cores": entry["cores"], "mem_gb": entry["mem_gb"],
                    "state": live or ("held" if entry.get("held") else "idle"), "held": entry.get("held"),
                    "last_result": finished[0]["state"] if finished else None,
                    "next_due": job_executor.iso(due), "runs": runs})
    return out


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Show the schedule's entries with their last runs and next due times.")
    parser.add_argument("--schedule", type=Path, default=SCHEDULE_PATH)
    parser.add_argument("--store", type=Path, default=Path(os.environ.get(FACCI_JOB_STORE) or job_executor.STORE_DIR))
    parser.add_argument("--sweep", action="store_true", help="submit what is due first (the executor does this itself)")
    args = parser.parse_args(argv)
    store = job_executor.Store(args.store)
    entries = load_entries(args.schedule)
    schedule = Schedule(store, entries)
    if args.sweep:
        print("submitted jobs: %s" % schedule.sweep(force=True))
    print(json.dumps(schedule.status(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
