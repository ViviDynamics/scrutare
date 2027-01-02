"""Release identity and security contract of the public composite Action."""

from pathlib import Path

import yaml

from scrutare import __version__
from scrutare.config import load_config

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/vividynamics/scrutare:2026.10.2"


def metadata():
    path = ROOT / "action.yaml"
    assert path.is_file(), "public composite Action is missing"
    return yaml.safe_load(path.read_text())


def test_action_passes_trusted_release_ref_instead_of_a_fixed_image():
    assert __version__ == "2026.10.2"
    steps = metadata()["runs"]["steps"]
    assert steps[0]["env"]["SCRUTARE_ACTION_REF"] == "${{ github.action_ref }}"
    assert "SCRUTARE_ACTION_IMAGE" not in steps[0]["env"]


def test_action_has_only_config_input_and_validated_success_outputs():
    action = metadata()
    assert set(action["inputs"]) == {"config"}
    assert action["inputs"]["config"]["default"] == "scrutare.yaml"
    # `held` reports a draft the configuration holds, with no verdict (#111).
    assert set(action["outputs"]) == {"verdict", "head-sha", "run-dir", "held"}
    assert all(output["value"] == f"${{{{ steps.review.outputs.{name} }}}}"
               for name, output in action["outputs"].items())
    assert action["runs"]["using"] == "composite"
    steps = action["runs"]["steps"]
    assert [step.get("id") for step in steps] == ["prepare", "checkout", "review", "upload"]
    assert all(not step.get("continue-on-error", False) for step in steps)
    for step, command in ((steps[0], "prepare"), (steps[2], "review")):
        assert step["shell"] == "bash"
        assert (
            step["run"]
            == f'python3 "$GITHUB_ACTION_PATH/src/scrutare/interfaces/action.py" {command}'
        )
    assert (
        steps[2]["env"]["SCRUTARE_ACTION_STATE_FILE"] == "${{ steps.prepare.outputs.state-file }}"
    )


def test_checkout_is_pinned_to_trusted_base_without_credentials():
    checkout = metadata()["runs"]["steps"][1]
    assert checkout["uses"] == "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    assert checkout["with"] == {
        "repository": "${{ steps.prepare.outputs.repository }}",
        "ref": "${{ steps.prepare.outputs.base-sha }}",
        "path": "${{ steps.prepare.outputs.checkout-path }}",
        "persist-credentials": False,
        "fetch-depth": 1,
        "submodules": False,
        "lfs": False,
    }


def test_uploader_requires_owned_root_and_retains_hidden_private_evidence():
    uploader = metadata()["runs"]["steps"][3]
    assert uploader["uses"] == "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a"
    assert uploader["if"] == "${{ always() && steps.prepare.outputs.evidence-root != '' }}"
    assert uploader["with"] == {
        "name": "${{ steps.prepare.outputs.artifact-name }}",
        "path": "${{ steps.prepare.outputs.evidence-root }}",
        "include-hidden-files": True,
        "if-no-files-found": "error",
        "retention-days": 7,
        "overwrite": False,
    }


def test_pipeline_caller_is_exactly_ten_lines_and_fixed_release():
    path = ROOT / "docs/pipeline.md"
    assert path.is_file(), "pipeline guide is missing"
    blocks = path.read_text().split("```yaml\n")
    caller = blocks[1].split("```", 1)[0]
    assert len(caller.splitlines()) == 10
    triggers = yaml.safe_load(caller)[True]
    types = ["opened", "reopened", "synchronize", "ready_for_review"]
    assert triggers == {"pull_request": {"types": types}}
    assert "pull_request_target" not in caller
    assert "ViviDynamics/scrutare@2026.10.2" in caller
    assert "checkout" not in caller
    assert "runs-on: ubuntu-24.04" in caller


def test_no_workflow_triggers_on_pull_request_target():
    # GitHub restricts pull_request_target on public repositories by default, so a
    # workflow here that uses it ends in startup_failure on every push (#164).
    workflows = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    assert workflows, "workflow directory is missing"
    for path in workflows:
        workflow = yaml.safe_load(path.read_text())
        triggers = workflow.get("on", workflow.get(True))
        names = set(triggers) if isinstance(triggers, (dict, list)) else {triggers}
        assert "pull_request_target" not in names, path.name


def test_released_action_acceptance_workflow_and_its_references_are_gone():
    # It ran only for a branch that no longer exists, and its event now fails at
    # startup on public repositories (#164). Dated plans keep their history.
    removed = "action-acceptance.yml"
    assert not (ROOT / ".github/workflows" / removed).exists()
    stale = ("workflows/" + removed, "14-" + "action-acceptance")
    pages = [ROOT / "README.md", *(ROOT / "docs").glob("*.md"), *(ROOT / "tests").rglob("*.md")]
    for page in pages:
        text = page.read_text()
        assert not any(name in text for name in stale), page.relative_to(ROOT)


def test_pipeline_guide_explains_the_pull_request_target_restriction():
    text = " ".join((ROOT / "docs/pipeline.md").read_text().split())
    assert "GitHub restricts `pull_request_target` on public repositories by default" in text
    assert "Fork `pull_request` runs get no repository secrets" in text


def test_acceptance_config_focuses_approved_rail_and_invalid_case_stops_early():
    from scrutare.config import parse_config

    root = ROOT / "tests/fixtures/action-acceptance"
    assert (root / "success.yaml").is_file(), "trusted acceptance configuration is missing"
    config = parse_config((root / "success.yaml").read_text())
    assert list(config.personas) == ["senior-dev"]
    assert config.models.default.provider == "openai"
    assert config.models.default.base_url == "https://llm.vividynamics.com/v1"
    assert config.models.default.model == "onprem/glm-5.3-flash"
    assert config.budgets.per_persona_tokens == config.budgets.review_max_tokens == 10000
    assert config.github.paths.include == ("tests/fixtures/action-acceptance/target.py",)
    assert config.github.paths.exclude == ()
    assert config.github.post_mode == "comment"
    import pytest

    with pytest.raises(ValueError):
        parse_config((root / "failure.yaml").read_text())


def test_this_repository_review_has_time_to_post_and_to_report_a_stall():
    config = load_config(ROOT / ".github/scrutare.yaml").to_dict()
    workflow = yaml.safe_load((ROOT / ".github/workflows/scrutare.yml").read_text())
    job = workflow["jobs"]["review"]
    step_minutes, report_minutes = (step["timeout-minutes"] for step in job["steps"])
    assert config["models"]["session_timeout_seconds"] <= (step_minutes - 5) * 60
    assert step_minutes + report_minutes <= job["timeout-minutes"] - 5


def test_this_repository_review_failure_is_reported_without_failing_the_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/scrutare.yml").read_text())
    review, report = workflow["jobs"]["review"]["steps"]
    assert review["id"] == "review"
    assert review["continue-on-error"] is True and report["continue-on-error"] is True
    assert report["if"] == (
        "${{ steps.review.outcome == 'failure' && "
        "github.event.pull_request.head.repo.full_name == github.repository }}"
    )
    assert report["env"]["RUN"].endswith("/attempts/${{ github.run_attempt }}")
    assert report["run"].startswith('gh pr comment "$PR"')
