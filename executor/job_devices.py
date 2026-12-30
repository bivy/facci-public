#!/usr/bin/env python3
"""Devices the job executor boots for a job (docs/spec.md, Admission). Stdlib only.

A job declares the devices it needs by kind and count (`devices`, such as {"emulator": 1} or {"simulator": 2}). The
executor admits it with each device's declared cores and memory added to its own, and its supervisor takes, boots and
hands the job its devices, and shuts them down after the command ends, whatever the ending.

A kind's settings live under `devices` in the store's `budget.json`, over the device provider's `device_kinds`
(docs/spec.md, Admission):

    "devices": {"emulator":  {"cap": 2, "cores": 2, "mem_gb": 4},
                "simulator": {"cap": 2, "cores": 2, "mem_gb": 8, "fallback": true},
                "<kind>":    {"cap": 1, "cores": 1, "mem_gb": 1, "boot": ["argv"], "shutdown": ["argv"]}}

`cap` is how many of the kind the executor's jobs hold at once; `cores` and `mem_gb` are one device's declared needs
while it is up; `fallback` lets a job that wants several of the kind start with one after FALLBACK_SECONDS; `optional`
grants the kind only when one is free at the pass, and the job starts without it otherwise (never waits for it). A kind
with `boot` is a command kind: its slots are `<kind>-1` to `<kind>-<cap>`, its boot command runs with the slot's name
as its last argument and may print `pid N` lines (the device's processes, which are measured) and an `id X` line (what
the job is handed); its shutdown command runs the same way. `phone` is a
connected phone, which the provider names: an optional kind of 0 cores and 0 GB, free only while `adb devices` shows it as
`device` and no run holds its lock (`phone-<serial>`), never booted, touched or stopped; the job is handed its serial.
The kinds without `boot`, which the provider names by `platform`, are pool
kinds: the provider keeps a pool of emulators and simulators. The executor takes a pool device under a lock file
(`PoolLock` here, in the provider's `lock_dir`), which another program may take too, so the two never hold one device at
once; a boot of an iOS pool device takes the host's boot token (heavy_slots.BootToken). With no
provider, or one that cannot be read (`KindTable.refusal` says why), no pool kind exists: the executor admits no device of it, and every
job that wants none still runs.
The pool and phone drivers are the provider's `device_driver`. A command kind's driver is this module's own and needs none.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
if str(Path(__file__).resolve().parent) not in sys.path:  # a test loads this file by path: job_env.py sits beside it
    sys.path.append(str(Path(__file__).resolve().parent))
from facci_util import load_module, site_setting  # noqa: E402
from job_env import FACCI_JOB_DEVICES  # noqa: E402

HERE = Path(__file__).resolve().parent
FALLBACK_SECONDS = 600  # a job wanting several devices of a fallback kind starts with one after this
KIND_NAME = re.compile(r"[a-z][a-z0-9]*\Z")
PLATFORMS = ("android", "ios")  # a pool kind's platform, which the provider's `device_kinds` names
PHONE_KIND = "phone"  # a connected phone; the name is fixed: a submitted job that asks for it is refused
COMMAND_SECONDS = 600  # a command kind's boot or shutdown limit
GIB = 2 ** 30

class DeviceError(RuntimeError):
    """A device cannot be taken, booted or shut down."""


@dataclass
class DeviceKind:
    """One device kind's settings. `boot` and `shutdown` are set for a command kind, None for a pool kind."""
    name: str
    cap: int = 1
    cores: float = 1
    mem_gb: float = 1
    fallback: bool = False
    optional: bool = False  # granted only when free at the pass; the job never waits for it (the phone)
    boot: Optional[list] = None
    shutdown: Optional[list] = None
    lock_dir: Optional[str] = None  # a command kind's lock folder (default: the store's `device-locks`)
    pool_config: Optional[str] = None  # a pool kind's device_pool.json (default: the pool's own)
    platform: Optional[str] = None  # a pool kind's platform (android, ios), from the provider; None for a command kind

    def settings(self):
        return {k: v for k, v in self.__dict__.items() if k != "name" and v is not None}


class KindTable(dict):
    """{kind: DeviceKind}; `refusal` is why the device provider's kinds are missing, else ''."""
    refusal = ""


def provider() -> Any:
    """The module of the Python file the setting `device_provider` names (docs/spec.md, Admission), or None with none set. Its
    folder is last on the import path, so it finds its neighbours there and shares this folder's modules of the same names."""
    path = Path(site_setting("device_provider", "")).expanduser()
    if path.name and str(path.parent) not in sys.path:
        sys.path.append(str(path.parent))
    return load_module(path.stem, path.parent) if path.name else None


def provided_kinds(warn: Optional[Callable[[str], None]]) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """(the device provider's kind settings, why they are missing): {} with no provider set. One that cannot be read leaves no
    device kind, with the reason in one warning: a job with no device still runs."""
    try:
        found = provider()
        return {name: dict(values) for name, values in found.device_kinds().items()} if found else {}, ""
    except Exception as exc:  # noqa: BLE001 - whatever the provider's file raises
        reason = "the device provider's kinds are unavailable: %s" % exc
        if warn is not None and reason != getattr(provided_kinds, "last", None):  # once per reason, not once per pass
            provided_kinds.last = reason  # type: ignore[attr-defined]
            warn(reason)
        return {}, reason


def kind_values(settings: Dict[str, Any], name: str) -> Dict[str, Any]:
    """One kind's values in a supervisor or an orphan shutdown: the settings the executor passed over the provider's
    own."""
    base = provided_kinds(None)[0].get(name, {})
    return dict(base, **(settings.get(name) or {}))


def kinds(data, warn=None):
    """{kind: DeviceKind}: the device provider's kinds with the valid entries of `data`
    (budget.json's `devices`) over them. An entry that is not valid is one warning, and the kind keeps the provider's values or
    is left out. With the provider's kinds missing (KindTable.refusal says why) only command kinds of `data` remain."""
    warn = warn or (lambda text: print("job-executor: warning: " + text, file=sys.stderr))
    base, reason = provided_kinds(warn)
    merged = {name: dict(values) for name, values in base.items()}
    for name, values in (data or {}).items() if isinstance(data, dict) else ():
        if not (isinstance(name, str) and KIND_NAME.match(name) and isinstance(values, dict)):
            warn("budget.json devices: %r is not a device kind with settings; ignored" % (name,))
            continue
        merged.setdefault(name, {}).update(values)
    found = KindTable()
    found.refusal = reason
    for name, values in merged.items():
        try:
            found[name] = parse_kind(name, values)
        except ValueError as exc:
            warn("budget.json devices %s: %s; %s" % (name, exc, "the provider's values apply" if name in base else "ignored"))
            if name in base:
                found[name] = parse_kind(name, base[name])
    return found


def parse_kind(name, values):
    def number(key, default, low=0):
        value = values.get(key, default)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < low:
            raise ValueError("%s must be a number of %g or more, not %r" % (key, low, value))
        return value
    cap = number("cap", 1)
    if int(cap) != cap:
        raise ValueError("cap must be a whole number, not %r" % (cap,))
    commands = {}
    for key in ("boot", "shutdown"):
        value = values.get(key)
        if value is not None and not (isinstance(value, list) and value and all(isinstance(p, str) for p in value)):
            raise ValueError("%s must be an argv list" % key)
        commands[key] = value
    if (commands["boot"] is None) != (commands["shutdown"] is None):
        raise ValueError("a command kind needs both boot and shutdown")
    platform = values.get("platform")
    if platform is not None and platform not in PLATFORMS:
        raise ValueError("platform must be one of %s, not %r" % (", ".join(PLATFORMS), platform))
    if commands["boot"] is None and platform is None:
        raise ValueError("a kind needs boot and shutdown commands, or a platform from the device provider")
    return DeviceKind(name, int(cap), number("cores", 1), number("mem_gb", 1), bool(values.get("fallback", False)),
                      bool(values.get("optional", False)), commands["boot"], commands["shutdown"],
                      values.get("lock_dir"), values.get("pool_config"), platform)


def owner_of(job):
    """The owner a job's supervisor writes in each device lock it takes."""
    return "job-executor:job-%d" % int(job)


def env_name(kind):
    """The variable that lists a job's devices of `kind`: FACCI_JOB_EMULATORS, FACCI_JOB_SIMULATORS."""
    return "FACCI_JOB_%sS" % kind.upper()


# --- the device locks a pool device and a command kind's slot are taken under ------------------------------------

def process_start(pid):
    """OS process start identity, or None when it cannot be established: what a lock records beside its pid, so a lock
    whose pid was reused reads as stale. A device provider can record the same identity."""
    try:
        proc = Path("/proc") / str(pid) / "stat"
        if proc.exists():
            fields = proc.read_text().rsplit(")", 1)[1].split()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return "proc:" + boot + ":" + fields[19]
        result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                                capture_output=True, text=True, timeout=5,
                                env={**os.environ, "LC_ALL": "C"})
        return " ".join(result.stdout.split()) or None
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return None


class PoolLock:
    """One pool device per run; a lock whose recorded process is gone is stale."""

    def __init__(self, lock_dir, name, owner):
        self.path = Path(lock_dir) / (name + ".lock")
        self.name, self.owner, self.held = name, owner, False

    def try_acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"pid": os.getpid(), "pid_start": process_start(os.getpid()), "owner": self.owner}
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(descriptor, "w") as handle:
            json.dump(record, handle)
        self.held = True
        return True

    def release(self):
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


def read_lock(path):
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unknown": True}
    if not isinstance(record, dict) or type(record.get("pid")) is not int:
        return {"unknown": True}
    return record


def lock_dead(record):
    try:
        os.kill(record["pid"], 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    start = process_start(record["pid"])
    return start is not None and start != record.get("pid_start")


def lock_state(lock_dir, name):
    record = read_lock(Path(lock_dir) / (name + ".lock"))
    if record is None:
        return None
    if record.get("unknown"):
        return {"state": "unknown"}
    return {"state": "stale" if lock_dead(record) else "held", "owner": record.get("owner"), "pid": record["pid"]}


def clear_stale_locks(lock_dir, names):
    """Remove locks left by crashed runs; unreadable records stay for an operator."""
    removed = []
    for name in names:
        state = lock_state(lock_dir, name)
        if state and state["state"] == "stale":
            (Path(lock_dir) / (name + ".lock")).unlink(missing_ok=True)
            removed.append(name)
    return removed


class Driver:
    """Take, boot and stop one kind's devices. Every device is locked with PoolLock while a job holds it.

    `free()` names the devices no live run holds; `take(n, owner)` locks up to n of them and returns [(name, lock)];
    `boot(names, stop)` boots the taken devices and returns {name: id}; `stop(names)` shuts them down and returns its
    problems; `pids(name, ident, rows)` picks a device's processes out of ps_rows' rows (pid, mem_kb, cpu_s, command).
    A provider's pool and phone drivers build on it."""

    def __init__(self, kind, store_dir=None, job=None):
        self.kind, self.job = kind, job

    def lock_dir(self):
        raise NotImplementedError

    def names(self):
        raise NotImplementedError

    def free(self):
        out = []
        for name in self.names():
            state = lock_state(self.lock_dir(), name)
            if state is None or state["state"] == "stale":
                out.append(name)
        return out

    def take(self, count, owner):
        clear_stale_locks(self.lock_dir(), self.names())
        taken = []
        for name in self.names():
            if len(taken) >= count:
                break
            lock = PoolLock(self.lock_dir(), name, owner)
            if lock.try_acquire():
                taken.append((name, lock))
        return taken

    def take_over(self, names, owner, dead_owner=None):
        """Lock `names` again for a shutdown after their holder died: [(name, lock)] for the ones still free; a device
        another run has locked since is left alone. A lock whose owner is `dead_owner` (the lost job's supervisor,
        known dead because the job's own lock is free) is removed even while its pid still reads as alive: a killed
        supervisor stays a zombie until the executor reaps it."""
        clear_stale_locks(self.lock_dir(), names)
        taken = []
        for name in names:
            state = lock_state(self.lock_dir(), name)
            if dead_owner is not None and state and state.get("owner") == dead_owner:
                (Path(self.lock_dir()) / (name + ".lock")).unlink(missing_ok=True)
            lock = PoolLock(self.lock_dir(), name, owner)
            if lock.try_acquire():
                taken.append((name, lock))
        return taken


class CommandDriver(Driver):
    """A kind whose boot and shutdown are commands: a stand-in device for a real run, and the seam of the tests."""

    def __init__(self, kind, store_dir=None, job=None):
        super().__init__(kind, store_dir, job)
        self.locks = Path(kind.lock_dir) if kind.lock_dir else Path(store_dir or ".") / "device-locks"
        self.booted = {}

    def lock_dir(self):
        return self.locks

    def names(self):
        return ["%s-%d" % (self.kind.name, n) for n in range(1, self.kind.cap + 1)]

    def run(self, argv, name):
        try:
            done = subprocess.run(list(argv) + [name], capture_output=True, text=True, timeout=COMMAND_SECONDS,
                                  stdin=subprocess.DEVNULL, env=dict(os.environ, FACCI_DEVICE_NAME=name))
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, str(exc)
        return done.returncode, done.stdout + done.stderr

    def boot(self, names, stop):
        found = {}
        for name in names:
            if stop():
                raise DeviceError("boot stopped")
            code, text = self.run(self.kind.boot, name)
            pids, ident = [], name
            for line in text.splitlines():
                word, _, value = line.strip().partition(" ")
                if word == "pid" and value.strip().isdigit():
                    pids.append(int(value))
                elif word == "id" and value.strip():
                    ident = value.strip()
            self.booted[name] = pids
            if code:
                raise DeviceError("%s boot failed (%d): %s" % (name, code, text.strip()[-300:]))
            found[name] = ident
        return found

    def stop(self, names):
        problems = []
        for name in names:
            code, text = self.run(self.kind.shutdown, name)
            if code:
                problems.append("%s: shutdown failed (%d): %s" % (name, code, text.strip()[-200:]))
        return problems

    def pids(self, name, ident, rows):
        wanted = set(self.booted.get(name) or ())
        return [row[0] for row in rows if row[0] in wanted]


def driver(kind, store_dir=None, job=None):
    """The driver of a kind: a command kind runs its commands; any other gets the device provider's driver. DeviceError with
    no provider, which the admission pass reads as the kind's reason to wait (pool_free); a job that takes no device never asks."""
    if kind.boot is not None:
        return CommandDriver(kind, store_dir, job)
    device_provider = provider()
    if device_provider is None:
        raise DeviceError("no device provider is set, so the %s kind has no driver" % kind.name)
    return device_provider.device_driver(kind, store_dir, job)


def pool_free(kinds, wanted, make=None, store_dir=None):
    """{kind: how many of its devices no run holds} for the device kinds in `wanted` that `kinds` ({kind: DeviceKind})
    knows, or the text of why a kind's devices cannot be read (a kind that cannot be read waits with the reason, and
    the pass goes on)."""
    free: dict = {}
    for kind in sorted(k for k in wanted if k in kinds):
        try:
            free[kind] = len((make or driver)(kinds[kind], store_dir).free())
        except Exception as exc:  # noqa: BLE001 - a kind that cannot be read waits with the reason
            free[kind] = "its devices cannot be read: %s" % exc
    return free


# --- measuring a device while it is up -----------------------------------------------------------------------------

def cpu_time(text):
    """Seconds of a `ps -o time=` field: [[dd-]hh:]mm:ss[.ss]."""
    days, _, rest = text.rpartition("-")
    parts = rest.split(":")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds + (int(days) * 86400 if days else 0)


def footprint_kb(pid):
    """A process's physical footprint in KiB, or None off macOS or when it cannot be read (another user's process).

    The footprint is what Activity Monitor's Memory column and `top`'s MEM show: the process's own memory, compressed
    pages included, without the mapped file pages it shares with others, which resident size counts in every process
    that maps them. One proc_pid_rusage call: about 2.6 ms for a thousand processes."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        usage = (ctypes.c_uint64 * 40)()  # rusage_info_v2: a 16-byte uuid, then 64-bit fields
        if libproc().proc_pid_rusage(int(pid), 2, ctypes.byref(usage)) != 0:  # flavor 2: rusage_info_v2
            return None
    except (OSError, AttributeError, TypeError):
        return None
    return int(usage[9]) // 1024  # ri_phys_footprint, after the uuid and ri_user_time to ri_resident_size


@functools.lru_cache(maxsize=1)
def libproc():
    """macOS's libproc, loaded once."""
    import ctypes
    import ctypes.util
    return ctypes.CDLL(ctypes.util.find_library("proc"))


def ps_rows():
    """[(pid, mem_kb, cpu_seconds, command)] of every process, or [] when ps cannot be read. `mem_kb` is the
    process's physical footprint (footprint_kb), else its resident size from `ps`."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,rss=,time=,command="], capture_output=True, text=True,
                             timeout=20, env=dict(os.environ, LC_ALL="C")).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        try:
            pid, footprint = int(parts[0]), footprint_kb(int(parts[0]))
            rows.append((pid, int(parts[1]) if footprint is None else footprint, cpu_time(parts[2]),
                         parts[3] if len(parts) > 3 else ""))
        except ValueError:
            continue
    return rows


def binding_env(listed, grant):
    """The environment that hands a job its devices: FACCI_JOB_DEVICES lists them ([{"kind", "name", "id"}], for the
    device provider's code in the job), and FACCI_JOB_<KIND>S names each granted kind's ids, comma-separated."""
    env = {FACCI_JOB_DEVICES: json.dumps(listed)}
    for kind in grant:
        env[env_name(kind)] = ",".join(d["id"] for d in listed if d["kind"] == kind)
    return env


class JobDevices:
    """One attempt's devices, in its supervisor: take them, boot them, measure them, shut them down.

    `store` records each device as a row (booting, up, then down or failed) with its measured peak memory and
    CPU-seconds, each write through `retry` (the supervisor passes job_store.retrying, so a briefly locked store
    does not stop it); `make` builds a kind's driver (tests replace it)."""

    def __init__(self, store, number, attempt, grant, settings, make=driver, retry=None):
        self.store, self.number, self.attempt = store, number, attempt
        self.retry = retry or (lambda call, *args, **kwargs: call(*args, **kwargs))
        self.grant = {k: int(n) for k, n in grant.items() if int(n) > 0}
        self.kinds = {k: parse_kind(k, kind_values(settings, k)) for k in self.grant}
        self.make = make
        self.drivers, self.taken, self.rows, self.ids = {}, [], {}, {}
        self.peak, self.cpu = {}, {}

    def take(self):
        """Lock every granted device; DeviceError, with nothing held, when another run took one since admission (an
        optional kind's device taken since, or one whose devices cannot be read, is left out instead). Any error releases
        the locks already taken, whatever kind it came from."""
        try:
            for kind, count in sorted(self.grant.items()):
                try:
                    one = self.drivers[kind] = self.make(self.kinds[kind], self.store.dir, self.number)
                    got = one.take(count, owner_of(self.number))
                except Exception:  # noqa: BLE001 - an optional device is never worth the job's start
                    if not self.kinds[kind].optional:
                        raise
                    self.drivers.pop(kind, None)
                    del self.grant[kind]
                    continue
                self.taken += [(kind, name, lock) for name, lock in got]
                if len(got) < count and not self.kinds[kind].optional:
                    raise DeviceError("%s: %d of %d free when the job started; another run took the rest"
                                      % (kind, len(got), count))
        except BaseException:
            self.release()
            raise

    def boot(self, stop):
        """Boot every taken device; the job's environment additions. A failed boot raises; shutdown() stops all."""
        for kind, name, _ in self.taken:
            self.rows[name] = self.retry(self.store.device_booting, self.number, self.attempt, kind, name)
        for kind in sorted(self.grant):
            names = [n for k, n, _ in self.taken if k == kind]
            self.ids.update(self.drivers[kind].boot(names, stop))
            for name in names:
                self.retry(self.store.device_up, self.rows[name], self.ids.get(name, name))
        if stop():
            raise DeviceError("stopped while its devices booted")
        return binding_env([{"kind": k, "name": n, "id": self.ids.get(n, n)} for k, n, _ in self.taken], self.grant)

    def sample(self, rows=None):
        """Add one ps_rows reading to each device's peak memory (its processes' summed mem_kb) and CPU-seconds."""
        if not self.taken:
            return
        rows = ps_rows() if rows is None else rows
        for kind, name, _ in self.taken:
            pids = set(self.drivers[kind].pids(name, self.ids.get(name), rows))
            mine = [row for row in rows if row[0] in pids]
            if not mine:  # nothing matched: no reading, rather than a zero that would pull the kind's figures down
                continue
            self.peak[name] = max(self.peak.get(name, 0), sum(row[1] for row in mine) * 1024)
            cpu = self.cpu.setdefault(name, {})
            for row in mine:
                cpu[row[0]] = max(cpu.get(row[0], 0), row[2])

    def shutdown(self, why=None):
        """Shut every taken device down, record each one's end, and release its lock. Returns the problems."""
        if not self.taken:
            return []
        with contextlib.suppress(Exception):
            self.sample()
        problems = []
        for kind in sorted({k for k, _, _ in self.taken}):
            names = [n for k, n, _ in self.taken if k == kind]
            try:
                problems += self.drivers[kind].stop(names)
            except Exception as exc:  # noqa: BLE001 - a broken stop is a problem on the record, never a lost job
                problems.append("%s: %s" % (kind, exc))
        for kind, name, _ in self.taken:
            if name in self.rows:
                mine = [p for p in problems if p.startswith(name + ":") or p.startswith(kind + ":")]
                cpu = self.cpu.get(name)
                self.retry(self.store.device_down, self.rows[name], "failed" if mine else "down",
                           peak_mem_gb=round(self.peak[name] / GIB, 3) if name in self.peak else None,
                           cpu_seconds=round(sum(cpu.values()), 3) if cpu else None,
                           detail="; ".join(filter(None, [why] + mine)) or None)
        self.release()
        return problems

    def release(self):
        for _, _, lock in self.taken:
            lock.release()
        self.taken = []


def shut_down_orphans(store, job, settings, make=driver):
    """Shut down the devices a lost job left up (its supervisor died), before its budget goes to another job. Each
    device is locked again first; one that another run has locked since is left alone and the record says so."""
    notes = []
    rows = [row for row in store.devices(job=job["id"]) if row["state"] in ("booting", "up")]
    for kind in sorted({row["kind"] for row in rows}):
        mine = [row for row in rows if row["kind"] == kind]
        try:
            one = make(parse_kind(kind, kind_values(settings, kind)), store.dir, job["id"])
            got = one.take_over([row["name"] for row in mine], "job-executor:lost-%d" % job["id"],
                                dead_owner=owner_of(job["id"]))
        except Exception as exc:  # noqa: BLE001
            for row in mine:
                store.device_down(row["id"], "failed", detail="not shut down: %s" % exc)
                notes.append("%s not shut down: %s" % (row["name"], exc))
            continue
        locked = {name for name, _ in got}
        try:
            problems = one.stop(sorted(locked)) if locked else []
        except Exception as exc:  # noqa: BLE001
            problems = ["%s: %s" % (kind, exc)]
        for row in mine:
            if row["name"] not in locked:
                store.device_down(row["id"], "failed", detail="left up: another run holds it now")
                notes.append("%s left up: another run holds it" % row["name"])
            else:
                bad = [p for p in problems if p.startswith(row["name"] + ":") or p.startswith(kind + ":")]
                store.device_down(row["id"], "failed" if bad else "down",
                                  detail="; ".join(["shut down by the executor: the job was lost"] + bad))
                notes.append("%s shut down" % row["name"])
        for _, lock in got:
            lock.release()
    return notes
