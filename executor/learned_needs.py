"""What a class of jobs needed before (docs/spec.md, Admission). Python 3.9 import-safe."""
from __future__ import annotations

import math
import statistics
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

RUNS = 20  # a figure reads at most this many runs, the newest
MIN_RUNS = 5  # runs a class or a type needs before its figure counts
SHARE = 0.9  # the percentile of a need: the 90th, by nearest rank
KEPT_DAYS = 30  # how long the store keeps a finished job (job_logs.RECORDS_DAYS)
TYPES_DAYS = 14  # the days /api/types covers

Need = Tuple[float, float]  # (cores, GB), the job's devices included
_read: Dict[str, Tuple[tuple, "Figures"]] = {}  # per store: the last figures and what they were read at


def devices_of(counts: Optional[dict]) -> tuple:
    return tuple(sorted((kind, int(n)) for kind, n in (counts or {}).items() if int(n) > 0))


def class_of(job: dict) -> tuple:
    """(project, type, resource key, devices): jobs of one class learn together."""
    return job.get("project"), job.get("type"), job.get("resource_key"), devices_of(job.get("devices"))


def type_of(job: dict) -> tuple:
    """(type, devices): what a class with too few runs reads."""
    return job.get("type"), devices_of(job.get("devices"))


def seconds_of(run: dict) -> Optional[float]:
    """How long a run that succeeded took; a failed or cancelled run says nothing about the usual time."""
    began, ended = run.get("started_at"), run.get("finished_at")
    return ended - began if run.get("state") == "succeeded" and began is not None and ended is not None else None


def used_of(run: dict) -> Optional[Need]:
    """(mean cores, peak GB) of a run that succeeded with every device it asked for, else None: a build that fails in
    seconds says nothing of what a build needs."""
    began, ended = run.get("started_at"), run.get("finished_at")
    if run.get("state") != "succeeded" or began is None or ended is None or ended <= began \
            or run.get("cpu_seconds") is None or run.get("peak_mem_gb") is None \
            or devices_of(run.get("devices_granted")) != devices_of(run.get("devices")):
        return None
    return run["cpu_seconds"] / (ended - began), run["peak_mem_gb"]


def upper(values: List[float]) -> float:
    """The 90th percentile (nearest rank), never above the second largest: one run alone never decides."""
    ordered = sorted(values)
    value = ordered[max(math.ceil(SHARE * len(ordered)) - 1, 0)]
    return min(value, ordered[-2]) if len(ordered) > 1 else value


def need_of(used: List[Need]) -> Need:
    return round(upper([c for c, _ in used]), 2), round(upper([m for _, m in used]), 2)


def keep(found: Dict[tuple, list], group: tuple, figure: Any) -> None:
    values = found.setdefault(group, [])
    if figure is not None and len(values) < RUNS:
        values.append(figure)


class Figures:
    """The newest RUNS figures of each class and of each type, from `runs` newest first."""

    def __init__(self, runs: List[dict]) -> None:
        self.used: Dict[tuple, List[Need]] = {}
        self.seconds: Dict[tuple, List[float]] = {}
        for run in runs:
            if run.get("type") is None:
                continue
            for group in (class_of(run), type_of(run)):
                keep(self.used, group, used_of(run))
                keep(self.seconds, group, seconds_of(run))

    @staticmethod
    def of(found: Dict[tuple, list], job: dict) -> Tuple[Optional[list], str]:
        """(figures, "key" or "type") of the job's class, else of its type, else (None, "")."""
        for group, source in ((class_of(job), "key"), (type_of(job), "type")):
            if len(found.get(group, ())) >= MIN_RUNS:
                return found[group], source
        return None, ""


def figures(store: Any, now: float) -> Figures:
    """The store's figures, read again after a finish and at least each minute: a pass every few seconds asks."""
    at = (store.last_finish(), int(now // 60))
    kept = _read.get(str(store.dir))
    if kept is None or kept[0] != at:
        kept = _read[str(store.dir)] = at, Figures(store.finished_runs(now - KEPT_DAYS * 86400, light=True))
    return kept[1]


def declared(job: dict, kinds: dict) -> Need:
    """What a job declares in all: its own and its devices' at their kind's declared figures."""
    cores, mem = float(job["cores"]), float(job["mem_gb"])
    for kind, count in devices_of(job.get("devices")):
        if kind in kinds:
            cores, mem = cores + kinds[kind].cores * count, mem + kinds[kind].mem_gb * count
    return round(cores, 3), round(mem, 3)


def planned(store: Any, jobs: List[dict], budget: Any, now: float) -> Optional[List[dict]]:
    """The queued and running `jobs`, each with `need` and `declared_need` ((cores, GB), its devices included) where its
    class or its type is known; None, with measured needs set off, leaves them to their declarations. A job that declares
    nothing starts without the budget tests, so it stays as it is."""
    if not budget.measured_needs:
        return None
    found = figures(store, now)
    out = []
    for job in jobs:
        used = found.of(found.used, job)[0] if job.get("type") is not None else None
        told = declared(job, budget.devices)
        out.append(dict(job, need=need_of(used), declared_need=told) if used and told != (0, 0) else job)
    return out


def usual(store: Any, job: dict) -> Optional[Dict[str, Any]]:
    """{"seconds", "runs", "from"} of the job's class, `from` being `key` or `type`; None when not known."""
    if job.get("type") is None:
        return None
    found = figures(store, store.clock())
    seconds, source = found.of(found.seconds, job)
    return {"seconds": round(statistics.median(seconds)), "runs": len(seconds), "from": source} if seconds else None


def title(name: str) -> str:
    """A type as the page shows it: `iphone-build` reads "iPhone build"."""
    return name.replace("-", " ").capitalize().replace("Iphone", "iPhone")


def _middle(values: List[float]) -> Dict[str, Any]:
    return {"median": round(statistics.median(values), 1), "high": round(upper(values), 1)}


def spread(runs: List[dict], value: Callable[[dict], Optional[float]]) -> List[Dict[str, Any]]:
    """[{"day", "runs", "median", "high"}] of `value(run)` for each day a run ended, the oldest first."""
    days: Dict[str, List[float]] = {}
    for run in runs:
        figure = value(run)
        if figure is not None:
            days.setdefault(time.strftime("%Y-%m-%d", time.localtime(run["finished_at"])), []).append(figure)
    return [{"day": day, "runs": len(found), **_middle(found)} for day, found in sorted(days.items())]


def key_row(key: Optional[str], runs: List[dict]) -> Dict[str, Any]:
    seconds = [s for s in map(seconds_of, runs) if s is not None]
    used = [u for u in map(used_of, runs) if u is not None]
    cores, mem = (round(v, 1) for v in need_of(used)) if used else (None, None)
    return {"resource_key": key, "runs": len(runs), "usual_seconds": round(statistics.median(seconds)) if seconds else None,
            "memory_gb": mem, "cores": cores}


def _last_day(runs: List[dict]) -> Dict[str, Any]:
    """What the `runs` of the last 24 hours took: a figure none of them measured is null."""
    used = [u for u in map(used_of, runs) if u is not None]
    figures = {"seconds": [s for s in map(seconds_of, runs) if s is not None], "memory_gb": [mem for _, mem in used], "cores": [cores for cores, _ in used]}
    return {"runs": len(runs), "failed": _failures(runs), "cpu_minutes": round(sum(run.get("cpu_seconds") or 0 for run in runs) / 60),
            **{name: _middle(values) if values else None for name, values in figures.items()}}


def _failures(runs: List[dict]) -> int:
    return sum(run["state"] == "failed" for run in runs)


def classes(store: Any, now: float) -> List[Dict[str, Any]]:
    """The rows of /api/types: the most CPU time in the last day first, then the most runs."""
    types: Dict[str, List[dict]] = {}
    for run in store.finished_runs(now - TYPES_DAYS * 86400, light=True):
        if run.get("type") is not None:
            types.setdefault(run["type"], []).append(run)
    rows = []
    for name, runs in types.items():
        keys: Dict[Optional[str], List[dict]] = {}
        for run in runs:
            keys.setdefault(run.get("resource_key"), []).append(run)
        rows.append({
            "type": name, "title": title(name), "runs": len(runs), "failed": _failures(runs),
            "last_day": _last_day([run for run in runs if run["finished_at"] > now - 86400]),
            "days": {"seconds": spread(runs, seconds_of),
                     "memory_gb": spread(runs, lambda r: (used_of(r) or (None, None))[1]),
                     "cores": spread(runs, lambda r: (used_of(r) or (None, None))[0])},
            "keys": sorted((key_row(key, found) for key, found in keys.items()), key=lambda r: -r["runs"]),
        })
    return sorted(rows, key=lambda row: (-row["last_day"]["cpu_minutes"], -row["runs"], row["type"]))
