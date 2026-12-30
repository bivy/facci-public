"""The site file's settings, and the one module loader. Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import importlib.util
import json
import os
import pwd
import sys
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
HOST_STALE_SECONDS = 180  # a load sample older than this is no reading


def read_json_object(path: str | Path) -> Any:  # a dict, or None
    """The JSON object in the file, or None when the file is unreadable, not JSON or not an object."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


SITE_FILE = HERE / "site.json"  # this installation's own values, which the installer writes; absent in a fresh one


def home_site_file() -> Optional[Path]:
    """~/.config/facci/site.json, the Mac's own values, read before the one beside the code (docs/spec.md, Site file).
    None in a test (FACCI_HELPER_RUN) whose HOME is the account's own: a test reads one only in a home it made."""
    home = Path.home()
    if os.environ.get("FACCI_HELPER_RUN") and home == Path(pwd.getpwuid(os.getuid()).pw_dir):
        return None
    return home / ".config" / "facci" / "site.json"


def site_setting(key: str, default: Any) -> Any:
    """The `key` of the home site file, else of site.json beside this module, else `default`. A value that is not the type of
    `default` counts as missing. With no file each reader's default is the whole behaviour."""
    for path in (home_site_file(), SITE_FILE):
        value = (read_json_object(path) or {}).get(key) if path else None
        if isinstance(value, type(default)):
            return value
    return default


def load_module(name: str, folder: Optional[Path] = None, reuse: bool = True) -> Any:
    """The one loader: `name`.py from `folder`, loaded once.

    None means this file's folder, else the one above it. A module already in `sys.modules` (one a test or another module
    registered) is reused unless `reuse` is False, which runs the file again and registers it only when the name is free;
    one that fails to load is unregistered."""
    if reuse and name in sys.modules:
        return sys.modules[name]
    places = (HERE, HERE.parent) if folder is None else (folder,)
    found = next((place for place in places if (place / (name + ".py")).is_file()), None)
    if found is None:
        raise ImportError("no %s.py in %s" % (name, ", ".join(str(place) for place in places)))
    folder = found
    spec = importlib.util.spec_from_file_location(name, folder / (name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if sys.modules.get(name) is module:
            sys.modules.pop(name, None)
        raise
    return module

