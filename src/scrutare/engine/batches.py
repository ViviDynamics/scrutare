"""Partition a filtered diff into ordered, whole-file tasks for one reviewer."""

from __future__ import annotations

import json

from scrutare.engine.paths import count_changed_lines
from scrutare.findings import DiffSection, parse_diff_sections

MAX_BATCHES = 4


def _partition(sections: tuple[DiffSection, ...], target: int) -> list[list[DiffSection]]:
    """Keep exact sections together and raise the target only to bound the task count."""
    sizes = [count_changed_lines(s.data) for s in sections]

    def groups(limit: int) -> list[list[DiffSection]]:
        result: list[list[DiffSection]] = [[]]
        used = 0
        for section, size in zip(sections, sizes):
            if used and size and used + size > limit:
                result.append([])
                used = 0
            result[-1].append(section)
            used += size
        return result

    low, high = target, sum(sizes)
    if len(groups(low)) > MAX_BATCHES:
        while low < high:
            middle = (low + high) // 2
            if len(groups(middle)) > MAX_BATCHES:
                low = middle + 1
            else:
                high = middle
    return groups(low)


def batch_files(diff: bytes, target: int, persona: str) -> dict[str, tuple[str, ...]]:
    """Bind coverage to the same filtered, ordered sections used for discovery."""
    batches = _partition(parse_diff_sections(diff), target)
    return {
        (f"{persona}-batch-{number}" if len(batches) > 1 else persona):
            tuple(section.file for section in batch)
        for number, batch in enumerate(batches, start=1)
    }


def batch_contents(sections: tuple[DiffSection, ...], target: int) -> dict[str, bytes]:
    batches = _partition(sections, target)
    if len(batches) == 1:
        return {}
    output = {}
    for number, batch in enumerate(batches, start=1):
        output[f"batch-{number}.patch"] = b"".join(section.data for section in batch)
        files = [section.file for section in batch]
        output[f"batch-{number}.json"] = (json.dumps(files) + "\n").encode()
    return output
