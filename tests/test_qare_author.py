"""Keep project-local acceptance criteria guidance consistent across agent clients."""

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
