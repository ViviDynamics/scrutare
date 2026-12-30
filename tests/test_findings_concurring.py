"""Panel reviews merge one claim raised by several personas, conservatively and replayably."""

import hashlib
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
from scrutare.findings.dedupe import MergedFinding, concurs, evidence_linked, findings_concur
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


# Identical anchors (#174): two personas describing the same code paraphrase each other.
PARAPHRASE = ("Reject null operator defaults when the captured strategy is absent",
              "Reject null operator-default metadata when strategy is absent")


def test_a_paraphrase_on_an_identical_anchor_merges():
    left = finding(219, PARAPHRASE[0], "security")
    right = finding(219, PARAPHRASE[1], "senior-dev")
    # Neither problem's words contain the other's, so the containment rule alone keeps them
    # apart; the identical anchor lets Jaccard similarity alone merge them.
    assert concurs((left.anchor, left.problem), (right.anchor, right.problem))
    groups = dedupe_findings([left, right], grouping="concurring_v2")
    assert len(groups) == 1
    assert groups[0].personas == ("security", "senior-dev")
    assert groups[0].grouping == "concurring_v2"


def test_a_paraphrase_a_line_apart_still_needs_containment():
    groups = dedupe_findings([finding(219, PARAPHRASE[0], "a"), finding(218, PARAPHRASE[1], "b")],
                             grouping="concurring_v2")
    assert len(groups) == 2


def test_the_recorded_concurring_rule_keeps_its_original_behavior():
    # Replay of a verdict recorded as ``concurring`` must regroup exactly as it was grouped.
    left, right = finding(219, PARAPHRASE[0], "a"), finding(219, PARAPHRASE[1], "b")
    assert not concurs((left.anchor, left.problem), (right.anchor, right.problem),
                       grouping="concurring")
    assert len(dedupe_findings([left, right], grouping="concurring")) == 2
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(left.anchor, left.problem, (left, right), "concurring")
    assert MergedFinding(left.anchor, left.problem, (left, right), "concurring_v2")


@pytest.mark.parametrize("left,right", [
    # One swapped word among six content words stays below the threshold (0.71).
    ("Missing null check on the user lookup result",
     "Missing null check on the order lookup result"),
    ("Session cookie is set without the Secure flag",
     "Session cookie is set without the HttpOnly flag"),
    ("Lock is released before the write is flushed to disk",
     "Lock released before the write reaches disk"),
    ("Worker memory limit is too low", "Worker memory limit is too high"),
    # A negation on one side only is a different claim, however similar the rest.
    ("Request handler never closes the database connection after an error",
     "Request handler always closes the database connection after an error"),
    ("Timeout is too short for large uploads", "Timeout is not configurable for large uploads"),
    # "unless" is checked before stemming would turn it into "unles".
    ("Cache returns stale user permissions unless the authorization token expires",
     "Cache returns stale user permissions after the authorization token expires"),
    ("Lock is released unless the buffered database write fails",
     "Lock is released after the buffered database write fails"),
    # Containment does not bypass it: the longer claim only adds a qualifying "unless".
    ("Cache returns stale user permissions after the authorization token expires",
     "Cache returns stale user permissions after the authorization token expires unless "
     "refreshed"),
    # A contraction is a negation too.
    ("Request handler does check tenant ownership before returning cached records",
     "Request handler doesn't check tenant ownership before returning cached records"),
    ("Retry loop can back off between attempts for every request",
     "Retry loop can\u2019t back off between attempts for every request"),
    # Different defects at the same spot.
    ("SQL injection through the unescaped name parameter",
     "Unescaped name breaks the HTML rendering"),
    ("Pagination loop skips the final page of results",
     "Pagination loop drops the last page of results"),
])
@pytest.mark.parametrize("grouping", ["concurring_v2", "concurring_v3"])
def test_different_claims_on_an_identical_anchor_stay_apart(left, right, grouping):
    groups = dedupe_findings([finding(10, left, "a"), finding(10, right, "b")],
                             grouping=grouping)
    assert len(groups) == 2


@pytest.mark.parametrize("left,right", [
    PARAPHRASE,
    ("Default branch protection is read from the wrong config key",
     "Branch protection default is read from a stale config key"),
    ("Exception from the webhook handler is swallowed silently",
     "Webhook handler silently swallows the exception it raises"),
    # The documented trade-off: one swapped word among seven content words merges too.
    # Both wordings still appear in the posted comment as source problems.
    ("Retry count is never reset after a successful request",
     "Retry delay is never reset after a successful request"),
])
@pytest.mark.parametrize("grouping", ["concurring_v2", "concurring_v3"])
def test_paraphrases_on_an_identical_anchor_merge(left, right, grouping):
    groups = dedupe_findings([finding(10, left, "a"), finding(10, right, "b")],
                             grouping=grouping)
    assert len(groups) == 1


def test_hyphenated_words_split_into_their_parts():
    a = finding(10, "Reject operator-default metadata", "a")
    b = finding(10, "Reject operator default metadata", "b")
    assert concurs((a.anchor, a.problem), (b.anchor, b.problem))


@pytest.mark.parametrize("grouping,count", [("concurring_v3", 1), ("concurring_v2", 1),
                                            ("concurring", 2)])
def test_replay_regroups_by_the_recorded_rule(tmp_path, grouping, count):
    from scrutare.replay import replay_run

    groups = dedupe_findings([finding(219, PARAPHRASE[0], "security"),
                              finding(219, PARAPHRASE[1], "senior-dev")], grouping=grouping)
    assert len(groups) == count
    original = derive_verdict(groups, VerdictSettings(), grouping=grouping)
    assert json.loads(original.to_bytes())["grouping"] == grouping
    (tmp_path / "findings.json").write_text(json.dumps([g.to_dict() for g in groups]))
    (tmp_path / "config.json").write_text(json.dumps({
        "strategy": "panel", "rounds": {"max": 3}, "verdict": {
            "blocking_categories": list(VerdictSettings().blocking_categories),
            "advisory_categories": list(VerdictSettings().advisory_categories)}}))
    (tmp_path / "verdict.json").write_bytes(original.to_bytes())
    result = replay_run(tmp_path)
    assert result.saved_identical is True
    assert result.verdict.to_bytes() == original.to_bytes()


# Opposite claims (#199): a claim and its opposite usually differ by one antonym, not by a
# negation word, so Jaccard similarity alone merged them under concurring_v2.
OPPOSED = [
    ("Lock is released before the buffered database write completes",
     "Lock is released after the buffered database write completes"),
    ("Rate limiter threshold for the upload endpoint is set too low",
     "Rate limiter threshold for the upload endpoint is set too high"),
    ("None of the callers handle the returned error from parse config",
     "All of the callers handle the returned error from parse config"),
    ("Debug logging flag enables verbose request tracing in production builds",
     "Debug logging flag disables verbose request tracing in production builds"),
    ("Template renders the user supplied display name escaped into the page header",
     "Template renders the user supplied display name unescaped into the page header"),
    ("Session idle timeout for the admin console is set to 30 seconds",
     "Session idle timeout for the admin console is set to 300 seconds"),
    ("Neither cache layer invalidates the tenant entry after a permission change",
     "Either cache layer invalidates the tenant entry after a permission change"),
    ("Signup handler fails to validate the email address before saving the account",
     "Signup handler does validate the email address before saving the account"),
    ("Request handler doesnt check tenant ownership before returning cached records",
     "Request handler does check tenant ownership before returning cached records"),
    ("Upload parser accepts a valid archive manifest from the request body",
     "Upload parser accepts an invalid archive manifest from the request body"),
    ("Retry loop sleeps the minimum backoff delay between failed upload attempts",
     "Retry loop sleeps the maximum backoff delay between failed upload attempts"),
    ("Webhook signature check runs on the decoded payload body before dispatch",
     "Webhook signature check runs on the encoded payload body before dispatch"),
    ("Nothing in the batch job closes the exported report file handle",
     "Something in the batch job closes the exported report file handle"),
    ("Config loader is missing the default region for the storage client",
     "Config loader has the default region for the storage client"),
    # A hyphenated non- splits into its own token and still negates.
    ("Field is nullable in the response schema", "Field is non-nullable in the response schema"),
    ("Owner field is null in the generated response schema",
     "Owner field is non-null in the generated response schema"),
    # A short root behind un-: "unused" trims to "unus" while "used" stays whole.
    ("The helper variable is used after the loop exits here",
     "The helper variable is unused after the loop exits here"),
    # Irregular forms of polarity words.
    ("Export job has written the audit records before the snapshot",
     "Export job has read the audit records before the snapshot"),
    ("Settings page keeps the API token hidden from every tenant admin",
     "Settings page keeps the API token shown to every tenant admin"),
    ("Proxy rule has forbidden uploads from the partner network range",
     "Proxy rule has allowed uploads from the partner network range"),
    # Comparison words.
    ("Retry budget check passes when the attempt count is less than the limit",
     "Retry budget check passes when the attempt count is greater than the limit"),
]


@pytest.mark.parametrize("left,right", OPPOSED)
def test_opposite_claims_on_an_identical_anchor_stay_apart(left, right):
    a, b = finding(10, left, "a"), finding(10, right, "b")
    assert not concurs((a.anchor, a.problem), (b.anchor, b.problem))
    assert len(dedupe_findings([a, b], grouping="concurring_v3")) == 2
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(a.anchor, a.problem, (a, b), "concurring_v3")


def test_the_issue_rows_did_merge_under_the_recorded_v2_rule():
    # concurring_v2 is frozen: verdicts recorded with it since 2026.12.24 must replay byte for
    # byte, so the guard lives in concurring_v3 and v2 keeps grouping these as it did.
    for left, right in OPPOSED[:3]:
        assert len(dedupe_findings([finding(10, left, "a"), finding(10, right, "b")],
                                   grouping="concurring_v2")) == 1


@pytest.mark.parametrize("left,right", [
    ("Retry loop can't back off between attempts for every request",
     "Retry loop cannot back off between attempts for every request"),
    ("Retry loop cant back off between attempts for every request",
     "Retry loop can\u2019t back off between attempts for every request"),
    ("Request handler doesn't check tenant ownership before returning cached records",
     "Request handler doesnt check tenant ownership before returning cached records"),
    ("Request handler does not check tenant ownership before returning cached records",
     "Request handler doesn't check tenant ownership before returning cached records"),
    ("Config loader is missing the default region for the storage client",
     "Config loader misses the default region for the storage client"),
    ("Session idle timeout for the admin console is set to 30 seconds",
     "Admin console session idle timeout is set to 30 seconds"),
    ("Session idle timeout for the admin console is 30 seconds too long",
     "Session idle timeout for the admin console is too long"),
])
def test_one_claim_in_different_spellings_merges_under_v3(left, right):
    a, b = finding(10, left, "a"), finding(10, right, "b")
    assert concurs((a.anchor, a.problem), (b.anchor, b.problem))
    assert len(dedupe_findings([a, b], grouping="concurring_v3")) == 1


def test_can_t_and_cannot_block_each_other_under_the_recorded_v2_rule():
    left = finding(10, "Retry loop can't back off between attempts for every request", "a")
    right = finding(10, "Retry loop cannot back off between attempts for every request", "b")
    assert len(dedupe_findings([left, right], grouping="concurring_v2")) == 2


@pytest.mark.parametrize("left,right", [
    # A prefix only negates a root long enough to be a word of its own.
    ("Inline comment drops the trailing newline", "Line comment drops the trailing newline"),
])
def test_short_roots_are_not_read_as_negated(left, right):
    from scrutare.findings.dedupe import _opposed

    assert not _opposed(left, right)


def test_recorded_v2_verdict_that_merged_opposites_still_replays(tmp_path):
    from scrutare.replay import replay_run

    left, right = OPPOSED[0]
    groups = dedupe_findings([finding(10, left, "security"), finding(10, right, "senior-dev")],
                             grouping="concurring_v2")
    assert len(groups) == 1
    original = derive_verdict(groups, VerdictSettings(), grouping="concurring_v2")
    (tmp_path / "findings.json").write_text(json.dumps([g.to_dict() for g in groups]))
    (tmp_path / "config.json").write_text(json.dumps({
        "strategy": "panel", "rounds": {"max": 3}, "verdict": {
            "blocking_categories": list(VerdictSettings().blocking_categories),
            "advisory_categories": list(VerdictSettings().advisory_categories)}}))
    (tmp_path / "verdict.json").write_bytes(original.to_bytes())
    result = replay_run(tmp_path)
    assert result.saved_identical is True
    assert result.verdict.to_bytes() == original.to_bytes()


def test_concurs_refuses_an_unknown_rule():
    a = finding(10, "Wrong result", "a")
    with pytest.raises(FindingError, match="grouping"):
        concurs((a.anchor, a.problem), (a.anchor, "Other"), grouping="exact")


@pytest.mark.parametrize("left,right", [
    # Every ending of a polarity word counts, including y to ies and a doubled consonant.
    ("Firewall rule allows inbound traffic from every tenant network",
     "Firewall rule denies inbound traffic from every tenant network"),
    ("Request handler allowed access to the tenant records before validating ownership",
     "Request handler denied access to the tenant records before validating ownership"),
    ("Background sync worker started polling the queue after the deploy hook",
     "Background sync worker stopped polling the queue after the deploy hook"),
    ("Connection pool keeps closing idle sockets for the replica database",
     "Connection pool keeps opening idle sockets for the replica database"),
    # A sign is part of the number.
    ("Cache freshness offset for tenant permission checks is set to -30 seconds",
     "Cache freshness offset for tenant permission checks is set to 30 seconds"),
    ("Cache TTL for tenant permission records is configured as -1",
     "Cache TTL for tenant permission records is configured as 1"),
])
def test_inflected_polarity_words_and_signed_numbers_keep_claims_apart(left, right):
    a, b = finding(10, left, "a"), finding(10, right, "b")
    assert not concurs((a.anchor, a.problem), (b.anchor, b.problem))
    a_near = finding(11, left, "a")
    assert not concurs((a_near.anchor, a_near.problem), (b.anchor, b.problem))


def test_a_hyphen_inside_a_word_is_not_a_sign():
    a = finding(10, "Decoder assumes utf-8 for every uploaded manifest file", "a")
    b = finding(10, "Decoder assumes utf 8 for every uploaded manifest file", "b")
    assert concurs((a.anchor, a.problem), (b.anchor, b.problem))


@pytest.mark.parametrize("left,right", [
    ("Field is nullable in the response schema", "Field is non-nullable in the response schema"),
    ("Field nullable", "Field non-nullable"),
])
def test_a_hyphenated_non_keeps_claims_apart_a_few_lines_apart(left, right):
    a, b = finding(10, left, "a"), finding(12, right, "b")
    assert not concurs((a.anchor, a.problem), (b.anchor, b.problem))


# Evidence-linked anchors (#174): personas anchor one claim on different lines or files,
# such as a field-building helper in one file and the guard that skips it in another.
# Every cited file is the same captured blob, long enough for any range the tests cite.
BLOB = b"line\n" * 400
BLOB_SHA = hashlib.sha256(BLOB).hexdigest()


def cited(path, start, end, *, side="head", validation="valid"):
    return Citation(side, "c" * 40, path, start, end, BLOB_SHA, validation)


def evidenced(path, line, problem, persona, *citations, side="RIGHT", category="correctness"):
    return Finding(Anchor(path, line, side), category, problem, "Breaks callers", persona,
                   EvidenceV2("t", (), "e", "o", "i", tuple(citations)), f"id-{persona}-{line}")


HELPER = evidenced(
    "src/app/fields.py", 42,
    "Tenant field is never populated because the guard skips the builder for empty payloads",
    "senior-dev", cited("src/app/fields.py", 40, 48), cited("src/app/serialize.py", 115, 120))
GUARD = evidenced(
    "src/app/serialize.py", 118,
    "Guard skips the tenant field builder for empty payloads so the field is never populated",
    "security", cited("src/app/serialize.py", 116, 119))


@pytest.mark.parametrize("left,right", [
    ("<", ">"), ("==", "!="), (">=", "<="), ("<", "<="), (">", ">="),
    ("===", "!=="), ("≤", "≥"), ("< instead of >", "> instead of <"),
])
@pytest.mark.parametrize("path,line", [("app.py", 10), ("app.py", 12), ("other.py", 210)])
def test_different_comparisons_never_concur_even_through_citations(left, right, path, line):
    def claim(op):
        return f"Bounds check uses {op} for the final index"

    a = evidenced("app.py", 10, claim(left), "a", cited(path, line, line))
    b = evidenced(path, line, claim(right), "b", cited(path, line, line))
    assert not findings_concur(a, b)
    assert len(dedupe_findings([a, b], grouping="concurring_v5")) == 2
    # The old rule ignored operators, including in saved cross-file verdicts.
    assert len(dedupe_findings([a, b], grouping="concurring_v4")) == 1


def test_matching_comparisons_still_concur_when_spacing_differs():
    a = finding(1, "Range uses i<=size for the last index", "a")
    b = finding(2, "Range uses i <= size for last index", "b")
    assert len(dedupe_findings([a, b], grouping="concurring_v5")) == 1


def test_one_claim_anchored_in_two_files_merges_when_a_citation_covers_the_other_anchor():
    assert findings_concur(HELPER, GUARD)
    group, = dedupe_findings([HELPER, GUARD], grouping="concurring_v4")
    # The best-evidenced source leads and every source keeps its own wording and anchor.
    assert group.anchor == HELPER.anchor
    assert group.personas == ("senior-dev", "security")
    assert [source.anchor for source in group.sources] == [HELPER.anchor, GUARD.anchor]
    assert group.grouping == "concurring_v4"


def test_overlapping_citations_in_every_shared_file_link_two_anchors():
    left = evidenced("src/app/fields.py", 42, HELPER.problem, "a",
                     cited("src/app/serialize.py", 100, 110))
    right = evidenced("src/app/views.py", 7, GUARD.problem, "b",
                      cited("src/app/serialize.py", 108, 112))
    assert evidence_linked(left, right)
    assert len(dedupe_findings([left, right], grouping="concurring_v4")) == 1


def test_a_claim_anchored_beyond_the_line_window_merges_through_its_citation():
    # Lines 83, 83 and 88 of one function: 88 is past the three-line window, but the
    # citations tie every pair (complete linkage still needs each pair linked).
    findings = [
        evidenced("worker.py", 83, "Race between the existence check and the write lets two "
                  "workers create the same lock file", "senior-dev", cited("worker.py", 78, 92)),
        evidenced("worker.py", 83, "Race between the existence check and the write lets two "
                  "workers create the same lock file", "junior-dev", cited("worker.py", 81, 86)),
        evidenced("worker.py", 88, "Existence check and write race lets two workers create "
                  "the same lock file", "devops", cited("worker.py", 85, 89)),
    ]
    assert len(dedupe_findings(findings, grouping="concurring_v3")) == 2
    group, = dedupe_findings(findings, grouping="concurring_v4")
    assert group.personas == ("senior-dev", "junior-dev", "devops")


def test_a_contained_claim_in_another_file_merges_but_a_paraphrase_does_not():
    # A loop's closing brace and the ``if`` one line below, or a caller in another file:
    # linked evidence extends the containment rule past the line window and across files.
    # The looser paraphrase rule stays for identical anchors, so a paraphrase on another
    # line stays a separate comment even when linked; that is the documented cost.
    brace = evidenced("app.py", 218, PARAPHRASE[0], "a", cited("app.py", 210, 222))
    caller = evidenced("cli.py", 40, "Reject null operator defaults when the strategy is absent",
                       "b", cited("app.py", 215, 220))
    below = evidenced("app.py", 219, PARAPHRASE[1], "c", cited("app.py", 219, 219))
    assert len(dedupe_findings([brace, caller], grouping="concurring_v3")) == 2
    assert len(dedupe_findings([brace, caller], grouping="concurring_v4")) == 1
    assert len(dedupe_findings([brace, below], grouping="concurring_v4")) == 2


@pytest.mark.parametrize("left,right", [
    # Distinct claims that merely cite the same file, in different places.
    (evidenced("app.py", 10, "Missing null check on the user lookup result", "a",
               cited("app.py", 8, 12)),
     evidenced("app.py", 200, "Query is built by string concatenation from the user name", "b",
               cited("app.py", 198, 202))),
    # The same wording in two functions is two defects: their citations do not meet.
    (evidenced("app.py", 10, "Missing null check on the user lookup result", "a",
               cited("app.py", 8, 12)),
     evidenced("app.py", 200, "Missing null check on the user lookup result", "b",
               cited("app.py", 198, 202))),
    # Linked by overlapping citations, but different claims about the same loop.
    (evidenced("app.py", 20, "Retry loop never sleeps between attempts", "a",
               cited("app.py", 18, 35)),
     evidenced("app.py", 30, "Retry loop swallows the final exception after the last attempt",
               "b", cited("app.py", 18, 35))),
    # Linked, but one claim is the opposite of the other.
    (evidenced("db.py", 40, "Lock is released before the buffered database write completes",
               "a", cited("db.py", 38, 60)),
     evidenced("db.py", 55, "Lock is released after the buffered database write completes",
               "b", cited("db.py", 50, 58))),
    # Two call sites that share a helper: the helper file overlaps, but each finding's
    # own file is cited only by that finding, so the anchors are not linked.
    (evidenced("a.py", 5, "Handler passes None to parse_config which dereferences it", "a",
               cited("a.py", 3, 8), cited("utils.py", 10, 20)),
     evidenced("b.py", 70, "Handler passes None to parse_config which dereferences it", "b",
               cited("b.py", 66, 72), cited("utils.py", 10, 20))),
    (evidenced("a.py", 5, "Handler passes None to parse_config which dereferences it", "a",
               cited("a.py", 3, 8), cited("utils.py", 10, 20)),
     evidenced("a.py", 300, "Handler passes None to parse_config which dereferences it", "b",
               cited("a.py", 295, 305), cited("utils.py", 10, 20))),
    # One file: each call site cites its own lines and both cite a helper elsewhere in it.
    (evidenced("a.py", 5, "Handler passes None to parse_config which dereferences it", "a",
               cited("a.py", 3, 8), cited("a.py", 100, 110)),
     evidenced("a.py", 300, "Handler passes None to parse_config which dereferences it", "b",
               cited("a.py", 295, 305), cited("a.py", 100, 110))),
    # The same, with long citations of each caller: they cannot link anything, but they
    # still count as files only one side cites.
    (evidenced("a.py", 5, "Handler passes None to parse_config which dereferences it", "a",
               cited("a.py", 1, 40), cited("utils.py", 10, 20)),
     evidenced("b.py", 70, "Handler passes None to parse_config which dereferences it", "b",
               cited("b.py", 50, 100), cited("utils.py", 10, 20))),
    # Linked through an enclosing citation, but one swapped word among seven (7/9 Jaccard):
    # on different anchors only containment merges.
    (evidenced("app.py", 83, "Missing null check on the user lookup result before dereference",
               "a", cited("app.py", 80, 115)),
     evidenced("app.py", 110, "Missing null check on the order lookup result before "
               "dereference", "b", cited("app.py", 80, 115))),
    # Linked, but one swapped word among six content words (0.71).
    (evidenced("app.py", 10, "Missing null check on the user lookup result", "a",
               cited("app.py", 5, 30)),
     evidenced("app.py", 25, "Missing null check on the order lookup result", "b",
               cited("app.py", 24, 26))),
    # A citation of a whole file links nothing.
    (evidenced("app.py", 10, PARAPHRASE[0], "a", cited("app.py", 1, 400)),
     evidenced("app.py", 200, PARAPHRASE[0], "b", cited("app.py", 199, 201))),
    # The span counts both endpoints: lines 161 to 200 are 40 lines, one too many.
    (evidenced("app.py", 10, PARAPHRASE[0], "a", cited("app.py", 161, 200)),
     evidenced("app.py", 200, PARAPHRASE[0], "b", cited("app.py", 199, 201))),
    # A citation the mechanical check refuted links nothing.
    (evidenced("app.py", 10, PARAPHRASE[0], "a",
               Citation("head", "c" * 40, "app.py", 195, 205, "d" * 64, "unsupported",
                        "content_hash_mismatch")),
     evidenced("app.py", 200, PARAPHRASE[0], "b", cited("app.py", 199, 201))),
    # A citation of the base side does not cover a head anchor on the same line number.
    (evidenced("app.py", 10, PARAPHRASE[0], "a", cited("app.py", 195, 205, side="base")),
     evidenced("app.py", 200, PARAPHRASE[0], "b", cited("app.py", 199, 201))),
    # Anchors on different sides never link.
    (evidenced("app.py", 200, PARAPHRASE[0], "a", cited("app.py", 195, 205, side="base"),
               side="LEFT"),
     evidenced("app.py", 200, PARAPHRASE[0], "b", cited("app.py", 195, 205, side="base"))),
    # Citations in two shared files must overlap in both.
    (evidenced("a.py", 1, PARAPHRASE[0], "a", cited("b.py", 10, 20), cited("c.py", 1, 5)),
     evidenced("d.py", 1, PARAPHRASE[0], "b", cited("b.py", 15, 25), cited("c.py", 30, 35))),
])
def test_evidence_alone_never_merges_different_or_unlinked_claims(left, right):
    assert not findings_concur(left, right)
    assert len(dedupe_findings([left, right], grouping="concurring_v4")) == 2


def test_findings_without_v2_evidence_group_as_under_v3():
    left = finding(10, PARAPHRASE[0], "a")
    right = finding(200, PARAPHRASE[0], "b")
    assert len(dedupe_findings([left, right], grouping="concurring_v4")) == 2


def test_a_v4_group_rejects_an_unlinked_source_or_a_missing_lead():
    stray = evidenced("other.py", 900, GUARD.problem, "devops", cited("other.py", 899, 901))
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(HELPER.anchor, HELPER.problem, (HELPER, stray), "concurring_v4")
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(Anchor("src/app/fields.py", 1), HELPER.problem, (HELPER, GUARD),
                      "concurring_v4")
    with pytest.raises(FindingError, match="claim"):
        MergedFinding(HELPER.anchor, HELPER.problem, (HELPER, GUARD), "concurring_v3")


def test_regrouping_a_v4_result_reproduces_it():
    other = evidenced("app.py", 10, "Retry loop never sleeps between attempts", "devops",
                      cited("app.py", 8, 12))
    groups = dedupe_findings([GUARD, other, HELPER], grouping="concurring_v4")
    assert len(groups) == 2
    flattened = [source for group in groups for source in group.sources]
    assert dedupe_findings(flattened, grouping="concurring_v4") == groups


FIELDS_DIFF = ("diff --" "git a/src/app/fields.py b/src/app/fields.py\n--- a/src/app/fields.py\n"
               "+++ b/src/app/fields.py\n@@ -0,0 +42,1 @@\n+field = build()\n")


def test_a_cross_file_source_shows_its_file_in_the_comment():
    groups = dedupe_findings([HELPER, GUARD], grouping="concurring_v4")
    verdict = derive_verdict(groups, VerdictSettings(), evidence_version=2,
                             grouping="concurring_v4")
    payload = build_review_payload(verdict, FIELDS_DIFF, head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id=RUN_ID)
    assert "Findings: 1\n" in payload.body
    body, = (comment.body for comment in payload.comments)
    assert "Raised by:\n\n> senior\\-dev, security" in body
    assert "Source file:\n\n> src/app/serialize\\.py\n\nSource line: 118 (RIGHT)" in body
    assert f"Source problem:\n\n> {GUARD.problem}" in body


@pytest.mark.parametrize("grouping", ["concurring_v4", "concurring_v5"])
def test_replay_reproduces_a_cross_file_verdict(tmp_path, grouping):
    from scrutare.config import parse_config
    from scrutare.replay import replay_run

    config = parse_config("models: {default: {model: m}}\ncontext: {enabled: true}\n"
                          "findings: {evidence: v2}\n")
    groups = dedupe_findings([HELPER, GUARD], grouping=grouping)
    original = derive_verdict(groups, config.verdict, evidence_version=2, grouping=grouping)
    assert json.loads(original.to_bytes())["grouping"] == grouping
    (tmp_path / "findings.json").write_text(json.dumps([g.to_dict() for g in groups]))
    (tmp_path / "config.json").write_text(json.dumps(config.to_dict()))
    (tmp_path / "verdict.json").write_bytes(original.to_bytes())
    # Replay checks every citation against the captured repository context again.
    inputs = tmp_path / "review-inputs"
    inputs.mkdir()
    (inputs / "blob.txt").write_bytes(BLOB)
    (inputs / "repository-context.json").write_text(json.dumps({
        "schema_version": 1, "revisions": {"head": {"sha": "c" * 40}},
        "entries": [{"side": "head", "path": path, "status": "captured", "revision": "c" * 40,
                     "artifact": "blob.txt", "sha256": BLOB_SHA}
                    for path in ("src/app/fields.py", "src/app/serialize.py")]}))
    result = replay_run(tmp_path)
    assert result.saved_identical is True
    assert result.verdict.to_bytes() == original.to_bytes()


def test_a_citation_of_39_lines_still_links():
    left = evidenced("app.py", 10, PARAPHRASE[0], "a", cited("app.py", 162, 200))
    right = evidenced("app.py", 200, PARAPHRASE[1], "b", cited("app.py", 199, 201))
    assert evidence_linked(left, right)
