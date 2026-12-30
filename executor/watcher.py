"""What a job writes outside its folders (docs/spec.md, Write watcher). Python 3.9 import-safe.

The job runs in a macOS sandbox that allows everything and reports each write outside its folders to the system log, under a
tag of the job's own. A thread reads the tagged lines while the job runs and keeps the places, not the files. MacReports is
the one part that calls macOS; another system gives `start` its own."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Set, Tuple

START_SECONDS = 5.0  # the longest a job waits for its watcher
END_SECONDS = 10.0  # the longest its end waits for the last lines
FAILURES = (OSError, RuntimeError, subprocess.SubprocessError)  # of a watcher that does not work here
MARK_SECONDS = 0.5  # a mark not seen by then is written again

SANDBOX_IN_SANDBOX = "macOS starts no sandbox inside the watcher's, and "
# {type: (its tools' names, why it runs unwatched)}: the start of the list; a type that breaks joins it (_refused).
UNWATCHED: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "iphone-build": (("xcodebuild*",), SANDBOX_IN_SANDBOX + "Xcode starts its own"),
    "swift-tests": (("swift",), SANDBOX_IN_SANDBOX + "Swift packages start their own"),
    "android-build": (("gradlew", "gradle"), "Gradle's daemon outlives the job, so its writes are missed or told of another job"),
    "browser": (("Google Chrome*", "Chromium*", "chromium*", "chrome-headless-shell"), SANDBOX_IN_SANDBOX + "Chromium starts its own"),
    "codex": (("codex",), SANDBOX_IN_SANDBOX + "Codex starts its own for each command"),
}
SHELL_WORDS = re.compile(r"[\s;&|()'\"`]+")
REFUSED = re.compile(rb"sandbox(_apply| initialization failed): Operation not permitted")  # sandbox-exec's words, and Chromium's
REFUSED_REASON = SANDBOX_IN_SANDBOX + "a job of this type starts its own"

# A tool's folder: the first of these that a path starts with. What a job writes nearer the top is in the folder it is in.
PLACE = re.compile("(?:%s)(?![^/])" % "|".join((
    r"[~/].*?/\.git",  # a worktree's jobs write in the main checkout's
    r"~/\.(?:cache|config|local/[^/]+)/[^/]+",
    r"~/Library/(?:Caches|Application Support|Developer|Containers|Group Containers|Logs)/[^/]+",
    r"~/Library/[^/]+",
    r"~/\.[^/]+",
    r"~/[^/]+/[^/]+",
    r"/private/(?:var/)?tmp",  # names under a temporary folder are random
    r"/private/var/folders/[^/]+/[^/]+/(?:C/)?[^/]+",
    r"/private/[^/]+/[^/]+",
    r"/[^/]+/[^/]+")))


class Watch(Protocol):
    command: List[str]  # what to start in place of the job's command

    def finish(self, exit_code: int) -> None:
        """The command ended: record what was seen (Store.set_watched, add_places, add_unwatched)."""


class Reports(Protocol):
    """How a system tells what one job writes outside its folders; made with (job's tag, allowed paths, seen)."""
    prefix: List[str]  # the words before the job's command

    def mark(self, seconds: float) -> bool:
        """Whether `seen` has had every write until now, waiting at most `seconds`."""

    def close(self) -> None:
        """Read no more."""


def place_of(path: str, home: str, folder: bool = False) -> str:
    """The place a written `path` is in, cut to its tool's folder; `folder` when the path is one itself."""
    name = "~" + path[len(home):] if path == home or path.startswith(home + "/") else path
    if re.fullmatch(r"~/\.[^/]+", name):  # a tool's own folder, or its settings file
        return name
    inside = name if folder else name.rpartition("/")[0] or "/"
    found = PLACE.match(inside)
    return found.group() if found else inside


# --- macOS ----------------------------------------------------------------------------------------------------------

SANDBOX_EXEC, LOG = "/usr/bin/sandbox-exec", "/usr/bin/log"
GIT_NOTES = '(regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db")'  # Apple's `git` and compilers rewrite it at any start
REPORT = re.compile(r"(?:\d+ duplicate reports? for )?Sandbox: .*?\(\d+\) allow file-\S+ (?:path:(.*) xattr:\S+|(.*))", re.S)
# Reads until its own input closes, so the reader ends with the supervisor however that ends.
WHILE_READ = '"$@" & cat > /dev/null; kill $!'


def _profile(tag: str, reported: str, more: str = "") -> str:
    return '(version 1)(allow default)(allow file-write* %s (with report) (with message "%s"))%s' % (reported, tag, more)


class MacReports:
    """The sandbox profile and the system log of one job. RuntimeError or OSError when they do not work here."""

    def __init__(self, tag: str, allowed: List[str], seen: Callable[[str], None]) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("the write watcher needs macOS")
        paths = " ".join("(subpath %s)" % json.dumps(path, ensure_ascii=False) for path in allowed)
        # macOS refuses a set-uid or set-gid program such as `ps`, and `log`, inside any sandbox: they run outside it, unseen.
        self.prefix = [SANDBOX_EXEC, "-p", _profile(tag, "", '(allow file-write* %s %s)(allow process-exec* (with no-sandbox)'
                                                    ' (require-any (file-mode #o4000) (file-mode #o2000) (literal "%s")))' % (paths, GIT_NOTES, LOG))]
        self._tag, self._seen, self._marks, self._mark = tag, seen, 0, ""
        self._reading, self._marked = threading.Event(), threading.Event()
        self._log = subprocess.Popen(
            ["/bin/sh", "-c", WHILE_READ, "sh", LOG, "stream", "--style", "ndjson", "--predicate",
             'sender == "Sandbox" AND composedMessage CONTAINS "%s"' % tag],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self._log.stdout is not None
        for line in self._log.stdout:
            if not line.startswith(b"{"):  # `log` says what it filters, just before it reads
                self._reading.set()
                continue
            text, _, tag = json.loads(line)["eventMessage"].rpartition("\n")
            found = REPORT.match(text)
            if tag == self._mark:
                self._marked.set()
            elif tag == self._tag and found:
                self._seen(found.group(1) or found.group(2))

    def mark(self, seconds: float) -> bool:
        """The log keeps the order of writes, so a reported write of our own that is read shows that all before it were."""
        until = time.monotonic() + seconds
        self._marks += 1
        self._marked.clear()
        self._mark = "%smark%d." % (self._tag, self._marks)
        while self._reading.wait(max(0.0, until - time.monotonic())):
            left = until - time.monotonic()
            if left <= 0:
                break
            done = subprocess.run([SANDBOX_EXEC, "-p", _profile(self._mark, '(literal "/dev/null")'), "/bin/sh", "-c", ": > /dev/null"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=left)
            if done.returncode:
                raise RuntimeError("macOS starts no sandbox here")
            if self._marked.wait(min(MARK_SECONDS, left)):
                return True
        return False

    def close(self) -> None:
        assert self._log.stdin is not None
        self._log.stdin.close()
        self._log.wait(timeout=END_SECONDS)


# --- a job's start and end ------------------------------------------------------------------------------------------

def _why_not(store: Any, job: dict, command: List[str]) -> Optional[str]:
    """Why the job runs unwatched, or None."""
    listed = {row["type"]: row["reason"] for row in store.unwatched()}
    for name, (_, reason) in UNWATCHED.items():
        if name not in listed:  # a new store: its list is what the page shows
            store.add_unwatched(name, reason)
            listed[name] = reason
    if not job["watch"]:
        return "the caller asked for it"
    if job["type"] in listed:
        return listed[job["type"]]
    parts = [part for word in command for part in SHELL_WORDS.split(word)]  # a shell's line names its tools inside one word
    words = {Path(word).name for word in [*command, *parts]} | {job["type"] or ""}
    for name, (tools, _) in UNWATCHED.items():
        if any(fnmatch.filter(words, tool) for tool in tools):
            return listed[name]
    if shutil.which(os.path.join(job["cwd"], command[0]) if "/" in command[0] else command[0],
                    path=store.env(job["id"]).get("PATH", os.defpath)) is None:
        return "its command is not found"  # and its start says so
    return None


def _refused(log: str) -> bool:
    """Whether macOS refused a sandbox the job started, by its output."""
    with open(log, "rb") as lines:
        return any(REFUSED.search(line) for line in lines)


class _Watch:
    def __init__(self, store: Any, job: dict, command: List[str], allowed: List[str], reports: Callable[..., Reports]) -> None:
        self.store, self.job, self.home = store, job, os.path.realpath(Path.home())
        self.places: Set[str] = set()
        # the store: a job that starts a job of its own writes there. /dev: every process does
        paths = [os.path.realpath(path) for path in [*allowed, store.dir, "/dev"]]
        self.reports = reports("executor-%d-%s." % (job["id"], uuid.uuid4().hex), paths, self._seen)
        try:
            if not self.reports.mark(START_SECONDS):
                raise RuntimeError("the system log did not answer in %d s" % START_SECONDS)
        except BaseException:
            self.reports.close()
            raise
        self.command = self.reports.prefix + command

    def _seen(self, path: str) -> None:
        self.places.add(place_of(path, self.home, os.path.isdir(path)))

    def finish(self, exit_code: int) -> None:
        try:
            whole = self.reports.mark(END_SECONDS)
            self.reports.close()
        except FAILURES:
            whole = False
        self.store.add_places(self.job["id"], sorted(self.places))
        self.store.set_watched(self.job["id"], "watched" if whole else "not watched: the system log stopped answering during the job")
        if exit_code and self.job["type"] and _refused(self.job["log"]):
            self.store.add_unwatched(self.job["type"], REFUSED_REASON, self.job["id"])


def start(store: Any, job: dict, command: List[str], allowed: List[str], reports: Callable[..., Reports] = MacReports) -> Optional[Watch]:
    """Watch the job's `command`, which may write under `allowed`; None starts it unwatched, and its record says why."""
    why = _why_not(store, job, command)
    if why is None:
        try:
            return _Watch(store, job, command, allowed, reports)
        except FAILURES as exc:
            why = str(exc)
    store.set_watched(job["id"], "not watched: %s" % why)
    return None
