"""The hosted QA build runs without access to GitHub."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def test_qa_build_uses_the_pinned_runtime_without_cloning():
    dockerfile = (ROOT / "qa.Dockerfile").read_text()
    assert "git clone" not in dockerfile
    assert re.search(
        r"^COPY --from=ghcr\.io/vividynamics/scrutare:[\d.]+"
        r"@sha256:[0-9a-f]{64} /opt/nare /opt/nare$",
        dockerfile, re.MULTILINE,
    )
    assert 'test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"' in dockerfile
    assert "SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare/bin/nare" in dockerfile


def test_description_edits_verify_without_title_edits_cancelling_active_runs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    assert set(events["pull_request"]["types"]) == {"opened", "reopened", "synchronize", "edited"}
    assert workflow["jobs"]["qare"]["if"] == (
        "github.event.action != 'edited' || github.event.changes.body != null"
    )
    group = workflow["concurrency"]["group"]
    assert "github.event.action == 'edited' && github.event.changes.body == null" in group
    assert "github.run_id) || github.ref" in group


def test_qa_vm_only_allows_the_package_hosts_and_apt_service_lookup():
    caller = yaml.safe_load((ROOT / ".github/workflows/qare.yml").read_text())["jobs"]["qare"]
    assert caller["with"]["execute-vm"] == "block"
    assert caller["uses"].endswith("@" + caller["with"]["qare-ref"])
    profile = yaml.safe_load((ROOT / ".qa/config.yml").read_text())
    assert sorted(profile["outbound"]["hosts"]) == [
        "_http._tcp.deb.debian.org", "deb.debian.org", "files.pythonhosted.org", "pypi.org",
    ]
