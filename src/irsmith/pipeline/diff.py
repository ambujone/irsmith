"""Diff consecutive IR snapshots and fit the hunks into a token budget."""

from __future__ import annotations

import difflib

from ..models import PassChange
from .dumps import Dump

CHARS_PER_TOKEN = 4


def _hunk(before: str, after: str, context: int) -> tuple[str, int, int]:
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=context))[2:]
    added = sum(1 for line in lines if line.startswith("+"))
    removed = sum(1 for line in lines if line.startswith("-"))
    return "\n".join(lines), added, removed


def pass_changes(start: str, dumps: list[Dump], *, context: int, max_tokens: int) -> tuple[list[PassChange], int, bool]:
    """Return the changed passes in order, how many hunks were left out, and whether any were."""
    budget = max_tokens * CHARS_PER_TOKEN
    changes: list[PassChange] = []
    omitted = 0
    previous = start
    for idx, dump in enumerate(dumps):
        if dump.text is None:
            continue
        hunk, added, removed = _hunk(previous, dump.text, context)
        previous = dump.text
        if not added and not removed:
            continue
        shown = len(hunk) <= budget
        if shown:
            budget -= len(hunk)
        else:
            omitted += 1
        changes.append(PassChange(idx=idx, pass_name=dump.pass_name or "?", scope=dump.scope, added=added,
                                  removed=removed, hunk=hunk if shown else None))
    return changes, omitted, omitted > 0
