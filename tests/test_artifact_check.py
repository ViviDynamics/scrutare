"""The deterministic committed-artifact check (#195): detection, verdict, posting, replay."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from test_panel import install
from test_post_review import REF, SHA, CaptureClient, FakePoster, metadata
from test_review_run import RAW, service

from scrutare.config import ArtifactSettings, ConfigError, parse_config
from scrutare.engine.artifact_check import (
    ARTIFACT_CHECK_FILE,
    RUNTIME_PATTERNS,
    check_findings,
    flag_files,
)
from scrutare.engine.paths import ChangedFile
from scrutare.engine.session_models import NareRuntime
from scrutare.findings import Anchor, Finding, MergedFinding, derive_verdict
from scrutare.findings.models import FindingError
from scrutare.findings.verdict import CHECK_PERSONA, VerdictSettings
from scrutare.poster.payload import build_review_payload
from scrutare.replay import replay_run

# A tracked SQLite store a test run rewrote: GitHub's patch for it has no lines at all.
DB_DIFF = (
    "diff --git a/events.db b/events.db\n"
    "index 1111111..2222222 100644\n"
    "Binary files a/events.db and b/events.db differ\n"
)
CODE_DIFF = ("diff --git a/example.py b/example.py\n--- a/example.py\n+++ b/example.py\n"
             "@@ -1 +1 @@\n-old\n+new\n")
FILES = [{"filename": "events.db", "status": "modified"},
         {"filename": "example.py", "status": "modified"}]


class DatabaseClient(CaptureClient):
    def get_pr(self, ref):
        return {**super().get_pr(ref), "changed_files": 2}

    def get_diff(self, ref):
        return DB_DIFF + CODE_DIFF

    def get_files(self, ref):
        return FILES


def review(tmp_path, monkeypatch, raw=RAW, findings=()):
    install(monkeypatch, {"security": findings})
    poster = FakePoster(current=metadata(changed_files=2))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=DatabaseClient(),
        review_client=poster))
    return result, poster


def files(*entries):
    return tuple(ChangedFile(name, status) for name, status in entries)


def test_flags_binaries_and_runtime_state_but_not_source_or_deletions():
    flagged = flag_files(files(
        ("src/app.py", "modified"), ("events.db", "modified"), ("logs/run.log", "added"),
        ("pkg/__pycache__/app.cpython-312.pyc", "added"), (".coverage", "added"),
        ("web/dist/app.js", "added"), ("docs/logo.png", "added"), ("old.sqlite3", "removed"),
        ("cache/.DS_Store", "added"), ("data/store.sqlite-wal", "renamed"),
        ("data/events.sqlite3-journal", "added"),
    ), frozenset({"events.db", "docs/logo.png"}), ArtifactSettings())
    assert [(entry["file"], entry["binary"], entry["pattern"]) for entry in flagged] == [
        (".coverage", False, ".coverage"),
        ("cache/.DS_Store", False, ".DS_Store"),
        ("data/events.sqlite3-journal", False, "*.sqlite3-journal"),
        ("data/store.sqlite-wal", False, "*.sqlite-wal"),
        ("docs/logo.png", True, None),
        ("events.db", True, "*.db"),
        ("logs/run.log", False, "*.log"),
        ("pkg/__pycache__/app.cpython-312.pyc", False, "__pycache__/"),
        ("web/dist/app.js", False, "dist/"),
    ]


def test_allow_list_exempts_intended_files():
    settings = ArtifactSettings(allow=("tests/fixtures/**", "*.png"))
    assert flag_files(files(("tests/fixtures/sample.db", "added"), ("docs/logo.png", "added"),
                            ("events.db", "added")),
                      frozenset({"docs/logo.png"}), settings) == flag_files(
        files(("events.db", "added")), frozenset(), ArtifactSettings())


def test_findings_are_file_level_consistency_findings_on_line_one():
    (entry,) = flag_files(files(("events.db", "modified")), frozenset({"events.db"}),
                          ArtifactSettings())
    (group,) = check_findings({"flagged": [entry]})
    assert group.anchor == Anchor("events.db", 1, "RIGHT")
    assert group.categories == ("consistency",) and group.personas == (CHECK_PERSONA,)
    assert "database file" in group.problem and "findings.artifacts.allow" in group.reasons[0]


MODEL = b"models: {default: {model: m}}\n"


def test_config_defaults_on_with_an_empty_allow_list_and_keeps_default_bytes():
    assert parse_config(MODEL).findings.artifacts == ArtifactSettings(True, ())
    assert "findings" not in parse_config(MODEL).to_dict()
    config = parse_config(
        MODEL + b"findings: {artifacts: {enabled: false, allow: ['fixtures/**']}}")
    assert config.findings.artifacts == ArtifactSettings(False, ("fixtures/**",))
    assert config.to_dict()["findings"]["artifacts"] == {"enabled": False,
                                                         "allow": ["fixtures/**"]}
    assert parse_config(json.dumps(config.to_dict()).encode()) == config
    for bad in (b"findings: {artifacts: {allow: ['/abs']}}",
                b"findings: {artifacts: {allow: ['a/../b']}}",
                b"findings: {artifacts: {allow: [x, x]}}",
                b"findings: {artifacts: {enabled: 1}}",
                b"findings: {artifacts: {other: 1}}"):
        with pytest.raises(ConfigError):
            parse_config(MODEL + bad)


def test_a_check_finding_cannot_hide_among_model_findings():
    check = check_findings({"flagged": flag_files(
        files(("events.db", "added")), frozenset(), ArtifactSettings())})
    with pytest.raises(FindingError):
        derive_verdict(check, VerdictSettings())
    model = MergedFinding(Anchor("a.py", 1), "Problem",
                          (Finding(Anchor("a.py", 1), "security", "Problem", "Risk", "security"),))
    with pytest.raises(FindingError):
        derive_verdict((), VerdictSettings(), checks=(model,))


def test_committed_database_is_flagged_posted_in_the_body_and_replays(tmp_path, monkeypatch):
    result, poster = review(tmp_path, monkeypatch)
    run = result.run_dir
    record = json.loads((run / ARTIFACT_CHECK_FILE).read_bytes())
    assert record["checked_files"] == 2 and record["settings"] == {"enabled": True,
                                                                   "allow": []}
    assert record["patterns"] == [list(entry) for entry in RUNTIME_PATTERNS]
    assert [(e["file"], e["binary"], e["pattern"]) for e in record["flagged"]] == [
        ("events.db", True, "*.db")]
    # Advisory by default: consistency is an advisory category.
    assert (result.verdict, result.rule) == ("approve", "no_blocking_findings")
    verdict = json.loads((run / "verdict.json").read_bytes())
    (flagged,) = verdict["findings"]
    # The shape a labeled-defect scorer matches: the file, line 1, the head side.
    assert (flagged["file"], flagged["line"], flagged["side"]) == ("events.db", 1, "RIGHT")
    assert flagged["personas"] == [CHECK_PERSONA] and flagged["blocking"] is False
    # The panel's own findings artifact holds model findings only.
    assert json.loads((run / "findings.json").read_bytes()) == []
    (posted,) = poster.creates
    assert posted.event == "COMMENT" and posted.comments == ()
    assert "Findings: 1\n" in posted.body
    assert ("Artifact check (deterministic, no model): 1 file flagged.\n"
            "- events\\.db (consistency, advisory): This file looks like a database file"
            in posted.body)
    replay = replay_run(run)
    assert replay.exit_code == 0 and replay.issues == ()


def test_iterative_posts_and_records_the_same_verdict(tmp_path, monkeypatch):
    result, poster = review(tmp_path, monkeypatch, raw=RAW + b"strategy: iterative\n")
    verdict = json.loads((result.run_dir / "verdict.json").read_bytes())
    assert [entry["file"] for entry in verdict["findings"]] == ["events.db"]
    assert "Artifact check (deterministic, no model): 1 file flagged." in poster.creates[0].body
    assert replay_run(result.run_dir).exit_code == 0


def test_consistency_as_blocking_requests_changes(tmp_path, monkeypatch):
    raw = RAW + (b"github: {post_mode: review}\n"
                 b"verdict: {blocking_categories: [correctness, security, regression, "
                 b"consistency], advisory_categories: [style, docs]}\n")
    result, poster = review(tmp_path, monkeypatch, raw=raw)
    assert (result.verdict, result.rule) == ("changes_requested", "any_blocking_finding")
    (posted,) = poster.creates
    assert posted.event == "REQUEST_CHANGES"
    assert "- events\\.db (consistency, blocking)" in posted.body
    assert replay_run(result.run_dir).exit_code == 0


def test_check_findings_precede_model_findings(tmp_path, monkeypatch):
    from test_panel import finding
    result, poster = review(tmp_path, monkeypatch, findings=(
        finding(file="example.py", category="style"),))
    verdict = json.loads((result.run_dir / "verdict.json").read_bytes())
    assert [entry["file"] for entry in verdict["findings"]] == ["events.db", "example.py"]
    (posted,) = poster.creates
    # Only the model finding is inline; the check's finding is in the body.
    assert [comment.anchor.file for comment in posted.comments] == ["example.py"]
    assert "Findings: 2\n" in posted.body
    assert replay_run(result.run_dir).exit_code == 0


@pytest.mark.parametrize("strategy", ["panel", "debate", "iterative"])
@pytest.mark.parametrize("reason", ["provider", "timeout", "output_cap", "budget"])
def test_check_survives_no_model_answer(tmp_path, monkeypatch, strategy, reason):
    from test_panel_partial_coverage import install as failures

    complete = reason in ("output_cap", "budget")
    status = "partial" if reason == "budget" else "failed"
    failures(monkeypatch, {"security": (status, reason, False, complete, ())})
    raw = RAW + f"strategy: {strategy}\n".encode()
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=DatabaseClient(),
        no_post=True))
    assert result.panel_status == "partial" and result.accounting_complete is complete
    assert (result.verdict, result.rule) == ("escalated", "incomplete_coverage")
    assert result.incomplete_coverage == {
        "none_finished": True,
        "personas": [{"persona": "security", "status": status, "reason": reason}]}
    assert result.preview.event == "COMMENT" and not result.preview.comments
    body = result.preview.body
    assert "Incomplete" in body and "events\\.db" in body and "Findings: 1" in body
    assert "there are no findings" not in body.lower()
    assert json.loads((result.run_dir / "findings.json").read_bytes()) == []
    replay = replay_run(result.run_dir)
    assert replay.exit_code == 0 and replay.verdict.none_finished
    assert [f.anchor.file for f in replay.verdict.checks] == ["events.db"]


@pytest.mark.parametrize("artifacts", ["allow: ['*.db']", "enabled: false"])
def test_empty_check_cannot_turn_provider_outage_into_success(tmp_path, monkeypatch, artifacts):
    from test_panel_partial_coverage import install as failures

    failures(monkeypatch, {"security": ("failed", "provider", False, False, ())})
    raw = RAW + f"findings: {{artifacts: {{{artifacts}}}}}\n".encode()
    with pytest.raises(service().ReviewRunError, match="usable verdict"):
        asyncio.run(service().review_pr(
            REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
            runtime=NareRuntime(Path(sys.executable)), capture_client=DatabaseClient(),
            no_post=True))


@pytest.mark.parametrize("extra", [
    b"context: {enabled: true}\nfindings: {evidence: v2, assessment: {enabled: true}}\n",
    b"strategy: iterative\nreplies: {enabled: true}\n",
])
def test_file_warning_replays_without_assessment_or_reply_dispositions(
        tmp_path, monkeypatch, extra):
    from test_panel_partial_coverage import install as failures

    failures(monkeypatch, {"security": ("failed", "provider", False, False, ())})
    raw = RAW + extra
    poster = FakePoster(current=metadata(changed_files=2))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=DatabaseClient(),
        review_client=poster))
    assert result.incomplete_coverage["none_finished"]
    assert not (result.run_dir / "assessment.json").exists()
    assert not result.replies
    assert poster.creates[0].event == "COMMENT"
    assert "events\\.db" in poster.creates[0].body
    assert replay_run(result.run_dir).exit_code == 0


def test_split_failure_keeps_one_warning_and_names_every_missing_batch(tmp_path, monkeypatch):
    from test_panel_partial_coverage import install as failures

    class TwoChanges(DatabaseClient):
        def get_files(self, ref):
            return FILES + [{"filename": "second.py", "status": "modified"}]

        def get_diff(self, ref):
            return super().get_diff(ref) + CODE_DIFF.replace("example.py", "second.py")

        def get_pr(self, ref):
            return metadata(changed_files=3)

    failures(monkeypatch, {"security": ("failed", "timeout", False, False, ())})
    raw = RAW + b"inspection: {batch_lines: 1}\n"
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=TwoChanges(),
        no_post=True))
    assert result.incomplete_coverage == {
        "none_finished": True,
        "personas": [
            {"persona": "security-batch-1", "status": "failed", "reason": "timeout",
             "files": ["events.db", "example.py"]},
            {"persona": "security-batch-2", "status": "not_started",
             "reason": "accounting_incomplete", "files": ["second.py"]}]}
    assert result.preview.body.count("events\\.db") == 2  # Coverage and deterministic warning.
    assert "Findings: 1" in result.preview.body and "second\\.py" in result.preview.body
    assert replay_run(result.run_dir).exit_code == 0


def test_allowed_or_disabled_checks_flag_nothing(tmp_path, monkeypatch):
    allowed, poster = review(tmp_path / "a", monkeypatch,
                             raw=RAW + b"findings: {artifacts: {allow: ['*.db']}}\n")
    assert json.loads((allowed.run_dir / ARTIFACT_CHECK_FILE).read_bytes())["flagged"] == []
    assert json.loads((allowed.run_dir / "verdict.json").read_bytes())["findings"] == []
    assert "Artifact check" not in poster.creates[0].body
    off, poster = review(tmp_path / "b", monkeypatch,
                         raw=RAW + b"findings: {artifacts: {enabled: false}}\n")
    assert not (off.run_dir / ARTIFACT_CHECK_FILE).exists()
    assert "Artifact check" not in poster.creates[0].body
    assert replay_run(allowed.run_dir).exit_code == 0 and replay_run(off.run_dir).exit_code == 0


def test_replay_reports_an_edited_record(tmp_path, monkeypatch):
    result, _ = review(tmp_path, monkeypatch)
    path = result.run_dir / ARTIFACT_CHECK_FILE
    record = json.loads(path.read_bytes())
    record["flagged"] = []
    path.write_bytes((json.dumps(record, sort_keys=True, indent=2) + "\n").encode())
    replay = replay_run(result.run_dir)
    assert replay.exit_code == 2
    assert [issue.code for issue in replay.issues] == ["artifact_check_disagrees"]


def test_payload_escapes_flagged_paths():
    (entry,) = flag_files(files(("@team/*evil*.log", "added")), frozenset(), ArtifactSettings())
    verdict = derive_verdict((), VerdictSettings(), checks=check_findings({"flagged": [entry]}))
    diff = ("diff --git a/@team/*evil*.log b/@team/*evil*.log\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/@team/*evil*.log\n@@ -0,0 +1 @@\n+x\n")
    payload = build_review_payload(verdict, diff, head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id="0" * 32)
    assert "- ＠team/\\*evil\\*\\.log (consistency, advisory)" in payload.body
    assert payload.comments == () and payload.event == "APPROVE"


def test_a_review_of_nothing_still_lists_a_flagged_file(tmp_path, monkeypatch):
    class NodeModulesClient(CaptureClient):
        def get_diff(self, ref):
            return ("diff --git a/web/node_modules/pkg/index.js b/web/node_modules/pkg/index.js\n"
                    "new file mode 100644\n--- /dev/null\n+++ b/web/node_modules/pkg/index.js\n"
                    "@@ -0,0 +1 @@\n+x\n")

        def get_files(self, ref):
            return [{"filename": "web/node_modules/pkg/index.js", "status": "added"}]

    module = service()

    async def no_session(*args, **kwargs):
        raise AssertionError("a review of nothing must not start a session")

    monkeypatch.setattr(module, "run_review", no_session)
    poster = FakePoster()
    result = asyncio.run(module.review_pr(
        REF, parse_config(RAW), config_bytes=RAW, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=NodeModulesClient(),
        review_client=poster))
    assert result.noop is not None and result.verdict == "approve"
    (posted,) = poster.creates
    assert posted.event == "COMMENT" and "Nothing to review" in posted.body
    assert "web/node\\_modules/pkg/index\\.js (consistency, advisory)" in posted.body
    verdict = json.loads((result.run_dir / "verdict.json").read_bytes())
    assert [entry["file"] for entry in verdict["findings"]] == ["web/node_modules/pkg/index.js"]
    assert replay_run(result.run_dir).exit_code == 0


def test_payload_bounds_a_long_listing_and_counts_the_rest():
    from scrutare.poster.payload import CHECKS_LISTED
    flagged = flag_files(files(*((f"web/node_modules/p{index}/index.js", "added")
                                 for index in range(1000))), frozenset(), ArtifactSettings())
    verdict = derive_verdict((), VerdictSettings(), checks=check_findings({"flagged": flagged}))
    payload = build_review_payload(verdict, "", head_sha=SHA, strategy="panel",
                                   post_mode="review", run_id="0" * 32)
    assert len(payload.body) < 30000
    assert "Findings: 1000\n" in payload.body
    assert f"and {1000 - CHECKS_LISTED} more (every one is in the saved verdict)" in payload.body


@pytest.mark.parametrize("swap", ["symlink", "fifo"])
def test_replay_refuses_a_linked_or_special_capture(tmp_path, monkeypatch, swap):
    import os
    result, _ = review(tmp_path, monkeypatch)
    patch = result.run_dir / "diff.patch"
    patch.unlink()
    if swap == "symlink":
        patch.symlink_to("/dev/zero")
    else:
        os.mkfifo(patch)
    from scrutare.config import parse_config as parse
    from scrutare.engine.artifact_check import ArtifactCheckError, verify_artifact_check
    with pytest.raises(ArtifactCheckError):
        verify_artifact_check(result.run_dir, parse(RAW))


def test_directory_patterns_need_a_directory_and_spare_source():
    names = ("build", "bin/build", "scripts/dist", "src/build/main.py", "app/build/tools.py",
             "a.db-migrate.py", "tools/dist/release.sh", "node_modules", "src/build.gradle")
    assert flag_files(files(*((name, "added") for name in names)), frozenset(),
                      ArtifactSettings()) == []
    flagged = flag_files(files(("web/build/bundle.js", "added"), ("Thumbs.db", "added"),
                               ("pkg.egg-info/PKG-INFO", "added"),
                               ("pkg.egg-info/setup.py", "added")),
                         frozenset(), ArtifactSettings())
    assert [(entry["file"], entry["kind"]) for entry in flagged] == [
        ("Thumbs.db", "operating system metadata"), ("pkg.egg-info/PKG-INFO", "build output"),
        ("pkg.egg-info/setup.py", "build output"), ("web/build/bundle.js", "build output")]


def test_linguist_generated_files_are_not_flagged():
    assert flag_files(files(("gen/schema.db", "added"), ("other.db", "added")), frozenset(),
                      ArtifactSettings(), generated=frozenset({"gen/schema.db"}))[0][
        "file"] == "other.db"


def test_a_review_of_nothing_with_a_blocking_flag_requests_changes(tmp_path, monkeypatch):
    class NodeModulesClient(CaptureClient):
        def get_diff(self, ref):
            return ("diff --git a/web/node_modules/pkg/index.js b/web/node_modules/pkg/index.js\n"
                    "new file mode 100644\n--- /dev/null\n+++ b/web/node_modules/pkg/index.js\n"
                    "@@ -0,0 +1 @@\n+x\n")

        def get_files(self, ref):
            return [{"filename": "web/node_modules/pkg/index.js", "status": "added"}]

    module = service()

    async def no_session(*args, **kwargs):
        raise AssertionError("a review of nothing must not start a session")

    monkeypatch.setattr(module, "run_review", no_session)
    raw = RAW + (b"github: {post_mode: review}\n"
                 b"verdict: {blocking_categories: [correctness, security, regression, "
                 b"consistency], advisory_categories: [style, docs]}\n")
    poster = FakePoster()
    result = asyncio.run(module.review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
        runtime=NareRuntime(Path(sys.executable)), capture_client=NodeModulesClient(),
        review_client=poster))
    assert result.verdict == "changes_requested"
    (posted,) = poster.creates
    assert posted.event == "REQUEST_CHANGES"
    assert "no reviewer read the change" in posted.body
    assert "not an approval" not in posted.body
    assert "(consistency, blocking)" in posted.body
    assert replay_run(result.run_dir).exit_code == 0


def test_replies_only_posts_a_new_blocking_flag_once(tmp_path, monkeypatch):
    class NodeModulesClient(CaptureClient):
        def get_diff(self, ref):
            return ("diff --git a/web/node_modules/pkg/index.js b/web/node_modules/pkg/index.js\n"
                    "new file mode 100644\n--- /dev/null\n+++ b/web/node_modules/pkg/index.js\n"
                    "@@ -0,0 +1 @@\n+x\n")

        def get_files(self, ref):
            return [{"filename": "web/node_modules/pkg/index.js", "status": "added"}]

        def get_reviews(self, ref):
            # Review text proves nothing: anyone able to review can copy the run marker.
            return [{"id": 7, "commit_id": SHA, "state": "COMMENTED",
                     "body": "Scrutare review\n\n<!-- scrutare-run:" + "0" * 32 + " -->"}]

    module = service()

    async def no_session(*args, **kwargs):
        raise AssertionError("a review of nothing must not start a session")

    monkeypatch.setattr(module, "run_review", no_session)
    raw = RAW + (b"github: {post_mode: review}\n"
                 b"strategy: iterative\nreplies: {enabled: true}\n"
                 b"verdict: {blocking_categories: [correctness, security, regression, "
                 b"consistency], advisory_categories: [style, docs]}\n")
    poster = FakePoster()
    for _ in range(2):
        result = asyncio.run(module.review_pr(
            REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path,
            runtime=NareRuntime(Path(sys.executable)), capture_client=NodeModulesClient(),
            review_client=poster, replies_only=True))
        assert result.verdict == "changes_requested"
    # Posted by the first run; the second finds that run's posting journal.
    assert [posted.event for posted in poster.creates] == ["REQUEST_CHANGES"]
