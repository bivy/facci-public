#!/usr/bin/env python3
"""The executor's row of a daily cleanup: its build folders and named caches unused for 7 days (docs/spec.md, Folders).

`clean_folders.py` lists them and deletes nothing; `--apply` deletes them. Nothing starts it: whoever keeps the Mac's cleanup adds
it there."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List

import folders
import job_executor
from job_env import FACCI_JOB_STORE


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="List, or with --apply delete, the executor's build folders and caches unused for 7 days.")
    parser.add_argument("--store", type=Path, default=Path(os.environ.get(FACCI_JOB_STORE) or job_executor.STORE_DIR))
    parser.add_argument("--apply", action="store_true", help="delete them")
    args = parser.parse_args(argv)
    if not (args.store / "jobs.sqlite").exists():
        print("no job store at %s; nothing is held" % args.store)
        return 0
    store = job_executor.Store(args.store, readonly=not args.apply)
    rows = folders.clean_unused(store) if args.apply else folders.unused(store)
    for row in rows:
        print("%s | %s | %s" % (job_executor.byte_text(row["bytes"]), row["title"], row["path"]))
    print("%s %d, %s" % ("deleted" if args.apply else "would delete", len(rows), job_executor.byte_text(sum(row["bytes"] for row in rows))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
