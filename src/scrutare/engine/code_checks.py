"""Narrow, reproducible checks on selected additions and pinned head source.

These deliberately recognize a small set of straight-line idioms. No checkout,
network, subprocess, evaluation of source or model output enters a check.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

from scrutare.findings.anchors import diff_line_text

Additions = dict[str, dict[int, str]]
_JS = (".js", ".mjs")
_IMPORT = re.compile(
    r"""^import\s*\{([^{}]+)\}\s*from\s*["']\./([a-zA-Z0-9_-][\w.-]*\.m?js)["'];?\s*$""")
_ESCAPERS = ("esc", "escapeHTML", "escapeHtml")
_MAX_IMPORTS = 8


def _workflow(path: str) -> bool:
    return path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))


def review_focus(paths: tuple[str, ...], *, comparison: str = "") -> str:
    """Choose questions by file type, independently of any check results."""
    questions = []
    if comparison:
        questions.append(
            "Pick a changed operation and a caller. Try a concrete call at a boundary or "
            "let one operation fail while the others succeed. " + comparison +
            " Trace the result back to the caller. Which return value, exception or required "
            "side effect changes first? Check whether the change is intentional. For new "
            "code or missing context use a captured caller or contract to establish the "
            "expected result. Never assume omitted behavior.")
    if any(_workflow(p) or p.endswith((".sh", ".bash")) for p in paths):
        questions.append(
            "Follow a failing command through the entire affected step, including unchanged "
            "lines after the hunk. Which exit status reaches CI? Check shell options, guards, "
            "redirections and how empty output is handled before the final success path.")
    if any(p.endswith(_JS) for p in paths):
        questions.append(
            "Trace a string containing an ampersand through a changed rendering path. Read "
            "the actual imported helper and count escaping or decoding at each boundary. "
            "What does the user see? Cite both caller and helper for a cross-file defect.")
    if not questions:
        questions.append(
            "Follow a missing value or failed operation through a changed branch to a caller. "
            "Check whether a failure is lost, incorrect data persists, or success is reported.")
    anchor = (
        " Report only a demonstrated regression caused by this patch. For a removed "
        "guard or mapping, trace an input it used to handle through the new fallback. "
        "Anchor on the removed line (LEFT, base) or the responsible addition (RIGHT, head)."
        if comparison else
        " Report only demonstrable behavior introduced by an added line. Anchor on that "
        "line, even if the consequence occurs later.")
    return (" Targeted review. Investigate only the following failure paths. "
            + " ".join(questions) + anchor +
            " Check for safeguards and tests. "
            "If the path is absent, safe, or cannot be verified, return no finding for it. "
            "Skip unrelated observations, documentation and style.")


def additions(diff: bytes, selected: set[str]) -> Additions:
    result: Additions = {}
    for anchor, text in diff_line_text(diff, additions_only=True).items():
        if anchor.file in selected:
            result.setdefault(anchor.file, {})[anchor.line] = text
    return result


def _imports(path: str, lines: list[str]) -> dict[str, str]:
    bindings = {}
    for line in lines:
        match = _IMPORT.fullmatch(line)
        if match:
            for name in match[1].split(","):
                name = name.strip()
                if name.isidentifier():
                    bindings[name] = str(PurePosixPath(path).with_name(match[2]))
    return bindings


def imported_paths(changes: Additions) -> tuple[str, ...]:
    """Only direct, named sibling imports added by this patch. Never follow a chain."""
    paths: dict[str, None] = {}
    for path in sorted(changes):
        if path.endswith(_JS):
            for line in changes[path].values():
                paths.update(dict.fromkeys(_imports(path, [line]).values()))
                if len(paths) == _MAX_IMPORTS:
                    return tuple(paths)
    return tuple(paths)


def _shell_blocks(path: str, lines: list[str]) -> Iterator[tuple[int, int]]:
    """Zero-based, half-open ranges of shell source, never crossing a workflow step."""
    if path.endswith((".sh", ".bash")):
        yield 0, len(lines)
    elif _workflow(path):
        for i, line in enumerate(lines):
            if not re.fullmatch(r" *(- +)?run: *\|[-+]? *(#.*)?", line):
                continue
            indent = line.index("run:")
            end = i + 1
            while end < len(lines):
                raw = lines[end]
                if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= indent:
                    break
                end += 1
            yield i + 1, end


def _redirected_verifier(command: str) -> str | None:
    """An independent check script redirecting stdout to a file named by a variable."""
    if any(c in command for c in ("&", "|", ";", "<", "\x60", "$(")):
        return None
    try:
        args = shlex.split(command, comments=True)
    except ValueError:
        return None
    if args and args[0] in ("bash", "sh"):
        args = args[1:]
    if (len(args) < 3 or args[-2] != ">" or not re.fullmatch(r"\$\w+", args[-1])
            or not re.fullmatch(r"[\w./-]+\.sh", args[0])):
        return None
    name = PurePosixPath(args[0]).stem
    return args[-1] if re.search(r"(^|[-_])(check|verify|assert|validate)([-_]|$)", name) else None


def _ignored_status(path: str, lines: list[str],
                    changed: dict[int, str]) -> Iterator[dict[str, Any]]:
    for start, end in _shell_blocks(path, lines):
        disabled = 0
        for i in range(start, end):
            line = lines[i].strip()
            if line.startswith("#") or not line:
                continue
            if line.split("#")[0].strip() == "set +e":
                disabled = i + 1
                continue
            if re.match(r"set\s+(-\w*e|-o\s+errexit)", line) or "<<" in line:
                disabled = 0
            if (not disabled or i + 1 - disabled > 200
                    or disabled not in changed and i + 1 not in changed):
                continue
            output = _redirected_verifier(line)
            if not output:
                continue
            reading = False
            for following in lines[i + 1:min(end, i + 101)]:
                command = following.strip()
                if not command or command.startswith("#") or command == "fi":
                    continue
                # No command in the body runs when the verifier wrote zero rows.
                if re.match(r"while\s+(?:IFS=\s+)?read\s", command):
                    reading = True
                if reading and not command.startswith("done"):
                    continue
                reading = False
                if ("$?" in command or "PIPESTATUS" in command
                        or command.startswith(("exit", "return"))
                        or "-s " in command and output in command):
                    break
                if command.endswith((f'< "{output}"', f"< {output}", f'cat "{output}"')):
                    yield {"rule": "ignored-status", "file": path,
                           "line": disabled if disabled in changed else i + 1,
                           "problem": f"With errexit disabled the verifier on line {i + 1} can "
                           "fail without stopping the step. Its redirected output can be empty, "
                           "so the subsequent reader can see no failures and report success.",
                           "reason": "Check the command's exit status before consuming the file, "
                           "or disable errexit only around the expected failure."}
                    disabled = 0
                    break


def _escaping_helpers(path: str, source: str) -> dict[str, tuple[str, str, int]]:
    """Exported functions interpolating their first parameter through an HTML escaper."""
    lines = source.split("\n")
    imports = _imports(path, lines)
    helpers = {}
    for i, line in enumerate(lines):
        fn = re.match(r"export function (\w+)\((\w+)\s*[,)]", line)
        if not fn:
            continue
        for j in range(i + 1, min(i + 21, len(lines))):
            body = lines[j].strip()
            if body.startswith("}"):
                break
            if not body.startswith("return `"):
                continue
            for esc in _ESCAPERS:
                if esc in imports and f"${{{esc}({fn[2]})}}" in body:
                    helpers[fn[1]] = (esc, imports[esc], j + 1)
            break
    return helpers


def _double_escape(path: str, lines: list[str], changed: dict[int, str],
                   sources: dict[str, str]) -> Iterator[dict[str, Any]]:
    """Join a simple caller to the captured definition, requiring the same import."""
    imports = _imports(path, lines)
    helpers = {p: _escaping_helpers(p, sources[p]) for p in set(imports.values()) if p in sources}
    for i, line in enumerate(lines):
        call = re.match(r"\s*return (\w+)\(([^,;]+?)(?:,|\);)", line)
        if not call or i + 1 not in changed and i not in changed:
            continue
        target = imports.get(call[1])
        if not target or call[1] not in helpers.get(target, {}):
            continue
        esc, origin, number = helpers[target][call[1]]
        if imports.get(esc) != origin:
            continue
        value, origin_line = call[2].strip(), i + 1
        # Adjacent, immutable binding only. No intervening reassignment or scope jump.
        if value.isidentifier() and i:
            binding = re.fullmatch(r"\s*const " + value + r"\s*=\s*(.+);", lines[i - 1])
            if not binding:
                continue
            value, origin_line = binding[1], i
        if i + 1 not in changed and origin_line not in changed:
            continue
        escape = esc + r"\(\w+(?:\.\w+)*\)"
        template = re.fullmatch(
            r"""(?:[\w.]+\s*\?\s*)?`([^`]*)`(?:\s*:\s*(?:\w+|"[^"]*"|'[^']*'))?""", value)
        if not (re.fullmatch(escape, value)
                or template and re.search(r"(?<!\\)\$\{" + escape + r"\}", template[1])):
            continue
        yield {"rule": "double-escape", "file": path, "line": i + 1 if i + 1 in changed else i,
               "problem": f"Text is escaped twice. The value on line {origin_line} is escaped "
               f"before the renderer at {target}:{number} escapes its first argument again. "
               "An ampersand can appear as literal entity text in the UI.",
               "reason": "Pass plain text and let the renderer escape it at the HTML boundary."}


def check_code(changes: Additions, sources: dict[str, str], *,
               bases: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Require an exact added line and captured head text, including supporting definitions."""
    results: list[dict[str, Any]] = []
    for path in sorted(changes.keys() & sources.keys()):
        lines = [s.removesuffix("\r") for s in sources[path].split("\n")]
        changed = {n: s for n, s in changes[path].items() if 0 < n <= len(lines)
                   and lines[n - 1] == s}
        if path.endswith(_JS):
            results.extend(_double_escape(path, lines, changed, sources))
        elif changed and path.endswith(".py") and bases and path in bases:
            from scrutare.engine.generated_shell import lost_status
            results.extend(lost_status(path, bases[path], sources[path], changed))
        else:
            results.extend(_ignored_status(path, lines, changed))
    return results
