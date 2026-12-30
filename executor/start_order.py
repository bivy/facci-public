"""The order in which queued jobs start: the place, the raised mark, the age (docs/spec.md, Admission).
Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations


def place(job: dict) -> int:
    """The job's place in the start order: 0 the disk hold's `cleanup` job, 1 a `landing` class job, 3 a session's run
    (`meta.kind` interactive, not `unattended` or `service`), 2 every other job."""
    found = job.get("meta")
    meta: dict = found if isinstance(found, dict) else {}
    if job.get("disk_first"):
        return 0
    if job.get("priority") == "landing":
        return 1
    return 3 if meta.get("kind") == "interactive" and meta.get("service") is not True and not meta.get("unattended") else 2


def order_key(job: dict) -> tuple:
    """Start order: the place, a raised job first, then the oldest first, then the lower id. A session's run and a `landing` job go
    by their id before their queueing, so a rerun keeps its place."""
    where = place(job)
    return (where, 0 if job.get("raised") else 1, job["id"] if where in (1, 3) else 0, job["queued_at"], job["id"])


def past_latest_start(job, now):
    """Whether a scheduled job is past its `latest_start`."""
    return job.get("latest_start") is not None and now >= job["latest_start"]


def start_order(queued):
    """`queued` in the order `plan` takes it, order_key's. The CLI list and the page's queue use it, so they show the
    order jobs start in."""
    return sorted(queued, key=order_key)


def list_order(jobs):
    """`jobs` as `list` prints them: the running ones, then the queued ones in start order, then the rest."""
    place = {j["id"]: (i,) for i, j in enumerate(start_order([j for j in jobs if j["state"] == "queued"]))}
    return sorted(jobs, key=lambda j: (0 if j["state"] == "running" else 1 if j["state"] == "queued" else 2,
                                       place[j["id"]] if j["state"] == "queued" else (0, j["started_at"] or 0, j["id"])))
