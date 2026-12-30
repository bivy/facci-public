#!/usr/bin/env python3
"""The executor's installer (docs/install.md); `install.sh` runs it. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any, List, Optional

import service
import service_setup as setup
from service_setup import Plan, Refused

ADDED = "service_takeover"  # a module that may be beside this one: it replaces another executor, with two commands of its own
takeover: Any = importlib.import_module(ADDED) if importlib.util.find_spec(ADDED) else None


def planned(args: argparse.Namespace) -> Plan:
    """The installation as recorded, with the options given over it."""
    home = Path.home()
    record = setup.read_record(home) or {}
    if record and args.prefix and args.prefix != record["prefix"]:
        raise Refused("an executor is installed under %s; this Mac gets no second one as %s" % (record["prefix"], args.prefix))
    plan = Plan(home)
    icon = False if args.no_icon else record.get("icon", plan.icon)
    return plan._replace(prefix=record.get("prefix") or args.prefix or plan.prefix, python=args.python or record.get("python") or plan.python,
                         port=args.port or record.get("port") or plan.port, icon=icon)


def refuse_foreign(plan: Plan) -> None:
    """Refuse to replace services of the plan's names that another home's installation runs."""
    for label in plan.labels():
        path = service.file_of(label)
        if path and path.resolve() != (service.folder(plan.home) / (label + ".plist")).resolve():
            raise Refused("the service %s runs from %s, which is not this home's" % (label, path))


def install(plan: Plan, device_provider: Optional[str]) -> None:
    others = setup.other_executors(plan)
    if others:
        raise Refused("this Mac runs an executor already: %s. %s" % ("; ".join(others), "`install.sh take-over` puts this one in its place"
                                                                     if takeover else "Stop and remove that one first"))
    if device_provider:
        device_provider = str(Path(device_provider).expanduser().resolve(strict=True))
    setup.set_up(plan, device_provider)


def uninstall(plan: Plan) -> None:
    if takeover and (plan.runner / takeover.KEPT).exists():
        raise Refused("this executor took over from an older one, which `install.sh back` starts again")
    setup.refuse_live(plan.data, "the executor")
    setup.take_down(plan)
    setup.say("removed; these stay, delete them if you want: %s (jobs, logs and settings), %s (results)" % (plan.data, plan.folder / "out"))


def status(plan: Plan) -> None:
    record = setup.read_record(plan.home)
    setup.say("executor: %s" % ("%s, commit %s" % (plan.folder, record["commit"]) if record else "not installed"))
    files = [label for label in plan.labels() if (service.folder(plan.home) / (label + ".plist")).exists()]
    for label in files if record else []:
        setup.say("  %s: %s" % (label, "runs" if service.running(label) else "does not run"))
    for other in setup.other_executors(plan):
        setup.say("another executor: %s" % other)
    if takeover and (plan.runner / takeover.KEPT).exists():
        setup.say("the way back is open: `install.sh back` starts the older executor on %s" % (plan.runner / takeover.KEPT / "jobs"))


def parsed(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="install.sh", description="Install, update or remove the executor for this user.")
    parser.add_argument("command", nargs="?", default="install", choices=("install", "uninstall", "status") + (("take-over", "back") if takeover else ()),
                        help="install (also updates); uninstall; status" + ("; take-over from the older executor; back to it" if takeover else ""))
    parser.add_argument("--prefix", help="the launch agents' name (default %s)" % setup.PREFIX)
    parser.add_argument("--python", help="the Python 3.9 or later the services run (default: this one)")
    parser.add_argument("--port", type=int, help="the page's port (default %d)" % setup.PORT)
    parser.add_argument("--device-provider", help="the Python file that names this Mac's device kinds (docs/spec.md, Admission)")
    if takeover:
        parser.add_argument("--abandon-jobs", action="store_true",
                            help="with back: leave this executor's jobs that no process runs, and a store that cannot be read")
    parser.add_argument("--no-icon", action="store_true", help="no menu-bar icon")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parsed(argv)
    try:
        plan = planned(args)
        if args.command != "status":
            refuse_foreign(plan)
        if args.command == "install":
            install(plan, args.device_provider)
        elif args.command == "take-over":
            takeover.take_over(plan)
        elif args.command == "back":
            takeover.go_back(plan, args.abandon_jobs)
            setup.say("the older executor runs again; this one's jobs and results stay in %s" % plan.folder)
        elif args.command == "uninstall":
            uninstall(plan)
        if args.command in ("install", "take-over"):
            setup.say("the executor runs from %s; its page: http://127.0.0.1:%d" % (plan.folder, plan.port))
        if args.command == "status":
            status(plan)
        for stray in takeover.strays(plan) if takeover else ():
            setup.warn(stray)
    except (Refused, service.ServiceError, OSError) as exc:
        print("install.sh: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
