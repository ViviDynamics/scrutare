"""Bind a successful discovery read to the exact source bytes returned by nare."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReadSpan:
    path: str
    sha256: str
    size: int
    first: int
    last: int
    start: int
    end: int

    def covers(self, artifact: str, digest: str, source: str, line: int) -> bool:
        """Both the line range and byte interval must include the entire statement."""
        if (self.path != artifact or self.sha256 != digest
                or not self.first <= line <= self.last):
            return False
        content = source.encode("utf-8")
        if len(content) != self.size:
            return False
        rows = content.split(b"\n", line)
        if len(rows) < line:
            return False
        start = sum(len(row) + 1 for row in rows[:line - 1])
        return self.start <= start and start + len(rows[line - 1]) <= self.end


def verified_reads(records: list[dict[str, Any]], saved: dict[str, Any]) -> tuple[ReadSpan, ...]:
    """Use original read calls, saved ranges and terminal receipts together.

    Older captures can lack range evidence. This only disables local relocation.
    A request by itself cannot prove how much of a page actually reached the reviewer.
    """
    receipts = records[-1].get("reads")
    evidence = saved.get("evidence")
    if not isinstance(receipts, list) or not isinstance(evidence, list):
        return ()
    calls = {r["tool_use_id"]: r.get("detail") for r in records[:-1]
             if r.get("type") == "tool_use" and r.get("text") == "read"
             and isinstance(r.get("tool_use_id"), str)}
    files = {(r["path"], r["sha256"], r["size"]) for r in receipts
             if isinstance(r, dict) and isinstance(r.get("path"), str)
             and isinstance(r.get("sha256"), str) and type(r.get("size")) is int}
    spans = []
    for entry in evidence:
        if not isinstance(entry, dict) or entry.get("tool") != "read":
            continue
        key, path = entry.get("tool_use_id"), entry.get("path")
        call = calls.get(key) if isinstance(key, str) else None
        lines, span = entry.get("lines"), entry.get("bytes")
        digest, size = entry.get("sha256"), entry.get("size")
        if (not isinstance(call, dict) or not isinstance(path, str) or call.get("path") != path
                or not isinstance(lines, dict) or not isinstance(span, dict)
                or not isinstance(digest, str) or type(size) is not int
                or (path, digest, size) not in files):
            continue
        first, last = lines.get("first"), lines.get("last")
        start, end = span.get("start"), span.get("end")
        offset, limit = call.get("offset", 0), call.get("limit", size)
        if (type(first) is int and type(last) is int and type(start) is int and type(end) is int
                and type(offset) is int and type(limit) is int
                and 0 < offset + 1 == first <= last <= offset + limit
                and 0 <= start < end <= size):
            spans.append(ReadSpan(path, digest, size, first, last, start, end))
    return tuple(spans)
