"""Inline comments land on the defect line, never on a blank line of the diff."""

from hashlib import sha256

import pytest

from scrutare.config import VerdictSettings
from scrutare.findings import Anchor, Finding, dedupe_findings, derive_verdict, parse_diff
from scrutare.findings.anchors import diff_line_text
from scrutare.findings.models import Citation, EvidenceV2

SHA = "a" * 40
RUN_ID = "0123456789abcdef0123456789abcdef"
# RIGHT lines: 1 "def f():", 2 "", 3 "   ", 4 "    return 1", 5 "", 6 "x = 2".
DIFF = (
    "diff --git a/main.py b/main.py\n"
    "--- a/main.py\n"
    "+++ b/main.py\n"
    "@@ -1,3 +1,6 @@\n"
    " def f():\n"
    "+\n"
    "+   \r\n"
    "-    return 0\n"
    "+    return 1\n"
    " \n"
    "+x = 2\n"
)


def citation(start, end, side="head", path="main.py"):
    return Citation(side, "b" * 40, path, start, end, "c" * 64, validation="valid")


def finding(line, *citations, side="RIGHT"):
    evidence = EvidenceV2("Call f", ("none",), "0", "1", "Wrong value",
                          tuple(citations)) if citations else None
    return Finding(Anchor("main.py", line, side), "correctness", "Wrong result",
                   "Breaks callers", "senior-dev", evidence,
                   "c0001" if citations else None)


def payload(*sources, **changes):
    from scrutare.poster import build_review_payload

    verdict = derive_verdict(dedupe_findings(sources), VerdictSettings())
    return build_review_payload(verdict, DIFF, **{
        "head_sha": SHA, "strategy": "panel", "post_mode": "review", "run_id": RUN_ID,
        **changes,
    })


def test_line_text_covers_exactly_the_anchorable_lines():
    text = diff_line_text(DIFF)
    assert set(text) == parse_diff(DIFF)
    assert text[Anchor("main.py", 1, "RIGHT")] == "def f():"
    assert text[Anchor("main.py", 2, "RIGHT")] == ""
    assert text[Anchor("main.py", 3, "RIGHT")] == "   "
    assert text[Anchor("main.py", 2, "LEFT")] == "    return 0"
    assert text[Anchor("main.py", 4, "RIGHT")] == "    return 1"


@pytest.mark.parametrize("line,cited,expected", [
    (2, (1, 4), 1),   # nearest nonblank wins; 1 is one away, 4 is two away
    (3, (2, 4), 4),   # whitespace-only counts as blank
    (5, (4, 6), 6),   # a tie prefers the later line
    (2, (2, 4), 4),   # never outside the citation that contains the anchor
    (4, (1, 6), 4),   # a nonblank anchor never moves
])
def test_blank_anchor_moves_to_the_nearest_nonblank_cited_line(line, cited, expected):
    result = payload(finding(line, citation(*cited)))
    assert [comment.anchor for comment in result.comments] == [
        Anchor("main.py", expected, "RIGHT")]


@pytest.mark.parametrize("citations", [
    (),                                   # v1: no cited range
    (citation(3, 6),),                    # range does not contain the anchor
    (citation(1, 4, side="base"),),       # other side
    (citation(1, 4, path="other.py"),),   # other file
    (citation(2, 3),),                    # range holds only blank lines
])
def test_blank_anchor_without_a_usable_cited_line_stays(citations):
    result = payload(finding(2, *citations))
    assert [comment.anchor for comment in result.comments] == [Anchor("main.py", 2, "RIGHT")]


def test_moved_anchor_is_used_for_existing_threads():
    (comment,) = payload(finding(2, citation(1, 4))).comments
    digest = sha256(comment.body.encode("utf-8")).hexdigest()
    again = payload(finding(2, citation(1, 4)),
                    existing_threads=frozenset({(Anchor("main.py", 1, "RIGHT"), digest)}))
    assert again.comments == ()
    stale = payload(finding(2, citation(1, 4)),
                    existing_threads=frozenset({(Anchor("main.py", 2, "RIGHT"), digest)}))
    assert [c.anchor for c in stale.comments] == [Anchor("main.py", 1, "RIGHT")]


def test_relocation_can_be_turned_off_for_reply_threads():
    result = payload(finding(2, citation(1, 4)), relocate_blank=False)
    assert [comment.anchor for comment in result.comments] == [Anchor("main.py", 2, "RIGHT")]


@pytest.mark.parametrize("value", [None, 0, "no"])
def test_relocate_blank_must_be_a_boolean(value):
    from scrutare.poster import PostingError

    with pytest.raises(PostingError):
        payload(finding(2, citation(1, 4)), relocate_blank=value)
