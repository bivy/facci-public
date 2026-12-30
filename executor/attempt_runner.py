"""One attempt of a job's command, from its start to its reaped end.

The caller starts the command in its own process group and hands the runner the process, the time limit, a `should_end`
callable, the grace and a meter. The runner polls the group leader until it ends:

- Past the limit, or once `should_end()` returns a reason, the group gets SIGTERM, then SIGKILL every poll from `grace`
  seconds after it. The first of the two to come is how the attempt ended; a leader that ended before any signal ended
  by EXIT and keeps its own exit code. After a signal, what the leader left behind in its group is killed once it ends.
- The runner reaps the leader itself, with `os.wait4(pid, WNOHANG)`, so the rusage it hands the meter is that child's
  alone (its waited-for descendants' included) however many attempts one process runs side by side.

Stdlib only: a leaf beside job_executor.py, which its supervisor runs.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

POLL_SECONDS = 1.0
EXIT, LIMIT = "exit", "limit"  # how an attempt ended besides a reason should_end returned
CANCEL, REQUEUE, CUT = "cancel", "requeue", "cut"  # the reasons the callers' should_end return


class Meter(Protocol):
    def poll(self) -> None:
        """Called once a poll while the leader runs, before `should_end`."""

    def reaped(self, rusage) -> dict:
        """Called once, after the leader was reaped and its group killed when it was signalled: `rusage` is the
        leader's own (os.wait4's struct_rusage), or None when another wait reaped it. Returns the attempt's figures."""


@dataclass(frozen=True)
class Ended:
    """How an attempt ended: `code` is the leader's return code as Popen gives it (-N for a signal N); `by` is EXIT,
    LIMIT or the reason `should_end` returned; `figures` is what the meter's `reaped` returned."""

    code: int
    by: str
    figures: dict = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        """The code a record keeps: 128 + N for a leader a signal N ended, else its own exit code."""
        return 128 - self.code if self.code < 0 else self.code


def signal_group(pgid: int, sig: int) -> None:
    """Send `sig` to process group `pgid`; a group that is gone is no error."""
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass


def group_alive(pgid: int) -> bool:
    """Whether process group `pgid` has a process left: a group the caller may not signal still has one."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def reap(proc: "subprocess.Popen", seconds: float):
    """(code, rusage) once the leader ended within `seconds`, else None. It waits as Popen.wait(timeout) does, a
    WNOHANG wait with a sleep from 0.5 ms doubling to 50 ms between, so an end is seen as soon as before. A leader another
    wait reaped answers Popen.wait's code and no rusage."""
    deadline, delay = time.monotonic() + seconds, 0.0005
    while True:
        try:
            pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        except ChildProcessError:
            return proc.wait(), None
        if pid:
            proc.returncode = os.waitstatus_to_exitcode(status)  # Popen keeps no wait of its own for a reaped leader
            return proc.returncode, rusage
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        delay = min(delay * 2, remaining, 0.05)
        time.sleep(delay)


def run(proc: "subprocess.Popen", limit: Optional[float], should_end: Callable[[], Optional[str]], grace: float,
        meter: Meter, poll: float = POLL_SECONDS) -> Ended:
    """Run the attempt of `proc`, the leader of its own process group, to its end (the module's docstring). `limit` is
    in seconds from this call; a falsy one is no limit. `should_end` is called every poll and returns a reason or None."""
    began = time.monotonic()
    by: Optional[str] = None
    signalled: Optional[float] = None
    while True:
        ended = reap(proc, poll)
        if ended is not None:
            break
        meter.poll()
        reason = should_end()
        if limit and by is None and time.monotonic() - began >= limit:
            by, signalled = LIMIT, time.time()
            signal_group(proc.pid, signal.SIGTERM)
        elif reason is not None and by is None:
            by, signalled = reason, time.time()
            signal_group(proc.pid, signal.SIGTERM)
        elif signalled is not None and time.time() - signalled >= grace:
            signal_group(proc.pid, signal.SIGKILL)
    code, rusage = ended
    if by is not None:
        signal_group(proc.pid, signal.SIGKILL)  # what the leader left behind in its group
    return Ended(code, by or EXIT, meter.reaped(rusage))
