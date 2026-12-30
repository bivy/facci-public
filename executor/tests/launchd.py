"""launchd for tests: it keeps which file each label was loaded from, and a loaded executor or load reader leaves its first
file. The older executor's service holds its lock, as the running one does."""
import fcntl
import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Set


class Launchd:
    def __init__(self) -> None:
        self.loaded: Dict[str, Path] = {}
        self.locks: Dict[str, int] = {}
        self.refused: Set[str] = set()  # labels whose program fails: loaded, and it leaves nothing
        self.calls: List[str] = []

    def __call__(self, *args: str) -> "subprocess.CompletedProcess[str]":
        verb, answer, code = args[0], "", 0
        if verb == "bootstrap":
            path = Path(args[2])
            body = plistlib.loads(path.read_bytes())
            self.loaded[body["Label"]] = path
            self.calls.append("start " + body["Label"])
            if body["Label"] not in self.refused:
                self.run(body["Label"], [str(part) for part in body["ProgramArguments"]])
        else:
            label = args[1].split("/")[-1]
            code = 0 if label in self.loaded else 113
            if verb == "print" and not code:
                answer = "\tpath = %s\n\tstate = %s\n" % (self.loaded[label], "waiting" if label in self.refused else "running")
            elif not code:
                del self.loaded[label]
                self.calls.append("stop " + label)
                if label in self.locks:
                    os.close(self.locks.pop(label))
        return subprocess.CompletedProcess(args, code, answer, "")

    def run(self, label: str, command: List[Any]) -> None:
        if "executor" in command:
            store = Path(command[command.index("--store") + 1])
            fd = os.open(store / "executor.lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.locks[label] = fd
            (store / "executor.pass").write_text("")
        elif command[1].endswith("/load_reader.py"):
            folder = Path(command[-1])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "load-now.json").write_text("{}")
