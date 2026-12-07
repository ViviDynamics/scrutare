"""Replay binds each session's --budget-wrapup to the configured final answer turn."""

import json

from scrutare.config import parse_config
from scrutare.replay.audit import _budget_wrapup_issues

MINIMAL = "models:\n  default:\n    model: test-model\n"


def invocation(run_dir, persona, attempt, *flags, version="2026.12.1"):
    path = run_dir / "sessions" / persona / f"attempt-{attempt:04d}"
    path.mkdir(parents=True)
    argv = ["/opt/nare/bin/nare", "run", "Review the captured changes", *flags]
    record = {"argv": argv, **({} if version is None else {"nare_version": version})}
    (path / "invocation.json").write_text(json.dumps(record))


def codes(run_dir, document):
    return [(issue.code, issue.path) for issue in _budget_wrapup_issues(run_dir, document)]


def test_each_session_sent_the_default_share_once(tmp_path):
    document = parse_config(MINIMAL).to_dict()
    invocation(tmp_path, "security", 1, "--budget-wrapup", "0.85")
    # A runtime before 2026.12.1 lists no option: nothing sent, nothing to audit.
    invocation(tmp_path, "devops", 1, "--budget-tokens", "100", version="2026.11.135")
    assert codes(tmp_path, document) == []
    invocation(tmp_path, "senior-dev", 1, "--budget-wrapup", "off")
    invocation(tmp_path, "junior-dev", 1, "--budget-wrapup", "0.85", "--budget-wrapup=0.85")
    assert codes(tmp_path, document) == [
        ("budget_wrapup_unrecorded", "sessions/junior-dev/attempt-0001/invocation.json"),
        ("budget_wrapup_unrecorded", "sessions/senior-dev/attempt-0001/invocation.json")]


def test_the_runtime_release_not_the_flag_decides_whether_it_was_owed(tmp_path):
    document = parse_config(MINIMAL + "budgets: {wrapup: false}\n").to_dict()
    # Left out on a 2026.12.1 session, nare would have applied its own 0.85.
    invocation(tmp_path, "security", 1, "--budget-tokens", "100")
    invocation(tmp_path, "devops", 1, "--budget-tokens", "100", version="2026.12.7")
    # Sent to a runtime from before the option existed, which would have refused it.
    invocation(tmp_path, "senior-dev", 1, "--budget-wrapup", "off", version="2026.11.135")
    # No recorded release: only a flag that is there is checked.
    invocation(tmp_path, "junior-dev", 1, "--budget-tokens", "100", version=None)
    invocation(tmp_path, "testing", 1, "--budget-wrapup", "0.85", version=None)
    assert codes(tmp_path, document) == [
        ("budget_wrapup_unrecorded", "sessions/devops/attempt-0001/invocation.json"),
        ("budget_wrapup_unrecorded", "sessions/security/attempt-0001/invocation.json"),
        ("budget_wrapup_unrecorded", "sessions/senior-dev/attempt-0001/invocation.json"),
        ("budget_wrapup_unrecorded", "sessions/testing/attempt-0001/invocation.json")]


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


def test_only_panel_discovery_sessions_take_the_configured_share(tmp_path):
    # Every other consumer needs a session that finished: those sessions are sent off.
    invocation(tmp_path, "security", 1, "--budget-wrapup", "off")
    invocation(tmp_path, "devops", 1, "--budget-wrapup", "0.85")
    for strategy in ("debate", "iterative"):
        document = parse_config(MINIMAL + f"strategy: {strategy}\n").to_dict()
        assert codes(tmp_path, document) == [
            ("budget_wrapup_unrecorded", "sessions/devops/attempt-0001/invocation.json")]


def test_a_panel_reanchor_correction_is_sent_off(tmp_path):
    document = parse_config(MINIMAL).to_dict()
    path = tmp_path / "sessions" / "security" / "attempt-0002"
    path.mkdir(parents=True)
    for flags, found in ((["--budget-wrapup", "off"], []), (["--budget-wrapup", "0.85"], [
            ("budget_wrapup_unrecorded", "sessions/security/attempt-0002/invocation.json")])):
        (path / "invocation.json").write_text(json.dumps({
            "argv": ["/opt/nare/bin/nare", "run", "Correct only the anchors", *flags],
            "nare_version": "2026.12.1", "purpose": "reanchor"}))
        assert codes(tmp_path, document) == found
