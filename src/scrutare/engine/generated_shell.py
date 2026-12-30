"""Compare generated Bash checks using captured Python syntax only."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from typing import Any

# Match the same generator, script accumulator and command in both revisions.
_Key = tuple[str, str, str]


def _literal(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip()
    return ""


def _command(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return ""


def _extensions(fn: ast.FunctionDef) -> Iterator[tuple[str, ast.List]]:
    # A nested generator can reuse the same local names for a different script.
    pending: list[ast.AST] = list(fn.body)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        pending.extend(ast.iter_child_nodes(stmt))
        if (isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name)
                and isinstance(stmt.op, ast.Add) and isinstance(stmt.value, ast.List)):
            yield stmt.target.id, stmt.value
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if (isinstance(call.func, ast.Attribute) and call.func.attr == "extend"
                    and isinstance(call.func.value, ast.Name) and len(call.args) == 1
                    and isinstance(call.args[0], ast.List)):
                yield call.func.value.id, call.args[0]


def _patterns(source: str) -> tuple[dict[_Key, int], dict[_Key, int]]:
    traps: dict[_Key, int] = {}
    conditions: dict[_Key, int] = {}
    if len(source) > 262_144 or "bash" not in source or "set +e" not in source:
        return traps, conditions
    try:
        module = ast.parse(source, feature_version=(3, 10))
    except (SyntaxError, ValueError, RecursionError):
        return traps, conditions
    for fn in module.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        scripts: set[str] = set()
        for stmt in fn.body:
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.List)):
                lines = [_literal(item) for item in stmt.value.elts]
                if (lines and lines[0] in ("#!/bin/bash", "#!/usr/bin/env bash")
                        and "set +e" in lines and "set -e" not in lines):
                    scripts.add(stmt.targets[0].id)
        for name, fragment in _extensions(fn):
            if name not in scripts:
                continue
            parts = fragment.elts
            if (len(parts) >= 5 and re.fullmatch(r"""trap\s+(['"])[a-zA-Z_]\w*=1\1\s+ERR""",
                                                 _literal(parts[0]))
                    and _literal(parts[1]) == "{" and _literal(parts[3]) == "}"
                    and _literal(parts[4]) == "trap - ERR"):
                value = parts[2]
                if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                    value = value.values[0]
                if cmd := _command(value):
                    traps[fn.name, name, cmd] = parts[0].lineno
            if (len(parts) >= 3 and _literal(parts[0]) == "if ("
                    and re.fullmatch(r"\)\s*(?:>\s*/dev/null\s*(?:2>&1)?)?;\s*then",
                                     _literal(parts[2]))):
                if cmd := _command(parts[1]):
                    conditions[fn.name, name, cmd] = parts[0].lineno
    return traps, conditions


def lost_status(path: str, base: str, head: str,
                changed: dict[int, str]) -> Iterator[dict[str, Any]]:
    """A former per-command error trap became one check of the final status."""
    if " ERR" not in base or "if (" not in head:
        return
    old_traps, old_conditions = _patterns(base)
    new_traps, new_conditions = _patterns(head)
    for key, line in sorted(new_conditions.items(), key=lambda pair: pair[1]):
        if (line in changed and key in old_traps and key not in old_conditions
                and key not in new_traps):
            yield {"rule": "lost-shell-status", "file": path, "line": line,
                   "problem": f"The generated Bash check for {key[2]} no longer records each "
                   f"failure with the ERR trap from base line {old_traps[key]}. With a command "
                   "like false; true the conditional subshell reports success.",
                   "reason": "Preserve earlier failures when running compound commands. "
                   "Test a failed command followed by a successful one."}
