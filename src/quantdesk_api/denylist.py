# Ported from trading-lab-research@96b66c09 dashboard/src/lib/validate.ts (DENY_PATHS, DENY_KEYS, findDenied); changes: Python; also looks inside a JSON-string field (`raw`).
"""Defence in depth: keys that must never reach storage, even if a schema allowed them (RESTRICTED data class).

No headline, review link, statement, setup name or catalyst text is stored. A key in DENY_KEYS is refused at any depth;
a path in DENY_PATHS (with `[]` for any array index) is refused where it appears. Errors name the path (key names cut
to 60 characters) and never a value.
"""

from __future__ import annotations

import json
from typing import Any, Final

DENY_PATHS: Final = frozenset(
    {
        "research.decisions[].title",
        "research.hypotheses[].name",
        "research.hypotheses[].statement",
        "spec.title",
        "spec.open",
    }
)
DENY_KEYS: Final = frozenset(
    {"headlines", "review_url", "subject", "statement", "setup", "catalyst_headline", "catalyst_category"}
)
MAX_HITS: Final = 10
JSON_STRING_FIELDS: Final = frozenset({"raw"})  # order events carry the broker's answer as a JSON string


def find_denied(data: object) -> list[str]:
    """JSON-pointer paths of every denylisted key in `data` (at most MAX_HITS)."""
    hits: list[str] = []

    def walk(node: Any, pattern: str, pointer: str) -> None:
        if len(hits) >= MAX_HITS:
            return
        if isinstance(node, list):
            for i, child in enumerate(node):
                walk(child, f"{pattern}[]", f"{pointer}/{i}")
            return
        if not isinstance(node, dict):
            return
        for key, child in node.items():
            child_pattern = f"{pattern}.{key}" if pattern else str(key)
            child_pointer = f"{pointer}/{str(key)[:60]}"
            if key in DENY_KEYS or child_pattern in DENY_PATHS:
                hits.append(child_pointer)
            if key in JSON_STRING_FIELDS and isinstance(child, str):
                try:
                    inner = json.loads(child)
                except ValueError:
                    inner = None
                if isinstance(inner, dict | list):
                    walk(inner, "", f"{child_pointer}~")
            walk(child, child_pattern, child_pointer)

    walk(data, "", "")
    return hits[:MAX_HITS]
