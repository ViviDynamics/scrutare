"""Replay binds each session's --budget-wrapup to the configured final answer turn."""

import json

from scrutare.config import parse_config
from scrutare.replay.audit import _budget_wrapup_issues

MINIMAL = "models:\n  default:\n    model: test-model\n"


def invocation(run_dir, persona, attempt, *flags):
    path = run_dir / "sessions" / persona / f"attempt-{attempt:04d}"
    path.mkdir(parents=True)
    argv = ["/opt/nare/bin/nare", "run", "Review the captured changes", *flags]
    (path / "invocation.json").write_text(json.dumps({"argv": argv}))


def codes(run_dir, document):
    return [(issue.code, issue.path) for issue in _budget_wrapup_issues(run_dir, document)]


def test_each_session_sent_the_default_share_once(tmp_path):
    document = parse_config(MINIMAL).to_dict()
    invocation(tmp_path, "security", 1, "--budget-wrapup", "0.85")
    # A runtime before 2026.12.1 lists no option: nothing sent, nothing audited.
    invocation(tmp_path, "devops", 1, "--budget-tokens", "100")
    assert codes(tmp_path, document) == []
    invocation(tmp_path, "senior-dev", 1, "--budget-wrapup", "off")
    invocation(tmp_path, "junior-dev", 1, "--budget-wrapup", "0.85", "--budget-wrapup=0.85")
    assert codes(tmp_path, document) == [
        ("budget_wrapup_unrecorded", "sessions/junior-dev/attempt-0001/invocation.json"),
        ("budget_wrapup_unrecorded", "sessions/senior-dev/attempt-0001/invocation.json")]


def test_a_configured_share_or_off_is_what_each_session_must_send(tmp_path):
    invocation(tmp_path, "security", 1, "--budget-wrapup", "0.5")
    invocation(tmp_path, "devops", 1, "--budget-wrapup", "off")
    half = parse_config(MINIMAL + "budgets: {wrapup: 0.5}\n").to_dict()
    off = parse_config(MINIMAL + "budgets: {wrapup: false}\n").to_dict()
    assert codes(tmp_path, half) == [
        ("budget_wrapup_unrecorded", "sessions/devops/attempt-0001/invocation.json")]
    assert codes(tmp_path, off) == [
        ("budget_wrapup_unrecorded", "sessions/security/attempt-0001/invocation.json")]
    # A record that names no valid share cannot vouch for any value sent.
    assert len(codes(tmp_path, {"budgets": {"wrapup": "0.5"}})) == 2
