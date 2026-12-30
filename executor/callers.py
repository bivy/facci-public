"""Who adds a job and what it belongs to (docs/spec.md, Job record). Python 3.9 import-safe."""
from __future__ import annotations

import re
import subprocess
from typing import Dict, List, Mapping, Optional

# The variable each agent sets in the commands it runs; neither gives the session's name. Codex comes first: a Codex started
# from a Claude session inherits Claude's variable.
AGENTS = (("Codex", "CODEX_THREAD_ID"), ("Claude", "CLAUDECODE"))
GIT_SECONDS = 5
REMOTES = (r"(?:https?|ssh|git)://(?:[^/@]*@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.+)",  # a URL, its user and password dropped
           r"(?:[^/@]+@)?(?P<host>[^/:]+):(?!/)(?P<path>.+)")  # git@host:owner/name


def who(environ: Mapping[str, str], agent: Optional[str] = None, session: Optional[str] = None) -> Dict[str, Optional[str]]:
    """{"agent", "session"} of the caller: the options, and the agent by its environment where no option names it."""
    found = next((name for name, variable in AGENTS if environ.get(variable)), None)
    return {"agent": agent or found, "session": session}


def git(cwd: str, *args: str) -> Optional[str]:
    """What git answers in `cwd`, else None: no checkout, no `origin`, a detached head."""
    done = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=GIT_SECONDS)
    return done.stdout.strip() or None if done.returncode == 0 else None


def repository(remote: str) -> Optional[Dict[str, Optional[str]]]:
    """The repository label of an `origin` address, linked where its host is a site's name; None for a local path."""
    for form in REMOTES:
        found = re.fullmatch(form, remote)
        if found:
            host, path = found["host"], found["path"].rstrip("/")
            path = path[:-len(".git")] if path.endswith(".git") else path
            return {"name": "repository", "text": path, "url": "https://%s/%s" % (host, path) if "." in host else None}
    return None


def labels(cwd: str, given: List[Dict[str, Optional[str]]]) -> List[Dict[str, Optional[str]]]:
    """The job's labels: the `given` ones as they are, then the repository and branch of `cwd` where they are not given."""
    named = {str(label["name"]).lower() for label in given}
    found = list(given)
    if "repository" not in named:
        label = repository(git(cwd, "remote", "get-url", "origin") or "")
        if label:
            found.append(label)
    if "branch" not in named:
        branch = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch:
            found.append({"name": "branch", "text": branch, "url": None})
    return found
