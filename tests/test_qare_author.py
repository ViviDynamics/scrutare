"""Keep project-local acceptance criteria guidance consistent across agent clients."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILL = "skills/qare-author/SKILL.md"


def test_qare_author_is_discoverable_in_both_skill_directories() -> None:
    skill = (ROOT / ".agents" / SKILL).read_bytes()
    assert (ROOT / ".claude" / SKILL).read_bytes() == skill
    prefix, metadata, _ = skill.decode().split("---\n", 2)
    assert not prefix
    fields = yaml.safe_load(metadata)
    assert fields["name"] == "qare-author"
    assert "acceptance criteria" in fields["description"]


def test_qare_author_maps_evidence_and_requires_human_approval_before_saving() -> None:
    text = " ".join((ROOT / ".agents" / SKILL).read_text(encoding="utf-8").split())
    assert ".qa/config.yml" in text
    assert "## Acceptance criteria" in text
    assert "## Evidence" in text
    assert "map each bullet" in text
    assert "explicit human approval of the wording and destination" in text


def test_project_offers_qare_author_at_both_planning_steps() -> None:
    guide = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    assert "issue planning" in guide
    assert "pull request preparation" in guide
    assert ".agents/skills/qare-author/SKILL.md" in guide
    assert "map each outcome to evidence" in guide
    assert "human approval of the wording and destination" in guide


def test_template_offers_qare_author_outside_collected_criteria() -> None:
    template = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
    assert "qare-author" in template
    assert "qare-author" not in re.sub(r"<!--.*?-->", "", template, flags=re.DOTALL)


def test_feature_issue_template_offers_qare_author_without_collecting_an_example() -> None:
    template = (ROOT / ".github/ISSUE_TEMPLATE/feature.md").read_text(encoding="utf-8")
    visible = re.sub(r"<!--.*?-->", "", template, flags=re.DOTALL)
    assert "qare-author" in template
    assert "What should the user see?" in visible
    assert "What evidence would prove it?" in visible
    assert "## Acceptance criteria" in template
    assert "## Acceptance criteria" not in template.splitlines()
    assert "## Acceptance criteria" not in visible
    assert "When " not in visible


def test_ship_issue_checks_approved_criteria_and_offers_help_before_implementation() -> None:
    guide = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    step = guide.split("### Before implementation with ship-issue", 1)[1]
    assert "check for approved criteria" in step
    assert "offer to draft" in step and "qare-author" in step
    assert "human approval of the wording and destination" in step
    assert "unattended" in step
