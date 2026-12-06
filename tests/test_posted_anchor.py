"""Inline comments land on the defect line, never on a blank line of the diff."""

import json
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


def test_left_anchor_in_a_renamed_file_matches_its_base_path_citation():
    from scrutare.poster import build_review_payload

    renamed = (
        "diff --git a/old.py b/new.py\n"
        "similarity index 50%\n"
        "rename from old.py\n"
        "rename to new.py\n"
        "--- a/old.py\n"
        "+++ b/new.py\n"
        "@@ -1,3 +1,1 @@\n"
        "-first\n"
        "-\n"
        "-third\n"
        "+only\n"
    )
    source = Finding(Anchor("new.py", 2, "LEFT"), "correctness", "Dropped", "Lost lines",
                     "senior-dev", EvidenceV2("Load", (), "a", "b", "c", (
                         Citation("base", "b" * 40, "old.py", 2, 3, "c" * 64,
                                  validation="valid"),)), "c0003")
    verdict = derive_verdict(dedupe_findings([source]), VerdictSettings())
    result = build_review_payload(verdict, renamed, head_sha=SHA, strategy="panel",
                                  post_mode="review", run_id=RUN_ID)
    assert [comment.anchor for comment in result.comments] == [Anchor("new.py", 3, "LEFT")]


def _run(tmp_path, comments=None):
    if comments is not None:
        (tmp_path / "posting.json").write_text("{}")
        (tmp_path / "review-payload.json").write_text(json.dumps({"comments": [
            {"path": "main.py", "line": line, "side": "RIGHT", "body": "x"}
            for line in comments]}))
    return tmp_path


PLAIN = b"models: {default: {model: m}}\n"
REPLIES = b"models: {default: {model: m}}\nstrategy: iterative\nreplies: {enabled: true}\n"


@pytest.mark.parametrize("raw,comments,expected", [
    (PLAIN, None, True),      # a fresh run relocates
    (PLAIN, [2], False),      # a journal from before relocation keeps its bound anchors
    (PLAIN, [1], True),       # a journal that already relocated keeps relocating
    (REPLIES, None, False),   # reply threads keep original anchors
])
def test_poster_relocation_policy_follows_the_saved_journal(tmp_path, raw, comments, expected):
    from scrutare.config import parse_config
    from scrutare.poster.posting import _relocates

    verdict = derive_verdict(dedupe_findings([finding(2, citation(1, 4))]), VerdictSettings())
    assert _relocates(_run(tmp_path, comments), parse_config(raw), verdict) is expected


def test_relocation_onto_another_findings_anchor_is_still_recognized(tmp_path):
    from scrutare.config import parse_config
    from scrutare.poster.posting import _relocates

    other = Finding(Anchor("main.py", 1), "correctness", "Other problem", "Elsewhere",
                    "security", EvidenceV2("Call f", (), "a", "b", "c", (citation(1, 1),)),
                    "c0002")
    sources = [finding(2, citation(1, 4)), other]
    verdict = derive_verdict(dedupe_findings(sources), VerdictSettings())
    posted = [comment.anchor.line for comment in payload(*sources).comments]
    assert posted == [1, 1]  # the blank-line comment moved onto the other finding's line
    assert _relocates(_run(tmp_path, posted), parse_config(PLAIN), verdict) is True
    legacy = [group.anchor.line for group in verdict.findings]
    assert _relocates(_run(tmp_path, legacy), parse_config(PLAIN), verdict) is False


def test_a_concurring_group_on_a_blank_line_moves_to_its_cited_line():
    from dataclasses import replace

    from scrutare.poster import build_review_payload

    lead = finding(2, citation(2, 4))
    other = replace(finding(4, citation(4, 4)), persona="devops",
                    candidate_id="c0002", problem="Wrong result returned")
    groups = dedupe_findings([lead, other], grouping="concurring")
    assert len(groups) == 1 and groups[0].anchor == Anchor("main.py", 2, "RIGHT")
    verdict = derive_verdict(groups, VerdictSettings(), grouping="concurring")
    posted = build_review_payload(verdict, DIFF, head_sha=SHA, strategy="panel",
                                  post_mode="review", run_id=RUN_ID)
    comment, = posted.comments
    assert comment.anchor == Anchor("main.py", 4, "RIGHT")
    assert "Raised by:" in comment.body and "Source line: 4 (RIGHT)" in comment.body
    # The artifacts keep the lead's original anchor.
    assert json.loads(verdict.to_bytes())["findings"][0]["line"] == 2
