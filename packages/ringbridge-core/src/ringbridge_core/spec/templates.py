"""Message templates: text with `{variable}` placeholders, filled from a call (#22).

`{{` and `}}` are literal braces. Only plain names are placeholders: no attribute access,
indexing or format specs, so a template can't reach into anything but the values it is given.
A variable with no value for a call renders as an empty string.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_TOKEN = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")

# Variables every template may use, besides the agent's own post_call.extract fields.
TEMPLATE_VARIABLES = frozenset(
    {
        "caller_name",  # from the booking's attendee, else the CRM contact the agent looked up
        "caller_phone",
        "caller_email",
        "appointment",  # "Tue 5 Jan, 10:00 AM" in the business's time zone
        "appointment_date",  # "Tue 5 Jan"
        "appointment_time",  # "10:00 AM"
        "service",
        "direction",
    }
)


def placeholders(text: str) -> list[str]:
    """The placeholders in a template. Raises ValueError for a malformed one."""
    out: list[str] = []
    for m in _TOKEN.finditer(text):
        name = m.group(1)
        if name is None:
            continue
        if not _NAME.match(name):
            raise ValueError(f"{{{name}}} is not a variable (use {{name}}; {{{{ for a brace)")
        if name not in out:
            out.append(name)
    rest = _TOKEN.sub("", text)
    if "{" in rest or "}" in rest:
        raise ValueError("unmatched brace (write {{ or }} for a literal one)")
    return out


def render(text: str, variables: Mapping[str, Any]) -> str:
    def fill(m: re.Match[str]) -> str:
        token = m.group(0)
        if token in ("{{", "}}"):
            return token[0]
        value = variables.get(m.group(1))
        if value is None:
            return ""
        if isinstance(value, bool):
            return "yes" if value else "no"
        return str(value)

    return _TOKEN.sub(fill, text)
