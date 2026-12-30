"""The executor's processes as macOS launch agents of the user's (docs/install.md). The one module that calls launchd: another
system replaces it. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

LOAD_TRIES = 15  # launchd refuses a label for a moment after it was unloaded
UNLOAD_SECONDS = 30


class ServiceError(RuntimeError):
    """launchd refused."""


class Service(NamedTuple):
    label: str
    command: List[str]
    log: Path
    env: Dict[str, str]
    screen: bool = False  # an app with a menu-bar item: only in a login with a screen, and not started again once quit


def _launchctl(*args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain() -> str:
    return "gui/%d" % os.getuid()


def folder(home: Path) -> Path:
    return Path(home) / "Library" / "LaunchAgents"


def installed(home: Path) -> Dict[Path, Dict[str, Any]]:
    """{file: its content} of each of the user's launch agents; one that cannot be read is left out."""
    found = {}
    for path in sorted(folder(home).glob("*.plist")):
        try:
            body = plistlib.loads(path.read_bytes())
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        if isinstance(body, dict) and isinstance(body.get("ProgramArguments"), list):
            found[path] = body
    return found


def content(service: Service) -> Dict[str, Any]:
    """The launch agent. A job's supervisor outlives a restart of the executor (AbandonProcessGroup)."""
    body: Dict[str, Any] = {"Label": service.label, "ProgramArguments": service.command, "RunAtLoad": True,
                            "ProcessType": "Interactive", "EnvironmentVariables": service.env,
                            "StandardOutPath": str(service.log), "StandardErrorPath": str(service.log)}
    if service.screen:
        return dict(body, LimitLoadToSessionType="Aqua")
    return dict(body, KeepAlive=True, ThrottleInterval=10, AbandonProcessGroup=True)


def running(label: str) -> bool:
    done = _launchctl("print", "%s/%s" % (_domain(), label))
    return not done.returncode and "state = running" in done.stdout


def loaded(label: str) -> bool:
    return not _launchctl("print", "%s/%s" % (_domain(), label)).returncode


def file_of(label: str) -> Optional[Path]:
    """The file a loaded service was started from; None when it is not loaded."""
    found = re.search(r"^\s*path = (/.*)$", _launchctl("print", "%s/%s" % (_domain(), label)).stdout, re.M)
    return Path(found.group(1)) if found else None


def stop(label: str) -> None:
    """Unload the service and wait until it is gone. It starts again at the next login while its file is there."""
    end = time.monotonic() + UNLOAD_SECONDS
    _launchctl("bootout", "%s/%s" % (_domain(), label))
    while loaded(label):
        if time.monotonic() >= end:
            raise ServiceError("%s did not stop in %d s" % (label, UNLOAD_SECONDS))
        time.sleep(0.2)


def load(path: Path) -> None:
    """Start the service whose file is `path`."""
    for attempt in range(LOAD_TRIES):
        done = _launchctl("bootstrap", _domain(), str(path))
        if not done.returncode:
            return
        time.sleep(1)
    raise ServiceError("%s did not load: %s" % (path.stem, (done.stderr or done.stdout).strip()))


def start(service: Service, home: Path) -> None:
    """Write the service's file and start it, in place of the one that runs."""
    path = folder(home) / (service.label + ".plist")
    path.parent.mkdir(parents=True, exist_ok=True)
    service.log.parent.mkdir(parents=True, exist_ok=True)
    stop(service.label)
    path.write_bytes(plistlib.dumps(content(service)))
    load(path)


def remove(label: str, home: Path) -> None:
    """Stop the service and delete its file."""
    path = folder(home) / (label + ".plist")
    if path.exists():
        path.unlink()  # first: a login meanwhile starts nothing
    stop(label)
