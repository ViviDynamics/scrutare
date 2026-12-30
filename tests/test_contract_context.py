"""Tests and API descriptions are bounded supporting evidence, never extra anchors."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from test_panel import install
from test_post_review import REF
from test_repository_context import blob_id
from test_review_run import service
from test_targeted_review import CONFIG, Project

from scrutare.config import ConfigError, parse_config
from scrutare.engine.ingestion import ingest_pr
from scrutare.engine.persona_inputs import prepare_persona_inputs
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.engine.session_models import NareRuntime
from scrutare.replay import replay_run

RAW = CONFIG.replace(b"enabled: true", b"enabled: true, tests_and_contracts: true").replace(
    b"require_anchor_evidence: true", b"require_anchor_evidence: true, require_failure_path: true")


def fixture():
    project = Project()
    project.content.update({
        "src/page.spec.js": b"it('renders', () => display({label: 'x'}));\n",
        "tests/test_page.js": b"// API\nassert.equal(display({}), 'empty');\n",
        "tests/test_account.js": b"unrelated test",
        "api.md": b"# Public API\n\nUse display({label}) for page titles.\n",
        "misc.md": b"unrelated document",
    })
    return project


def prepare(tmp_path, project, raw=RAW):
    cfg = parse_config(raw)
    root = ingest_pr(project, REF, tmp_path, config_bytes=raw, config_data=cfg.to_dict(),
                     review_config=cfg)
    inputs = prepare_review_inputs(root, cfg)
    prompt = prepare_persona_inputs(inputs, cfg.personas)[0].prompt
    rows = [json.loads(line) for line in (inputs.root / "sources.jsonl").read_text().splitlines()]
    return inputs, prompt, {row["path"]: row for row in rows if row.get("role")}


def test_related_evidence_only_at_head_no_new_anchor_or_unrelated_reads(tmp_path):
    project = fixture()
    inputs, prompt, extras = prepare(tmp_path, project)
    assert inputs.effective_files == ("src/page.js",)
    assert set(extras) == {"src/page.spec.js", "tests/test_page.js", "api.md"}
    assert extras["api.md"]["role"] == "api_contract"
    assert extras["tests/test_page.js"]["role"] == "related_test"
    assert 3 in extras["api.md"]["matches"] and 2 in extras["tests/test_page.js"]["matches"]
    assert all(row["side"] == "head" and row["status"] == "captured" for row in extras.values())
    assert "api_contract" in prompt and "related_test" in prompt and "failure_path" in prompt
    assert all(blob_id(text) not in {c[2] for c in project.calls} for text in
               (b"unrelated test", b"unrelated document"))
    assert (inputs.root / "diff.patch").read_text() == project.get_diff(REF)


def test_disabled_preserves_old_settings_and_discovery(tmp_path):
    assert "tests_and_contracts" not in parse_config(CONFIG).to_dict()["context"]
    _, prompt, extras = prepare(tmp_path, fixture(), CONFIG)
    assert not extras and "related_test" not in prompt and "failure_path" not in prompt
    for raw in (RAW.replace(b"enabled: true", b"enabled: false"),
                RAW.replace(b"tests_and_contracts: true", b"tests_and_contracts: 1")):
        with pytest.raises(ConfigError, match="tests_and_contracts"):
            parse_config(raw)


def test_discovery_obeys_tree_budget_and_does_not_duplicate_explicit_files(tmp_path):
    project = fixture()
    raw = RAW.replace(b"enabled: true", b"enabled: true, max_tree_requests: 2, "
                      b"related_paths: [api.md]")
    inputs, _, extras = prepare(tmp_path, project, raw)
    assert set(extras) == {"src/page.spec.js"}
    # Ingestion also reads the root for attributes, outside the context budget.
    assert {c[2] for c in project.calls if c[0] == "tree"} == {"c" * 40, "e" * 40}
    data = json.loads((inputs.root / "repository-context.json").read_bytes())
    assert data["tree_requests"] == 2
    assert [e["reason"] for e in data["entries"] if e["path"] == "api.md"] == [
        "explicit_related", "explicit_related"]


def test_hints_are_bounded_and_ignore_unchanged_text():
    from scrutare.engine.contract_context import identifiers, matching_lines

    words = identifiers(b"--- a/before.py\n+++ b/after.py\n notEdited()\n+display(value)\n")
    assert words == {"display"}
    assert matching_lines(b"notEdited()\ndisplay()\n" * 50, words) == [2, 8, 14, 20, 26, 32]


@pytest.mark.parametrize("limit,status", [
    ("exclude: [api.md]", "excluded"), ("include: ['src/**']", "excluded"),
    ("max_files: 3", "file_limit"), ("max_total_bytes: 10", "total_limit"),
    ("max_file_bytes: 12", "oversized"),
])
def test_no_extra_blobs_beyond_policy_or_budget(tmp_path, limit, status):
    project = fixture()
    raw = RAW.replace(b"enabled: true", b"enabled: true, " + limit.encode())
    _, _, extras = prepare(tmp_path, project, raw)
    assert extras["api.md"]["status"] == status and "matches" not in extras["api.md"]
    assert blob_id(project.content["api.md"]) not in {c[2] for c in project.calls}


def test_discovery_bounded_per_package_and_replay_rejects_tampering(tmp_path, monkeypatch):
    project = fixture()
    for i in range(10):
        project.content[f"tests/test_{i}_page.js"] = f"display({i})\n".encode()
    install(monkeypatch, {"security": ()})
    result = asyncio.run(service().review_pr(
        REF, parse_config(RAW), config_bytes=RAW, runs_root=tmp_path, no_post=True,
        runtime=NareRuntime(Path(sys.executable)), capture_client=project))
    root = result.run_dir
    assert replay_run(root).exit_code == 0
    manifest = root / "repository-context" / "repository-context.json"
    data = json.loads(manifest.read_bytes())
    extra = [e for e in data["entries"] if e["reason"] == "related_test"]
    assert len(extra) == 6 and all(not e["eligible"] for e in extra)
    extra[0]["path"] = "other.txt"
    manifest.write_text(json.dumps(data))
    assert replay_run(root).exit_code != 0


def test_package_tests_and_global_contract_ranked_before_loose_matches():
    from scrutare.engine.contract_context import discover

    tree = {"packages/cart/tests/unit": ["test_003_order_totals.py", "test_order_tax.py"],
            "packages/cart/src": ["order_totals.spec.ts", "orders.py"],
            "docs": ["SPEC.md", "history.md"], "tests": ["test_order_totals.py"],
            "packages/cart": ["openapi.yaml", ".env", "other.py", "../api.md"]}
    rows = discover(["packages/cart/src/order_totals.py"], set(), lambda d: tree.get(d, []))
    assert [r["path"] for r in rows if r["reason"] == "related_test"] == [
        "packages/cart/src/order_totals.spec.ts",
        "packages/cart/tests/unit/test_003_order_totals.py",
        "packages/cart/tests/unit/test_order_tax.py"]
    assert {r["path"] for r in rows if r["reason"] == "api_contract"} == {
        "packages/cart/openapi.yaml", "docs/SPEC.md"}


def test_sibling_command_test_exposes_removed_diagnostic_within_capture_policy(tmp_path):
    from test_cross_reference import run_dir

    source = "packages/catalog/src/sync.ts"
    local = "packages/catalog/test/sync.test.ts"
    consumer = "packages/client/tests/sync-command.test.ts"
    patch = (f"diff --git a/{source} b/{source}\n--- a/{source}\n+++ b/{source}\n"
             "@@ -1 +1 @@\n-throw new SyncFailure('no catalog found for this region')\n"
             "+throw new SyncFailure('missing catalog')\n")
    files = {source: b"throw new SyncFailure('missing catalog')\n", local: b"check()\n",
             consumer: b"test(SyncFailure)\n" * 40 + b"expect(e).toContain('no catalog found for')",
             "packages/client/tests/async.test.ts": b"unrelated\n",
             "packages/client/tests/syncing.test.ts": b"unrelated\n"}
    run, config = run_dir(tmp_path, patch.encode(), files, [source], RAW)
    view = prepare_review_inputs(run, config)
    assert view.effective_files == (source,)
    rows = [json.loads(line) for line in (view.root / "sources.jsonl").read_text().splitlines()]
    tests = [r for r in rows if r.get("role") == "related_test"]
    assert [r["path"] for r in tests] == [local, consumer]
    assert tests[1]["side"] == "head" and 41 in tests[1]["matches"]
    assert (view.root / tests[1]["artifact"]).read_bytes() == files[consumer]
    assert prepare_review_inputs(run, config) == view
    excluded = RAW.replace(b"enabled: true", b"enabled: true, exclude: ['packages/client/**']")
    run, config = run_dir(tmp_path / "limited", patch.encode(), files, [source], excluded)
    view = prepare_review_inputs(run, config)
    entries = json.loads((view.root / "repository-context.json").read_bytes())["entries"]
    entry, = [r for r in entries if r["path"] == consumer]
    assert entry["status"] == "excluded" and not entry["eligible"] and entry["artifact"] is None


def test_sibling_discovery_never_traverses_arbitrary_or_unbounded_directories():
    from scrutare.engine.contract_context import discover

    calls = []

    def listing(folder):
        calls.append(folder)
        if folder == "packages":
            return ["../", "one/two/", ".git/", "a\\b/", "link", "core/"] + [
                f"app{i}/" for i in range(100)]
        return ["sync.test.ts"] if folder.endswith("/test") else []

    rows = discover(["packages/core/src/sync.ts"], set(), listing)
    assert 1 < len(rows) <= 6 and len(calls) <= 24
    assert rows[0]["path"] == "packages/core/test/sync.test.ts"
    assert all(r["path"].startswith("packages/app") for r in rows[1:])
    assert not any(p.startswith(("packages/.", "packages/link", "packages/one", "packages/a\\"))
                   for p in calls)
