"""What each command of the installer uses (docs/install.md): the installed files, the first settings, the services, and what
runs. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

import paths
import service

SOURCE = Path(__file__).resolve().parent
NOT_INSTALLED = {"tests", "docs", "examples", "README.md", "icon", "__pycache__"}
LAST = ("job_executor.py", "heavy_slots.py")  # copied after the modules they load
SITE = "site.json"  # the installation's own values, beside the code; not one of the copied files
PREFIX, PORT = "org.facci.executor", 8791
PASS_SECONDS = 45
APP = "ExecutorIcon.app"
CPU_TARGET_PCT, TARGET_LINE, STOP_LINE = 80, 0.766, 0.797  # shares of the machine's memory
DISPOSABLE = ("code", "load", "tmp", "build", "cache", "logs", "heavy-slots", APP)


class Refused(RuntimeError):
    """The command cannot go on; the message says why and what to do."""


class Plan(NamedTuple):
    """One installation. `home` is the user's home folder; everything else is below it."""
    home: Path
    prefix: str = PREFIX
    python: str = sys.executable
    port: int = PORT
    icon: bool = True

    @property
    def folder(self) -> Path:
        return paths.executor_folder(self.home)

    @property
    def runner(self) -> Path:
        return paths.runner_folder(self.home)

    @property
    def code(self) -> Path:
        return self.folder / "code"

    @property
    def data(self) -> Path:
        return paths.data_folder(self.home)

    def labels(self) -> List[str]:
        """The services, in the order they stop."""
        return [self.prefix, self.prefix + "-page", self.prefix + "-icon", self.prefix + "-load"]


def say(text: str) -> None:
    print(text, flush=True)


def warn(text: str) -> None:
    print("warning: " + text, file=sys.stderr, flush=True)


def write(path: Path, text: str) -> None:
    """Replace the file whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(text)
    os.replace(part, path)


def read_record(home: Path) -> Optional[Dict[str, Any]]:
    """What the installer wrote of this home's installation; None where nothing is installed."""
    try:
        return dict(json.loads((paths.executor_folder(home) / "install.json").read_text()))
    except FileNotFoundError:
        return None


def commit() -> str:
    """The commit the installed files come from, `unknown` for a copy with no git."""
    done = subprocess.run(["git", "-C", str(SOURCE), "rev-parse", "HEAD"], capture_output=True, text=True)
    return done.stdout.strip() if not done.returncode else "unknown"


# --- what runs --------------------------------------------------------------------------------------------------------

def held(lock: Path) -> bool:
    """Whether a process holds the lock file."""
    try:
        fd = os.open(lock, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def jobs_in(store: Path, where: str = "state IN ('queued', 'running')", values: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    """The jobs of a store folder that `where` names, read without changing it. Refused when the store cannot be read."""
    path = store / "jobs.sqlite"
    if not path.exists():
        return []
    con = None
    try:
        con = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)  # rw: a WAL file's reader needs its lock file
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = 1")
        return [dict(row) for row in con.execute("SELECT id, state, command, cwd, submitter FROM jobs WHERE %s ORDER BY id" % where,
                                                 tuple(values))]
    except sqlite3.Error as exc:
        raise Refused("%s cannot be read (%s)" % (path, exc))
    finally:
        if con:
            con.close()


def named(jobs: List[Dict[str, Any]]) -> str:
    """The jobs in words: number, state, command, folder and who submitted each."""
    return "; ".join("job %s (%s) `%s` in %s, by %s" % (one["id"], one["state"], one["command"], one["cwd"], one["submitter"])
                     for one in jobs)


def refuse_live(store: Path, what: str) -> None:
    """Refuse while a job of the store runs or waits."""
    live = jobs_in(store)
    if live:
        raise Refused("%s has jobs that run or wait: %s. Nothing was changed; wait for them or cancel them, then run this again"
                      % (what, named(live)))


def is_executor(command: List[Any]) -> bool:
    """Whether a launch agent's command runs an executor, this one or an earlier version."""
    return "executor" in command and any(str(part).endswith("/job_executor.py") for part in command)


def other_executors(plan: Plan) -> List[str]:
    """Each executor of this home but the plan's own: a launch agent, or a process that holds the lock of an earlier version."""
    found = [str(path) for path, body in service.installed(plan.home).items()
             if is_executor(body["ProgramArguments"]) and body.get("Label") != plan.prefix]
    locks = {(plan.home / name / "jobs" / "executor.lock").resolve() for name in paths.RUNNER_NAMES}
    return found + ["the process that holds %s" % lock for lock in sorted(locks) if held(lock)]


# --- the files --------------------------------------------------------------------------------------------------------

def lay_code(plan: Plan, device_provider: Optional[str] = None) -> None:
    """Copy this folder's modules over the installed ones, each replaced whole, and delete those it no longer has. A job that
    runs has loaded its own already."""
    files = [path for path in SOURCE.rglob("*") if path.is_file() and path.relative_to(SOURCE).parts[0] not in NOT_INSTALLED
             and "__pycache__" not in path.parts and path.name not in (SITE, "install.sh")]
    for path in sorted(files, key=lambda one: (one.name in LAST, one)):
        target = plan.code / path.relative_to(SOURCE)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        shutil.copy2(path, part)
        os.replace(part, target)
    keep = {plan.code / path.relative_to(SOURCE) for path in files} | {plan.code / SITE}
    for path in list(plan.code.rglob("*")):
        if path.is_file() and path not in keep:
            path.unlink()
    if device_provider is not None:
        site = json.loads((plan.code / SITE).read_text()) if (plan.code / SITE).exists() else {}
        write(plan.code / SITE, json.dumps({**site, "device_provider": device_provider}) + "\n")


def first_settings(cores: int, memory_gb: float) -> Dict[str, Any]:
    """Limits that fit a machine: the rest of its cores and memory stays for the person who uses it."""
    return {"cpu_count": cores, "cpu_target_pct": CPU_TARGET_PCT, "target_line_gb": round(memory_gb * TARGET_LINE, 1),
            "stop_line_gb": round(memory_gb * STOP_LINE, 1)}


def lay_settings(plan: Plan) -> None:
    """The settings and an empty schedule, where there are none."""
    if not (plan.data / "budget.json").exists():
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
        write(plan.data / "budget.json", json.dumps(first_settings(os.cpu_count() or 1, memory), indent=1) + "\n")
    if not (plan.data / "schedule.json").exists():
        write(plan.data / "schedule.json", "[]\n")


def build_icon(plan: Plan) -> bool:
    """Build the menu-bar icon's app into the executor's folder; one that cannot be built is a warning."""
    script = SOURCE / "icon" / "build.sh"
    if not plan.icon or not script.exists():
        return False
    done = subprocess.run(["/bin/sh", str(script), str(plan.folder)], capture_output=True, text=True)
    if done.returncode:
        warn("no menu-bar icon: icon/build.sh failed: %s" % ((done.stderr or done.stdout).strip().splitlines() or ["no output"])[-1])
        shutil.rmtree(plan.folder / APP, ignore_errors=True)
    return not done.returncode


# --- the services -----------------------------------------------------------------------------------------------------

def services(plan: Plan) -> List[service.Service]:
    """The services this installation has files for, in the order they start."""
    path = ":".join([str(Path(plan.python).parent), str(plan.home / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin",
                     str(plan.runner / "git-bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    env = {"HOME": str(plan.home), "PATH": path}
    load = paths.load_folder(plan.home)

    def one(suffix: str, log: str, *command: Any, **more: Any) -> service.Service:
        return service.Service(plan.prefix + suffix, [str(part) for part in command], plan.folder / "logs" / log, **{"env": env, **more})

    made = [one("-load", "load-reader.log", plan.python, plan.code / "load_reader.py", "run", "--folder", load),
            one("", "executor.log", plan.python, plan.code / "job_executor.py", "--store", plan.data, "executor",
                "--load", load / "load.jsonl", "--schedule", plan.data / "schedule.json")]
    if (plan.code / "web.py").exists():
        made.append(one("-page", "page.log", plan.python, plan.code / "web.py", "--port", plan.port))
    if (plan.folder / APP).exists():
        address = {} if plan.port == PORT else {"FACCI_EXECUTOR_URL": "http://127.0.0.1:%d" % plan.port}
        made.append(one("-icon", "icon.log", plan.folder / APP / "Contents" / "MacOS" / "ExecutorIcon", env=dict(env, **address), screen=True))
    return made


def newer(path: Path, since: float) -> bool:
    try:
        return path.stat().st_mtime >= since
    except FileNotFoundError:
        return False


def wait_for(files: List[Tuple[Path, str]], since: float) -> None:
    """Wait until each file was written after `since`; Refused names the first that was not."""
    end = time.monotonic() + PASS_SECONDS
    for path, what in files:
        while not newer(path, since):
            if time.monotonic() >= end:
                raise Refused("%s: %s was not written in %d s" % (what, path, PASS_SECONDS))
            time.sleep(0.5)


def set_up(plan: Plan, device_provider: Optional[str] = None) -> None:
    """Lay the files, start the services and wait for the executor's first pass."""
    if SOURCE == plan.code.resolve():
        raise Refused("%s is the installed copy; run install.sh of a checkout" % SOURCE)
    lay_code(plan, device_provider)
    lay_settings(plan)
    build_icon(plan)
    write(plan.folder / "install.json", json.dumps({"commit": commit(), "prefix": plan.prefix, "python": plan.python,
                                                    "port": plan.port, "icon": plan.icon}, indent=1) + "\n")
    since = time.time()
    made = services(plan)
    for one in made:
        service.start(one, plan.home)
    for label in set(plan.labels()) - {one.label for one in made}:
        service.remove(label, plan.home)
    wait_for([(paths.load_folder(plan.home) / "load-now.json", "the load reader does not run (logs/load-reader.log)"),
              (plan.data / "executor.pass", "the executor completed no pass (logs/executor.log)")], since)
    for one in made:
        if not service.running(one.label):
            warn("%s does not run; see %s" % (one.label, one.log))


def take_down(plan: Plan) -> None:
    """Remove the services, then the files they ran."""
    for label in plan.labels():
        service.remove(label, plan.home)
    for name in DISPOSABLE:
        shutil.rmtree(plan.folder / name, ignore_errors=True)
    (plan.folder / "install.json").unlink(missing_ok=True)
