#!/usr/bin/env python3
"""The machine's load, which admission reads (docs/spec.md, Load reader). Stdlib only, Python 3.9 import-safe.

`load_reader.py run` writes `load-now.json` every 15 s and one line of `load.jsonl` each minute, until it is stopped.
`load_reader.py once` prints one reading. `figures` is the one function that calls macOS; another system replaces it.
The CPU figures are the mean since the reading before, from the kernel's tick counters.
"""
from __future__ import annotations

import argparse
import ctypes
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import paths

READING, LOG = "load-now.json", "load.jsonl"
EVERY_SECONDS = 15
LOG_SECONDS = 60
LOG_BYTES = 2 * 1024 * 1024  # about a week of lines; a full log becomes load.jsonl.1, over the one before
DISK_WINDOW = 4  # readings admission averages the disk's transfers over: one busy second is not a busy disk
DISK_WINDOW_SECONDS = 90  # an older reading starts the window again
COMMAND_SECONDS = 20
FIRST_SPAN_SECONDS = 1  # what the CPU figures are the mean of with no reading before
HOST_CPU_LOAD_INFO = 3  # host_statistics' flavor for the CPU ticks (mach/host_info.h)
KEYS = ("cpu_busy", "mem_used_gb", "pressure", "load1", "runnable", "cpu_sys", "disk_xfrs", "disk_free_gb")
Command = Callable[[List[str]], str]


def output_of(args: List[str]) -> str:
    """The command's output; OSError or ValueError when it cannot run, fails or takes too long."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=COMMAND_SECONDS, stdin=subprocess.DEVNULL,
                              env=dict(os.environ, LC_ALL="C"))
    except subprocess.TimeoutExpired:
        raise ValueError("%s took over %d s" % (args[0], COMMAND_SECONDS)) from None
    if done.returncode:
        raise ValueError("%s: exit %d: %s" % (args[0], done.returncode, done.stderr.strip()[-200:]))
    return done.stdout


@functools.lru_cache(maxsize=None)
def _kernel() -> Tuple[Any, int]:
    """The system library and this host's port, asked for once."""
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    system.mach_host_self.restype = ctypes.c_uint
    return system, system.mach_host_self()


def cpu_ticks() -> List[int]:
    """The ticks of all cores together since boot, in 32-bit counters that wrap: user, system, idle, nice."""
    system, host = _kernel()
    ticks, count = (ctypes.c_uint32 * 4)(), ctypes.c_uint32(4)
    failed = system.host_statistics(host, HOST_CPU_LOAD_INFO, ticks, ctypes.byref(count))
    if failed:
        raise ValueError("host_statistics: kernel error %d" % failed)
    return list(ticks)


class CpuShare:
    """cpu_busy and cpu_sys as the mean since the call before; the first call takes FIRST_SPAN_SECONDS of its own.
    nice time is busy, as `top` counts it under user."""

    def __init__(self, ticks: Callable[[], List[int]] = cpu_ticks, sleep: Callable[[float], Any] = time.sleep) -> None:
        self.ticks, self.sleep = ticks, sleep
        self.before: Optional[List[int]] = None

    def __call__(self) -> Dict[str, float]:
        if self.before is None:
            self.before = self.ticks()
            self.sleep(FIRST_SPAN_SECONDS)
        now = self.ticks()
        passed = [(new - old) % 2 ** 32 for old, new in zip(self.before, now)]
        total = sum(passed)
        if not total:
            raise ValueError("the CPU counters did not move")
        self.before = now
        return {"cpu_sys": round(100 * passed[1] / total, 2), "cpu_busy": round(100 * (total - passed[2]) / total, 2)}


def _memory(command: Command) -> Dict[str, float]:
    text = command(["vm_stat"])
    size = re.search(r"page size of (\d+)", text)
    used = [re.search(r"^%s:\s*(\d+)\." % name, text, re.M) for name in
            ("Pages active", "Pages wired down", "Pages occupied by compressor")]
    if size is None or not all(used):
        raise ValueError("vm_stat printed no page counts")
    return {"mem_used_gb": round(int(size.group(1)) * sum(int(one.group(1)) for one in used if one) / 2 ** 30, 2)}


def _pressure(command: Command) -> Dict[str, float]:
    level = command(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    if level not in ("1", "2", "4"):
        raise ValueError("unknown memory pressure level %r" % level)
    return {"pressure": int(level)}


def _runnable(command: Command) -> int:
    """Threads that run or wait for a core, less the one of `ps` itself."""
    lines = command(["ps", "-axM"]).splitlines()
    if not lines or "STAT" not in lines[0]:
        raise ValueError("ps printed no STAT column")
    column = lines[0].index("STAT")
    return max(sum(line[column:column + 1] == "R" for line in lines[1:]) - 1, 0)


def _disk(command: Command) -> Dict[str, float]:
    text = command(["iostat", "-d", "-c", "2", "-w", "1"])  # KB/t, tps and MB/s of each disk; the last row is the last second
    rows = [line.split() for line in text.splitlines() if line.strip()]
    if len(rows) < 4 or len(rows[-1]) % 3:
        raise ValueError("iostat printed no transfers")
    return {"disk_xfrs": round(sum(float(value) for value in rows[-1][1::3]))}


def _disk_free(_: Command) -> Dict[str, float]:
    return {"disk_free_gb": round(shutil.disk_usage(Path.home()).free / 2 ** 30, 1)}


def figures(command: Command = output_of, loadavg: Callable[[], Tuple[float, float, float]] = os.getloadavg,
            warn: Callable[[str], Any] = lambda text: None,
            cpu: Optional[Callable[[], Dict[str, float]]] = None) -> Dict[str, Optional[float]]:
    """macOS's KEYS now, in a second or two; the CPU figures are `cpu`'s, a CpuShare kept from reading to reading, and with
    none the mean of a short span. One that cannot be read is null, with one warning."""
    found: Dict[str, Optional[float]] = dict.fromkeys(KEYS)

    def read(part: Callable[[Command], Dict[str, float]]) -> None:
        try:
            found.update(part(command))
        except (OSError, ValueError) as exc:
            warn(str(exc))

    def threads(_: Command) -> Dict[str, float]:  # the mean of a list before the disk's second and one after it
        counts.append(_runnable(command))
        return {"runnable": sum(counts) / len(counts)}

    counts: List[int] = []
    read(threads)
    for part in (lambda _: {"load1": loadavg()[0]}, _memory, _pressure, _disk_free, lambda _: (cpu or CpuShare())(), _disk):
        read(part)
    if counts:
        read(threads)
    return found


def with_window(sample: Dict[str, Any], before: Any, now: float) -> Dict[str, Any]:
    """`sample` with `disk_recent`, the last DISK_WINDOW pairs [cpu_sys, disk_xfrs]: those of the reading `before` when it
    is fresh, then this one's. Null when this sample has no such pair."""
    pair = [sample["cpu_sys"], sample["disk_xfrs"]]
    recent: List[Any] = []
    try:
        if 0 <= now - datetime.fromisoformat(before["at"]).timestamp() <= DISK_WINDOW_SECONDS:
            recent = list(before["disk_recent"] or [])
    except (KeyError, TypeError, ValueError):
        pass  # no reading before this one
    return dict(sample, disk_recent=None if None in pair else (recent + [pair])[-DISK_WINDOW:])


class Reader:
    """Writes the readings in `folder`."""

    def __init__(self, folder: Path, read: Optional[Callable[..., Dict[str, Optional[float]]]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.folder, self.clock = Path(folder), clock
        self.read = read or functools.partial(figures, cpu=CpuShare())  # its CPU figures span from reading to reading
        self.logged_at = float("-inf")
        self.warned: Dict[str, float] = {}

    def warn(self, text: str) -> None:
        """One line for each warning, again after an hour."""
        now = self.clock()
        if now - self.warned.get(text, float("-inf")) >= 3600:
            self.warned[text] = now
            print("load-reader: warning: %s" % text, file=sys.stderr, flush=True)

    def write(self) -> Dict[str, Any]:
        """Take one reading and write it; each LOG_SECONDS it is a line of the log too."""
        path, log, now = self.folder / READING, self.folder / LOG, self.clock()
        try:
            before = json.loads(path.read_text())
        except (OSError, ValueError):
            before = None
        sample = with_window({"at": datetime.fromtimestamp(now, timezone.utc).isoformat(), **self.read(warn=self.warn)}, before, now)
        line = json.dumps(sample, separators=(",", ":")) + "\n"
        self.folder.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        part.write_text(line)
        os.replace(part, path)
        if not 0 <= now - self.logged_at < LOG_SECONDS - 1:  # a tick may come a little early; a clock set back logs at once
            if log.exists() and log.stat().st_size + len(line) > LOG_BYTES:
                os.replace(log, log.with_name(LOG + ".1"))
            with log.open("a") as out:
                out.write(line)
            self.logged_at = now
        return sample

    def run(self) -> None:
        while True:
            began = time.monotonic()
            try:
                self.write()
            except OSError as exc:  # a full disk: the next reading tries again
                self.warn("reading not written: %s" % exc)
            time.sleep(max(EVERY_SECONDS - (time.monotonic() - began), 1))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="The load reader: the machine's figures for the executor's admission.")
    parser.add_argument("command", choices=("run", "once"))
    parser.add_argument("--folder", type=Path, default=None, help="where `run` writes (default %s)" % paths.load_folder())
    args = parser.parse_args(argv)
    if args.command == "once":
        print(json.dumps(figures(warn=lambda text: print("warning: %s" % text, file=sys.stderr)), indent=1))
        return 0
    Reader(args.folder or paths.load_folder()).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
