"""The one way the executor calls a part that may fail without harm to the job (docs/spec.md, Calls between the parts).
Python 3.9 import-safe."""
from __future__ import annotations

from typing import Any, Callable


def asked(say: Callable[[str], Any], nothing: Any, call: Callable[..., Any], *args: Any) -> Any:
    """What `call` answers, or `nothing` with one line through `say` when it raises: a call never changes a job's result."""
    try:
        return call(*args)
    except Exception as exc:  # noqa: BLE001 - whatever that part raises
        say("warning: %s.%s failed (%s: %s); the job goes on without it" % (
            getattr(call, "__module__", "?"), getattr(call, "__name__", call), type(exc).__name__, exc))
        return nothing
