"""Diff consecutive IR snapshots and fit the result into a size budget."""

from __future__ import annotations

import difflib
import json
from collections import Counter
from dataclasses import dataclass

from ..models import PassChange
from .dumps import Dump

CHARS_PER_TOKEN = 4


@dataclass
class FittedChanges:
    changes: list[PassChange]
    omitted_hunks: int
    omitted_changes: int
    omitted_by_pass: dict[str, int]


def _hunk(before: str, after: str, context: int) -> tuple[str, int, int]:
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=context))[2:]
    added = sum(1 for line in lines if line.startswith("+"))
    removed = sum(1 for line in lines if line.startswith("-"))
    return "\n".join(lines), added, removed


def pass_changes(start: str, dumps: list[Dump], *, context: int, budget: int,
                 latest_first: bool = False) -> FittedChanges:
    """List the passes that changed the IR, in the order they ran, within `budget` characters of JSON.

    A hunk that does not fit is left out and its entry kept. Once entries no longer fit either, the remaining
    changed passes are only counted by pass name. With `latest_first`, the last passes get the budget first.
    """
    changed: list[tuple[int, Dump, str]] = []
    previous = start
    for idx, dump in enumerate(dumps):
        if dump.text is not None:
            if dump.text != previous:
                changed.append((idx, dump, previous))
            previous = dump.text
    reserve = min(budget // 8, 800)
    room = budget - reserve
    listed: list[PassChange] = []
    hunkless = 0
    unlisted: Counter[str] = Counter()
    for idx, dump, before in reversed(changed) if latest_first else changed:
        name = dump.pass_name or "?"
        if unlisted:
            unlisted[name] += 1
            continue
        assert dump.text is not None
        hunk, added, removed = _hunk(before, dump.text, context)
        if not added and not removed:
            continue
        change = PassChange(idx=idx, pass_name=name, scope=dump.scope, added=added, removed=removed, hunk=hunk)
        cost = len(change.model_dump_json()) + 1
        if cost > room:
            change.hunk = None
            cost = len(change.model_dump_json()) + 1
            if cost > room:
                unlisted[name] += 1
                continue
            hunkless += 1
        room -= cost
        listed.append(change)
    room += reserve
    by_pass = {}
    for name, count in unlisted.most_common():
        cost = len(json.dumps(name)) + len(str(count)) + 2
        if cost > room:
            break
        by_pass[name] = count
        room -= cost
    omitted = sum(unlisted.values())
    return FittedChanges(sorted(listed, key=lambda c: c.idx), hunkless + omitted, omitted, by_pass)
