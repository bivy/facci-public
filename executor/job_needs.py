"""How much a job counts for: its type and class, its declared cores and memory, and the measured need its earlier runs
show (docs/spec.md, Admission). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import math
from collections import namedtuple
from typing import Optional

PASS_RULE = "the 1-core pass"  # named in both jobs' texts


def passable(blocker: tuple, cores: float) -> bool:
    """Whether a later job that fits now and counts `cores` (need_of: its declared cores and its devices', or its
    measured need, never under half of what it declares) may start past `blocker`, the (job, (kind, text)) ahead that
    waits on the budget: only a job counting 1 core or less, and only while the blocker waits on CPU,
    at any age. A memory wait is never passed."""
    return cores <= 1 and blocker[1][0] == "cpu"


def note_passes(waits: dict, passed: dict) -> dict:
    """`waits` with each blocked job's text ending `; job M passed it`, naming the jobs that started past it
    (`passed`, {started id: blocked id}; a job that passes always fits, so it starts)."""
    by: dict = {}
    for number, blocked in passed.items():
        by.setdefault(blocked, []).append(str(number))
    return {**waits, **{b: (waits[b][0], "%s; job%s %s passed it (%s)" % (
        waits[b][1], "s" if len(ns) > 1 else "", ", ".join(ns), PASS_RULE)) for b, ns in by.items()}}


def device_needs(grant: dict, kinds: dict) -> tuple:
    """(cores, GB) the devices `grant` ({kind: count}) declare, by the budget's device `kinds`; an unknown kind adds nothing."""
    return (sum(kinds[k].cores * n for k, n in grant.items() if k in kinds),
            sum(kinds[k].mem_gb * n for k, n in grant.items() if k in kinds))


def need_of(job: dict, grant: dict, kinds: dict) -> tuple:
    """(cores, GB) admission counts for `job` holding the devices `grant`: its declaration plus the granted devices'
    declared figures, or, with a learned need (learned_needs), that need whatever it declares; a fallback start counts it
    less the declared figures of the devices it was not granted, never under NEED_LOW of what it declares for this grant."""
    extra = device_needs(grant, kinds)
    held = job["cores"] + extra[0], job["mem_gb"] + extra[1]
    if job.get("need") is None:
        return held
    missing = {k: int(n) - grant.get(k, 0) for k, n in (job.get("devices") or {}).items() if int(n) > grant.get(k, 0)}
    if not missing:
        return tuple(job["need"])
    less = device_needs(missing, kinds)
    return tuple(max(need - drop, NEED_LOW * floor) for need, drop, floor in zip(job["need"], less, held))


# Measured needs: a job type is admitted at what its finished runs used, not at what it
# declares. A class is one job type with one declaration (its cores, memory and devices), so a full test run and a
# focused one, which declare apart, learn apart. A run counts when it succeeded or failed within NEED_DAYS days and its
# whole-job sample carries SAMPLE_VERSION, the mark of the code that measures memory by physical footprint:
# an older run's figures sum resident sizes, which count shared pages once per process (version 2),
# leave out a Gradle daemon or a device, or may undercount a released daemon.
NEED_RUNS = 20  # a class's measured need reads its last this many counted runs
NEED_MIN_RUNS = 5  # counted runs a class needs before its measured need is used
NEED_DAYS = 7  # how long before now a counted run may have finished
NEED_SHARE = 0.9  # the percentile: the 90th, by nearest rank
NEED_LOW, NEED_HIGH = 0.5, 2.0  # the used need stays between half and double the declared need

# One class's figures, each a (cores, GB) pair, the devices included. `measured` is None with no counted run; `used` is
# None while the declaration applies (fewer than NEED_MIN_RUNS counted runs, or measured needs off), else the measured
# need kept within NEED_LOW to NEED_HIGH times `declared`. `runs` counts the counted runs.
Need = namedtuple("Need", "type declared measured used runs")


def job_type(job):
    """A job's type, as the page names it: `meta.type`, else `meta.job_type`, else `meta.schedule`; None for a job
    that names none."""
    meta = job.get("meta") or {}
    for key in ("type", "job_type", "schedule"):
        if isinstance(meta.get(key), str) and meta[key]:
            return meta[key]
    return None


def need_class(job):
    """The class a job's need is measured in: (type, declared cores, declared GB, its devices as sorted pairs), or None
    for a job with no type."""
    name = job_type(job)
    if name is None:
        return None
    devices = tuple(sorted((k, int(n)) for k, n in (job.get("devices") or {}).items() if int(n) > 0))
    return (name, float(job["cores"]), float(job["mem_gb"]), devices)


def declared_need(job, kinds):
    """(cores, GB) a job declares in all: its own and its devices' at their kind's declared figures."""
    cores, mem = float(job["cores"]), float(job["mem_gb"])
    for kind, count in (job.get("devices") or {}).items():
        if kind in kinds:
            cores += kinds[kind].cores * int(count)
            mem += kinds[kind].mem_gb * int(count)
    return round(cores, 3), round(mem, 3)


def run_need(run):
    """(mean cores, peak GB) of a finished run, the whole job with its devices: CPU-seconds over the seconds from its
    claim to its finish (a device job's boot included, as admission counts it from the claim); None when the run did
    not succeed or fail, or a figure is missing."""
    began, ended = run.get("started_at"), run.get("finished_at")
    if run.get("state") not in ("succeeded", "failed") or run.get("cpu_seconds") is None \
            or run.get("peak_mem_gb") is None or began is None or ended is None or ended <= began:
        return None
    return run["cpu_seconds"] / (ended - began), run["peak_mem_gb"]


def upper(values):
    """The 90th percentile (nearest rank) of `values`, never above the second largest: one run alone never decides,
    so a sample the attribution got wrong (after an executor restart a daemon can count whole twice) cannot raise a
    need."""
    ordered = sorted(values)
    value = ordered[max(math.ceil(NEED_SHARE * len(ordered)) - 1, 0)]
    return min(value, ordered[-2]) if len(ordered) > 1 else value


def full_grant(run):
    """Whether a run held every device it wants: a fallback start measured fewer devices than its class declares."""
    def counts(devices):
        return {k: int(n) for k, n in (devices or {}).items() if int(n) > 0}
    return counts(run.get("devices_granted")) == counts(run.get("devices"))


def measured_needs(runs, kinds, now, counted, on=True):
    """{class: Need} from finished `runs` (records, newest first) and the device kinds' declared figures (`kinds`).

    A run counts when it finished within NEED_DAYS days, held every device it wants (full_grant), run_need reads it and
    `counted(run)` says its whole-job sample
    is one to trust; a class reads its last NEED_RUNS counted runs. Its measured need is `upper` of their mean cores and
    of their peak memory. With NEED_MIN_RUNS counted runs, and `on`, the used need is the measured one kept within
    NEED_LOW to NEED_HIGH times the declared need. A class that declares nothing is left out:
    it starts without the budget tests."""
    found = {}
    for run in runs:
        key = need_class(run)
        if key is None or (run.get("finished_at") or 0) < now - NEED_DAYS * 86400:
            continue
        figures = found.setdefault(key, [])
        if len(figures) < NEED_RUNS and run_need(run) is not None and full_grant(run) and counted(run):
            figures.append(run_need(run))
    out = {}
    for key, figures in found.items():
        declared = declared_need({"cores": key[1], "mem_gb": key[2], "devices": dict(key[3])}, kinds)
        if declared == (0, 0):
            continue
        measured = (round(upper([c for c, _ in figures]), 2), round(upper([m for _, m in figures]), 2)) if figures else None
        used = None
        if on and measured is not None and len(figures) >= NEED_MIN_RUNS:
            used = tuple(round(min(max(value, NEED_LOW * limit), NEED_HIGH * limit), 2)
                         for value, limit in zip(measured, declared))
        out[key] = Need(key[0], declared, measured, used, len(figures))
    return out


def sized(job, needs):
    """The job as the planner sees it: with a used measured need, `need` (its class's used cores and GB, its devices
    included) and `declared_need` (the declaration in all); any other job as it is. The stored record is not changed."""
    found = needs.get(need_class(job))
    if found is None or found.used is None:
        return job
    return dict(job, need=found.used, declared_need=found.declared)


ONE_JOB_NOTE = "started by the one-job rule"
IDLE_NOTE = "started by the idle rule: no work was running"


def admitted(job: dict, one_job: bool = False, idle: bool = False, passed: Optional[int] = None) -> Optional[str]:
    """The claim event's note on how the job was admitted, or None for its declaration under the usual tests. `passed`
    is the id of the blocked job it started past, or None."""
    notes = []
    if job.get("need"):
        notes.append("admitted at %g cores and %g GB, as learned from earlier runs (declared %g cores, %g GB)"
                     % (job["need"][0], job["need"][1], job["declared_need"][0], job["declared_need"][1]))
    if one_job:
        notes.append(ONE_JOB_NOTE)
    if idle:
        notes.append(IDLE_NOTE)
    if passed is not None:
        notes.append("passed blocked job %d (%s)" % (passed, PASS_RULE))
    return "; ".join(notes) or None
