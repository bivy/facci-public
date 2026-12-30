"""Where the executor keeps things under a home folder (docs/spec.md, Folders on disk). Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

from pathlib import Path
from typing import Union

Home = Union[str, Path, None]  # None: this process's own home
RUNNER_NAMES = (Path(".facci") / "runner", Path("actions-runner"))  # the runner folder's names under the home, the first that exists wins


def runner_folder(home: Home = None) -> Path:
    """The runner folder at its real path, under either of its names; a home with neither gets the first."""
    base = Path(home or Path.home())
    return next((base / name for name in RUNNER_NAMES if (base / name).is_dir()), base / RUNNER_NAMES[0]).resolve()


def executor_folder(home: Home = None) -> Path:
    """The executor's own folder, which holds everything it writes."""
    return runner_folder(home) / "executor"


def data_folder(home: Home = None) -> Path:
    """The store: the database, the settings, the locks and the jobs' logs."""
    return executor_folder(home) / "data"


def load_folder(home: Home = None) -> Path:
    """The load reader's figures."""
    return executor_folder(home) / "load"
