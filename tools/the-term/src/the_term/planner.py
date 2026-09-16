"""Turn a multi-step request into an explicit task list.

Small models execute far more reliably when the plan is spelled out and each
step is tackled one at a time, rather than juggled in latent state. This module
produces that list; the agent executes it step-by-step.
"""

from __future__ import annotations

import json
import re

from .llm import OllamaError

# Sequencing cues that genuinely signal multiple ordered actions. Deliberately
# tight — a bare ';' or two 'and's in a question (e.g. "difference between merge
# and rebase and when to use each") must NOT trigger a spurious planning call.
_MULTISTEP = re.compile(
    r"\b(and then|then\b|after that|afterwards?|firstly|first,|next,|finally|"
    r"step \d|for each|one by one)\b",
    re.IGNORECASE,
)

_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 6,
        }
    },
    "required": ["steps"],
}

_SYSTEM = (
    "You are the planning stage of a terminal agent. Break the user's request "
    "into an ordered list of concrete, actionable steps that will be executed "
    "with shell commands / tools on macOS. Rules: each step is ONE short "
    "imperative sentence (e.g. 'List the docker containers'); 1–5 steps; if the "
    "request is a single action, return exactly one step; do not include "
    "explanations, just the steps. Respond as JSON: {\"steps\": [\"...\", ...]}."
)


def looks_multistep(text: str) -> bool:
    return bool(_MULTISTEP.search(text or ""))


def plan(user_text: str, llm, cfg) -> list[str]:
    """Return an ordered list of step descriptions (>=1). Empty on failure."""
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user_text},
    ]
    try:
        raw = llm.quick_chat(messages, format=_PLAN_SCHEMA)
    except OllamaError:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    steps = data.get("steps") if isinstance(data, dict) else None
    if not isinstance(steps, list):
        return []
    out = [str(s).strip() for s in steps if str(s).strip()]
    return out[:6]
