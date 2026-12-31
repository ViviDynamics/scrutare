"""The hosted QA build runs without access to GitHub."""

import hashlib
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import yaml
from nare_pin import RELEASE

ROOT = Path(__file__).parents[1]


def test_qa_build_uses_the_pinned_runtime_without_cloning():
    dockerfile = (ROOT / "qa.Dockerfile").read_text()
    assert "git clone" not in dockerfile
    assert not re.search(r"(?:FROM |--from=)ghcr\.io/vividynamics/nare[:@]", dockerfile)
    assert re.search(
        r"^FROM ghcr\.io/vividynamics/qare-core:[0-9.]+@sha256:[0-9a-f]{64} AS nare-source$",
        dockerfile, re.MULTILINE,
    )
    assert f"nare-{RELEASE}-py3-none-any.whl" in dockerfile
    assert "--require-hashes -r /tmp/nare-requirements.txt" in dockerfile
    assert "uv venv --python /usr/local/bin/python /opt/nare" in dockerfile
    assert "uv pip check --python /opt/nare/bin/python" in dockerfile
    assert 'test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"' in dockerfile
    assert "SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare/bin/nare" in dockerfile


def test_qa_build_includes_only_the_tracked_priority_skill_inputs():
    rules = (ROOT / "qa.Dockerfile.dockerignore").read_text().splitlines()
    prefix = ".agents/skills/scrutare-priorities/"
    assert ".agents" in rules
    assert {line for line in rules if line.startswith("!" + prefix)} == {
        "!" + prefix + item for item in (
            "SKILL.md", "agents/openai.yaml", "assets/example.yaml", "scripts/preview.py")
    }


def _assert_trigger_guard(caller):
    pr = (
        "github.event_name == 'pull_request' && "
        "(github.head_ref != 'qa-assets' || github.event.pull_request.head.repo.fork) && "
        "github.event.pull_request.state == 'open' && "
        "(github.event.action != 'edited' || github.event.changes.body != null)"
    )
    main = (
        "(github.event_name == 'schedule' || github.event_name == 'workflow_dispatch') && "
        "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    assert caller["if"] == f"({pr}) || ({main})"


def test_description_edits_verify_without_title_edits_cancelling_active_runs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert set(events["pull_request"]["types"]) == {"opened", "reopened", "synchronize", "edited"}
    _assert_trigger_guard(workflow["jobs"]["qare"])
    group = workflow["concurrency"]["group"]
    assert group == (
        "qare-${{ github.event.action == 'edited' && github.event.changes.body == null && "
        "format('metadata-{0}', github.run_id) || github.event_name == 'pull_request' && "
        "format('pr-{0}', github.event.number) || github.ref }}"
    )
    assert workflow["concurrency"]["cancel-in-progress"] is True


def test_pr_planner_groups_three_criteria_and_judges_each_separately():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    inputs = workflow["jobs"]["qare"]["with"]
    assert inputs.get("plan-batch-size") == "3"
    assert inputs.get("verify-batch-size", "1") == "1"


def test_planner_omits_the_generated_nare_lock_but_the_qa_build_uses_it():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    inputs = workflow["jobs"]["qare"]["with"]
    lock = ".qa/nare-requirements.txt"
    assert inputs.get("planner-diff-exclude") == lock
    assert f"COPY {lock} /tmp/nare-requirements.txt" in (ROOT / "qa.Dockerfile").read_text()


OUTPUT_BUDGET = (
    "${{ github.event_name == 'pull_request' && "
    "(github.event.pull_request.additions >= 10000 || "
    "github.event.pull_request.deletions >= 10000) "
    "&& '24576' || '32768' }}"
)


def test_grouped_planning_leaves_room_for_the_answer_after_reasoning():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    inputs = workflow["jobs"]["qare"]["with"]
    assert inputs.get("max-output-tokens") == OUTPUT_BUDGET
    assert inputs.get("nare-context-window") == "262144"


def test_qa_vm_only_allows_the_package_hosts_and_apt_service_lookup():
    caller = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())["jobs"]["qare"]
    assert caller["with"]["execute-vm"] == "block"
    assert caller["uses"].endswith("@" + caller["with"]["qare-ref"])
    profile = yaml.safe_load((ROOT / ".qa/config.yml").read_text())
    assert sorted(profile["outbound"]["hosts"]) == [
        "_http._tcp.deb.debian.org", "deb.debian.org", "files.pythonhosted.org", "pypi.org",
    ]


def _active_webhook_suite():
    entries = json.loads((ROOT / ".qa/ledger.json").read_text())["entries"]
    (entry,) = [item for item in entries if item["criterion"] == "webhook-admission"]
    assert entry["status"] == "active"
    assert entry["proof"] == "command"
    assert entry["checks"] == ["suite:webhook-admission"]
    name = entry["checks"][0].removeprefix("suite:")
    suites = yaml.safe_load((ROOT / ".qa/config.yml").read_text())["suites"]
    (suite,) = [item for item in suites if item["name"] == name]
    assert suite["kind"] == "command" and "filter" not in suite
    tests = [
        "tests/test_app.py::test_signed_open_and_push_are_durable_idempotent_jobs",
        "tests/test_app.py::test_invalid_signatures_never_admit",
        "tests/test_app_http.py::test_rejected_webhook_queues_no_job",
        "tests/test_app_http.py::test_signed_redelivery_queues_one_durable_job",
    ]
    assert suite["command"] == (
        "docker compose -p qare-{{run.id}} -f compose.qa.yaml exec -T app bin/qa-pytest-junit "
        + " ".join(tests)
    )
    return suite, tests


def test_nightly_and_manual_main_run_webhook_admission_in_qa_and_exclude_qa_assets(
    record_testsuite_property,
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert set(events) == {"pull_request", "schedule", "workflow_dispatch"}
    assert events["schedule"] == [{"cron": "13 5 * * *"}]
    assert events["pull_request"]["branches-ignore"] == ["qa-assets"]
    caller = workflow["jobs"]["qare"]
    _assert_trigger_guard(caller)
    inputs = caller["with"]
    assert inputs["main-lane"] == "${{ toJSON(github.event_name != 'pull_request') }}"
    assert inputs["main-lane-dry-run"] == "${{ toJSON(github.event_name == 'pull_request') }}"
    assert inputs["main-lane-record-passes"] == inputs["main-lane"]
    assert caller["uses"] == (
        "ViviDynamics/qare/.github/workflows/pipeline.yml@" + inputs["qare-ref"]
    )
    boot = yaml.safe_load((ROOT / ".qa/config.yml").read_text())["app"]["boot"]
    assert (boot["compose"], boot["service"]) == ("compose.qa.yaml", "app")
    suite, _ = _active_webhook_suite()
    record_testsuite_property("scheduled_suite", suite["name"])
    record_testsuite_property("cron", events["schedule"][0]["cron"])
    record_testsuite_property("excluded_pr_targets", events["pull_request"]["branches-ignore"][0])
    record_testsuite_property("job_guard", caller["if"])
    for key in ("main-lane", "main-lane-dry-run", "main-lane-record-passes"):
        record_testsuite_property(key, inputs[key])


def _report_original_rehearsal(suite, record_testsuite_property):
    # Only the public summary belongs in JUnit. The raw publisher log stays private.
    summary = json.loads((ROOT / "docs/plans/2026-12-23-webhook-rehearsal.json").read_text())
    assert summary["suite"] == suite["name"] and summary["cases_passed"] == 4
    assert summary["proposed_passes"] == 1 and summary["proposed_issue_changes"] == 0
    assert summary["first_live_settings_commit"] == "5a60c09"
    times = ("suite_finished_at", "publisher_dry_run_log_modified_at", "committed_at")
    finished, logged, committed = (
        datetime.strptime(summary[key], "%Y-%m-%dT%H:%M:%SZ") for key in times
    )
    assert finished <= logged < committed
    for key in (*times, "suite", "cases_passed", "proposed_passes", "proposed_issue_changes",
                "first_live_settings_commit"):
        record_testsuite_property("original_" + key, summary[key])


def test_rehearse_webhook_suite_from_active_ledger_before_live_findings_and_passes(
    tmp_path, record_testsuite_property,
):
    suite, tests = _active_webhook_suite()

    # Run the known selectors directly. Never execute a shell command from the profile.
    report = tmp_path / "webhook.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "cases"), "--junitxml", str(report), *tests],
        cwd=ROOT, check=True, timeout=60,
    )
    cases = ET.parse(report).findall(".//testcase")
    names = [case.attrib["name"].split("[")[0] for case in cases]
    assert tests[0].split("::")[1] in names
    assert names.count(tests[1].split("::")[1]) >= 3
    reported = {case.attrib["name"] for case in cases}
    rejection = tests[2].split("::")[1]
    assert {f"{rejection}[missing-signature]", f"{rejection}[invalid-signature]"} <= reported
    assert tests[3].split("::")[1] in reported
    assert all(case.find("skipped") is None for case in cases)

    record_testsuite_property("active_ledger_check", "suite:" + suite["name"])
    record_testsuite_property("command", suite["command"])
    record_testsuite_property("passed_cases", len(cases))
    record_testsuite_property("rejected_signatures", names.count(tests[1].split("::")[1]))
    record_testsuite_property("webhook_cases", ", ".join(sorted(reported)))
    _report_original_rehearsal(suite, record_testsuite_property)


def test_qare_pins_the_repository_capacity_policy_and_keeps_the_model_and_limits():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    inputs = workflow["jobs"]["qare"]["with"]
    defaults = {
        "plan-batch-size": 1,
        "plan-concurrency": 1,
        "verify-batch-size": 1,
        "max-output-tokens": 16384,
    }
    policy = {
        "product": "qare",
        "version": 1,
        "shared": {"defaults": {}, "policy": {"ceilings": {}}},
        "organization": {"defaults": defaults, "policy": {"ceilings": {}}},
        "repository": {"plan-batch-size": 3, "max-output-tokens": 32768},
    }
    content = json.dumps(policy, separators=(",", ":")).encode() + b"\n"
    blob = hashlib.sha1(f"blob {len(content)}\0".encode() + content, usedforsecurity=False)
    digest = hashlib.sha256(b"qare-v1\0vividynamics/scrutare\0" + content)
    lock = ROOT / ".github/qare-policy.lock"
    assert lock.is_file() and not lock.is_symlink() and not lock.stat().st_mode & 0o100
    assert lock.read_bytes() == f"qare-v1 {blob.hexdigest()} {digest.hexdigest()}\n".encode()

    assert inputs["nare-model"] == "qare-glm-5.3-flash"
    assert inputs.keys() & defaults.keys() == {"plan-batch-size", "max-output-tokens"}
    assert inputs["plan-batch-size"] == "3"
    assert inputs["max-output-tokens"] == OUTPUT_BUDGET


def _check_organization_export(ref, record_testsuite_property):
    # The QA build runs the pinned release offline. Native pytest can check the
    # release pins without downloading an image or contacting GitHub.
    dockerfile = (ROOT / "qa.Dockerfile").read_text()
    assert re.search(
        rf"^FROM ghcr\.io/vividynamics/qare-core:{re.escape(ref)}"
        r"@sha256:[0-9a-f]{64} AS qare-settings$",
        dockerfile, re.MULTILINE,
    )
    assert "qare config export --org-config" in dockerfile
    assert "ENV SCRUTARE_QARE_EXPORT=/opt/qare-export" in dockerfile.splitlines()
    if "SCRUTARE_QARE_EXPORT" in os.environ:
        output = Path(os.environ["SCRUTARE_QARE_EXPORT"])
        version = (output / "version").read_text().strip()
        exported = json.loads((output / "policy.json").read_text())
        assert version == ref
        assert exported["lock"] + "\n" == (ROOT / ".github/qare-policy.lock").read_text()
        projection = json.loads(exported["projection"])
        settings = projection["organization"]["defaults"]
        assert settings["plan-concurrency"] == 1
        assert projection["repository"]["plan-batch-size"] == 3
        record_testsuite_property("qare_version", version)
        record_testsuite_property("organization_defaults", json.dumps(settings, sort_keys=True))
        record_testsuite_property("exported_policy_lock", exported["lock"])


def test_nightly_suites_use_the_verified_release_and_report_named_cases(record_testsuite_property):
    caller = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())["jobs"]["qare"]
    ref = caller["with"]["qare-ref"]
    assert caller["uses"] == f"ViviDynamics/qare/.github/workflows/pipeline.yml@{ref}"
    assert re.fullmatch(r"20[0-9]{2}\.[0-9]+\.[0-9]+", ref)
    assert ref == "2026.12.80"
    record_testsuite_property("workflow", caller["uses"])
    record_testsuite_property("qare-ref", ref)
    _check_organization_export(ref, record_testsuite_property)

    entries = json.loads((ROOT / ".qa/ledger.json").read_text())["entries"]
    suites = yaml.safe_load((ROOT / ".qa/config.yml").read_text())["suites"]
    selected = {
        "draft-reviews": (
            "tests/test_app.py::"
            "test_draft_pushes_are_held_and_ready_for_review_reviews_only_the_final_head"
        ),
        "required-checks": (
            "tests/test_app.py::"
            "test_required_checks_hold_a_red_head_and_review_the_next_green_head"
        ),
    }
    prefix = "docker compose -p qare-{{run.id}} -f compose.qa.yaml exec -T app bin/qa-pytest-junit "
    for name, test in selected.items():
        (entry,) = [item for item in entries if item["criterion"] == name]
        assert entry["status"] == "active" and entry["proof"] == "command"
        assert entry["checks"] == ["suite:" + name]
        (suite,) = [item for item in suites if item["name"] == name]
        assert suite["kind"] == "command" and "filter" not in suite
        assert suite["command"] == prefix + test
