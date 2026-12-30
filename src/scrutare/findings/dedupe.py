"""Deterministic anchored dedupe that retains every source observation."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from scrutare.config import CATEGORIES, Category
from scrutare.findings.models import Anchor, Finding, FindingError, _text, finding_wire

# How findings were grouped. ``exact`` needs an equal anchor and whitespace-normalized
# problem. ``concurring`` also merges the same claim raised a few lines apart in other words.
# ``concurring_v2`` adds the paraphrase rule for identical anchors. ``concurring_v3`` adds the
# opposite-claim guard (polarity pairs, differing numbers, wider negations, normalized
# contractions). ``concurring_v4`` also merges one claim anchored on different lines or
# files when the evidence links the anchors (see findings_concur). ``concurring_v5`` also
# guards comparison operators. A verdict records its rule so older runs replay unchanged.
Grouping = Literal["exact", "concurring", "concurring_v2", "concurring_v3", "concurring_v4",
                   "concurring_v5"]
GROUPINGS: tuple[Grouping, ...] = ("exact", "concurring", "concurring_v2", "concurring_v3",
                                   "concurring_v4", "concurring_v5")
PANEL_GROUPING: Grouping = "concurring_v5"
_CONCURRING: tuple[Grouping, ...] = GROUPINGS[1:]
_EVIDENCE_LINKS: tuple[Grouping, ...] = ("concurring_v4", "concurring_v5")

# Concurring claims sit on the same file and side within this many lines of each other,
CONCURRING_LINE_WINDOW = 3
# one problem's normalized words contain the other's, and they share at least this Jaccard
# similarity. Strict on purpose: a missed merge costs one extra comment, a wrong merge hides
# a defect. Containment means a single swapped word ("user" for "order", "liveness" for
# "readiness") keeps two claims apart when the anchors differ.
CONCURRING_SIMILARITY = 0.6
# On an identical anchor (same file, side and line) two independent personas describing the
# same code paraphrase each other, so containment is dropped there: this Jaccard similarity
# alone merges, still without a negation on either side. One swapped word among seven
# content words reaches 0.75 and merges ("captured strategy" against "strategy metadata");
# one among six reaches 0.71 and stays apart, which keeps short claims such as
# "null check on the user lookup result" and "... order lookup result" separate. Jaccard
# alone cannot tell a claim from its opposite ("released before" against "released after"
# shares every other word), so ``concurring_v3`` also refuses opposed pairs; see _opposed.
PARAPHRASE_SIMILARITY = 0.75
# A citation links two anchors only when it spans fewer lines than this (endpoints
# inclusive): a citation of a long file or function would link every claim in it.
LINKED_CITATION_SPAN = 40
# Words that reverse or qualify a claim: a problem that adds one is a different claim.
_NEGATIONS = frozenset(("not", "no", "never", "without", "miss", "lack", "absent", "cannot",
                        "nor", "unless"))

# concurring_v3 negations, compared after _negation_token: "missing" and "misses" read as
# "miss", "fails" and "failed" as "fail", and every contraction as "not".
# A hyphenated "non-" splits off as its own token ("non-nullable" reads as "non nullable"),
# so a standalone "non" is a negation too.
_NEGATIONS_V3 = frozenset(("not", "no", "never", "without", "miss", "lack", "absent", "nor",
                           "unless", "neither", "none", "nobody", "nothing", "nowhere",
                           "fail", "non"))
# Contractions with or without the apostrophe, as concurring_v3 reads them, so "can't",
# "cant" and "cannot" are one claim. A curly apostrophe counts as a straight one.
_CONTRACTIONS = {
    "can't": "can not", "cant": "can not", "cannot": "can not", "won't": "will not",
    "wont": "will not", "shan't": "shall not", "ain't": "is not",
}
_CONTRACTED = ("do", "does", "did", "is", "are", "was", "were", "has", "have", "had",
               "should", "would", "could", "must", "need", "might")
_CONTRACTIONS.update({f"{verb}n't": f"{verb} not" for verb in _CONTRACTED})
_CONTRACTIONS.update({f"{verb}nt": f"{verb} not" for verb in _CONTRACTED})
# Words whose swap turns a claim into its opposite. A pair of problems whose differing words
# hold one side on the left and the other on the right is not one claim. Compared with
# every regular ending (_inflections), so "enables", "enabled" and "enabling" all read as
# "enable", and with the irregular forms listed in _IRREGULAR ("written", "hidden").
_POLARITY_PAIRS = (
    ("before", "after"), ("low", "high"), ("lower", "higher"), ("lowest", "highest"),
    ("min", "max"), ("minimum", "maximum"), ("enable", "disable"), ("allow", "deny"),
    ("allow", "block"), ("allow", "forbid"), ("accept", "reject"), ("add", "remove"),
    ("open", "close"), ("start", "stop"), ("begin", "end"), ("all", "none"),
    ("all", "some"), ("every", "none"), ("any", "none"), ("always", "never"),
    ("always", "sometimes"), ("either", "neither"), ("both", "neither"),
    ("include", "exclude"), ("inclusive", "exclusive"), ("increase", "decrease"),
    ("increment", "decrement"), ("more", "less"), ("more", "fewer"), ("many", "few"),
    ("long", "short"), ("longer", "shorter"), ("early", "late"), ("earlier", "later"),
    ("first", "last"), ("upper", "lower"), ("inside", "outside"), ("inner", "outer"),
    ("true", "false"), ("success", "failure"), ("succeed", "fail"), ("grant", "revoke"),
    ("encode", "decode"), ("encrypt", "decrypt"), ("serialize", "deserialize"),
    ("show", "hide"), ("on", "off"), ("up", "down"), ("push", "pop"), ("read", "write"),
    ("input", "output"), ("upload", "download"), ("public", "private"),
    ("ascending", "descending"), ("positive", "negative"), ("empty", "full"),
    ("sync", "async"), ("synchronous", "asynchronous"), ("strict", "lenient"),
    ("over", "under"), ("above", "below"), ("greater", "less"), ("greater", "lesser"),
    ("greater", "smaller"), ("larger", "smaller"), ("bigger", "smaller"),
)
# Irregular forms of the polarity words above, which _inflections cannot derive.
_IRREGULAR = {
    "write": ("wrote", "written"), "hide": ("hid", "hidden"), "forbid": ("forbade", "forbidden"),
    "show": ("shown",), "begin": ("began", "begun"),
}
# A word and the same word behind one of these prefixes are opposites: escaped/unescaped,
# valid/invalid, secure/insecure, allowed/disallowed, mutable/immutable.
# Each prefix carries the shortest root it applies to, so "inline" against "line" or
# "import" against "port" is not read as a negation.
_NEGATING_PREFIXES = (("un", 3), ("dis", 4), ("non", 4), ("in", 5), ("im", 5), ("ir", 5),
                      ("il", 5))
# A number keeps its sign when the minus stands alone ("-30" against "30"), not inside a
# word such as "utf-8".
_NUMBER = re.compile(r"(?:(?<![a-z0-9])-)?[0-9]+(?:\.[0-9]+)?")
# Keep order and multiplicity: "uses < instead of >" reverses "uses > instead of <".
_COMPARISON = re.compile(r"[!=]==?|[<>]=?|[≤≥≠]")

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


def _expanded(problem: str) -> str:
    # concurring_v3 reads every contraction as its words, so "can't", "cant" and "cannot"
    # all become "can not" and "doesnt" becomes "does not".
    text = problem.lower().replace("\u2019", "'")
    return re.sub(r"[a-z]+(?:'[a-z]+)?",
                  lambda match: _CONTRACTIONS.get(match.group(0), match.group(0)), text)


def _negation_token(token: str) -> str:
    return token if token in _NEGATIONS_V3 else _word(token)


def _negations_v3(problem: str) -> frozenset[str]:
    return frozenset(_negation_token(token)
                     for token in re.findall(r"[a-z0-9]+", _expanded(problem))) & _NEGATIONS_V3


def _root(token: str) -> str:
    # Coarser than _word, for negating prefixes only: "escape", "escaped" and "escaping"
    # share one root, so "unescaped" against "escaping" still reads as opposed.
    for suffix in ("ing", "ed", "es", "s", "e"):
        if len(token) > len(suffix) + 2 and token.endswith(suffix):
            return token[:-len(suffix)]
    return token


def _inflections(word: str) -> frozenset[str]:
    # Every ending a polarity word takes, so "denies", "denied", "stopped" and "closing"
    # read as the word itself. Forms that never occur in English are harmless.
    stems = {word, word[:-1]} if word.endswith("e") else {word}
    if len(word) > 2 and word[-1] not in "aeiouwxy" and word[-2] in "aeiou":
        stems.add(word + word[-1])  # stop: stopped, stopping
    forms = {word, word + "s", word + "es", word + "d"}
    forms |= {stem + suffix for stem in stems for suffix in ("ed", "ing")}
    if len(word) > 2 and word.endswith("y") and word[-2] not in "aeiou":
        forms |= {word[:-1] + "ies", word[:-1] + "ied"}  # deny: denies, denied
    forms.update(_IRREGULAR.get(word, ()))  # write: wrote, written
    return frozenset(forms)


# Each inflected form maps to the words it can stand for; a pair of problems is opposed
# when a word only one side has and a word only the other has form a polarity pair.
def _polar_forms() -> dict[str, frozenset[str]]:
    forms: dict[str, frozenset[str]] = {}
    for word in {word for pair in _POLARITY_PAIRS for word in pair}:
        for form in _inflections(word):
            forms[form] = forms.get(form, frozenset()) | {word}
    return forms


_POLAR_FORMS = _polar_forms()
_POLAR = frozenset(_POLARITY_PAIRS) | frozenset((right, left) for left, right in _POLARITY_PAIRS)


def _polar(left: str, right: str) -> bool:
    return any((first, second) in _POLAR for first in _POLAR_FORMS.get(left, ())
               for second in _POLAR_FORMS.get(right, ()))


def _prefixed_opposite(left: str, right: str) -> bool:
    # Strip the prefix from the whole word before trimming endings, then compare with the
    # other word as written or by root: "unused" is "un" + "used", although _root trims
    # "unused" to "unus" and leaves "used" whole.
    for prefixed, other in ((left, right), (right, left)):
        for prefix, minimum in _NEGATING_PREFIXES:
            base = prefixed[len(prefix):]
            if (prefixed.startswith(prefix) and len(base) >= minimum
                    and (base == other or _root(base) == _root(other))):
                return True
    return False


def _opposed(left_problem: str, right_problem: str, *, grouping: Grouping = PANEL_GROUPING) -> bool:
    """Whether two problems differ by a word that reverses the claim (concurring_v3).

    A negation on one side only, differing numbers ("30 seconds" against "300 seconds"),
    a known polarity pair (before/after, low/high, enable/disable) or a word against itself
    behind a negating prefix (escaped/unescaped, valid/invalid).
    """
    if grouping == "concurring_v5" and (
            _COMPARISON.findall(left_problem) != _COMPARISON.findall(right_problem)):
        return True
    if _negations_v3(left_problem) ^ _negations_v3(right_problem):
        return True
    left_text, right_text = _expanded(left_problem), _expanded(right_problem)
    left_numbers = set(_NUMBER.findall(left_text))
    right_numbers = set(_NUMBER.findall(right_text))
    if left_numbers and right_numbers and left_numbers != right_numbers:
        return True
    left_only = set(re.findall(r"[a-z0-9]+", left_text))
    right_only = set(re.findall(r"[a-z0-9]+", right_text))
    left_only, right_only = left_only - right_only, right_only - left_only
    if any(_polar(left, right) for left in left_only for right in right_only):
        return True
    return any(_prefixed_opposite(left, right) for left in left_only for right in right_only)


def _jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    return len(left & right) / len(left | right)


def concurs(left: tuple[Anchor, str], right: tuple[Anchor, str], *,
            grouping: Grouping = PANEL_GROUPING) -> bool:
    """Whether two anchored problems make the same claim, by a fixed conservative rule.

    Equal anchors with equal normalized problems always concur. Otherwise both anchors
    must share file and side within ``CONCURRING_LINE_WINDOW`` lines, one problem's
    normalized words must contain the other's without adding a negation, and they must
    reach ``CONCURRING_SIMILARITY`` Jaccard similarity. From ``concurring_v2`` identical
    anchors also concur at ``PARAPHRASE_SIMILARITY`` without containment, as long as
    neither side has a negation the other lacks. ``concurring_v3`` reads contractions as
    their words and also refuses opposed claims on either path (see ``_opposed``).
    ``grouping`` names the recorded rule, so a saved verdict regroups exactly.
    """
    if grouping not in _CONCURRING:
        raise FindingError("grouping: expected a concurring rule")
    (left_anchor, left_problem), (right_anchor, right_problem) = left, right
    if (left_anchor == right_anchor
            and _normalized_problem(left_problem) == _normalized_problem(right_problem)):
        return True
    if (left_anchor.file != right_anchor.file or left_anchor.side != right_anchor.side
            or abs(left_anchor.line - right_anchor.line) > CONCURRING_LINE_WINDOW):
        return False
    if grouping == "concurring_v3" or grouping in _EVIDENCE_LINKS:
        left_words, right_words = _words(_expanded(left_problem)), _words(_expanded(right_problem))
        if not left_words or not right_words or _opposed(
                left_problem, right_problem, grouping=grouping):
            return False
    else:
        # The recorded concurring and concurring_v2 rules stay exactly as they were, so
        # replay of their verdicts regroups byte for byte.
        left_words, right_words = _words(left_problem), _words(right_problem)
        if not left_words or not right_words or (left_words ^ right_words) & _NEGATIONS:
            return False
        if grouping == "concurring_v2" and _negations(left_problem) ^ _negations(right_problem):
            return False
    smaller, larger = sorted((left_words, right_words), key=len)
    if smaller <= larger and _jaccard(smaller, larger) >= CONCURRING_SIMILARITY:
        return True
    return (grouping != "concurring" and left_anchor == right_anchor
            and _jaccard(left_words, right_words) >= PARAPHRASE_SIMILARITY)


def _cited_ranges(finding: Finding) -> tuple[tuple[str, str, int, int], ...]:
    # (path, anchor side, first line, last line) of every citation that can link anchors:
    # mechanically refuted citations and long spans never do.
    if finding.evidence is None:
        return ()
    return tuple(
        (citation.path, "RIGHT" if citation.side == "head" else "LEFT",
         citation.start_line, citation.end_line)
        for citation in finding.evidence.citations
        if citation.validation != "unsupported"
        and citation.end_line - citation.start_line + 1 < LINKED_CITATION_SPAN
    )


def evidence_linked(left: Finding, right: Finding) -> bool:
    """Whether the findings' v2 citations tie their anchors to the same code.

    Either one finding cites a range that contains the other's anchor (same file and
    side), or every citation of each finding overlaps a citation of the other (same file
    and side). One overlapping pair is not enough: two call sites that both cite the
    helper they call, each also citing its own lines, are two defects. Citing the same
    file in disjoint places is no link either.
    """
    left_ranges, right_ranges = _cited_ranges(left), _cited_ranges(right)
    for ranges, anchor in ((left_ranges, right.anchor), (right_ranges, left.anchor)):
        if any(path == anchor.file and side == anchor.side and start <= anchor.line <= end
               for path, side, start, end in ranges):
            return True
    # A long citation can link nothing but still counts as evidence the other side lacks,
    # so a finding with one never links through overlap.
    if (not left_ranges or len(left_ranges) != _unrefuted(left)
            or len(right_ranges) != _unrefuted(right)):
        return False
    return (_all_overlap(left_ranges, right_ranges)
            and _all_overlap(right_ranges, left_ranges))


def _unrefuted(finding: Finding) -> int:
    if finding.evidence is None:
        return 0
    return sum(citation.validation != "unsupported" for citation in finding.evidence.citations)


def _all_overlap(ranges: tuple[tuple[str, str, int, int], ...],
                 others: tuple[tuple[str, str, int, int], ...]) -> bool:
    # Every range overlaps some range of the other finding in the same file and side.
    return all(
        any(path == other_path and side == other_side and start <= other_end
            and other_start <= end
            for other_path, other_side, other_start, other_end in others)
        for path, side, start, end in ranges
    )


def _contains_claim(left_problem: str, right_problem: str, grouping: Grouping) -> bool:
    # The concurring_v3 containment rule without its anchor window: one problem's words
    # contain the other's at CONCURRING_SIMILARITY, and neither is the other's opposite.
    left_words, right_words = _words(_expanded(left_problem)), _words(_expanded(right_problem))
    if not left_words or not right_words or _opposed(
            left_problem, right_problem, grouping=grouping):
        return False
    smaller, larger = sorted((left_words, right_words), key=len)
    return smaller <= larger and _jaccard(smaller, larger) >= CONCURRING_SIMILARITY


def findings_concur(left: Finding, right: Finding, *,
                    grouping: Grouping = PANEL_GROUPING) -> bool:
    """Whether two findings make the same claim under the recorded rule.

    Every rule first compares the anchored problems with ``concurs``. Rules v4 and v5
    also merge two findings on the same side whose anchors are farther apart, even in
    different files, when ``evidence_linked`` ties them and one problem's words contain
    the other's (the containment rule, opposite-claim guard included). The looser
    paraphrase rule stays for identical anchors only.
    """
    if concurs((left.anchor, left.problem), (right.anchor, right.problem), grouping=grouping):
        return True
    return (grouping in _EVIDENCE_LINKS and left.anchor.side == right.anchor.side
            and evidence_linked(left, right)
            and _contains_claim(left.problem, right.problem, grouping))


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
            raise FindingError("grouping: expected exact or a concurring rule")
        if self.grouping == "exact":
            normalized = _normalized_problem(self.problem)
            if any(source.anchor != self.anchor
                   or _normalized_problem(source.problem) != normalized
                   for source in self.sources):
                raise FindingError(
                    "sources: anchors and normalized problems must match the group")
        elif self.grouping in _EVIDENCE_LINKS:
            # Evidence links sources, so the lead source itself stands for the group.
            lead = next((source for source in self.sources if source.anchor == self.anchor
                         and source.problem == self.problem), None)
            if lead is None or any(not findings_concur(lead, source, grouping=self.grouping)
                                   for source in self.sources):
                raise FindingError("sources: every source must make the group's claim")
        elif any(not concurs((self.anchor, self.problem), (source.anchor, source.problem),
                             grouping=self.grouping)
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
    groups: list[list[Finding]] = []
    for finding in findings:
        for group in groups:
            if all(findings_concur(finding, member, grouping=grouping) for member in group):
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
    ``concurring_v2`` does the same with the identical-anchor paraphrase rule, and
    ``concurring_v3`` adds the opposite-claim guard, and ``concurring_v4`` merges claims
    on evidence-linked anchors (see ``findings_concur``). ``concurring_v5`` also requires
    matching sequences of comparison operators on both paths.
    Equal duplicates and category conflicts survive as sources either way.
    """
    if grouping not in GROUPINGS:
        raise FindingError("grouping: expected exact or a concurring rule")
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
