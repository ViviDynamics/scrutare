"""Exercise full review CLI with controlled runtime and GitHub transport boundaries."""

import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from test_panel import install
from test_post_review import SHA, FakePoster

from scrutare.config import PathSettings
from scrutare.engine import github

VALID_CONFIG = b"# preserved comment\r\nmodels:\r\n  default:\r\n    model: test-model\r\n"
NORMALIZED_CONFIG = {
    "strategy": "panel",
    "rounds": {"max": 3},
    "personas": ["senior-dev", "junior-dev", "security", "devops"],
    "budgets": {"per_persona_tokens": 100000, "review_max_tokens": 500000},
    "models": {
        "default": {"provider": "anthropic", "base_url": None, "model": "test-model"},
        "overrides": {},
    },
    "verdict": {
        "blocking_categories": ["correctness", "security", "regression"],
        "advisory_categories": ["style", "consistency", "docs"],
    },
    "github": {
        "post_mode": "comment",
        "human_reviewers": [],
        # Deliberate: the default exclude list grew (#113), and docs review with code (#169).
        "paths": {"include": [], "exclude": list(PathSettings().exclude),
                  "review_docs_with_code": True},
    },
}


def cli_main(argv: list[str]) -> int:
    assert importlib.util.find_spec("scrutare.interfaces") is not None, "CLI is not implemented"
    return importlib.import_module("scrutare.interfaces.cli").main(argv)


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        assert args[:2] in (["gh", "api"], ["gh", "repo"])
        assert "--method" not in args and "-X" not in args
        if args[1] == "repo":
            output = '{"nameWithOwner":"owner/repo"}'
        elif "--header" in args:
            output = (
                "diff --git a/a.py b/a.py\n"
                "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
            )
        elif "--paginate" in args:
            output = (
                '[[{"filename":"a.py","status":"modified"}]]'
                if args[2].endswith('/files') else '[[{"id":1}]]'
            )
        elif "/git/commits/" in args[2]:
            # The head's root tree, read for .gitattributes, holds none.
            output = json.dumps({"sha": args[2].rsplit("/", 1)[1], "tree": {"sha": "f" * 40}})
        elif "/git/trees/" in args[2]:
            output = json.dumps({"sha": "f" * 40, "truncated": False, "tree": []})
        else:
            output = json.dumps(
                {
                    "number": 12,
                    "state": "open",
                    "merged": False,
                    "head": {"sha": SHA},
                    "base": {"ref": "main", "sha": "base123", "repo": {"full_name": "owner/repo"}},
                    "changed_files": 1,
                }
            )
        return subprocess.CompletedProcess(args, 0, output.encode("utf-8"), b"")

    monkeypatch.setattr(github.subprocess, "run", run)
    return calls


@pytest.fixture(autouse=True)
def engine_and_poster(monkeypatch):
    # Runtime execution and GitHub delivery are the only replaced boundaries.
    from scrutare.poster import posting
    install(monkeypatch, {})
    monkeypatch.setattr(posting, "ReviewClient", lambda **kwargs: FakePoster())


@pytest.fixture(autouse=True)
def present_default_runtime(tmp_path, monkeypatch):
    runtime = tmp_path / "bin" / "nare"
    runtime.parent.mkdir()
    runtime.symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(runtime.parent))


def test_review_snapshots_config_and_reports_persisted_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "settings.yaml"
    config.write_bytes(VALID_CONFIG)
    (tmp_path / "scrutare.yaml").write_bytes(b"invalid: [\n")
    assert (
        cli_main(
            ["review", "--pr", "https://github.com/owner/repo/pull/12", "--config", str(config)]
        )
        == 0
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert captured.err == ""
    assert result["status"] == "posted"
    assert result["head_sha"] == SHA
    assert result["scrutare_version"] == "2026.10.2"
    assert result["verdict"] == "approve"
    assert result["review"]["state"] == "COMMENTED"
    assert result["panel_status"] == "complete"
    assert result["accounting_complete"]
    assert (Path(result["run_dir"]) / "result.json").read_bytes() == captured.out.encode()
    run = Path(result["run_dir"])
    assert run.parent.resolve() == Path(".scrutare/runs").resolve()
    assert (run / "config.yaml").read_bytes() == VALID_CONFIG
    assert json.loads((run / "config.json").read_text()) == NORMALIZED_CONFIG
    assert json.loads((run / "metadata.json").read_text())["pull_request"]["number"] == 12
    assert {p.name for p in run.iterdir()} == {
        "metadata.json",
        "config.yaml",
        "config.json",
        "diff.patch",
        "files.json",
        "reviews.json",
        "comments.json",
        "review_comments.json",
        "effective-files.json",
        "attributes.json",
        "artifact-check.json",
        "review-inputs",
        "sessions", "fanout.json", "panel.json", "findings.json", "verdict.json",
        "posting.json", "review-payload.json", ".posting.lock", "result.json", "artifacts.json",
        "timing.json",
    }

    assert json.loads((run / "effective-files.json").read_text())["files"] == ["a.py"]
    root = run / "review-inputs"
    assert {p.name for p in root.iterdir()} == {"diff.patch", "files.json", "context.json"}
    assert (root / "diff.patch").read_bytes() == (
        b"diff --git a/a.py b/a.py\n"
        b"--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    )


def test_no_post_returns_the_rendered_review_without_a_delivery(tmp_path, monkeypatch, capsys, gh):
    from test_panel import finding

    from scrutare.replay import replay_run

    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    install(monkeypatch, {"security": (finding(file="a.py"),)})
    assert cli_main(["review", "--pr", "12", "--no-post"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    result = json.loads(output.out)
    run = Path(result["run_dir"])
    assert (run / "result.json").read_bytes() == output.out.encode()
    assert result["status"] == "preview" and "review" not in result
    assert result["head_sha"] == result["preview"]["commit_id"] == SHA
    assert result["verdict"] == "changes_requested"
    assert result["preview"]["event"] == "COMMENT"
    comment, = result["preview"]["comments"]
    assert (comment["path"], comment["line"]) == ("a.py", 1)
    assert "Problem" in comment["body"]
    assert not (run / "posting.json").exists() and not (run / "review-payload.json").exists()
    assert (run / "artifacts.json").is_file()
    replay = replay_run(run)
    assert replay.exit_code == 0 and replay.posting.status == "absent"


@pytest.mark.parametrize("delivery", [[], ["--no-post"]])
def test_expected_head_without_retry_rejects_a_new_revision(
        tmp_path, monkeypatch, capsys, gh, delivery):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    _, calls, _, _ = install(monkeypatch, {})
    stale = "0" * 40
    assert stale != SHA
    assert cli_main(["review", "--pr", "12", "--expected-head", stale, *delivery]) == 3
    output = capsys.readouterr()
    assert not output.out and "superseded" in output.err
    assert not calls
    assert not list(Path(".scrutare/runs").rglob("posting.json"))


def test_no_post_rejects_reply_delivery_before_capture(gh, capsys):
    assert cli_main(["review", "--pr", "12", "--replies-only", "--no-post"]) == 2
    assert not gh and "--no-post" in capsys.readouterr().err


@pytest.mark.parametrize("posted", [True, False])
def test_replay_can_compare_comment_modes_offline(tmp_path, monkeypatch, capsys, gh, posted):
    from test_panel import finding

    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    install(monkeypatch, {"security": (
        finding(file="a.py", problem="Incorrect return"),
        finding(file="a.py", problem="Improve naming", category="style"))})
    assert cli_main(["review", "--pr", "12"] + ([] if posted else ["--no-post"])) == 0
    result = json.loads(capsys.readouterr().out)
    run = Path(result["run_dir"])
    gh.clear()
    (tmp_path / "scrutare.yaml").unlink()

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in run.rglob("*") if p.is_file()}

    before = snapshot()
    assert cli_main(["replay", str(run)]) == 0
    audit = json.loads(capsys.readouterr().out)
    for mode in ("all", "blocking", "blocking"):
        assert cli_main(["replay", str(run), "--preview", mode]) == 0
        data = json.loads(capsys.readouterr().out)
        preview = data.pop("preview")
        assert data == audit
        assert preview["commit_id"] == SHA and preview["event"] == "COMMENT"
        assert len(preview["comments"]) == (2 if mode == "all" else 1)
        assert ("Improve naming" in preview["body"]) == (mode == "blocking")
    assert snapshot() == before and gh == []

    (run / "verdict.json").write_bytes(b"{}")
    assert cli_main(["replay", str(run), "--preview", "blocking"]) != 0
    assert '"preview"' not in capsys.readouterr().out


def test_number_uses_repository_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    assert cli_main(["review", "--pr", "12"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (Path(result["run_dir"]) / "config.yaml").read_bytes() == VALID_CONFIG
    assert json.loads((Path(result["run_dir"]) / "config.json").read_text()) == NORMALIZED_CONFIG
    metadata = json.loads((Path(result["run_dir"]) / "metadata.json").read_text())
    assert metadata["repository"] == "owner/repo"
    assert metadata["pr_number"] == 12


def test_an_operator_default_strategy_is_recorded_in_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    """The App passes its default on argv; the CLI adds the record to the run (#171)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    assert cli_main(["review", "--pr", "12", "--operator-default-strategy", "panel"]) == 0
    run = Path(json.loads(capsys.readouterr().out)["run_dir"])
    assert (run / "config.yaml").read_bytes() == (
        b"operator_defaults: {strategy: panel}\n" + VALID_CONFIG)
    assert json.loads((run / "config.json").read_text()) == {
        "operator_defaults": {"strategy": "panel"}, **NORMALIZED_CONFIG}


def test_config_show_refuses_an_operator_default_in_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "scrutare.yaml"
    config.write_bytes(VALID_CONFIG + b"operator_defaults: {strategy: debate}\n")
    assert cli_main(["config", "show", "--config", str(config)]) == 1
    assert "operator_defaults" in capsys.readouterr().err


def test_version_needs_no_github(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["--version"]) == 0
    assert capsys.readouterr().out == "scrutare 2026.10.2\n"


@pytest.mark.parametrize("kind", ["missing", "directory", "unreadable"])
def test_config_failure_precedes_network(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    config = tmp_path / "config.yaml"
    if kind == "directory":
        config.mkdir()
    if kind == "unreadable":
        config.write_text("settings")
        original = Path.open

        def denied(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self == config:
                raise PermissionError("permission denied")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied)
    assert cli_main(["review", "--pr", "12", "--config", str(config)]) != 0
    output = capsys.readouterr()
    assert output.out == ""
    assert "config" in output.err.lower()
    assert "Traceback" not in output.err
    assert gh == []


@pytest.mark.parametrize("failure", ["closed", "merged", "transport", "missing-gh"])
def test_github_failures_have_nonzero_concise_errors(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if failure == "missing-gh":
            raise FileNotFoundError
        if failure == "transport":
            return subprocess.CompletedProcess(args, 1, b"", b"secret-token")
        output = json.dumps(
            {
                "number": 12,
                "state": "closed" if failure == "closed" else "open",
                "merged": failure == "merged",
                "base": {"ref": "main", "sha": "base123", "repo": {"full_name": "owner/repo"}},
                "changed_files": 1,
                "head": {"sha": SHA},
            }
        )
        return subprocess.CompletedProcess(args, 0, output.encode("utf-8"), b"")

    monkeypatch.setattr(github.subprocess, "run", run)
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) != 0
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip()
    assert "Traceback" not in output.err and "secret-token" not in output.err
    assert {
        "closed": "closed",
        "merged": "merged",
        "transport": "failed",
        "missing-gh": "gh",
    }[failure] in output.err.lower()
    assert not (tmp_path / ".scrutare/runs").exists()


def test_persistence_failure_is_actionable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    (tmp_path / ".scrutare").write_text("blocked")
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) != 0
    output = capsys.readouterr()
    assert output.out == ""
    assert "filesystem" in output.err.lower()
    assert "Traceback" not in output.err


@pytest.mark.parametrize("argv", [[], ["review"], ["replay", "run"]])
def test_invalid_arguments_return_nonzero(argv: list[str]) -> None:
    assert cli_main(argv) != 0


def test_missing_default_config_precedes_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli_main(["review", "--pr", "12"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "config" in output.err and "accessible regular file" in output.err
    assert "Traceback" not in output.err
    assert gh == []
    assert not (tmp_path / ".scrutare").exists()


@pytest.mark.parametrize(
    "raw, expected",
    [
        (b"models: [\n", ["config", "YAML"]),
        (VALID_CONFIG + b"stratgey: panel\n", ["stratgey", "allowed", "strategy"]),
        (VALID_CONFIG + b"strategy: invalid\n", ["strategy", "panel", "iterative", "debate"]),
        (b"models:\n  default:\n    provider: invalid\n    model: test-model\n",
         ["models.default.provider", "anthropic", "openai"]),
        (b"strategy: panel\n", ["models.default.model", "nonempty string"]),
        (VALID_CONFIG + b"rounds: {max: true}\n", ["rounds.max", "positive integer"]),
        # Only the App operator supplies this record, never the repository's file (#171).
        (VALID_CONFIG + b"operator_defaults: {strategy: debate}\n",
         ["operator_defaults", "App operator"]),
    ],
)
def test_invalid_config_precedes_network_and_creates_no_run(
    raw: bytes,
    expected: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(raw)
    assert cli_main(["review", "--pr", "12"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    for message in expected:
        assert message in output.err
    assert "Traceback" not in output.err
    assert gh == []
    assert not (tmp_path / ".scrutare").exists()


@pytest.mark.parametrize("mutation", ["replace", "delete"])
def test_config_artifacts_use_bytes_validated_before_github(
    mutation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "scrutare.yaml"
    config.write_bytes(VALID_CONFIG)
    original_run = github.subprocess.run

    def mutate(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if not gh:
            if mutation == "replace":
                config.write_bytes(b"models: [\n")
            else:
                config.unlink()
        return original_run(args, **kwargs)

    monkeypatch.setattr(github.subprocess, "run", mutate)
    assert cli_main(["review", "--pr", "12"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    run = Path(json.loads(output.out)["run_dir"])
    assert (run / "config.yaml").read_bytes() == VALID_CONFIG
    assert json.loads((run / "config.json").read_text()) == NORMALIZED_CONFIG


def test_cli_preparation_failure_has_a_safe_error_and_removes_fresh_run(
    tmp_path, monkeypatch, capsys, gh,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    original = github.subprocess.run

    def invalid_diff(args, **kwargs):
        result = original(args, **kwargs)
        if "--header" in args:
            return subprocess.CompletedProcess(args, 0, b"HOSTILE_DIFF_DIAGNOSTIC", b"")
        return result

    monkeypatch.setattr(github.subprocess, "run", invalid_diff)
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "review inputs" in output.err.lower() or "prepar" in output.err.lower()
    assert "HOSTILE" not in output.err and "Traceback" not in output.err
    assert list((tmp_path / ".scrutare/runs").iterdir()) == []


def test_unavailable_nare_rejected_before_any_github(tmp_path, monkeypatch, capsys, gh):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    assert cli_main(["review", "--pr", "12", "--nare-executable", "/absent/nare"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "executable" in output.err
    assert gh == [] and not (tmp_path / ".scrutare").exists()


def test_explicit_runtime_and_interruption_have_exit_130_after_cleanup(
        tmp_path, monkeypatch, capsys, gh):
    import asyncio

    from scrutare.engine import fanout
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    async def interrupted(*args, **kwargs):
        try:
            raise asyncio.CancelledError
        finally:
            await asyncio.sleep(0)
            (kwargs["artifact_directory"] / "cleanup.json").write_text("{}")
    monkeypatch.setattr(fanout, "run_persona_session", interrupted)
    assert cli_main(["review", "--pr", "12", "--nare-executable", sys.executable]) == 130
    output = capsys.readouterr()
    assert output.out == "" and "interrupt" in output.err.lower()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert str(run.relative_to(tmp_path)) in output.err
    assert (run / "artifacts.json").is_file()


@pytest.mark.parametrize("failure", ["panel", "result", "manifest"])
def test_cli_failure_never_prints_success_and_identifies_run(
        tmp_path, monkeypatch, capsys, gh, failure):
    import scrutare.engine.review as review
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    if failure == "panel":
        install(monkeypatch, {}, initial_available=False)
    else:
        def broken(*args, **kwargs):
            raise OSError("SECRET")
        monkeypatch.setattr(review, "write_owned_bytes" if failure == "result"
                            else "write_artifact_manifest", broken)
    assert cli_main(["review", "--pr", "12"]) == 1
    output = capsys.readouterr()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert output.out == "" and str(run.relative_to(tmp_path)) in output.err
    assert "SECRET" not in output.err
    assert ("confirmed" in output.err.lower()) == (failure != "panel")


def test_no_stdout_until_result_and_manifest_are_installed(tmp_path, monkeypatch, capsys, gh):
    from scrutare.engine import review
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    original = review.write_artifact_manifest
    def manifest(run):
        assert capsys.readouterr().out == ""
        assert json.loads((run / "result.json").read_bytes())["status"] == "posted"
        return original(run)
    monkeypatch.setattr(review, "write_artifact_manifest", manifest)
    assert cli_main(["review", "--pr", "12"]) == 0
    output = capsys.readouterr()
    run = Path(json.loads(output.out)["run_dir"])
    assert (run / "result.json").read_bytes() == output.out.encode()
    assert (run / "artifacts.json").is_file()


@pytest.mark.parametrize("mode", ["review", "comment"])
def test_blocking_verdict_is_successfully_delivered_with_exit_zero(
        tmp_path, monkeypatch, capsys, gh, mode):
    from test_panel import finding
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(
        VALID_CONFIG + f"github: {{post_mode: {mode}}}\n".encode())
    install(monkeypatch, {"security": (finding(file="a.py"),)})
    assert cli_main(["review", "--pr", "12"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "changes_requested"
    assert data["review"]["state"] == ("COMMENTED" if mode == "comment"
                                        else "CHANGES_REQUESTED")


def test_stdout_bytes_match_persisted_utf8_even_with_non_utf8_terminal(
        tmp_path, monkeypatch, gh):
    import io

    from test_panel import finding
    tmp_path = tmp_path / "révision"
    tmp_path.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    install(monkeypatch, {"security": (finding(file="a.py", problem="Sécurité"),)})
    stream = io.BytesIO()
    terminal = io.TextIOWrapper(stream, encoding="ascii", errors="backslashreplace")
    monkeypatch.setattr(sys, "stdout", terminal)
    assert cli_main(["review", "--pr", "12"]) == 0
    terminal.flush()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert stream.getvalue() == (run / "result.json").read_bytes()


@pytest.mark.parametrize("phase", ["posting", "result", "manifest", "confirmation"])
def test_native_sigint_retains_run_and_confirmed_posting(
        tmp_path, monkeypatch, capsys, gh, phase):
    import signal

    from scrutare.engine import review
    from scrutare.poster import posting
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    receipt_returned = phase != "posting"
    if phase == "posting":
        class InterruptedPoster(FakePoster):
            def create_review(self, ref, payload):
                nonlocal receipt_returned
                receipt = super().create_review(ref, payload)
                signal.raise_signal(signal.SIGINT)
                receipt_returned = True
                return receipt
        monkeypatch.setattr(posting, "ReviewClient", lambda **kwargs: InterruptedPoster())
    elif phase == "confirmation":
        original = posting.atomic_write
        def interrupted_confirmation(path, data):
            original(path, data)
            if path.name == "posting.json" and json.loads(data)["status"] == "posted":
                # First signal requests task cancellation, the second interrupts synchronous code.
                signal.raise_signal(signal.SIGINT)
                signal.raise_signal(signal.SIGINT)
        monkeypatch.setattr(posting, "atomic_write", interrupted_confirmation)
    else:
        name = "write_owned_bytes" if phase == "result" else "write_artifact_manifest"
        original = getattr(review, name)
        def interrupted_write(*args, **kwargs):
            original(*args, **kwargs)
            signal.raise_signal(signal.SIGINT)
        monkeypatch.setattr(review, name, interrupted_write)
    assert cli_main(["review", "--pr", "12"]) == 130
    output = capsys.readouterr()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert output.out == ""
    assert str(run.relative_to(tmp_path)) in output.err
    assert ("confirmed" in output.err) == receipt_returned
    assert "interrupt" in output.err
    assert json.loads((run / "posting.json").read_bytes())["status"] == (
        "posted" if receipt_returned else "sending")
    assert (run / "artifacts.json").is_file()


@pytest.mark.parametrize("outcome", ["return", "rejected", "interrupt"])
def test_native_sigint_during_escalation_preserves_first_confirmed_review(
        tmp_path, monkeypatch, capsys, gh, outcome):
    import signal

    from scrutare.engine import panel
    from scrutare.findings import Exhaustion, derive_verdict
    from scrutare.poster import PostingRejected, ReviewerRequestReceipt, escalation
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(
        VALID_CONFIG + b"github: {human_reviewers: [alice]}\n")
    derive = panel.derive_verdict
    # The real panel derives/installs a real exhausted Verdict at this controlled engine seam.
    def exhausted(findings, config, **options):
        result = derive(findings, config, **options)
        return derive_verdict(result.findings, config, exhaustion=Exhaustion("panel", 3, 3),
                              **options)
    monkeypatch.setattr(panel, "derive_verdict", exhausted)
    class InterruptedEscalator(FakePoster):
        def request_reviewers(self, ref, reviewers):
            signal.raise_signal(signal.SIGINT)
            if outcome == "rejected":
                raise PostingRejected("Request rejected.", status=422)
            if outcome == "interrupt":
                signal.raise_signal(signal.SIGINT)
            return ReviewerRequestReceipt(reviewers, "post_response")
    monkeypatch.setattr(escalation, "ReviewClient", lambda **kwargs: InterruptedEscalator())
    assert cli_main(["review", "--pr", "12"]) == 130
    output = capsys.readouterr()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert output.out == "" and str(run.relative_to(tmp_path)) in output.err
    assert "confirmed" in output.err and "interrupt" in output.err
    assert json.loads((run / "posting.json").read_bytes())["status"] == "posted"
    assert (run / "artifacts.json").is_file()


def test_native_sigint_during_failed_run_snapshot_keeps_unconfirmed_context(
        tmp_path, monkeypatch, capsys, gh):
    import signal

    from scrutare.engine import review
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    install(monkeypatch, {}, initial_available=False)
    original = review.write_artifact_manifest
    def interrupted_manifest(run):
        original(run)
        signal.raise_signal(signal.SIGINT)
    monkeypatch.setattr(review, "write_artifact_manifest", interrupted_manifest)
    assert cli_main(["review", "--pr", "12"]) == 130
    output = capsys.readouterr()
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert output.out == "" and str(run.relative_to(tmp_path)) in output.err
    assert "interrupt" in output.err and "confirmed" not in output.err
    assert (run / "artifacts.json").is_file()
    assert not (run / "posting.json").exists()


def test_replies_only_flag_reaches_the_review_service(tmp_path, monkeypatch, capsys, gh):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12",
                     "--replies-only"]) == 1
    captured = capsys.readouterr()
    assert "replies.enabled" in captured.err and captured.out == ""
    assert gh == [] and not (tmp_path / ".scrutare").exists()


def draft_pull_request(monkeypatch: pytest.MonkeyPatch, draft: bool) -> None:
    """Mark the gh fixture's pull request as a draft, or as ready, in its metadata read."""
    inner = github.subprocess.run

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        result = inner(args, **kwargs)
        if args[:2] == ["gh", "api"] and args[2].endswith("/pulls/12") and len(args) == 3:
            document = json.loads(result.stdout) | {"draft": draft}
            return subprocess.CompletedProcess(args, 0, json.dumps(document).encode(), b"")
        return result

    monkeypatch.setattr(github.subprocess, "run", run)


def test_review_holds_a_draft_when_review_drafts_is_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    """A draft gets no review: exit 5, a held document, no run and no session (#111)."""
    monkeypatch.chdir(tmp_path)
    draft_pull_request(monkeypatch, True)
    config = tmp_path / "scrutare.yaml"
    config.write_bytes(VALID_CONFIG + b"github:\n  review_drafts: false\n")
    started: list[object] = []
    from scrutare.engine import fanout
    monkeypatch.setattr(fanout, "run_persona_session", lambda *a, **k: started.append(a))
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) == 5
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "schema_version": 1, "scrutare_version": "2026.10.2", "status": "held",
        "reason": "draft", "head_sha": SHA}
    assert "draft" in captured.err
    assert not (tmp_path / ".scrutare").exists()
    assert started == []
    # One read of the pull request, nothing else: no diff, files or discussion.
    assert gh == [["gh", "api", "repos/owner/repo/pulls/12"]]


def test_review_of_a_ready_pull_request_with_review_drafts_false_runs_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    draft_pull_request(monkeypatch, False)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG + b"github:\n  review_drafts: false\n")
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "posted"


def test_without_review_drafts_a_draft_is_reviewed_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    draft_pull_request(monkeypatch, True)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    assert cli_main(["review", "--pr", "https://github.com/owner/repo/pull/12"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "posted"


def test_draft_check_resolves_a_numbered_pull_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    gh: list[list[str]],
) -> None:
    monkeypatch.chdir(tmp_path)
    draft_pull_request(monkeypatch, False)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG + b"github:\n  review_drafts: false\n")
    assert cli_main(["review", "--pr", "12"]) == 0
    assert [call for call in gh if call[:2] == ["gh", "repo"]] == [
        ["gh", "repo", "view", "--json", "nameWithOwner"]]


def test_a_review_stopped_for_a_newer_push_exits_superseded_and_keeps_its_run(
        tmp_path, monkeypatch, capsys, gh):
    """The App stops a superseded review by writing its stop file and interrupting the CLI,
    which then exits 3 (superseded) with its run retained like an interrupted one (#112)."""
    import asyncio

    from scrutare.engine import fanout
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    stop = tmp_path / "stop"
    stop.write_text('{"superseded_by": "newer"}')
    monkeypatch.setenv("SCRUTARE_STOP_FILE", str(stop))

    async def stopped(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(fanout, "run_persona_session", stopped)
    assert cli_main(["review", "--pr", "12", "--nare-executable", sys.executable]) == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert "newer push" in output.err
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert str(run.relative_to(tmp_path)) in output.err
    assert (run / "artifacts.json").is_file()
    assert not (run / "posting.json").exists()


def test_a_stop_that_lands_while_posting_stays_an_interruption(
        tmp_path, monkeypatch, capsys, gh):
    """Once posting began, an uncertain POST is reported as an interruption, never as a
    superseded review, so the caller reads the journal before anything else (#112)."""
    from scrutare.poster import posting
    monkeypatch.chdir(tmp_path)
    (tmp_path / "scrutare.yaml").write_bytes(VALID_CONFIG)
    stop = tmp_path / "stop"
    stop.write_text("{}")
    monkeypatch.setenv("SCRUTARE_STOP_FILE", str(stop))

    class InterruptedPoster(FakePoster):
        def create_review(self, ref, payload):
            # Interrupted inside the POST, before any answer. Raised directly: from Python
            # 3.11 a SIGINT here would only cancel the task once the POST had returned.
            raise KeyboardInterrupt
    monkeypatch.setattr(posting, "ReviewClient", lambda **kwargs: InterruptedPoster())
    assert cli_main(["review", "--pr", "12"]) == 130
    run = next((tmp_path / ".scrutare/runs").iterdir())
    assert json.loads((run / "posting.json").read_bytes())["status"] == "sending"
    assert "superseded" not in capsys.readouterr().err


def test_replay_handles_a_stopped_review_as_it_handles_an_interrupted_one(
        tmp_path, monkeypatch, capsys, gh):
    """A stopped run holds the same evidence as an interrupted one, and replay answers both
    the same way (#112)."""
    import asyncio

    from scrutare.engine import fanout
    from scrutare.replay import ReplayError, replay_run

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(fanout, "run_persona_session", cancelled)
    outcomes = []
    for name, stop in (("stopped", True), ("interrupted", False)):
        root = tmp_path / name
        root.mkdir()
        monkeypatch.chdir(root)
        (root / "scrutare.yaml").write_bytes(VALID_CONFIG)
        if stop:
            (root / "stop").write_text("{}")
            monkeypatch.setenv("SCRUTARE_STOP_FILE", str(root / "stop"))
        else:
            monkeypatch.delenv("SCRUTARE_STOP_FILE")
        assert cli_main(["review", "--pr", "12", "--nare-executable", sys.executable]) == (
            3 if stop else 130)
        run = next((root / ".scrutare/runs").iterdir())
        try:
            outcomes.append(("result", replay_run(run).to_dict()))
        except ReplayError as error:
            outcomes.append(("error", str(error)))
        outcomes[-1] = (*outcomes[-1], sorted(p.name for p in run.iterdir()))
    capsys.readouterr()
    assert outcomes[0] == outcomes[1]
