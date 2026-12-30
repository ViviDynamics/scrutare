"""A model blocker needs a concrete path with exact source matches under the new policy."""
import json
from dataclasses import replace
from hashlib import sha256

import pytest
from test_anchor_evidence import claim
from test_review_inputs import CONFIG, save_json
from test_structured_evidence import wire

from scrutare.config import ConfigError, VerdictSettings, parse_config
from scrutare.engine.session_output import _findings, findings_schema
from scrutare.findings import dedupe_findings, derive_verdict
from scrutare.findings.models import FindingError, finding_wire, parse_finding
from scrutare.findings.protocol_correction import protocol_context
from scrutare.poster.payload import build_review_payload
from scrutare.replay.artifacts import parse_policy, parse_saved_verdict

RAW = (CONFIG + b"context: {enabled: true}\nfindings: {evidence: v2}\n"
       b"verdict: {require_anchor_evidence: true, require_failure_path: true}\n")
CODE = b"count = len(items)\nreturn 1 / count\n"
DIFF = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1,2 @@\n-return 1\n+count = len(items)\n+return 1 / count\n")


def data():
    row = wire()
    row.update(line=2, problem="Zero division")
    ev = row["evidence"]
    ev.update(trigger="average([])", expected="Returns zero", observed="ZeroDivisionError",
              impact="The summary request fails", failure_path=[
                  {"citation": 1, "statement": "count = len(items)", "effect": "count becomes 0"},
                  {"citation": 1, "statement": "return 1 / count", "effect": "Division raises"}])
    ev["citations"][0]["sha256"] = sha256(CODE).hexdigest()
    return row


def decode(root, row, code=CODE):
    config = parse_config(RAW)
    view = root / "review-inputs"
    view.mkdir(exist_ok=True)
    (root / "config.yaml").write_bytes(RAW)
    save_json(root / "config.json", config.to_dict())
    (view / "source.txt").write_bytes(code)
    save_json(view / "repository-context.json", {
        "revisions": {"head": {"sha": "a" * 40}},
        "entries": [{"side": "head", "path": "a.py", "status": "captured",
                     "artifact": "source.txt", "sha256": sha256(code).hexdigest(),
                     "revision": "a" * 40}]})
    return _findings({"findings": [row]}, "senior-dev", evidence_version=2,
                     expected_root=view)[0]


def decide(*sources):
    return derive_verdict(dedupe_findings(sources), parse_config(RAW).verdict)


def test_failure_path_policy_needs_anchor_evidence_and_preserves_old_wire_format():
    cfg = parse_config(RAW)
    assert parse_config(json.dumps(cfg.to_dict())) == cfg
    assert parse_policy(cfg.to_dict()).settings.require_failure_path
    assert "require_failure_path" not in VerdictSettings().record()
    for broken in [RAW.replace(b"require_anchor_evidence: true", b"require_anchor_evidence: false"),
                   RAW.replace(b"require_failure_path: true", b"require_failure_path: 1")]:
        with pytest.raises(ConfigError, match="require_failure_path"):
            parse_config(broken)
    assert "failure_path" not in finding_wire(claim())["evidence"]
    assert decide(claim()).rule == "insufficient_evidence"


def test_discovery_schema_requires_trace_only_when_enabled():
    original = findings_schema(evidence_version=2)
    traced = findings_schema(evidence_version=2, failure_path=True)
    for doc, enabled in ((original, False), (traced, True)):
        ev = doc["properties"]["findings"]["items"]["properties"]["evidence"]
        assert ("failure_path" in ev["required"]) == enabled
        if enabled:
            step = ev["properties"]["failure_path"]["items"]
            assert set(step["required"]) == {"citation", "statement", "effect"}
            assert not step["additionalProperties"]
        assert protocol_context(doc, "Discover", failure_path=enabled).schema == doc


@pytest.mark.parametrize("extra", [b"    return 1 / count\r\n", b"pass\n" * 19])
def test_ambiguous_or_broad_path_must_be_narrowed(tmp_path, extra):
    row = data()
    code = CODE + extra
    citation = row["evidence"]["citations"][0]
    citation.update(end_line=len(code.splitlines()), sha256=sha256(code).hexdigest())
    finding = decode(tmp_path, row, code)
    assert finding.evidence.failure_path[-1].matched_line is None
    assert decide(finding).rule == "insufficient_evidence"
    citation["end_line"] = 2
    assert decide(decode(tmp_path, row, code)).verdict == "changes_requested"


def test_revalidation_does_not_trust_a_saved_match(tmp_path):
    from scrutare.findings.evidence import validate_evidence

    row = data()
    row["evidence"]["failure_path"][1]["statement"] = "return 1 / size"
    finding = decode(tmp_path, row)
    first, second = finding.evidence.failure_path
    claimed = replace(finding, evidence=replace(
        finding.evidence, failure_path=(first, replace(second, matched_line=2))))
    assert validate_evidence(claimed, tmp_path / "review-inputs") == finding


def test_code_resolves_exact_steps_and_posts_effects_without_copying_source(tmp_path):
    finding = decode(tmp_path, data())
    assert [s.matched_line for s in finding.evidence.failure_path] == [1, 2]
    verdict = decide(finding)
    assert verdict.verdict == "changes_requested"
    assert parse_saved_verdict(verdict.to_bytes(), evidence_version=2).raw == verdict.to_bytes()
    payload = build_review_payload(verdict, DIFF, head_sha="a" * 40, run_id="b" * 32,
                                   strategy="panel", post_mode="comment")
    assert "count becomes 0" in payload.comments[0].body
    assert "count = len(items)" not in payload.comments[0].body
    # Only Scrutare may supply a matched line.
    row = data()
    row["evidence"]["failure_path"][0]["matched_line"] = 1
    with pytest.raises(FindingError):
        parse_finding(row, persona="senior-dev", evidence_version=2, candidate_id="id")


@pytest.mark.parametrize("change", [
    "empty", "single", "repeated", "wrong_index", "outside", "paraphrase", "vague",
    "unsupported_anchor", "no_example", "same_effect",
])
def test_weak_trace_cannot_block_or_silently_approve(tmp_path, change):
    row = data()
    evidence = row["evidence"]
    steps = evidence["failure_path"]
    if change == "empty":
        steps.clear()
    elif change == "single":
        steps.pop(0)
    elif change == "repeated":
        steps[0]["statement"] = steps[1]["statement"]
    elif change == "wrong_index":
        steps[0]["citation"] = 2
    elif change == "outside":
        evidence["citations"][0]["start_line"] = 2
    elif change == "paraphrase":
        steps[1]["statement"] = "return 1 / size"
    elif change == "vague":
        steps[0]["effect"] = "unknown"
    elif change == "unsupported_anchor":
        other = replace(decode(tmp_path, row), anchor=replace(claim().anchor, file="other.py"))
        assert decide(other).verdict == "escalated"
        return
    elif change == "no_example":
        evidence["trigger"] = "Some input might be invalid"
    else:
        steps[1]["effect"] = steps[0]["effect"]
    verdict = decide(decode(tmp_path, row))
    assert verdict.verdict == "escalated" and verdict.rule == "insufficient_evidence"
    assert not verdict.to_dict()["findings"][0]["blocking"]
    assert parse_saved_verdict(verdict.to_bytes(), evidence_version=2).raw == verdict.to_bytes()
