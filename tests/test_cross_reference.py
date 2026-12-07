"""Cross-reference context for new names (#195): the three scenarios that motivated it."""

import json

import pytest

from scrutare.config import ConfigError, CrossReferenceSettings, parse_config
from scrutare.engine.cross_reference import CROSS_REFERENCE_FILE, extract_names
from scrutare.engine.repository_context import capture_repository_context
from scrutare.engine.repository_snapshot import RepositorySnapshot
from scrutare.engine.review_inputs import (
    ReviewInputError,
    prepare_review_inputs,
    with_context_policy,
)

HEAD, BASE = "a" * 40, "b" * 40
CONFIG = (b"models: {default: {model: test-model}}\n"
          b"context: {enabled: true, cross_reference: {enabled: true}}\n")

# A wheel force-includes a new file; the release script, unchanged, stages an older glob.
PACKAGING_DIFF = (
    b"diff --git a/pyproject.toml b/pyproject.toml\n"
    b"--- a/pyproject.toml\n+++ b/pyproject.toml\n"
    b"@@ -10,2 +10,3 @@\n"
    b" [tool.hatch.build.targets.wheel.force-include]\n"
    b' "config.example.yaml" = "app/config.example.yaml"\n'
    b'+"config.minimal.yaml" = "app/config.minimal.yaml"\n'
)
PACKAGING_HEAD = {
    "pyproject.toml": (b'[project]\nname = "app"\n'
                       b"[tool.hatch.build.targets.wheel.force-include]\n"
                       b'"config.example.yaml" = "app/config.example.yaml"\n'
                       b'"config.minimal.yaml" = "app/config.minimal.yaml"\n'),
    "config.minimal.yaml": b"mode: minimal\n",
    "config.example.yaml": b"mode: example\n",
    "scripts/release_packages.py": (
        b"import shutil\nfrom pathlib import Path\n\n\ndef stage(build: Path) -> None:\n"
        b'    for path in Path(".").glob("config.example*.yaml"):\n'
        b"        shutil.copy(path, build / path.name)\n"),
    "src/app/main.py": b"print('hello')\n",
}

# Jobs now need a new environment variable; two unchanged modules allowlist the old ones.
ENV_DIFF = (
    b"diff --git a/agent/entrypoint.sh b/agent/entrypoint.sh\n"
    b"--- a/agent/entrypoint.sh\n+++ b/agent/entrypoint.sh\n"
    b"@@ -1,3 +1,4 @@\n"
    b' export HTTP_PROXY="$PROXY"\n'
    b' export HTTPS_PROXY="$PROXY"\n'
    b' export NO_PROXY="$NO_PROXY_LIST"\n'
    b"+export NODE_USE_ENV_PROXY=1\n"
)
ALLOWLIST = (b'"""Child environment."""\n\nBASE_ENV = (\n    "PATH",\n    "HTTP_PROXY",\n'
             b'    "HTTPS_PROXY",\n    "NO_PROXY",\n)\n')
ENV_HEAD = {
    "agent/entrypoint.sh": (b'export HTTP_PROXY="$PROXY"\nexport HTTPS_PROXY="$PROXY"\n'
                            b'export NO_PROXY="$NO_PROXY_LIST"\nexport NODE_USE_ENV_PROXY=1\n'),
    "src/app/stage_jobs/reviewer.py": ALLOWLIST,
    "src/app/stage_jobs/planner.py": ALLOWLIST.replace(b"PATH", b"HOME"),
    "src/app/stage_jobs/handled.py": ALLOWLIST.replace(b'"NO_PROXY",',
                                                       b'"NO_PROXY",\n    "NODE_USE_ENV_PROXY",'),
    "src/app/unrelated.py": b"VALUE = 1\n",
    "node_modules/pkg/env.js": ALLOWLIST,
}


def run_dir(tmp_path, diff, head, files, config=CONFIG):
    run = tmp_path / "run"
    run.mkdir()
    pull = {"number": 12, "state": "open", "merged": False,
            "head": {"sha": HEAD, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "sha": BASE, "repo": {"full_name": "owner/repo"}},
            "changed_files": len(files), "title": "t", "body": "b"}
    (run / "metadata.json").write_text(json.dumps({
        "schema_version": 1, "scrutare_version": "0", "status": "ingested",
        "repository": "owner/repo", "pr_number": 12, "head_sha": HEAD, "pull_request": pull}))
    (run / "files.json").write_text(json.dumps(
        [{"filename": name, "status": "modified"} for name in files]))
    (run / "diff.patch").write_bytes(diff)
    parsed = parse_config(config)
    (run / "config.yaml").write_bytes(config)
    (run / "config.json").write_text(json.dumps(parsed.to_dict()))
    base = {path: data for path, data in head.items() if path not in files}
    client = RepositorySnapshot({("owner/repo", HEAD): head, ("owner/repo", BASE): base})
    capture_repository_context(client, run, parsed, source=client.provenance())
    return run, parsed


def record(run):
    return json.loads((run / CROSS_REFERENCE_FILE).read_bytes())


def test_new_force_included_file_points_at_the_release_staging_glob(tmp_path):
    run, config = run_dir(tmp_path, PACKAGING_DIFF, PACKAGING_HEAD, ["pyproject.toml"])
    document = record(run)
    assert [(n["kind"], n["name"], n["terms"], n["siblings"]) for n in document["names"]] == [
        ("packaged_file", "config.minimal.yaml", ["config.minimal"], ["config.example"])]
    (found,) = document["files"]
    assert found["path"] == "scripts/release_packages.py"
    assert found["siblings_found"] == ["config.example"]
    quoted = [line for block in found["excerpt"] for line in block["lines"]]
    assert '    for path in Path(".").glob("config.example*.yaml"):' in quoted
    inputs = prepare_review_inputs(run, config)
    assert (inputs.root / CROSS_REFERENCE_FILE).read_bytes() == (
        run / CROSS_REFERENCE_FILE).read_bytes()
    manifest = json.loads((inputs.root / "repository-context.json").read_bytes())
    # The excerpted file is captured whole at both revisions, so reviewers may cite it.
    assert {(e["side"], e["status"]) for e in manifest["entries"]
            if e["reason"] == "cross_reference"} == {("base", "captured"), ("head", "captured")}
    prompt = with_context_policy(inputs, "Use only these artifacts as review inputs.")
    assert "Read cross-reference.json" in prompt and "name the unchanged file" in prompt


def test_new_environment_variable_points_at_both_unchanged_allowlists(tmp_path):
    run, config = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"])
    document = record(run)
    (name,) = document["names"]
    assert (name["kind"], name["name"]) == ("environment_variable", "NODE_USE_ENV_PROXY")
    assert name["siblings"] == ["HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NO_PROXY_LIST"]
    # The module that already lists it, the unrelated one and installed dependencies are out.
    assert [entry["path"] for entry in document["files"]] == [
        "src/app/stage_jobs/planner.py", "src/app/stage_jobs/reviewer.py"]
    assert all(entry["siblings_found"] == ["HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"]
               for entry in document["files"])
    assert document["scan"]["status"] == "complete"
    prepare_review_inputs(run, config)


def test_committed_database_has_no_new_name(tmp_path):
    # A binary database is the artifact check's case; cross-reference finds no name in it.
    diff = (b"diff --git a/events.db b/events.db\nindex 1111111..2222222 100644\n"
            b"Binary files a/events.db and b/events.db differ\n")
    run, config = run_dir(tmp_path, diff, {"events.db": b"\0db", "a.py": b"x\n"},
                          ["events.db"])
    document = record(run)
    assert document["names"] == [] and document["files"] == []
    assert document["scan"]["status"] == "no_names"
    prepare_review_inputs(run, config)


def test_bounds_cap_files_lines_and_scanning(tmp_path):
    config = CONFIG.replace(b"{enabled: true}}", b"{enabled: true, max_files: 1, "
                            b"max_excerpt_lines: 2, max_scan_files: 1}}")
    run, parsed = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"], config)
    document = record(run)
    assert document["scan"]["scanned_files"] == 1 and document["scan"]["truncated"]
    assert document["scan"]["status"] == "truncated"
    assert len(document["files"]) <= 1
    assert all(sum(len(b["lines"]) for b in e["excerpt"]) <= 2 for e in document["files"])
    prepare_review_inputs(run, parsed)


def test_preparation_refuses_an_edited_excerpt(tmp_path):
    run, config = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"])
    document = record(run)
    document["files"][0]["excerpt"][0]["lines"][0] = "INJECTED"
    (run / CROSS_REFERENCE_FILE).write_bytes(
        (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode())
    with pytest.raises(ReviewInputError):
        prepare_review_inputs(run, config)


def test_extracts_flags_and_configuration_keys_with_their_siblings():
    diff = (b"diff --git a/cli.sh b/cli.sh\n--- a/cli.sh\n+++ b/cli.sh\n@@ -1 +1,2 @@\n"
            b" run --dry-run --verbose\n+run --max-retries 3\n"
            b"diff --git a/conf.yaml b/conf.yaml\n--- a/conf.yaml\n+++ b/conf.yaml\n"
            b"@@ -1,2 +1,3 @@\n timeout: 3\n retries: 1\n+backoff: 2\n")
    names, omitted = extract_names(diff, limit=10)
    assert [(n["kind"], n["name"], n["siblings"]) for n in names] == [
        ("command_line_flag", "--max-retries", ["--dry-run", "--verbose"]),
        ("configuration_key", "backoff", ["retries", "timeout"])]
    assert omitted == 0
    assert extract_names(diff, limit=1) == (names[:1], 1)


def test_settings_are_off_by_default_and_require_context():
    plain = parse_config(b"models: {default: {model: m}}\n")
    assert plain.context.cross_reference == CrossReferenceSettings()
    assert "cross_reference" not in parse_config(
        b"models: {default: {model: m}}\ncontext: {enabled: true}\n").to_dict()["context"]
    enabled = parse_config(CONFIG)
    assert enabled.to_dict()["context"]["cross_reference"]["enabled"] is True
    assert parse_config(json.dumps(enabled.to_dict()).encode()) == enabled
    for bad in (b"context: {cross_reference: {enabled: true}}",
                b"context: {enabled: true, cross_reference: {max_files: 0}}",
                b"context: {enabled: true, cross_reference: {other: 1}}"):
        with pytest.raises(ConfigError):
            parse_config(b"models: {default: {model: m}}\n" + bad)


@pytest.mark.parametrize("strategy", ["panel", "iterative"])
def test_reviewers_read_the_record_in_every_strategy(tmp_path, monkeypatch, strategy):
    import asyncio
    from pathlib import Path

    from test_panel import install

    from scrutare.engine.session_models import NareRuntime
    from scrutare.engine.strategy import run_review

    config = CONFIG + f"strategy: {strategy}\npersonas: [security]\n".encode()
    run, parsed = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"], config)
    for name in ("reviews.json", "comments.json", "review_comments.json"):
        (run / name).write_text("[]\n")
    install(monkeypatch, {"security": ()})
    result = asyncio.run(run_review(run, parsed, runtime=NareRuntime(Path("nare"))))
    assert result.verdict is not None and result.verdict.verdict == "approve"
    roots = [path for path in (run / "review-inputs", run / "iterative-round" / "review-inputs")
             if path.exists()]
    assert len(roots) == (2 if strategy == "iterative" else 1)
    assert all((root / CROSS_REFERENCE_FILE).read_bytes()
               == (run / CROSS_REFERENCE_FILE).read_bytes() for root in roots)


def test_a_file_also_named_in_related_paths_is_accepted(tmp_path):
    config = CONFIG.replace(b"context: {enabled: true,", b"context: {enabled: true, "
                            b"related_paths: [src/app/stage_jobs/reviewer.py],")
    run, parsed = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"], config)
    assert "src/app/stage_jobs/reviewer.py" in [e["path"] for e in record(run)["files"]]
    prepare_review_inputs(run, parsed)


def test_an_excerpt_whose_file_context_left_out_is_withheld(tmp_path):
    # Context keeps one file per side: the changed file. Excerpts cannot be checked then.
    config = CONFIG.replace(b"context: {enabled: true,", b"context: {enabled: true, max_files: 1,")
    run, parsed = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"], config)
    assert record(run)["files"]
    shown = json.loads((prepare_review_inputs(run, parsed).root / CROSS_REFERENCE_FILE)
                       .read_bytes())
    assert all(entry["excerpt"] == [] and entry["excerpt_withheld"] == "file_limit"
               for entry in shown["files"])


def test_excerpts_never_quote_a_line_past_the_final_newline(tmp_path):
    run, _ = run_dir(tmp_path, ENV_DIFF, ENV_HEAD, ["agent/entrypoint.sh"])
    for entry in record(run)["files"]:
        last = entry["excerpt"][-1]
        assert last["start_line"] - 1 + len(last["lines"]) <= ALLOWLIST.count(b"\n")
        assert last["lines"][-1] == ")"
