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
    # A persona that stopped early but answered says so with kept_findings, and a review
    # where none finished says so with none_finished; each is present only when true.
    coverage_record = result.get("incomplete_coverage")
    named = (coverage_record.get("personas") if isinstance(coverage_record, dict) else None)
    entries_valid = isinstance(coverage_record, dict) and isinstance(named, list) and bool(
        named) and all(
        isinstance(entry, dict)
        and set(entry) - {"kept_findings", "files"} == {"persona", "status", "reason"}
        and ("files" not in entry or (
            isinstance(entry["files"], list) and entry["files"]
            and all(isinstance(path, str) and path for path in entry["files"])
            and len(set(entry["files"])) == len(entry["files"])))
        and entry.get("kept_findings", True) is True
        and all(isinstance(entry[key], str) and entry[key].strip()
                for key in ("persona", "status", "reason"))
        for entry in named) and len({entry["persona"] for entry in named}) == len(named) and (
        set(coverage_record) - {"none_finished"} == {"personas"}
        and coverage_record.get("none_finished", True) is True)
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
    insufficient = verdict == "escalated" and rule == "insufficient_evidence"
    if rule != rules[verdict] and not (fallback or unresolved or coverage or insufficient):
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


# A failed CLI run is otherwise visible only inside the evidence artifact, and a caller
# that sets continue-on-error sees a green job. These limits bound what the log repeats.
TAIL_BYTES = 64 * 1024
TAIL_LINES = 20
LINE_CHARS = 500
EVIDENCE_BYTES = 4 * 1024 * 1024
# Environment variables whose values never reach the log, plus any name that looks secret.
SECRET_NAMES = frozenset({"GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"})
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|PRIVATE|(?:^|_)KEY(?:$|_)|APIKEY")
# The shortest value that is redacted. Every value is replaced wherever it occurs, so a
# short or common one (a placeholder key such as "EMPTY", a MAX_TOKENS count) would turn
# ordinary words and digits in the diagnostic into "***". The tradeoff is deliberate: a
# credential shorter than its floor is not redacted, so each floor sits below any
# credible credential of its kind. Passwords and other secrets can be short, so their
# names keep the lowest floor. Provider API keys run to dozens of characters and GitHub
# tokens to 40 or more, while "EMPTY" is the usual placeholder key for a self-hosted
# endpoint. A name that reads as a count or limit, or an all-digit value under a
# token or key name, needs token length, since those are numbers and not credentials.
PASSWORD_FLOOR = 4
KEY_FLOOR = 6
COUNT_FLOOR = 8
# Each line of a multiline credential (a PEM key, a JSON document) is redacted down to
# this length, since its short final line is as secret as the rest; a line of
# punctuation alone, such as a JSON brace, never is.
LINE_FLOOR = 2
PASSWORD_NAME = re.compile(r"SECRET|PASSW|CREDENTIAL|PRIVATE")
COUNT_NAME = re.compile(
    r"TOKENS(?:$|_)|(?:^|_)(?:MAX|MIN|LIMIT|COUNT|BUDGET|SIZE|LEN|LENGTH|TTL|TIMEOUT)(?:$|_)"
)
# Docker writes image pull progress to stderr before the CLI starts.
PULL_NOISE = re.compile(
    r"Unable to find image .* locally"
    r"|\S+: Pulling from .*"
    r"|[0-9a-f]{12}: (?:Pulling fs layer|Waiting|Downloading|Verifying Checksum"
    r"|Download complete|Extracting|Pull complete|Already exists|Retrying).*"
    r"|Digest: sha256:[0-9a-f]+"
    r"|Status: (?:Downloaded newer image|Image is up to date) for .*"
)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# "HTTP 502", "HTTP/1.1 502" or "HTTP status 502", before the status digits.
# An explicit status form before the status digits: "HTTP 502", "HTTP/1.1 502",
# "HTTP Error 503:" (urllib), "status code 502", "Error code: 401" (OpenAI SDK),
# "API Error: 529", or httpx's "Server error '502 Bad Gateway'". A bare number is not one.
HTTP_STATUS = (
    r"(?i:\bHTTP(?:/[0-9.]+)?(?: error| status(?: code)?)?:? "
    r"|\bstatus(?: code)?:? |\berror code:? |\bAPI error:? |\b(?:server|client) error ')"
)
# The line Docker prints when it cannot start the container at all.
DOCKER_ERROR = re.compile(r"docker: Error\b")
# After its frames, a Python traceback names the exception, as "module.Name: message".
TRACEBACK = "Traceback (most recent call last):"
FRAME = 'File "'
EXCEPTION_LINE = re.compile(
    r"(?:[A-Za-z_]\w*\.)*"
    r"(?:[A-Z]\w*(?:Error|Exception|Exit|Interrupt|Warning|Failure)"
    r"|StopIteration|StopAsyncIteration)"
    r"(?:: .*|:)?"
)
PROVIDER_KINDS = {
    "connection": "provider connection error",
    "auth": "provider refused the credentials",
    "server": "provider server error",
}


def credible(value: str, floor: int) -> bool:
    """Whether a value is long enough, and more than punctuation, to be a credential."""
    return len(value) >= floor and any(char.isalnum() for char in value)


def secret_values() -> list[str]:
    """Every credential value of a credible length, and each form normalization can leave.

    A value is matched whole in the raw text, then as its lines, stripped and without
    control characters, so splitting or cleaning a line cannot hide any part of it. A
    line is matched only if it is itself long enough, so a JSON credential's braces and
    short lines are not.
    """
    values: set[str] = set()
    for name, value in os.environ.items():
        upper = name.upper()
        if name not in SECRET_NAMES and not SECRET_NAME.search(upper):
            continue
        floor = secret_floor(name, value)
        # Length is judged on the cleaned form, so indentation or a trailing newline
        # cannot lift a short value over the floor.
        if not credible(clean(value), floor):
            continue
        values.add(value)
        parts = re.split(r"[\r\n]+", value)
        # A multiline credential's lines are redacted down to LINE_FLOOR, so stderr that
        # prints it indented or line by line leaks none of them, however short.
        line_floor = LINE_FLOOR if sum(bool(clean(part)) for part in parts) > 1 else floor
        for part in parts:
            cleaned = clean(part)
            if credible(cleaned, line_floor):
                values.update((part, part.strip(), cleaned))
    return sorted(values, key=len, reverse=True)


def secret_floor(name: str, value: str) -> int:
    """The shortest value of this secret-looking variable that is redacted."""
    upper = name.upper()
    if COUNT_NAME.search(upper):
        return COUNT_FLOOR
    if name in SECRET_NAMES:
        return KEY_FLOOR
    if PASSWORD_NAME.search(upper):
        return PASSWORD_FLOOR
    return COUNT_FLOOR if clean(value).isdigit() else KEY_FLOOR


def clean(text: str) -> str:
    """Text without control characters or surrounding whitespace, as the log shows it."""
    return "".join(char for char in text if unicodedata.category(char) != "Cc").strip()


def redact(text: str, secrets: Sequence[str]) -> str:
    """Replace every occurrence of every secret, marking spans on the original text.

    Overlapping or adjacent occurrences, of one value or of several, merge into one
    span, so no part of any of them survives as it could with sequential replacement.
    """
    spans: list[tuple[int, int]] = []
    for value in secrets:
        if not value:
            continue
        start = text.find(value)
        while start != -1:
            spans.append((start, start + len(value)))
            start = text.find(value, start + 1)
    if not spans:
        return text
    spans.sort()
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts: list[str] = []
    position = 0
    for start, end in merged:
        parts += [text[position:start], "***"]
        position = end
    parts.append(text[position:])
    return "".join(parts)


def owned_bytes(path: Path, limit: int, *, tail: bool = False) -> tuple[bytes, bool] | None:
    """Read a regular file this user owns without following a symlink, or None.

    Returns the bytes and whether they are only the file's tail.
    """
    try:
        checked_path(path, regular=True)
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except (ActionError, OSError):
        return None
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_uid != os.getuid():
            return None
        if status.st_size <= limit:
            return stream.read(limit), False
        if not tail:
            return None
        stream.seek(status.st_size - limit)
        return stream.read(limit), True


def owned_directory(path: Path) -> bool:
    try:
        checked_path(path)
        status = path.lstat()
    except (ActionError, OSError):
        return False
    return stat.S_ISDIR(status.st_mode) and status.st_uid == os.getuid()


def stderr_tail(path: Path, secrets: Sequence[str]) -> tuple[list[str], bool]:
    """The CLI's final stderr lines, redacted and without Docker pull progress.

    Also returns whether stderr held more than the 64 KiB tail read.
    """
    read = owned_bytes(path, TAIL_BYTES, tail=True)
    if read is None:
        return [], False
    raw, cut = read
    # Redact whole values first, before splitting or cleaning can break one apart.
    decoded = redact(raw.decode("utf-8", errors="replace"), secrets)
    lines = decoded.replace("\r", "\n").split("\n")
    if cut:
        lines = lines[1:]  # The first line may begin mid-line, even mid-secret.
    kept: list[str] = []
    for line in lines:
        text = ANSI.sub("", line)
        text = "".join(char for char in text if unicodedata.category(char) != "Cc").strip()
        if not text or PULL_NOISE.fullmatch(text):
            continue
        # Again after cleaning, and before shortening, so no cut leaves part of a secret.
        text = redact(text, secrets)
        if len(text) > LINE_CHARS:
            text = text[:LINE_CHARS] + "..."
        kept.append(text)
    return kept[-TAIL_LINES:], cut


def provider_kind(record: dict[str, object]) -> str | None:
    """The kind of a nare result record's failed request: connection, auth or server."""
    failure = record.get("failure")
    if isinstance(failure, dict):
        status, reason = failure.get("status"), failure.get("reason")
        if type(status) is int and status in (401, 403):
            return "auth"
        if (type(status) is int and 500 <= status <= 599) or reason == "overloaded":
            return "server"
        if reason == "connection" and status is None:
            return "connection"
        return None
    # A runtime without nare's failure record names the failure only in its error text,
    # which is classified here and never repeated.
    error = record.get("error")
    if not isinstance(error, str):
        return None
    if re.search(r"ConnectError|ConnectTimeout|connection attempts failed", error):
        return "connection"
    # A bare number is too often a count or a limit ("HTTP 429: limit 500 requests"), so
    # a status is read only in an HTTP status form.
    if re.search(r"AuthenticationError|PermissionDenied|Unauthorized", error) or re.search(
        HTTP_STATUS + r"40[13]\b", error
    ):
        return "auth"
    if re.search(r"InternalServerError|ServiceUnavailable|BadGateway", error) or re.search(
        HTTP_STATUS + r"5[0-9]{2}\b", error
    ):
        return "server"
    return None


def session_kind(run: Path, outcome: dict[str, object]) -> str | None:
    """Classify a persona session's terminal nare record, read only inside this run."""
    directory = outcome.get("artifact_directory")
    if not isinstance(directory, str) or not directory:
        return None
    path = Path(directory)
    if not path.is_absolute():
        path = run / path
    sessions = run / "sessions"
    if ".." in path.parts or not path.is_relative_to(sessions) or path == sessions:
        return None
    if not owned_directory(sessions) or not owned_directory(path):
        return None
    read = owned_bytes(path / "stdout.jsonl", TAIL_BYTES, tail=True)
    if read is None:
        return None
    lines = [line for line in read[0].split(b"\n") if line.strip()]
    if not lines:
        return None
    try:
        record = document(lines[-1], "session result")
    except (ActionError, RecursionError):
        return None
    return provider_kind(record) if record.get("type") == "result" else None


def run_outcomes(run: Path) -> list[dict[str, object]] | None:
    """The initial persona outcomes a saved run's panel, or its fan-out, recorded."""
    for name, keys in (("panel.json", ("initial", "result")), ("fanout.json", ("result",))):
        read = owned_bytes(run / name, EVIDENCE_BYTES)
        if read is None:
            continue
        try:
            value: object = document(read[0], name)
            for key in keys:
                value = mapping(value, name).get(key)
            outcomes = mapping(value, name).get("outcomes")
        except (ActionError, RecursionError):
            continue
        if isinstance(outcomes, list) and outcomes and all(
            isinstance(outcome, dict) for outcome in outcomes
        ):
            return cast("list[dict[str, object]]", outcomes)
    return None


def provider_diagnosis(work: Path) -> str | None:
    """Name a shared provider failure when every persona of the latest saved run hit one."""
    runs = work / ".scrutare" / "runs"
    if not all(owned_directory(path) for path in (work, work / ".scrutare", runs)):
        return None
    dated: list[tuple[int, str, Path]] = []
    for name in os.listdir(runs):
        run = runs / name
        if os.path.lexists(run / "posting.json"):
            return None  # A posting attempt exists, so its delivery must be checked instead.
        if owned_directory(run):
            dated.append((run.lstat().st_mtime_ns, name, run))
    # Latest first: a retry directory is created after the attempt it retries.
    for _, _, run in sorted(dated, reverse=True):
        outcomes = run_outcomes(run)
        if outcomes is None:
            continue
        if any(
            outcome.get("reason") != "provider"
            or outcome.get("status") in ("complete", "partial")
            for outcome in outcomes
        ):
            return None
        kinds = {session_kind(run, outcome) for outcome in outcomes}
        only = kinds.pop() if len(kinds) == 1 else None
        kind = PROVIDER_KINDS[only] if only is not None else "provider error"
        return f"all {len(outcomes)} personas failed: {kind}; check the model endpoint and key"
    return None


def command_value(text: str) -> str:
    """Escape a workflow command message so it can neither end the command nor add one."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def neutral(text: str) -> str:
    """A repeated log line that the runner cannot read as a workflow command."""
    return "  | " + text.replace("::", ":​:").replace("##[", "#​#[")


def failure_reason(lines: Sequence[str]) -> str | None:
    """The stderr line that best names why the run failed, or None for the caller's default.

    Docker's own error comes first, since nothing ran after it. Next is the exception of
    an uncaught traceback that follows the CLI's last "scrutare:" line, which it ended.
    Then the last "scrutare:" line, and otherwise the last line.
    """
    docker = [line for line in lines if DOCKER_ERROR.match(line)]
    if docker:
        return docker[-1]
    last_scrutare = max(
        (index for index, line in enumerate(lines) if line.startswith("scrutare:")),
        default=-1,
    )
    traceback = max(
        (index for index, line in enumerate(lines) if line.startswith(TRACEBACK)), default=-1
    )
    if traceback > last_scrutare:
        # Lines are stripped, so the exception is the first exception-shaped line after
        # the last frame; detail lines after it (a validation error's field names, a
        # parser's snippet) are not.
        frames = max(
            (index for index, line in enumerate(lines) if line.startswith(FRAME)),
            default=traceback,
        )
        start = max(traceback, frames) + 1
        exception = next(
            (line for line in lines[start:] if EXCEPTION_LINE.fullmatch(line)), None
        )
        if exception is not None:
            return exception
    if last_scrutare >= 0:
        return lines[last_scrutare]
    return lines[-1] if lines else None


def report_failure(code: int, stderr_path: Path, work: Path) -> None:
    """Repeat a failed CLI run's final error in the step log, an annotation and summary."""
    secrets = secret_values()
    lines, cut = stderr_tail(stderr_path, secrets)
    try:
        diagnosis = provider_diagnosis(work)
    except (ActionError, OSError, ValueError, RecursionError):
        diagnosis = None
    reason = failure_reason(lines) or f"the review CLI exited with code {code}"
    summary = reason if diagnosis is None else f"{diagnosis} ({reason})"
    # Only a run whose every persona failed, with no posting attempt, certainly posted
    # nothing. Any other failure may follow a delivered or uncertain POST, which must be
    # checked on the pull request before a rerun.
    title = "Scrutare review not posted" if diagnosis is not None else "Scrutare review failed"
    caution = (
        "" if diagnosis is not None
        else "A failed run does not prove no review was posted; check the pull request "
        "before rerunning. "
    )
    if lines:
        print(f"scrutare action: the review CLI exited with code {code}; its final stderr:",
              file=sys.stderr)
        for line in lines:
            print(neutral(line), file=sys.stderr)
    elif cut:
        # The tail held only part of one line, which may begin mid-secret, so none of it
        # is repeated; the CLI did write stderr.
        print(f"scrutare action: the review CLI exited with code {code}; its final stderr "
              "line is too long to repeat", file=sys.stderr)
    else:
        print(f"scrutare action: the review CLI exited with code {code} and wrote no stderr",
              file=sys.stderr)
    if diagnosis is not None:
        print(f"scrutare action: {diagnosis}", file=sys.stderr)
    print("scrutare action: the uploaded evidence artifact holds the full run", file=sys.stderr)
    sys.stderr.flush()
    print(f"::warning title={title}::{command_value(summary)}", flush=True)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    longest = max([0, *(len(match) for match in re.findall(r"`+", "\n".join(lines)))])
    fence = "`" * max(3, longest + 1)
    body = [
        f"### {title}",
        "",
        f"The review CLI exited with code {code}. "
        + (f"**{diagnosis}.** " if diagnosis is not None else "")
        + caution
        + "The uploaded evidence artifact holds the full run.",
        "",
    ]
    if lines:
        body += [fence, *lines, fence, ""]
    try:
        with Path(target).open("a", encoding="utf-8") as stream:
            stream.write("\n".join(body) + "\n")
    except OSError:
        print("scrutare action: cannot append to GITHUB_STEP_SUMMARY", file=sys.stderr)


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
        report_failure(code, stderr_path, work)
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
