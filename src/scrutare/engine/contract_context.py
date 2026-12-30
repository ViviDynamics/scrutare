"""Optional test and API evidence from bounded, nonrecursive Git tree listings."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from itertools import islice
from typing import Any

_MAX_DIRS = 24
_TEST = re.compile(r"(?:test[_-](?:\d+[_-])?(.+)|(.+)[._-](?:test|spec))\.[a-z0-9]+$")
_CONTRACT = re.compile(r"(?:api|contracts?|spec)\.md|(?:openapi|swagger)\.(?:json|ya?ml)")
_IDENTIFIER = re.compile(r"\b[A-Za-z_]\w{3,80}\b")
_IGNORED = frozenset("""
    import from export type const function true false return raise none self exception
    async await with else class this then catch throw string number bool null undefined
    value error result data test name message default public private
""".split())


def _parts(name: str) -> list[str]:
    return re.split(r"[._-]", name.casefold())


def discover(paths: Iterable[str], known: set[str],
             listing: Callable[[str], Iterable[str]]) -> list[dict[str, Any]]:
    """Look locally first. Directory names in a listing end with a slash."""
    dirs: dict[str, set[str]] = {}
    docs: set[str] = set()
    packages: set[str] = set()
    stems_for_siblings: set[str] = set()
    for path in sorted(paths):
        parent, _, name = path.rpartition("/")
        if _TEST.fullmatch(name.lower()) or "." not in name:
            continue
        parts = parent.split("/") if parent else []
        root = "/".join(parts[:parts.index("src")]) if "src" in parts else ""
        stem = name.rsplit(".", 1)[0].casefold()
        if root.startswith("packages/") and root.count("/") == 1:
            packages.add(root)
            if len(stem) >= 4 and stem not in ("index", "main", "__init__"):
                stems_for_siblings.add(stem)
        for sub in ("tests", "test", "tests/unit", "test/unit", "__tests__"):
            folder = f"{root}/{sub}" if root else sub
            dirs.setdefault(folder, set()).add(stem)
        dirs.setdefault(parent, set()).add(stem)
        for base in (root, ""):
            for sub in ("", "docs", "api"):
                folder = "/".join(item for item in (base, sub) if item)
                dirs.setdefault(folder, set())
                docs.add(folder)
        if len(dirs) >= _MAX_DIRS:
            break

    tests: list[tuple[int, str]] = []
    contracts: list[str] = []
    for folder, stems in list(dirs.items())[:_MAX_DIRS]:
        tokens = {t for stem in stems for t in _parts(stem) if len(t) >= 5}
        for name in listing(folder):
            if not name or any(c in name for c in ("/", "\\", "\0", "\n", "\r")):
                continue
            path = f"{folder}/{name}" if folder else name
            if path in known:
                continue
            if folder in docs and _CONTRACT.fullmatch(name.casefold()):
                contracts.append(path)
            match = _TEST.fullmatch(name.casefold())
            if match and stems:
                target = match[1] or match[2]
                if target in stems:
                    tests.append((0, path))
                elif tokens.intersection(_parts(target)):
                    tests.append((1, path))
    ranked = [("related_test", path) for _, path in sorted(set(tests))[:6]]
    remaining = _MAX_DIRS - len(dirs)
    if stems_for_siblings and remaining >= 2 and len(ranked) < 6:
        siblings = sorted({f"packages/{name[:-1]}" for name in listing("packages")
                           if re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/", name)} - packages)
        folders = (f"{root}/{sub}" for sub in ("test", "tests", "__tests__")
                   for root in siblings)
        extra: set[str] = set()
        for folder in islice(folders, remaining - 1):
            for name in listing(folder):
                match = _TEST.fullmatch(name.casefold())
                if not match or any(c in name for c in ("/", "\\", "\0", "\n", "\r")):
                    continue
                target = match[1] or match[2]
                path = f"{folder}/{name}"
                if path not in known and any(target == s or target.startswith(
                        (s + "-", s + "_", s + ".")) for s in stems_for_siblings):
                    extra.add(path)
        ranked.extend(("sibling_test", path) for path in sorted(extra)[:6 - len(ranked)])
    ranked.extend(("api_contract", path) for path in sorted(set(contracts))[:2])
    return [{"path": path, "side": "head", "changed_path": None, "reason": reason,
             "eligible": False, "absent": False} for reason, path in ranked]


def identifiers(patch: bytes) -> set[str]:
    """Prefer symbols on edited lines. No source text is copied into the index."""
    return {word for line in patch.decode("utf-8", errors="replace").splitlines()
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
            for word in _IDENTIFIER.findall(line) if word.casefold() not in _IGNORED}


def _phrases(line: str) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z]+", line[:4096].casefold())
    return set(zip(words, words[1:], words[2:], words[3:]))


def removed_phrases(patch: bytes) -> set[tuple[str, ...]]:
    """A consumer test can still assert part of a diagnostic removed by this patch."""
    phrases: set[tuple[str, ...]] = set()
    for line in patch.decode("utf-8", errors="replace").splitlines():
        if (line.startswith("-") and not line.startswith("---")
                and any(q in line for q in ("'", '"', "`"))):
            phrases.update(_phrases(line))
            if len(phrases) >= 1024:
                break
    return phrases


def matching_lines(content: bytes, symbols: set[str],
                   phrases: set[tuple[str, ...]] | None = None) -> list[int]:
    """Return a small, spread-out set of navigation hints, never evidence of a read."""
    scores = []
    for number, line in enumerate(content.decode("utf-8").split("\n"), 1):
        common = symbols.intersection(_IDENTIFIER.findall(line))
        phrase = bool(phrases and not phrases.isdisjoint(_phrases(line)))
        if common or phrase:
            score = sum(1 + int("_" in word or not word.islower()) for word in common)
            scores.append((not phrase, -score, number))
    lines: list[int] = []
    for _, _, number in sorted(scores):
        if all(abs(number - other) >= 5 for other in lines):
            lines.append(number)
            if len(lines) == 6:
                break
    return sorted(lines)
