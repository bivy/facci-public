"""A job's log and folder: the capped log the supervisor writes (JobLog, LogRelay), its readers (job_log_text, stream_log),
and what the prune packs and removes (log_removals, log_packs). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import contextlib
import os
import re
import select
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, List, Optional

from attempt_runner import group_alive
from job_env import FAILED_EVIDENCE_FILE, OUTCOMES_FILE, RECEIPTS_FILE, RESULT_FILE, STEPS_FILE
from job_store import Store, private_files

zstd: Any = None  # an older Python, or a 3.14 built without zstd, reads a plain `log` only (job_log_bytes)
if sys.version_info >= (3, 14):
    try:
        from compression import zstd as _zstd
        zstd = _zstd
    except ImportError:  # its _zstd extension is optional: the executor starts and packs nothing (pack_logs)
        pass

# The log prune: a finished job's folder loses its Evidence (all but its Records files) EVIDENCE_DAYS after it finishes and
# goes whole after RECORDS_DAYS.
EVIDENCE_DAYS = 1  # with 7 days the logs of a busy Mac held 78.6 GB, 45 GB of it 3 to 7 days old
RECORDS_DAYS = 30
RECORD_ARTIFACTS = frozenset({RESULT_FILE, STEPS_FILE, OUTCOMES_FILE, RECEIPTS_FILE,  # in `artifacts/`
                              FAILED_EVIDENCE_FILE})  # a job's failed cases
RECORD_FOLDERS = frozenset({"failed-evidence"})  # in `artifacts/`: their copied files
SAMPLE_FILE = re.compile(r"^sample-\d+\.json$")  # the whole-job sample of each attempt, a Records file beside `log`

# The cap at write: past LOG_HEAD_BYTES + LOG_TAIL_BYTES (200 MB) a job's log keeps
# its first LOG_HEAD_BYTES, one LOG_CAP_MARK line and its newest LOG_TAIL_BYTES (JobLog); one job wrote 3.6 GB.
LOG_HEAD_BYTES = 100_000_000
LOG_TAIL_BYTES = 100_000_000
LOG_CAP_MARK = "\njob-executor: the log reached its 200 MB cap; %d bytes of output were dropped here\n"
LOG_CAP_LINE = re.compile(rb"\njob-executor: the log reached its 200 MB cap; (\d+) bytes of output were dropped here\n")
EXECUTOR_LINE = b"job-executor: "  # how the executor's own lines in a job log start (JobLog.seed)
CAPPED_NOTE = b"[log capped]\n"  # a streaming reader's line where a compaction moved its place (stream_log)
STREAM_BACK_BYTES = 64 * 1024  # how far before the log's end such a reader goes on
SEED_WINDOW = 4096  # bytes around a reattempt's head where JobLog.seed looks for the earlier cap line
RELAY_CHUNK = 1 << 16  # bytes the relay reads from the job's pipe at a time
RELAY_POLL_SECONDS = 0.1
RELAY_LINGER_SECONDS = 5.0  # after the leader ends, the relay ends with its group, at the latest this long after

# A finished job's `log` becomes LOG_PACKED (zstd, level 3: 11 to 12 times smaller on two 200 MB logs) when the prune
# removes its folder's Evidence. Every reader opens either form through job_log_text.
LOG_NAME, LOG_PACKED = "log", "log.zst"


def log_removals(store, now):
    """The paths the log prune removes at `now`, removing nothing: the folder of each job that finished over RECORDS_DAYS
    ago, and the Evidence of one that finished over EVIDENCE_DAYS ago (evidence_of)."""
    found: List[Path] = []
    for job in store.finished_before(now - EVIDENCE_DAYS * 86400):
        age, folder = now - job["finished_at"], Path(job["log"]).parent
        if age > RECORDS_DAYS * 86400:
            if folder.exists():
                found.append(folder)
        elif age > EVIDENCE_DAYS * 86400:
            found.extend(evidence_of(folder))
    return found


def log_packs(store: "Store", now: float) -> "list[Path]":
    """The plain `log` files the prune packs into LOG_PACKED at `now`, packing nothing: each of a finished job that finished over EVIDENCE_DAYS ago and has a folder still (RECORDS_DAYS), oldest first."""
    found = []
    for job in store.finished_before(now - EVIDENCE_DAYS * 86400):
        path = Path(job["log"])
        if now - job["finished_at"] <= RECORDS_DAYS * 86400 and path.is_file():
            found.append(path)
    return found


def pack_log(path: "str | os.PathLike[str]") -> None:
    """Write `path`, a job's `log`, as its packed twin beside it (LOG_PACKED), then remove it: a reader finds one or the
    other at every moment. The packed file is written as `log.part`, synced to disk, and only then renamed, so a power
    loss never leaves a `log.zst` without its data once `log` is gone. A pack that fails leaves `log` as it was, removes
    its part and raises OSError; a Python without zstd raises it at once."""
    if zstd is None:
        raise OSError("this Python %d.%d has no compression.zstd" % sys.version_info[:2])
    path = Path(path)
    part = packed_twin(path).with_suffix(".part")
    try:
        with open(path, "rb") as source, private_files(), open(part, "wb") as raw:
            with zstd.ZstdFile(raw, "wb", level=3) as target:
                shutil.copyfileobj(source, target, 1 << 20)
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(part, packed_twin(path))
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    path.unlink()


def packed_twin(path: "str | os.PathLike[str]") -> Path:
    """The packed form of the log file at `path`: `log.zst` beside a job's `log`."""
    return Path(path).with_name(Path(path).name + ".zst")


def job_log_bytes(log: "str | os.PathLike[str]", tail: Optional[int] = None) -> bytes:
    """The bytes of a job's log in either form, as they were written: `log` is its job folder (`logs/<id>/`) or the
    record's `log` path, read while that plain file is there (a running job's always is), else its packed twin beside it
    (`log.zst`, pack_log). `tail` keeps only its last that many bytes. Neither file raises FileNotFoundError; any other
    failed read raises OSError, a damaged `log.zst` (truncated, empty or no zstd) included, and so does a packed log
    under a Python without compression.zstd (before 3.14), saying so."""
    plain = Path(log) / LOG_NAME if Path(log).is_dir() else Path(log)
    try:
        with open(plain, "rb") as handle:
            if tail is not None:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - tail))
            return handle.read()
    except FileNotFoundError:
        pass
    packed = packed_twin(plain)
    if zstd is None:
        if packed.exists():
            raise OSError("%s cannot be read: this Python %d.%d has no compression.zstd" % ((packed,) + sys.version_info[:2]))
        raise FileNotFoundError(2, "no job log", str(plain))
    try:
        with zstd.open(packed, "rb") as handle:  # FileNotFoundError when neither is there
            if tail is None:
                return handle.read()
            data = b""
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                data = (data + chunk)[-tail:]
            return data
    except (EOFError, zstd.ZstdError) as exc:
        raise OSError("%s cannot be read: %s" % (packed, exc)) from exc


def job_log_text(log: "str | os.PathLike[str]", tail: Optional[int] = None) -> str:
    """job_log_bytes as text: bytes that are no UTF-8 are replaced. Every reader of a finished job's log reads it
    through these two."""
    return job_log_bytes(log, tail).decode("utf-8", "replace")


def evidence_of(folder: "str | os.PathLike[str]") -> "list[Path]":
    """The entries of a job folder that are not its Records: everything but `log` or LOG_PACKED, `sample-<n>.json` and
    the RECORD_ARTIFACTS files and RECORD_FOLDERS folders in `artifacts/`. A folder that cannot be read names none."""
    found = []
    try:
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if entry.name in (LOG_NAME, LOG_PACKED) or SAMPLE_FILE.match(entry.name):
                    continue
                if entry.name == "artifacts" and entry.is_dir(follow_symlinks=False):
                    with os.scandir(entry.path) as inner:
                        found.extend(Path(e.path) for e in sorted(inner, key=lambda e: e.name)
                                     if not (e.name in RECORD_ARTIFACTS and e.is_file(follow_symlinks=False)
                                             or e.name in RECORD_FOLDERS and e.is_dir(follow_symlinks=False)))
                    continue
                found.append(Path(entry.path))
    except OSError:
        return []
    return found


def remove_entry(path):
    """Remove a file, a link or a folder; one that is gone or cannot be removed is left (the next prune tries again)."""
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()


class JobLog:
    """A job's `log` as its supervisor writes it, under the cap: the first `head` bytes stay, and
    past `head` + `tail` one LOG_CAP_MARK line, counting the output dropped, stands at `head` with only the newest `tail`
    bytes after it. The file holds up to `head` + 2 `tail` while the job runs: each compaction moves the newest `tail`
    down behind the mark, and `settle` makes the last one, so the finished log ends with the job's last output.

    `write` is the executor's own line, which is never dropped: one past the head is copied behind the mark when its
    place goes. `output` is the job's. The supervisor is the log's one writer while its job runs. A reattempt reopens
    the log and takes up what the earlier attempts left past the head (seed): their executor lines and the mark's count.
    Once closed, `write` and `output` write nothing."""

    def __init__(self, path: "str | os.PathLike[str]", head: int = LOG_HEAD_BYTES, tail: int = LOG_TAIL_BYTES) -> None:
        with private_files():
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        self.size = os.fstat(self.fd).st_size  # an earlier attempt's log is appended to, as before
        self.head, self.tail = head, tail
        self.start = head  # where the kept tail begins: the head's end, then behind the mark and the copied lines
        self.dropped, self.copied = 0, b""
        self.kept: "list[tuple[int, bytes]]" = []  # (offset, line) of the executor's lines past the head
        self.lock = threading.Lock()
        self.closed = False
        self.seed()

    def __enter__(self) -> "JobLog":
        return self

    def __exit__(self, *_: object) -> None:
        with contextlib.suppress(OSError):
            self.settle()
        with self.lock:  # a relay thread still running finds the log closed, never another file on this descriptor
            self.closed = True
            os.close(self.fd)

    def seed(self) -> None:
        """Take up an earlier attempt's log past the head: its cap line, found within SEED_WINDOW bytes at or after
        `head` (after an executor line that crosses `head`, where that attempt's head moved), with its count, and the
        block of `job-executor:` lines straight after it, which an earlier compaction kept. Nothing else past the head
        is kept, so a job's own lines that look like the executor's go as any output does. With no cap line, an
        executor line across `head` still moves the head to its end."""
        if self.size <= self.head:
            return
        base = max(0, self.head - SEED_WINDOW)
        window = os.pread(self.fd, self.head - base + SEED_WINDOW, base)
        head = self.head
        at = window.rfind(EXECUTOR_LINE, 0, head - base)  # JobLog.write moves the head for a line that need not start one
        end = window.find(b"\n", at) if at != -1 else -1
        if end != -1 and base + end + 1 > head:
            head = base + end + 1  # the executor line across the head stays in it whole
        found = LOG_CAP_LINE.search(window, head - base)
        if not found:
            self.head = self.start = head
            return
        self.head, self.start, self.dropped = base + found.start(), base + found.end(), int(found.group(1))
        offset = self.start
        while offset < self.size:
            chunk = os.pread(self.fd, SEED_WINDOW, offset)
            end = chunk.find(b"\n")
            if not chunk.startswith(EXECUTOR_LINE) or end == -1:
                break
            self.kept.append((offset, chunk[:end + 1]))
            offset += end + 1

    def write(self, data: bytes) -> None:
        with self.lock:
            if self.closed:
                return
            if self.size < self.head < self.size + len(data) and not self.dropped:
                self.head = self.start = self.size + len(data)  # a line across the head's end stays in it whole
            elif self.size >= self.head:
                self.kept.append((self.size, bytes(data)))
            self.put(data)

    def output(self, data: bytes) -> None:
        with self.lock:
            if self.closed:
                return
            self.put(data)
            if self.size - self.start >= 2 * self.tail:
                self.compact()

    def settle(self) -> None:
        """The last compaction, once the job's output ended: the log ends with its newest `tail` bytes."""
        with self.lock:
            if not self.closed and self.size - self.start > self.tail:
                self.compact()

    def put(self, data: bytes) -> None:
        pwrite_all(self.fd, data, self.size)
        self.size += len(data)

    def compact(self) -> None:
        cut = self.size - self.tail
        for offset, line in self.kept:
            if offset < cut < offset + len(line):
                cut = offset + len(line)  # an executor line the cut would split stays whole in the tail
        moved = [line for offset, line in self.kept if offset < cut]
        dropped = self.dropped + cut - self.start - sum(len(line) for line in moved)
        block = (LOG_CAP_MARK % dropped).encode() + self.copied + b"".join(moved)
        dest = self.head + len(block)
        if dest > cut:  # too little to drop to make room for the mark: the next compaction does it
            return
        pwrite_all(self.fd, block, self.head)
        source = cut
        while source < self.size:  # forward, dest never past source, so each chunk is read before it is overwritten
            chunk = os.pread(self.fd, min(RELAY_CHUNK * 16, self.size - source), source)
            if not chunk:
                break
            pwrite_all(self.fd, chunk, dest + source - cut)
            source += len(chunk)
        length = self.size - cut
        os.ftruncate(self.fd, dest + length)
        self.kept = [(offset - cut + dest, line) for offset, line in self.kept if offset >= cut]
        self.dropped, self.copied, self.start, self.size = dropped, self.copied + b"".join(moved), dest, dest + length


class LogRelay:
    """The relay of a job's output, from the read end `fd` of its stdout and stderr pipe into its JobLog, on a thread of
    the supervisor. It keeps reading on every error, of the log or of the pipe, so the job never waits on a full pipe:
    the output it cannot write is dropped, and the first error is kept (`error`), which run_attempt puts in the job's
    finish detail. `end` stops it once the job's group is gone and the pipe drained, at EOF, or RELAY_LINGER_SECONDS
    after the call, whichever is first: a process that left the group keeps the pipe open for nothing. Then the log
    settles and the read end closes, so a process still writing to it gets SIGPIPE."""

    def __init__(self, log: JobLog, fd: int) -> None:
        self.log, self.fd = log, fd
        self.pgid: Optional[int] = None
        self.until: Optional[float] = None
        self.error: Optional[str] = None
        self.ended = False
        self.thread = threading.Thread(target=self.run, name="log-relay", daemon=True)
        self.thread.start()

    def run(self) -> None:
        poller = select.poll()  # no FD_SETSIZE bound, as select has
        poller.register(self.fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        while self.until is None or time.monotonic() < self.until:
            try:
                ready = poller.poll(RELAY_POLL_SECONDS * 1000)
                data = os.read(self.fd, RELAY_CHUNK) if ready else None
            except (OSError, ValueError) as exc:
                self.failed("the pipe cannot be read: %s" % exc)
                time.sleep(RELAY_POLL_SECONDS)
                continue
            if data == b"":
                return
            if data is None:
                if self.until is not None and self.pgid is not None and not group_alive(self.pgid):
                    return
                continue
            try:
                self.log.output(data)
            except Exception as exc:  # noqa: BLE001 - the job's output is dropped; the job never waits on the pipe
                self.failed(str(exc) or type(exc).__name__)

    def failed(self, why: str) -> None:
        """Keep the first error, and say it once on the supervisor's stderr."""
        if self.error is None:
            self.error = why
            print("job-executor: warning: the job's output is not written to its log: %s" % why, file=sys.stderr,
                  flush=True)

    def end(self, pgid: int) -> None:
        """Stop the relay, settle the log and close the read end, once: a later call returns at once, so it never closes
        a descriptor number another file took since."""
        if self.ended:
            return
        self.ended = True
        self.pgid, self.until = pgid, time.monotonic() + RELAY_LINGER_SECONDS
        self.thread.join()  # it ends within one poll and one write after `until`
        with contextlib.suppress(OSError):
            self.log.settle()
        with contextlib.suppress(OSError):
            os.close(self.fd)
        self.fd = -1


def pwrite_all(fd: int, data: bytes, offset: int) -> None:
    """Write all of `data` at `offset` of `fd`, however many writes it takes."""
    view = memoryview(data)
    while view:
        done = os.pwrite(fd, view, offset)
        offset += done
        view = view[done:]


def stream_log(path: "str | os.PathLike[str]", offset: int, out: BinaryIO) -> int:
    """Write what the live job log at `path` holds past `offset` to `out` and return the new offset. A log shorter than
    `offset` had its tail moved down by a compaction (JobLog): one CAPPED_NOTE line, then the log from
    STREAM_BACK_BYTES before its end, so the job's last lines are shown, a few of them perhaps twice. A log that cannot
    be read writes nothing."""
    with contextlib.suppress(OSError), open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size < offset:
            out.write(CAPPED_NOTE)
            offset = max(0, size - STREAM_BACK_BYTES)
        handle.seek(offset)
        chunk = handle.read()
        offset += len(chunk)
        if chunk:
            out.write(chunk)
        out.flush()
    return offset
