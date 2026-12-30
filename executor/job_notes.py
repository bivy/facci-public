"""A caller's note of why its job runs, which the store keeps and shows and no rule reads. Stdlib only, Python 3.9
import-safe."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple, TypedDict, overload

DECISION_KEY = "decision"  # in a submit's meta: the note the submit writes; on a job: its newest note's short form
FACT_CHARS = 300  # a fact's text is cut to this


class Decision(TypedDict, total=False):
    """One note: the caller's `reason` code, the deciding `rule` (`<path>::<function>`), the `entry` of the caller's own
    register it rests on ("" for none), what it `matched` (a result id, or `job <id>`) and the `facts` it read."""
    reason: str
    rule: str
    entry: str
    matched: Optional[str]
    facts: Dict[str, Any]


class CodedReason(str):
    """A reader's reason text that keeps its reason code (`code`), so the note its caller writes names the reader's
    reason. It is a plain str for every other use: text built from it, such as `"x: %s" % reason`, is plain again."""
    code: str

    def __new__(cls, code: str, text: str) -> "CodedReason":
        made = super().__new__(cls, text)
        made.code = code
        return made

    def __getnewargs__(self) -> Tuple[str, str]:  # type: ignore[override]  # __new__ takes the code before the text
        """The arguments that make it again, so copy, deepcopy and pickle keep its code."""
        return (self.code, str(self))


@overload
def coded(code: str, text: str) -> str: ...


@overload
def coded(code: str, text: None) -> None: ...


@overload
def coded(code: str, text: Optional[str]) -> Optional[str]: ...


def coded(code: str, text: Optional[str]) -> Optional[str]:
    """`text` with reason code `code`, or None for None; a text already coded keeps its own, nearer code."""
    if text is None or isinstance(text, CodedReason):
        return text
    return CodedReason(code, text)


def reason_code(text: Optional[str], default: str) -> str:
    """The reason code `text` carries (CodedReason), else `default`."""
    return text.code if isinstance(text, CodedReason) else default


def _fact(value: Any) -> Any:
    """A fact as the record keeps it: JSON's scalars as they are, any other value as text, a text cut to FACT_CHARS."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:FACT_CHARS]


def decision(reason: str, rule: str, *, entry: str = "", matched: Optional[str] = None,
             facts: Optional[Dict[str, Any]] = None) -> Decision:
    """The Decision of reason code `reason` by `rule`. Raises ValueError for a rule not written `<path>::<function>`."""
    if "::" not in rule:
        raise ValueError("a deciding rule is written <path>::<function>, not %r" % rule)
    return Decision(reason=reason, rule=rule, entry=entry, matched=None if matched is None else str(matched),
                    facts={str(key): _fact(value) for key, value in sorted((facts or {}).items())})


def step_decision(rule: str, step: str, **facts: Any) -> Decision:
    """The note of a job its submitter runs as a step, with nothing to decide: code `step`, and what it is as the fact `step`."""
    return decision("step", rule, facts=dict(facts, step=step))
