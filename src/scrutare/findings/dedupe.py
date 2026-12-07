"""Deterministic anchored dedupe that retains every source observation."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from scrutare.config import CATEGORIES, Category
from scrutare.findings.models import Anchor, Finding, FindingError, _text, finding_wire

# How findings were grouped. ``exact`` needs an equal anchor and whitespace-normalized
# problem. ``concurring`` also merges the same claim raised a few lines apart in other words.
# ``concurring_v2`` adds the paraphrase rule for identical anchors. The panel uses it; a
# verdict records which rule grouped it, so replay of an older ``concurring`` run regroups
# by the rule that produced it.
Grouping = Literal["exact", "concurring", "concurring_v2"]
GROUPINGS: tuple[Grouping, ...] = ("exact", "concurring", "concurring_v2")

# Concurring claims sit on the same file and side within this many lines of each other,
CONCURRING_LINE_WINDOW = 3
# one problem's normalized words contain the other's, and they share at least this Jaccard
# similarity. Strict on purpose: a missed merge costs one extra comment, a wrong merge hides
# a defect. Containment means a single swapped word ("user" for "order", "low" for "high",
# "liveness" for "readiness") keeps two claims apart however much else they share.
CONCURRING_SIMILARITY = 0.6
# On an identical anchor (same file, side and line) two independent personas describing the
# same code paraphrase each other, so containment is dropped there: this Jaccard similarity
# alone merges, still without a negation on either side. One swapped word among seven
# content words reaches 0.75 and merges ("captured strategy" against "strategy metadata");
# one among six reaches 0.71 and stays apart, which keeps short claims such as
# "null check on the user lookup result" and "... order lookup result" separate.
PARAPHRASE_SIMILARITY = 0.75
# Words that reverse or qualify a claim: a problem that adds one is a different claim.
_NEGATIONS = frozenset(("not", "no", "never", "without", "miss", "lack", "absent", "cannot",
                        "nor", "unless"))

_STOPWORDS = frozenset((
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "for", "from", "in", "into", "is",
    "it", "its", "of", "on", "or", "so", "that", "the", "this", "to", "was", "when", "which",
    "will", "with",
))


def _normalized_problem(problem: str) -> str:
    return " ".join(problem.split())


def _word(token: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[:-len(suffix)]
    return token


def _words(problem: str) -> frozenset[str]:
    return frozenset(_word(token) for token in re.findall(r"[a-z0-9]+", problem.lower())
                     if token not in _STOPWORDS)


def _negations(problem: str) -> frozenset[str]:
    # Read before stemming: trimming a plural ending turns "unless" into "unles", which the
    # original rule never checked. A contraction ("doesn't", "can't") reads as "not".
    text = re.sub(r"n['\u2019]t\b", " not", problem.lower())
    return frozenset(
        token if token in _NEGATIONS else _word(token)
        for token in re.findall(r"[a-z0-9]+", text)
    ) & _NEGATIONS


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    return len(left & right) / len(left | right)


def concurs(left: tuple[Anchor, str], right: tuple[Anchor, str], *,
            paraphrases: bool = True) -> bool:
    """Whether two anchored problems make the same claim, by a fixed conservative rule.

    Equal anchors with equal normalized problems always concur. Otherwise both anchors
    must share file and side within ``CONCURRING_LINE_WINDOW`` lines, one problem's
    normalized words must contain the other's without adding a negation, and they must
    reach ``CONCURRING_SIMILARITY`` Jaccard similarity. With ``paraphrases`` (the
    ``concurring_v2`` rule) identical anchors also concur at ``PARAPHRASE_SIMILARITY``
    without containment, as long as neither side has a negation the other lacks.
    """
    (left_anchor, left_problem), (right_anchor, right_problem) = left, right
    if (left_anchor == right_anchor
            and _normalized_problem(left_problem) == _normalized_problem(right_problem)):
        return True
    if (left_anchor.file != right_anchor.file or left_anchor.side != right_anchor.side
            or abs(left_anchor.line - right_anchor.line) > CONCURRING_LINE_WINDOW):
        return False
    left_words, right_words = _words(left_problem), _words(right_problem)
    if not left_words or not right_words or (left_words ^ right_words) & _NEGATIONS:
        return False
    if paraphrases and _negations(left_problem) ^ _negations(right_problem):
        # The concurring_v2 guard covers both paths; the recorded concurring rule keeps
        # its original check so replay of earlier verdicts regroups exactly.
        return False
    smaller, larger = sorted((left_words, right_words), key=len)
    if smaller <= larger and _jaccard(smaller, larger) >= CONCURRING_SIMILARITY:
        return True
    return (paraphrases and left_anchor == right_anchor
            and _jaccard(left_words, right_words) >= PARAPHRASE_SIMILARITY)


def _citations(finding: Finding) -> int:
    return 0 if finding.evidence is None else len(finding.evidence.citations)


@dataclass(frozen=True)
class MergedFinding:
    """One anchored problem with immutable, ordered source evidence."""

    anchor: Anchor
    problem: str
    sources: tuple[Finding, ...]
    # The rule the sources were grouped by. Exact groups keep their original strict check;
    # it is validation context, not artifact data, so it never changes equality or bytes.
    grouping: "Grouping" = field(default="exact", compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.anchor, Anchor):
            raise FindingError("anchor: expected an Anchor")
        _text(self.problem, "problem")
        if not isinstance(self.sources, tuple) or not self.sources or any(
            not isinstance(source, Finding) for source in self.sources
        ):
            raise FindingError("sources: expected a nonempty tuple of Finding values")
        if len({source.evidence is None for source in self.sources}) != 1:
            raise FindingError("sources: mixed evidence versions")
        if self.grouping not in GROUPINGS:
            raise FindingError("grouping: expected exact, concurring or concurring_v2")
        if self.grouping == "exact":
            normalized = _normalized_problem(self.problem)
            if any(source.anchor != self.anchor
                   or _normalized_problem(source.problem) != normalized
                   for source in self.sources):
                raise FindingError(
                    "sources: anchors and normalized problems must match the group")
        elif any(not concurs((self.anchor, self.problem), (source.anchor, source.problem),
                             paraphrases=self.grouping == "concurring_v2")
                 for source in self.sources):
            raise FindingError("sources: every source must make the group's claim")

    @property
    def categories(self) -> tuple[Category, ...]:
        """All source categories, ordered by the configuration authority."""
        present = {source.category for source in self.sources}
        return tuple(category for category in CATEGORIES if category in present)

    @property
    def personas(self) -> tuple[str, ...]:
        """Unique caller-owned attribution in first-seen order."""
        return tuple(dict.fromkeys(source.persona for source in self.sources))

    @property
    def reasons(self) -> tuple[str, ...]:
        """Unique unmodified reasons in first-seen order."""
        return tuple(dict.fromkeys(source.reason for source in self.sources))

    def to_dict(self) -> dict[str, object]:
        """Return fresh JSON-compatible artifact data, including every source."""
        return {
            "file": self.anchor.file,
            "line": self.anchor.line,
            "side": self.anchor.side,
            "problem": self.problem,
            "categories": list(self.categories),
            "personas": list(self.personas),
            "reasons": list(self.reasons),
            "sources": [finding_wire(source) for source in self.sources],
        }


def _concurring_groups(findings: tuple[Finding, ...],
                       grouping: Grouping) -> tuple[MergedFinding, ...]:
    # Complete linkage: a finding joins the first group whose every member it concurs with,
    # so no chain of small steps merges two different claims. Sources keep input order;
    # the best-evidenced one (most captured citations, the earliest on a tie) lends the
    # group its anchor and problem. Grouping the flattened result again reproduces it,
    # which replay relies on.
    paraphrases = grouping == "concurring_v2"
    groups: list[list[Finding]] = []
    for finding in findings:
        claim = (finding.anchor, finding.problem)
        for group in groups:
            if all(concurs(claim, (member.anchor, member.problem), paraphrases=paraphrases)
                   for member in group):
                group.append(finding)
                break
        else:
            groups.append([finding])
    merged = []
    for group in groups:
        lead = max(group, key=_citations)
        merged.append(MergedFinding(lead.anchor, lead.problem, tuple(group), grouping))
    return tuple(merged)


def dedupe_findings(findings: Iterable[Finding], *,
                    grouping: Grouping = "exact") -> tuple[MergedFinding, ...]:
    """Group findings in caller order, keeping every input occurrence as source evidence.

    ``exact`` groups equal anchors and whitespace-normalized problems; case, punctuation,
    and wording stay significant. ``concurring`` also merges findings that ``concurs``
    with every other member of their group, led by the best-evidenced source;
    ``concurring_v2`` does the same with the identical-anchor paraphrase rule.
    Equal duplicates and category conflicts survive as sources either way.
    """
    if grouping not in GROUPINGS:
        raise FindingError("grouping: expected exact, concurring or concurring_v2")
    collected = []
    for finding in findings:
        if not isinstance(finding, Finding):
            raise FindingError("findings: expected Finding values")
        collected.append(finding)
    if grouping != "exact":
        return _concurring_groups(tuple(collected), grouping)
    groups: dict[tuple[Anchor, str], list[Finding]] = {}
    for finding in collected:
        key = (finding.anchor, _normalized_problem(finding.problem))
        groups.setdefault(key, []).append(finding)
    return tuple(
        MergedFinding(sources[0].anchor, sources[0].problem, tuple(sources))
        for sources in groups.values()
    )
