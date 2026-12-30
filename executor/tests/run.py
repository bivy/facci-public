#!/usr/bin/env python3
"""Run the executor's tests: `python3 executor/tests/run.py [test_module ...]`; all of them with no name. Python 3.14 or later.

Each test class runs in a process of its own, several at once (FACCI_JOBS, else 4), with a scratch home and store, so no test
reads or writes the executor installed on this Mac. A class that fails prints its output. Exit 1 when one failed."""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Tuple

HERE = Path(__file__).resolve().parent
KEPT = ("PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "DEVELOPER_DIR", "SDKROOT")


def classes(module: str) -> List[Tuple[int, str]]:
    """(how many tests it defines, `module.Class`) of each test class in the file."""
    found = [(sum(isinstance(part, ast.FunctionDef) and part.name.startswith("test") for part in node.body), "%s.%s" % (module, node.name))
             for node in ast.parse((HERE / (module + ".py")).read_text()).body if isinstance(node, ast.ClassDef)]
    return [(count, name) for count, name in found if count]


def run_class(name: str) -> Tuple[str, int, int, float, str]:
    """(name, exit code, tests run, seconds, output) of one class's run."""
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="executor-tests-") as folder:
        home, tmp = Path(folder) / "home", Path(folder) / "tmp"
        home.mkdir()
        tmp.mkdir()
        env = {key: os.environ[key] for key in KEPT if key in os.environ}
        env.update(HOME=str(home), TMPDIR=str(tmp), FACCI_JOB_STORE=str(Path(folder) / "store"), FACCI_HELPER_RUN="1",
                   GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(HERE))
        done = subprocess.run([sys.executable, "-m", "unittest", name], cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    ran = re.findall(r"^Ran (\d+) test", done.stdout, re.M)
    return name, done.returncode, int(ran[-1]) if ran else 0, time.monotonic() - began, done.stdout


def main(argv: List[str]) -> int:
    if sys.version_info < (3, 14):  # `compression.zstd`, which some tests need
        print("run.py: the tests need Python 3.14 or later; this is %d.%d" % sys.version_info[:2], file=sys.stderr)
        return 2
    modules = [Path(name).stem for name in argv] or sorted(path.stem for path in HERE.glob("test_*.py"))
    names = [name for _, name in sorted((one for module in modules for one in classes(module)), reverse=True)]  # the largest first
    began, failed, tests = time.monotonic(), [], 0
    with ThreadPoolExecutor(max_workers=int(os.environ.get("FACCI_JOBS") or 4)) as pool:
        for name, code, ran, seconds, output in pool.map(run_class, names):
            tests += ran
            print("%s %s: %d tests, %.0f s" % ("FAIL" if code else "ok  ", name, ran, seconds), flush=True)
            if code:
                failed.append(name)
                print(output, flush=True)
    print("%d tests in %d classes, %d failed%s, %.0f s" % (tests, len(names), len(failed), ": " + ", ".join(failed) if failed else "",
                                                            time.monotonic() - began))
    return 1 if failed or not tests else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
