"""Evidence applies to the reporting source and survives serialization and delivery."""
import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_review_inputs import SOURCE

from scrutare.config import ConfigError, VerdictSettings, parse_config
from scrutare.findings import Anchor, Finding, dedupe_findings, derive_verdict
from scrutare.findings.models import Citation, EvidenceV2
from scrutare.interfaces.action import validate_success
from scrutare.poster.payload import build_review_payload
from scrutare.replay.artifacts import parse_policy, parse_saved_verdict
from scrutare.replay.posting import _original_targets


def claim(category="correctness", **changes):
    citation = Citation("head", "a" * 40, "src/app.py", 1, 1, "b" * 64, "valid")
    evidence = EvidenceV2("Empty input", (), "Returns a list", "Raises an error",
                          "Breaks the empty search result", (citation,))
    return Finding(Anchor("src/app.py", 1), category, "Invalid response", "Caller expects a list",
                   "senior-dev", replace(evidence, **changes), "one")


def decide(*sources):
    return derive_verdict(dedupe_findings(sources), VerdictSettings(require_anchor_evidence=True))


def test_policy_is_explicit_and_round_trips():
    base = {"models": {"default": {"model": "test"}},
            "verdict": {"require_anchor_evidence": True}}
    with pytest.raises(ConfigError, match="v2"):
        parse_config(json.dumps(base))
    config = parse_config(json.dumps(base | {"context": {"enabled": True},
                                            "findings": {"evidence": "v2"}}))
    assert parse_config(json.dumps(config.to_dict())) == config
    assert parse_policy(config.to_dict()).settings.require_anchor_evidence
    assert "require_anchor_evidence" not in parse_config(
        "models: {default: {model: test}}").to_dict()["verdict"]


@pytest.mark.parametrize("change", [{"side": "base"}, {"path": "other.py"},
                                    {"start_line": 2, "end_line": 3}, {"end_line": 100}])
def test_remote_or_broad_citation_does_not_block_or_approve(change):
    citation = replace(claim().evidence.citations[0], **change)
    verdict = decide(claim(citations=(citation,)))
    assert verdict.verdict == "escalated" and verdict.rule == "insufficient_evidence"
    assert not verdict.to_dict()["findings"][0]["blocking"]
    assert parse_saved_verdict(verdict.to_bytes(), evidence_version=2).raw == verdict.to_bytes()


@pytest.mark.parametrize("changes", [{"observed": " returns  A LIST. "}, {"trigger": "N/A"},
                                      {"impact": "unknown"}, {"expected": "TBD"}])
def test_placeholder_or_identical_claims_need_review(changes):
    assert decide(claim(**changes)).verdict == "escalated"


def test_group_cannot_borrow_support_from_a_different_category():
    weak = claim(trigger="unknown")
    strong = replace(claim("docs"), candidate_id="two")
    assert decide(weak, strong).verdict == "escalated"
    supported = decide(weak, replace(strong, category="regression"))
    assert supported.verdict == "changes_requested"
    assert supported.to_dict()["findings"][0]["blocking_categories"] == ["regression"]
    assert decide(claim("docs")).verdict == "approve"
    assert decide(claim()).verdict == "changes_requested"
    assert derive_verdict(dedupe_findings([weak]), VerdictSettings()).verdict == "changes_requested"


def test_review_mode_leaves_an_unsupported_blocker_for_a_person():
    verdict = decide(claim(impact="unknown"))
    payload = build_review_payload(verdict, SOURCE, head_sha="a" * 40, run_id="c" * 32,
                                   strategy="panel", post_mode="review",
                                   inline_comments="blocking", human_reviewers=("dev",))
    assert payload.event == "COMMENT" and not payload.comments
    assert _original_targets(payload) == ("dev",)
    assert "Invalid response" in payload.body
    result = {"rule": verdict.rule, "accounting_complete": True, "panel_status": "complete",
              "usage": {"input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "total": 2},
              "review": {"review_id": 7, "html_url":
                         "https://github.com/owner/repo/pull/12#pullrequestreview-7",
                         "commit_id": "a" * 40, "body": payload.body, "state": "COMMENTED",
                         "login": "scrutare[bot]"}}
    validate_success(result, verdict.verdict, "a" * 40, "owner/repo", 12)


def test_focused_example_uses_one_shorter_reviewer_and_verifies_reads():
    example = Path(__file__).resolve().parents[1] / "examples/self-hosted-focused.yaml"
    config = parse_config(example.read_bytes())
    assert config.personas == ("senior-dev",) and config.models.session_seconds < 3600
    assert config.inspection.batch_lines and config.verdict.require_anchor_evidence
    assert config.findings.cited_reads and config.github.post_mode == "comment"
    assert parse_config(json.dumps(config.to_dict())) == config
