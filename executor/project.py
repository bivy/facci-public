"""The project a folder belongs to (docs/spec.md, Admission). Python 3.9 import-safe."""
from __future__ import annotations

from pathlib import Path
from typing import NamedTuple, Optional, Union


class Project(NamedTuple):
    name: Optional[str]  # what every working copy of the project shares; None in no git checkout
    root: Optional[str]  # this copy's top folder


def of(cwd: Union[str, Path]) -> Project:
    """The project of `cwd`: `name` is the main checkout's for each of its worktrees."""
    folder = Path(cwd).resolve()
    for place in (folder, *folder.parents):
        if (place / ".git").exists():
            return Project(shared_name(place), str(place))
    return Project(None, str(folder))


def shared_git(root: Path) -> Optional[Path]:
    """The git folder that a worktree at `root` shares with its repository's other copies: `<main checkout>/.git`, or a bare
    `<name>.git`; None when `root` is no worktree. A worktree's `.git` is a file naming its own git folder, whose `commondir`
    names the shared one."""
    marker = root / ".git"
    if marker.is_file():
        own = root / marker.read_text().partition("gitdir:")[2].strip()
        if (own / "commondir").is_file():
            return (own / (own / "commondir").read_text().strip()).resolve()
    return None


def shared_name(root: Path) -> str:
    """The name of the folder that holds the repository `root` is a copy of."""
    shared = shared_git(root)
    if shared is None:
        return root.name
    return shared.parent.name if shared.name == ".git" else shared.stem
