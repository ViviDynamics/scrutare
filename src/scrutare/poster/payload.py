"""Pure rendering of captured verdicts into immutable GitHub REST reviews."""

import html
import json
import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

from scrutare.config import InlineComments, PostMode, Strategy
from scrutare.engine.paths import ExcludedFile
from scrutare.findings import (
    Anchor,
    FindingError,
    MergedFinding,
    Verdict,
    parse_diff,
    parse_diff_sections,
)
from scrutare.findings.anchors import diff_line_text
from scrutare.findings.models import TracedEvidence
from scrutare.findings.verdict import CODE_CHECK_PERSONA, MissingPersona
from scrutare.poster.errors import PostingError
from scrutare.poster.reviewers import normalize_human_reviewers

ReviewEvent = Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"]
# Applies independently to the rendered summary and to each inline comment (#189).
GITHUB_BODY_LIMIT = 65_536
DIFF_ONLY = "Review inputs: diff only (repository context off)\n"
COMMENT_APPROVE = "no blocking findings (posted as a comment, not an approval)"
# The escalation text when a persona stopped early but its answer is included.
STOPPED_EARLY = ("Not every persona finished. This review covers the personas that did and "
                 "the findings returned by those that stopped early. No blocking finding came "
                 "from them, but the review is incomplete and needs a person.\n\n")
# The escalation text when every persona stopped without an answer.
NONE_FINISHED = ("No persona finished within its budget, so nothing was reviewed to "
                 "completion and there are no findings. The change needs a person, or a "
                 "rerun with a larger budget or a smaller diff.")


@dataclass(frozen=True)
class ReviewComment:
    """One inline comment at an exact captured diff anchor."""

    anchor: Anchor
    body: str

    def __post_init__(self) -> None:
        if not isinstance(self.anchor, Anchor):
            raise PostingError("anchor: expected an Anchor")
        _utf8_text(self.anchor.file, "anchor.file")
        _utf8_text(self.body, "body")


@dataclass(frozen=True)
class ReviewPayload:
    """A complete review pinned to the captured commit."""

    head_sha: str
    body: str
    event: ReviewEvent
    comments: tuple[ReviewComment, ...]

    def __post_init__(self) -> None:
        _head_sha(self.head_sha)
        _utf8_text(self.body, "body")
        if not isinstance(self.event, str) or self.event not in (
            "APPROVE", "REQUEST_CHANGES", "COMMENT"
        ):
            raise PostingError("event: expected APPROVE, REQUEST_CHANGES or COMMENT")
        if not isinstance(self.comments, tuple) or any(
            not isinstance(comment, ReviewComment) for comment in self.comments
        ):
            raise PostingError("comments: expected a tuple of ReviewComment values")

    def to_dict(self) -> dict[str, Any]:
        """Return fresh JSON-compatible GitHub create-review fields."""
        return {
            "commit_id": self.head_sha,
            "body": self.body,
            "event": self.event,
            "comments": [
                {"path": comment.anchor.file, "line": comment.anchor.line,
                 "side": comment.anchor.side, "body": comment.body}
                for comment in self.comments
            ],
        }

    def to_bytes(self) -> bytes:
        """Encode canonical sorted UTF-8 JSON with a final newline."""
        data = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=2)
        return (data + "\n").encode("utf-8")


def _head_sha(value: object) -> None:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value) is None
    ):
        raise PostingError("head_sha: expected a complete 40 or 64 hexadecimal commit SHA")


def _utf8_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise PostingError(f"{field}: expected nonempty UTF-8 text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise PostingError(f"{field}: expected nonempty UTF-8 text") from None


def _escape(line: str, *, neutralize_mentions: bool) -> str:
    # Escape formatting, HTML, and invisible controls without hiding ordinary Unicode text.
    visible = "".join(
        f"\\u{ord(char):04x}" if unicodedata.category(char) in ("Cc", "Cf", "Cs") else char
        for char in line
    )
    escaped = re.sub(r"([\\`*_{}\[\]()#+.!|\-])", r"\\\1", html.escape(visible, quote=False))
    return escaped.replace("@", "＠") if neutralize_mentions else escaped


def _field(label: str, text: str, *, neutralize_mentions: bool = False) -> str:
    # Every physical line stays in the same quoted field.
    quoted = [f"> {_escape(line, neutralize_mentions=neutralize_mentions)}"
              for line in text.splitlines()]
    return f"{label}:\n\n" + "\n".join(quoted)


# A summary lists at most this many excluded paths, in at most this many characters, so a
# review body stays far inside GitHub's limit; the rest of each group is counted.
EXCLUDED_LISTED = 100
EXCLUDED_CHARACTERS = 20000


def _lines(count: int) -> str:
    return f"{count} changed line{'' if count == 1 else 's'}"


def excluded_summary(excluded: tuple[ExcludedFile, ...]) -> str:
    """The files no reviewer saw, grouped by why, in the order each reason first applied.

    Paths and patterns are quoted text: a pull request's author chooses its file names.
    """
    if not isinstance(excluded, tuple) or any(
            not isinstance(file, ExcludedFile) for file in excluded):
        raise PostingError("excluded: expected a tuple of ExcludedFile values")
    groups: dict[tuple[str, str | None], list[ExcludedFile]] = {}
    for file in excluded:
        groups.setdefault((file.reason, file.pattern), []).append(file)
    total = sum(file.changed_lines for file in excluded)
    noun = "file" if len(excluded) == 1 else "files"
    parts = [f"Not reviewed: {len(excluded)} {noun} ({_lines(total)}), left out by path filters."]
    listed = size = 0
    for (reason, pattern), files in groups.items():
        if reason == "pattern":
            assert pattern is not None
            heading = "Excluded by pattern " + _escape(pattern, neutralize_mentions=True)
        elif reason == "generated":
            heading = "Marked linguist-generated in .gitattributes"
        else:
            heading = "Matched no include pattern"
        lines = [f"{heading} ({len(files)}, {_lines(sum(f.changed_lines for f in files))}):"]
        for file in files:
            line = (f"- {_escape(file.filename, neutralize_mentions=True)} "
                    f"({_lines(file.changed_lines)})")
            if listed == EXCLUDED_LISTED or size + len(line) > EXCLUDED_CHARACTERS:
                break
            listed += 1
            size += len(line)
            lines.append(line)
        hidden = len(files) - (len(lines) - 1)
        if hidden:
            lines.append(f"and {hidden} more")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


# The artifact check's listing names at most this many files in this many characters.
CHECKS_LISTED = 50
CHECKS_CHARACTERS = 15000


def checks_summary(verdict: Verdict) -> str:
    """List deterministic findings separately from model-generated comments."""
    blocking = set(verdict.config.blocking_categories)
    count = sum(g.sources[0].persona == CODE_CHECK_PERSONA for g in verdict.checks)
    files = len(verdict.checks) - count
    lines = []
    if files:
        noun = "file" if files == 1 else "files"
        lines.append(f"Artifact check (deterministic, no model): {files} {noun} flagged.")
    if count:
        lines.append(f"Code check (deterministic, no model): {count} flagged.")
    size = 0
    for listed, group in enumerate(verdict.checks):
        state = "blocking" if blocking & set(group.categories) else "advisory"
        code = group.sources[0].persona == CODE_CHECK_PERSONA
        location = group.anchor.file + (f":{group.anchor.line}" if code else "")
        detail = group.problem + (" " + group.sources[0].reason if code else "")
        line = (f"- {_escape(location, neutralize_mentions=True)} "
                f"({', '.join(group.categories)}, {state}): "
                f"{_escape(detail, neutralize_mentions=True)}")
        # A pull request's author chooses how many files it commits: the listing keeps
        # the body far inside GitHub's limit and counts the rest, all kept in verdict.json.
        if listed == CHECKS_LISTED or size + len(line) > CHECKS_CHARACTERS:
            lines.append(f"and {len(verdict.checks) - listed} more (every one is in the "
                         "saved verdict)")
            break
        size += len(line)
        lines.append(line)
    if files:
        lines.append("If a flagged file is meant to be committed, list its path under "
                     + _escape("findings.artifacts.allow", neutralize_mentions=True)
                     + "; otherwise remove it from the change.")
    return "\n".join(lines)


def _advisory_summary(advice: list[tuple[Anchor, MergedFinding]]) -> str:
    """One collapsed list of suggestions. Neither a path nor a problem can inject markup."""
    noun = "finding" if len(advice) == 1 else "findings"
    lines = [f"<details><summary>{len(advice)} advisory {noun}</summary>", ""]
    for anchor, finding in advice[:10]:
        location = f"{anchor.file}:{anchor.line} ({anchor.side})"
        problem = " ".join(finding.problem.split())
        if len(problem) > 220:
            problem = problem[:219] + "…"
        text = f"{location} [{', '.join(finding.categories)}] {problem}"
        lines.append("- " + _escape(text, neutralize_mentions=True))
    if len(advice) > 10:
        lines.append(f"- {len(advice) - 10} more")
    lines.extend(("", "Full findings and evidence are in the saved `verdict.json`.",
                  "", "</details>"))
    return "\n".join(lines)


def _evidence_fields(finding: MergedFinding, *, escalated: bool,
                     concurring: bool = False) -> list[str]:
    # Only a concurring verdict adds the agreement lines, so an exact verdict renders the
    # bytes it always did: a posting journal started by an earlier version still resumes.
    fields = [_field("Problem", finding.problem, neutralize_mentions=escalated)]
    if concurring and len(finding.personas) > 1:
        # Agreement between independent personas is a confidence signal worth stating.
        fields.append(_field("Raised by", ", ".join(finding.personas),
                             neutralize_mentions=escalated))
    for source in finding.sources:
        if escalated or concurring and (
                " ".join(source.problem.split()) != " ".join(finding.problem.split())):
            fields.append(_field("Source problem", source.problem, neutralize_mentions=True))
        if concurring and source.anchor != finding.anchor:
            # A concurring source raised a few lines away keeps its own location visible.
            # Only an evidence-linked group can span files, so earlier groupings render the
            # bytes they always did.
            if source.anchor.file != finding.anchor.file:
                fields.append(_field("Source file", source.anchor.file,
                                     neutralize_mentions=True))
            fields.append(f"Source line: {source.anchor.line} ({source.anchor.side})")
        fields.extend((
            _field("Persona", source.persona, neutralize_mentions=escalated),
            _field("Category", source.category, neutralize_mentions=escalated),
            _field("Reason", source.reason, neutralize_mentions=escalated),
        ))
        if source.evidence is not None:
            evidence = source.evidence
            for name in ("trigger", "expected", "observed", "impact"):
                fields.append(_field(name.capitalize(), getattr(evidence, name),
                                     neutralize_mentions=escalated))
            for condition in evidence.preconditions:
                fields.append(_field("Precondition", condition, neutralize_mentions=escalated))
            if isinstance(evidence, TracedEvidence):
                for index, step in enumerate(evidence.failure_path, 1):
                    location = "unmatched"
                    if step.matched_line and 1 <= step.citation <= len(evidence.citations):
                        ref = evidence.citations[step.citation - 1]
                        location = f"{ref.side} {ref.path}:{step.matched_line}"
                    fields.append(_field(f"Step {index}", f"{location} · {step.effect}",
                                         neutralize_mentions=True))
            for citation in evidence.citations:
                fields.append(_field("Captured citation (identity checked; claim unproven)",
                    f"{citation.side} {citation.revision} {citation.path}:"
                    f"{citation.start_line}-{citation.end_line} sha256 {citation.sha256}",
                    neutralize_mentions=escalated))
    return fields


def _short_comment(finding: MergedFinding, original: str) -> str:
    """Prefer the lead's evidence. Keep even omitted differences in thread identity."""
    lead = next((source for source in finding.sources
                 if source.anchor == finding.anchor and source.problem == finding.problem),
                finding.sources[0])
    fields = _evidence_fields(MergedFinding(lead.anchor, lead.problem, (lead,)), escalated=False)
    if len(finding.sources) > 1:
        fields.insert(1, _field("Raised by", ", ".join(finding.personas)))
        fields.insert(2, _field("Categories", ", ".join(finding.categories)))
    # A cut through a username must not mention someone else. Hash the unabridged
    # rendering so two distinct claims cannot acquire the same existing-thread key.
    text = "\n\n".join(fields).replace("@", "＠")
    digest = sha256(original.encode("utf-8")).hexdigest()
    note = ("\n\nEvidence shortened for GitHub. Full record in `verdict.json`."
            f"\n<!-- scrutare-evidence:{digest} -->")
    available = GITHUB_BODY_LIMIT - len(note)
    if len(text) > available:
        text = text[:available - 1].rstrip("\\") + "…"
    return text + note


def posted_anchor(finding: MergedFinding, lines: dict[Anchor, str],
                  base_paths: dict[str, str] | None = None) -> Anchor:
    """Where the inline comment goes: the finding's anchor, unless that line is blank.

    A blank or whitespace-only anchor moves to the nearest nonblank diff line on the same
    side inside a captured citation range that contains it, preferring the later line on a
    tie (a blank line usually precedes the code it introduces). Without such a line the
    anchor stays as it is. The verdict and findings artifacts keep the original anchor.
    `base_paths` maps a renamed file's current path to its base path, since diff anchors
    name the current path on both sides while a base citation names the old one.
    """
    anchor = finding.anchor
    if lines.get(anchor, "x").strip():
        return anchor
    side = "head" if anchor.side == "RIGHT" else "base"
    path = (base_paths or {}).get(anchor.file, anchor.file) if side == "base" else anchor.file
    candidates: set[int] = set()
    for source in finding.sources:
        if source.evidence is None:
            continue
        for citation in source.evidence.citations:
            if (citation.side == side and citation.path == path
                    and citation.start_line <= anchor.line <= citation.end_line):
                candidates.update(range(citation.start_line, citation.end_line + 1))
    nonblank = [line for line in candidates
                if lines.get(Anchor(anchor.file, line, anchor.side), "").strip()]
    if not nonblank:
        return anchor
    best = min(nonblank, key=lambda line: (abs(line - anchor.line), line < anchor.line))
    return Anchor(anchor.file, best, anchor.side)


def _degraded(verdict: Verdict) -> str:
    """Code-derived lines naming a phase overrun fallback; empty for an ordinary verdict."""
    record = verdict.degradation
    if record is None:
        return ""
    where = f" in round {record.round}" if record.round is not None else ""
    return (f"Degraded: the {record.phase} phase overran its grant{where} and fell back to "
            f"{record.fallback_stage}. It is not an approval.\n"
            f"Grant tokens: {record.grant_tokens}\nUsage tokens: {record.usage_tokens}\n"
            f"Overrun tokens: {record.overrun_tokens}\n")


def _named(entries: tuple[MissingPersona, ...]) -> str:
    return ", ".join(f"{_escape(entry.persona, neutralize_mentions=True)} "
                     f"({_escape(entry.status, neutralize_mentions=True)}: "
                     f"{_escape(entry.reason, neutralize_mentions=True)})"
                     for entry in entries)


def _batch_coverage(verdict: Verdict) -> str:
    """Bound the public list. The verdict retains the whole per-batch mapping."""
    files = [path for item in verdict.missing for path in item.files]
    timed_out = any(item.reason == "timeout" for item in verdict.missing)
    lines = ["Incomplete model review. " + (
        "The reviewer timed out." if timed_out else "The reviewer stopped early.")]
    if verdict.none_finished:
        lines.append("No reviewer returned a usable answer.")
    else:
        lines.append("Any verified findings from usable answers are included.")
    if any(item.reason == "accounting_incomplete" for item in verdict.missing):
        lines.append("Later batches could not start because token usage was uncertain.")
    lines.extend((_named(verdict.missing), "Review these files manually before merging.",
                  "", f"Files without full coverage ({len(files)}):"))
    size = listed = 0
    for path in files:
        line = "- " + _escape(path, neutralize_mentions=True)
        if listed == EXCLUDED_LISTED or size + len(line) > EXCLUDED_CHARACTERS:
            lines.append(f"and {len(files) - listed} more. See the full list in verdict.json.")
            break
        lines.append(line)
        size += len(line)
        listed += 1
    return "\n".join(lines) + "\n\n"


def _incomplete(verdict: Verdict) -> str:
    """Code-derived lines naming the personas that did not finish; empty when all did."""
    if not verdict.missing:
        return ""
    if any(item.files for item in verdict.missing):
        return _batch_coverage(verdict)
    if verdict.none_finished:
        if verdict.checks:
            return (f"Incomplete model review. No reviewer returned a usable answer. "
                    f"Only deterministic findings are included. {_named(verdict.missing)}.\n")
        return (f"Incomplete: no persona finished within its budget: "
                f"{_named(verdict.missing)}. There are no findings. It is not an approval.\n")
    absent = tuple(entry for entry in verdict.missing if not entry.kept_findings)
    early = tuple(entry for entry in verdict.missing if entry.kept_findings)
    lines = ""
    if absent:
        lines += (f"Incomplete: {len(absent)} persona"
                  f"{'' if len(absent) == 1 else 's'} did not finish: {_named(absent)}. "
                  "These findings come from the personas that did. It is not an approval.\n")
    if early:
        # Only a verdict that kept a stopped persona's answer adds this line, so every
        # earlier incomplete review renders the bytes it always did.
        lines += (f"Stopped early: {_named(early)}. "
                  f"{'It' if len(early) == 1 else 'Each'} stopped before finishing; the "
                  "findings it returned are included. It is not an approval.\n")
    return lines


def build_review_payload(
    verdict: Verdict, diff: bytes | str, *, head_sha: str, strategy: Strategy,
    post_mode: PostMode, run_id: str, human_reviewers: tuple[str, ...] = (),
    existing_threads: frozenset[tuple[Anchor, str]] = frozenset(), relocate_blank: bool = True,
    footer: str | None = None, excluded: tuple[ExcludedFile, ...] = (),
    reviewed_nothing: bool = False, diff_only: bool = False, targeted: bool = False,
    inline_comments: InlineComments = "all",
    _legacy_unbounded: bool = False,
) -> ReviewPayload:
    """Render the supplied code verdict and every source without external work.

    `excluded` lists the changed files path filters left out; the summary lists them
    grouped by reason, and without any the body is unchanged. `reviewed_nothing` says the
    filters left no file at all: the review is then a COMMENT that says so, never an
    approval, since nothing was read.

    `diff_only` says reviewers saw the selected diff without repository context; the
    summary then says so, since a clean diff-only pass checked less than one with context.
    A verdict of approve posted as a COMMENT is labelled as no blocking findings, never as
    an approval, because GitHub does not record it as one.

    `existing_threads` names inline comments Scrutare already posted at this head, by
    anchor and body SHA-256. A finding whose comment would be byte-identical is counted
    in the summary but not posted as a second thread.

    `relocate_blank` moves a comment whose anchor is a blank diff line to the nearest
    nonblank cited line (see posted_anchor). The poster turns it off when replies are on,
    since reply handling ties a thread to its finding by the original anchor.

    `footer` is one code-rendered line (the review time and tokens) placed just above the
    run marker. Without it the body is byte for byte what it always was.

    With `inline_comments="blocking"`, nonblocking model findings move to one collapsed
    summary. Their evidence and contribution to the verdict do not change.
    """
    if not isinstance(verdict, Verdict):
        raise PostingError("verdict: expected a code-derived Verdict")
    _head_sha(head_sha)
    if not isinstance(strategy, str) or strategy not in ("panel", "iterative", "debate"):
        raise PostingError("strategy: expected panel, iterative or debate")
    if not isinstance(post_mode, str) or post_mode not in ("review", "comment"):
        raise PostingError("post_mode: expected review or comment")
    if inline_comments not in ("all", "blocking"):
        raise PostingError("inline_comments: expected all or blocking")
    if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise PostingError("run_id: expected 32 lowercase hexadecimal characters")
    reviewers = normalize_human_reviewers(human_reviewers)
    if verdict.exhaustion is not None and strategy != verdict.exhaustion.strategy:
        raise PostingError("strategy: must match the captured exhaustion strategy")
    try:
        anchors = parse_diff(diff)
    except FindingError:
        raise PostingError("diff: expected a valid captured Git patch") from None
    if any(finding.anchor not in anchors for finding in verdict.findings):
        raise PostingError("anchor: verdict findings must all belong to the captured diff")
    if relocate_blank is not True and relocate_blank is not False:
        raise PostingError("relocate_blank: expected a boolean")
    lines = diff_line_text(diff)
    base_paths = {section.file: section.old_path for section in parse_diff_sections(diff)
                  if section.old_path is not None and section.old_path != section.file}
    degraded = _degraded(verdict) + _incomplete(verdict)
    if diff_only is not True and diff_only is not False:
        raise PostingError("diff_only: expected a boolean")
    escalated = verdict.verdict == "escalated"
    event: ReviewEvent = "COMMENT" if escalated or post_mode == "comment" else (
        "APPROVE" if verdict.verdict == "approve" else "REQUEST_CHANGES"
    )
    shown: str = verdict.verdict
    if event == "COMMENT" and shown == "approve":
        shown = COMMENT_APPROVE
    # Counted with the model findings, as verdict.json lists them; listed in the body.
    count = len(verdict.checks) + len(verdict.findings)
    body = (
        f"Scrutare review\n\nStrategy: {strategy}\nVerdict: {shown}\n"
        f"Rule: {verdict.rule}\n{degraded}Findings: {count}\n"
        f"Head SHA: {head_sha}\n\n<!-- scrutare-run:{run_id} -->"
    )
    # Path filters can leave every file out while the artifact check, which reads every
    # changed path, still flags one: a blocking flag is the verdict's only possible cause.
    if reviewed_nothing is not False and (
            reviewed_nothing is not True or not excluded or verdict.findings
            or verdict.verdict != ("changes_requested" if any(
                set(group.categories) & set(verdict.config.blocking_categories)
                for group in verdict.checks) else "approve")):
        raise PostingError("reviewed_nothing: expected excluded files and an empty verdict")
    if reviewed_nothing and verdict.verdict == "changes_requested":
        # No reviewer read anything, but the artifact check's blocking finding stands: the
        # review requests changes in review mode, as the verdict says.
        body = (f"Scrutare review\n\nNothing to review: path filters left out every changed "
                f"file, so no reviewer read the change. The artifact check flagged a blocking "
                f"file.\nVerdict: {verdict.verdict}\nRule: {verdict.rule}\n"
                f"Head SHA: {head_sha}\n\n<!-- scrutare-run:{run_id} -->")
    elif reviewed_nothing:
        event = "COMMENT"
        body = (f"Scrutare review\n\nNothing to review: path filters left out every changed "
                f"file. This is not an approval.\n"
                f"Head SHA: {head_sha}\n\n<!-- scrutare-run:{run_id} -->")
    comments = []
    unresolved = []
    advice = []
    for finding in verdict.findings:
        target = posted_anchor(finding, lines, base_paths) if relocate_blank else finding.anchor
        if inline_comments == "blocking" and not verdict.blocking_categories(finding):
            advice.append((target, finding))
            continue
        fields = _evidence_fields(finding, escalated=escalated,
                                  concurring=verdict.grouping != "exact")
        text = "\n\n".join(fields)
        if not _legacy_unbounded and len(text) > GITHUB_BODY_LIMIT:
            text = _short_comment(finding, text)
        if (target, sha256(text.encode("utf-8")).hexdigest()) not in existing_threads:
            comments.append(ReviewComment(target, text))
        if escalated:
            anchor = (
                _field("File", target.file, neutralize_mentions=True)
                + f"\n\nLine: {target.line}\nSide: {target.side}"
            )
            unresolved.append(f"{anchor}\n\n{text}")
    if advice and not unresolved:
        unresolved.append("Advisory findings are summarized below.")
    if verdict.exhaustion is not None:
        targets = (
            "Escalation targets for human review: " + " ".join(f"@{login}" for login in reviewers)
            if reviewers else "This repository has no escalation targets configured."
        )
        summary = "\n\n".join(unresolved) or "No unresolved findings were supplied."
        body = (
            f"Scrutare escalation\n\nStrategy: {strategy}\nVerdict: {verdict.verdict}\n"
            f"Rule: {verdict.rule}\nRounds completed: {verdict.exhaustion.rounds_completed}\n"
            f"Round limit: {verdict.exhaustion.round_limit}\nFindings: {count}\n"
            f"Head SHA: {head_sha}\n\n{targets}\n\nUnresolved findings:\n\n{summary}\n\n"
            f"<!-- scrutare-run:{run_id} -->"
        )
    elif verdict.unresolved_candidates:
        targets = ("Escalation targets for human review: "
                   + " ".join(f"@{login}" for login in reviewers) if reviewers
                   else "This repository has no escalation targets configured.")
        identifiers = ", ".join(verdict.unresolved_candidates)
        body = (f"Scrutare escalation\n\nStrategy: {strategy}\n"
                f"Verdict: escalated\nRule: {verdict.rule}\n{degraded}"
                f"Assessment attempts completed: 1\nAssessment attempt limit: 1\n"
                f"Head SHA: {head_sha}\n\n{targets}\n\nUnresolved findings:\n\n"
                "Independent model assessment left potentially blocking claims unresolved. "
                "Model-based support is not formal proof. See retained assessment.json for "
                "original claims, reasons and captured counterevidence.\n\n"
                + _field("Unresolved candidate IDs", identifiers, neutralize_mentions=True)
                + "\n\n" + ("\n\n".join(unresolved) or "No current inline claims were supplied.")
                + f"\n\n<!-- scrutare-run:{run_id} -->")
    elif escalated and verdict.degradation is None and verdict.missing:
        targets = ("Escalation targets for human review: "
                   + " ".join(f"@{login}" for login in reviewers) if reviewers
                   else "This repository has no escalation targets configured.")
        body = (f"Scrutare escalation\n\nStrategy: {strategy}\n"
                f"Verdict: escalated\nRule: {verdict.rule}\n{degraded}"
                f"Findings: {count}\nHead SHA: {head_sha}\n\n{targets}\n\n"
                "Unresolved findings:\n\n"
                + ("Verify the flagged files below and review the remaining changes manually."
                   if verdict.none_finished and verdict.checks else
                   "No verified findings. The listed files still need human review."
                   if verdict.none_finished and any(item.files for item in verdict.missing) else
                   NONE_FINISHED if verdict.none_finished else STOPPED_EARLY
                   + ("\n\n".join(unresolved) or "No persona returned a finding.")
                   if any(entry.kept_findings for entry in verdict.missing) else
                   "Not every persona finished, so this review covers only the ones that did. "
                   "No blocking finding came from them, but the review is incomplete and needs "
                   "a person.\n\n"
                   + ("\n\n".join(unresolved) or "The personas that finished found nothing."))
                + f"\n\n<!-- scrutare-run:{run_id} -->")
    elif escalated and verdict.degradation is not None:
        targets = ("Escalation targets for human review: "
                   + " ".join(f"@{login}" for login in reviewers) if reviewers
                   else "This repository has no escalation targets configured.")
        body = (f"Scrutare escalation\n\nStrategy: {strategy}\n"
                f"Verdict: escalated\nRule: {verdict.rule}\n{degraded}"
                f"Findings: {count}\nHead SHA: {head_sha}\n\n{targets}\n\n"
                "Unresolved findings:\n\n"
                "A review phase overran its token grant, so this review kept its last complete "
                "stage instead of finishing. No blocking finding survived that stage, but the "
                "review is incomplete and needs a person.\n\n"
                + ("\n\n".join(unresolved) or "No findings survived the last complete stage.")
                + f"\n\n<!-- scrutare-run:{run_id} -->")
    elif verdict.rule == "insufficient_evidence":
        reason = ("A potential blocker lacks a concrete failure path through cited source lines."
                  if verdict.config.require_failure_path else
                  "A potential blocker lacks a specific failure account or a precise citation "
                  "covering its line.")
        if verdict.config.require_verified_examples:
            reason = ("A potential blocker needs a supported failure path and independent "
                      "verification of the example on both revisions.")
        if verdict.dropped_blockers:
            reason = "A potential blocker could not be placed on a valid review line."
        targets = ("Escalation targets for human review: "
                   + " ".join(f"@{login}" for login in reviewers) if reviewers
                   else "This repository has no escalation targets configured.")
        body = (f"Scrutare escalation\n\nStrategy: {strategy}\n"
                f"Verdict: escalated\nRule: {verdict.rule}\nFindings: {count}\n"
                f"Head SHA: {head_sha}\n\n{targets}\n\nUnresolved findings:\n\n"
                f"{reason} Verify the claim before deciding whether to merge.\n\n"
                + "\n\n".join(unresolved) + f"\n\n<!-- scrutare-run:{run_id} -->")
    if verdict.dropped_blockers:
        noun = "blocker" if verdict.dropped_blockers == 1 else "blockers"
        warning = (f"Scrutare dropped {verdict.dropped_blockers} potential {noun} "
                   "outside the patch. Review the dropped findings in the local panel.json "
                   "before merging.\n")
        body = body.replace(f"\nHead SHA: {head_sha}\n", f"\n{warning}Head SHA: {head_sha}\n", 1)
    if diff_only and not reviewed_nothing:
        # Every summary template, escalations included, has one header Head SHA line.
        body = body.replace(f"\nHead SHA: {head_sha}\n", f"\n{DIFF_ONLY}Head SHA: {head_sha}\n", 1)
    if targeted and not reviewed_nothing:
        scope = "Targeted review. Only selected failure paths were in scope.\n"
        body = body.replace(f"\nHead SHA: {head_sha}\n", f"\n{scope}Head SHA: {head_sha}\n", 1)
    marker = f"<!-- scrutare-run:{run_id} -->"
    sections = []
    if advice:
        sections.append(_advisory_summary(advice))
    if verdict.checks:
        sections.append(checks_summary(verdict))
    if excluded:
        sections.append(excluded_summary(excluded))
    if footer is not None:
        if (not isinstance(footer, str) or not footer.strip() or "\n" in footer
                or re.fullmatch(r"[A-Za-z0-9 ,.():]+", footer) is None):
            raise PostingError("footer: expected one plain summary line")
    tail = (f"{footer}\n\n" if footer is not None else "") + marker
    details = "".join(f"{section}\n\n" for section in sections)
    body = body.removesuffix(marker)
    if not _legacy_unbounded:
        # An escalation repeats inline evidence in the summary. Drop that copy first,
        # keeping the reason, coverage, reviewer targets and delivery marker intact.
        limit = GITHUB_BODY_LIMIT - len(tail)
        if escalated and len(body) + len(details) > limit:
            header, separator, _ = body.partition("\n\nUnresolved findings:\n\n")
            body = (header + separator + f"See `verdict.json` for the full set of {count} "
                    "findings and any unresolved candidates.\n\n")
        if len(body) + len(details) > limit:
            details = (f"Additional details omitted. {len(advice)} advisory findings, "
                       f"{len(verdict.checks)} flagged files, {len(excluded)} excluded files. "
                       "See the saved review artifacts.\n\n")
        if len(body) + len(details) > limit:
            raise PostingError("The review header exceeds GitHub's body limit.")
    body += details + tail
    return ReviewPayload(head_sha, body, event, tuple(comments))


def legacy_summary(payload: ReviewPayload) -> ReviewPayload:
    """The same payload as rendered before the diff-only and comment-approval labels.

    A posting journal started by an earlier version binds those bytes, so a resumed run
    accepts them instead of stranding the delivery.
    """
    body = payload.body.replace(f"\n{DIFF_ONLY}", "\n", 1).replace(
        f"\nVerdict: {COMMENT_APPROVE}\n", "\nVerdict: approve\n", 1)
    return ReviewPayload(payload.head_sha, body, payload.event, payload.comments)
