"""Load the executor's modules into a process that has modules of the same names of its own (docs/install.md, Callers).
Stdlib only, Python 3.9 import-safe."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict

HERE = Path(__file__).resolve().parent
_loaded: Dict[str, ModuleType] = {}


def load(name: str) -> ModuleType:
    """The module `name` of this folder, with every module it imports taken from this folder too. The caller's `sys.path` and
    its own modules of those names are as before afterwards; a second call answers the same module."""
    if name not in _loaded:
        own = {path.stem for path in HERE.glob("*.py")}
        kept, before = {one: sys.modules.pop(one) for one in own & set(sys.modules)}, list(sys.path)
        sys.modules.update(_loaded)
        sys.path.insert(0, str(HERE))
        try:
            importlib.import_module(name)
            _loaded.update({one: sys.modules[one] for one in own & set(sys.modules)})
        finally:
            sys.path[:] = before
            for one in own:
                sys.modules.pop(one, None)
            sys.modules.update(kept)
    return _loaded[name]
