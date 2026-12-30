"""Focused reviews use only changed lines and bounded, captured dependencies."""

import asyncio
import difflib
import json
import sys
from pathlib import Path

import pytest
from test_panel import install
from test_post_review import REF, SHA, CaptureClient, metadata
from test_repository_context import Objects
from test_review_run import RAW, service

from scrutare.config import ConfigError, parse_config
from scrutare.engine.persona_inputs import prepare_persona_inputs
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.engine.session_models import NareRuntime
from scrutare.replay import replay_run

CONFIG = (RAW + b"context: {enabled: true}\ninspection: {compact_context: true, targeted: true}\n"
          b"findings: {artifacts: {enabled: false}, evidence: v2}\n"
          b"verdict: {require_anchor_evidence: true}\n")
WORKFLOW = ".github/workflows/ci.yml"
SCRIPT = """steps:
  - run: |
      set +e
      set -uo pipefail
      if test -s items; then
        bash tools/verify-build.sh > "$results"
      fi
      while read -r item; do
        echo "$item"
      done < "$results"
      echo done
"""
CALLER = """import { escapeHtml } from "./text.js";
import { badge } from "./ui.js";
function display(row) {
  const title = row.label ? `Value ${escapeHtml(row.label)}` : "empty";
  return badge(title, { kind: "plain" });
}
"""
HELPER = """import { escapeHtml } from "./text.js";
export function badge(value, { kind } = {}) {
  const label = escapeHtml(kind);
  return `<b>${escapeHtml(value)}${label}</b>`;
}
"""


def test_targeted_is_opt_in_and_requires_captured_comment_reviews():
    assert "inspection" not in parse_config(RAW).to_dict()
    cfg = parse_config(CONFIG)
    assert cfg.inspection.targeted and parse_config(json.dumps(cfg.to_dict())) == cfg
    for raw in (CONFIG.replace(b"targeted: true", b"targeted: 1"),
                RAW + b"inspection: {targeted: true}\n",
                CONFIG + b"strategy: iterative\n", CONFIG + b"github: {post_mode: review}\n"):
        with pytest.raises(ConfigError, match="inspection.targeted"):
            parse_config(raw)


def test_dropped_blocker_policy_requires_anchor_evidence_and_a_panel():
    assert "escalate_dropped_blockers" not in parse_config(CONFIG).to_dict()["verdict"]
    raw = CONFIG.replace(b"require_anchor_evidence: true",
                         b"require_anchor_evidence: true, escalate_dropped_blockers: true")
    cfg = parse_config(raw)
    assert cfg.verdict.escalate_dropped_blockers and parse_config(json.dumps(cfg.to_dict())) == cfg
    for bad in (raw.replace(b"escalate_dropped_blockers: true", b"escalate_dropped_blockers: 1"),
                raw.replace(b"require_anchor_evidence: true", b"require_anchor_evidence: false"),
                raw.replace(b", targeted: true", b"") + b"strategy: iterative\n"):
        with pytest.raises(ConfigError, match="escalate_dropped_blockers"):
            parse_config(bad)


def test_behavior_comparison_is_an_opt_in_part_of_targeted_review():
    assert "compare_behavior" not in parse_config(CONFIG).to_dict()["inspection"]
    raw = CONFIG.replace(b"targeted: true", b"targeted: true, compare_behavior: true")
    cfg = parse_config(raw)
    assert cfg.inspection.compare_behavior and parse_config(json.dumps(cfg.to_dict())) == cfg
    for invalid in (raw.replace(b"targeted: true", b"targeted: false"),
                    raw.replace(b"compare_behavior: true", b"compare_behavior: 1")):
        with pytest.raises(ConfigError, match="inspection.compare_behavior"):
            parse_config(invalid)


def test_targeted_example_keeps_the_focused_budget_and_evidence_contract():
    from dataclasses import replace

    examples = Path(__file__).resolve().parents[1] / "examples"
    focused = parse_config((examples / "self-hosted-focused.yaml").read_bytes())
    example = (examples / "self-hosted-targeted.yaml").read_bytes()
    targeted = parse_config(example)
    assert targeted == replace(
        focused, inspection=replace(focused.inspection, targeted=True, short_paths=True),
        models=replace(focused.models, session_wrapup_seconds=600, session_wrapup_turns=9,
                       reserve_final_turn=True, enforce_wrapup_seconds=True,
                       default=replace(focused.models.default, max_cutoffs=1)),
        findings=replace(focused.findings, trace_correction=True, match_trace_lines=True,
                         match_deleted_lines=True, match_blank_lines=True,
                         match_off_patch_lines=True, match_deleted_blocks=True,
                         match_reanchored_lines=True, match_corrected_lines=True),
        context=replace(focused.context, tests_and_contracts=True, max_file_bytes=262144),
        verdict=replace(focused.verdict, require_failure_path=True, require_statement_quotes=True,
                        escalate_dropped_blockers=True))
    experiment = parse_config(example.replace(b"# compare_behavior:", b"compare_behavior:"))
    assert experiment == replace(
        targeted, inspection=replace(targeted.inspection, compare_behavior=True))


def flags(path, code, *changed, helper=HELPER):
    from scrutare.engine.code_checks import check_code
    lines = code.splitlines()
    selected = {n: lines[n - 1] for n in changed}
    return check_code({path: selected}, {path: code, "src/ui.js": helper})


def test_disabled_errexit_followed_by_unchecked_verifier():
    (entry,) = flags(WORKFLOW, SCRIPT, 3)
    assert (entry["file"], entry["line"], entry["rule"]) == (WORKFLOW, 3, "ignored-status")
    assert "line 6" in entry["problem"] and "empty" in entry["problem"]
    assert flags(WORKFLOW, SCRIPT, 4) == []  # Only context lines match.
    assert flags("misc/data.yml", SCRIPT, 3) == []
    assert flags(WORKFLOW, SCRIPT.replace("run: |", "description: |"), 3) == []
    assert flags("ci.sh", 'set +e\n./check.sh > "$log"\ncat "$log"\n', 1)
    assert flags(WORKFLOW, SCRIPT, 6)[0]["line"] == 6
    assert flags(WORKFLOW, SCRIPT.replace("set +e", "set -e"), 6) == []


def test_failure_inside_read_loop_does_not_run_on_empty_verifier_output():
    script = ('set +e\nreport=rows.log\nbash verify-build.sh > "$report"\n'
              'while read -r row; do\n  exit 1\ndone < "$report"\necho passed\n')
    assert flags("step.sh", script, 1)[0]["rule"] == "ignored-status"
    fixed = script.replace('> "$report"', '> "$report" || exit $?')
    assert not flags("step.sh", fixed, 1)
    assert not flags("step.sh", script.replace("while read", "exit 1\nwhile read"), 1)


@pytest.mark.parametrize("replacement", [
    "set -e\n        bash tools/verify-build.sh > \"$results\"",
    'bash tools/verify-build.sh > "$results" || exit 1',
    'if ! bash tools/verify-build.sh > "$results"; then exit 1; fi',
    'bash tools/verify-build.sh > "$results"\n        status=$?',
    'bash tools/verify-build.sh > "$results"\n        # comment\n        exit $?',
    'echo "verify-build.sh" > "$results"', 'bash tools/verify-build.sh > "$other"',
    'bash tools/verify-build.sh > "$results"\n        test -s "$results" || exit 1',
    '# bash tools/verify-build.sh > "$results"',
    'echo ok\n  - run: |\n      bash tools/verify-build.sh > "$results"',
])
def test_no_shell_alert_for_guarded_unrelated_or_other_steps(replacement):
    assert not flags(WORKFLOW, SCRIPT.replace('bash tools/verify-build.sh > "$results"',
                                                replacement), 3)


def test_escaped_argument_must_reach_the_same_escaper_in_a_captured_helper():
    (entry,) = flags("src/page.js", CALLER, 4, 5)
    assert (entry["rule"], entry["line"]) == ("double-escape", 5)
    assert "src/ui.js:4" in entry["problem"] and "twice" in entry["problem"]
    assert not flags("src/page.js", CALLER, 2)
    for other in ("", HELPER.replace("escapeHtml(value)", "value"),
                  HELPER.replace("text.js", "other.js"),
                  HELPER.replace("badge(", "other("), HELPER.replace("return ", "// return ")):
        assert not flags("src/page.js", CALLER, 4, 5, helper=other)
    for code in (CALLER.replace("badge(title,", "badge(row.label,"),
                 CALLER.replace("escapeHtml(row.label)", "row.label"),
                 CALLER.replace("`Value ${escapeHtml(row.label)}`",
                                '"Value ${escapeHtml(row.label)}"'),
                 CALLER.replace("return badge", "// return badge"),
                 CALLER.replace("return badge", "}\nfunction other(title) {\n  return badge")):
        assert not flags("src/page.js", code, *range(1, len(code.splitlines()) + 1))


def test_direct_escape_call_to_a_renderer_needs_no_local_binding():
    direct = CALLER.replace("badge(title,", "badge(escapeHtml(row.label),")
    assert flags("src/page.js", direct, 5)[0]["line"] == 5
    assert not flags("src/page.js", direct.replace("escapeHtml(row.label),", "row.label,"), 5)
    assert not flags("src/page.js", direct, 5, helper=HELPER.replace("value)", "other)"))


class Project(Objects, CaptureClient):
    def __init__(self, source=CALLER):
        super().__init__()
        self.content.update({"src/page.js": source.encode(), "src/ui.js": HELPER.encode(),
                             "src/text.js": b"export function escapeHtml(s) {\n"
                                            b"  return s.replaceAll('&', '&amp;');\n}\n"})

    def get_pr(self, ref):
        return metadata(head={"sha": SHA, "repo": {"full_name": "owner/repo"}})

    def get_diff(self, ref):
        lines = self.content["src/page.js"].decode().splitlines()
        return ("diff --git a/src/page.js b/src/page.js\n--- a/src/page.js\n+++ b/src/page.js\n"
                f"@@ -1 +1,{len(lines)} @@\n-old\n" + "".join(f"+{line}\n" for line in lines))

    def get_files(self, ref):
        return [{"filename": "src/page.js", "status": "modified"}]


def review(tmp_path, monkeypatch, raw=CONFIG, *, failed=False, source=CALLER):
    if failed:
        from test_panel_partial_coverage import install as failures
        failures(monkeypatch, {"security": ("failed", "timeout", False, False, ())})
    else:
        install(monkeypatch, {"security": ()})
    return asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path, no_post=True,
        runtime=NareRuntime(Path(sys.executable)), capture_client=Project(source)))


@pytest.mark.parametrize("failed", [False, True])
def test_review_retains_code_checks_through_preview_timeout_and_replay(
        tmp_path, monkeypatch, failed):
    result = review(tmp_path, monkeypatch, failed=failed)
    root = result.run_dir
    cfg = parse_config(CONFIG)
    inputs = prepare_review_inputs(root, cfg)
    prompt = prepare_persona_inputs(inputs, cfg.personas)[0].prompt
    assert "escaping" in prompt and "exit status" not in prompt
    assert "src/ui.js" not in prompt and "badge" not in prompt  # No check conclusions in prompt.
    assert result.preview.event == "COMMENT" and "Targeted review" in result.preview.body
    assert "Code check" in result.preview.body and "page\\.js:5" in result.preview.body
    assert "findings.artifacts" not in result.preview.body
    assert not json.loads((root / "findings.json").read_bytes())
    replay = replay_run(root)
    assert replay.exit_code == 0 and replay.verdict.none_finished == failed
    assert replay.verdict.verdict == "changes_requested"
    (group,) = replay.verdict.checks
    assert group.sources[0].persona == "check:code" and group.anchor.line == 5
    record = root / "artifact-check.json"
    original = record.read_bytes()
    record.write_bytes(original.replace(b"twice", b"once"))
    assert replay_run(root).exit_code != 0
    record.unlink()
    assert replay_run(root).exit_code != 0


def test_excluded_or_unavailable_imports_cannot_substantiate_a_claim(tmp_path, monkeypatch):
    raw = CONFIG.replace(b"enabled: true", b"enabled: true, exclude: [src/ui.js]")
    result = review(tmp_path, monkeypatch, raw)
    assert result.verdict == "approve"
    assert "Targeted review" in result.preview.body and "Code check" not in result.preview.body
    assert not replay_run(result.run_dir).verdict.checks
    assert all(p.read_bytes() != HELPER.encode()
               for p in (result.run_dir / "review-inputs").iterdir())
    (result.run_dir / "artifact-check.json").unlink()
    assert replay_run(result.run_dir).exit_code != 0


@pytest.mark.parametrize("excluded", [False, True])
def test_default_and_filtered_reviews_do_not_follow_imports(tmp_path, monkeypatch, excluded):
    raw = (CONFIG + b"github: {paths: {exclude: ['src/page.js']}}\n" if excluded
           else CONFIG.replace(b"targeted: true", b"targeted: false"))
    result = review(tmp_path, monkeypatch, raw)
    manifest = json.loads((result.run_dir / "review-inputs/repository-context.json").read_bytes())
    assert {entry["path"] for entry in manifest["entries"]} == {"src/page.js"}
    assert not replay_run(result.run_dir).verdict.checks
    assert "Targeted review" not in result.preview.body


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("compare", [True, False])
def test_targeted_review_scopes_each_batch_and_rechecks_captured_line_numbers(
        tmp_path, short, compare):
    from dataclasses import replace

    from scrutare.engine.ingestion import ingest_pr

    class MixedProject(Project):
        def get_pr(self, ref):
            return super().get_pr(ref) | {"changed_files": 2}

        def get_diff(self, ref):
            return (super().get_diff(ref) + "diff --git a/src/ci.sh b/src/ci.sh\n"
                    "--- a/src/ci.sh\n+++ b/src/ci.sh\n@@ -1 +1,3 @@\n-old\n"
                    '+set +e\n+bash verify.sh > "$log"\n+cat "$log"\n')

        def get_files(self, ref):
            return super().get_files(ref) + [{"filename": "src/ci.sh", "status": "modified"}]

    project = MixedProject()
    # The head is missing the claimed change. A patch alone cannot create a code check.
    project.content["src/ci.sh"] = b'set -e\nbash verify.sh > "$log"\ncat "$log"\n'
    raw = CONFIG.replace(b"targeted: true", b"targeted: true, batch_lines: 3")
    if short:
        raw = raw.replace(b"targeted: true", b"targeted: true, short_paths: true")
    if compare:
        raw = raw.replace(b"targeted: true", b"targeted: true, compare_behavior: true")
    cfg = parse_config(raw)
    root = ingest_pr(project, REF, tmp_path, config_bytes=raw, config_data=cfg.to_dict(),
                     review_config=cfg)
    inputs = prepare_review_inputs(root, cfg)
    descriptor, = prepare_persona_inputs(inputs, cfg.personas)
    js, shell = (replace(descriptor, batch=i).prompt for i in (1, 2))
    for prompt in (js, shell):
        assert ("removed line" in prompt) is compare
        assert ("only demonstrable behavior introduced by an added line" in prompt) != compare
    assert "escaping" in js and "exit status" not in js
    assert "exit status" in shell and "escaping" not in shell
    if compare and short:
        # Batches follow the patch, whereas source aliases follow sorted filenames.
        assert "f003.txt -> f004.txt" in js and "f001.txt" not in js
        assert "f001.txt -> f002.txt" in shell and "f003.txt" not in shell
        assert "f005.txt" not in js  # A captured dependency has no changed-file pair.
    elif compare:
        assert "changed_path" in js and "changed_path" in shell
        assert "repository-base-" not in js and "repository-head-" not in shell
    else:
        assert "f003.txt" not in js and "f001.txt" not in shell
    if short:
        parts = ((1, js, "page.js", "ci.sh"), (2, shell, "ci.sh", "page.js"))
        for i, prompt, own, other in parts:
            name = f"batch-{i}-review.txt"
            packet = (inputs.root / name).read_text()
            assert name in prompt and own in packet and other not in packet
    record = json.loads((root / "artifact-check.json").read_bytes())
    assert [item["file"] for item in record["code"]["flagged"]] == ["src/page.js"]


@pytest.mark.parametrize("status,paired", [("renamed", True), ("added", False)])
def test_comparison_pairs_renames_but_never_invents_a_base(tmp_path, status, paired):
    from scrutare.engine.ingestion import ingest_pr

    class Change(Project):
        def get_diff(self, ref):
            diff = super().get_diff(ref)
            if status == "renamed":
                return diff.replace("a/src/page.js", "a/src/text.js")
            return (diff.replace("--- a/src/page.js", "new file mode 100644\n--- /dev/null")
                    .replace("@@ -1 ", "@@ -0,0 ").replace("\n-old\n", "\n"))

        def get_files(self, ref):
            row = {"filename": "src/page.js", "status": status}
            if status == "renamed":
                row["previous_filename"] = "src/text.js"
            return [row]

    raw = CONFIG.replace(b"targeted: true",
                         b"targeted: true, short_paths: true, compare_behavior: true")
    cfg = parse_config(raw)
    run = ingest_pr(Change(), REF, tmp_path, config_bytes=raw, config_data=cfg.to_dict(),
                    review_config=cfg)
    inputs = prepare_review_inputs(run, cfg)
    prompt = prepare_persona_inputs(inputs, cfg.personas)[0].prompt
    assert ("f001.txt -> f002.txt" in prompt) is paired
    assert "src/text.js" not in prompt and "src/page.js" not in prompt
    if not paired:
        assert "f001.txt" not in prompt and "no captured pair" in prompt.lower()


def test_only_bounded_relative_imports_from_selected_js_additions():
    from scrutare.engine.code_checks import imported_paths, review_focus
    lines = {i: f'import {{ fn }} from "./x{i}.js";' for i in range(1, 13)}
    imports = {0: 'import { a } from "../parent.js";', **lines}
    assert imported_paths({"src/a.js": imports, "a.md": lines}) == tuple(
        f"src/x{i}.js" for i in range(1, 9))
    assert "exit status" in review_focus((WORKFLOW,))
    assert "escaping" not in review_focus((WORKFLOW,))
    assert "escaping" not in review_focus(("src/app.py",))


HOOK_BASE = """def render_hook(action):
    script = ["#!/bin/bash", "set +e", "failed=0"]
    script.extend(["trap 'failed=1' ERR", "{", action.command or fallback(), "}", "trap - ERR"])
    return "\\n".join(script)
"""
HOOK_HEAD = """def render_hook(action):
    script = ["#!/bin/bash", "set +e", "failed=0"]
    script += ["if (", action.command, ") >/dev/null 2>&1; then", ":", "else", "failed=1", "fi"]
    return "\\n".join(script)
"""
HOOK_CONFIG = CONFIG.replace(b"targeted: true", b"targeted: true, generated_shell_checks: true")


def test_generated_shell_check_requires_targeted_review():
    assert "generated_shell_checks" not in parse_config(CONFIG).to_dict()["inspection"]
    config = parse_config(HOOK_CONFIG)
    assert config.inspection.generated_shell_checks
    assert parse_config(json.dumps(config.to_dict())) == config
    for bad in (HOOK_CONFIG.replace(b"targeted: true", b"targeted: false"),
                HOOK_CONFIG.replace(b"generated_shell_checks: true", b"generated_shell_checks: 1")):
        with pytest.raises(ConfigError, match="generated_shell_checks"):
            parse_config(bad)


def test_generated_shell_requires_the_same_script_command_and_removed_error_trap():
    from scrutare.engine.code_checks import check_code

    def check(before=HOOK_BASE, after=HOOK_HEAD, line=3, text=None):
        path = "build.py"
        changed = {line: text or after.splitlines()[line - 1]}
        return check_code({path: changed}, {path: after}, bases={path: before})

    entry, = check()
    assert (entry["rule"], entry["line"]) == ("lost-shell-status", 3)
    assert "false; true" in entry["problem"] and "base line 3" in entry["problem"]
    assert not check(line=4)
    assert not check(text="unrelated change")
    assert not check(before="")
    assert not check(before=HOOK_HEAD)
    assert not check(before=HOOK_BASE.replace(" ERR", " EXIT"))
    assert not check(after=HOOK_HEAD.replace("action.command", "action.name"))
    assert not check(after=HOOK_HEAD.replace("render_hook", "other_hook"))
    assert not check(after=HOOK_HEAD.replace("script +=", "other +="))
    assert not check(after=HOOK_HEAD.replace("set +e", "set -e"))
    assert not check(after=HOOK_HEAD.replace("if (", "if validate"))
    assert not check(after=HOOK_HEAD.replace("action.command", "checked(action.command)"))
    assert not check(after=HOOK_HEAD.replace("action.command", "action.command["))
    retained = HOOK_BASE.splitlines()[2] + "\n    return"
    assert not check(after=HOOK_HEAD.replace("    return", retained))
    nested = HOOK_HEAD.replace("    script +=", "    def other():\n        script +=")
    assert not check(after=nested, line=4)
    assert not check(after=HOOK_HEAD + "#" * 262_144)
    loop = HOOK_HEAD.replace("    script +=", "    for action in actions:\n        script +=")
    assert check(after=loop, line=4)[0]["line"] == 4


@pytest.mark.parametrize("enabled", [False, True])
def test_generated_shell_status_replays_with_the_recorded_setting(tmp_path, monkeypatch, enabled):
    from test_repository_context import blob_id

    class HookProject(Project):
        def get_commit(self, repository, sha):
            return ("d" if sha == "b" * 40 else "c") * 40

        def get_tree(self, repository, sha):
            source = HOOK_BASE if sha == "d" * 40 else HOOK_HEAD
            return ({"path": "build.py", "mode": "100644", "type": "blob",
                     "sha": blob_id(source.encode()), "size": len(source.encode())},)

        def get_blob(self, repository, sha, *, max_bytes):
            return next(s.encode() for s in (HOOK_BASE, HOOK_HEAD) if blob_id(s.encode()) == sha)

        def get_diff(self, ref):
            return "diff --git a/build.py b/build.py\n" + "".join(difflib.unified_diff(
                HOOK_BASE.splitlines(True), HOOK_HEAD.splitlines(True), "a/build.py", "b/build.py"))

        def get_files(self, ref):
            return [{"filename": "build.py", "status": "modified"}]

    raw = HOOK_CONFIG if enabled else CONFIG
    install(monkeypatch, {"security": ()})
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path, no_post=True,
        runtime=NareRuntime(Path(sys.executable)), capture_client=HookProject()))
    replay = replay_run(result.run_dir)
    assert replay.exit_code == 0
    assert len(replay.verdict.checks) == int(enabled)
    assert result.preview.event == "COMMENT"
    if enabled:
        assert "build\\.py:3" in result.preview.body and "false; true" in result.preview.body
