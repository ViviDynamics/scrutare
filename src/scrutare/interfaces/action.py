"""Standalone standard-library host boundary for the reusable GitHub Action."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import cast

IMAGE_REPOSITORY = "ghcr.io/vividynamics/scrutare"
LOCAL_VERSION = "2026.10.2"
CALVER = re.compile(r"[0-9]{4}\.(?:[1-9]|1[0-2])\.(?:0|[1-9][0-9]*)")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SHA = re.compile(r"[0-9a-f]{40}")
# The CLI exit for a draft the configuration holds (github.review_drafts: false).
HELD = 5


class ActionError(ValueError):
    """A host input or successful CLI record cannot be safely consumed."""


class ReleaseRefError(ActionError):
    """The selected Action reference cannot identify an immutable release."""


class MissingConfigError(ActionError):
    """The configuration file is absent from the pull request's base commit."""

    def __init__(self, config: Path, base_sha: str) -> None:
        super().__init__(
            f"{config} is not on the base branch at {base_sha}; configuration is read "
            "from the base commit, so it applies once it is merged"
        )


def scalar(value: object, name: str) -> str:
    # Messages name the field, never its value: a value can carry anything.
    if (
        not isinstance(value, str)
        or not value
        or any(unicodedata.category(char) == "Cc" for char in value)
    ):
        raise ActionError(f"invalid {name}")
    return value


def release_version(value: object) -> str:
    """Accept only immutable, unprefixed YYYY.M.PATCH release identities."""
    if not isinstance(value, str) or CALVER.fullmatch(value) is None:
        raise ReleaseRefError("Action ref must be an unprefixed YYYY.M.PATCH release tag")
    return value


def repository(value: object, name: str) -> str:
    text = scalar(value, name)
    if REPOSITORY.fullmatch(text) is None or any(part in {".", ".."} for part in text.split("/")):
        raise ActionError(f"invalid {name}")
    return text


def relative_path(value: object, name: str) -> Path:
    text = scalar(value, name)
    if (
        text.startswith("/")
        or "\\" in text
        or any(part in {"", ".", ".."} for part in text.split("/"))
    ):
        raise ActionError(f"invalid {name}: a relative path without traversal is required")
    return Path(text)


def absolute_path(value: object, name: str) -> Path:
    text = scalar(value, name)
    path = Path(text)
    if not path.is_absolute() or ":" in text or "\\" in text or ".." in path.parts:
        raise ActionError(f"invalid {name}: an absolute runner path is required")
    return path


def checked_path(path: Path, *, regular: bool = False) -> Path:
    for component in [*reversed(path.parents), path]:
        mode = component.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ActionError(f"symlink paths are refused: {component}")
    if regular and not stat.S_ISREG(path.lstat().st_mode):
        raise ActionError(f"a regular file is required: {path}")
    return path


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ActionError("duplicate JSON field")
        result[key] = value
    return result


def nonfinite(_value: str) -> object:
    raise ActionError("nonfinite JSON number")


def document(raw: bytes, name: str) -> dict[str, object]:
    try:
        value: object = json.loads(raw, object_pairs_hook=unique_object, parse_constant=nonfinite)
    except ActionError as error:
        raise ActionError(f"{name}: {error}") from None
    except (json.JSONDecodeError, UnicodeError) as error:
        raise ActionError(f"{name} is not valid JSON: {error}") from None
    if not isinstance(value, dict):
        raise ActionError(f"{name} must be a JSON object")
    return cast("dict[str, object]", value)


def mapping(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ActionError(f"invalid {name}")
    return cast("dict[str, object]", value)


def positive_number(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ActionError(f"a positive {name} is required")
    return value


def emit(values: dict[str, str]) -> None:
    # Validate the entire record before writing any output lines.
    text = "".join(f"{key}={scalar(value, f'output {key}')}\n" for key, value in values.items())
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(text)


def prepare() -> int:
    event_name = os.environ["GITHUB_EVENT_NAME"]
    if event_name not in {"pull_request", "pull_request_target"}:
        raise ActionError(
            "unsupported GITHUB_EVENT_NAME: only pull_request and pull_request_target are reviewed"
        )
    event = document(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes(), "GITHUB_EVENT_PATH")
    if scalar(event.get("action"), "event action") not in {
        "opened",
        "reopened",
        "synchronize",
        "ready_for_review",
    }:
        raise ActionError("unsupported PR action")
    pr = mapping(event.get("pull_request"), "event pull_request")
    number = positive_number(pr.get("number"), "event pull_request.number")
    if positive_number(event.get("number"), "event number") != number:
        raise ActionError("inconsistent PR number")
    repo = repository(os.environ["GITHUB_REPOSITORY"], "GITHUB_REPOSITORY")
    base = mapping(pr.get("base"), "event pull_request.base")
    base_repo = mapping(base.get("repo"), "event pull_request.base.repo")
    if repository(base_repo.get("full_name"), "base repository") != repo:
        raise ActionError("base repository does not match GITHUB_REPOSITORY")
    base_sha = scalar(base.get("sha"), "base SHA")
    if SHA.fullmatch(base_sha) is None:
        raise ActionError("invalid base SHA")
    head = mapping(pr.get("head"), "event pull_request.head")
    head_repo = repository(
        mapping(head.get("repo"), "event pull_request.head.repo").get("full_name"),
        "head repository",
    )
    if event_name == "pull_request" and head_repo != repo:
        raise ActionError("fork pull_request requires pull_request_target")
    config = relative_path(os.environ["SCRUTARE_ACTION_CONFIG"], "config input")
    # Composite execution always supplies github.action_ref explicitly. The absent
    # setting supports direct local candidate proofs, never a branch-ref fallback.
    version = release_version(os.environ.get("SCRUTARE_ACTION_REF", LOCAL_VERSION))
    if os.environ.get("SCRUTARE_ACTION_IMAGE", f"{IMAGE_REPOSITORY}:{version}") != (
        f"{IMAGE_REPOSITORY}:{version}"
    ):
        raise ActionError("runtime image must match the selected release")
    run_id = scalar(os.environ["GITHUB_RUN_ID"], "GITHUB_RUN_ID")
    attempt = scalar(os.environ["GITHUB_RUN_ATTEMPT"], "GITHUB_RUN_ATTEMPT")
    if any(re.fullmatch(r"[1-9][0-9]*", value) is None for value in (run_id, attempt)):
        raise ActionError("invalid runner identity: GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT")
    workspace = checked_path(absolute_path(os.environ["GITHUB_WORKSPACE"], "GITHUB_WORKSPACE"))
    temporary = checked_path(absolute_path(os.environ["RUNNER_TEMP"], "RUNNER_TEMP"))
    root = Path(tempfile.mkdtemp(prefix="scrutare-action-", dir=temporary))
    checkout = Path(tempfile.mkdtemp(prefix="scrutare-action-checkout-", dir=workspace))
    evidence = root / "evidence"
    evidence.mkdir(mode=0o700)
    state_file = root / "state.json"
    checkout_relative = str(checkout.relative_to(workspace))
    state = {
        "repository": repo,
        "version": version,
        "pr": number,
        "base_sha": base_sha,
        "config": str(config),
        "workspace": str(workspace),
        "checkout": checkout_relative,
    }
    with state_file.open("xb") as stream:
        os.chmod(state_file, 0o600)
        stream.write(json.dumps(state).encode("utf-8"))
    invocation_id = root.name.removeprefix("scrutare-action-")
    emit(
        {
            "state-file": str(state_file),
            "checkout-path": checkout_relative,
            "repository": repo,
            "base-sha": base_sha,
            "evidence-root": str(evidence),
            "artifact-name": f"scrutare-{run_id}-{attempt}-{invocation_id}",
        }
    )
    return 0


def stop_owned_process(process: subprocess.Popen[bytes] | None, name: str) -> None:
    """Stop this invocation's container, then reap its launcher."""
    try:
        subprocess.run(
            ["docker", "stop", "--time", "10", name],
            check=False,
            timeout=15,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def validate_success(
    result: dict[str, object], verdict: str, head: str, repo: str, pr: int
) -> None:
    """Validate the producer's success envelope without recomputing its verdict."""
    # A review missing a persona may lack that session's usage; it says so on its own record,
    # which names at least one persona and belongs only to a partial, non-approving review.
    coverage_record = result.get("incomplete_coverage")
    named = (coverage_record.get("personas") if isinstance(coverage_record, dict) else None)
    entries_valid = isinstance(named, list) and bool(named) and all(
        isinstance(entry, dict) and set(entry) == {"persona", "status", "reason"}
        and all(isinstance(value, str) and value.strip() for value in entry.values())
        for entry in named) and len({entry["persona"] for entry in named}) == len(named)
    incomplete = (entries_valid and verdict != "approve"
                  and result.get("panel_status") == "partial")
    if coverage_record is not None and not incomplete:
        raise ActionError("invalid incomplete coverage record")
    if result.get("accounting_complete") is not True and not incomplete:
        raise ActionError("successful accounting must be complete")
    if scalar(result.get("panel_status"), "result panel_status") not in {"complete", "partial"}:
        raise ActionError("invalid successful panel status")
    rules = {
        "approve": "no_blocking_findings",
        "changes_requested": "any_blocking_finding",
        "escalated": "rounds_exhausted_without_convergence",
    }
    rule = scalar(result.get("rule"), "result rule")
    # An opt-in phase overrun fallback escalates under its own rule and names its record.
    fallback = (verdict == "escalated" and rule == "phase_overrun_fallback"
                and isinstance(result.get("degraded"), dict))
    # Independent assessment can also escalate unresolved potentially blocking claims.
    unresolved = verdict == "escalated" and rule == "unresolved_semantic_assessment"
    coverage = verdict == "escalated" and rule == "incomplete_coverage" and incomplete
    if rule != rules[verdict] and not fallback and not unresolved and not coverage:
        raise ActionError("invalid recorded verdict rule")
    usage = mapping(result.get("usage"), "result usage")
    counters: list[int] = []
    for field in ("input", "output", "cache_read", "cache_write", "total"):
        value = usage.get(field)
        if type(value) is not int or value < 0:
            raise ActionError("invalid successful token counter")
        counters.append(value)
    if sum(counters[:4]) != counters[4]:
        raise ActionError("inconsistent successful token total")
    receipt = mapping(result.get("review"), "result review receipt")
    review_id = positive_number(receipt.get("review_id"), "result review_id")
    expected_url = (
        rf"https://github\.com/(?i:{re.escape(repo)})/pull/{pr}"
        f"#pullrequestreview-{review_id}"
    )
    html_url = scalar(receipt.get("html_url"), "result review html_url")
    if (
        re.fullmatch(expected_url, html_url) is None
        or receipt.get("commit_id") != head
    ):
        raise ActionError("review receipt does not bind this PR and captured head")
    state = scalar(receipt.get("state"), "result review state")
    if not isinstance(receipt.get("body"), str) or state not in {
        "APPROVED",
        "CHANGES_REQUESTED",
        "COMMENTED",
    }:
        raise ActionError("invalid review receipt content")
    login = scalar(receipt.get("login"), "result review login")
    if (
        len(login.removesuffix("[bot]")) > 39
        or re.fullmatch(
            r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:\[bot\])?",
            login,
        )
        is None
    ):
        raise ActionError("invalid review receipt identity")


def review() -> int:
    state_file = checked_path(
        absolute_path(os.environ["SCRUTARE_ACTION_STATE_FILE"], "SCRUTARE_ACTION_STATE_FILE"),
        regular=True,
    )
    root = state_file.parent
    temporary = checked_path(absolute_path(os.environ["RUNNER_TEMP"], "RUNNER_TEMP"))
    if (
        state_file.name != "state.json"
        or root.parent != temporary
        or not root.name.startswith("scrutare-action-")
    ):
        raise ActionError("state must belong to this Action")
    state = document(state_file.read_bytes(), "Action state file")
    version = release_version(state.get("version"))
    workspace = checked_path(absolute_path(state.get("workspace"), "state workspace"))
    if workspace != absolute_path(os.environ["GITHUB_WORKSPACE"], "GITHUB_WORKSPACE"):
        raise ActionError("state belongs to another workspace")
    checkout_relative = relative_path(state.get("checkout"), "state checkout")
    if len(checkout_relative.parts) != 1 or not checkout_relative.name.startswith(
        "scrutare-action-checkout-"
    ):
        raise ActionError("checkout must belong to this Action")
    checkout = checked_path(workspace / checkout_relative)
    repo = repository(state.get("repository"), "state repository")
    if repo != repository(os.environ["GITHUB_REPOSITORY"], "GITHUB_REPOSITORY"):
        raise ActionError("state belongs to another repository")
    number = positive_number(state.get("pr"), "state PR number")
    config_relative = relative_path(state.get("config"), "config input")
    base_sha = scalar(state.get("base_sha"), "state base SHA")
    if SHA.fullmatch(base_sha) is None:
        raise ActionError("invalid state base SHA")
    evidence = checked_path(root / "evidence")
    stdout_path = evidence / "cli-stdout.bin"
    stderr_path = evidence / "cli-stderr.bin"
    with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
        os.chmod(stdout_path, 0o600)
        os.chmod(stderr_path, 0o600)
        if not os.path.lexists(checkout / config_relative):
            # Config is read from the base commit, so a PR that adds it cannot use it yet.
            raise MissingConfigError(config_relative, base_sha)
        source = checked_path(checkout / config_relative, regular=True)
        # Copy bytes to a separate mount so Docker never sees the caller checkout.
        config = root / "config.yaml"
        with config.open("xb") as target:
            os.chmod(config, 0o400)
            target.write(source.read_bytes())
        work = evidence / "work"
        work.mkdir(mode=0o700)
        name = root.name
        command = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "HOME=/tmp",
            "--env",
            "GH_TOKEN",
            "--env",
            "OPENAI_API_KEY",
            "--env",
            "ANTHROPIC_API_KEY",
            "--volume",
            f"{work}:{work}:rw",
            "--volume",
            f"{config}:/scrutare-config.yaml:ro",
            "--workdir",
            str(work),
            f"{IMAGE_REPOSITORY}:{version}",
            "review",
            "--pr",
            f"https://github.com/{repo}/pull/{number}",
            "--config",
            "/scrutare-config.yaml",
        ]
        process: subprocess.Popen[bytes] | None = None
        cancelled = False

        def defer_interrupt(_number: int, _frame: object) -> None:
            nonlocal cancelled
            cancelled = True

        handlers = {}
        try:
            # A recording handler defers parent cancellation without inheriting a
            # blocked signal mask in the container launcher. Own the handle first.
            for number_signal in (signal.SIGINT, signal.SIGTERM):
                handlers[number_signal] = signal.signal(number_signal, defer_interrupt)
            process = subprocess.Popen(command, cwd=work, stdout=stdout, stderr=stderr)
            for number_signal, handler in handlers.items():
                signal.signal(number_signal, handler)
            if cancelled:
                raise KeyboardInterrupt
            code = process.wait()
        except KeyboardInterrupt:
            # The name is known before acquisition, even if acquisition raises.
            stop_owned_process(process, name)
            return 130
        finally:
            for number_signal, handler in handlers.items():
                signal.signal(number_signal, handler)
    if code == HELD:
        # The configuration holds this draft (github.review_drafts: false). Nothing was
        # reviewed or posted, which is a successful execution with no verdict.
        held = document(stdout_path.read_bytes(), "CLI held result")
        head = scalar(held.get("head_sha"), "held head SHA")
        if (
            type(held.get("schema_version")) is not int
            or held["schema_version"] != 1
            or held.get("scrutare_version") != version
            or held.get("status") != "held"
            or held.get("reason") != "draft"
            or SHA.fullmatch(head) is None
        ):
            raise ActionError("invalid held result contract")
        emit({"held": "draft", "head-sha": head})
        return 0
    if code != 0:
        return code if code > 0 else 128 - code
    raw = stdout_path.read_bytes()
    result = document(raw, "CLI result")
    if (
        type(result.get("schema_version")) is not int
        or result["schema_version"] != 1
        or result.get("scrutare_version") != version
        or result.get("status") != "posted"
    ):
        raise ActionError("invalid successful result contract")
    verdict = scalar(result.get("verdict"), "result verdict")
    head = scalar(result.get("head_sha"), "result head SHA")
    if verdict not in {"approve", "changes_requested", "escalated"} or SHA.fullmatch(head) is None:
        raise ActionError("invalid successful result scalars")
    validate_success(result, verdict, head, repo, number)
    run_text = scalar(result.get("run_dir"), "result run_dir")
    run_path = Path(run_text)
    if run_path.is_absolute():
        run = absolute_path(run_text, "result run_dir")
    else:
        run = work / relative_path(run_text, "result run_dir")
    runs = work / ".scrutare" / "runs"
    if not run.is_relative_to(runs) or run == runs:
        raise ActionError("run path is outside this invocation")
    checked_path(run)
    saved = checked_path(run / "result.json", regular=True)
    if saved.read_bytes() != raw:
        raise ActionError("CLI output does not match persisted result bytes")
    emit({"verdict": verdict, "head-sha": head, "run-dir": str(run)})
    return 0


def interrupt(_number: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "review"))
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            return prepare()
        return review()
    except KeyboardInterrupt:
        return 130
    except ActionError as error:
        # Every ActionError names the input or file that failed and never echoes a value.
        print(f"scrutare action: {error}", file=sys.stderr)
        return 1
    except KeyError as error:
        # Only os.environ lookups raise KeyError here; the key is a variable name.
        print(f"scrutare action: required environment variable {error} is not set", file=sys.stderr)
        return 1
    except OSError as error:
        # The adapter reads only runner paths it owns or was given; no credential is a path.
        detail = error.strerror or type(error).__name__
        where = f": {error.filename}" if error.filename else ""
        print(f"scrutare action: {detail}{where}", file=sys.stderr)
        return 1
    except (json.JSONDecodeError, UnicodeError):
        print("scrutare action: invalid input or unavailable owned evidence", file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
