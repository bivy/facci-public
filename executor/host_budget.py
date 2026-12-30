"""The host budget (`budget.json` in the store folder) and the reading of the host it is held against: busy CPU, used
memory, memory pressure, disk work and the Docker VM (docs/spec.md, Admission). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import json
import os
import subprocess
from collections import namedtuple
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import job_devices
import paths
from facci_util import HOST_STALE_SECONDS

LOAD_PATH = paths.load_folder() / "load.jsonl"
READING_NAME = "load-now.json"  # the sampler's 15-second reading, beside the load log

# The five priority classes, highest first. A class sets the memory line, the relief and a child's class.
PRIORITIES = ("landing", "child", "checks", "worker", "maintenance")
RANK = {name: rank for rank, name in enumerate(PRIORITIES)}

# Work that finishes something started goes up to the stop line; new work stops at the target line (Admission).
STOP_LINE_PRIORITIES = frozenset({"landing", "child"})
CRITICAL_PRESSURE = 4  # kern.memorystatus_vm_pressure_level's critical step
SATURATED_PCT = 95  # from this busy share every core is taken, and the runnable threads are the CPU reading
DISK_BOUND_XFRS = 8000  # the default of the budget setting `disk_bound_xfrs`: disk transfers a second, the mean of the sampler's last readings, from which the host is disk-bound
RELIEVE_SECONDS = 60  # at critical pressure one job is queued again at most this often


@dataclass
class Budget:
    """The one host budget: a CPU target, two memory lines, and a count for each named resource.

    `budget.json` in the store folder overrides any field. A named resource the file does not list has a count of 1.
    `devices` holds each device kind's cap and one device's declared cores and memory (job_devices.kinds).
    `measured_needs` admits each job type at its measured need; off, every job at its declaration."""
    cpu_count: int = field(default_factory=lambda: os.cpu_count() or 1)
    cpu_target_pct: float = 80
    disk_bound_xfrs: float = DISK_BOUND_XFRS  # the disk line: from this many disk transfers a second the host is disk-bound
    target_line_gb: float = 49
    stop_line_gb: float = 51
    resources: dict = field(default_factory=dict)  # a phone is a device kind, not a resource
    devices: dict = field(default_factory=lambda: job_devices.kinds(None))  # {kind: job_devices.DeviceKind}
    measured_needs: bool = True
    docker_vm_gb: float = 0  # the Docker VM's memory held for this pass while a docker job is live (Executor.docker_budget); not a setting

    @property
    def cpu_target(self):
        return self.cpu_count * self.cpu_target_pct / 100

    def count(self, name):
        return int(self.resources.get(name, 1))


def declares_docker(job):
    """Whether the job's type declares that it uses Docker: `meta.docker`, set where the job is submitted."""
    return bool((job.get("meta") or {}).get("docker"))


def docker_meta(entry):
    """The `meta` a job of this type carries so admission reserves the Docker VM: {"docker": True} when
    `entry` declares the `docker` toolchain (a job type's `toolchains`) or already carries a `docker` mark, else {}."""
    return {"docker": True} if entry.get("docker") or "docker" in (entry.get("toolchains") or {}) else {}


def vm_note(budget, held):
    """The memory wait's closing note when the Docker VM's reservation is in its figures (held in the reading, or added to the
    job's need): ` (8.3 GB held for the Docker VM)`, else empty."""
    return " (%g GB held for the Docker VM)" % budget.docker_vm_gb if held else ""


def trim_optional(want, least, optional, available):
    """`want` and `least` with each optional device kind cut to the devices free now (`available(kind)`); a kind none is free for goes."""
    spare = {k: min(want[k], available(k)) for k in optional}
    return (dict({k: n for k, n in want.items() if k not in optional}, **{k: n for k, n in spare.items() if n}),
            dict(least, **{k: n for k, n in spare.items() if n}))


DOCKER_INFO_SECONDS = 10  # how long `docker info` may take


def read_docker_vm_gb(run=subprocess.run):
    """The Docker VM's configured memory in GB (`docker info` MemTotal bytes over 10^9, about 8.3 on one Mac), or None when
    docker is missing, slow, fails or prints no positive number."""
    try:
        done = run(["docker", "info", "--format", "{{.MemTotal}}"], capture_output=True, text=True, timeout=DOCKER_INFO_SECONDS)
        size = float(done.stdout.strip()) / 1e9 if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return size if size is not None and size > 0 else None


DEVICE_COUNT_MIN, DEVICE_COUNT_MAX = 1, 16  # a device kind's count (its `cap`) from the page: whole, from one to this many
DEVICE_FIELDS = {"count": "cap", "cores": "cores", "mem_gb": "mem_gb"}  # what a device change names -> the key in budget.json


def host_memory_gb():
    """The host's physical memory in GB (one decimal), or None when the system does not say; the upper bound of a memory line."""
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30, 1)
    except (ValueError, OSError, AttributeError):
        return None


def check_device_changes(devices: object, kinds: dict, host_cores: int, host_gb: Optional[float]) -> dict:
    """The page's device change: `devices` is {kind: {count?, cores?, mem_gb?}} for the kinds in `kinds`
    ({kind: job_devices.DeviceKind}). The count is a whole number from DEVICE_COUNT_MIN to DEVICE_COUNT_MAX; cores are above
    0 and at most `host_cores`; memory is above 0 and at most `host_gb` (unchecked above when None). Returns {kind:
    {key in budget.json: value}}; ValueError for the first bad entry, so nothing is written for any."""
    if not isinstance(devices, dict) or not devices:
        raise ValueError("devices names one or more kinds, each with count, cores or mem_gb, not %r" % (devices,))
    found: dict = {}
    for kind, figures in devices.items():
        if kind not in kinds:
            raise ValueError("no device kind %s (the kinds are %s)" % (kind, ", ".join(sorted(kinds))))
        if not isinstance(figures, dict) or not figures or not set(figures) <= set(DEVICE_FIELDS):
            raise ValueError("device kind %s takes count, cores or mem_gb, not %r" % (kind, figures))
        found[kind] = {}
        for name, value in figures.items():
            label = "memory" if name == "mem_gb" else name
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
                raise ValueError("the %s of %s is a number, not %r" % (label, kind, value))
            if name == "count" and (value != int(value) or not DEVICE_COUNT_MIN <= value <= DEVICE_COUNT_MAX):
                raise ValueError("the count of %s is a whole number from %d to %d, not %r" % (kind, DEVICE_COUNT_MIN, DEVICE_COUNT_MAX, value))
            if name == "cores" and not 0 < value <= host_cores:
                raise ValueError("the cores of %s are above 0 and at most the host's %d, not %r" % (kind, host_cores, value))
            if name == "mem_gb" and not (value > 0 and (host_gb is None or value <= host_gb)):
                raise ValueError("the memory of %s is above 0 GB and at most the host's memory, %s GB, not %r" % (kind, host_gb, value))
            found[kind][DEVICE_FIELDS[name]] = int(value) if name == "count" else value
    return found


def apply_device_changes(data: dict, found: dict, kinds: dict) -> dict:
    """Write the checked device changes `found` (check_device_changes) into `data`, budget.json's content, keeping every
    other key of each kind's entry. Returns {"devices.<kind>.<count|cores|mem_gb>": [before, after]} for the figures that
    changed, `before` read from `kinds` ({kind: job_devices.DeviceKind}, the live figures)."""
    entries = dict(data["devices"]) if isinstance(data.get("devices"), dict) else {}
    done = {}
    for kind, figures in found.items():
        entries[kind] = dict(entries[kind] if isinstance(entries.get(kind), dict) else {}, **figures)
        for name, key in DEVICE_FIELDS.items():
            before = getattr(kinds[kind], key)
            if key in figures and figures[key] != before:
                done["devices.%s.%s" % (kind, name)] = [before, figures[key]]
    data["devices"] = entries
    return done


Host = namedtuple("Host", "at cpu_busy_pct mem_used_gb pressure load1 runnable cpu_sys disk_xfrs", defaults=(None, None, None, None))
NO_HOST = Host(None, None, None, None, None)  # no fresh sample: every running job counts by its declared needs


def parse_stamp(text):
    """Epoch seconds of an ISO time, or None."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def iso(seconds):
    return None if seconds is None else datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def read_host(path=LOAD_PATH):
    """The newest host reading as a Host, or NO_HOST when there is none: the sampler's 15-second reading (READING_NAME
    beside `path`) or the last parseable sample in load.jsonl (`path`, one a minute), whichever is newer.
    A torn last line (the sampler mid-write) falls back to the line before it; a torn or missing reading file is no
    reading. A field the sampler could not read is None."""
    sample = read_sample(path)
    try:
        reading = host_of(json.loads(Path(path).with_name(READING_NAME).read_text()))
    except (OSError, ValueError):
        return sample
    return reading if reading.at is not None and (sample.at is None or reading.at > sample.at) else sample


def read_sample(path=LOAD_PATH):
    """The last parseable sample in load.jsonl as a Host, or NO_HOST when there is none."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(handle.tell() - 65536, 0))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return NO_HOST
    for line in reversed(lines):
        try:
            host = host_of(json.loads(line))
        except ValueError:
            continue
        if host.at is not None:
            return host
    return NO_HOST


def host_of(data):
    """One sample or reading (a dict with a parseable `at`) as a Host; NO_HOST for anything else."""
    if not isinstance(data, dict) or parse_stamp(data.get("at")) is None:
        return NO_HOST

    def number(key):
        value = data.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    pressure = data.get("pressure")
    sys_pct, xfrs = number("cpu_sys"), number("disk_xfrs")
    recent = [pair for pair in data.get("disk_recent") or [] if isinstance(pair, list) and len(pair) == 2 and
              all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in pair)] if isinstance(data.get("disk_recent"), list) else []
    if recent:  # the sampler's last readings, so one second of transfers does not flip the host
        sys_pct, xfrs = (sum(pair[i] for pair in recent) / len(recent) for i in (0, 1))
    return Host(parse_stamp(data["at"]), number("cpu_busy"), number("mem_used_gb"),
                pressure if pressure in (1, 2, 4) else None, number("load1"), number("runnable"),
                sys_pct, xfrs)


def disk_bound(host, line=DISK_BOUND_XFRS):
    """Whether the host's busy time is disk work: at least `line` (the budget's `disk_bound_xfrs`) disk transfers a second, as
    the mean of the sampler's last readings (host_of). The kernel share is no part of it: on 60 live readings it was 20%
    or more on 47 and moved 2 of the 14 decisions the transfers made. A sample without the figure is not disk-bound."""
    return host.disk_xfrs is not None and host.disk_xfrs >= line


def fresh(host, now):
    """Whether the host sample is a reading: not older than HOST_STALE_SECONDS, nor more than a minute ahead."""
    return host.at is not None and -60 <= now - host.at <= HOST_STALE_SECONDS


def unread(host, now):
    """Why `host` is no reading to start new work on, as the wait text, or None: none, a stale one, or one without its CPU
    or memory figure."""
    if not fresh(host, now):
        return "no host sample" if host.at is None else "no host sample for %d s" % (now - host.at)
    for name, value in (("CPU", host.cpu_busy_pct), ("memory", host.mem_used_gb)):
        if value is None:
            return "the host sample has no %s figure" % name
    return None


def relief(reading, running, now, relieved_at):
    """The running job to release at critical memory pressure, or None: the newest job of the lowest class, at most once
    in RELIEVE_SECONDS since `relieved_at` (None before the first), since a job queued again takes seconds to free its
    memory and the next 15-second reading may still read critical. `running` are job dicts with `id`, `priority`,
    `started_at`, `cores`, `mem_gb` and the `cancel_requested` and `requeue_requested` flags."""
    if reading.pressure != CRITICAL_PRESSURE or reading.at is None or not fresh(reading, now):
        return None
    if relieved_at is not None and 0 <= now - relieved_at < RELIEVE_SECONDS:
        return None
    # a job that declared no cores and no memory (one that waits for its children) frees nothing declared
    candidates = [j for j in running if not j["cancel_requested"] and not j["requeue_requested"] and (j["cores"] or j["mem_gb"])]
    return max(candidates, key=lambda j: (RANK[j["priority"]], j["started_at"] or 0, j["id"]), default=None)


def data_volume_free():
    """Bytes free to an ordinary process on the data volume, as `df` reads it (its Available column)."""
    path = "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def reading_full(host, budget, now):
    """Whether the host's fresh reading is at or above the CPU target (the one-job rule's READING_STARTS limit applies)."""
    demand = cpu_demand(host, budget, now)
    return demand is not None and demand >= budget.cpu_target - 1e-9


def cpu_cores(busy_pct, runnable, cores, disk=False):
    """(cores, source) of one CPU reading: the busy cores (source "busy"), or, while at least
    SATURATED_PCT of the cores are busy, the runnable threads when they are more (source "runnable"): work the cores
    cannot serve. On a disk-bound host (`disk`) the runnable threads are not read, for most wait on the disk, not
    a core: the busy cores, source "disk". The load average is not read: it counts threads that wait without a core, such as a booting
    simulator's (146.7 at 56% busy), and sits near the cores at half load."""
    busy = busy_pct * cores / 100
    if disk:
        return busy, "disk"
    if busy_pct >= SATURATED_PCT and runnable is not None and runnable > busy:
        return runnable, "runnable"
    return busy, "busy"


def disk_wait(host, budget, cpu, cpu_need):
    """The wait text of a job held on a disk-bound host: the counted cores `cpu` beside the busy cores,
    as `CPU:` has them. Only when the busy cores alone hold the job does it say more cores or a higher target would not help;
    cores of jobs too young for the measurement are named otherwise."""
    busy = host.cpu_busy_pct * budget.cpu_count / 100
    offset = budget.cpu_target - budget.cpu_count if host.cpu_busy_pct >= SATURATED_PCT and budget.cpu_target > budget.cpu_count else 0
    young = cpu - offset - busy
    end = ", so more cores or a higher CPU target would not help" if young < 0.05 else ", and %.1f cores of jobs just started" % young
    return ("Disk: %.1f of %.1f cores counted, %.1f busy, %.0f disk transfers a second (line %g)%s; needs %g (%g%% of %d)"
            % (cpu - offset, budget.cpu_target - offset, busy, host.disk_xfrs, budget.disk_bound_xfrs, end, cpu_need, budget.cpu_target_pct, budget.cpu_count))


def cpu_reading(host, budget, now):
    """(cores, source) of the host's fresh CPU reading (cpu_cores), or (None, None) with no fresh busy reading. A CPU
    target above 100% is a share of the cores the counted needs may reach: the busy cores stop at the cores, so while
    cores are free a job starts if its counted need fits under the target, and once every core is busy the runnable
    threads hold new work at the target."""
    if not fresh(host, now) or host.cpu_busy_pct is None:
        return None, None
    disk = disk_bound(host, budget.disk_bound_xfrs)
    if (host.runnable is None or disk) and host.cpu_busy_pct >= SATURATED_PCT and budget.cpu_target > budget.cpu_count:
        # Every core is busy and nothing says how much work waits for one (an old sampler, a failed `ps`, or a disk-bound
        # host): above 100% admit only what the cores hold, so the reading is the busy cores plus the target's
        # share above the cores.
        return host.cpu_busy_pct * budget.cpu_count / 100 + budget.cpu_target - budget.cpu_count, "disk" if disk else "unknown"
    return cpu_cores(host.cpu_busy_pct, host.runnable, budget.cpu_count, disk)


def cpu_demand(host, budget, now):
    """The cores of cpu_reading, or None with no fresh busy reading."""
    return cpu_reading(host, budget, now)[0]
