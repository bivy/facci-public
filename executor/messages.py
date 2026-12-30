"""The text a session reads about its job (docs/spec.md, Messages). Python 3.9 import-safe.

Each answers the lines to print, and `[]` prints the copied line. `job` is the record as it is now."""
from __future__ import annotations

import json
import os
import time
from typing import Any, List

import folders
import learned_needs


def span(seconds: float) -> str:
    """`5 s`, `100 s`, `6 min`, `2 h 5 min`."""
    if seconds < 120:
        return "%d s" % round(seconds)
    minutes = round(seconds / 60)
    return "%d min" % minutes if minutes < 120 else "%d h %d min" % divmod(minutes, 60)


def size(count: float) -> str:
    return "%.1f GB" % (count / 1e9) if count >= 1e8 else "%d MB" % round(count / 1e6)


def nth(number: int) -> str:
    return "%d%s" % (number, "th" if 10 < number % 100 < 14 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th"))


def queued(store: Any, job: dict) -> List[str]:
    """The job is in the queue: its class, what it declares and how long its class usually takes."""
    kind = ", ".join(part for part in (job.get("type"), job.get("resource_key") and "key %s" % job["resource_key"]) if part)
    line = "job %d queued%s; %g cores, %g GB declared" % (job["id"], ": " + kind if kind else "", job["cores"], job["mem_gb"])
    usual = learned_needs.usual(store, job)
    return [line + ("; usually %s" % span(usual["seconds"]) if usual else "")]


def low_disk(store: Any) -> str:
    """What is free, what new jobs wait for, what the cleanup freed and what is held most."""
    import job_executor  # here, not above: job_executor loads this module's callers
    hold = json.loads((store.dir / job_executor.DISK_HOLD_FILE).read_text())
    text = "%.1f GB free, new jobs start at %d GB" % (hold["free_gb"], job_executor.DISK_RESUME_GB)
    if hold.get("cleanup_done"):
        text += "; the cleanup freed %.1f GB" % max(hold["free_gb"] - hold["cleanup_free_gb"], 0)
    largest = ", ".join(held_line(row) for row in folders.holds(store)[:2])
    return text + ("; largest held: " + largest if largest else "")


def held_line(row: dict) -> str:
    """One thing held, such as `build folder of shop-app 2.3 GB`."""
    name = {"cache": "cache %s" % os.path.basename(row["path"]), "build": "build folder of %s" % row["project"],
            "output": "output of job %s" % row["job"], "temporary": "temporary files of job %s" % row["job"]}
    return "%s %s" % (name.get(row["kind"], row["title"]), size(row["bytes"]))


def waiting(store: Any, job: dict, waited: float, again: str) -> List[str]:
    """It has waited `waited` seconds. `again` is the command that waits again when this call stops waiting, else empty."""
    import job_executor
    if again:
        return ["job %d still waits after %s and keeps its place; nothing failed (exit 75). With no waiter for %d min it is "
                "cancelled" % (job["id"], span(waited), job_executor.WAITER_STALE_SECONDS // 60),
                "wait again with: %s" % again]
    order = [one["id"] for one in job_executor.start_order(store.jobs(["queued"]))]
    place = ", %s in the queue" % nth(order.index(job["id"]) + 1) if job["id"] in order else ""
    reason = low_disk(store) if job.get("wait_kind") == job_executor.DISK_KIND else job.get("wait_reason") or "-"
    return ["job %d waits%s: %s" % (job["id"], place, reason)]


def started(store: Any, job: dict) -> List[str]:
    """Its command started."""
    if job.get("started_at") is None:
        return []
    return ["job %d started after %s" % (job["id"], span(job["started_at"] - job["queued_at"]))]


def why_cancelled(store: Any, job: dict) -> str:
    """Who cancelled it and why, from its events."""
    import job_executor
    said = [e["detail"] for e in store.events(job["id"]) if e["kind"] in ("cancelled", "cancel-requested") and e["detail"]]
    if not said:
        return ""
    if "no waiter attached" in said[-1]:
        return "no waiter for %d min" % (job_executor.WAITER_STALE_SECONDS // 60)
    text = said[-1][len("while queued"):].strip() if said[-1].startswith("while queued") else said[-1]
    return text


def outcome(store: Any, job: dict) -> str:
    began, ended = job.get("started_at"), job.get("finished_at")
    took = " in %s" % span(ended - began) if began is not None and ended is not None else ""
    if job["state"] == "succeeded":
        return "job %d passed%s; exit %d" % (job["id"], took, job["exit_code"])
    if job["state"] == "failed":
        return "job %d failed%s; exit %s; log: %s" % (job["id"], took, job["exit_code"], job["log"])
    why = why_cancelled(store, job)
    return "job %d was %s%s%s" % (job["id"], job["state"], "" if not why else " " if why.startswith("by ") else ": ", why)


def output_line(row: dict) -> str:
    size_text = ", %s" % size(row["bytes"]) if row["bytes"] is not None else ""
    until = ""
    if row["delete_at"] is not None:
        then = time.localtime(row["delete_at"])
        until = ", until %s %d %s" % (time.strftime("%b", then), then.tm_mday, time.strftime("%H:%M", then))
    return "output: %s%s%s" % (row["path"], size_text, until)


def ended(store: Any, job: dict) -> List[str]:
    """It ended, with its places and folders recorded."""
    lines = [outcome(store, job)]
    lines += [output_line(row) for row in store.folder_rows(job=job["id"], kind="output") if row["freed_at"] is None]
    places = store.places(job["id"])
    if places:
        lines.append("also wrote outside its folders: %s" % ", ".join(places))
    if job["state"] == "failed":
        lines += ["job %d failed under the write watcher (%s); this type now runs unwatched: run it again" % (job["id"], row["reason"])
                  for row in store.unwatched() if row["job"] == job["id"]]
    return lines
