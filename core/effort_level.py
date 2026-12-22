"""Per-request answer effort level for the agentic chat endpoints (DEE-61).

`effort_level` is a request option, `high` (default) or `quick`:

- `high`  = today's behaviour, unchanged.
- `quick` = a faster, cheaper, straight-to-the-point answer for NON-FIQH
  questions: one retrieval round, fewer documents, lower planner/generator
  model effort (never below `medium`) and a short final answer.

Fiqh (FAIR-RAG) turns are exempt: once a turn is classified as fiqh it always
runs at `high`. Non-fiqh code reads the level ONLY through
`effective_effort_level`, the single choke point for that exemption.

Not to be confused with the Anthropic *model* effort (`output_config.effort`,
low/medium/high), which core.config / core.chat_models set per model.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

EFFORT_HIGH = "high"
EFFORT_QUICK = "quick"
DEFAULT_EFFORT_LEVEL = EFFORT_HIGH
ALLOWED_EFFORT_LEVELS = (EFFORT_HIGH, EFFORT_QUICK)

# UI labels ("High effort", "Quick response", "quick_response", ...) map to
# the canonical values after trimming, lower-casing and collapsing separators.
_ALIASES = {
    "high": EFFORT_HIGH,
    "high effort": EFFORT_HIGH,
    "quick": EFFORT_QUICK,
    "quick response": EFFORT_QUICK,
}

_SEPARATORS = re.compile(r"[\s_\-]+")

# Must match the categories that route to the FAIR-RAG subgraph
# (agents/core/chat_agent.py, core/pipeline_langgraph.py).
_FIQH_CATEGORIES = frozenset({"VALID_OBVIOUS", "VALID_SMALL", "VALID_LARGE", "VALID_REASONER"})


def _invalid(value: Any) -> ValueError:
    return ValueError(
        f"Invalid effort_level {value!r}: must be one of {', '.join(ALLOWED_EFFORT_LEVELS)}."
    )


def normalize_effort_level(value: Any) -> str:
    """Return the canonical effort level for a client-supplied value.

    None -> the default (`high`). Strings are trimmed, lower-cased and their
    separators (`-`, `_`, whitespace) collapsed before matching. Anything else
    (blank strings, unknown labels, bools, ints, ...) raises ValueError.
    """
    if value is None:
        return DEFAULT_EFFORT_LEVEL
    if not isinstance(value, str):
        raise _invalid(value)
    key = _SEPARATORS.sub(" ", value.strip().lower()).strip()
    level = _ALIASES.get(key)
    if level is None:
        raise _invalid(value)
    return level


def is_fiqh_state(state: Optional[Mapping[str, Any]]) -> bool:
    if not state:
        return False
    return bool(state.get("is_fiqh")) or state.get("fiqh_category") in _FIQH_CATEGORIES


def effective_effort_level(state: Optional[Mapping[str, Any]], requested: Any) -> str:
    """The level non-fiqh code should act on: always `high` for a fiqh turn
    (FAIR-RAG is exempt), otherwise the normalised requested level."""
    if is_fiqh_state(state):
        return EFFORT_HIGH
    return normalize_effort_level(requested)
