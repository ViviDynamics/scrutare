"""scripts/bump-nare.py against fake nare releases and a local git remote, offline."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from nare_pin import COMMIT, RELEASE, read_pin

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/bump-nare.py"
SPEC = importlib.util.spec_from_file_location("bump_nare", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
bump_nare = importlib.util.module_from_spec(SPEC)
sys.modules["bump_nare"] = bump_nare
SPEC.loader.exec_module(bump_nare)

YEAR, MONTH, PATCH = (int(part) for part in RELEASE.split("."))
NEXT = f"{YEAR}.{MONTH}.{PATCH + 1}"
LATEST = f"{YEAR}.{MONTH}.{PATCH + 2}"
DRAFT = f"{YEAR}.{MONTH}.{PATCH + 3}"
TRACKED = [bump_nare.PIN_FILE, bump_nare.PIN_TEST, Path("qa.Dockerfile"),
           Path(".qa/nare-requirements.txt"), *bump_nare.DOCUMENTS]
DIGEST = "sha256:" + "a" * 64


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def remote(tmp_path):
    """A nare-like remote: the pinned tag, an annotated next tag and a latest tag."""
    path = tmp_path / "nare.git"
    git(tmp_path, "init", "--quiet", "-b", "main", str(path))
    git(path, "config", "user.name", "Bump Test")
    git(path, "config", "user.email", "bump@example.test")
    commits = {}
    for tag in (RELEASE, NEXT, LATEST, DRAFT):
        git(path, "commit", "--quiet", "--allow-empty", "-m", tag)
        commits[tag] = git(path, "rev-parse", "HEAD")
        if tag == NEXT:
            git(path, "tag", "-a", tag, "-m", f"nare {tag}")
        else:
            git(path, "tag", tag)
    return path, commits


@pytest.fixture
def tree(tmp_path, remote, monkeypatch):
    """The real pin, documents and pin test, with the pinned commit the fake remote's."""
    _, commits = remote
    # Model the public release metadata, a two-package upstream lock and an
    # anonymous registry. The real script still checks the remote and runs uv.
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
set -eu
case "$2" in
    repos/ViviDynamics/qare/releases/latest)
        echo '{"tag_name":"2027.1.7"}' ;;
    repos/ViviDynamics/qare/contents/images/core/Dockerfile?ref=2027.1.7)
        t="$TEST_QARE_NARE"
        root="https://github.com/ViviDynamics/nare/releases/download"
        echo "ARG NARE_WHEEL=$root/$t/nare-$t-py3-none-any.whl"
        echo "ARG NARE_SHA256=$TEST_WHEEL" ;;
    repos/ViviDynamics/nare/releases/tags/*)
        t="${2##*/}"
        printf '{"assets":[{"name":"nare-%s-py3-none-any.whl","digest":"sha256:%s"}]}' \\
            "$t" "$TEST_ASSET" ;;
    repos/ViviDynamics/nare/contents/uv.lock?ref=*) cat "$TEST_LOCK" ;;
    repos/ViviDynamics/nare/contents/pyproject.toml?ref=*)
        printf '[project]\\nname = "nare"\\nversion = "1.0"\\nrequires-python = ">=3.12"\\n'
        echo 'dependencies = ["click"]' ;;
    *) exit 1 ;;
esac
""")
    gh.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
set -eu
case "$*" in
    *"ghcr.io/token?"*) echo '{"token":"public"}' ;;
    *"ghcr.io/v2/vividynamics/qare-core/manifests/2027.1.7"*)
        test "$TEST_PRIVATE" = no || exit 22
        printf '%s' "$TEST_DIGEST" ;;
    *) exit 1 ;;
esac
""")
    curl.chmod(0o755)
    lock = tmp_path / "upstream.lock"
    lock.write_text('''version = 1
requires-python = ">=3.12"
[[package]]
name = "nare"
version = "1.0"
source = { editable = "." }
dependencies = [{ name = "click" }]
[[package]]
name = "click"
version = "8.1.8"
source = { registry = "https://pypi.org/simple" }
wheels = [{url = "https://files.pythonhosted.org/click-8.1.8-py3-none-any.whl",hash = "sha256:''' +
                    "a" * 64 + '"}]\n')
    monkeypatch.setenv("TEST_LOCK", str(lock))
    monkeypatch.setenv("TEST_WHEEL", "b" * 64)
    monkeypatch.setenv("TEST_ASSET", "b" * 64)
    monkeypatch.setenv("TEST_PRIVATE", "no")

    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TEST_DIGEST", DIGEST)
    root = tmp_path / "scrutare"
    for path in TRACKED:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = (ROOT / path).read_text().replace(COMMIT, commits[RELEASE])
        target.write_text(text)
    return root


@pytest.fixture
def releases(tmp_path):
    data = [
        {"tag_name": DRAFT, "body": "unpublished", "draft": True, "prerelease": False},
        {"tag_name": LATEST, "body": "Latest change (#12)\n\nThanks @someone.\n\nSHA-256:\n\n"
         "    0000  nare.whl\n", "draft": False, "prerelease": False},
        {"tag_name": f"{YEAR}.{MONTH}.{PATCH + 4}", "body": "release candidate notes",
         "draft": False, "prerelease": True},
        {"tag_name": NEXT, "body": "Next change (ViviDynamics/nare#11)", "draft": False,
         "prerelease": False},
        {"tag_name": RELEASE, "body": "The pinned release", "draft": False,
         "prerelease": False},
        {"tag_name": "v1", "body": "not a release tag", "draft": False, "prerelease": False},
    ]
    path = tmp_path / "releases.json"
    path.write_text(json.dumps(data))
    return path


def snapshot(root):
    return {path: (root / path).read_bytes() for path in TRACKED}


def run(tree, releases, *args, remote=None):
    command = [sys.executable, str(SCRIPT), "--root", str(tree), "--releases", str(releases),
               "--outputs", str(tree / "outputs"), *args]
    if remote is not None:
        command += ["--remote", str(remote[0])]
    env = os.environ.copy()
    if args[0] == "bump":
        env.setdefault("TEST_QARE_NARE", LATEST if args[1] == "latest" else args[1])
    return subprocess.run(command, capture_output=True, text=True, env=env)


def outputs(tree):
    path = tree / "outputs"
    lines = path.read_text().splitlines() if path.exists() else []
    return dict(line.split("=", 1) for line in lines)


def test_status_names_the_latest_published_release(tree, releases):
    result = run(tree, releases, "status")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"current={RELEASE}\nlatest={LATEST}\nchanged=true\n"
    assert outputs(tree) == {"current": RELEASE, "latest": LATEST, "changed": "true"}


def test_status_is_unchanged_when_the_pin_is_latest(tree, tmp_path):
    current = tmp_path / "current.json"
    current.write_text(json.dumps([{"tag_name": RELEASE, "body": ""}]))
    result = run(tree, current, "status")
    assert result.stdout.endswith("changed=false\n")


def test_bump_is_a_noop_when_the_pin_is_current(tree, releases, remote):
    before = snapshot(tree)
    result = run(tree, releases, "bump", RELEASE, remote=remote)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"nare pin is already {RELEASE}; nothing to do.\n"
    assert snapshot(tree) == before
    assert outputs(tree) == {"changed": "false", "release": RELEASE}


def test_a_moved_tag_on_the_current_pin_is_refused(tree, releases, remote):
    path, commits = remote
    git(path, "tag", "--force", RELEASE, commits[NEXT])
    result = run(tree, releases, "bump", RELEASE, remote=remote)
    assert result.returncode == 1
    assert f"tag {RELEASE} no longer names the pinned commit" in result.stderr


def test_dry_run_reports_the_range_and_writes_nothing(tree, releases, remote):
    before = snapshot(tree)
    result = run(tree, releases, "bump", "latest", "--dry-run", remote=remote)
    assert result.returncode == 0, result.stderr
    assert snapshot(tree) == before
    _, commits = remote
    out = result.stdout
    assert f"from {RELEASE} (`{commits[RELEASE]}`) to {LATEST} (`{commits[LATEST]}`)" in out
    # Newest first, only the published range: not the pinned release, a draft or an rc.
    assert out.index(f"### [{LATEST}]") < out.index(f"### [{NEXT}]")
    assert "The pinned release" not in out and "unpublished" not in out
    assert "candidate" not in out
    # Checksums drop; nare's references stay nare's, and no account is notified.
    assert "SHA-256" not in out and "0000  nare.whl" not in out
    assert "Latest change (ViviDynamics/nare#12)" in out
    assert "ViviDynamics/nare#11" in out and "nare#nare" not in out
    assert "@someone" not in out and "@​someone" in out
    assert "Not collected" in out
    assert f"\n-NARE_RELEASE={RELEASE}\n" in out and f"\n+NARE_RELEASE={LATEST}\n" in out
    assert f"\n+NARE_COMMIT={commits[LATEST]}\n" in out
    assert f"+FROM ghcr.io/vividynamics/qare-core:2027.1.7@{DIGEST} AS nare-source" in out
    assert f"+ENV NARE_WHEEL=nare-{LATEST}-py3-none-any.whl" in out
    assert "+click==8.1.8" in out
    assert outputs(tree) == {"changed": "true", "previous": RELEASE, "release": LATEST,
                             "commit": commits[LATEST], "contract_changed": "false"}


def test_bump_rewrites_the_pin_documents_and_previous_pin(tree, releases, remote):
    _, commits = remote
    report = tree / "body.md"
    result = run(tree, releases, "bump", NEXT, "--report", str(report), remote=remote)
    assert result.returncode == 0, result.stderr
    # The annotated tag is peeled to its commit.
    assert read_pin(tree / "nare.pin") == {"NARE_RELEASE": NEXT, "NARE_COMMIT": commits[NEXT]}
    assert (tree / "nare.pin").read_text().startswith("# The nare release")
    for path in bump_nare.DOCUMENTS:
        text = (tree / path).read_text()
        assert NEXT in text and RELEASE not in text and commits[RELEASE] not in text, path
    assert commits[NEXT] in (tree / "docs/releases.md").read_text()
    qa = (tree / "qa.Dockerfile").read_text()
    assert f"qare-core:2027.1.7@{DIGEST} " in qa
    assert f"nare-{NEXT}-py3-none-any.whl" in qa
    assert "NARE_WHEEL_SHA256=" + "b" * 64 in qa
    exported = (tree / ".qa/nare-requirements.txt").read_text()
    assert "click==8.1.8" in exported and "--hash=" + DIGEST in exported
    # Versions that are not the pin, such as the contract 3 release, stay.
    assert "2026.11.33" in (tree / "docs/session-fanout.md").read_text()
    test = (tree / bump_nare.PIN_TEST).read_text()
    assert f'PREVIOUS = ("{RELEASE}", "{commits[RELEASE]}")\n' in test
    assert report.read_text() == result.stdout
    assert f"### [{NEXT}]" in result.stdout and f"### [{LATEST}]" not in result.stdout
    # The next bump starts from the new pin.
    again = run(tree, releases, "bump", NEXT, remote=remote)
    assert again.stdout == f"nare pin is already {NEXT}; nothing to do.\n"


@pytest.mark.parametrize(("target", "message"), [
    ("2026.11.1", "is older than the pinned"),
    (DRAFT, "is not a published ViviDynamics/nare release"),
    ("1.0", "is not a canonical YYYY.M.PATCH release"),
])
def test_bump_refuses_a_target_that_is_not_a_newer_published_release(
        tree, releases, remote, target, message):
    before = snapshot(tree)
    result = run(tree, releases, "bump", target, remote=remote)
    assert result.returncode == 1 and message in result.stderr
    assert snapshot(tree) == before


def test_bump_refuses_a_release_whose_tag_is_missing(tree, releases, remote):
    path, _ = remote
    git(path, "tag", "-d", LATEST)
    result = run(tree, releases, "bump", LATEST, remote=remote)
    assert result.returncode == 1 and f"tag {LATEST} does not exist" in result.stderr


@pytest.mark.parametrize("digest", ["", "sha256:bad", DIGEST + "\nFROM untrusted"])
def test_an_invalid_qa_image_digest_stops_the_bump(tree, releases, remote, monkeypatch, digest):
    monkeypatch.setenv("TEST_DIGEST", digest)
    before = snapshot(tree)
    result = run(tree, releases, "bump", NEXT, remote=remote)
    assert result.returncode == 1 and "digest" in result.stderr
    assert snapshot(tree) == before


@pytest.mark.parametrize(("variable", "value", "reason"), [
    ("TEST_PRIVATE", "yes", "anonymously"),
    ("TEST_WHEEL", "f" * 64, "does not yet supply"),
    ("TEST_QARE_NARE", RELEASE, "does not yet supply"),
    ("TEST_ASSET", "invalid", "invalid release digest"),
])
def test_bump_requires_an_anonymous_image_with_the_exact_wheel(
        tree, releases, remote, monkeypatch, variable, value, reason):
    monkeypatch.setenv(variable, value)
    before = snapshot(tree)
    result = run(tree, releases, "bump", NEXT, remote=remote)
    assert result.returncode == 1 and reason in result.stderr
    assert snapshot(tree) == before


def test_a_broken_runtime_lock_does_not_partially_bump_the_pin(tree, releases, remote):
    Path(os.environ["TEST_LOCK"]).write_text("invalid lock")
    before = snapshot(tree)
    result = run(tree, releases, "bump", NEXT, remote=remote)
    assert result.returncode == 1 and "uv" in result.stderr
    assert snapshot(tree) == before


def test_a_stale_qa_image_stops_the_bump(tree, releases, remote):
    qa = tree / "qa.Dockerfile"
    qa.write_text(qa.read_text().replace(f"nare-{RELEASE}-", "nare-2025.1.0-"))
    before = snapshot(tree)
    result = run(tree, releases, "bump", NEXT, remote=remote)
    assert result.returncode == 1 and "qa.Dockerfile" in result.stderr
    assert snapshot(tree) == before


def test_a_document_that_stops_naming_the_pin_stops_the_bump(tree, releases, remote):
    (tree / "docs/cli.md").write_text("No version here.\n")
    before = snapshot(tree)
    result = run(tree, releases, "bump", LATEST, remote=remote)
    assert result.returncode == 1
    assert f"docs/cli.md does not mention the pinned {RELEASE}" in result.stderr
    assert snapshot(tree) == before


def contract(version, nare, **entries):
    return {"contract": version, "nare": nare, "flags": {
        "--stream": {"takes_value": False, "choices": None},
        "--structured-output": {"takes_value": True, "choices": ["json_schema"]},
    }, "compaction": {"default": {"mode": "elide", "trigger": 0.8}}, **entries}


def write_contracts(tmp_path, old, new):
    paths = tmp_path / "old.json", tmp_path / "new.json"
    for path, value in zip(paths, (old, new)):
        path.write_text(json.dumps(value))
    return ["--old-contract", str(paths[0]), "--new-contract", str(paths[1])]


def test_an_additive_contract_change_is_listed_without_the_label(
        tmp_path, tree, releases, remote):
    old = contract(3, RELEASE, gone={"flag": "--gone"})
    new = contract(3, LATEST, check_command={"default_timeout": 30.0})
    new["flags"]["--check-command"] = {"takes_value": True, "choices": None}
    new["flags"]["--structured-output"]["choices"] = ["json_schema", "json_object"]
    new["compaction"]["default"]["trigger"] = 0.7
    result = run(tree, releases, "bump", LATEST, "--dry-run",
                 *write_contracts(tmp_path, old, new), remote=remote)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "- Flags added: `--check-command`" in out
    assert ('  - `--structured-output`: `{"takes_value": true, "choices": ["json_schema"]}` to '
            '`{"takes_value": true, "choices": ["json_schema", "json_object"]}`') in out
    assert "- Entries added: `check_command`" in out and "- Entries removed: `gone`" in out
    assert "  - `compaction.default.trigger`: `0.8` to `0.7`" in out
    assert "  - `check_command.default_timeout`: `null` to `30.0`" in out
    assert "Contract version" not in out and "nare-contract-change" not in out
    assert outputs(tree)["contract_changed"] == "false"


def test_a_contract_version_change_is_called_out_and_labeled(tmp_path, tree, releases, remote):
    args = write_contracts(tmp_path, contract(3, RELEASE), contract(4, LATEST))
    result = run(tree, releases, "bump", LATEST, "--dry-run", *args, remote=remote)
    assert result.returncode == 0, result.stderr
    first, _ = result.stdout.split("## `nare contract` changes")
    assert "machine contract version from `3` to `4`" in first
    assert "Labeled `nare-contract-change`" in first
    assert "- **Contract version: `3` to `4`.**" in result.stdout
    assert outputs(tree)["contract_changed"] == "true"


def test_identical_contracts_report_no_change(tmp_path, tree, releases, remote):
    args = write_contracts(tmp_path, contract(3, RELEASE), contract(3, LATEST))
    result = run(tree, releases, "bump", LATEST, "--dry-run", *args, remote=remote)
    assert "None. Flags, defaults and every other entry are unchanged." in result.stdout


def test_one_contract_alone_is_refused(tmp_path, tree, releases, remote):
    path = tmp_path / "old.json"
    path.write_text("{}")
    result = run(tree, releases, "bump", LATEST, "--old-contract", str(path), remote=remote)
    assert result.returncode == 1 and "pass both" in result.stderr


def test_the_script_and_the_tests_read_the_pin_file_alike():
    pin = bump_nare.parse_pin((ROOT / "nare.pin").read_text())
    assert (pin.release, pin.commit) == (RELEASE, COMMIT)
    with pytest.raises(bump_nare.BumpError):
        bump_nare.parse_pin("NARE_RELEASE=2026.11.1\n")


def test_the_bump_workflow_opens_one_pull_request_and_never_merges():
    path = ROOT / ".github/workflows/nare-bump.yml"
    text = path.read_text()
    workflow = yaml.safe_load(text)
    triggers = workflow[True]
    assert set(triggers) == {"schedule", "workflow_dispatch"} and triggers["schedule"]
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["bump"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write",
                                  "issues": "write", "actions": "write"}
    assert workflow["env"]["BRANCH"] == "automation/nare-bump"
    assert "secrets." not in text and "gh pr merge" not in text and "--auto" not in text
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/bump-nare.py" in runs and '--head "$BRANCH"' in runs
    assert "gh workflow run ci.yml --ref \"$BRANCH\"" in runs
    assert "gh workflow run disclosure-guard.yml" in runs
    # An organization that forbids Actions to open pull requests gets one issue with the
    # compare link instead of a failed run.
    assert "not permitted to create or approve pull requests" in runs
    assert "compare/main...$BRANCH" in runs and "gh issue create" in runs
    for name in ("ci.yml", "disclosure-guard.yml"):
        dispatched = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        assert "workflow_dispatch" in dispatched[True], name


def test_strict_types_cover_the_bump_script():
    for path in (".agents/test-commands.md", ".github/workflows/ci.yml",
                 ".github/workflows/release.yml"):
        assert "scripts/auto-release.py scripts/bump-nare.py" in (ROOT / path).read_text()
