"""A proposed assertion is data. Only independent observations can show a regression."""
import json
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from test_nare_cli_integration import installed as installed
from test_nare_cli_integration import offline_runtime, text
from test_review_inputs import CONFIG, SOURCE, read_json, save_json
from test_review_inputs import capture as capture

from scrutare.config import parse_config
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.interfaces.cli import main

BASE, HEAD = "b" * 40, "c" * 40
FIXTURE = {"description": "Format a list. The result is the text returned.",
           "inputs": {"values": "strings", "compact": "boolean"},
           "observations": ["result"]}
TEST = {"name": "empty list", "given": {"values": [], "compact": True},
        "observe": "result", "expect": "[]"}


@pytest.fixture
def prepared(capture):
    return prepare_capture(capture)


def prepare_capture(capture):
    doc = read_json(capture / "metadata.json")
    doc["head_sha"] = doc["pull_request"]["head"]["sha"] = HEAD
    doc["pull_request"]["base"]["sha"] = BASE
    save_json(capture / "metadata.json", doc)
    raw = CONFIG + b"github: {paths: {include: [src/app.py]}}\n"
    (capture / "config.yaml").write_bytes(raw)
    save_json(capture / "config.json", parse_config(raw).to_dict())
    prepare_review_inputs(capture, parse_config(raw))
    return capture


def propose(tmp_path, run, installed, tests):
    runtime = offline_runtime(tmp_path, installed, default={
        "replies": [text({"tests": tests})]})
    save_json(tmp_path / "fixture.json", FIXTURE)
    return main(["regression", "propose", str(run), "--config", str(run / "config.yaml"),
                 "--fixture", str(tmp_path / "fixture.json"),
                 "--nare-executable", str(runtime.executable)])


def test_installed_planner_and_blind_comparison(tmp_path, prepared, installed, capsys):
    files = set(prepared.rglob("*"))
    assert propose(tmp_path, prepared, installed, [TEST]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert set(prepared.rglob("*")) == files
    assert plan["patch_sha256"] == sha256(SOURCE).hexdigest()
    assert plan["usage"]["total"] > 0
    assert plan["base"] == BASE and plan["head"] == HEAD
    path = tmp_path / "plan.json"
    save_json(path, plan)
    assert main(["regression", "inputs", str(path)]) == 0
    blind = json.loads(capsys.readouterr().out)
    key = plan["tests"][0]["id"]
    assert blind["tests"] == [{"id": key, "given": TEST["given"], "observe": "result"}]
    assert "expect" not in json.dumps(blind) and "empty list" not in json.dumps(blind)

    base, head = tmp_path / "old.json", tmp_path / "new.json"
    args = ["regression", "compare", str(path), "--base", str(base), "--head", str(head)]
    for old, new, status, code in [
        ("[]", "broken", "regression", 1), ("[]", "[]", "both_pass", 0),
        ("broken", "[]", "head_only", 0), ("broken", "broken", "unconfirmed", 2),
        ("[]", None, "inconclusive", 2),
    ]:
        save_json(base, {"revision": BASE, "observations": {key: old}})
        save_json(head, {"revision": HEAD, "observations": {key: new}})
        assert main(args) == code
        report = json.loads(capsys.readouterr().out)
        assert report["tests"][0]["status"] == status
        assert "verdict" not in report
        if status == "head_only":
            assert main([*args, "--fail-on-change"]) == 1
            assert json.loads(capsys.readouterr().out) == report


def test_observed_changes_are_independent_of_the_prediction(tmp_path, capsys):
    from scrutare.engine.regression import make_plan

    tests = [dict(TEST, given={"values": [str(i)], "compact": True}, expect=expected)
             for i, expected in enumerate(["error", "other", "ok", "ok"])]
    plan = make_plan(BASE, HEAD, "a" * 64, FIXTURE, {"tests": tests})
    path, base, head = (tmp_path / name for name in ("plan", "base", "head"))
    save_json(path, plan)
    keys = [t["id"] for t in plan["tests"]]
    save_json(base, {"revision": BASE, "observations": dict.fromkeys(keys, "ok")})
    actual = dict(zip(keys, ["error", "error", "ok", None]))
    save_json(head, {"revision": HEAD, "observations": actual})
    args = ["regression", "compare", str(path), "--base", str(base), "--head", str(head)]
    assert main(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["observations"] == {"changed": 2, "unchanged": 1, "unmeasured": 1}
    assert [(r["status"], r["changed"]) for r in report["tests"]] == [
        ("head_only", True), ("unconfirmed", True), ("both_pass", False), ("inconclusive", None)]
    assert main([*args, "--fail-on-change"]) == 1
    assert json.loads(capsys.readouterr().out) == report
    actual.update(dict.fromkeys(keys[:2], "ok"))
    save_json(head, {"revision": HEAD, "observations": actual})
    assert main([*args, "--fail-on-change"]) == 2
    assert json.loads(capsys.readouterr().out)["observations"]["changed"] == 0


@pytest.mark.parametrize("tests", [[], [TEST] * 7, [TEST, dict(TEST, expect="other")],
                                   [dict(TEST, given={"values": [], "compact": 1})],
                                   [dict(TEST, observe="unknown")], [dict(TEST, run="ignored")]])
def test_refuse_invalid_or_ambiguous_model_output(tests):
    from scrutare.engine.regression import make_plan

    with pytest.raises(ValueError):
        make_plan(BASE, HEAD, "a" * 64, FIXTURE, {"tests": tests})


def test_comparison_refuses_unrelated_evidence_or_an_edited_plan(tmp_path, capsys):
    from scrutare.engine.regression import make_plan

    plan = make_plan(BASE, HEAD, "a" * 64, FIXTURE, {"tests": [TEST]})
    key = plan["tests"][0]["id"]
    path, base, head = (tmp_path / name for name in ("plan", "base", "head"))
    save_json(path, plan)
    save_json(base, {"revision": BASE, "observations": {key: "[]"}})
    args = ["regression", "compare", str(path), "--base", str(base), "--head", str(head)]
    for revision, rows in [(BASE, {key: "[]"}), (HEAD, {"foreign": "[]"}),
                           (HEAD, {}), (HEAD, {key: False})]:
        save_json(head, {"revision": revision, "observations": rows})
        assert main(args) == 2
        assert not capsys.readouterr().out
    save_json(head, {"revision": HEAD, "observations": {key: "[]"}})
    plan["tests"][0]["expect"] = "secret-sentinel"
    save_json(path, plan)
    assert main(args) == 2
    captured = capsys.readouterr()
    assert not captured.out and "secret-sentinel" not in captured.err


def test_only_the_filtered_patch_reaches_the_planner(prepared):
    from scrutare.engine.regression import proposal_input

    data = proposal_input(prepared)
    assert data["patch"] == SOURCE.decode()
    assert "EXCLUDED_SENTINEL" not in json.dumps(data)
    (prepared / "review-inputs/diff.patch").write_text("untrusted")
    with pytest.raises(ValueError):
        proposal_input(prepared)


def test_streamed_tool_free_proposal_accounts_for_the_actual_response(
        tmp_path, prepared, installed, capsys):
    from test_installed_structured_output import answer

    frames = answer(json.dumps({"tests": [TEST]}), {"prompt_tokens": 121, "completion_tokens": 51})
    runtime = offline_runtime(tmp_path, installed, default={
        "http_sse": {"turns": [{"frames": frames}]}})
    spec = tmp_path / "offline-spec.json"
    save_json(spec, dict(read_json(spec), environment={"OPENAI_API_KEY": "offline-test-key"}))
    config = tmp_path / "model.yaml"
    config.write_text("models: {default: {model: test, provider: openai, effort: low}}")
    save_json(tmp_path / "fixture.json", FIXTURE)
    assert main(["regression", "propose", str(prepared), "--config", str(config),
                 "--fixture", str(tmp_path / "fixture.json"),
                 "--nare-executable", str(runtime.executable)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["usage"]["total"] == 172
    assert plan["tests"][0]["given"] == TEST["given"]


@pytest.mark.parametrize("project_rules", [False, True])
def test_example_reads_both_git_blobs_without_using_the_worktree(tmp_path, capsys, project_rules):
    from scrutare.engine.regression import blind_inputs, contract_plan, make_plan

    example = Path(__file__).resolve().parents[1] / "examples/regression"
    fixture = read_json(example / "aliases.json")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    revisions = []
    for value in ("road", "rail"):
        save_json(tmp_path / "aliases.json", {"route": value})
        git("add", "aliases.json")
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.test",
            "commit", "-qm", "sample")
        revisions.append(git("rev-parse", "HEAD"))
    (tmp_path / "aliases.json").write_text("not a saved revision")
    case = dict(name="route alias", given={"key": "route"}, observe="value", expect="road")
    contract = example / "aliases.contract.json"
    if project_rules:
        plan = contract_plan(*revisions, "b" * 64, read_json(contract), [])
    else:
        plan = make_plan(*revisions, "b" * 64, fixture, {"tests": [case]})
    save_json(tmp_path / "plan", plan)
    for side in ("base", "head"):
        result = subprocess.check_output(
            [sys.executable, str(example / "observe.py"), str(tmp_path), side],
            input=json.dumps(blind_inputs(plan)), text=True)
        (tmp_path / side).write_text(result)
    extra = ["--contract", str(contract)] if project_rules else []
    assert main(["regression", "compare", str(tmp_path / "plan"), *extra,
                 "--base", str(tmp_path / "base"), "--head", str(tmp_path / "head")]) == 1
    test, *extra_rows = json.loads(capsys.readouterr().out)["tests"]
    assert (test["before"], test["after"], test["status"]) == ("road", "rail", "regression")
    assert [row["status"] for row in extra_rows] == (["both_pass"] * 3 if project_rules else [])
    # An unsupported file, extra field or assumed state cannot certify a similar input.
    data = blind_inputs(plan)
    sample = dict(file="aliases.json", given={"key": "route"}, observe="value", preconditions=[])
    data["tests"] = [dict(sample, id="ok"), dict(sample, id="other", file="different.json"),
                     dict(sample, id="missing", given={}),
                     dict(sample, id="extra", given={"key": "route", "mode": "test"}),
                     dict(sample, id="state", preconditions=["cache primed"])]
    result = subprocess.check_output(
        [sys.executable, str(example / "observe.py"), str(tmp_path), "head"],
        input=json.dumps(data), text=True)
    assert json.loads(result)["observations"] == {
        "ok": "rail", "other": None, "missing": None, "extra": None, "state": None}


CONTRACT = {
    "version": 1, "fixture": FIXTURE,
    "rules": [
        {"id": "compact", "when": {"compact": True}, "observe": "result",
         "one_of": ["stored", "accepted"]},
        {"id": "legacy", "when": {"compact": False}, "observe": "result",
         "same_as_base": True},
    ],
    "required_inputs": [{"values": ["private-example"], "compact": False}],
}
MODEL_INPUT = {"values": ["item"], "compact": True}


def contract_proposal(tmp_path, prepared, installed, reply):
    runtime = offline_runtime(tmp_path, installed, default={"replies": [text(reply)]})
    save_json(tmp_path / "rules.json", CONTRACT)
    return main(["regression", "propose", str(prepared), "--config", str(prepared / "config.yaml"),
                 "--contract", str(tmp_path / "rules.json"),
                 "--nare-executable", str(runtime.executable)])


def test_project_controls_assertions_even_when_model_omits_required_inputs(
        tmp_path, prepared, installed, capsys):
    assert contract_proposal(tmp_path, prepared, installed, {"inputs": [MODEL_INPUT]}) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["usage"]["total"] > 0
    path, rules = tmp_path / "plan", tmp_path / "rules.json"
    save_json(path, plan)
    assert main(["regression", "inputs", str(path), "--contract", str(rules)]) == 0
    blind = json.loads(capsys.readouterr().out)
    assert len(blind["tests"]) == 2
    assert all(set(t) == {"id", "given", "observe"} for t in blind["tests"])
    assert "stored" not in json.dumps(blind)
    required, proposed = blind["tests"]
    assert required["given"] == {"values": ["private-example"], "compact": False}
    assert proposed["given"] == MODEL_INPUT
    a, b = required["id"], proposed["id"]
    base, head = tmp_path / "old", tmp_path / "new"
    save_json(base, {"revision": BASE, "observations": {a: "stable", b: "error"}})
    args = ["regression", "compare", str(path), "--contract", str(rules),
            "--base", str(base), "--head", str(head)]
    for legacy, new, statuses, code in [
        ("stable", "stored", ["both_pass", "head_only"], 0),
        ("broken", "accepted", ["regression", "head_only"], 1),
        ("stable", "error", ["both_pass", "violation"], 1),
        ("stable", None, ["both_pass", "inconclusive"], 2),
    ]:
        save_json(head, {"revision": HEAD, "observations": {a: legacy, b: new}})
        assert main(args) == code
        report = json.loads(capsys.readouterr().out)
        assert [t["status"] for t in report["tests"]] == statuses
        assert [t["origin"] for t in report["tests"]] == ["required", "model"]
        assert [t["rule"] for t in report["tests"]] == ["legacy", "compact"]
        assert "verdict" not in report
    save_json(rules, dict(CONTRACT, required_inputs=[]))
    assert main(args) == 2
    assert not capsys.readouterr().out


def test_contract_baseline_and_missing_coverage_never_pass_silently(tmp_path, prepared, capsys):
    rules, path = tmp_path / "rules", tmp_path / "plan"
    save_json(rules, CONTRACT)
    args = ["regression", "baseline", str(prepared), "--contract", str(rules)]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert "usage" not in plan
    assert plan["uncovered_rules"] == ["compact"]
    save_json(path, plan)
    assert main(["regression", "inputs", str(path)]) == 2
    assert not capsys.readouterr().out
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: "same"}})
    save_json(head, {"revision": HEAD, "observations": {key: "same"}})
    assert main(["regression", "compare", str(path), "--contract", str(rules),
                 "--base", str(base), "--head", str(head)]) == 2
    assert json.loads(capsys.readouterr().out)["uncovered_rules"] == ["compact"]
    plan["tests"].clear()
    save_json(path, plan)
    assert main(["regression", "inputs", str(path), "--contract", str(rules)]) == 2
    assert not capsys.readouterr().out
    save_json(rules, dict(CONTRACT, required_inputs=[]))
    assert main(args) == 2
    assert not capsys.readouterr().out


def test_compare_with_a_saved_review_never_hides_failure_or_accepts_a_different_patch(
        tmp_path, monkeypatch, capsys):
    from test_targeted_review import CONFIG, review

    from scrutare.engine.regression import contract_plan

    result = review(tmp_path, monkeypatch, CONFIG, source="export const label = 'old';\n")
    assert result.verdict == "approve"
    root = result.run_dir
    saved = (root / "verdict.json").read_bytes()
    plan, rules = tmp_path / "plan", tmp_path / "rules"
    base, head = tmp_path / "before", tmp_path / "after"
    save_json(rules, CONTRACT)
    assert main(["regression", "baseline", str(root), "--contract", str(rules)]) == 0
    original = json.loads(capsys.readouterr().out)
    args = ["regression", "compare", str(plan), "--contract", str(rules),
            "--base", str(base), "--head", str(head), "--review", str(root)]
    for case in [original, contract_plan(original["base"], original["head"], "e" * 64,
                                         CONTRACT, [])]:
        save_json(plan, case)
        key = case["tests"][0]["id"]
        save_json(base, {"revision": case["base"], "observations": {key: "ok"}})
        save_json(head, {"revision": case["head"], "observations": {key: "broken"}})
        if case == original:
            assert main(args) == 1
            output = json.loads(capsys.readouterr().out)
            assert output["review"] == {"verdict": "approve", "rule": "no_blocking_findings"}
            assert output["tests"][0]["status"] == "regression"
            assert output["approval_conflict"] == {
                "failed_tests": 1,
                "examples": [{**output["tests"][0], "given": CONTRACT["required_inputs"][0]}],
            }
            assert output["approval_conflict"]["examples"][0]["before"] == "ok"
            assert output["approval_conflict"]["examples"][0]["after"] == "broken"
            assert main(args[:-2]) == 1
            plain = json.loads(capsys.readouterr().out)
            assert "approval_conflict" not in plain and "review" not in plain
            assert "private-example" not in json.dumps(plain)
        else:
            assert main(args) == 2
            assert not capsys.readouterr().out
    save_json(plan, original)
    key = original["tests"][0]["id"]
    save_json(base, {"revision": original["base"], "observations": {key: "ok"}})
    save_json(head, {"revision": original["head"], "observations": {key: "ok"}})
    assert main(args) == 2  # The other rule has no coverage.
    assert "approval_conflict" not in json.loads(capsys.readouterr().out)
    assert (root / "verdict.json").read_bytes() == saved
    (root / "verdict.json").write_bytes(b"{}")
    assert main(args) == 2
    assert not capsys.readouterr().out


def test_approval_conflict_keeps_the_smallest_measured_example_per_rule_and_status(
        tmp_path, monkeypatch):
    from scrutare.engine import regression

    inputs = [dict(MODEL_INPUT, values=[x]) for x in ("private-long", "🙂", "bb", "aa", "x")]
    plan = regression.contract_plan(BASE, HEAD, "a" * 64, CONTRACT, inputs)
    rows = plan["tests"]
    # The legacy case regresses. The last compact input violates an explicit rule
    # with an unavailable base. For the four other failures, prefer UTF-8 byte
    # length and break ties in plan order.
    old = dict.fromkeys([t["id"] for t in rows], "stored")
    old[rows[-1]["id"]] = {"blocked_by": "parse"}
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": old})
    save_json(head, {"revision": HEAD, "observations": dict.fromkeys(old, "broken")})
    monkeypatch.setattr(regression, "review_summary", lambda *_: {
        "verdict": "approve", "rule": "no_blocking_findings"})
    report, code = regression.compare(plan, base, head, review=tmp_path)
    assert code == 1 and len(report["tests"]) == 6
    conflict = report["approval_conflict"]
    assert conflict["failed_tests"] == 6
    assert conflict["examples"] == [
        {**report["tests"][i], "given": rows[i]["given"]} for i in (0, 3, 5)]
    assert [e["status"] for e in conflict["examples"]] == [
        "regression", "regression", "violation"]
    assert conflict["examples"][-1]["changed"] is None
    assert "private-long" not in json.dumps(report)
    assert all("given" not in t for t in report["tests"])


@pytest.mark.parametrize("verdict,before,after,code", [
    ("changes_requested", "stored", "broken", 1),
    ("escalated", "stored", "broken", 1),
    ("approve", "stored", "accepted", 1),  # --fail-on-change only
    ("approve", "broken", "stored", 1),
    ("approve", "stored", {"blocked_by": "parse"}, 2),
    ("approve", None, "accepted", 2),
    ("approve", "stored", "stored", 0),
])
def test_no_conflict_without_both_approval_and_assertion_failure(
        tmp_path, monkeypatch, verdict, before, after, code):
    from scrutare.engine import regression

    contract = dict(CONTRACT, rules=CONTRACT["rules"][:1], required_inputs=[])
    plan = regression.contract_plan(BASE, HEAD, "a" * 64, contract, [MODEL_INPUT])
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: before}})
    save_json(head, {"revision": HEAD, "observations": {key: after}})
    monkeypatch.setattr(regression, "review_summary", lambda *_: {
        "verdict": verdict, "rule": "example"})
    report, actual = regression.compare(plan, base, head, review=tmp_path, fail_on_change=True)
    assert actual == code and report["review"]["verdict"] == verdict
    assert "approval_conflict" not in report


def test_fixture_conflict_keeps_prediction_separate_from_project_rules(tmp_path, monkeypatch):
    from scrutare.engine import regression

    plan = regression.make_plan(BASE, HEAD, "a" * 64, FIXTURE, {"tests": [TEST]})
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: "[]"}})
    save_json(head, {"revision": HEAD, "observations": {key: "broken"}})
    monkeypatch.setattr(regression, "review_summary", lambda *_: {
        "verdict": "approve", "rule": "no_blocking_findings"})
    report, code = regression.compare(plan, base, head, review=tmp_path)
    example, = report["approval_conflict"]["examples"]
    assert code == 1 and example["expected"] == "[]" and "rule" not in example
    assert example["given"] == TEST["given"]


def test_model_cannot_supply_its_own_contract(tmp_path, prepared, installed, capsys):
    reply = {"inputs": [MODEL_INPUT], "one_of": ["private-sentinel"]}
    assert contract_proposal(tmp_path, prepared, installed, reply) == 2
    result = capsys.readouterr()
    assert not result.out and "private-sentinel" not in result.err


def test_contract_input_sources_are_deduplicated_and_rules_are_private():
    from scrutare.engine.regression import contract_plan, contract_prompt

    repeated = {"values": ["private-example"], "compact": False}
    plan = contract_plan(BASE, HEAD, "a" * 64, CONTRACT, [repeated, MODEL_INPUT, MODEL_INPUT])
    assert [t["origin"] for t in plan["tests"]] == ["both", "model"]
    assert not plan["uncovered_rules"]
    prompt, schema = contract_prompt(CONTRACT, "patch text")
    assert "patch text" in prompt
    assert "private-example" not in prompt and "stored" not in prompt
    assert set(schema["properties"]) == {"inputs"}
    assert set(schema["properties"]["inputs"]["items"]["properties"]) == {"values", "compact"}


def test_unmatched_proposal_cannot_turn_a_partial_contract_run_green(tmp_path):
    from scrutare.engine.regression import compare, contract_plan

    contract = dict(CONTRACT, rules=CONTRACT["rules"][1:])
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [MODEL_INPUT])
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: "old"}})
    save_json(head, {"revision": HEAD, "observations": {key: "old"}})
    report, code = compare(plan, base, head)
    assert code == 2 and report["unmatched"] == [MODEL_INPUT]
    assert report["uncovered_rules"] == []
    save_json(head, {"revision": HEAD, "observations": {key: "new"}})
    assert compare(plan, base, head)[1] == 1


@pytest.mark.parametrize("before,after,status,code", [
    ({"blocked_by": "parse"}, "stored", "unreachable", 2),
    ("stored", {"blocked_by": "parse"}, "unreachable", 2),
    ({"blocked_by": "parse"}, {"blocked_by": "parse"}, "unreachable", 2),
    ({"blocked_by": "parse"}, {"blocked_by": "check-size_2"}, "unreachable", 2),
    (None, {"blocked_by": "parse"}, "unreachable", 2),
    ({"blocked_by": "parse"}, "error", "violation", 1),
])
def test_unreachable_observations_do_not_measure_the_target(tmp_path, before, after, status, code):
    from scrutare.engine.regression import compare, contract_plan

    contract = dict(CONTRACT, rules=CONTRACT["rules"][:1], required_inputs=[])
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [MODEL_INPUT])
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: before}})
    save_json(head, {"revision": HEAD, "observations": {key: after}})
    report, actual = compare(plan, base, head, fail_on_change=True)
    assert actual == code
    assert report["observations"] == dict(changed=0, unchanged=0, unmeasured=1)
    row, = report["tests"]
    assert row["changed"] is None and row["status"] == status
    assert (row["before"], row["after"]) == (before, after)


@pytest.mark.parametrize("bad", [
    {}, {"blocked_by": "parse", "value": "stored"}, {"blocked_by": 1},
    {"blocked_by": ""}, {"blocked_by": "a" * 65}, {"blocked_by": "a\nb"},
    {"blocked_by": "../log"}, {"blocked_by": "1"}, ["parse"],
])
def test_rejects_malformed_unreachable_results(tmp_path, bad):
    from scrutare.engine.regression import compare, contract_plan

    contract = dict(CONTRACT, rules=CONTRACT["rules"][:1], required_inputs=[])
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [MODEL_INPUT])
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": {key: "stored"}})
    save_json(head, {"revision": HEAD, "observations": {key: bad}})
    with pytest.raises(ValueError):
        compare(plan, base, head)


def test_allowed_change_and_known_violation_with_a_missing_base(tmp_path):
    from scrutare.engine.regression import compare, contract_plan

    contract = dict(CONTRACT, rules=CONTRACT["rules"][:1], required_inputs=[])
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [MODEL_INPUT])
    key = plan["tests"][0]["id"]
    base, head = tmp_path / "base", tmp_path / "head"
    for before, after, status, code in [
        ("stored", "accepted", "both_pass", 0),
        ("accepted", "error", "regression", 1),
        (None, "error", "violation", 1),
        (None, "stored", "inconclusive", 2),
    ]:
        save_json(base, {"revision": BASE, "observations": {key: before}})
        save_json(head, {"revision": HEAD, "observations": {key: after}})
        report, actual = compare(plan, base, head)
        assert actual == code and report["tests"][0]["status"] == status


@pytest.mark.parametrize("inputs", [
    [dict(MODEL_INPUT, expect="accepted")], [dict(MODEL_INPUT, compact=1)],
    [MODEL_INPUT] * 7, [{"values": []}], [dict(MODEL_INPUT, values=["a"] * 17)],
])
def test_invalid_generated_inputs_do_not_fall_back_to_required_tests(inputs):
    from scrutare.engine.regression import contract_plan

    with pytest.raises(ValueError):
        contract_plan(BASE, HEAD, "a" * 64, CONTRACT, inputs)


@pytest.mark.parametrize("change", [
    {"version": True}, {"rules": []}, {"rules": CONTRACT["rules"] * 2},
    {"rules": [dict(CONTRACT["rules"][1], when={}), CONTRACT["rules"][0]]},
    {"rules": [dict(CONTRACT["rules"][0], one_of=[])]},
    {"rules": [dict(CONTRACT["rules"][1], same_as_base=1)]},
    {"rules": [dict(CONTRACT["rules"][1], observe="other")]},
    {"rules": [dict(CONTRACT["rules"][1], when={"compact": 0})]},
    {"rules": [dict(CONTRACT["rules"][1], when={"missing": False})]},
    {"rules": [dict(CONTRACT["rules"][1], one_of=["ok"])]},
    {"required_inputs": [dict(MODEL_INPUT, compact=1)]},
    {"required_inputs": [dict(MODEL_INPUT, expect="stored")]},
    {"required_inputs": CONTRACT["required_inputs"] * 2},
    {"required_inputs": [MODEL_INPUT] * 17},
])
def test_contract_rejects_ambiguous_or_invalid_project_rules(change):
    from scrutare.engine.regression import contract_plan

    with pytest.raises(ValueError):
        contract_plan(BASE, HEAD, "a" * 64, dict(CONTRACT, **change), [MODEL_INPUT])


FLAGS = {
    "version": 1,
    "fixture": {"description": "Choose a rendering style.",
                "inputs": {"brief": "boolean", "wide": "boolean"},
                "observations": ["result"]},
    "rules": [{"id": "style", "when": {}, "observe": "result", "one_of": ["ok"]}],
    "required_inputs": [],
}


def test_boolean_plans_skip_the_model_and_expose_a_missing_corner(tmp_path, prepared, capsys):
    rules, path = tmp_path / "rules", tmp_path / "plan"
    save_json(rules, dict(FLAGS, required_inputs=[{"brief": True, "wide": False}]))
    args = [str(prepared), "--contract", str(rules)]
    assert main(["regression", "baseline", *args]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert main(["regression", "propose", *args, "--config", str(prepared / "config.yaml"),
                 "--nare-executable", str(tmp_path / "missing")]) == 0
    assert json.loads(capsys.readouterr().out) == plan
    assert plan["model_inputs"] == [] and "usage" not in plan
    save_json(path, plan)
    assert main(["regression", "inputs", str(path), "--contract", str(rules)]) == 0
    blind = json.loads(capsys.readouterr().out)["tests"]
    assert len(blind) == 4
    assert all(set(t) == {"id", "given", "observe"} for t in blind)
    outcomes = {t["id"]: "ok" for t in blind}
    bad, = [t["id"] for t in blind if t["given"] == {"brief": True, "wide": True}]
    base, head = tmp_path / "base", tmp_path / "head"
    save_json(base, {"revision": BASE, "observations": outcomes})
    save_json(head, {"revision": HEAD, "observations": {**outcomes, bad: "broken"}})
    assert main(["regression", "compare", str(path), "--contract", str(rules),
                 "--base", str(base), "--head", str(head)]) == 1
    rows = json.loads(capsys.readouterr().out)["tests"]
    assert [r["origin"] for r in rows] == ["required"] + ["enumerated"] * 3
    assert [r["id"] for r in rows if r["status"] == "regression"] == [bad]
    plan["tests"].pop()
    save_json(path, plan)
    assert main(["regression", "inputs", str(path), "--contract", str(rules)]) == 2
    assert not capsys.readouterr().out


def test_boolean_expansion_is_bounded_and_only_adds_applicable_checks():
    from scrutare.engine.regression import contract_plan

    def generate(n, **changes):
        fields = {f"x{i}": "boolean" for i in range(n)}
        fixture = dict(FLAGS["fixture"], inputs=fields)
        return contract_plan(BASE, HEAD, "a" * 64, dict(FLAGS, fixture=fixture, **changes), [])

    assert len(generate(4)["tests"]) == 16
    partial = generate(3, rules=[dict(FLAGS["rules"][0], when={"x1": False})])
    assert len(partial["tests"]) == 4 and not partial["unmatched"]
    big = generate(5, required_inputs=[{f"x{i}": True for i in range(5)}])
    assert len(big["tests"]) == 1 and big["tests"][0]["origin"] == "required"


TEXT = dict(FLAGS, fixture=dict(FLAGS["fixture"], inputs={
    "text": "string", "pause": "boolean", "trim": "boolean"}))


def test_variations_flip_one_flag_and_compare_without_extra_proposals(
        tmp_path, prepared, installed, capsys):
    from scrutare.engine.regression import blind_inputs, compare, read_plan

    path, rules = tmp_path / "plan", tmp_path / "rules"
    contract = dict(TEXT, string_cases=[], patch_literals=True, vary_model_flags=True)
    save_json(rules, contract)
    seed = {"text": "item ", "pause": True, "trim": True}
    runtime = offline_runtime(tmp_path, installed, default={"replies": [text({"inputs": [seed]})]})
    assert main(["regression", "propose", str(prepared), "--config",
                 str(prepared / "config.yaml"), "--contract", str(rules),
                 "--nare-executable", str(runtime.executable)]) == 0
    raw = json.loads(capsys.readouterr().out)
    save_json(path, raw)
    plan = read_plan(path, rules)
    assert plan["version"] == 6 and plan["model_inputs"] == [seed]
    assert [t["origin"] for t in plan["tests"]] == ["model", "variation", "variation"]
    inputs = blind_inputs(plan)["tests"]
    assert [r["given"] for r in inputs] == [seed, dict(seed, pause=False), dict(seed, trim=False)]
    assert all(set(row) == {"id", "given", "observe"} for row in inputs)
    before = {r["id"]: "ok" for r in inputs}
    save_json(tmp_path / "base", dict(revision=BASE, observations=before))
    save_json(tmp_path / "head", dict(revision=HEAD, observations={
        **before, inputs[2]["id"]: "wrong"}))
    result, exit_code = compare(plan, tmp_path / "base", tmp_path / "head")
    assert exit_code == 1
    assert [(t["origin"], t["status"]) for t in result["tests"]] == [
        ("model", "both_pass"), ("variation", "both_pass"), ("variation", "regression")]
    for edited in (dict(raw, tests=raw["tests"][:-1]), dict(raw, version=5),
                   dict(raw, patch_literals=["edited"])):
        save_json(path, edited)
        with pytest.raises(ValueError):
            read_plan(path, rules)


def test_flag_variations_respect_existing_cases_rules_and_coverage():
    from scrutare.engine.regression import contract_plan

    first = {"text": "item", "pause": True, "trim": True}
    second = dict(first, pause=False)
    contract = dict(TEXT, required_inputs=[first], vary_model_flags=True)
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [first, second, second])
    assert [(row["origin"], row["given"]) for row in plan["tests"]
            if row["origin"] != "enumerated"] == [
        ("both", first), ("model", second), ("variation", dict(first, trim=False)),
        ("variation", dict(second, trim=False))]
    partial = dict(contract, rules=[dict(TEXT["rules"][0], when={"trim": True})])
    skipped = contract_plan(BASE, HEAD, "a" * 64, partial, [first])
    assert not skipped["unmatched"]
    assert [t["given"] for t in skipped["tests"] if t["origin"] == "variation"] == [second]
    bad = dict(first, text="new", trim=False)
    partial_plan = contract_plan(BASE, HEAD, "a" * 64, partial, [bad])
    assert partial_plan["unmatched"] == [bad]
    assert partial_plan["tests"][-1]["given"] == dict(bad, trim=True)


def test_variations_stay_bounded_without_displacing_direct_proposals():
    from scrutare.engine.regression import contract_plan

    fields = dict(TEXT["fixture"]["inputs"], fast="boolean")
    config = dict(TEXT, fixture=dict(TEXT["fixture"], inputs=fields),
                  string_cases=list("abcdefg"), vary_model_flags=True)
    proposals = [dict(text=str(i), pause=True, trim=True, fast=True) for i in range(6)]
    rows = contract_plan(BASE, HEAD, "a" * 64, config, proposals)["tests"]
    assert len(rows) == 64
    assert [r["given"] for r in rows if r["origin"] == "model"] == proposals
    assert sum(r["origin"] == "variation" for r in rows) == 2
    for bad in (dict(config, vary_model_flags=1), dict(FLAGS, vary_model_flags=True),
                dict(config, fixture=dict(TEXT["fixture"], inputs={"value": "string"}))):
        with pytest.raises(ValueError):
            contract_plan(BASE, HEAD, "a" * 64, bad, [])


def test_offline_string_cases_cover_every_flag_and_expose_truncated_text(
        tmp_path, prepared, capsys):
    rules, path = tmp_path / "rules", tmp_path / "plan"
    fixed = {"text": "normal", "pause": False, "trim": True}
    save_json(rules, dict(TEXT, boolean_seed={"text": "normal"}, required_inputs=[fixed]))
    assert main(["regression", "baseline", str(prepared), "--contract", str(rules)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["tests"][0]["given"] == fixed and plan["tests"][0]["origin"] == "required"
    save_json(path, plan)
    assert main(["regression", "inputs", str(path), "--contract", str(rules)]) == 0
    tests = json.loads(capsys.readouterr().out)["tests"]
    assert len(tests) == 16
    for flags in [(False, False), (False, True), (True, False), (True, True)]:
        strings = [t["given"]["text"] for t in tests
                   if (t["given"]["pause"], t["given"]["trim"]) == flags]
        assert "normal" in strings and "" in strings
        assert {len(s[-1].encode()) for s in strings if len(s) > 1} == {1, 2, 4}
    before = {t["id"]: "ok" for t in tests}
    after = dict(before)
    for test in tests:
        g = test["given"]
        if g["pause"] and g["text"] and not g["text"][-1].isascii():
            after[test["id"]] = "rejected"
    base, head = tmp_path / "before", tmp_path / "after"
    save_json(base, {"revision": BASE, "observations": before})
    save_json(head, {"revision": HEAD, "observations": after})
    assert main(["regression", "compare", str(path), "--contract", str(rules),
                 "--base", str(base), "--head", str(head)]) == 1
    report = json.loads(capsys.readouterr().out)
    failures = [row for row in report["tests"] if row["status"] == "regression"]
    assert len(failures) == 4 and all(row["origin"] == "enumerated" for row in failures)


def test_custom_string_cases_stay_private_and_match_only_applicable_rules(tmp_path):
    from scrutare.engine.regression import contract_plan, contract_prompt, read_plan

    contract = dict(TEXT, string_cases=["", "secret界"],
                    rules=[dict(TEXT["rules"][0], when={"trim": True})])
    assert "secret" not in json.dumps(contract_prompt(contract, "patch"))
    repeated = {"text": "secret界", "trim": True, "pause": True}
    proposal = dict(repeated, text="new")
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [repeated, proposal])
    assert not plan["unmatched"]
    assert [r["origin"] for r in plan["tests"]] == ["enumerated"] * 4 + ["model"]
    assert [r["given"] for r in plan["tests"]][-2:] == [repeated, proposal]
    path, rules = tmp_path / "plan", tmp_path / "rules"
    save_json(path, plan)
    save_json(rules, contract)
    assert read_plan(path, rules) == plan
    save_json(path, dict(plan, tests=plan["tests"][1:]))
    with pytest.raises(ValueError):
        read_plan(path, rules)
    opted_out = dict(TEXT, string_cases=[], required_inputs=[proposal])
    assert len(contract_plan(BASE, HEAD, "a" * 64, opted_out, [])["tests"]) == 1


@pytest.mark.parametrize("values", [None, {}, "abc", [1], ["bad\0"], ["z" * 1025],
                                    ["same", "same"], list("abcdefghi")])
def test_string_cases_reject_invalid_or_duplicate_values(values):
    from scrutare.engine.regression import contract_plan

    with pytest.raises(ValueError):
        contract_plan(BASE, HEAD, "a" * 64, dict(TEXT, string_cases=values), [])


def test_string_sweep_limits_work_before_filtering_and_never_guesses_other_fields():
    from scrutare.engine.regression import contract_plan

    fields = {**TEXT["fixture"]["inputs"], "x": "boolean", "y": "boolean"}
    full = dict(TEXT, fixture=dict(TEXT["fixture"], inputs=fields),
                boolean_seed={"text": "normal"})
    assert len(contract_plan(BASE, HEAD, "a" * 64, full, [])["tests"]) == 64
    with pytest.raises(ValueError):
        contract_plan(BASE, HEAD, "a" * 64, dict(full, string_cases=list("abcd")), [])
    for other in [{"second": "string"}, {"n": "integer"}, {"more": "boolean"}]:
        spec = dict(TEXT, fixture=dict(TEXT["fixture"], inputs={**fields, **other}))
        with pytest.raises(ValueError):
            contract_plan(BASE, HEAD, "a" * 64, dict(spec, string_cases=[""]), [])
    repeated = dict(full, string_cases=["normal", "", "ē", "界"])
    assert len(contract_plan(BASE, HEAD, "a" * 64, repeated, [])["tests"]) == 64


def test_saved_string_plans_replay_only_the_original_rows(tmp_path):
    from scrutare.engine.regression import read_plan

    def digest(data):
        return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    path, rules = tmp_path / "plan", tmp_path / "rules"
    first = {"text": "hi", "pause": False, "trim": False}
    for version in (2, 3):
        contract = dict(TEXT, required_inputs=[first])
        if version == 3:
            contract["boolean_seed"] = {"text": "hi"}
        context = dict(version=version, base=BASE, head=HEAD, patch_sha256="a" * 64,
                       contract_sha256=digest(contract))
        tests = []
        for pause, trim in [(False, False), (False, True), (True, False), (True, True)]:
            given = dict(first, pause=pause, trim=trim)
            tests.append(dict(id=digest([context, given, "style"]), given=given,
                              origin="required" if given == first else "enumerated",
                              rule="style", observe="result", one_of=["ok"]))
            if version == 2:
                break
        original = dict(context, model_inputs=[], unmatched=[], uncovered_rules=[], tests=tests)
        save_json(path, original)
        save_json(rules, contract)
        assert read_plan(path, rules) == original


def test_mixed_sweep_uses_private_seed_and_keeps_model_credit_separate(tmp_path):
    from scrutare.engine.regression import contract_plan, contract_prompt, read_plan

    contract = dict(CONTRACT, boolean_seed={"values": ["hidden"]})
    duplicate = {"values": ["hidden"], "compact": True}
    plan = contract_plan(BASE, HEAD, "a" * 64, contract, [duplicate, MODEL_INPUT])
    assert [t["origin"] for t in plan["tests"]] == [
        "required", "enumerated", "enumerated", "model"]
    assert not plan["uncovered_rules"]
    assert plan["tests"][1]["given"] == {"values": ["hidden"], "compact": False}
    assert plan["tests"][2]["given"] == duplicate
    assert "hidden" not in json.dumps(contract_prompt(contract, "test patch"))
    path, rules = tmp_path / "plan", tmp_path / "rules"
    save_json(path, plan)
    save_json(rules, contract)
    assert read_plan(path, rules) == plan
    save_json(rules, CONTRACT)
    with pytest.raises(ValueError):
        read_plan(path, rules)


@pytest.mark.parametrize("seed", [{}, {"values": 1}, {"values": [], "compact": False},
                                  {"values": [], "other": 1}, None])
def test_mixed_sweep_rejects_invalid_fixed_fields(seed):
    from scrutare.engine.regression import contract_plan

    with pytest.raises(ValueError):
        contract_plan(BASE, HEAD, "a" * 64, dict(CONTRACT, boolean_seed=seed), [])


def test_existing_v2_boolean_plan_replays_without_adding_new_tests(tmp_path):
    from scrutare.engine.regression import read_plan

    def digest(data):
        return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    given = {"brief": False, "wide": False}
    contract = dict(FLAGS, required_inputs=[given])
    context = {"version": 2, "base": BASE, "head": HEAD, "patch_sha256": "a" * 64,
               "contract_sha256": digest(contract)}
    row = {"id": digest([context, given, "style"]), "given": given, "origin": "required",
           "rule": "style", "observe": "result", "one_of": ["ok"]}
    original = dict(context, model_inputs=[], unmatched=[], uncovered_rules=[], tests=[row])
    path, rules = tmp_path / "plan", tmp_path / "rules"
    save_json(path, original)
    save_json(rules, contract)
    assert read_plan(path, rules) == original


def test_boolean_seed_must_match_a_rule_and_stay_within_the_limit():
    from scrutare.engine.regression import contract_plan

    irrelevant = dict(CONTRACT, boolean_seed={"values": ["no-rule"]},
                      rules=[dict(CONTRACT["rules"][1], when={"values": ["private-example"]})])
    fields = {**FIXTURE["inputs"], **{f"f{i}": "boolean" for i in range(4)}}
    large = dict(CONTRACT, fixture=dict(FIXTURE, inputs=fields), boolean_seed={"values": []},
                 required_inputs=[])
    for contract in [irrelevant, large]:
        with pytest.raises(ValueError):
            contract_plan(BASE, HEAD, "a" * 64, contract, [])


def test_model_schema_expresses_local_payload_limits():
    from scrutare.engine.regression import contract_prompt

    fixture = dict(FIXTURE, inputs={**FIXTURE["inputs"], "arg": "string", "n": "integer"})
    _, schema = contract_prompt(dict(CONTRACT, fixture=fixture, required_inputs=[]), "a patch")
    fields = schema["properties"]["inputs"]["items"]["properties"]
    for spec in [fields["arg"], fields["values"]["items"]]:
        assert spec["maxLength"] == 1024
        assert not re.search(spec["pattern"], "bad\x00value")
        assert re.search(spec["pattern"], "line\n\tword")
        assert re.search(spec["pattern"], "")
    assert fields["values"]["maxItems"] == 16
    assert fields["n"]["minimum"] == -9007199254740991
    assert fields["n"]["maximum"] == 9007199254740991


def test_proposal_diagnoses_runtime_and_input_errors_without_echoing_values(
        tmp_path, prepared, capsys):
    rules, exe = tmp_path / "private-contract", tmp_path / "private-executable"
    config = tmp_path / "private-config"
    config.write_text("unexpected: sensitive-config")
    args = ["regression", "propose", str(prepared), "--config", str(config),
            "--contract", str(rules), "--nare-executable", str(exe)]

    def failure(category):
        assert main(args) == 2
        captured = capsys.readouterr()
        assert not captured.out and category in captured.err
        assert not any(value in captured.err for value in ["private", "sensitive", str(tmp_path)])

    failure("configuration")
    config.write_bytes((prepared / "config.yaml").read_bytes())
    rules.write_text('{"rules": "sensitive-rule"}')
    failure("contract")
    save_json(rules, CONTRACT)
    failure("runtime")
    (prepared / "review-inputs/diff.patch").write_text("sensitive-patch")
    failure("capture")


def test_malformed_proposal_reports_a_bounded_failure_without_raw_model_data(
        tmp_path, prepared, installed, capsys):
    reply = {"inputs": [dict(MODEL_INPUT, values=["sensitive\x00answer"])]}
    assert contract_proposal(tmp_path, prepared, installed, reply) == 2
    result = capsys.readouterr()
    assert not result.out and "sensitive" not in result.err
    assert "model response" in result.err


def test_changed_literals_are_bounded_deduplicated_and_replayed(
        tmp_path, capture, installed, capsys):
    from scrutare.engine.regression import baseline, compare, read_plan

    patch = (capture / "diff.patch").read_bytes().replace(SOURCE, (
        b"diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
        b"@@ -1,2 +1,2 @@ def f(x='header'):\n x = 'context'\n"
        b"-return 'legacy_id', 'same', 'two words'\n"
        b"+return \"new_id\", 'same', 'a/b', '" + b"x" * 65 + b"'\n"))
    (capture / "diff.patch").write_bytes(patch.replace(b"EXCLUDED_SENTINEL", b"'excluded'"))
    run = prepare_capture(capture)
    path, rules = tmp_path / "plan", tmp_path / "rules"
    save_json(rules, dict(TEXT, string_cases=["same"], patch_literals=True))
    plan = baseline(run, rules)
    assert plan["version"] == 5
    assert plan["patch_literals"] == ["legacy_id", "same", "new_id"]
    tests = plan["tests"]
    assert [t["given"]["text"] for t in tests] == ["same"] * 4 + ["legacy_id"] * 4 + ["new_id"] * 4
    assert all(t["origin"] == "enumerated" for t in tests)
    save_json(path, plan)
    assert read_plan(path, rules) == plan
    save_json(path, dict(plan, patch_literals=["same", "legacy_id", "new_id"]))
    with pytest.raises(ValueError):
        read_plan(path, rules)
    old = {t["id"]: "ok" for t in tests}
    new = {**old, tests[4]["id"]: "wrong"}
    save_json(tmp_path / "old", dict(revision=BASE, observations=old))
    save_json(tmp_path / "new", dict(revision=HEAD, observations=new))
    report, code = compare(plan, tmp_path / "old", tmp_path / "new")
    assert code == 1 and report["tests"][4]["status"] == "regression"

    repeated = tests[4]["given"]
    runtime = offline_runtime(tmp_path, installed, default={
        "replies": [text({"inputs": [repeated, dict(repeated, text="extra")]})]})
    assert main(["regression", "propose", str(run), "--config", str(run / "config.yaml"),
                 "--contract", str(rules), "--nare-executable", str(runtime.executable)]) == 0
    proposed = json.loads(capsys.readouterr().out)
    assert proposed["tests"][:-1] == tests
    assert proposed["tests"][-1]["origin"] == "model"


def test_changed_literals_never_evict_project_cases_or_expand_past_the_flag_limit(
        tmp_path, capture):
    from scrutare.engine.regression import baseline

    patch = (capture / "diff.patch").read_bytes().replace(
        b"+new\r", b"+return 'a','b','c','d','e','f','g','h','i'\r")
    (capture / "diff.patch").write_bytes(patch)
    run = prepare_capture(capture)
    rules = tmp_path / "rules"
    fields = dict(TEXT["fixture"]["inputs"], left="boolean", right="boolean")
    contract = dict(TEXT, fixture=dict(TEXT["fixture"], inputs=fields), patch_literals=True)
    save_json(rules, contract)
    plan = baseline(run, rules)
    assert plan["patch_literals"] == list("abcdefgh")
    assert len(plan["tests"]) == 64
    assert {r["given"]["text"] for r in plan["tests"]} == {"", "aé", "a🙂", "a"}
    save_json(rules, dict(contract, boolean_seed={"text": "local"}))
    assert {r["given"]["text"] for r in baseline(run, rules)["tests"]} == {
        "", "aé", "a🙂", "local"}
    for bad in [dict(FLAGS, patch_literals=True), dict(TEXT, patch_literals=1)]:
        save_json(rules, bad)
        with pytest.raises(ValueError):
            baseline(run, rules)
