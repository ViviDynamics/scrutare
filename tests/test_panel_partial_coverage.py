"""A persona that does not finish leaves a marked, never-approving review of the rest."""

import asyncio
import json

import pytest
from test_fanout import configure
from test_panel import finding, modules, run
from test_review_inputs import capture as capture

from scrutare.config import VerdictSettings, parse_config
from scrutare.engine.session_models import NareCapability, NareRuntime, SessionOutcome, TokenUsage
from scrutare.findings import derive_verdict
from scrutare.findings.verdict import MissingPersona
from scrutare.poster.payload import build_review_payload

FINISHED = ("complete", "done", True, True)


def install(monkeypatch, plan):
    """plan: persona -> (status, reason, output_available, accounting_complete, findings)."""
    strategy, panel, wave = modules()

    async def inspect(runtime):
        return NareCapability("2026.10.0", 1)

    async def review(descriptor, rail, lease, *, ledger, artifact_directory, **kwargs):
        status, reason, available, confident, findings = plan[lease.persona]
        usage = TokenUsage(10)
        ledger.settle(lease, usage, confident)
        return SessionOutcome(lease.persona, status, reason, findings, available, usage,
                              confident, lease.allocated_tokens, 0, lease.persona,
                              artifact_directory, lease.limit_tokens)

    monkeypatch.setattr(wave, "inspect_nare_runtime", inspect)
    monkeypatch.setattr(wave, "run_persona_session", review)
    return strategy, panel


@pytest.mark.parametrize("failure", [
    ("partial", "budget", False, True),  # The budget ran out before any answer.
    ("failed", "provider", False, False),  # A provider error left its usage uncertain.
])
def test_a_failed_persona_keeps_the_others_findings(capture, monkeypatch, failure):
    config = configure(capture, personas=["security", "devops"])
    strategy, _ = install(monkeypatch, {
        "security": (*FINISHED, (finding(),)), "devops": (*failure, ())})
    result = run(strategy, capture, config)
    assert result.status == "partial"
    assert result.verdict.verdict == "changes_requested"
    assert [(m.persona, m.status, m.reason) for m in result.verdict.missing] == [
        ("devops", failure[0], failure[1])]
    saved = json.loads((capture / "verdict.json").read_bytes())
    assert saved["incomplete_coverage"] == {
        "personas": [{"persona": "devops", "status": failure[0], "reason": failure[1]}]}
    assert json.loads((capture / "panel.json").read_bytes())["incomplete_coverage"] == (
        saved["incomplete_coverage"])


def test_a_partial_panel_merges_only_what_finished_and_replays_both_records(
        capture, monkeypatch):
    from scrutare.replay import replay_run

    config = configure(capture, personas=["security", "senior-dev", "devops"])
    strategy, _ = install(monkeypatch, {
        "security": (*FINISHED, (finding(problem="Token is logged in plain text"),)),
        "senior-dev": (*FINISHED, (finding("senior-dev", problem="Token logged in plain text"),)),
        # A failed persona's leftover findings never count as agreement.
        "devops": ("failed", "provider", False, False,
                   (finding("devops", problem="Token logged in plain text"),))})
    result = run(strategy, capture, config)
    assert result.status == "partial"
    group, = result.verdict.findings
    assert group.personas == ("security", "senior-dev")
    saved = json.loads((capture / "verdict.json").read_bytes())
    assert saved["grouping"] == "concurring_v2"
    assert saved["incomplete_coverage"]["personas"][0]["persona"] == "devops"
    replayed = replay_run(capture)
    assert replayed.saved_identical is True


def test_without_a_blocking_finding_a_missing_persona_escalates(capture, monkeypatch):
    config = configure(capture, personas=["security", "devops"])
    strategy, _ = install(monkeypatch, {
        "security": (*FINISHED, (finding(category="style"),)),
        "devops": ("failed", "timeout", False, False, ())})
    result = run(strategy, capture, config)
    assert result.verdict.verdict == "escalated"
    assert result.verdict.rule == "incomplete_coverage"


def test_no_persona_finishing_still_fails(capture, monkeypatch):
    config = configure(capture, personas=["security", "devops"])
    strategy, _ = install(monkeypatch, {
        "security": ("failed", "provider", False, False, ()),
        "devops": ("partial", "budget", False, True, ())})
    result = run(strategy, capture, config)
    assert result.status == "failed" and result.verdict is None
    assert not (capture / "verdict.json").exists()


def test_a_direct_panel_caller_keeps_the_all_or_nothing_rule(capture, monkeypatch):
    # Iterative review runs the panel directly and keeps its own coverage rules.
    config = configure(capture, personas=["security", "devops"])
    _, panel = install(monkeypatch, {
        "security": (*FINISHED, (finding(),)), "devops": ("partial", "budget", False, True, ())})
    result = asyncio.run(panel.run_panel(capture, config, runtime=NareRuntime(capture / "nare")))
    assert result.status == "failed" and result.verdict is None


SHA = "a" * 40
RUN_ID = "b" * 32
DIFF = ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
        "@@ -0,0 +1,1 @@\n+one\n")
MISSING = (MissingPersona("devops", "partial", "budget"),)


def test_the_posted_review_names_who_did_not_finish():
    from scrutare.findings import dedupe_findings

    verdict = derive_verdict(dedupe_findings([finding()]), VerdictSettings(), missing=MISSING)
    payload = build_review_payload(verdict, DIFF, head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id=RUN_ID)
    assert payload.event == "REQUEST_CHANGES"
    assert ("Incomplete: 1 persona did not finish: devops (partial: budget). These findings "
            "come from the personas that did. It is not an approval.") in payload.body


def test_missing_personas_never_combine_with_exhaustion():
    from scrutare.findings import Exhaustion, FindingError

    with pytest.raises(FindingError, match="exhaustion"):
        derive_verdict((), VerdictSettings(), missing=MISSING,
                       exhaustion=Exhaustion("panel", 1, 1))


def test_a_clean_partial_review_is_an_escalation_not_an_approval():
    verdict = derive_verdict((), VerdictSettings(), missing=MISSING)
    assert verdict.verdict == "escalated" and verdict.rule == "incomplete_coverage"
    payload = build_review_payload(verdict, DIFF, head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id=RUN_ID)
    assert payload.event == "COMMENT"
    assert payload.body.startswith("Scrutare escalation\n\n")
    assert "Rule: incomplete_coverage\n" in payload.body
    assert "The personas that finished found nothing." in payload.body


def test_replay_reproduces_a_partial_coverage_verdict(tmp_path):
    from scrutare.replay import replay_run

    original = derive_verdict((), VerdictSettings(), missing=MISSING)
    (tmp_path / "findings.json").write_text("[]")
    (tmp_path / "config.json").write_text(json.dumps({
        "strategy": "panel", "rounds": {"max": 3}, "verdict": {
            "blocking_categories": list(VerdictSettings().blocking_categories),
            "advisory_categories": list(VerdictSettings().advisory_categories)}}))
    (tmp_path / "verdict.json").write_bytes(original.to_bytes())
    result = replay_run(tmp_path)
    assert result.saved_identical is True
    assert result.verdict.verdict == "escalated"


def test_action_accepts_a_partial_review_only_with_its_coverage_record():
    from scrutare.interfaces.action import ActionError, validate_success

    base = {"accounting_complete": False, "panel_status": "partial",
            "rule": "incomplete_coverage", "usage": {"input": 1, "output": 0, "cache_read": 0,
                                                     "cache_write": 0, "total": 1}}
    with pytest.raises(ActionError, match="accounting"):
        validate_success(base, "escalated", SHA, "owner/repo", 1)
    coverage = {"personas": [{"persona": "devops", "status": "failed", "reason": "provider"}]}
    with pytest.raises(ActionError) as error:
        # Past the accounting and rule checks, it fails only on the missing receipt.
        validate_success(base | {"incomplete_coverage": coverage}, "escalated", SHA,
                         "owner/repo", 1)
    assert "accounting" not in str(error.value) and "rule" not in str(error.value)
    assert "coverage" not in str(error.value)
    # An empty record, or one on an approval or a complete panel, is inconsistent.
    for bad, verdict in (({"incomplete_coverage": {"personas": []}}, "escalated"),
                         ({"incomplete_coverage": {"personas": [None]}}, "escalated"),
                         ({"incomplete_coverage": {"personas": [
                             {"persona": "devops", "status": "", "reason": "x"}]}},
                          "escalated"),
                         ({"incomplete_coverage": {"personas": coverage["personas"] * 2}},
                          "escalated"),
                         ({"incomplete_coverage": coverage, "rule": "no_blocking_findings"},
                          "approve"),
                         ({"incomplete_coverage": coverage, "panel_status": "complete"},
                          "escalated")):
        with pytest.raises(ActionError, match="incomplete coverage"):
            validate_success(base | bad, verdict, SHA, "owner/repo", 1)


@pytest.mark.parametrize("context,expected", [
    (False, (100000, 500000)), (True, (300000, 1500000)),
])
def test_context_scales_unset_budgets(context, expected):
    text = "models:\n  default:\n    model: m\n"
    if context:
        text += "context:\n  enabled: true\n"
    budgets = parse_config(text).budgets
    assert (budgets.per_persona_tokens, budgets.review_max_tokens) == expected


def test_explicit_budgets_win_over_the_context_default():
    config = parse_config("models:\n  default:\n    model: m\ncontext:\n  enabled: true\n"
                          "budgets:\n  per_persona_tokens: 120000\n")
    assert config.budgets.per_persona_tokens == 120000
    assert config.budgets.review_max_tokens == 1500000
    # The record names both values, so a replay never applies a newer default.
    assert parse_config(json.dumps(config.to_dict())).budgets == config.budgets


def test_a_review_missing_a_persona_is_posted_with_its_note(tmp_path, monkeypatch):
    from test_post_review import FakePoster
    from test_review_run import invoke

    from scrutare.replay import replay_run

    install(monkeypatch, {
        "security": (*FINISHED, (finding(file="example.py"),)),
        "devops": ("failed", "provider", False, False, ())})
    raw = b"models: {default: {model: default-model}}\npersonas: [security, devops]\n"
    poster = FakePoster()
    result = invoke(tmp_path, raw=raw, client=poster)
    data = result.to_dict()
    assert data["verdict"] == "changes_requested" and data["panel_status"] == "partial"
    assert data["accounting_complete"] is False
    assert data["incomplete_coverage"] == {
        "personas": [{"persona": "devops", "status": "failed", "reason": "provider"}]}
    assert poster.creates[0].event == "REQUEST_CHANGES"
    assert "Incomplete: 1 persona did not finish: devops (failed: provider)." in (
        poster.creates[0].body)
    assert replay_run(result.run_dir).exit_code == 0


def test_whole_review_retry_posts_a_partial_review_and_selects_it(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    from test_post_review import REF, SHA, CaptureClient, FakePoster

    from scrutare.engine import review

    install(monkeypatch, {
        "security": (*FINISHED, (finding(file="example.py"),)),
        "devops": ("failed", "provider", False, False, ())})
    raw = b"models: {default: {model: default-model}}\npersonas: [security, devops]\n"
    poster = FakePoster()
    result = asyncio.run(review.review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=CaptureClient(),
        review_client=poster, whole_review_retry=True, expected_head=SHA))
    assert len(poster.creates) == 1
    recovery = result.to_dict()["recovery"]
    assert recovery["selected_attempt"] == 1
    assert json.loads((result.run_dir / "review-recovery.json").read_bytes()) == recovery
