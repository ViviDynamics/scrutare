"""Panel reviews merge one claim raised by several personas, conservatively and replayably."""

import json

import pytest

from scrutare.config import VerdictSettings
from scrutare.findings import (
    Anchor,
    Citation,
    EvidenceV2,
    Finding,
    FindingError,
    dedupe_findings,
    derive_verdict,
)
from scrutare.findings.dedupe import MergedFinding, concurs
from scrutare.poster.payload import build_review_payload

SHA = "a" * 40
RUN_ID = "b" * 32


def finding(line, problem, persona, *, category="correctness", reason="Breaks callers",
            file="app.py", side="RIGHT"):
    return Finding(Anchor(file, line, side), category, problem, reason, persona)


def test_same_claim_on_adjacent_lines_merges_and_credits_every_persona():
    groups = dedupe_findings([
        finding(233, "Missing null check on the user lookup result", "senior-dev"),
        finding(234, "Missing null check on user lookup results", "junior-dev",
                reason="A missing user crashes the request handler"),
        finding(236, "missing NULL check on the user lookup result.", "devops"),
    ], grouping="concurring")
    assert len(groups) == 1
    group = groups[0]
    # Without citations the earliest source leads; every source keeps input order.
    assert (group.anchor, group.problem) == (Anchor("app.py", 233),
                                             "Missing null check on the user lookup result")
    assert group.personas == ("senior-dev", "junior-dev", "devops")


def test_the_source_with_the_most_citations_leads():
    def evidenced(line, persona, citations):
        cite = Citation("head", "c" * 40, "app.py", 1, 2, "d" * 64, "valid")
        return Finding(Anchor("app.py", line), "correctness",
                       "Missing null check on the user lookup result", "Crashes", persona,
                       EvidenceV2("t", (), "e", "o", "i", (cite,) * citations), f"id-{persona}")

    groups = dedupe_findings([evidenced(10, "a", 1), evidenced(12, "b", 2),
                              evidenced(11, "c", 2)], grouping="concurring")
    assert len(groups) == 1
    assert groups[0].anchor == Anchor("app.py", 12)
    assert [source.persona for source in groups[0].sources] == ["a", "b", "c"]


@pytest.mark.parametrize("left,right", [
    ("Missing null check on the user lookup result",
     "Missing null check on the order lookup result"),
    ("Worker memory limit is too low", "Worker memory limit is too high"),
    ("Missing liveness probe on the API container",
     "Missing readiness probe on the API container"),
    ("Missing authorization check on read endpoint",
     "Missing authorization check on delete endpoint"),
    ("Input is validated before use", "Input is not validated before use"),
    ("Null check on the lookup result", "Missing null check on the lookup result"),
])
def test_a_swapped_or_negating_word_keeps_two_claims_apart(left, right):
    groups = dedupe_findings([finding(10, left, "a"), finding(11, right, "b")],
                             grouping="concurring")
    assert len(groups) == 2


def test_a_claim_that_only_adds_detail_concurs():
    groups = dedupe_findings([
        finding(10, "Token is logged in plain text", "a"),
        finding(11, "Token logged in plain text by the request logger", "b"),
    ], grouping="concurring")
    assert len(groups) == 1


def test_distinct_defects_at_the_same_spot_stay_separate():
    groups = dedupe_findings([
        finding(10, "SQL injection through the unescaped name parameter", "security",
                category="security"),
        finding(10, "Unescaped name breaks the HTML rendering", "junior-dev"),
        finding(11, "Off by one error in the pagination loop", "senior-dev"),
    ], grouping="concurring")
    assert len(groups) == 3


@pytest.mark.parametrize("other", [
    finding(14, "Missing null check on the user lookup result", "b"),
    finding(10, "Missing null check on the user lookup result", "b", file="other.py"),
    finding(10, "Missing null check on the user lookup result", "b", side="LEFT"),
])
def test_line_window_file_and_side_bound_a_merge(other):
    first = finding(10, "Missing null check on the user lookup result", "a")
    assert len(dedupe_findings([first, other], grouping="concurring")) == 2


def test_window_is_three_lines():
    first = finding(10, "Missing null check on the user lookup result", "a")
    near = finding(13, "Missing null check on the user lookup result", "b")
    assert concurs((first.anchor, first.problem), (near.anchor, near.problem))


def test_complete_linkage_never_chains_two_different_claims():
    a = finding(10, "cache key ignores tenant identifier", "a")
    b = finding(10, "cache key ignores tenant identifier and locale", "b")
    c = finding(10, "cache key ignores tenant locale", "c")
    assert concurs((a.anchor, a.problem), (b.anchor, b.problem))
    assert concurs((b.anchor, b.problem), (c.anchor, c.problem))
    assert not concurs((a.anchor, a.problem), (c.anchor, c.problem))
    groups = dedupe_findings([a, b, c], grouping="concurring")
    assert [[s.persona for s in g.sources] for g in groups] == [["a", "b"], ["c"]]


def test_regrouping_the_flattened_result_reproduces_it():
    findings = [
        finding(5, "Retry loop never sleeps between attempts", "a", reason="x"),
        finding(40, "Token is logged in plain text", "b", category="security"),
        finding(6, "retry loop never sleeps between attempts", "c", reason="longer reason"),
        finding(41, "token logged in plain text", "d", category="security", reason="longest one"),
        finding(5, "Retry loop never sleeps between attempts", "e", reason="x"),
    ]
    groups = dedupe_findings(findings, grouping="concurring")
    flattened = [source for group in groups for source in group.sources]
    assert dedupe_findings(flattened, grouping="concurring") == groups


def test_exact_grouping_is_unchanged():
    findings = [finding(1, "Wrong result", "a"), finding(2, "Wrong result", "b")]
    assert len(dedupe_findings(findings)) == 2
    with pytest.raises(FindingError, match="grouping"):
        dedupe_findings(findings, grouping="fuzzy")  # type: ignore[arg-type]


def test_merged_group_rejects_a_source_making_another_claim():
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(Anchor("app.py", 1), "Wrong result", (
            finding(1, "Wrong result", "a"), finding(2, "Unrelated leak of secrets", "b")),
            "concurring")


def test_exact_groups_keep_their_strict_check():
    sources = (finding(1, "Wrong result", "a"), finding(2, "Wrong result", "b"))
    assert MergedFinding(Anchor("app.py", 1), "Wrong result", sources, "concurring")
    with pytest.raises(FindingError, match="anchors"):
        MergedFinding(Anchor("app.py", 1), "Wrong result", sources)


def test_merged_findings_count_once_and_the_comment_names_who_raised_it():
    groups = dedupe_findings([
        finding(1, "Missing null check on the user lookup result", "senior-dev"),
        finding(2, "Missing null check on user lookup results", "devops"),
    ], grouping="concurring")
    verdict = derive_verdict(groups, VerdictSettings(), grouping="concurring")
    diff = ("diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
            "@@ -0,0 +1,2 @@\n+one\n+two\n")
    payload = build_review_payload(verdict, diff, head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id=RUN_ID)
    assert "Findings: 1\n" in payload.body
    assert len(payload.comments) == 1
    body = payload.comments[0].body
    assert "Raised by:\n\n> senior\\-dev, devops" in body
    # The concurring wording and location stay visible beside the primary problem.
    assert "Source problem:\n\n> Missing null check on user lookup results" in body
    assert "Source line: 2 (RIGHT)" in body
    assert json.loads(verdict.to_bytes())["grouping"] == "concurring"
    assert "grouping" not in json.loads(derive_verdict(groups, VerdictSettings()).to_bytes())


def test_an_exact_verdict_renders_the_bytes_it_always_did():
    # A posting journal started by an earlier version binds those comment bytes.
    groups = dedupe_findings([finding(1, "Wrong result", "senior-dev"),
                              finding(1, "Wrong  result", "devops")])
    verdict = derive_verdict(groups, VerdictSettings())
    diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -0,0 +1,1 @@\n+one\n"
    body = build_review_payload(verdict, diff, head_sha=SHA, strategy="panel",
                                post_mode="review", run_id=RUN_ID).comments[0].body
    assert "Raised by" not in body and "Source problem" not in body


def test_replay_reproduces_a_concurring_verdict(tmp_path):
    from scrutare.replay import replay_run

    groups = dedupe_findings([
        finding(1, "Missing null check on the user lookup result", "senior-dev"),
        finding(2, "Missing null check on user lookup results", "devops", reason="longer one"),
    ], grouping="concurring")
    original = derive_verdict(groups, VerdictSettings(), grouping="concurring")
    (tmp_path / "findings.json").write_text(json.dumps([g.to_dict() for g in groups]))
    (tmp_path / "config.json").write_text(json.dumps({
        "strategy": "panel", "rounds": {"max": 3}, "verdict": {
            "blocking_categories": list(VerdictSettings().blocking_categories),
            "advisory_categories": list(VerdictSettings().advisory_categories)}}))
    (tmp_path / "verdict.json").write_bytes(original.to_bytes())
    result = replay_run(tmp_path)
    assert result.saved_identical is True
    assert result.verdict.to_bytes() == original.to_bytes()
