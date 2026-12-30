"""One bounded, reference-only repair of an otherwise complete failure account."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from scrutare.config import VerdictSettings
from scrutare.findings.anchors import diff_line_text
from scrutare.findings.evidence import MAX_ANCHOR_LINES, citation_text, validate_evidence
from scrutare.findings.models import Anchor, Finding, FindingError, TracedEvidence
from scrutare.findings.protocol_correction import same_json
from scrutare.findings.read_evidence import ReadSpan
from scrutare.findings.verdict import specific_claim, statement_quote, supported, trace_claim


@dataclass(frozen=True)
class TraceDefect:
    finding: int
    step: int
    citations: int
    reason: str

    @property
    def id(self) -> str:
        return f"f{self.finding}s{self.step}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, **asdict(self)}


def trace_defects(findings: tuple[Finding, ...],
                  policy: VerdictSettings) -> tuple[TraceDefect, ...]:
    """Identify repairable references. Never invite a new claim or a new file."""
    defects = []
    for number, finding in enumerate(findings, 1):
        evidence = finding.evidence
        if (finding.category not in policy.blocking_categories
                or not isinstance(evidence, TracedEvidence)
                or not specific_claim(finding) or not trace_claim(evidence)
                or supported(finding, failure_path=True,
                             require_statement_quotes=policy.require_statement_quotes)):
            continue
        anchor = finding.anchor
        side = "head" if anchor.side == "RIGHT" else "base"
        refs = evidence.citations
        if not any(c.path == anchor.file and c.side == side for c in refs):
            continue
        seen = set()
        errors = []
        for index, step in enumerate(evidence.failure_path, 1):
            if not 1 <= step.citation <= len(refs):
                reason = "citation_index"
            elif policy.require_statement_quotes and not statement_quote(step.statement):
                reason = "structural_statement"
            elif step.matched_line is None or not re.search(r"\w", step.statement):
                reason = "unmatched_statement"
            else:
                ref = refs[step.citation - 1]
                key = ref.side, ref.path, step.matched_line
                if key not in seen:
                    seen.add(key)
                    continue
                reason = "repeated_location"
            errors.append(TraceDefect(number, index, len(refs), reason))
        if not errors:
            # All steps match distinct lines, but none is on the required anchor.
            errors = [TraceDefect(number, index, len(refs), "missing_anchor")
                      for index in range(1, len(evidence.failure_path) + 1)]
        defects.extend(errors)
    return tuple(defects)


def match_trace_lines(findings: tuple[Finding, ...], policy: VerdictSettings,
                      root: Path, *, match_deleted_lines: bool = False,
                      match_deleted_blocks: bool = False,
                      match_off_patch_lines: bool = False) -> tuple[Finding, ...]:
    """Repair only unique full lines in previously checked files, one whole claim at a time."""
    from scrutare.engine.repository_context import MANIFEST, regular
    from scrutare.engine.review_inputs import _read_json

    result = list(findings)
    diff = None
    starts: dict[Anchor, int] = {}
    repairable = {"unmatched_statement"}
    if policy.require_statement_quotes:
        repairable.add("missing_anchor")
    for i, finding in enumerate(findings):
        # A base-only account has no head citation for trace_defects to repair.
        deletion = None
        block = False
        if (match_deleted_lines and policy.require_statement_quotes
                and finding.anchor.side == "RIGHT"
                and finding.category in policy.blocking_categories):
            candidate = replace(finding, anchor=replace(finding.anchor, side="LEFT"))
            if supported(candidate, require_statement_quotes=True):
                deletion = candidate
            elif match_deleted_blocks and isinstance(finding.evidence, TracedEvidence):
                block = (len(finding.evidence.citations) == 1
                         and finding.evidence.citations[0].side == "base")
        defects = trace_defects((finding,), policy)
        can_repair = bool(defects) and all(d.reason in repairable for d in defects)
        can_place = (match_off_patch_lines and policy.require_statement_quotes
                     and finding.category in policy.blocking_categories
                     and (can_repair or supported(finding, require_statement_quotes=True)))
        if not can_repair and deletion is None and not can_place and not block:
            continue
        if diff is None:
            diff = diff_line_text(regular(root / "diff.patch"),
                                  deletion_starts=starts if match_deleted_blocks else None)
            manifest = _read_json(root / MANIFEST)
        if block:
            result[i] = _deleted_block(finding, policy, root, manifest, diff, starts)
            continue
        if finding.anchor not in diff:
            if deletion is not None and _unique_deletion(deletion, root, manifest, diff):
                result[i] = deletion
                continue
            if not can_place:
                continue
        elif not can_repair:
            continue
        repaired = _match_lines(finding, defects, root, manifest, diff,
                                policy.require_statement_quotes)
        if repaired is not None:
            result[i] = repaired
    return tuple(result)


def supported_reanchor_lines(findings: tuple[Finding, ...], policy: VerdictSettings,
                             root: Path) -> dict[Finding, tuple[int, ...]]:
    """Preview nearby changed lines without selecting a correction or altering the claim."""
    from scrutare.engine.repository_context import MANIFEST, regular
    from scrutare.engine.review_inputs import _read_json

    if not policy.require_statement_quotes:
        return {}
    changed = diff_line_text(regular(root / "diff.patch"), changes_only=True)
    manifest = _read_json(root / MANIFEST)
    candidates: dict[Finding, tuple[Anchor, ...]] = {}
    for finding in findings:
        evidence, anchor = finding.evidence, finding.anchor
        if (finding.category not in policy.blocking_categories
                or not isinstance(evidence, TracedEvidence)):
            continue
        side = "head" if anchor.side == "RIGHT" else "base"
        refs = {i: ref for i, ref in enumerate(evidence.citations, 1)
                if ref.validation == "valid" and ref.side == side and ref.path == anchor.file}
        quotes = {s.statement.strip() for s in evidence.failure_path if s.citation in refs}
        if not quotes:
            continue
        lines = citation_text(root, manifest, next(iter(refs.values()))).split("\n")
        counts = Counter(line.strip() for line in lines)
        nearby = []
        for n in range(max(1, anchor.line - MAX_ANCHOR_LINES + 1),
                       min(len(lines) + 1, anchor.line + MAX_ANCHOR_LINES)):
            text = lines[n - 1].strip()
            candidate = replace(anchor, line=n)
            if (text in quotes and counts[text] == 1 and candidate in changed
                    and changed[candidate].strip() == text):
                nearby.append(candidate)
        if nearby:
            candidates[finding] = tuple(nearby)

    # Bind the original quotes once per claim. The only remaining difference
    # between choices is which matched step must cover the proposed anchor.
    trials = tuple(replace(f, anchor=anchors[0]) for f, anchors in candidates.items())
    checked = match_trace_lines(trials, policy, root)
    result = {}
    for (original, anchors), trial in zip(candidates.items(), checked, strict=True):
        options = tuple(a.line for a in anchors
                        if supported(replace(trial, anchor=a), require_statement_quotes=True))
        if options:
            result[original] = options
    return result


def _deleted_block(finding: Finding, policy: VerdictSettings, root: Path,
                   manifest: dict[str, Any], diff: dict[Anchor, str],
                   starts: dict[Anchor, int]) -> Finding:
    """Keep the single quoted operation already in range as the only possible anchor."""
    evidence = finding.evidence
    assert isinstance(evidence, TracedEvidence)
    ref, = evidence.citations
    if (ref.validation != "valid" or ref.path != finding.anchor.file
            or ref.end_line - ref.start_line >= MAX_ANCHOR_LINES
            or not specific_claim(finding) or not trace_claim(evidence)
            or any(s.citation != 1 or not statement_quote(s.statement)
                   for s in evidence.failure_path)):
        return finding
    matched = [s.matched_line for s in evidence.failure_path if s.matched_line is not None]
    if len(matched) != 1:
        return finding
    anchor = Anchor(ref.path, matched[0], "LEFT")
    if anchor not in starts:
        return finding
    quotes = {s.statement.strip() for s in evidence.failure_path}
    if len(quotes) != len(evidence.failure_path):
        return finding
    counts = Counter(line.strip() for line in diff.values() if line.strip() in quotes)
    lines = citation_text(root, manifest, ref).split("\n")
    locations: dict[str, int] = {}
    for number, raw in enumerate(lines, 1):
        quote = raw.strip()
        if quote not in quotes:
            continue
        location = Anchor(ref.path, number, "LEFT")
        if (quote in locations or counts[quote] != 1 or starts.get(location) != starts[anchor]
                or diff[location].strip() != quote
                or max(ref.start_line - number, number - ref.end_line) >= MAX_ANCHOR_LINES):
            return finding
        locations[quote] = number
    if locations.keys() != quotes or max(locations.values()) - min(locations.values()) >= (
            2 * MAX_ANCHOR_LINES):
        return finding
    candidate = replace(finding, anchor=anchor)
    defects = trace_defects((candidate,), policy)
    if not defects or any(d.reason != "unmatched_statement" for d in defects):
        return finding
    repairs = []
    for defect in defects:
        step = evidence.failure_path[defect.step - 1]
        repairs.append(dict(id=defect.id, citation=1, line=locations[step.statement.strip()],
                            statement=step.statement))
    try:
        fixed, = apply_trace_correction((candidate,), defects, {"repairs": repairs}, root,
                                         require_statement_quotes=True)
    except FindingError:
        return finding
    return fixed


def _unique_deletion(candidate: Finding, root: Path, manifest: dict[str, Any],
                     diff: dict[Anchor, str]) -> bool:
    """Check the same file and line on LEFT. A context line appears on both sides."""
    anchor = candidate.anchor
    if anchor not in diff:
        return False
    quote = diff[anchor].strip()
    if sum(line.strip() == quote for line in diff.values()) != 1:
        return False
    evidence = candidate.evidence
    assert isinstance(evidence, TracedEvidence)
    for step in evidence.failure_path:
        ref = evidence.citations[step.citation - 1]
        if (ref.side == "base" and ref.path == anchor.file and step.matched_line == anchor.line
                and step.statement.strip() == quote):
            text = citation_text(root, manifest, ref)
            return (sum(line.strip() == quote for line in text.split("\n")) == 1
                    and validate_evidence(candidate, root) == candidate)
    return False


def _match_lines(finding: Finding, defects: tuple[TraceDefect, ...], root: Path,
                 manifest: dict[str, Any], diff: dict[Anchor, str],
                 strict: bool) -> Finding | None:
    evidence = finding.evidence
    assert isinstance(evidence, TracedEvidence)
    anchor = finding.anchor
    side = "head" if anchor.side == "RIGHT" else "base"
    repairs = []
    candidates = set()
    # Outside the patch, only a step quoting the citation that covered the
    # original location may supply a new line. Never try unrelated alternatives.
    target = None
    if anchor not in diff:
        target = _quoted_anchor(finding, root, manifest, diff, covering_only=True)
        if target is None:
            return None
    # If only the anchor is missing, the original steps already match their citations.
    if not defects or defects[0].reason == "missing_anchor":
        nearby = target or _quoted_anchor(finding, root, manifest, diff)
        if nearby is None:
            return None
        checked = validate_evidence(replace(finding, anchor=nearby), root)
        return checked if supported(checked, require_statement_quotes=True) else None
    for defect in defects:
        step = evidence.failure_path[defect.step - 1]
        ref = evidence.citations[step.citation - 1]
        if ref.validation != "valid":
            return None
        quote = step.statement.strip()
        text = citation_text(root, manifest, ref)
        hits = [n for n, line in enumerate(text.split("\n"), 1) if line.strip() == quote]
        if len(hits) != 1:
            return None
        line, = hits
        repairs.append(dict(id=defect.id, citation=step.citation, line=line,
                            statement=step.statement))
        # A misplaced range can also have supplied the comment line. Never move it
        # across files, sides or outside the selected patch.
        if (ref.side == side and ref.path == anchor.file
                and ref.start_line <= anchor.line <= ref.end_line):
            candidate = replace(anchor, line=line)
            if candidate in diff and diff[candidate].strip() == quote:
                candidates.add(candidate)

    # Prefer the original anchor, then the line of a displaced citation that covered it.
    # Otherwise a strict trace can identify one unambiguous nearby patch line.
    if target is None and strict and not candidates:
        nearby = _quoted_anchor(finding, root, manifest, diff)
        if nearby is not None:
            candidates.add(nearby)
    choices = [target or anchor]
    if target is None and len(candidates) == 1:
        choices.extend(candidates - {anchor})
    for choice in choices:
        if strict and abs(choice.line - anchor.line) >= MAX_ANCHOR_LINES:
            continue
        try:
            fixed, = apply_trace_correction((replace(finding, anchor=choice),), defects,
                                             {"repairs": repairs}, root,
                                             require_statement_quotes=strict)
        except FindingError:
            continue
        return fixed
    return None


def _quoted_anchor(finding: Finding, root: Path, manifest: dict[str, Any],
                   diff: dict[Anchor, str], *, adjacent: bool = False,
                   covering_only: bool = False) -> Anchor | None:
    """A fallback for a cited, but untraced, comment line. Never choose between quotes."""
    evidence = finding.evidence
    assert isinstance(evidence, TracedEvidence)
    anchor = finding.anchor
    side = "head" if anchor.side == "RIGHT" else "base"
    refs = {i: c for i, c in enumerate(evidence.citations, 1)
            if c.validation == "valid" and c.side == side and c.path == anchor.file}
    covering = {i: c for i, c in refs.items() if c.start_line <= anchor.line <= c.end_line
                and c.end_line - c.start_line < MAX_ANCHOR_LINES}
    if not covering:
        return None
    if covering_only:
        refs = covering
    quotes = {s.statement.strip() for s in evidence.failure_path if s.citation in refs}
    options = [a for a, text in diff.items() if a.side == anchor.side and a.file == anchor.file
               and (not adjacent or abs(a.line - anchor.line) == 1)
               and text.strip() in quotes]
    if len(options) != 1:
        return None
    candidate, = options
    if abs(candidate.line - anchor.line) >= MAX_ANCHOR_LINES:
        return None
    lines = citation_text(root, manifest, next(iter(refs.values()))).split("\n")
    if adjacent and lines[anchor.line - 1].strip():
        return None
    quote = diff[candidate].strip()
    if covering_only and (candidate.line > len(lines)
                          or lines[candidate.line - 1].strip() != quote):
        return None
    if sum(line.strip() == quote for line in lines) != 1:
        return None
    return candidate


def _move_blank_anchor(finding: Finding, root: Path) -> Finding:
    """A corrected path can leave the original comment on a cited blank line."""
    from scrutare.engine.repository_context import MANIFEST, regular
    from scrutare.engine.review_inputs import _read_json

    diff = diff_line_text(regular(root / "diff.patch"))
    if finding.anchor not in diff or diff[finding.anchor].strip():
        return finding
    nearby = _quoted_anchor(finding, root, _read_json(root / MANIFEST), diff, adjacent=True)
    if nearby is None:
        return finding
    return validate_evidence(replace(finding, anchor=nearby), root)


@dataclass(frozen=True)
class _LineOptions:
    citation: int
    statements: dict[int, str]
    hunk_only: bool = False

    def numbers(self) -> dict[str, Any]:
        return {"citation": self.citation, "lines": list(self.statements)}


def _line_options(defects: tuple[TraceDefect, ...], findings: tuple[Finding, ...],
                  root: Path) -> dict[str, _LineOptions]:
    """Locate a misplaced line or two joined lines without accepting either as evidence."""
    from scrutare.engine.repository_context import MANIFEST, regular
    from scrutare.engine.review_inputs import _read_json

    hints = {}
    manifest = None
    changed = None
    hunks: dict[Anchor, int] = {}
    for defect in defects:
        if defect.reason != "unmatched_statement":
            continue
        finding = findings[defect.finding - 1]
        evidence = finding.evidence
        assert isinstance(evidence, TracedEvidence)
        step = evidence.failure_path[defect.step - 1]
        ref = evidence.citations[step.citation - 1]
        if ref.validation != "valid":
            continue
        if manifest is None:
            manifest = _read_json(root / MANIFEST)
        source = citation_text(root, manifest, ref).split("\n")
        lines = [s.strip() for s in source]
        quote = step.statement.strip()
        hits = []
        for n, line in enumerate(lines, 1):
            if line == quote:
                hits.append([n])
            elif (line and n < len(lines) and lines[n] and quote == line + " " + lines[n]):
                hits.append([n, n + 1])
        duplicate = len(hits) > 1
        if duplicate:
            # Only a repeated whole line in the cited hunk can be disambiguated.
            # Never infer which of several joined statements the reviewer meant.
            anchor = finding.anchor
            side = "head" if anchor.side == "RIGHT" else "base"
            if (any(len(hit) != 1 for hit in hits)
                    or ref.path != anchor.file or ref.side != side
                    or not ref.start_line <= anchor.line <= ref.end_line
                    or ref.end_line - ref.start_line >= MAX_ANCHOR_LINES):
                continue
            if changed is None:
                changed = diff_line_text(regular(root / "diff.patch"), changes_only=True,
                                         hunk_ids=hunks)
            local = []
            for (n,) in hits:
                candidate = replace(anchor, line=n)
                if (candidate in changed and hunks[candidate] == hunks.get(anchor)
                        and changed[candidate].strip() == quote):
                    local.append(n)
            if len(local) != 1 or abs(local[0] - anchor.line) >= MAX_ANCHOR_LINES:
                continue
            hits = [local]
        if len(hits) == 1:
            choices = {n: source[n - 1].removesuffix("\r") for n in hits[0]
                       if statement_quote(lines[n - 1])}
            if choices:
                hints[defect.id] = _LineOptions(step.citation, choices, duplicate)
    return hints


def trace_correction_prompt(defects: tuple[TraceDefect, ...], *,
                            line_hints: dict[str, dict[str, Any]] | None = None) -> str:
    """Use caller-owned indexes and measured defects only, never interpolate source text."""
    guidance = ""
    if any(d.reason == "structural_statement" for d in defects):
        guidance = (" Quote the actual operation for each structural_statement. A comment or "
                    "bare header like try: cannot show a call or its result.")
    if line_hints is not None and any(d.reason == "unmatched_statement" for d in defects):
        guidance += (" For unmatched_statement, copy one physical source line verbatim. "
                     "Never join adjacent lines. Choose only the line that shows the original "
                     "effect. If no single line supports it, return an empty repairs array.")
        if line_hints:
            guidance += " Possible lines to check in the original citations: " + json.dumps(
                line_hints, sort_keys=True, separators=(",", ":"))
    return (
        "Repair only the listed failure_path references from your previous answer. "
        "You have one turn and no tools. Return a repairs array, exactly one item per id. "
        "Finding, step, citation and line numbers start at 1. For each id, choose citation "
        "from 1 through the listed citations count in that original finding. Give the exact "
        "file line number in line and copy that whole line without line number or diff marker "
        "in statement. Use only that citation's file and side, from the source already read. "
        "Each statement must match its effect. Use distinct locations including the original "
        "anchor. You cannot change the claim or effects. If unsure, return an empty repairs "
        "array to keep the original for human review." + guidance + "\n"
        + json.dumps([d.to_dict() for d in defects], sort_keys=True, separators=(",", ":")))


def trace_correction_schema(defects: tuple[TraceDefect, ...]) -> dict[str, Any]:
    fields = {"id": {"type": "string", "enum": [d.id for d in defects]},
              "citation": {"type": "integer"}, "line": {"type": "integer"},
              "statement": {"type": "string"}}
    item = {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}
    return {"type": "object", "properties": {"repairs": {"type": "array", "items": item}},
            "required": ["repairs"], "additionalProperties": False}


@dataclass(frozen=True)
class TraceRepairRequest:
    """Bind the permitted answer format to the same checked choices in live use and replay."""

    prompt: str
    schema: dict[str, Any]
    choices: dict[str, _LineOptions] | None = None

    def resolve(self, original: tuple[Finding, ...], defects: tuple[TraceDefect, ...],
                answer: object, saved: object, root: Path, *, strict: bool,
                match_blank_lines: bool, match_off_patch_lines: bool,
                reads: tuple[ReadSpan, ...]) -> tuple[Finding, ...]:
        """Live and replay must agree on the supplied references before moving any."""
        def apply(value: object) -> tuple[Finding, ...]:
            return apply_trace_correction(
                original, defects, self.references(value), root, require_statement_quotes=strict,
                match_blank_lines=match_blank_lines, match_off_patch_lines=match_off_patch_lines,
                reads=reads)

        corrected = apply(answer)
        if not same_json(answer, saved) and (reads or corrected != apply(saved)):
            raise FindingError("trace correction: saved output changed")
        return corrected

    def references(self, answer: object) -> object:
        """Turn selections into ordinary references before the complete path is checked."""
        if self.choices is None:
            return answer
        if (not isinstance(answer, dict) or set(answer) != {"lines"}
                or not isinstance(answer["lines"], dict)
                or answer["lines"].keys() != self.choices.keys()):
            raise FindingError("trace correction: expected one line selection per step")
        repairs = []
        for key, options in self.choices.items():
            line = answer["lines"][key]
            if type(line) is not int or line not in options.statements:
                raise FindingError("trace correction: declined or invalid line selection")
            repairs.append(dict(id=key, citation=options.citation, line=line,
                                statement=options.statements[line]))
        return {"repairs": repairs}


def _covers_anchors(defects: tuple[TraceDefect, ...], findings: tuple[Finding, ...],
                    choices: dict[str, _LineOptions]) -> bool:
    """A fixed list of choices must leave a way to support each original anchor."""
    for number in {d.finding for d in defects}:
        finding = findings[number - 1]
        evidence, anchor = finding.evidence, finding.anchor
        assert isinstance(evidence, TracedEvidence)
        side = "head" if anchor.side == "RIGHT" else "base"
        for index, step in enumerate(evidence.failure_path, 1):
            ref = evidence.citations[step.citation - 1]
            if ref.path == anchor.file and ref.side == side:
                option = choices.get(f"f{number}s{index}")
                if step.matched_line == anchor.line or option and anchor.line in option.statements:
                    break
        else:
            return False
    return True


def trace_repair_request(defects: tuple[TraceDefect, ...], findings: tuple[Finding, ...],
                         root: Path, *, strict: bool,
                         recorded_prompt: object = None) -> TraceRepairRequest:
    """Offer number-only answers when every step has checked choices in its original file."""
    # Older recordings used one of two exact prompts with a free-text schema.
    plain = trace_correction_prompt(defects)
    if not strict or recorded_prompt == plain:
        return TraceRepairRequest(plain, trace_correction_schema(defects))
    choices = _line_options(defects, findings, root)
    hints = {key: options.numbers() for key, options in choices.items()}
    quoted = trace_correction_prompt(defects, line_hints={
        key: value for key, value in hints.items() if not choices[key].hunk_only})
    if (not choices or len(choices) != len(defects) or recorded_prompt == quoted
            or not _covers_anchors(defects, findings, choices)):
        return TraceRepairRequest(quoted, trace_correction_schema(defects))

    prompt = (
        "Repair only the listed failure_path references from your previous answer. "
        "Return a lines object mapping each id to one listed line number. "
        "For example, f1s2 means finding 1, step 2. Each citation keeps its original "
        "file and side. Scrutare will copy the exact source line. Choose the operation "
        "that demonstrates the original effect. For a condition followed by a throw "
        "or return, choose the throw or return if that is the effect. Use distinct "
        "locations including the original anchor. Choose 0 for any uncertain step "
        "to decline the entire repair. You have one turn and no tools.\n"
        + json.dumps(hints, sort_keys=True, separators=(",", ":")))
    fields = {key: {"type": "integer", "enum": [0, *option.statements]}
              for key, option in choices.items()}
    lines = {"type": "object", "properties": fields, "required": list(fields),
             "additionalProperties": False}
    schema = {"type": "object", "properties": {"lines": lines}, "required": ["lines"],
              "additionalProperties": False}
    return TraceRepairRequest(prompt, schema, choices)


def _match_corrected_lines(original: Finding, corrected: Finding, root: Path,
                           reads: tuple[ReadSpan, ...], *, off_patch: bool) -> Finding:
    """Resolve the returned statements and the comment as one bounded correction."""
    from scrutare.engine.repository_context import MANIFEST, regular
    from scrutare.engine.review_inputs import _read_json

    before, after = original.evidence, corrected.evidence
    assert isinstance(before, TracedEvidence) and isinstance(after, TracedEvidence)
    anchor = original.anchor
    hunks: dict[Anchor, int] = {}
    changed = diff_line_text(regular(root / "diff.patch"), changes_only=True, hunk_ids=hunks)
    if anchor not in hunks and not off_patch:
        return corrected
    manifest = _read_json(root / MANIFEST)
    refs = list(before.citations)
    steps = []
    candidates = set()
    for old, step in zip(before.failure_path, after.failure_path, strict=True):
        if not 1 <= old.citation <= len(before.citations):
            return corrected
        prior = before.citations[old.citation - 1]
        ref = after.citations[step.citation - 1]
        if (prior.validation != "valid" or not statement_quote(step.statement)
                or replace(ref, start_line=prior.start_line, end_line=prior.end_line) != prior):
            return corrected
        source = citation_text(root, manifest, ref)
        quote = step.statement.strip()
        hits = [n for n, line in enumerate(source.split("\n"), 1) if line.strip() == quote]
        if len(hits) != 1:
            return corrected
        line, = hits
        artifact = next(e["artifact"] for e in manifest["entries"]
                        if e["path"] == ref.path and e["side"] == ref.side)
        if not any(r.covers(artifact, ref.sha256, source, line) for r in reads):
            return corrected
        location = Anchor(ref.path, line, "RIGHT" if ref.side == "head" else "LEFT")
        if step.matched_line is None:
            # Only narrow a returned single-line reference. Never cross patch hunks.
            supplied = replace(location, line=ref.start_line)
            if (ref.start_line != ref.end_line or abs(line - ref.start_line) >= MAX_ANCHOR_LINES
                    or (supplied in hunks and hunks[supplied] != hunks.get(location))):
                return corrected
            ref = replace(ref, start_line=line, end_line=line)
        if ref not in refs:
            refs.append(ref)
        steps.append(replace(step, citation=refs.index(ref) + 1))
        if (location.file != anchor.file or location.side != anchor.side
                or abs(line - anchor.line) >= MAX_ANCHOR_LINES
                or location not in changed or changed[location].strip() != quote):
            continue
        if anchor in hunks:
            if hunks[anchor] == hunks[location]:
                candidates.add(location)
        elif (prior.start_line <= anchor.line <= prior.end_line
              and prior.end_line - prior.start_line < MAX_ANCHOR_LINES):
            # An off-patch comment has no hunk. Its original narrow citation must
            # overlap exactly one hunk, and the quoted change must belong to it.
            overlap = {hunks[a] for n in range(prior.start_line, prior.end_line + 1)
                       if (a := replace(anchor, line=n)) in hunks}
            if overlap == {hunks[location]}:
                candidates.add(location)

    bound = replace(original, evidence=replace(before, citations=tuple(refs),
                                               failure_path=tuple(steps)))
    checked = validate_evidence(bound, root)
    if anchor in hunks and supported(checked, require_statement_quotes=True):
        return checked
    if len(candidates) != 1:
        return corrected
    target, = candidates
    return replace(checked, anchor=target)


def apply_trace_correction(original: tuple[Finding, ...], defects: tuple[TraceDefect, ...],
                           answer: object, root: Path, *,
                           require_statement_quotes: bool = False,
                           match_blank_lines: bool = False,
                           reads: tuple[ReadSpan, ...] = (),
                           match_off_patch_lines: bool = False) -> tuple[Finding, ...]:
    """Accept all named corrections together only after full revalidation of each path."""
    if (not isinstance(answer, dict) or set(answer) != {"repairs"}
            or not isinstance(answer["repairs"], list)):
        raise FindingError("trace correction: expected a repairs array")
    pending = {d.id: d for d in defects}
    result = list(original)
    changed: set[int] = set()
    for item in answer["repairs"]:
        if (not isinstance(item, dict) or set(item) != {"id", "citation", "line", "statement"}
                or not isinstance(item["id"], str) or item["id"] not in pending):
            raise FindingError("trace correction: expected each named step once")
        defect = pending.pop(item["id"])
        ref, line = item["citation"], item["line"]
        if type(ref) is not int or not 1 <= ref <= defect.citations or type(line) is not int:
            raise FindingError("trace correction: invalid reference")
        i = defect.finding - 1
        finding = result[i]
        evidence = finding.evidence
        assert isinstance(evidence, TracedEvidence)
        # Retain all original citations. Only narrow a copy of an already checked identity.
        citation = replace(evidence.citations[ref - 1], start_line=line, end_line=line)
        refs = evidence.citations
        if citation not in refs:
            refs = (*refs, citation)
        path = list(evidence.failure_path)
        path[defect.step - 1] = replace(path[defect.step - 1], citation=refs.index(citation) + 1,
                                        statement=item["statement"], matched_line=None)
        result[i] = replace(finding, evidence=replace(
            evidence, citations=refs, failure_path=tuple(path)))
        changed.add(i)
    if pending:
        raise FindingError("trace correction: missing step")
    for i in sorted(changed):
        checked = validate_evidence(result[i], root)
        if (match_blank_lines and require_statement_quotes
                and not supported(checked, require_statement_quotes=True)):
            checked = _move_blank_anchor(checked, root)
        if (reads and require_statement_quotes
                and not supported(checked, require_statement_quotes=True)):
            checked = _match_corrected_lines(original[i], checked, root, reads,
                                             off_patch=match_off_patch_lines)
        if not supported(checked, failure_path=True,
                         require_statement_quotes=require_statement_quotes):
            raise FindingError("trace correction: path still unsupported")
        result[i] = checked
    return tuple(result)
