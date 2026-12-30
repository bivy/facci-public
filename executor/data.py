"""What the page and the icon read, one answer per address (docs/spec.md, Page and data). Stdlib only, Python 3.9 import-safe.

Every answer has the shape of its file in docs/sample/. Reads go through a read-only store, and what decides a job's start
(its order, its planned need, the guards) comes from the executor's own functions, so the page cannot disagree with it.
"""
from __future__ import annotations

import codecs
import itertools
import json
import platform
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

import folders
import host_budget
import job_executor as JE
import job_schedule
import job_store
import learned_needs
import messages
import paths

VERSION = "1.0"
DAY_S = 86400
RECENT_JOBS, RECENT_DAYS = 50, 7  # the Now tab's finished jobs
GRAPH_STEP_S = 300  # the load graph's points: at most 288 in a day
TYPE_DAYS = 14  # Job types, and the classes and projects of the Settings tab
PLACE_DAYS = 7
WAIT_RATIOS = (("problem", 6), ("warning", 3))  # work that wants a core over the cores there are, held for WAIT_SECONDS
WAIT_SECONDS = 120
WAIT_READ_BYTES = 16384  # the log's last lines: more than WAIT_SECONDS of them
ADMISSION_DAYS = 7  # the count by day
NOTES = (job_store.ADMISSION_EVENT, job_store.DECISION_EVENT)  # events that hold JSON for programs, not words
LOG_BYTES = 262144  # the most one read of a log answers
LAST_LINE_BYTES, LAST_LINE_LETTERS = 4096, 200  # of a failed job's log, shown as why it failed
TITLE_WORDS = {"iphone": "iPhone", "ios": "iOS"}
DISK_TITLES = (("build", "Build folders of project copies"), ("cache", "Shared caches"), ("output", "Output of finished jobs"),
               ("temporary", "Temporary files of running jobs"))
INTERPRETERS = ("python", "bash", "sh", "zsh", "node", "env", "ruby", "perl")
NOT_KNOWN = "Not known: no reading"


def type_title(kind: Optional[str]) -> str:
    """A job type in words: `iphone-build` is "iPhone build"."""
    words = [TITLE_WORDS.get(word, word) for word in (kind or "job").split("-") if word]
    text = " ".join(words)
    return text if words[0] in TITLE_WORDS.values() else text[:1].upper() + text[1:]


def job_title(job: dict) -> str:
    """The name a job's row shows: its type, its schedule entry, or for a script the file it runs."""
    if job.get("type") not in (None, "script"):
        return type_title(job["type"])
    entry = (job.get("meta") or {}).get("schedule")
    if entry:
        return type_title(entry)
    command = job["command"]
    shown = command[:command.index("-c")] if "-c" in command else command  # what follows -c is the script itself, no name
    names = [Path(word).name for word in shown if not word.startswith("-")]
    script = next((name for name in names if not name.rstrip("0123456789.").startswith(INTERPRETERS)), names[0] if names else "job")
    return "Script: %s" % script


def graph(lines: Iterable[str], since: float, cores: int, step: int = GRAPH_STEP_S) -> List[Dict[str, Any]]:
    """The load log's `lines` as one point per `step` seconds from `since`, each the mean of its figures; a step with no
    line is left out, so a gap shows as one."""
    sums: Dict[int, List[List[float]]] = {}
    for line in lines:
        try:
            sample = json.loads(line)
        except ValueError:
            continue  # a line cut by the log's own rotation, or half written
        at = JE.parse_stamp(sample.get("at")) if isinstance(sample, dict) else None
        if at is None or at < since:
            continue
        slot = sums.setdefault(int((at - since) // step), [[], [], []])
        for figures, name in zip(slot, ("cpu_busy", "mem_used_gb", "disk_free_gb")):
            if isinstance(sample.get(name), (int, float)):
                figures.append(sample[name])
    mean = lambda figures, share=1.0: round(sum(figures) / len(figures) * share, 1) if figures else None  # noqa: E731
    return [{"at": since + index * step, "cpu_cores": mean(cpu, cores / 100), "memory_gb": mean(memory), "disk_free_gb": mean(disk)}
            for index, (cpu, memory, disk) in sorted(sums.items())]


def core_wait(lines: Iterable[str], budget: host_budget.Budget, now: float) -> Optional[Dict[str, Any]]:
    """How much work wants a core: `ratio` of it to the cores there are, its `source` (`busy` cores, `runnable` threads or the
    `disk`), and `level`, `problem` or `warning` once the ratio has stayed at that line of WAIT_RATIOS for WAIT_SECONDS. None
    without a reading that counts."""
    found = []
    for line in lines:
        try:
            host = host_budget.host_of(json.loads(line))
        except ValueError:
            continue  # a line cut at the start of what was read, or half written
        if host.at is not None and host.cpu_busy_pct is not None:
            disk = host_budget.disk_bound(host, budget.disk_bound_xfrs)
            cores, source = host_budget.cpu_cores(host.cpu_busy_pct, host.runnable, budget.cpu_count, disk)
            found.append((host, cores / budget.cpu_count, source))
    if not found or not host_budget.fresh(found[-1][0], now):
        return None
    newest, ratio, source = found[-1]

    def held(least: float) -> bool:
        stayed = [host.at for host, _, _ in itertools.takewhile(lambda one: one[1] >= least, reversed(found))]
        return bool(stayed) and newest.at - stayed[-1] >= WAIT_SECONDS
    return {"ratio": round(ratio, 1), "source": source, "level": next((level for level, least in WAIT_RATIOS if held(least)), None)}


def busy_seconds(runs: Iterable[Tuple[float, float]], start: float, end: float) -> float:
    """How long at least one of the `runs`, (start, end) each, was going between `start` and `end`."""
    busy, reached = 0.0, start
    for began, ended in sorted(runs):
        began, ended = max(began, reached), min(ended, end)
        if ended > began:
            busy, reached = busy + ended - began, ended
    return busy


def by_day(jobs: List[dict], now: float, days: int = ADMISSION_DAYS) -> List[Dict[str, Any]]:
    """The last `days` local days that started a job: how many, how long one was running, and how long they waited in all."""
    runs = [(job["started_at"], job["finished_at"] or now) for job in jobs if job["started_at"] is not None]
    midnight, out = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0), []
    for back in range(days - 1, -1, -1):
        start, end = ((midnight - timedelta(days=back - more)).timestamp() for more in (0, 1))
        mine = [job for job in jobs if job["started_at"] is not None and start <= job["started_at"] < end]
        if mine:
            out.append({"day": (midnight - timedelta(days=back)).strftime("%Y-%m-%d"), "jobs": len(mine),
                        "busy_seconds": round(busy_seconds(runs, start, end)),
                        "wait_seconds": round(sum(job["started_at"] - job["queued_at"] for job in mine))})
    return out


class Data:
    """The answers over one store. `store_dir` and `load_path` default to this Mac's own executor."""

    def __init__(self, store_dir: Union[str, Path, None] = None, load_path: Union[str, Path, None] = None,
                 clock: Callable[[], float] = time.time, disk: Callable[[Path], Any] = shutil.disk_usage) -> None:
        self.dir = Path(store_dir or JE.STORE_DIR)
        self.load_path = Path(load_path or JE.LOAD_PATH)
        self.clock, self.disk = clock, disk
        self.store = JE.Store(self.dir, clock=clock, readonly=True)
        self.store.budget()  # loads the device kinds once, before the server's threads ask for them side by side
        self.writing = threading.Lock()  # settings are read, changed and written whole

    def _there(self) -> bool:
        """Whether an executor ever ran here; a reader never makes the store."""
        return self.store.db_path.exists()

    # --- jobs ---------------------------------------------------------------------------------

    def _row(self, job: dict, now: float, need: Tuple[Dict[str, float], Dict[str, float]], place: Optional[int] = None) -> Dict[str, Any]:
        """A job as the lists show it; `need` is its (declared, planned), `place` its place in the queue, None for a wait that
        holds back no one."""
        wait = None if job["state"] != "queued" else {
            "kind": job["wait_kind"], "reason": job["wait_reason"], "seconds": round(max(now - job["queued_at"], 0)), "place": place}
        ran = job["finished_at"] - job["started_at"] if job["finished_at"] and job["started_at"] else 0
        used = {"cores": round(job["cpu_seconds"] / ran, 1) if job["cpu_seconds"] is not None and ran > 0 else None,
                "memory_gb": None if job["peak_mem_gb"] is None else round(job["peak_mem_gb"], 1)}
        declared, planned = need
        unwell = job["state"] in JE.FINISHED and job["state"] != "succeeded"
        return {"id": job["id"], "state": job["state"], "title": job_title(job), "type": job["type"], "class": job["priority"],
                "parent": job["parent"], "resource_key": job["resource_key"], "project": job["project"], "added_by": job["added_by"],
                "labels": job["labels"], "added_at": job["queued_at"], "started_at": job["started_at"], "finished_at": job["finished_at"],
                "usual": learned_needs.usual(self.store, job), "wait": wait, "exit_code": job["exit_code"],
                "raised": {"by": job["raised_by"], "at": job["raised_at"]} if job["raised"] else None,
                "detail": self._why_ended(job) if unwell else None, "devices": job["devices"],
                **{name: {"declared": declared[name], "planned": planned[name], "used": used[name]} for name in used},
                "places": self.store.places(job["id"])}

    def _why_ended(self, job: dict) -> Optional[str]:
        """What the executor noted at the job's end; for a failure it noted nothing of, the exit code and the log's last line."""
        said = messages.why_cancelled(self.store, job) if job["state"] == "cancelled" else next(
            (event["detail"] for event in reversed(self.store.events(job["id"])) if event["kind"] == job["state"]), None)
        if said or job["state"] != "failed":
            return said or None
        try:
            lines = JE.job_log_text(job["log"], tail=LAST_LINE_BYTES).split("\n")
        except OSError:  # no log, or one that cannot be read: the exit code stands alone
            lines = []
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
        return "exit code %s%s" % (job["exit_code"], last and ": %s" % last[:LAST_LINE_LETTERS])

    def _rows(self, jobs: List[dict], budget: Any, now: float) -> List[Dict[str, Any]]:
        return [self._row(job, now, need) for job, need in zip(jobs, self._planned(jobs, budget, now))]

    def _queue(self, queued: List[dict], budget: Any, now: float) -> List[Dict[str, Any]]:
        """The waiting jobs in start order; those that hold no place in line come after the placed ones."""
        if (self.dir / JE.DISK_HOLD_FILE).exists():
            queued = [dict(job, disk_first=True) if JE.is_cleanup(job) else job for job in queued]
        ordered = JE.start_order(queued)
        placed = [job for job in ordered if JE.holds_place(job["wait_kind"], job["wait_reason"])]
        ordered = placed + [job for job in ordered if job not in placed]
        return [self._row(job, now, need, place if place <= len(placed) else None)
                for place, (job, need) in enumerate(zip(ordered, self._planned(ordered, budget, now)), 1)]

    def _planned(self, jobs: List[dict], budget: Any, now: float) -> List[Tuple[Dict[str, float], Dict[str, float]]]:
        """(declared, planned) cores and memory of each job, its devices included, as admission counts them."""
        if not jobs:
            return []
        sized = learned_needs.planned(self.store, jobs, budget, now)
        if sized is None:
            needs = self.store.needs(now, budget)
            sized = [JE.sized(job, needs) for job in jobs]
        size = lambda need: {"cores": need[0], "memory_gb": need[1]}  # noqa: E731
        out = []
        for job in sized:
            declared = job.get("declared_need") or JE.declared_need(job, budget.devices)
            out.append((size(declared), size(job.get("need") or declared)))
        return out

    def job(self, number: int) -> Optional[Dict[str, Any]]:
        """One job in full, or None when there is none of that number."""
        job = self.store.job(number) if self._there() else None
        if job is None:
            return None
        now, budget = self.clock(), self.store.budget()
        [row] = self._rows([job], budget, now)
        if job["state"] == "queued":
            queue = self._queue(self.store.jobs(states=("queued",)), budget, now)
            row = next((found for found in queue if found["id"] == job["id"]), row)
        held = [{key: folder[key] for key in ("kind", "name", "path", "shared", "bytes", "delete_at", "freed_at")}
                for folder in self.store.folder_rows(job=job["id"])]
        ended = job["state"] in JE.FINISHED
        return dict(row, at=now, project_root=job["project_root"], cwd=job["cwd"], command=job["command"], attempt=job["attempt"],
                    folders=held, watched=job["watched"], detail=self._why_ended(job) if ended else None, log=job["log"],
                    events=[{key: event[key] for key in ("at", "kind", "detail")} for event in self.store.events(job["id"]) if event["kind"] not in NOTES],
                    can={"cancel": not ended, "free": ended and any(self._freeable(folder) for folder in held),
                         "raise": job["state"] == "queued" and not job["raised"], "lower": job["state"] == "queued" and job["raised"]})

    @staticmethod
    def _freeable(folder: dict) -> bool:
        """Whether the folder is one the executor made for a job and still holds; a folder the caller named never is."""
        return (folder["kind"] in ("temporary", "output") and folder["freed_at"] is None
                and paths.executor_folder() in Path(folder["path"]).parents)

    def log(self, number: int, start: int) -> Optional[Dict[str, Any]]:
        """A job's log from byte `start`, or from that many bytes before its end when negative."""
        job = self.store.job(number) if self._there() else None
        if job is None:
            return None
        over = job["state"] in JE.FINISHED
        try:
            with open(job["log"], "rb") as handle:
                size = handle.seek(0, 2)
                at = max(size + start, 0) if start < 0 else min(start, size)
                handle.seek(at)
                raw = handle.read(LOG_BYTES)
        except FileNotFoundError:  # not started, or an old log that was packed
            try:
                whole = JE.job_log_bytes(job["log"])
            except FileNotFoundError:
                whole = b""
            size = len(whole)
            at = max(size + start, 0) if start < 0 else min(start, size)
            raw = whole[at:at + LOG_BYTES]
        last = over and at + len(raw) >= size
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text = decoder.decode(raw, final=last)  # a letter cut at the end is left for the next read
        return {"text": text, "next": at + len(raw) - len(decoder.getstate()[0]), "ended": last}

    # --- the Now tab --------------------------------------------------------------------------

    def _log_tail(self) -> List[str]:
        try:
            with open(self.load_path, "rb") as log:
                log.seek(max(log.seek(0, 2) - WAIT_READ_BYTES, 0))
                return log.read().decode("utf-8", "replace").splitlines()
        except FileNotFoundError:
            return []

    def _load(self, host: Any, budget: Any, now: float) -> Dict[str, Any]:
        return {"at": host.at, "cpu_cores": None if host.cpu_busy_pct is None else round(host.cpu_busy_pct * budget.cpu_count / 100, 1),
                "cpu_total": budget.cpu_count, "cpu_target_pct": budget.cpu_target_pct, "memory_gb": host.mem_used_gb,
                "memory_target_gb": budget.target_line_gb, "memory_stop_gb": budget.stop_line_gb,
                "memory_total_gb": JE.host_memory_gb(), "memory_pressure": host.pressure, "core_wait": core_wait(self._log_tail(), budget, now),
                **self._disk()}

    @staticmethod
    def _devices(running: List[dict], budget: Any) -> List[Dict[str, Any]]:
        """Each kind of device: how many jobs may have at once, how many are held, and the jobs that hold them."""
        held, out = [(job, job["devices_granted"] or job["devices"]) for job in running], []
        for kind, figures in sorted(budget.devices.items()):
            holders = [(job, int(devices[kind])) for job, devices in held if devices.get(kind)]
            out.append({"kind": kind, "title": type_title(kind), "count": figures.cap,
                        "held": sum(count for _, count in holders),
                        "holders": [{"job": job["id"], "title": job_title(job)} for job, _ in holders]})
        return out

    def _disk(self) -> Dict[str, float]:
        usage = self.disk(next(folder for folder in (self.dir, *self.dir.parents) if folder.exists()))
        return {"disk_free_gb": round(usage.free / JE.GIB, 1), "disk_total_gb": round(usage.total / JE.GIB, 1)}

    def _host(self, now: float) -> Any:
        """The machine's reading, or one with no figures when there is none that counts."""
        host = JE.read_host(self.load_path)
        return host if JE.fresh(host, now) else JE.NO_HOST

    def _guards(self, host: Any, running: bool) -> Dict[str, Any]:
        """The two guards as the last pass left them; a stopped executor guards nothing, so they are not known."""
        disk: Dict[str, Any] = {"active": None, "text": NOT_KNOWN, "free_gb": None, "hold_gb": JE.DISK_HOLD_GB, "resume_gb": JE.DISK_RESUME_GB}
        if running:
            free, held = self._disk()["disk_free_gb"], (self.dir / JE.DISK_HOLD_FILE).exists()
            disk.update(active=held, free_gb=free,
                        text="%.1f GB free; new jobs wait until %d GB" % (free, JE.DISK_RESUME_GB) if held else "Clear")
        memory: Dict[str, Any] = {"active": None, "text": NOT_KNOWN, "level": None}
        if running and host.pressure is not None:
            short = host.pressure >= JE.CRITICAL_PRESSURE
            memory = {"active": short, "text": "Memory is short; nothing starts" if short else "Clear", "level": host.pressure}
        return {"low_disk": disk, "memory_pressure": memory}

    def _executor(self) -> Dict[str, Any]:
        try:
            last_pass: Optional[float] = (self.dir / JE.PASS_FILE).stat().st_mtime
        except FileNotFoundError:
            last_pass = None
        paused = self.store.paused()
        running = JE.executor_running(self.store)
        return {"state": "stopped" if not running else "paused" if paused else "running",
                "since": (self.dir / "executor.lock").stat().st_mtime if running else None,
                "last_pass_at": last_pass, "paused_by": paused["by"] if paused else None, "paused_at": paused["at"] if paused else None}

    def state(self) -> Dict[str, Any]:
        """The Now tab and the icon."""
        now, live, ended = self.clock(), [], []
        if self._there():
            live = self.store.jobs(states=("queued", "running"))
            ended = self.store.finished_runs(now - RECENT_DAYS * DAY_S, states=tuple(sorted(JE.FINISHED)))[:RECENT_JOBS]
        host, executor = self._host(now), self._executor()
        up, budget = executor["state"] != "stopped", self.store.budget()
        running = sorted((job for job in live if job["state"] == "running"), key=lambda job: (job["started_at"] or 0, job["id"]))
        queued = [job for job in live if job["state"] == "queued"]
        return {"version": VERSION, "at": now, "machine": platform.node().split(".")[0].replace("-", " "), "executor": executor,
                "load": self._load(host, budget, now) if up or host.at is not None else None,
                "guards": self._guards(host, up), "counts": {"running": len(running), "queued": len(queued)},
                "devices": self._devices(running, budget), "running": self._rows(running, budget, now),
                "queued": self._queue(queued, budget, now), "recent": self._rows(ended, budget, now)}

    def load(self) -> Dict[str, Any]:
        """The 24-hour graph."""
        now, cores, lines = self.clock(), self.store.budget().cpu_count, []
        for path in (self.load_path.with_name(self.load_path.name + ".1"), self.load_path):  # a log just rotated goes on in both
            if path.exists():
                lines += path.read_text(errors="replace").splitlines()
        return {"since": now - DAY_S, "until": now, "step_seconds": GRAPH_STEP_S, "cpu_total": cores,
                "memory_total_gb": JE.host_memory_gb(), "disk_total_gb": self._disk()["disk_total_gb"],
                "points": graph(lines, now - DAY_S, cores)}

    # --- the other tabs -----------------------------------------------------------------------

    def types(self) -> Dict[str, Any]:
        now = self.clock()
        return {"since": now - TYPE_DAYS * DAY_S, "until": now, "types": learned_needs.classes(self.store, now) if self._there() else []}

    def disk_use(self) -> Dict[str, Any]:
        now, there = self.clock(), self._there()
        held = [row for row in self.store.folder_rows() if row["freed_at"] is None
                and paths.executor_folder() in Path(row["path"]).parents] if there else []
        totals = []
        for kind, title in DISK_TITLES:
            mine = [row for row in held if row["kind"] == kind]
            totals.append({"kind": kind, "title": title, "count": len(mine), "bytes": sum(row["bytes"] or 0 for row in mine)})
        since = now - PLACE_DAYS * DAY_S
        return {"at": now, "free_bytes": self.disk(next(f for f in (self.dir, *self.dir.parents) if f.exists())).free,
                "held_bytes": sum(row["bytes"] for row in totals), "totals": totals,
                "largest": folders.holds(self.store) if there else [],
                "places": {"since": since, "rows": [dict(row, title=type_title(row["type"])) for row in self.store.place_counts(since)]
                           if there else []},
                "unwatched_types": [{key: row[key] for key in ("type", "reason", "at")} for row in self.store.unwatched()] if there else []}

    def _latest(self) -> List[dict]:
        return self.store.jobs(since=self.clock() - TYPE_DAYS * DAY_S) if self._there() else []

    def _classes(self, jobs: List[dict], budget: Any, now: float) -> List[Dict[str, Any]]:
        """What each kind of job is planned at, most runs first: its newest job stands for the kind."""
        kinds: Dict[tuple, List[dict]] = {}
        for job in jobs:
            if job["type"]:
                kinds.setdefault((job["project"], job["type"], job["resource_key"], json.dumps(job["devices"], sort_keys=True)), []).append(job)
        newest = [mine[-1] for mine in kinds.values()]
        rows = [{"type": job["type"], "title": type_title(job["type"]), "resource_key": job["resource_key"], "project": job["project"],
                 "declared": declared, "planned": planned, "runs": sum(one["state"] in ("succeeded", "failed") for one in mine)}
                for job, mine, (declared, planned) in zip(newest, kinds.values(), self._planned(newest, budget, now))]
        return sorted(rows, key=lambda row: (-row["runs"], row["title"], row["resource_key"] or ""))

    def _schedule(self, now: float) -> List[Dict[str, Any]]:
        path = self.dir / job_schedule.SCHEDULE_PATH.name
        entries = job_schedule.load_entries(path) if path.exists() and self._there() else []
        rows = []
        for entry, status in zip(entries, job_schedule.status(self.store, entries, now) if entries else []):
            ended = [run for run in status["runs"] if run["state"] in JE.FINISHED]
            rows.append({"name": entry["name"], "title": type_title(entry["name"]), "added_by": "this Mac",
                         "every_seconds": entry["every_s"], "daily": job_schedule.daily_times(entry), "held": entry["held"],
                         "cores": entry.get("cores"), "memory_gb": entry.get("mem_gb"),
                         "last": {"job": ended[0]["job"], "state": ended[0]["state"], "finished_at": JE.parse_stamp(ended[0]["finished_at"]),
                                  "seconds": ended[0]["ran_s"],
                                  "text": ended[0].get("reason") or ended[0].get("warning")} if ended else None,
                         "last_runs": [run["state"] for run in ended], "next_at": JE.parse_stamp(status["next_due"])})
        return rows

    def settings(self) -> Dict[str, Any]:
        now, budget, jobs = self.clock(), self.store.budget(), self._latest()
        host = self._host(now)
        line = lambda name, title, unit, value, note, low, high: {  # noqa: E731
            "name": name, "title": title, "value": getattr(budget, name), "unit": unit, "now": value, "note": note, "low": low, "high": high}
        most = JE.host_memory_gb()
        in_use = self._devices([job for job in jobs if job["state"] == "running"], budget)
        return {"at": now, "capacity": [
                    line("cpu_target_pct", "CPU target", "%", host.cpu_busy_pct, "new jobs wait above it", JE.CPU_TARGET_MIN_PCT, JE.CPU_TARGET_MAX_PCT),
                    line("target_line_gb", "Memory target", "GB", host.mem_used_gb, "new jobs wait above it", JE.MEM_LINE_MIN_GB, most),
                    line("stop_line_gb", "Memory stop", "GB", host.mem_used_gb, "nothing starts above it", JE.MEM_LINE_MIN_GB, most)],
                "devices": [{"kind": one["kind"], "title": "%ss at once" % one["title"], "count": one["count"], "running": one["held"],
                             "low": JE.DEVICE_COUNT_MIN, "high": JE.DEVICE_COUNT_MAX} for one in in_use],
                "guards": self._guards(host, self._executor()["state"] != "stopped"),
                "admission": {"classes": self._classes(jobs, budget, now), "days": by_day(jobs, now)},
                "schedule": self._schedule(now)}

    # --- writes: each raises ValueError with the words to show -----------------------------------

    def _writer(self) -> Any:
        if not self._there():
            raise ValueError("no executor has run on this Mac yet")
        return JE.Store(self.dir, clock=self.clock)

    def pause(self, change: Any) -> None:
        if not isinstance(change, dict) or not isinstance(change.get("paused"), bool):
            raise ValueError('send {"paused": true} or {"paused": false}')
        store = self._writer()
        (store.pause if change["paused"] else store.resume)("page")

    def cancel(self, number: int) -> None:
        if not any(self._writer().cancel(job_id=number, by="page").values()):
            raise ValueError("job %d is not queued or running" % number)

    def put_first(self, number: int) -> None:
        self._writer().mark(True, number, by="page")

    def put_back(self, number: int) -> None:
        self._writer().mark(False, number, by="page")

    def free(self, number: int) -> None:
        folders.free(self._writer(), number)

    def change_settings(self, change: Any) -> None:
        if not isinstance(change, dict) or len(change) != 1 or not set(change) <= {"capacity", "devices"}:
            raise ValueError('send one of "capacity" and "devices"')
        (name, value), = change.items()
        with self.writing:
            self._writer().set_budget(value if name == "capacity" else {"devices": value}, by="page")
