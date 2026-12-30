"""Helpers the executor's tests share."""
from __future__ import annotations

import atexit
import contextlib
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path) -> Any:
    """Import the file at `path` as module `name`, registered in `sys.modules`, its folder first on the import path."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s from %s" % (name, path))
    folder = str(Path(path).resolve().parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def private_facci_root() -> Path:
    """Name a temp folder as the test process's FACCI_ROOT, removed at exit; each test then runs with its own root below
    it. A module calls it once, at import."""
    root = Path(tempfile.mkdtemp(prefix="facci-root-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    os.environ["FACCI_ROOT"] = str(root)
    stack = contextlib.ExitStack()
    stack.enter_context(facci_root_per_test(root))
    atexit.register(stack.close)
    return root


@contextlib.contextmanager
def facci_root_per_test(parent: Path) -> Iterator[None]:
    """While open, each test of the process runs with its own FACCI_ROOT, a fresh folder under `parent`."""
    original = unittest.TestCase.run

    def run(test: unittest.TestCase, result: Any = None) -> Any:
        with tempfile.TemporaryDirectory(dir=parent) as root, mock.patch.dict(os.environ, {"FACCI_ROOT": root}):
            return original(test, result)

    with mock.patch.object(unittest.TestCase, "run", run):
        yield


def hold_store(case: unittest.TestCase, store: Any) -> sqlite3.Connection:
    """Create `store`'s file and hold one connection to it until `case` ends, so its per-call connections reuse one `-shm`."""
    store.jobs()
    con = sqlite3.connect(str(store.db_path))
    case.addCleanup(con.close)
    case.addCleanup(store.close)
    con.execute("PRAGMA user_version").fetchone()
    return con


def link_runner_folder(home: Path) -> Path:
    """Lay a test's `home` with the runner folder at `.facci/runner` and a link to it at `actions-runner`; returns the folder."""
    old, new = Path(home) / "actions-runner", Path(home) / ".facci" / "runner"
    new.parent.mkdir(parents=True, exist_ok=True)
    if old.is_dir():
        old.rename(new)
    else:
        new.mkdir()
    old.symlink_to(new)
    return new
