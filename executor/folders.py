"""The folders a job uses and what it holds (docs/spec.md, Folders). Python 3.9 import-safe.

It deletes only folders it made itself: `tmp/<job>` and `out/<job>`, named by the job's number, and with clean_unused() those in
`build/` and `cache/`. A path that a caller or a declaration names is recorded and never deleted."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

import paths
import project

FACCI_JOB_OUTPUT = "FACCI_JOB_OUTPUT"  # the job's output folder
FACCI_JOB_CACHES = "FACCI_JOB_CACHES"  # the folder that holds each `--cache NAME`
PROJECT_FILE = ".executor.json"  # a project's own declarations, at its root
OWN = {"temporary": "tmp", "output": "out", "build": "build", "cache": "cache"}  # kind: its folder under the executor's
DAY = 86400
UNUSED_DAYS = 7  # a build folder or cache unused this long may go
SWEEP_SECONDS = 60
UNENDED = ("queued", "running")
STARTERS = ("env", "xcrun")  # words before the tool
SHELLS = ("sh", "bash", "zsh")
NAME = re.compile(r"[a-z0-9_][a-z0-9_.-]*")  # a cache's name; one case, since macOS reads `Models` and `models` as one folder
FOLDER_KIND = "folder"  # wait_kind of a job that waits for another's folder
ASIDE = ".going-"  # the name a build folder or cache has while it is deleted

_swept: Dict[str, float] = {}  # by store folder: when sweep last looked


class Prepared(NamedTuple):
    env: Dict[str, str]  # variables to add to the job's own
    command: List[str]  # the job's command with the tool's folder options
    allowed: List[str]  # the paths the job may write


# --- the declaration of a job ---------------------------------------------------------------------------------------

def _declarations(root: Optional[str]) -> Dict[str, dict]:
    """The ready declarations with the project's own over them, each key by itself."""
    found = json.loads((Path(__file__).resolve().parent / "declarations.json").read_text())
    own = Path(root or "/") / PROJECT_FILE
    if root and own.is_file():
        given = json.loads(own.read_text())
        if not isinstance(given, dict) or not all(isinstance(declared, dict) for declared in given.values()):
            raise ValueError("%s is not {NAME: {KEY: ...}}" % own)
        for name, declared in given.items():
            found[name] = dict(found.get(name, {}), **declared)
    return found


def _tool(command: List[str]) -> int:
    """Where the command's tool stands: past `env NAME=value`, `xcrun` and a shell that runs a script file."""
    at = 0
    while at < len(command) - 1:
        word, following = Path(command[at]).name, command[at + 1]
        if not (word in STARTERS or "=" in command[at] or word in SHELLS) or following.startswith("-"):
            break
        at += 1
    return at


def _declared(job: dict) -> Tuple[dict, int]:
    """(the job's declaration, where its tool stands): the one it names, else its tool's, else the script's."""
    known, at = _declarations(job["project_root"]), _tool(job["command"])
    name = job["folders"].get("declaration")
    if name is None:
        tool = Path(job["command"][at]).name
        name = next((one for one, declared in known.items() if any(fnmatch.fnmatch(tool, seen) for seen in declared.get("tools", []))), "script")
    if name not in known:
        raise ValueError("there is no declaration %r; there are %s" % (name, ", ".join(sorted(known))))
    return known[name], at


def _options(declared: dict, command: List[str]) -> List[List[str]]:
    """The declared options the command takes and does not give itself."""
    if declared.get("when") and not set(declared["when"]) & set(command):
        return []
    return [option for option in declared.get("options", []) if option[0] not in command]


def _copy_of(job: dict) -> Optional[str]:
    """The project copy the job builds in alone, or None for a job that shares it."""
    try:
        declared, _ = _declared(job)
    except (OSError, ValueError):  # the start says what is wrong with the project's file
        return None
    given = [option for option in declared.get("options", []) if option[0] in job["command"]]
    return job["project_root"] if declared.get("alone") and not given else None


def waits(store: Any, queued: List[dict], running: List[dict]) -> Dict[int, Tuple[str, str]]:
    """{job id: (kind, reason)} of the queued jobs that wait for a folder another job uses."""
    first: Dict[str, List[int]] = {}  # project copy: the jobs that have it, or get it next
    found, up = {}, {job["id"] for job in running}
    for job in list(running) + sorted(queued, key=lambda one: (one["parent"] not in up, one["id"])):  # a running job waits for its child
        copy = _copy_of(job)
        if copy is None:
            continue
        others = [number for number in first.get(copy, []) if number != job["parent"]]  # a parent waits for its child
        if others and job["state"] == "queued":
            found[job["id"]] = (FOLDER_KIND, "job %d comes first in the project copy %s" % (others[0], copy))
        else:
            first.setdefault(copy, []).append(job["id"])
    return found


# --- the executor's own folders -------------------------------------------------------------------------------------

def _base(store: Any) -> Path:
    """The folder the executor makes a job's folders under: its own, or for another store (a test's) that store's."""
    folder = Path(store.dir).resolve()
    return paths.executor_folder() if folder == paths.data_folder() else folder


def _own(store: Any, row: dict, job: Optional[int] = None) -> bool:
    """Whether the recorded folder is one the executor made: a name directly in its kind's folder, for a temporary or output
    folder a job's number, and `job`'s where one is given."""
    path = Path(row["path"])
    if row["kind"] not in OWN or path.parent != _base(store) / OWN[row["kind"]]:
        return False
    return row["kind"] in ("build", "cache") or (path.name.isdigit() if job is None else path.name == str(job))


def _job_of(row: dict) -> int:
    """The job of its own temporary or output folder."""
    return int(Path(row["path"]).name)


def _make(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _measure(path: Path) -> Tuple[int, bool]:
    """(the bytes on disk as `du` counts them, whether another volume is mounted inside)."""
    total, mounted, seen, left = 0, False, set(), [str(path)]
    try:
        device = os.lstat(path).st_dev
    except FileNotFoundError:
        return 0, False
    while left:
        one = left.pop()
        try:
            stat = os.lstat(one)
            if stat.st_dev != device:
                mounted = True
                continue
            if stat.st_nlink > 1 and not os.path.isdir(one):
                if stat.st_ino in seen:
                    continue
                seen.add(stat.st_ino)
            total += stat.st_blocks * 512
            if os.path.isdir(one) and not os.path.islink(one):
                left.extend(entry.path for entry in os.scandir(one))
        except (FileNotFoundError, PermissionError):  # gone since it was listed, or the job closed it
            continue
    return total, mounted


def _delete(base: Path, kind: str, name: str) -> int:
    """Delete the folder `name` of `kind`; the bytes it held. It follows no link and enters no other volume."""
    parent = base / OWN[kind]
    path = parent / name
    if not name or name in (".", "..") or "/" in name or os.path.realpath(parent) != str(parent):
        raise ValueError("%s is not the executor's own folder" % path)
    if path.is_symlink():
        path.unlink()
        return 0
    size, mounted = _measure(path)
    if mounted:
        raise ValueError("%s has a mounted volume inside; it stays" % path)
    if path.exists():
        shutil.rmtree(path)
    return size


# --- a job's start and end ------------------------------------------------------------------------------------------

class _Places:
    """The folders of one job as its declaration's texts name them; build folder and caches are made when first named."""

    def __init__(self, store: Any, job: dict, home: str) -> None:
        self.store, self.job, self.home, self.base = store, job, home, _base(store)
        self.made: List[str] = []

    def use(self, kind: str, folder: str, name: Optional[str] = None, shared: bool = False) -> str:
        """The executor's own folder `folder` of `kind`, recorded before it is made: what is on disk is always on record."""
        path = self.base / OWN[kind] / folder
        if kind == "output" and path.exists() and not self.store.folder_rows(job=self.job["id"], kind=kind):
            path.rename(path.with_name("%s.before-%d" % (folder, self.store.clock())))  # an earlier database's job of this number; it stays
        self.store.add_folder(self.job["id"], kind, path, name, self.job["project"], self.job["project_root"], shared)
        self.made.append(str(_make(path)))
        return str(path)

    def cache(self, name: str) -> str:
        if not NAME.fullmatch(name):
            raise ValueError("a cache's name is one lower-case word, not %r" % name)
        return self.use("cache", name, name, shared=True)

    def build(self) -> str:
        root = self.job["project_root"]
        name = re.sub(r"[^A-Za-z0-9_-]", "-", self.job["project"] or Path(root).name)[:30]
        return self.use("build", "%s-%s" % (name, hashlib.sha256(root.encode()).hexdigest()[:8]), Path(root).name)

    def fill(self, text: str) -> str:
        """`text` with {build}, {cache:NAME}, {home} and {project} as paths."""
        def path(found: "re.Match[str]") -> str:
            word = found.group(1)
            if word.startswith("cache:"):
                return self.cache(word[len("cache:"):])
            if word not in ("build", "home", "project"):
                raise ValueError("a declaration names {%s}; there are {build}, {cache:NAME}, {home} and {project}" % word)
            return self.build() if word == "build" else self.home if word == "home" else self.job["project_root"]
        return re.sub(r"\{([^{}]*)\}", path, text)


def prepare(store: Any, job: dict, attempt: int, env: Dict[str, str]) -> Optional[Prepared]:
    """Make the job's folders before its command starts; None starts it with today's TMPDIR and command."""
    job = dict(job, project_root=job["project_root"] or job["cwd"])
    declared, at = _declared(job)
    given, number, root = job["folders"], job["id"], job["project_root"]
    places = _Places(store, job, env.get("HOME") or str(Path.home()))
    _delete(places.base, "temporary", str(number))  # what a lost attempt left

    def named(path: str) -> str:
        return os.path.join(job["cwd"], os.path.expanduser(path))

    store.add_folder(number, "work", root, None, job["project"], root)
    temporary = places.use("temporary", str(number))
    if given.get("output"):
        output = named(given["output"])
        store.add_folder(number, "output", output, None, job["project"], root)
    else:
        output = places.use("output", str(number))
    more = {"TMPDIR": temporary, FACCI_JOB_OUTPUT: output}
    if given.get("caches"):
        more[FACCI_JOB_CACHES] = str(places.base / OWN["cache"])
        for name in given["caches"]:
            places.cache(name)
    kept = [env[name] for name in declared.get("env", {}) if env.get(name)]  # the caller's own choice stays
    more.update({name: places.fill(text) for name, text in declared.get("env", {}).items() if not env.get(name)})
    more.update({name: " ".join(filter(None, (env.get(name), places.fill(text)))) for name, text in declared.get("env_add", {}).items()})
    options = [places.fill(word) for option in _options(declared, job["command"]) for word in option]
    others = [(named(path), False) for path in given.get("writes", [])] + [(places.fill(path), True) for path in declared.get("writes", [])]
    for path, shared in others:
        store.add_folder(number, "other", path, shared=shared)
    git = project.shared_git(Path(root))  # a worktree's git writes there
    allowed = [root, *([str(git)] if git else []), job["cwd"], job["artifacts"], output, *places.made, *(path for path, _ in others), *filter(os.path.isabs, kept)]
    command = job["command"][:at + 1] + options + job["command"][at + 1:]
    return Prepared(more, command, list(dict.fromkeys(os.path.realpath(path) for path in allowed)))


def _end(store: Any, job: dict) -> None:
    """Measure the job's own output and temporary folders, record when the output goes, and delete the temporary one."""
    now, keep = store.clock(), job["folders"].get("keep_output")
    keep = DAY if keep is None else keep
    # the temporary folder last: while its row is not freed, sweep ends the job's folders again
    rows = [row for kind in ("output", "temporary") for row in store.folder_rows(job=job["id"], kind=kind) if _own(store, row, job["id"])]
    for row in rows:
        path = Path(row["path"])
        empty = not path.is_dir() or not any(path.iterdir())
        if row["kind"] == "temporary" or keep == 0 or empty:
            store.note_folder(path, bytes=_delete(_base(store), row["kind"], path.name), freed_at=now)
        else:
            store.note_folder(path, bytes=_measure(path)[0], delete_at=None if keep == "always" else now + keep)


def settle(store: Any, job: dict, attempt: int) -> None:
    """The command ended: measure the job's folders, delete the temporary one and record when the output goes."""
    for row in store.folder_rows(job=job["id"]):
        day_old = row["measured_at"] is None or store.clock() - row["measured_at"] >= DAY
        if row["kind"] == "build" or (row["kind"] == "output" and not _own(store, row, job["id"])) or (row["kind"] == "cache" and day_old):
            store.note_folder(row["path"], bytes=_measure(Path(row["path"]))[0])
    _end(store, job)


def sweep(store: Any) -> None:
    """Remove what a lost job left and what is past its time. Called each pass, so it paces itself."""
    now, key = store.clock(), str(store.dir)
    if key in _swept and now - _swept[key] < SWEEP_SECONDS:
        return
    _swept[key] = now
    problems = []
    for row in store.folder_rows(kind="temporary") + store.folder_rows(kind="output"):
        left = row["kind"] == "temporary" or (row["delete_at"] is not None and row["delete_at"] <= now)
        if row["freed_at"] is not None or not left or not _own(store, row):
            continue
        job = store.job(_job_of(row))
        if job is not None and job["state"] in UNENDED:  # a queued one may have been stopped to start again
            continue
        try:
            if row["kind"] == "temporary" and job is not None:
                _end(store, job)
            else:
                store.note_folder(row["path"], bytes=_delete(_base(store), row["kind"], Path(row["path"]).name), freed_at=now)
        except (OSError, ValueError) as exc:  # the others go on
            problems.append(str(exc))
    if problems:
        raise RuntimeError("; ".join(problems))


# --- what is held ---------------------------------------------------------------------------------------------------

def _title(row: dict, job: Optional[dict]) -> str:
    if row["kind"] == "cache":
        return "Shared cache: %s" % row["name"]
    if row["kind"] == "build":
        return "Build folder: %s" % ", ".join(dict.fromkeys(filter(None, (row["project"], row["name"]))))
    tool = ", " + Path(job["command"][_tool(job["command"])]).name if job else ""
    return "%s of job %d%s" % ("Output" if row["kind"] == "output" else "Temporary files", _job_of(row), tool)


def _in_use(store: Any) -> Set[str]:
    """The paths running jobs use."""
    return {row["path"] for job in store.jobs(states=("running",)) for row in store.folder_rows(job=job["id"])}


def holds(store: Any) -> List[Dict[str, Any]]:
    """The rows of /api/disk `largest`, largest first."""
    used, rows = _in_use(store), []
    for row in store.folder_rows():
        if row["freed_at"] is not None or not _own(store, row):
            continue
        path, in_use = row["path"], row["path"] in used
        number = _job_of(row) if row["kind"] in ("temporary", "output") else None
        job = None if number is None else store.job(number)
        # a running job's own folders grow, so they are measured now
        size = _measure(Path(path))[0] if row["bytes"] is None or (in_use and number is not None) else row["bytes"]
        rows.append({"kind": row["kind"], "title": _title(row, job), "path": path, "job": number, "project": None if row["shared"] else row["project"],
                     "bytes": size, "used_at": row["used_at"], "in_use": in_use,
                     "unused_copy": row["kind"] == "build" and not Path(row["project_root"]).exists(), "delete_at": row["delete_at"],
                     "can_free": number is not None and (job is None or job["state"] not in UNENDED)})
    return sorted(rows, key=lambda one: -one["bytes"])


def free(store: Any, number: int) -> int:
    """Delete the finished job's own temporary and output folders; the bytes freed. ValueError says why not."""
    job = store.job(number)
    rows = [row for kind in ("temporary", "output") for row in store.folder_rows(kind=kind) if _own(store, row, number)]
    if job is None and not rows:  # a job's record goes after 30 days, and an output kept longer is still freed
        raise ValueError("there is no job %d" % number)
    if job is not None and job["state"] in UNENDED:
        raise ValueError("job %d is %s; its files can go once it has ended" % (number, job["state"]))
    freed = 0
    for row in rows:
        if row["freed_at"] is None:
            size = _delete(_base(store), row["kind"], str(number))
            store.note_folder(row["path"], bytes=size, freed_at=store.clock())
            freed += size
    return freed


# --- the row for the daily cleanup ----------------------------------------------------------------------------------

def _idle(store: Any, rows: List[dict]) -> List[dict]:
    """The build folders and caches among `rows` that no running job uses and none used for UNUSED_DAYS."""
    used, before = _in_use(store), store.clock() - UNUSED_DAYS * DAY
    return [row for row in rows if row["kind"] in ("build", "cache") and row["path"] not in used and row["used_at"] < before]


def unused(store: Any) -> List[Dict[str, Any]]:
    """The rows of holds() that the daily cleanup may delete."""
    return _idle(store, holds(store))


def clean_unused(store: Any) -> List[Dict[str, Any]]:
    """Delete what unused() lists; the rows deleted. Each is renamed while no job can record a use of it, so a job that
    starts meanwhile makes the folder anew. One that cannot go is a warning, and the others go on."""
    base, gone = _base(store), []
    for row in unused(store):
        path = Path(row["path"])
        try:
            _delete(base, row["kind"], ASIDE + path.name)  # what a run that was stopped left
            with store.transaction():
                if not _idle(store, [one for one in store.folder_rows(kind=row["kind"]) if one["path"] == row["path"]]):
                    continue
                if path.is_dir() and not path.is_symlink():
                    path.rename(path.with_name(ASIDE + path.name))
            size = _delete(base, row["kind"], ASIDE + path.name)
        except (OSError, ValueError) as exc:
            print("warning: %s stays: %s" % (path, exc), file=sys.stderr)
            continue
        if not path.exists():
            store.note_folder(path, bytes=size, freed_at=store.clock())
        gone.append(dict(row, bytes=size))
    return gone
