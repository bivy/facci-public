"""What a caller says about its job, the same options on `heavy_slots.py run` and `job_executor.py submit` (docs/spec.md, Job
record). Python 3.9 import-safe."""
from __future__ import annotations

import argparse
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import callers
from hooks import asked

HOURS = {"h": 1, "d": 24}
NOBODY: Dict[str, Optional[str]] = {"agent": None, "session": None}  # `added_by` when the caller is not known


def keep_time(text: str) -> Union[int, str]:
    """argparse type: `0`, `12h`, `3d` or `always`, as seconds or "always"."""
    found = re.fullmatch(r"(\d+)([hd])", text)
    if text == "always":
        return text
    if text != "0" and found is None:
        raise argparse.ArgumentTypeError("a time is 0, 12h, 3d or always, not %r" % text)
    return int(found.group(1)) * HOURS[found.group(2)] * 3600 if found else 0


def label_part(part: str) -> Callable[[str], Tuple[str, str, str]]:
    """argparse type of `--label` (`part` text) and `--link` (`part` url): (name, part, value)."""
    def parse(text: str) -> Tuple[str, str, str]:
        name, sep, value = text.partition("=")
        if not (name and sep and value):
            raise argparse.ArgumentTypeError("a label or link is NAME=VALUE, not %r" % text)
        return name, part, value
    return parse


def joined_labels(parts: List[Tuple[str, str, str]]) -> List[Dict[str, Optional[str]]]:
    """[{"name", "text", "url"}] in the order given: a link joins the label of its name, and alone its text is the URL."""
    found: Dict[str, Dict[str, Optional[str]]] = {}
    for name, part, value in parts:
        found.setdefault(name, {"name": name, "text": None, "url": None})[part] = value
    return [dict(label, text=label["text"] or label["url"]) for label in found.values()]


def add_caller_options(parser: argparse.ArgumentParser) -> None:
    """The caller's options. They are stored on the job and shown; none changes when it starts."""
    parser.add_argument("--type", dest="type_name", metavar="NAME",
                        help="what kind of work it is, such as android-build or python-tests (default: the command's tool)")
    parser.add_argument("--resource-key", metavar="KEY", help="splits a type whose runs need different room, such as full and 200")
    parser.add_argument("--agent", help="the agent that adds the job (default from its environment)")
    parser.add_argument("--session", help="the name of the agent's session (default from its environment)")
    parser.add_argument("--label", dest="labels", type=label_part("text"), action="append", default=[], metavar="NAME=TEXT",
                        help="what the job belongs to, such as ticket='Ticket 12' (repeatable)")
    parser.add_argument("--link", dest="labels", type=label_part("url"), action="append", default=[], metavar="NAME=URL",
                        help="the address of the label of that name (repeatable)")
    parser.add_argument("--output", metavar="PATH", help="where the job writes its result")
    parser.add_argument("--writes", action="append", default=[], metavar="PATH", help="another path it writes (repeatable)")
    parser.add_argument("--cache", dest="caches", action="append", default=[], metavar="NAME", help="a shared cache it uses (repeatable)")
    parser.add_argument("--declaration", metavar="NAME", help="the ready declaration of its folders (default: by its tool)")
    parser.add_argument("--keep-output", type=keep_time, metavar="TIME", help="how long its output stays: 0, 12h, 3d or always")
    parser.add_argument("--no-watch", dest="watch", action="store_false", help="run it without the write watcher")


def caller_fields(options: argparse.Namespace, environ: Mapping[str, str], cwd: str, say: Callable[[str], Any]) -> Dict[str, Any]:
    """`options` as Store.submit's keywords, but for the type."""
    given = joined_labels(options.labels)
    folders = {"output": options.output, "writes": options.writes, "caches": options.caches,
               "declaration": options.declaration, "keep_output": options.keep_output}
    return {"resource_key": options.resource_key, "watch": options.watch,
            "added_by": asked(say, dict(NOBODY, agent=options.agent, session=options.session), callers.who, environ, options.agent, options.session),
            "labels": asked(say, given, callers.labels, cwd, given),
            "folders": {name: value for name, value in folders.items() if value not in (None, [])}}
