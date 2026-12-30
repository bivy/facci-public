"""The whole-job sample: the CPU, memory and disk use of every process that works for a running job,
read from the process table. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from collections import defaultdict, namedtuple
from pathlib import Path
from typing import Optional

import job_devices
from job_store import SAMPLE_VERSION

# One process of the table: `mem_kb` is its own memory (job_devices.footprint_kb, else its resident size), `cpu_s` its
# own CPU-seconds plus its reaped children's, `age_s` the seconds since it started, `cwd` its working directory (None
# when it cannot be read).
# io_read, io_written: bytes the process read from and wrote to disk (libproc), None when unread
Proc = namedtuple("Proc", "pid ppid pgid mem_kb cpu_s age_s cwd command io_read io_written", defaults=(None, None))


class LibProc:
    """macOS's libproc: a process's working directory and its CPU-seconds with its reaped children's."""

    VNODE_PATH_INFO, VNODE_INFO_BYTES, PATH_BYTES = 9, 152, 1024  # PROC_PIDVNODEPATHINFO; struct vnode_info; MAXPATHLEN
    loaded = None  # the one instance read_processes keeps

    def __init__(self):
        import ctypes.util
        self.ctypes = ctypes
        self.lib = ctypes.CDLL(ctypes.util.find_library("proc"))
        system = ctypes.CDLL(ctypes.util.find_library("System"))

        class Timebase(ctypes.Structure):
            _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]
        base = Timebase()
        system.mach_timebase_info(ctypes.byref(base))
        self.tick_s = base.numer / base.denom / 1e9  # rusage times are in mach ticks
        self.size = 2 * (self.VNODE_INFO_BYTES + self.PATH_BYTES)
        self.buf = ctypes.create_string_buffer(self.size)
        self.usage = (ctypes.c_uint64 * 40)()
        self.last_io = None  # (bytes read, bytes written) of the process `cpu` read last, None when it failed

    def cwd(self, pid):
        if self.lib.proc_pidinfo(pid, self.VNODE_PATH_INFO, self.ctypes.c_uint64(0), self.buf, self.size) != self.size:
            return None
        raw = self.buf.raw[self.VNODE_INFO_BYTES:self.VNODE_INFO_BYTES + self.PATH_BYTES]
        return os.fsdecode(raw.split(b"\0", 1)[0]) or None

    def cpu(self, pid):
        import struct
        self.last_io = None
        if self.lib.proc_pid_rusage(pid, 2, self.ctypes.byref(self.usage)) != 0:  # flavor 2: rusage_info_v2
            return None
        times = struct.unpack_from("<16s18Q", bytes(self.usage))[1:]
        self.last_io = (times[16], times[17])  # ri_diskio_bytesread, ri_diskio_byteswritten: the same call, two more fields
        return (times[0] + times[1] + times[10] + times[11]) * self.tick_s  # user, system, child user, child system


def read_processes():
    """The process table, {pid: Proc}, from one `ps` read and, on macOS, libproc for each process's working directory,
    its reaped children's CPU and its physical footprint; {} when ps cannot be read. Elsewhere a process's CPU is its
    own `ps` time, its working directory /proc's and its memory its resident size."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,rss=,time=,etime=,command="], capture_output=True,
                             text=True, timeout=5, env=dict(os.environ, LC_ALL="C")).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    probe = None
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError, TypeError):
            LibProc.loaded = probe = LibProc.loaded or LibProc()
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 6 or not all(part.isdigit() for part in parts[:4]):
            continue
        pid = int(parts[0])
        try:
            cpu, age = job_devices.cpu_time(parts[4]), job_devices.cpu_time(parts[5])
        except ValueError:
            continue
        io = (None, None)
        if probe is not None:
            cwd, cpu = probe.cwd(pid), probe.cpu(pid) or cpu
            io = getattr(probe, "last_io", None) or io
        else:
            try:
                cwd = os.readlink("/proc/%d/cwd" % pid)
            except OSError:
                cwd = None
        footprint = job_devices.footprint_kb(pid)
        procs[pid] = Proc(pid, int(parts[1]), int(parts[2]), int(parts[3]) if footprint is None else footprint, cpu,
                          age, cwd, parts[6] if len(parts) > 6 else "", *io)
    return procs


def generic_folders(job: dict) -> set:
    """Working directories that tie no process to `job`: its own recorded cwd, also at its real path (the process table names
    real paths, and a recorded one may go through a link), /, the home folder and its parents."""
    home, cwd = Path.home(), job.get("cwd")
    return {cwd, os.path.realpath(cwd or "/"), "/", str(home)} | {str(p) for p in home.parents}


def holders(procs, jobs, device_pids):
    """{pid: (job id, inside)}: the running job each process works for, and whether it is inside, so the supervisor's
    own count holds its time (in the job's process group and descended from the supervisor).

    A job holds its process group, its supervisor's descendants (and its `leader`'s, `leader` itself inside: a process
    that reaps its own command, with no supervisor), its devices' processes (`device_pids`, {job id: pids})
    and the descendants of each. A process none of them holds, whose parent is launchd, is held through its working
    directory when a process of a job's group works there (a reused Gradle daemon in the checkout of the job's Gradle client), with its descendants.
    A process two jobs could claim counts for one: the job that holds it by group, descent or device, and otherwise the
    job that started first among those whose group works in its directory."""
    children = defaultdict(list)
    for proc in procs.values():
        if proc.ppid != proc.pid:
            children[proc.ppid].append(proc.pid)

    def below(roots):
        found, todo = set(), list(roots)
        while todo:
            pid = todo.pop()
            if pid not in found and pid in procs:
                found.add(pid)
                todo.extend(children.get(pid, ()))
        return found

    order = sorted(jobs, key=lambda j: (j.get("started_at") or 0, j["id"]))
    owner, descended = {}, {}
    for job in order:
        roots = list(children.get(job["pid"], ())) if job.get("pid") else []
        descended[job["id"]] = below(roots + ([job["leader"]] if job.get("leader") else []))
        group = {p.pid for p in procs.values() if job.get("pgid") and p.pgid == job["pgid"]}
        for pid in below(group | descended[job["id"]] | set(device_pids.get(job["id"], ()))):
            owner.setdefault(pid, job["id"])
    folders = {}  # a working directory: the first-started job whose process group works in it
    for job in order:
        generic = generic_folders(job)
        for proc in procs.values():
            if job.get("pgid") and proc.pgid == job["pgid"] and proc.cwd and proc.cwd not in generic:
                folders.setdefault(proc.cwd, job["id"])
    # Only a process launchd adopted (a daemon whose client exited) is held by its folder: a session or shell that
    # happens to work in the same folder has a live parent and stays out.
    by_cwd = [p.pid for p in procs.values() if p.pid not in owner and p.ppid == 1 and p.cwd in folders]
    for pid in by_cwd:
        if pid not in owner:
            for one in below([pid]):
                owner.setdefault(one, folders[procs[pid].cwd])
    pgids = {j["id"]: j.get("pgid") for j in jobs}
    return {pid: (held, procs[pid].pgid == pgids[held] and pid in descended[held]) for pid, held in owner.items()}


class JobSample:
    """The executor's whole-job sample: what each running attempt's processes outside its process group used, and
    the peak of the summed memory (Proc.mem_kb, the physical footprint) of all its processes. One process-table read
    serves every job.

    `state` holds each attempt's figures by (job id, attempt): `cpu_seconds`, `peak_bytes`, `seen` ({pid: [CPU-seconds
    at the last reading, parent pid, start time, held at the last reading]} of the live outside processes it has held)
    and `inside` (its inside pids at the last reading), so a restarted executor carries them on from the job's sample
    file. `last` is every outside process any attempt has held, {pid: [start time, CPU-seconds at the last reading,
    the attempt that held it then or None]}, kept across attempts so a process is counted once."""

    START_SLACK_S = 2  # a pid whose start moved more than this is a new process under a reused pid

    def __init__(self):
        self.state = {}
        self.last = {}
        self.io_last: dict = {}  # {pid: [start, bytes read, bytes written]} at the last reading, whichever job held it
        self.unread = 0  # held processes outside the group whose disk figures the last reading could not read
        self.warned = False

    def unread_warning(self) -> Optional[str]:
        """The one warning line for processes whose disk figures cannot be read, the first time a reading finds one; else None."""
        if not self.unread or self.warned:
            return None
        self.warned = True
        return ("the disk reads and writes of %d process(es) outside a job's group were not read; they count nothing"
                % self.unread)

    @staticmethod
    def blank():
        return {"v": SAMPLE_VERSION, "cpu_seconds": 0.0, "peak_bytes": 0, "seen": {}, "inside": [],
                "io_read": 0, "io_written": 0, "io_seen": {}}

    def same(self, start, other):
        return start is None or other is None or abs(start - other) <= self.START_SLACK_S

    def take(self, jobs, device_pids, procs, now):
        """Add one reading (`procs`, {pid: Proc}, at wall time `now`) to each running job's figures; returns {job id:
        (cpu_seconds, peak_bytes)}.

        The CPU an outside process used since the last reading counts for the attempt that held it then; if that
        attempt has finished, for no attempt; if none held it, for the attempt that holds it now. A process first found
        now counts whole for the attempt that holds it when it started after that attempt's command, and otherwise from
        here. One that ends while its parent counts for the job, or is the job's supervisor, is taken back, since its
        whole time reaches the parent's reaped-children time."""
        held = holders(procs, jobs, device_pids)
        keys = {job["id"]: (job["id"], job.get("attempt")) for job in jobs}
        for key, state in self.state.items():  # after a restart the attempts' files hold what `last` held
            for pid, entry in state["seen"].items():
                if int(pid) not in self.last:
                    holder = key if len(entry) <= 3 or entry[3] else None
                    self.last[int(pid)] = [entry[2] if len(entry) > 2 else None, entry[0], holder]
        outside = {pid: keys[owner] for pid, (owner, inside) in held.items() if not inside}
        since = {keys[job["id"]]: now - (job.get("launched_at") or job.get("started_at") or now) for job in jobs}
        credit = defaultdict(float)
        for pid in set(outside) | set(self.last):
            proc = procs.get(pid)
            if proc is None:
                self.last.pop(pid, None)
                continue
            start, owner = now - proc.age_s, outside.get(pid)
            before = self.last.get(pid)
            if before is not None and self.same(before[0], start):
                used = proc.cpu_s - before[1] if proc.cpu_s >= before[1] else proc.cpu_s
                to = (before[2] if before[2] in since else None) if before[2] is not None else owner
            else:  # first found now
                used, to = proc.cpu_s, owner if owner is not None and proc.age_s <= since[owner] + 1 else None
            if to is not None:
                credit[to] += used
            if owner is None and before is None:
                continue  # a process no attempt ever held stays out of `last`
            self.last[pid] = [start, proc.cpu_s, owner]
        out = {}
        for job in jobs:
            key = keys[job["id"]]
            state = self.state.setdefault(key, self.blank())
            seen, inside = state["seen"], set(state["inside"])
            mine = {pid: is_inside for pid, (owner, is_inside) in held.items() if owner == job["id"]}
            for pid, entry in list(seen.items()):
                proc = procs.get(int(pid))
                if proc is not None and self.same(entry[2] if len(entry) > 2 else None, now - proc.age_s):
                    if int(pid) not in mine:
                        seen[pid] = [proc.cpu_s, proc.ppid, now - proc.age_s, False]
                    continue
                parent, was_held = entry[1], entry[3] if len(entry) > 3 else True
                if was_held and (parent in mine or parent in inside or parent == job.get("pid")):
                    state["cpu_seconds"] -= entry[0]
                del seen[pid]
            state["cpu_seconds"] += credit.get(key, 0.0)
            mem = 0
            for pid, is_inside in mine.items():
                proc = procs[pid]
                mem += proc.mem_kb * 1024
                if is_inside:
                    seen.pop(str(pid), None)
                else:
                    seen[str(pid)] = [proc.cpu_s, proc.ppid, now - proc.age_s, True]
            state["inside"] = sorted(pid for pid, is_inside in mine.items() if is_inside)
            state["peak_bytes"] = max(state["peak_bytes"], mem)
            out[job["id"]] = (state["cpu_seconds"], state["peak_bytes"])
        self.take_io(jobs, keys, held, procs, now, since)
        return out


    def take_io(self, jobs: list, keys: dict, held: dict, procs: dict, now: float, since: dict) -> None:
        """Add the disk bytes each job's processes outside its group read and wrote since the last reading.
        The group's own are the supervisor's poll (group_disk_io), so a process in the group counts there only. `io_last`,
        one table for every job like `last` for CPU, holds each process's [start, bytes read, bytes written] at the last
        reading, whoever held it: a process first held by a job after another job held it counts from that reading, and
        what it did while no job held it counts for none. A process never seen before counts whole when it started after
        the attempt's command (`since[key]` seconds ago) and otherwise from here. A process that ends between two readings
        keeps what the last reading saw: the sum is a lower bound. One whose figures are unreadable counts nothing and is
        counted in `unread`."""
        for state in self.state.values():  # after a restart the attempts' files hold what io_last held
            for pid, entry in (state.get("io_seen") or {}).items():
                self.io_last.setdefault(int(pid), entry)
        for pid in list(self.io_last):
            proc = procs.get(pid)
            if proc is None or not self.same(self.io_last[pid][0], now - proc.age_s):
                del self.io_last[pid]
        counted = set()
        for job in jobs:
            key = keys[job["id"]]
            state = self.state[key]
            state.setdefault("io_read", 0)
            state.setdefault("io_written", 0)
            state["io_seen"] = {}
            for pid, (owner, inside) in held.items():
                proc = procs[pid]
                if owner != job["id"] or inside or (job.get("pgid") and proc.pgid == job["pgid"]):
                    continue
                if proc.io_read is None or proc.io_written is None:
                    self.unread += 1
                    continue
                before = self.io_last.get(pid)
                if before is not None:
                    read, wrote = (cur - was if cur >= was else cur
                                   for cur, was in ((proc.io_read, before[1]), (proc.io_written, before[2])))
                elif proc.age_s <= since[key] + 1:
                    read, wrote = proc.io_read, proc.io_written
                else:
                    read = wrote = 0
                state["io_read"] += read
                state["io_written"] += wrote
                self.io_last[pid] = [now - proc.age_s, proc.io_read, proc.io_written]
                state["io_seen"][str(pid)] = self.io_last[pid]
                counted.add(pid)
        for pid, entry in self.io_last.items():  # unheld now: move the baseline, so nobody is credited with its work
            proc = procs[pid]
            if pid not in counted and proc.io_read is not None and proc.io_written is not None:
                self.io_last[pid] = [entry[0], proc.io_read, proc.io_written]
