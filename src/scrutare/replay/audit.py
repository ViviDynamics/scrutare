"""Read-only verdict reconstruction from the run's captured deciding evidence."""

import json
import os
import re
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from scrutare.config import (
    CATEGORIES,
    STRUCTURED_OUTPUT_MODES,
    ConfigError,
    ReviewConfig,
    _load_yaml,
    parse_config,
)
from scrutare.findings.dedupe import GROUPINGS, Grouping, MergedFinding
from scrutare.findings.models import Finding
from scrutare.findings.verdict import Degradation, derive_verdict
from scrutare.replay.artifacts import (
    decode_artifact,
    parse_findings,
    parse_policy,
    parse_saved_verdict,
    read_artifact,
    validate_exhaustion,
)
from scrutare.replay.differences import diff_verdicts
from scrutare.replay.models import (
    AuditIssue,
    CapturedPolicy,
    ReplayDifference,
    ReplayError,
    ReplayResult,
    SavedVerdict,
)
from scrutare.replay.posting import inspect_posting


def _yaml_issues(run_dir: Path, policy: CapturedPolicy) -> tuple[AuditIssue, ...]:
    """Check supplied deciding YAML fields, without resolving current defaults."""
    path = run_dir / "config.yaml"
    try:
        path.lstat()
    except FileNotFoundError:
        return ()
    except OSError:
        return (AuditIssue("config_snapshot_unreadable", "config.yaml", "incomplete"),)
    try:
        data = _load_yaml(read_artifact(path))
    except (ReplayError, ConfigError, UnicodeError, ValueError):
        return (AuditIssue("config_snapshot_unreadable", "config.yaml", "incomplete"),)
    try:
        if not isinstance(data, dict):
            raise ValueError
        issues = []

        def compare(field: str, old: object, new: object) -> None:
            if old != new:
                issues.append(AuditIssue("config_snapshots_disagree", f"config.yaml.{field}",
                                         "difference"))

        if "strategy" in data:
            strategy = data["strategy"]
            if not isinstance(strategy, str) or strategy not in ("panel", "iterative", "debate"):
                raise ValueError
            compare("strategy", strategy, policy.strategy)
        default = None
        if "operator_defaults" in data:
            recorded = data["operator_defaults"]
            if not isinstance(recorded, dict) or set(recorded) != {"strategy"}:
                raise ValueError
            default = recorded["strategy"]
            if not isinstance(default, str) or default not in ("panel", "iterative", "debate"):
                raise ValueError
        # The run's file records the default exactly when the resolved configuration does,
        # and a default fills only a file that names no strategy (#171).
        compare("operator_defaults.strategy", default, policy.default_strategy)
        if "strategy" in data and (default is not None or policy.default_strategy is not None):
            issues.append(AuditIssue("config_snapshots_disagree", "config.yaml.strategy",
                                     "difference"))
        if "rounds" in data:
            rounds = data["rounds"]
            if not isinstance(rounds, dict):
                raise ValueError
            if "max" in rounds:
                bound = rounds["max"]
                if type(bound) is not int or bound <= 0:
                    raise ValueError
                compare("rounds.max", bound, policy.round_limit)
        raw_verdict = data.get("verdict", {})
        if isinstance(raw_verdict, dict):
            for key in ("require_anchor_evidence", "require_failure_path",
                        "require_statement_quotes", "escalate_dropped_blockers",
                        "require_verified_examples"):
                required = raw_verdict.get(key, False)
                if type(required) is not bool:
                    raise ValueError
                compare(f"verdict.{key}", required, getattr(policy.settings, key))
        if "verdict" in data:
            verdict = data["verdict"]
            if not isinstance(verdict, dict):
                raise ValueError
            for field in ("blocking_categories", "advisory_categories"):
                if field not in verdict:
                    continue
                categories = verdict[field]
                if (not isinstance(categories, list)
                        or any(not isinstance(item, str) or item not in CATEGORIES
                               for item in categories)
                        or len(set(categories)) != len(categories)):
                    raise ValueError
                compare(f"verdict.{field}", set(categories), set(getattr(policy.settings, field)))
        return tuple(issues)
    except (ValueError, TypeError, RecursionError):
        return (AuditIssue("config_snapshot_unsupported", "config.yaml", "incomplete"),)


def _context_issues(run_dir: Path, policy: CapturedPolicy) -> tuple[AuditIssue, ...]:
    """Audit optional contextual evidence without fetching, rewriting, or running models."""
    from scrutare.engine.review_inputs import PreparedReviewInputs

    context = policy.document.get("context")
    present = (run_dir / "review-inputs/repository-context.json").exists()
    if not present and (not isinstance(context, dict) or context.get("enabled") is not True):
        return ()
    try:
        config = parse_config(read_artifact(run_dir / "config.json"))
        if not config.context.enabled:
            raise ValueError
        metadata = decode_artifact(read_artifact(run_dir / "metadata.json"),
                                   artifact="metadata.json")
        files = decode_artifact(read_artifact(run_dir / "review-inputs/files.json"),
                                artifact="files.json")
        if not isinstance(metadata, dict) or not isinstance(files, list):
            raise ValueError
        PreparedReviewInputs((run_dir / "review-inputs").absolute(), metadata["head_sha"],
                             tuple(file["filename"] for file in files))
        return ()
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return (AuditIssue("repository_context_invalid", "repository-context.json", "invalid"),)


def _session_records(run_dir: Path) -> list[Path]:
    """Every session attempt directory under the run, without following directory links."""
    found = []
    for root, directories, _ in os.walk(run_dir, followlinks=False):
        current = Path(root)
        if (current.parent.parent.name == "sessions"
                and re.fullmatch(r"attempt-[0-9]{4}", current.name)):
            found.append(current)
            directories[:] = []
        directories.sort()
    return sorted(found)


def _opted_in(config_data: object, field: str = "structured_output") -> bool:
    models = config_data.get("models") if isinstance(config_data, dict) else None
    if not isinstance(models, dict):
        return False
    overrides = models.get("overrides")
    rails = [models.get("default"), *(overrides.values() if isinstance(overrides, dict) else ())]
    return any(isinstance(rail, dict) and rail.get(field) is not None for rail in rails)


def _invocations(attempts: list[Path]) -> list[tuple[Path, object]]:
    """Each launched attempt with its decoded invocation, or None when it is unreadable."""
    invocations: list[tuple[Path, object]] = []
    for attempt in attempts:
        if not os.path.lexists(attempt / "invocation.json"):
            if os.path.lexists(attempt / "stdout.jsonl"):
                invocations.append((attempt, None))  # Ran without recording what it asked.
            continue  # Never launched (for example refused admission): nothing was sent.
        try:
            invocations.append((attempt, decode_artifact(
                read_artifact(attempt / "invocation.json"), artifact="invocation.json")))
        except ReplayError:
            invocations.append((attempt, None))
    return invocations


def _terminal_cut_off(stdout: bytes) -> tuple[bool, bool]:
    """Whether the retained stream ended in nare's result record, and in a cut-off turn.

    A cut-off reads from the stop reason, or from nare's cut-off error event when the
    budget check fired after that turn; only the last three records are decoded.
    """
    from scrutare.engine.session_output import cut_off_at_max_tokens

    def decoded(line: bytes) -> object:
        try:
            return decode_artifact(line, artifact="stdout.jsonl")
        except (ReplayError, RecursionError):
            return None

    records = [decoded(line) for line in
               [line for line in stdout.split(b"\n") if line.strip()][-3:]]
    terminal = records[-1] if records else None
    if not isinstance(terminal, dict) or terminal.get("type") != "result":
        return False, False
    cut_off = cut_off_at_max_tokens(records[:-1], terminal.get("status"),
                                    terminal.get("stop_reason"))
    if cut_off and terminal.get("stop_reason") == "budget":
        # The engine reconciles the budget record with the result; replay checks the same.
        budget = records[-2]
        detail = budget.get("detail") if isinstance(budget, dict) else None
        cut_off = (isinstance(detail, dict) and detail.get("usage") == terminal.get("usage")
                   and isinstance(detail.get("budget"), dict)
                   and isinstance(terminal.get("budget"), dict)
                   and all(key in detail["budget"] and key in terminal["budget"]
                           and detail["budget"][key] == terminal["budget"][key]
                           for key in ("tokens", "used_tokens", "used_usd")))
    return True, cut_off


def _expected_rails(run_dir: Path, config_data: object) -> dict[str, Any]:
    """The rail each session identity of this run was configured to use.

    Reproduces routing and the executor identities reserved by debate and fan-out.
    Raises when the captured configuration or prepared view cannot support that.
    """
    config = parse_config(json.dumps(config_data))
    names = {p if isinstance(p, str) else p.name for p in config.personas}
    if config.routing.enabled:
        from scrutare.engine.review_inputs import PreparedReviewInputs
        from scrutare.engine.routing import plan_routing
        files = decode_artifact(read_artifact(run_dir / "review-inputs/files.json"),
                                artifact="files.json")
        metadata = decode_artifact(read_artifact(run_dir / "metadata.json"),
                                   artifact="metadata.json")
        if not isinstance(files, list) or not isinstance(metadata, dict):
            raise ValueError
        # Reconcile the entire prepared view with its coherent capture even
        # when repository context is disabled. A changed copied path must
        # never activate a procedure and displace a reserved executor.
        PreparedReviewInputs((run_dir / "review-inputs").absolute(), metadata["head_sha"],
                             tuple(file["filename"] for file in files))
        # Identity selection uses changed paths and trusted rules, never focus metadata.
        # Supporting paths affect work groups only, not persona activation.
        names = {p.name for p in plan_routing(files, (), config).personas}
    expected_rails = {name: config.models.for_persona(name) for name in names}
    # Reproduce the executor identities reserved by debate and fanout, including collisions.
    if config.strategy == "debate" and not config.findings.discussion.enabled:
        chair = "debate-chair"
        while chair in expected_rails:
            chair += "-chair"
        expected_rails[chair] = config.models.for_persona("senior-dev")
    if config.findings.assessment.enabled:
        assessor = "evidence-assessor"
        while assessor in expected_rails:
            assessor += "-assessor"
        expected_rails[assessor] = config.models.default
    return expected_rails


def _proxy_num_retries_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind the opt-in retry request to its recorded rail and exact native flag."""
    attempts = _session_records(run_dir)
    invocations = _invocations(attempts)
    opted_in = _opted_in(config_data, "proxy_num_retries")
    recorded = any(isinstance(d, dict) and (
        isinstance(d.get("rail"), dict) and "proxy_num_retries" in d["rail"]
        or isinstance(d.get("argv"), list) and any(
            isinstance(a, str) and a.partition("=")[0] == "--proxy-num-retries"
            for a in d["argv"]))
        for _, d in invocations)
    if not opted_in and not recorded:
        return ()
    if opted_in and not invocations:
        return (AuditIssue("proxy_num_retries_evidence_missing", "sessions", "incomplete"),)
    try:
        expected_rails = _expected_rails(run_dir, config_data)
    except (ConfigError, ReplayError, OSError, TypeError, ValueError, KeyError, RecursionError):
        return (AuditIssue("proxy_num_retries_config_invalid", "config.json", "invalid"),)

    def key(rail: Any) -> tuple[object, ...]:
        return (rail.provider, rail.model, rail.base_url, rail.proxy_num_retries)

    issues = []
    for attempt, document in invocations:
        try:
            if not isinstance(document, dict):
                raise ValueError
            rail, argv = document["rail"], document["argv"]
            if not isinstance(rail, dict) or not isinstance(argv, list):
                raise ValueError
            retries = rail.get("proxy_num_retries")
            if "proxy_num_retries" in rail and (type(retries) is not int or retries < 0):
                raise ValueError
            observed = (rail.get("provider"), rail.get("model"), rail.get("base_url"), retries)
            persona = document.get("persona")
            if (persona != attempt.parent.name or persona not in expected_rails
                    or observed != key(expected_rails[persona])):
                raise ValueError
            flags = [i for i, arg in enumerate(argv) if isinstance(arg, str)
                     and arg.partition("=")[0] == "--proxy-num-retries"]
            if len(flags) != (retries is not None) or any(
                    argv[i] != "--proxy-num-retries"
                    or argv[i + 1:i + 2] != [str(retries)] for i in flags):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            issues.append(AuditIssue("proxy_num_retries_unrecorded",
                f"{attempt.relative_to(run_dir).as_posix()}/invocation.json", "invalid"))
    return tuple(issues)


def _max_output_tokens_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Check that each session passed and recorded exactly the cap its configured rail set.

    Runs that never set a cap and whose sessions never recorded one are not audited, so
    earlier bundles replay as before. A cut-off session must say so, and carry no answer.
    """
    attempts = _session_records(run_dir)
    invocations = _invocations(attempts)

    def recorded(document: object) -> bool:
        if not isinstance(document, dict):
            return False
        rail, argv = document.get("rail"), document.get("argv")
        return ((isinstance(rail, dict) and "max_output_tokens" in rail)
                or (isinstance(argv, list) and "--max-tokens" in argv))

    opted_in = _opted_in(config_data, "max_output_tokens")
    if not opted_in and not any(recorded(document) for _, document in invocations):
        return ()
    if opted_in and not attempts:
        return (AuditIssue("max_output_tokens_evidence_missing", "sessions", "incomplete"),)
    try:
        config = parse_config(json.dumps(config_data))
    except (ConfigError, TypeError, ValueError):
        return (AuditIssue("max_output_tokens_config_invalid", "config.json.models", "invalid"),)

    def key(rail: Any) -> tuple[object, ...]:
        return (rail.provider, rail.model, rail.base_url, rail.max_output_tokens)

    configured = {key(rail)
                  for rail in (config.models.default, *(r for _, r in config.models.overrides))}
    personas = {p if isinstance(p, str) else p.name for p in config.personas}
    issues = []
    for attempt, document in invocations:
        where = attempt.relative_to(run_dir).as_posix()
        try:
            if not isinstance(document, dict):
                raise ValueError
            rail, argv = document["rail"], document["argv"]
            if not isinstance(rail, dict) or not isinstance(argv, list):
                raise ValueError
            cap = rail.get("max_output_tokens")
            if "max_output_tokens" in rail and (type(cap) is not int or cap <= 0):
                raise ValueError
            recorded_rail = (rail.get("provider"), rail.get("model"), rail.get("base_url"), cap)
            persona = document.get("persona")
            if recorded_rail not in ({key(config.models.for_persona(persona))}
                                     if persona in personas else configured):
                raise ValueError
            flags = [index for index, value in enumerate(argv) if value == "--max-tokens"]
            if (len(flags) != (cap is not None)
                    or any(argv[index + 1:index + 2] != [str(cap)] for index in flags)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            issues.append(AuditIssue("max_output_tokens_unrecorded",
                                     f"{where}/invocation.json", "invalid"))
            continue
        if not os.path.lexists(attempt / "result.json"):
            issues.append(AuditIssue("max_output_tokens_evidence_missing",
                                     f"{where}/result.json", "incomplete"))
            continue
        try:
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
        except ReplayError:
            outcome = None
        if not isinstance(outcome, dict):
            valid = False
        elif cap is None:
            valid = "max_output_tokens" not in outcome and outcome.get("reason") != "output_cap"
        else:
            record = outcome.get("max_output_tokens")
            reached = record.get("reached") if isinstance(record, dict) else None
            valid = (isinstance(record, dict) and set(record) == {"limit", "reached"}
                     and type(record["limit"]) is int and record["limit"] == cap
                     and type(reached) is bool
                     and reached == (outcome.get("reason") == "output_cap")
                     and (not reached or (outcome.get("status") == "failed"
                                          and outcome.get("output_available") is False
                                          and outcome.get("findings", []) == []
                                          and outcome.get("corrections", []) == [])))
            if valid:
                try:
                    finished, cut_off = _terminal_cut_off(
                        read_artifact(attempt / "stdout.jsonl"))
                except ReplayError:
                    if reached or outcome.get("nare_status") is not None or outcome.get(
                            "status") in ("complete", "partial"):
                        # A session that reached nare's result had its stream captured.
                        issues.append(AuditIssue("max_output_tokens_evidence_missing",
                                                 f"{where}/stdout.jsonl", "incomplete"))
                        continue
                    finished, cut_off = False, False
                valid = cut_off == bool(reached) if finished else not reached
        if not valid:
            issues.append(AuditIssue("max_output_tokens_result_disagrees",
                                     f"{where}/result.json", "invalid"))
    return tuple(issues)


def _stream(stdout: bytes) -> tuple[list[Any], dict[str, Any] | None]:
    """A retained stream's events and its terminal result record, read tolerantly."""
    records = []
    for line in stdout.split(b"\n"):
        if line.strip():
            try:
                records.append(decode_artifact(line, artifact="stdout.jsonl"))
            except (ReplayError, RecursionError):
                return [], None
    if records and isinstance(records[-1], dict) and records[-1].get("type") == "result":
        return records[:-1], records[-1]
    return records, None


_UNOFFERED = {"offered": False, "defects": 0, "outcome": None, "exit_code": None}
_OUTCOMES = ("corrected", "refused", "no_answer", "failed")
# Flags the correction turn must share with its session's own invocation.
_SHARED_FLAGS = ("--root", "--provider", "--base-url", "--contract", "--budget-tokens",
                 "--structured-output", "--max-tokens", "--proxy-num-retries",
                 "--max-cutoffs", "--request-retries", "--max-corrections",
                 "--request-retry-seconds", "--effort", "--compaction",
                 "--compaction-trigger", "--compaction-target", "--capacity-queue",
                 "--capacity-wait-seconds", "--capacity-refusals", "--capacity-adaptive",
                 "--capacity-ceiling", "--capacity-floor", "--capacity-quiet-seconds",
                 "--capacity-shared-dir")


def _flag(argv: list[Any], name: str) -> object:
    """The value of a flag given at most once, or None; a repeated flag matches nothing."""
    if argv.count(name) > 1:
        return ()
    index = argv.index(name) + 1 if name in argv else len(argv)
    return argv[index] if index < len(argv) else None


def _names(argv: list[Any]) -> list[str]:
    """Every flag name in argv, with an inline `--name=value` reduced to its name."""
    return [item.split("=", 1)[0] for item in argv[2:]
            if isinstance(item, str) and item.startswith("--")]


def _prefixed(argv: list[Any], prefix: str) -> list[str]:
    return [item for item in argv if isinstance(item, str) and item.startswith(prefix)]


# A prompt recorded as a file: its flag, the attempt's own file, and the digest that binds it.
_INPUT_FILES = (("--prompt-file", "task-prompt.txt", "task_prompt_sha256"),
                ("--system-file", "system-prompt.txt", "system_prompt_sha256"))


def _own_file(argv: list[Any], flag: str, name: str) -> bool:
    """Whether a file flag, given once as its own argument, names this attempt's own file."""
    value, session = _flag(argv, flag), _flag(argv, "--session")
    return (isinstance(value, str) and isinstance(session, str)
            and _names(argv).count(flag) == 1 and value == str(Path(session).parent / name))


def _task_prompt(attempt: Path, invocation: dict[str, Any]) -> str:
    """The task a session was given: its positional prompt, or the file argv recorded."""
    argv = invocation["argv"]
    if "--prompt-file" in _names(argv):
        if not _own_file(argv, "--prompt-file", "task-prompt.txt"):
            raise ValueError("task prompt: expected the attempt's own file")
        prompt: object = read_artifact(attempt / "task-prompt.txt").decode("utf-8")
    else:
        prompt = argv[2]
    if (not isinstance(prompt, str) or sha256(prompt.encode()).hexdigest()
            != invocation.get("task_prompt_sha256")):
        raise ValueError("task prompt: recorded digest disagrees")
    return prompt


def _prompt_input_issues(run_dir: Path) -> tuple[AuditIssue, ...]:
    """Bind every prompt passed as a file to the attempt's retained bytes and digest.

    Sessions that carried their prompts in argv record no file flag and are not audited, so
    earlier bundles replay as before.
    """
    issues = []
    for attempt, document in _invocations(_session_records(run_dir)):
        argv = document.get("argv") if isinstance(document, dict) else None
        if not isinstance(document, dict) or not isinstance(argv, list):
            continue
        names = _names(argv)
        used = [entry for entry in _INPUT_FILES if entry[0] in names]
        if not used:
            continue
        where = attempt.relative_to(run_dir).as_posix()
        invalid = AuditIssue("prompt_input_invalid", f"{where}/invocation.json", "invalid")
        # One source per prompt: the file, never also a positional prompt or --system text.
        if (any(not _own_file(argv, flag, name) for flag, name, _ in used)
                or ("--prompt-file" in names and argv[2:3] != ["--prompt-file"])
                or ("--system-file" in names and "--system" in names)):
            issues.append(invalid)
            continue
        for _, name, field in used:
            try:
                content = read_artifact(attempt / name)
            except ReplayError:
                issues.append(AuditIssue("prompt_input_evidence_missing", f"{where}/{name}",
                                         "incomplete"))
                continue
            if sha256(content).hexdigest() != document.get(field):
                issues.append(invalid)
                break
    return tuple(issues)


def _recorded_retries(invocation: dict[str, Any]) -> str:
    """The resend limit a session's own rail recorded; without one, the pinned zero.

    The rail options audit binds that recorded rail to the captured configuration.
    """
    rail = invocation.get("rail")
    retries = rail.get("request_retries") if isinstance(rail, dict) else None
    return str(retries) if type(retries) is int and retries >= 0 else "0"


def _recorded_cutoffs(invocation: dict[str, Any]) -> str:
    """The cut-off budget a session's own rail recorded; without one, the pinned zero.

    The rail options audit binds that recorded rail to the captured configuration.
    """
    rail = invocation.get("rail")
    cutoffs = rail.get("max_cutoffs") if isinstance(rail, dict) else None
    return str(cutoffs) if type(cutoffs) is int and cutoffs >= 0 else "0"


# Opt-in rail fields that exist only as contract 3 and later flags, and the records they leave.
_OPTION_FIELDS = ("request_retries", "request_retry_seconds", "cache_breakpoints", "effort",
                  "max_cutoffs")
_OPTION_FLAGS = ("--request-retry-seconds", "--cache-breakpoints", "--effort")
_OPTION_RECORDS = ("request_retries", "cache_breakpoints", "effort")


def _retry_events(attempt: Path) -> int | None:
    """Resent requests in an attempt's retained streams, or None without its first stream."""
    total = 0
    for name in ("stdout.jsonl", "correction.stdout.jsonl", "deadline.stdout.jsonl"):
        if not os.path.lexists(attempt / name):
            if name == "stdout.jsonl":
                return None
            continue
        try:
            lines = read_artifact(attempt / name).split(b"\n")
        except ReplayError:
            return None
        for line in lines:
            if not line.strip():
                continue
            try:
                event = decode_artifact(line, artifact=name)
            except (ReplayError, RecursionError):
                continue
            detail = event.get("detail") if isinstance(event, dict) else None
            total += (isinstance(event, dict) and event.get("type") == "progress"
                      and isinstance(detail, dict) and isinstance(detail.get("retry"), dict))
    return total


def _rail_option_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind opt-in retries, cache breakpoints, effort and cut-offs to rail, argv and result.

    Each launched session's recorded rail must equal its configured rail, argv must carry
    exactly the flags those fields imply, and result.json exactly their records, with a
    resend count the retained streams support. Runs that never set one of these fields and
    never recorded one are not audited, so earlier bundles replay as before.
    """
    from scrutare.config import REQUEST_RETRY_SECONDS

    attempts = _session_records(run_dir)
    invocations = _invocations(attempts)

    def recorded(document: object) -> bool:
        if not isinstance(document, dict):
            return False
        rail, argv = document.get("rail"), document.get("argv")
        return ((isinstance(rail, dict) and any(field in rail for field in _OPTION_FIELDS))
                or (isinstance(argv, list)
                    and any(name in _OPTION_FLAGS for name in _names(argv))))

    opted_in = any(_opted_in(config_data, field) for field in _OPTION_FIELDS)
    if not opted_in and not any(recorded(document) for _, document in invocations):
        return ()
    if opted_in and not invocations:
        return (AuditIssue("rail_options_evidence_missing", "sessions", "incomplete"),)
    try:
        expected = _expected_rails(run_dir, config_data)
    except (ConfigError, ReplayError, OSError, TypeError, ValueError, KeyError, RecursionError):
        return (AuditIssue("rail_options_config_invalid", "config.json", "invalid"),)
    issues = []
    for attempt, document in invocations:
        where = attempt.relative_to(run_dir).as_posix()
        try:
            if not isinstance(document, dict):
                raise ValueError
            rail, argv = document["rail"], document["argv"]
            persona = document.get("persona")
            if (not isinstance(rail, dict) or not isinstance(argv, list)
                    or persona != attempt.parent.name or persona not in expected):
                raise ValueError
            want = expected[persona]
            fields = ("provider", "model", "base_url", *_OPTION_FIELDS)
            if (any(json.dumps(rail.get(field)) != json.dumps(getattr(want, field))
                    for field in fields)
                    or any((field in rail) != (getattr(want, field) is not None)
                           for field in _OPTION_FIELDS)):
                raise ValueError
            names = _names(argv)
            retries = want.request_retries
            seconds = ([str(REQUEST_RETRY_SECONDS if want.request_retry_seconds is None
                            else want.request_retry_seconds)] if retries else [])
            wanted = (("--request-retries", None if retries is None else [str(retries)]),
                      ("--request-retry-seconds", seconds),
                      ("--effort", [] if want.effort is None else [want.effort]),
                      ("--max-cutoffs",
                       None if want.max_cutoffs is None else [str(want.max_cutoffs)]))
            for flag, values in wanted:
                # An unset resend limit or cut-off budget is the pinned zero, checked with
                # the recovery policy.
                if values is not None and (names.count(flag) != len(values) or (
                        values and _flag(argv, flag) != values[0])):
                    raise ValueError
            if (names.count("--cache-breakpoints") != int(bool(want.cache_breakpoints))
                    or argv.count("--cache-breakpoints") != int(bool(want.cache_breakpoints))):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            issues.append(AuditIssue("rail_options_unrecorded", f"{where}/invocation.json",
                                     "invalid"))
            continue
        if not os.path.lexists(attempt / "result.json"):
            issues.append(AuditIssue("rail_options_evidence_missing", f"{where}/result.json",
                                     "incomplete"))
            continue
        try:
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
        except ReplayError:
            outcome = None
        valid = isinstance(outcome, dict)
        if isinstance(outcome, dict):
            valid = ((outcome.get("cache_breakpoints") == {"enabled": want.cache_breakpoints}
                      if want.cache_breakpoints is not None
                      else "cache_breakpoints" not in outcome)
                     and (outcome.get("effort") == {"level": want.effort}
                          if want.effort is not None else "effort" not in outcome))
            record = outcome.get("request_retries")
            if retries is None:
                valid = valid and "request_retries" not in outcome
            else:
                retried = record.get("retried") if isinstance(record, dict) else ()
                valid = (valid and isinstance(record, dict)
                         and set(record) == {"limit", "retried"}
                         and type(record["limit"]) is int and record["limit"] == retries
                         and (retried is None or (type(retried) is int and retried >= 0)))
                if valid:
                    seen = _retry_events(attempt)
                    if seen is None and retried is not None:
                        # A counted session started, so its event stream was captured.
                        issues.append(AuditIssue("rail_options_evidence_missing",
                                                 f"{where}/stdout.jsonl", "incomplete"))
                        continue
                    valid = (retried or 0) == (seen or 0) and (not retried or retries > 0)
        if valid and want.effort is not None:
            # nare records the effort each invocation sent; an older file has no field.
            for name in ("session.json", "correction-session.json", "deadline-session.json"):
                if not os.path.lexists(attempt / name):
                    continue
                try:
                    saved = decode_artifact(read_artifact(attempt / name), artifact=name)
                except ReplayError:
                    saved = None
                if (not isinstance(saved, dict)
                        or ("effort" in saved and saved["effort"] != want.effort)):
                    valid = False
        if not valid:
            issues.append(AuditIssue("rail_options_result_disagrees", f"{where}/result.json",
                                     "invalid"))
    return tuple(issues)


_CAPACITY_SWITCHES = ("--capacity-queue", "--capacity-adaptive")


def _capacity_flags(argv: list[Any]) -> list[object]:
    """Every capacity flag in order, each value flag with the item after it."""
    found: list[object] = []
    for index, item in enumerate(argv):
        if isinstance(item, str) and item.startswith("--capacity"):
            found.append(item)
            if item not in _CAPACITY_SWITCHES:
                found.append(argv[index + 1] if index + 1 < len(argv) else None)
    return found


def _capacity_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind each session's capacity flags and counters to the configured block, the
    recording run's directory and the retained streams.

    Each invocation's capacity flags must be exactly those the block gives its recorded
    provider. A session that passed them records its counters, and one that did not records
    none. The recorded refusals, queue seconds and slot seconds are recomputed from the
    queue and limit records in the retained streams: exactly when the record was itself
    taken from the streams, and to nare's millisecond rounding when it is nare's own
    result. Runs that neither configured capacity nor passed a capacity flag nor recorded
    counters are not audited, so earlier bundles replay as before.
    """
    from scrutare.config import ModelRail
    from scrutare.engine.nare_session import capacity_argv
    from scrutare.engine.session_models import CapacityUsage
    from scrutare.engine.session_output import capacity_events

    invocations = _invocations(_session_records(run_dir))
    models = config_data.get("models") if isinstance(config_data, dict) else None
    flagged = any(isinstance(d, dict) and isinstance(d.get("argv"), list)
                  and _capacity_flags(d["argv"]) for _, d in invocations)

    def claimed(attempt: Path) -> bool:
        try:
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
        except ReplayError:
            return False
        return isinstance(outcome, dict) and "capacity" in outcome

    if not (isinstance(models, dict) and "capacity" in models) and not flagged and not any(
            os.path.lexists(attempt / "result.json") and claimed(attempt)
            for attempt, _ in invocations):
        return ()
    try:
        capacity = parse_config(json.dumps(config_data)).models.capacity
    except (ConfigError, TypeError, ValueError):
        return (AuditIssue("capacity_config_invalid", "config.json.models", "invalid"),)
    issues = []
    for attempt, document in invocations:
        where = attempt.relative_to(run_dir).as_posix()
        try:
            if not isinstance(document, dict) or not isinstance(document.get("argv"), list):
                raise ValueError
            argv = document["argv"]
            provider, session = _flag(argv, "--provider"), _flag(argv, "--session")
            if not isinstance(provider, str) or not isinstance(session, str):
                raise ValueError
            # The run that executed, as recorded: replay may read it from another path.
            expected = capacity_argv(ModelRail(provider, None, "recorded"),  # type: ignore[arg-type]
                                     capacity, Path(session).parents[3])
            if _capacity_flags(argv) != expected:
                raise ValueError
        except (ValueError, TypeError, IndexError):
            issues.append(AuditIssue("capacity_unrecorded", f"{where}/invocation.json",
                                     "invalid"))
            continue
        if not os.path.lexists(attempt / "result.json"):
            # A launched session always writes its result, even when cancelled.
            if expected:
                issues.append(AuditIssue("capacity_evidence_missing", f"{where}/result.json",
                                         "incomplete"))
            continue
        try:
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
        except ReplayError:
            outcome = None
        record = outcome.get("capacity") if isinstance(outcome, dict) else None
        valid = isinstance(outcome, dict) and (
            "capacity" not in outcome if not expected else isinstance(record, dict) and set(
                record) == {"refusals", "wait_seconds", "limit", "slot_wait_seconds", "source"})
        if valid and expected:
            assert isinstance(record, dict)
            try:
                recorded = CapacityUsage(**record)
            except (ValueError, TypeError):
                valid = False
            else:
                streams = []
                for name in ("stdout.jsonl", "correction.stdout.jsonl", "deadline.stdout.jsonl"):
                    if os.path.lexists(attempt / name):
                        try:
                            streams.append(read_artifact(attempt / name))
                        except ReplayError:
                            streams = []
                            break
                    elif name == "stdout.jsonl":
                        break
                if not streams:
                    issues.append(AuditIssue("capacity_evidence_missing",
                                             f"{where}/stdout.jsonl", "incomplete"))
                    continue
                # Joined as the session joined them when it counted a stream without a result.
                seen = capacity_events(streams[0] + b"\n" + b"".join(streams[1:]))
                if recorded.source == "events":
                    valid = recorded == seen
                else:
                    valid = (recorded.refusals == seen.refusals
                             and abs(recorded.wait_seconds - seen.wait_seconds) <= 0.0015
                             and abs(recorded.slot_wait_seconds - seen.slot_wait_seconds)
                             <= 0.0015
                             and (seen.limit is None or recorded.limit is not None))
        if not valid:
            issues.append(AuditIssue("capacity_result_disagrees", f"{where}/result.json",
                                     "invalid"))
    return tuple(issues)


def _recorded_corrections(invocation: dict[str, Any]) -> str:
    """The correction budget a session recorded: the check's, or the pinned 1.

    The citation check audit binds a recorded budget to the captured configuration.
    """
    record = invocation.get("citation_check")
    limit = record.get("max_corrections") if isinstance(record, dict) else None
    return str(limit) if type(limit) is int and limit >= 1 else "1"


# The flags only a session carrying the in-session citation check sends.
_CHECK_FLAGS = ("--check-command", "--check-timeout", "--require-cited-reads",
                "--cited-read-map")


def _citation_check_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind each discovery session's in-session citation check to config, argv and streams.

    A session carries the check exactly when the captured configuration chose it and the
    session is a discovery session. Its record must name the checker argv nare was given,
    pinned to a package digest, the explicit timeout and the configured correction budget;
    with cited reads, the pointer and the attempt's own map, which must equal the map the
    retained manifest gives. Its result record is recomputed from the retained stream. Runs
    that never opted in and carry no record or flag are not audited, so earlier bundles
    replay as before.
    """
    from scrutare.engine.session_output import citation_check_record, findings_schema
    from scrutare.findings.citation_check import (
        CHECK_TIMEOUT_SECONDS,
        CITED_PATHS,
        CITED_READ_MAP,
        MODULE,
        cited_read_map,
        refusal,
    )

    invocations = _invocations(_session_records(run_dir))

    def document(path: Path) -> object:
        try:
            return decode_artifact(read_artifact(path), artifact=path.name)
        except ReplayError:
            return None

    def carries(attempt: Path, invocation: object) -> bool:
        argv = invocation.get("argv") if isinstance(invocation, dict) else None
        result = document(attempt / "result.json") if os.path.lexists(
            attempt / "result.json") else None
        return ((isinstance(invocation, dict) and "citation_check" in invocation)
                or (isinstance(argv, list) and any(flag in _names(argv) for flag in _CHECK_FLAGS))
                or (isinstance(result, dict) and "citation_check" in result)
                or os.path.lexists(attempt / CITED_READ_MAP))

    try:
        config = parse_config(json.dumps(config_data))
        findings = config.findings
    except (ConfigError, TypeError, ValueError):
        if any(carries(attempt, invocation) for attempt, invocation in invocations):
            return (AuditIssue("citation_check_config_invalid", "config.json.findings",
                               "invalid"),)
        return ()
    opted_in = findings.citation_check == "session"
    if not opted_in:
        return tuple(AuditIssue("citation_check_unconfigured",
                                f"{attempt.relative_to(run_dir).as_posix()}/invocation.json",
                                "invalid")
                     for attempt, invocation in invocations if carries(attempt, invocation))
    discovery_schema = findings_schema(evidence_version=2,
                                       failure_path=config.verdict.require_failure_path)
    root = run_dir / "review-inputs"
    issues = []
    for attempt, invocation in invocations:
        where = attempt.relative_to(run_dir).as_posix()
        if not isinstance(invocation, dict):
            continue
        discovery = ("purpose" not in invocation
                     and document(attempt / "findings.schema.json") == discovery_schema)
        if not discovery:
            if carries(attempt, invocation):
                issues.append(AuditIssue("citation_check_unrecorded",
                                         f"{where}/invocation.json", "invalid"))
            continue
        try:
            record, argv = invocation["citation_check"], invocation["argv"]
            names = _names(argv)
            recorded_root, session = _flag(argv, "--root"), _flag(argv, "--session")
            checker = record["argv"]
            keys = {"mode", "argv", "checker_sha256", "check_timeout_seconds", "max_corrections"}
            if findings.cited_reads:
                keys |= {"cited_reads", "cited_read_map_sha256"}
            if (set(record) != keys or record["mode"] != "session"
                    or type(record["max_corrections"]) is not int
                    or record["max_corrections"] != findings.session_corrections
                    or record["check_timeout_seconds"] != CHECK_TIMEOUT_SECONDS
                    or not isinstance(recorded_root, str) or not isinstance(session, str)
                    or not isinstance(checker, list) or len(checker) != 8
                    or not all(isinstance(part, str) for part in checker)
                    or not Path(checker[0]).is_absolute()
                    or checker[1:7] != ["-I", "-B", "-m", MODULE, "--digest",
                                        record["checker_sha256"]]
                    or re.fullmatch(r"[0-9a-f]{64}", checker[6]) is None
                    or checker[7] != recorded_root):
                raise ValueError
            wanted = {"--check-command": json.dumps(checker),
                      "--check-timeout": str(CHECK_TIMEOUT_SECONDS),
                      "--max-corrections": str(findings.session_corrections)}
            if findings.cited_reads:
                wanted.update({"--require-cited-reads": CITED_PATHS,
                               "--cited-read-map": str(Path(session).parent / CITED_READ_MAP)})
                if record["cited_reads"] != CITED_PATHS:
                    raise ValueError
            if (any(names.count(flag) != 1 or _flag(argv, flag) != value
                    for flag, value in wanted.items())
                    or any(flag in names for flag in _CHECK_FLAGS if flag not in wanted)):
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            issues.append(AuditIssue("citation_check_unrecorded", f"{where}/invocation.json",
                                     "invalid"))
            continue
        if findings.cited_reads:
            try:
                raw = read_artifact(attempt / CITED_READ_MAP)
                valid = (sha256(raw).hexdigest() == record["cited_read_map_sha256"]
                         and decode_artifact(raw, artifact=CITED_READ_MAP)
                         == cited_read_map(root))
            except (ReplayError, OSError, ValueError, TypeError, KeyError):
                valid = False
            if not valid:
                issues.append(AuditIssue("citation_check_disagrees",
                                         f"{where}/{CITED_READ_MAP}", "invalid"))
                continue
        outcome = document(attempt / "result.json")
        if not isinstance(outcome, dict):
            issues.append(AuditIssue("citation_check_evidence_missing", f"{where}/result.json",
                                     "incomplete"))
            continue
        expected: object = {"outcome": None, "corrections": None, "refusal": None}
        # Discovery reached a validated checkpoint before a tool-free final
        # turn. Its citation record survives even if that turn never answered.
        if outcome.get("nare_status") is not None or "deadline" in outcome:
            try:
                expected = citation_check_record(read_artifact(attempt / "stdout.jsonl"))
            except (ReplayError, ValueError, TypeError, KeyError, RecursionError):
                if "deadline" in outcome:
                    issues.append(AuditIssue("citation_check_evidence_missing",
                                             f"{where}/stdout.jsonl", "invalid"))
                    continue
        seen = outcome.get("citation_check")
        valid = seen == expected
        if valid and isinstance(seen, dict) and seen["outcome"] == "refused":
            kind, reason = refusal(seen["refusal"])
            valid = (outcome.get("status"), outcome.get("reason")) == ("failed", kind)
            if valid and reason is not None:
                saved = document(attempt / "citation-validation.json")
                valid = isinstance(saved, dict) and saved.get("reason") == reason
        elif valid and isinstance(seen, dict) and seen["outcome"] in ("no_verdict",
                                                                        "reads_required"):
            valid = (outcome.get("status"), outcome.get("reason")) == ("failed", "protocol")
        if not valid:
            issues.append(AuditIssue("citation_check_result_disagrees", f"{where}/result.json",
                                     "invalid"))
    return tuple(issues)


def _timing_issues(run_dir: Path) -> tuple[AuditIssue, ...]:
    """Check the latency records for form and consistency, never for equality with a rerun.

    Wall clock is a measurement. What replay can check is that each launched session's
    record names the rail its invocation recorded, counts the tokens its result reports and
    the invocations it made, and that its retry and capacity waits are the ones the retained
    streams and the result announce. A version 2 record's request timing must be the sum the
    retained result lines carry, which no rerun is needed to recompute. The run's record
    must be the sum of its sessions' and last at least as long as the longest of them. A
    run without any record is not audited, so earlier bundles replay as before. A run whose
    sessions recorded timing but which has no run-level record (an engine run outside a
    review, such as an evaluation) audits only the sessions.
    """
    from scrutare.engine.session_output import request_timing_events, retry_events
    from scrutare.engine.timing import (
        TIMING_FILE,
        SessionTiming,
        TimingError,
        read_session_timings,
        validate_review_timing,
    )

    attempts = _session_records(run_dir)
    review = os.path.lexists(run_dir / TIMING_FILE)
    if not review and not any(os.path.lexists(a / TIMING_FILE) for a in attempts):
        return ()
    issues = []
    sound = True
    launched = {attempt: document for attempt, document in _invocations(attempts)}
    for attempt in attempts:
        where = attempt.relative_to(run_dir).as_posix()
        path, document = attempt / TIMING_FILE, launched.get(attempt)
        if not os.path.lexists(path):
            if isinstance(document, dict) and os.path.lexists(attempt / "result.json"):
                # A launched session that wrote its result writes its timing first.
                issues.append(AuditIssue("timing_missing", f"{where}/{TIMING_FILE}",
                                         "incomplete"))
                sound = False
            continue
        try:
            if not isinstance(document, dict) or not isinstance(document.get("rail"), dict):
                raise ValueError  # Timing for a session that never recorded its launch.
            timing = SessionTiming.from_dict(decode_artifact(read_artifact(path),
                                                             artifact=TIMING_FILE))
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
            if not isinstance(outcome, dict) or not isinstance(outcome.get("usage"), dict):
                raise ValueError
            extra = [attempt / name for name in ("correction.stdout.jsonl", "deadline.stdout.jsonl")
                     if os.path.lexists(attempt / name)]
            streams = read_artifact(attempt / "stdout.jsonl") + b"\n" + b"".join(
                read_artifact(path) for path in extra)
            capacity = outcome.get("capacity") or {}
            if not isinstance(capacity, dict):
                raise ValueError
            if ((timing.provider, timing.model)
                    != (document["rail"].get("provider"), document["rail"].get("model"))
                    or len(extra) > 1 or timing.invocations != 1 + len(extra)
                    or timing.tokens != outcome["usage"].get("total")
                    or timing.output_tokens != outcome["usage"].get("output")
                    or (timing.retries, timing.retry_wait_seconds) != retry_events(streams)
                    or timing.capacity_wait_seconds != capacity.get("wait_seconds", 0.0)
                    or timing.capacity_slot_wait_seconds
                    != capacity.get("slot_wait_seconds", 0.0)
                    # A version 1 record predates request timing and carries none to check.
                    or (timing.schema_version != 1
                        and timing.requests != request_timing_events(streams))):
                raise ValueError
        except (ReplayError, TimingError, ValueError, TypeError, KeyError):
            issues.append(AuditIssue("timing_disagrees", f"{where}/{TIMING_FILE}", "invalid"))
            sound = False
    if review and sound:
        try:
            validate_review_timing(decode_artifact(read_artifact(run_dir / TIMING_FILE),
                                                   artifact=TIMING_FILE),
                                   read_session_timings(run_dir))
        except (ReplayError, TimingError, ValueError, TypeError, KeyError):
            issues.append(AuditIssue("timing_disagrees", TIMING_FILE, "invalid"))
    return tuple(issues)


def _verify_batch_coverage(run_dir: Path, config_data: object, saved: SavedVerdict) -> None:
    """Verify file assignments against the panel and the filtered patch it used."""
    from scrutare.engine.batches import batch_files

    inspection = config_data.get("inspection") if isinstance(config_data, dict) else None
    target = inspection.get("batch_lines") if isinstance(inspection, dict) else None
    with_paths = any(item.files for item in saved.missing)
    if not with_paths and (target is None or not os.path.lexists(run_dir / "panel.json")):
        return
    try:
        panel = decode_artifact(read_artifact(run_dir / "panel.json"), artifact="panel.json")
        if (not isinstance(panel, dict) or target is None
                or panel.get("incomplete_coverage") != saved.document.get("incomplete_coverage")):
            raise ValueError
        if not with_paths:  # Captures predating file-level coverage.
            return
        config = parse_config(json.dumps(config_data))
        owner = config.personas[0]
        diff = read_artifact(run_dir / "review-inputs/diff.patch")
        if sha256(diff).hexdigest() != panel["inputs_sha256"]["diff.patch"]:
            raise ValueError
        expected = batch_files(diff, target, owner if isinstance(owner, str) else owner.name)
        if any(item.files != expected[item.persona] for item in saved.missing):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ReplayError("verdict.incomplete_coverage: batch assignment disagrees") from None


def _batch_timeout_issues(run_dir: Path, config_data: object,
                          configured: float) -> tuple[AuditIssue, ...]:
    """Check each session's share against the time still available at that point.

    The start clock is process-local. The saved durations bound elapsed time from
    below and the overall review clock, when present, bounds setup overhead.
    """
    from scrutare.engine.batches import batch_contents
    from scrutare.engine.timing import TIMING_FILE, SessionTiming
    from scrutare.findings import parse_diff_sections

    where = "config.json"
    try:
        config = parse_config(json.dumps(config_data))
        target = config.inspection.batch_lines
        if target is None:
            raise ValueError
        entry = config.personas[0]
        owner = entry if isinstance(entry, str) else entry.name
        where = "review-inputs/diff.patch"
        parts = batch_contents(parse_diff_sections(read_artifact(run_dir / where)), target)
        count = sum(name.endswith(".patch") for name in parts) or 1
        # Attempt 2 is the final anchor correction, even when more tasks ran first.
        shares = {"attempt-0001": count, "attempt-0002": 1}
        shares.update({f"attempt-{i+2:04d}": count - i for i in range(1, count)})
        sessions = _invocations(_session_records(run_dir))
        sessions.sort(key=lambda pair: pair[0].name == "attempt-0002")
        durations = {}
        for attempt, _ in sessions:
            where = (attempt / TIMING_FILE).relative_to(run_dir).as_posix()
            timing = decode_artifact(read_artifact(run_dir / where), artifact=TIMING_FILE)
            durations[attempt] = SessionTiming.from_dict(timing).wall_seconds
        slack = configured
        if os.path.lexists(run_dir / TIMING_FILE):
            where = TIMING_FILE
            total = decode_artifact(read_artifact(run_dir / where), artifact=TIMING_FILE)
            if not isinstance(total, dict):
                raise ValueError
            slack = total["wall_seconds"] - sum(durations.values())
        elapsed = 0.0
        # Timing records round to milliseconds. The grants keep full precision.
        tolerance = (len(sessions) + 1) * 0.001
        for attempt, document in sessions:
            where = (attempt / "invocation.json").relative_to(run_dir).as_posix()
            seconds = document.get("timeout_seconds") if isinstance(document, dict) else None
            if (attempt.parent != run_dir / "sessions" / owner or attempt.name not in shares
                    or seconds is None or type(seconds) not in (int, float)
                    or not 0 < seconds <= configured
                    or (attempt.name == "attempt-0001" and count == 1 and seconds != configured)):
                raise ValueError
            remaining = seconds * shares[attempt.name]
            available = configured - elapsed
            if not available - slack - tolerance <= remaining <= available + tolerance:
                raise ValueError
            elapsed += durations[attempt]
    except (ReplayError, OSError, ValueError, TypeError, KeyError, OverflowError):
        return (AuditIssue("session_timeout_unrecorded", where, "invalid"),)
    return ()


def _session_timeout_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind a configured session timeout to the bound each session recorded it ran under.

    Runs whose configuration sets no timeout are not audited: their sessions ran under the
    runtime's own bound (600 seconds, or an evaluator's --timeout-seconds), as before.
    """
    models = config_data.get("models") if isinstance(config_data, dict) else None
    configured = models.get("session_timeout_seconds") if isinstance(models, dict) else None
    if configured is None:
        return ()
    if type(configured) not in (int, float):
        return (AuditIssue("session_timeout_unrecorded", "config.json", "invalid"),)
    inspection = config_data.get("inspection") if isinstance(config_data, dict) else None
    if isinstance(inspection, dict) and inspection.get("batch_lines") is not None:
        return _batch_timeout_issues(run_dir, config_data, configured)
    issues = []
    for attempt, document in _invocations(_session_records(run_dir)):
        recorded = document.get("timeout_seconds") if isinstance(document, dict) else None
        if type(recorded) not in (int, float) or recorded != configured:
            issues.append(AuditIssue(
                "session_timeout_unrecorded",
                attempt.relative_to(run_dir).as_posix() + "/invocation.json", "invalid"))
    return tuple(issues)


def _deadline_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Reconcile the control decision, checkpoint and the single final answer."""
    from scrutare.engine.deadline import (
        FINAL_PROMPT,
        SOFT_DEADLINE,
        checkpoint,
        final_answer,
        final_argv,
    )
    from scrutare.engine.session_output import constrained_turns, findings_schema
    from scrutare.findings.models import finding_wire

    models = config_data.get("models") if isinstance(config_data, dict) else None
    limits = ("session_wrapup_seconds", "session_wrapup_turns", "enforce_wrapup_seconds")
    configured = isinstance(models, dict) and any(models.get(k) is not None for k in limits)
    config = None
    if configured:
        try:
            config = parse_config(json.dumps(config_data))
        except (ConfigError, ValueError, TypeError):
            return (AuditIssue("deadline_config_invalid", "config.json", "invalid"),)
    issues = []
    for attempt, invocation in _invocations(_session_records(run_dir)):
        where = attempt.relative_to(run_dir).as_posix()
        has_files = any(os.path.lexists(attempt / name) for name in (
            "deadline.json", "deadline.stdout.jsonl", "deadline-session.json",
            "deadline.prompt.txt", "deadline.stderr.txt"))
        if (not configured and not has_files and
                not (isinstance(invocation, dict) and any(k in invocation for k in limits))):
            continue
        try:
            if not isinstance(invocation, dict):
                raise ValueError
            expected = None
            turn_limit = None
            if config is not None and "purpose" not in invocation:
                expected = config.models.wrapup_after(invocation["timeout_seconds"])
                turn_limit = config.models.read_turn_limit
            turns = invocation.get("session_wrapup_turns")
            enforced = (expected is not None and config is not None
                        and config.models.enforce_wrapup_seconds)
            if (invocation.get("session_wrapup_seconds") != expected or turns != turn_limit
                    or invocation.get("enforce_wrapup_seconds", False) is not enforced
                    or (turns is not None and type(turns) is not int)):
                raise ValueError
            enabled = expected is not None or turn_limit is not None
            if not enabled and not has_files:
                continue
            result = decode_artifact(read_artifact(attempt / "result.json"), artifact="result.json")
            if not isinstance(result, dict):
                raise ValueError
            timed = result.get("reason") == SOFT_DEADLINE
            if not has_files and "deadline" not in result and not timed:
                continue
            if (config is None or not enabled or not has_files
                    or os.path.lexists(attempt / "correction.stdout.jsonl")):
                raise ValueError
            record = result["deadline"]
            request = decode_artifact(read_artifact(attempt / "deadline.json"),
                                      artifact="deadline.json")
            argv = invocation["argv"]
            namespace = result["artifact_directory"]
            elapsed = record["elapsed_seconds"]
            if (not isinstance(request, dict) or not isinstance(argv, list)
                    or not isinstance(namespace, str) or not isinstance(record, dict)
                    or type(elapsed) not in (int, float)
                    or not 0 <= elapsed < invocation["timeout_seconds"]
                    or request.get("elapsed_seconds") != elapsed
                    or request.get("prompt_sha256") != sha256(FINAL_PROMPT.encode()).hexdigest()
                    or request.get("argv") != final_argv(argv, Path(namespace))
                    or _flag(argv, "--tools") != "read"
                    or _flag(argv, "--session") != str(Path(namespace) / "session.json")
                    or _flag(argv, "--schema") != str(Path(namespace) / "findings.schema.json")
                    or "--resume" in _names(argv)
                    or ("--prompt-file" in argv and read_artifact(
                        attempt / "deadline.prompt.txt") != FINAL_PROMPT.encode())):
                raise ValueError
            # Time-only captures from earlier versions recorded no trigger.
            trigger = record.get("trigger", "seconds" if turn_limit is None else None)
            if (request.get("trigger") != record.get("trigger")
                    or trigger != ("seconds" if expected is not None and elapsed >= expected
                                   else "turns")
                    or (trigger == "turns" and turn_limit is None)):
                raise ValueError
            schema = findings_schema(evidence_version=2 if config.findings.evidence == "v2" else 1,
                                     failure_path=config.verdict.require_failure_path)
            if decode_artifact(read_artifact(attempt / "findings.schema.json"),
                               artifact="findings.schema.json") != schema:
                raise ValueError
            original = read_artifact(attempt / "stdout.jsonl")
            recorded_root = Path(str(_flag(argv, "--root")))
            limit = invocation["invocation_limit"]
            first = checkpoint(original, read_artifact(attempt / "session.json"),
                               root=recorded_root, limit=limit, version=invocation["nare_version"],
                               contract=invocation["contract"],
                               turn_limit=turn_limit if trigger == "turns" else None)
            if not timed:
                # A hard timeout or failed final answer cannot contribute findings.
                if result["status"] != "failed" or result["findings"]:
                    raise ValueError
                continue
            stdout = read_artifact(attempt / "deadline.stdout.jsonl")
            constrained_turns(stdout, invocation["rail"].get("structured_output"))
            decoded = final_answer(
                stdout, read_artifact(attempt / "deadline-session.json"),
                first=first, original=original, config=config, persona=invocation["persona"],
                namespace=namespace, root=run_dir / "review-inputs", recorded_root=recorded_root,
                exit_code=record["exit_code"])
            required = {
                "status": "partial", "output_available": True, "accounting_complete": False,
                "nare_status": decoded.status, "stop_reason": decoded.stop_reason,
                "session_id": decoded.session_id, "exit_code": decoded.exit_code,
                "persona": invocation["persona"], "invocation_limit": limit,
                "overshoot_tokens": max(0, decoded.usage.total - limit),
                "usage": decoded.usage.to_dict(),
                "findings": [finding_wire(f) for f in decoded.findings],
            }
            if json.dumps({k: result[k] for k in required}, sort_keys=True) != json.dumps(
                    required, sort_keys=True):
                raise ValueError
        except (ValueError, OSError, TypeError, KeyError, AttributeError, IndexError,
                RecursionError, OverflowError):
            issues.append(AuditIssue("deadline_disagrees", f"{where}/deadline.json", "invalid"))
    return tuple(issues)


def _budget_wrapup_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Bind each session's --budget-wrapup to the configured final answer turn.

    A runtime from the release that introduced the option (nare 2026.12.1) on is always sent
    it, once: the configured share on a panel discovery session without assessment, ``off``
    on every other session (``wrapup_share``). Left out, nare would apply its own default.
    Whether a session's runtime had it comes from the release the session recorded (bound
    to its retained runtime identity by the native recovery audit), never from the flag's
    own presence. An earlier runtime has no final turn and is sent none, as every earlier
    bundle shows. A bundle an earlier Scrutare recorded with a 2026.12.1 runtime sent no
    option and is reported (docs/replay.md).
    """
    from scrutare.engine.nare_session import WRAPUP_RELEASE, wrapup_share, wrapup_value

    try:
        config: ReviewConfig | None = parse_config(json.dumps(config_data))
    except (ConfigError, TypeError, ValueError, RecursionError):
        config = None
    issues = []
    for attempt, document in _invocations(_session_records(run_dir)):
        record = document if isinstance(document, dict) else {}
        expected = None if config is None else wrapup_value(
            wrapup_share(config, reanchor=record.get("purpose") == "reanchor"))
        argv, version = record.get("argv"), record.get("nare_version")
        names = _names(argv) if isinstance(argv, list) else []
        release = (tuple(map(int, version.split(".")))
                   if isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                   else None)
        if release is None:
            # No release to judge by: a flag that is there must still be the configured one.
            offered = "--budget-wrapup" in names
        else:
            offered = release >= WRAPUP_RELEASE
        if not offered:
            if "--budget-wrapup" in names:
                issues.append(AuditIssue(
                    "budget_wrapup_unrecorded",
                    attempt.relative_to(run_dir).as_posix() + "/invocation.json", "invalid"))
            continue
        if (expected is None or not isinstance(argv, list)
                or names.count("--budget-wrapup") != 1
                or _flag(argv, "--budget-wrapup") != expected):
            issues.append(AuditIssue(
                "budget_wrapup_unrecorded",
                attempt.relative_to(run_dir).as_posix() + "/invocation.json", "invalid"))
    return tuple(issues)


def _native_recovery_issues(run_dir: Path) -> tuple[AuditIssue, ...]:
    """Bind contract 3 and later recovery controls to all retained runtime identities."""
    from scrutare.engine.nare_session import modern_contract, release_contract

    issues = []
    for attempt, invocation in _invocations(_session_records(run_dir)):
        record = invocation if isinstance(invocation, dict) else {}
        argv = record.get("argv")
        version = record.get("nare_version")
        modern = (isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
                  and tuple(map(int, version.split("."))) >= (2026, 11, 33))
        expected = release_contract(version) if modern and isinstance(version, str) else None
        identities = []
        unreadable = False
        for name in ("stdout.jsonl", "session.json"):
            if not os.path.lexists(attempt / name):
                continue
            try:
                raw = read_artifact(attempt / name)
                identity = (_stream(raw)[1] if name == "stdout.jsonl"
                            else decode_artifact(raw, artifact=name))
                if not isinstance(identity, dict):
                    raise ReplayError("invalid runtime identity")
                identities.append(identity)
            except ReplayError:
                unreadable = True
        if not (modern or modern_contract(record.get("contract"))
                or isinstance(argv, list) and _flag(argv, "--contract") in ("3", "4")
                or any(modern_contract(identity.get("contract")) for identity in identities)):
            continue
        if (unreadable or not modern or type(record.get("contract")) is not int
                or record.get("contract") != expected
                or any(identity.get("contract") != expected or identity.get("nare") != version
                       for identity in identities)
                or not isinstance(argv, list) or any(
                    _flag(argv, flag) != value or _names(argv).count(flag) != 1
                    for flag, value in (("--contract", str(expected)),
                                        ("--max-cutoffs", _recorded_cutoffs(record)),
                                        ("--request-retries", _recorded_retries(record)),
                                        ("--max-corrections", _recorded_corrections(record))))):
            issues.append(AuditIssue("native_recovery_policy_invalid",
                                     str(attempt.relative_to(run_dir) / "invocation.json"),
                                     "invalid"))
    return tuple(issues)


def _citation_correction_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    return _answer_correction_issues(run_dir, config_data)


def _protocol_correction_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    return _answer_correction_issues(run_dir, config_data, protocol=True)


def _answer_correction_issues(run_dir: Path, config_data: object, *,
                             protocol: bool = False, trace: bool = False) -> tuple[AuditIssue, ...]:
    """Recompute each discovery session's citation correction from its retained evidence.

    Whether a correction was owed, which defects it named, its prompt, schema and argv, and
    what the corrected answer became all follow from the first stream and saved session,
    the retained review inputs, and the correction stream and saved session, reconciled as
    the runtime reconciles them. Runs that never opted in and carry no record are not
    audited, so earlier bundles replay as before.
    """
    from scrutare.engine.deadline import TRACE_TIMEOUT
    from scrutare.engine.session_output import (
        _decode_evidence,
        _findings,
        findings_schema,
        interrupted_trace,
    )
    from scrutare.findings.citation_correction import (
        apply_citation_correction,
        citation_correction_prompt,
        citation_correction_schema,
        citation_defects,
    )
    from scrutare.findings.evidence import CitationValidationError
    from scrutare.findings.models import finding_wire
    from scrutare.findings.protocol_correction import (
        protocol_context,
        protocol_correction_prompt,
        protocol_defects,
        same_json,
    )
    from scrutare.findings.trace_correction import (
        match_trace_lines,
        trace_defects,
        trace_repair_request,
    )

    key = ("trace_correction" if trace else
           "protocol_correction" if protocol else "citation_correction")
    stem = key.replace("_", "-")
    attempts = _session_records(run_dir)
    names = (stem + ".json", "correction.stdout.jsonl")

    def document(path: Path) -> object:
        try:
            return decode_artifact(read_artifact(path), artifact=path.name)
        except ReplayError:
            return None

    def raw(path: Path) -> bytes | None:
        try:
            return read_artifact(path)
        except ReplayError:
            return None

    def has_record(attempt: Path) -> bool:
        result = document(attempt / "result.json")
        if isinstance(result, dict) and any(name in result for name in (
                "citation_correction", "protocol_correction", "trace_correction")):
            return key in result or os.path.lexists(attempt / (stem + ".json"))
        if trace:
            return os.path.lexists(attempt / (stem + ".json"))
        return (any(os.path.lexists(attempt / name) for name in names)
                or (isinstance(result, dict) and key in result))

    try:
        config = parse_config(json.dumps(config_data))
        opted_in: bool | None = (config.findings.trace_correction if trace
                                 else config.findings.protocol_correction if protocol
                                 else config.findings.citation_correction
                                 and not config.findings.protocol_correction)
    except (ConfigError, TypeError, ValueError):
        opted_in = None
    if not opted_in:
        recorded = [attempt for attempt in attempts if has_record(attempt)]
        if opted_in is None and recorded:
            return (AuditIssue(key + "_config_invalid", "config.json.findings",
                               "invalid"),)
        return tuple(AuditIssue(key + "_unconfigured",
                                f"{attempt.relative_to(run_dir).as_posix()}/result.json",
                                "invalid") for attempt in recorded)
    root = run_dir / "review-inputs"
    if protocol:
        try:
            from scrutare.engine.review_inputs import PreparedReviewInputs
            metadata = document(run_dir / "metadata.json")
            files = document(root / "files.json")
            if not isinstance(metadata, dict) or not isinstance(files, list):
                raise ValueError
            PreparedReviewInputs(root.absolute(), metadata["head_sha"],
                                 tuple(f["filename"] for f in files))
        except (OSError, ValueError, TypeError, KeyError):
            return (AuditIssue(key + "_disagrees", "review-inputs", "invalid"),)
    discovery_schema = findings_schema(evidence_version=2,
                                       failure_path=config.verdict.require_failure_path)
    capped = any(rail.max_output_tokens is not None for rail in
                 (config.models.default, *(r for _, r in config.models.overrides)))
    fields = ("input", "output", "cache_read", "cache_write")
    issues = []
    for attempt in attempts:
        where = attempt.relative_to(run_dir).as_posix()
        invocation = document(attempt / "invocation.json")
        outcome = document(attempt / "result.json")
        if not isinstance(invocation, dict) or not isinstance(outcome, dict):
            continue
        original_schema = document(attempt / "findings.schema.json")
        discovery = ("purpose" not in invocation and original_schema == discovery_schema)
        if protocol and isinstance(original_schema, dict):
            properties = original_schema.get("properties", {})
            discovery = ("purpose" not in invocation and (discovery or
                isinstance(properties, dict)
                and bool(set(properties) & {"assessments", "proposals"})))
        record = outcome.get(key)
        if not discovery:
            if record is not None or any(os.path.lexists(attempt / name) for name in names):
                issues.append(AuditIssue(key + "_unrecorded",
                                         f"{where}/result.json", "invalid"))
            continue
        persona, namespace = outcome.get("persona"), outcome.get("artifact_directory")
        first_argv = invocation.get("argv")
        limit, first_exit = outcome.get("invocation_limit"), outcome.get("exit_code")
        if (not isinstance(record, dict) or set(record) != set(_UNOFFERED)
                or type(record["offered"]) is not bool or type(record["defects"]) is not int
                or (record["outcome"] is None) == record["offered"]
                or (record["offered"] and record["outcome"] not in _OUTCOMES
                    and not (trace and record["outcome"] in ("retained", "timed_out")))
                or (not record["offered"] and record != _UNOFFERED)
                or not (record["exit_code"] is None or type(record["exit_code"]) is int)
                or not isinstance(persona, str) or not isinstance(namespace, str)
                or not isinstance(first_argv, list) or type(limit) is not int):
            issues.append(AuditIssue(key + "_unrecorded",
                                     f"{where}/result.json", "invalid"))
            continue
        recorded_root = _flag(first_argv, "--root")
        context = None
        if protocol:
            try:
                if not isinstance(original_schema, dict):
                    raise ValueError
                # Refused when the recorded task digest disagrees, whichever way it was given.
                context = protocol_context(original_schema, _task_prompt(attempt, invocation),
                                           failure_path=config.verdict.require_failure_path)
                if context.kind != "discovery":
                    from scrutare.findings.models import artifact_data
                    number = int(attempt.name.rsplit("-", 1)[1])
                    if context.kind == "assessment":
                        phase_name = ("assessment.json" if number == 1 else
                                      f"assessment-round-{number - 1:04d}.json")
                        phase = document(run_dir / phase_name)
                        if (not isinstance(phase, dict)
                                or phase.get("candidates") != artifact_data(context.candidates)):
                            raise ValueError("protocol correction: assessment pool disagrees")
                    else:
                        initial = document(run_dir / "assessment.json")
                        debate = document(run_dir / "debate.json")
                        if not isinstance(initial, dict) or not isinstance(debate, dict):
                            raise ValueError("protocol correction: discussion pool missing")
                        round_record = debate["rounds"][number - 3]
                        identifiers = round_record["candidate_ids"]
                        candidates = initial["candidates"]
                        expected_pool = [f for f in candidates if f["candidate_id"] in identifiers]
                        if (number < 3 or identifiers != list(context.ids)
                                or expected_pool != artifact_data(context.candidates)):
                            raise ValueError("protocol correction: discussion pool disagrees")
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                issues.append(AuditIssue(key + "_disagrees", f"{where}/invocation.json", "invalid"))
                continue


        def parse(value: object, persona: str = persona, namespace: str = namespace) -> Any:
            if context is not None:
                return context.parse(value, root, persona, namespace)
            return _findings(value, persona, evidence_version=2, expected_root=root,
                             candidate_namespace=namespace)

        # What the first stream owed, reconciled exactly as the runtime does: a finished
        # answer with budget left, not cut off, refused only for correctable defects.
        first = None
        stdout, saved = raw(attempt / "stdout.jsonl"), raw(attempt / "session.json")
        if isinstance(recorded_root, str) and stdout is not None and type(first_exit) is int:
            try:
                first = _decode_evidence(stdout, saved, exit_code=first_exit,
                                         expected_limit=limit, expected_root=Path(recorded_root))
            except (ValueError, TypeError, KeyError):
                first = None
        defects: Any = None
        refusal: dict[str, object] | None = None
        if (first is not None and first.status == "done" and first.usage.total < limit
                and not (capped and first.cut_off)
                and (not (protocol or trace)
                     or (first.nare_version == invocation.get("nare_version")
                     and first.contract == invocation.get("contract")
                     and not (first.stop_reason == "budget" and not first.partial)))):
            try:
                parsed = parse(first.output)
                if (trace and first.stop_reason == "end_turn"
                        and isinstance(outcome.get("citation_check"), dict)
                        and outcome["citation_check"].get("outcome") in ("passed", "corrected")
                        and same_json(first.output, first.saved_output)):
                    if config.findings.match_trace_lines:
                        parsed = match_trace_lines(
                            parsed, config.verdict, root,
                            match_deleted_lines=config.findings.match_deleted_lines,
                            match_deleted_blocks=config.findings.match_deleted_blocks,
                            match_off_patch_lines=config.findings.match_off_patch_lines)
                        if (not record["offered"] and outcome.get("status") != "failed"
                                and not same_json(outcome.get("findings"),
                                                  [finding_wire(f) for f in parsed])):
                            issues.append(AuditIssue(key + "_disagrees",
                                                     f"{where}/result.json", "invalid"))
                    defects = trace_defects(parsed, config.verdict) or None
                    if defects:
                        refusal = {"reason": "insufficient_evidence", "citation_reason": None}
            except CitationValidationError as error:
                refusal = {"reason": "citation_validation", "citation_reason": error.reason}
            except (ValueError, TypeError, KeyError):
                refusal = {"reason": "protocol", "citation_reason": None}
            if refusal is not None and not trace:
                if context is not None:
                    if json.dumps(first.output, sort_keys=True) == json.dumps(
                            first.saved_output, sort_keys=True):
                        defects = protocol_defects(first.output, root, context)
                else:
                    defects = citation_defects(first.output, root, parse=parse)
        if not record["offered"]:
            if defects is not None or any(os.path.lexists(attempt / name) for name in names):
                issues.append(AuditIssue(key + "_disagrees",
                                         f"{where}/result.json", "invalid"))
            continue
        if defects is None or first is None or record["defects"] != len(defects):
            issues.append(AuditIssue(key + "_disagrees",
                                     f"{where}/result.json", "invalid"))
            continue
        missing = next((name for name in (stem + ".json", stem + ".schema.json")
                        if not os.path.lexists(attempt / name)), None)
        if missing is not None:
            issues.append(AuditIssue(key + "_evidence_missing",
                                     f"{where}/{missing}", "incomplete"))
            continue
        request = document(attempt / (stem + ".json"))
        if trace:
            repair = trace_repair_request(
                defects, parsed, root, strict=config.verdict.require_statement_quotes,
                recorded_prompt=request.get("prompt") if isinstance(request, dict) else None)
            prompt, schema = repair.prompt, repair.schema
        elif context is not None:
            prompt, schema = protocol_correction_prompt(defects, context), context.schema
        else:
            prompt = citation_correction_prompt(defects)
            schema = citation_correction_schema(defects)
        # An evidence repair can only edit references to already checked sources.
        # The read/check flags apply to the original discovery schema, never the repair.
        shared = [n for n in _SHARED_FLAGS if not trace or n != "--max-corrections"]
        flags = [n for n in _names(first_argv) if not trace or n not in _CHECK_FLAGS]
        argv = request.get("argv") if isinstance(request, dict) else None
        cap = config.findings.trace_correction_timeout_seconds if trace else None
        valid = (isinstance(request, dict) and isinstance(argv, list)
                 and same_json(request.get("timeout_seconds"), cap)
                 and same_json(request.get("defects"), [defect.to_dict() for defect in defects])
                 and request.get("refusal") == refusal and request.get("prompt") == prompt
                 and request.get("prompt_sha256") == sha256(prompt.encode()).hexdigest()
                 and request.get("max_turns") == 1 and request.get("invocation_limit") == limit
                 # The prompt in argv, or in the attempt's own file with exactly these bytes.
                 and (argv[:3] == [first_argv[0], "run", prompt]
                      if "--prompt-file" not in _names(argv) else
                      argv[:3] == [first_argv[0], "run", "--prompt-file"]
                      and _own_file(argv, "--prompt-file", stem + ".prompt.txt")
                      and raw(attempt / (stem + ".prompt.txt")) == prompt.encode("utf-8"))
                 and _flag(argv, "--tools") == "none" and _flag(argv, "--max-turns") == "1"
                 and all(_flag(argv, name) == _flag(first_argv, name) for name in shared)
                 and (not trace or _flag(argv, "--max-corrections") == "1")
                 and _prefixed(argv, "--model=") == _prefixed(first_argv, "--model=")
                 and len(_prefixed(argv, "--model=")) == 1
                 # The same system prompt as the session: its text, or its retained file.
                 and _prefixed(argv, "--system=") == _prefixed(first_argv, "--system=")
                 and (len(_prefixed(argv, "--system=")) == 1
                      if "--system-file" not in _names(first_argv) else
                      not _prefixed(argv, "--system=")
                      and _own_file(argv, "--system-file", "system-prompt.txt")
                      and _flag(argv, "--system-file") == _flag(first_argv, "--system-file"))
                 and ("--stream" in argv) == ("--stream" in first_argv)
                 # Exactly the session's own flags, plus the resume: nothing added or dropped.
                 and sorted(_names(argv)) == sorted([*flags, "--resume"])
                 # The correction is one tool-free answer turn and takes no final turn.
                 and _flag(argv, "--budget-wrapup") == (
                     "off" if "--budget-wrapup" in _names(first_argv) else None)
                 and _flag(argv, "--resume") == str(Path(namespace) / "session.json")
                 and _flag(argv, "--session") == str(Path(namespace) / "correction-session.json")
                 and _flag(argv, "--schema")
                 == str(Path(namespace) / (stem + ".schema.json"))
                 and same_json(document(attempt / (stem + ".schema.json")), schema))
        if not valid:
            issues.append(AuditIssue(key + "_disagrees",
                                     f"{where}/{stem}.json", "invalid"))
            continue
        # What the correction stream supports. A turn that failed before its capture
        # existed (out of time, or an artifact write failure) has none.
        correction = raw(attempt / "correction.stdout.jsonl")
        if correction is None:
            if record["outcome"] != "failed" or record["exit_code"] is not None:
                issues.append(AuditIssue(key + "_evidence_missing",
                                         f"{where}/correction.stdout.jsonl", "incomplete"))
            elif protocol and not (
                    outcome.get("status") == "failed" and outcome.get("findings") == []
                    and outcome.get("output_available") is False
                    and outcome.get("accounting_complete") is False
                    and same_json(outcome.get("usage"), first.usage.to_dict())):
                issues.append(AuditIssue(key + "_disagrees", f"{where}/result.json", "invalid"))
            continue
        if trace and record["outcome"] == "timed_out":
            try:
                retained = interrupted_trace(first, parsed, correction)
                valid = (cap is not None and record["exit_code"] is None
                         and outcome.get("status") == "partial"
                         and outcome.get("reason") == TRACE_TIMEOUT
                         and outcome.get("accounting_complete") is False
                         and outcome.get("output_available") is True
                         and outcome.get("session_id") == first.session_id
                         and outcome.get("nare_status") == first.status
                         and outcome.get("stop_reason") == first.stop_reason
                         and same_json(outcome.get("usage"), retained.usage.to_dict())
                         and outcome.get("overshoot_tokens") == max(0, retained.usage.total - limit)
                         and same_json(outcome.get("findings"), [finding_wire(f) for f in parsed]))
            except (ValueError, TypeError, KeyError, OverflowError):
                valid = False
            if not valid:
                issues.append(AuditIssue(key + "_disagrees", f"{where}/result.json", "invalid"))
            continue
        expected, findings, rejected, usage = "failed", None, None, None
        repair_incomplete = False
        second = None
        if record["exit_code"] is not None:
            try:
                if protocol or trace:
                    from scrutare.engine.session_output import constrained_turns
                    mode = _flag(first_argv, "--structured-output")
                    if mode is not None and not isinstance(mode, str):
                        raise ValueError("protocol correction: invalid constraint mode")
                    constrained_turns(correction, mode)
                second = _decode_evidence(
                    correction, raw(attempt / "correction-session.json"),
                    exit_code=record["exit_code"], expected_limit=limit,
                    expected_root=Path(str(recorded_root)), baseline=first)
            except (ValueError, TypeError, KeyError):
                second = None
        if second is not None:
            usage = first.usage if second.status is None else second.usage
            invalid_terminal = (protocol and second.status in ("done", "blocked")
                                and second.stop_reason == "budget" and not second.partial)
            expected = "failed" if invalid_terminal else "no_answer"
            if trace and (second.status == "done" and capped and second.cut_off
                          or second.status == "error"
                          and second.stop_reason in ("max_turns", "schema_violation", "budget")):
                repair_incomplete = True
                expected, findings = "retained", [finding_wire(f) for f in parsed]
            if (not invalid_terminal and second.status == "done"
                    and not (capped and second.cut_off)):
                try:
                    if trace:
                        corrected = repair.resolve(
                            parsed, defects, second.output, second.saved_output, root,
                            strict=config.verdict.require_statement_quotes,
                            match_blank_lines=config.findings.match_blank_lines,
                            match_off_patch_lines=config.findings.match_off_patch_lines,
                            reads=first.reads if config.findings.match_corrected_lines else ())
                    elif context is not None:
                        corrected = parse(second.output)
                        parse(second.saved_output)
                    else:
                        corrected = parse(apply_citation_correction(first.output, defects,
                                                                    second.output))
                        parse(apply_citation_correction(first.saved_output, defects,
                                                        second.saved_output))
                    expected, findings = "corrected", [finding_wire(f) for f in corrected]
                except CitationValidationError:
                    expected, rejected = "refused", "citation_validation"
                except (ValueError, TypeError, KeyError):
                    expected, rejected = "refused", "protocol"
                if trace and expected == "refused":
                    expected, findings = "retained", [finding_wire(f) for f in parsed]
        status, reason = outcome.get("status"), outcome.get("reason")
        recorded_usage = outcome.get("usage")
        same_usage = (usage is not None and isinstance(recorded_usage, dict)
                      and all(recorded_usage.get(f) == getattr(usage, f) for f in fields))
        if (protocol or trace) and usage is not None:
            same_usage = same_json(recorded_usage, usage.to_dict())
        if record["outcome"] in ("corrected", "retained"):
            valid = (expected == record["outcome"] and status in ("complete", "partial")
                     and outcome.get("findings") == findings and same_usage)
            if protocol or trace:
                valid = (valid and second is not None and usage is not None
                         and status == ("partial" if repair_incomplete or second.partial
                                        else "complete")
                         and reason == ("stopped_early" if repair_incomplete else
                                        "budget" if second.partial else "done")
                         and type(outcome.get("overshoot_tokens")) is int
                         and outcome.get("overshoot_tokens") == max(0, usage.total - limit)
                         and outcome.get("accounting_complete") is (
                             second.status != "error" or second.stop_reason == "budget"
                             or trace and second.stop_reason == "max_turns"
                             and first.turns is not None and second.turns == first.turns + 2)
                         and outcome.get("output_available") is True
                         and outcome.get("nare_status") == second.status
                         and outcome.get("stop_reason") == second.stop_reason
                         and outcome.get("session_id") == second.session_id
                         and same_json(outcome.get("findings"), findings))
        elif record["outcome"] == "refused":
            valid = (expected == "refused" and status == "failed" and reason == rejected
                     and outcome.get("findings") == [] and same_usage)
        elif record["outcome"] == "no_answer":
            valid = (expected == "no_answer" and status == "failed"
                     and reason == ("protocol" if trace else (refusal or {}).get("reason"))
                     and outcome.get("findings") == []
                     and same_usage)
        else:
            # The session's own handling decided it (timeout, cancellation, inconsistent
            # evidence), or a usable correction was answered and the session's later checks
            # (changed inputs, artifacts) failed it; it never used an answer.
            valid = (status == "failed" and outcome.get("findings") == []
                     and (expected == "failed" or reason in ("inputs", "artifacts")))
        if not valid:
            issues.append(AuditIssue(key + "_disagrees", f"{where}/result.json",
                                     "invalid"))
    return tuple(issues)


def _structured_output_issues(run_dir: Path, config_data: object) -> tuple[AuditIssue, ...]:
    """Check that each session recorded exactly the constraint its configured rail asked for.

    Runs that never opted in and whose sessions never recorded a constraint are not audited,
    so earlier bundles replay as before.
    """
    attempts = _session_records(run_dir)
    invocations = _invocations(attempts)

    def recorded(document: object) -> bool:
        if not isinstance(document, dict):
            return False
        rail, argv = document.get("rail"), document.get("argv")
        return ((isinstance(rail, dict) and "structured_output" in rail)
                or (isinstance(argv, list) and "--structured-output" in argv))

    opted_in = _opted_in(config_data)
    if not opted_in and not any(recorded(document) for _, document in invocations):
        return ()
    if opted_in and not attempts:
        return (AuditIssue("structured_output_evidence_missing", "sessions", "incomplete"),)
    try:
        config = parse_config(json.dumps(config_data))
    except (ConfigError, TypeError, ValueError):
        return (AuditIssue("structured_output_config_invalid", "config.json.models", "invalid"),)
    def key(rail: Any) -> tuple[object, ...]:
        return (rail.provider, rail.model, rail.base_url, rail.structured_output)

    configured = {key(rail)
                  for rail in (config.models.default, *(r for _, r in config.models.overrides))}
    # Configured personas use their own rail; reserved executors (assessor, chair) never
    # share a configured name and may use any configured rail.
    personas = {p if isinstance(p, str) else p.name for p in config.personas}
    issues = []
    for attempt, document in invocations:
        where = attempt.relative_to(run_dir).as_posix()
        try:
            if not isinstance(document, dict):
                raise ValueError
            rail, argv = document["rail"], document["argv"]
            if not isinstance(rail, dict) or not isinstance(argv, list):
                raise ValueError
            mode = rail.get("structured_output")
            recorded_rail = (rail.get("provider"), rail.get("model"), rail.get("base_url"), mode)
            persona = document.get("persona")
            if (("structured_output" in rail and mode not in STRUCTURED_OUTPUT_MODES)
                    or recorded_rail not in (
                        {key(config.models.for_persona(persona))} if persona in personas
                        else configured)):
                raise ValueError
            flags = [index for index, value in enumerate(argv) if value == "--structured-output"]
            if (len(flags) != (mode is not None)
                    or any(argv[index + 1:index + 2] != [mode] for index in flags)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            issues.append(AuditIssue("structured_output_unrecorded",
                                     f"{where}/invocation.json", "invalid"))
            continue
        # A launched session always writes its result, even when cancelled.
        if not os.path.lexists(attempt / "result.json"):
            issues.append(AuditIssue("structured_output_evidence_missing",
                                     f"{where}/result.json", "incomplete"))
            continue
        try:
            outcome = decode_artifact(read_artifact(attempt / "result.json"),
                                      artifact="result.json")
        except ReplayError:
            outcome = None
        record = outcome.get("structured_output") if isinstance(outcome, dict) else None
        count = record.get("constrained_turns") if isinstance(record, dict) else None
        finished = isinstance(outcome, dict) and outcome.get("status") in ("complete", "partial")
        valid = (record is None and isinstance(outcome, dict)
                 and "structured_output" not in outcome) if mode is None else (
            isinstance(record, dict) and set(record) == {"mode", "constrained_turns"}
            and record["mode"] == mode
            and (count is None or (type(count) is int and count >= 0))
            and not (finished and count is None))
        if valid and mode is not None:
            from scrutare.engine.session_output import constrained_turns
            try:
                retained = constrained_turns(read_artifact(attempt / "stdout.jsonl"), mode,
                                             strict=False)
            except ReplayError:
                retained = None
            if retained is None and count is not None:
                # A counted session started, so its event stream was captured.
                issues.append(AuditIssue("structured_output_evidence_missing",
                                         f"{where}/stdout.jsonl", "incomplete"))
                continue
            # No count means the session never started, so no constrained turn was recorded.
            valid = retained is None or retained == (count or 0)
        if not valid:
            issues.append(AuditIssue("structured_output_result_disagrees",
                                     f"{where}/result.json", "invalid"))
    return tuple(issues)


def _panel_fallback(run_dir: Path, degradation: Degradation, persona: str,
                    outcome: dict[str, Any]) -> None:
    """The published record must state this fallback, with complete exact accounting."""
    panel = decode_artifact(read_artifact(run_dir / "panel.json"), artifact="panel.json")
    ledger = panel.get("ledger") if isinstance(panel, dict) else None
    if (not isinstance(panel, dict) or not isinstance(ledger, dict)
            or ledger.get("accounting_complete") is not True
            or panel.get("status") != "partial"
            or panel.get("reason") != "assessment_overrun_fallback"
            or panel.get("degraded") != degradation.to_dict()):
        raise ValueError("fallback: published record disagrees")
    personas = ledger.get("personas")
    usage = outcome.get("usage")
    entry = next((p for p in personas if isinstance(p, dict) and p.get("persona") == persona),
                 None) if isinstance(personas, list) else None
    if (not isinstance(entry, dict) or not isinstance(usage, dict)
            or entry.get("usage") != usage):
        raise ValueError("fallback: assessor accounting disagrees")


class _Fallback(Exception):
    """The validated assessor fallback replaces assessment rows by the candidates."""


def _captured_grouping(run_dir: Path) -> Grouping:
    """The grouping the saved verdict records; its absence means the original exact rule.

    An unreadable verdict reads as exact here: parsing it later reports the real problem.
    """
    try:
        document = decode_artifact(read_artifact(run_dir / "verdict.json"),
                                   artifact="verdict.json")
    except ReplayError:
        return "exact"
    if isinstance(document, dict) and document.get("grouping") in GROUPINGS[1:]:
        return cast(Grouping, document["grouping"])
    return "exact"


def _assessment_fallback(run_dir: Path, config: ReviewConfig, assessment: dict[str, Any],
                         originals: tuple[Finding, ...],
                         findings: tuple[MergedFinding, ...],
                         grouping: Grouping = "exact") -> Degradation:
    """Accept a recorded assessor fallback only from a measured, exactly accounted overrun."""
    from scrutare.engine.discussion import equivalent_groups
    from scrutare.engine.overrun import artifact_status, native_overrun, phase_degradation
    from scrutare.findings.dedupe import dedupe_findings

    outcome = assessment.get("outcome")
    tokens = config.findings.assessment.tokens
    if (not isinstance(outcome, dict) or outcome.get("allocated_tokens") != tokens
            or assessment.get("status") != artifact_status(outcome)
            or assessment.get("assessments") != []):
        raise ValueError("assessment: fallback needs the admitted assessor outcome")
    persona = outcome.get("persona")
    if not isinstance(persona, str) or "/" in persona:
        raise ValueError("assessment: fallback needs the assessor identity")
    native_overrun(run_dir / "sessions" / persona / "attempt-0001", outcome)
    degradation = phase_degradation("assessment", (outcome,), round_number=None,
                                    allowance=tokens)
    if degradation is None:
        raise ValueError("assessment: fallback needs a measured overrun")
    grouped = (equivalent_groups(originals) if config.findings.discussion.enabled
               else dedupe_findings(originals, grouping=grouping))
    if findings != grouped:
        raise ValueError("assessment: fallback must keep every anchor-validated finding")
    _panel_fallback(run_dir, degradation, persona, outcome)
    if config.findings.discussion.enabled:
        trace = decode_artifact(read_artifact(run_dir / "debate.json"), artifact="debate.json")
        if (not isinstance(trace, dict) or trace.get("kind") != "focused_evidence_discussion"
                or trace.get("status") != "partial" or trace.get("rounds") != []
                or trace.get("final_assessments") != []
                or trace.get("degraded") != degradation.to_dict()):
            raise ValueError("assessment: fallback trace disagrees")
    return degradation


def _artifact_checks(run_dir: Path, config_data: object
                     ) -> tuple[tuple[MergedFinding, ...], tuple[AuditIssue, ...]]:
    """The artifact check's findings, rebuilt from the capture and its recorded patterns.

    A run without the record had no check (it was off, or predates it), so no findings.
    """
    from scrutare.engine.artifact_check import (
        ARTIFACT_CHECK_FILE,
        ArtifactCheckError,
        verify_artifact_check,
    )
    record = run_dir / ARTIFACT_CHECK_FILE
    inspection = config_data.get("inspection") if isinstance(config_data, dict) else None
    if (not record.exists() and not record.is_symlink()
            and not (isinstance(inspection, dict) and inspection.get("targeted"))):
        return (), ()
    try:
        config = parse_config(json.dumps(config_data))
    except ConfigError:
        return (), (AuditIssue("artifact_check_unverifiable", "artifact-check.json",
                               "incomplete"),)
    try:
        return verify_artifact_check(run_dir, config), ()
    except ArtifactCheckError:
        return (), (AuditIssue("artifact_check_disagrees", "artifact-check.json",
                               "incomplete"),)


def _dropped_blockers(run_dir: Path, policy: CapturedPolicy,
                      findings: tuple[MergedFinding, ...], grouping: Grouping, *,
                      match_reanchored_lines: bool) -> int:
    """Rebuild the anchor decision from the original wave and the correction attempts."""
    from scrutare.engine.deadline import RETAINED_DEADLINES
    from scrutare.engine.reanchor import make_reanchor_requests, parse_reanchor_output
    from scrutare.engine.session_output import _decode_evidence
    from scrutare.findings.anchors import parse_diff
    from scrutare.findings.dedupe import dedupe_findings
    from scrutare.findings.models import artifact_data, finding_wire, parse_finding
    from scrutare.findings.verification import ReanchorCorrection, check_anchors, finish_reanchor

    def record(path: Path) -> dict[str, Any]:
        value = decode_artifact(read_artifact(path), artifact=path.name)
        if not isinstance(value, dict):
            raise ValueError
        return value

    if not (policy.settings.escalate_dropped_blockers or match_reanchored_lines):
        return 0
    if (not findings and os.path.lexists(run_dir / "noop.json")
            and not os.path.lexists(run_dir / "panel.json") and not _session_records(run_dir)):
        return 0
    try:
        panel = record(run_dir / "panel.json")
        wave = record(run_dir / "fanout.json")["result"]
        if panel["strategy"] != "panel" or wave != panel["initial"]["result"]:
            raise ValueError
        originals = []
        for outcome in wave["outcomes"]:
            timed = outcome["status"] == "partial" and outcome["reason"] in RETAINED_DEADLINES
            if (outcome["status"] not in ("complete", "partial") or not outcome["output_available"]
                    or not (outcome["accounting_complete"] or timed)):
                continue
            for item in outcome["findings"]:
                if item["persona"] != outcome["persona"]:
                    raise ValueError
                originals.append(parse_finding(
                    {k: v for k, v in item.items() if k != "persona"},
                    persona=outcome["persona"], evidence_version=2, artifact=True))
        diff = read_artifact(run_dir / "review-inputs" / "diff.patch")
        check = check_anchors(originals, parse_diff(diff))
        attempts = {p.parent.name: p for p in _session_records(run_dir)
                    if p.name == "attempt-0002"}
        if set(attempts) != {f.persona for f in check.reanchor_requests}:
            raise ValueError
        corrections: list[ReanchorCorrection] = []
        for entry in panel["corrections"]:
            result = entry["result"]
            persona = result["persona"]
            path = attempts.pop(persona)
            attempt = record(path / "result.json")
            requests = make_reanchor_requests(tuple(
                f for f in check.reanchor_requests if f.persona == persona))
            if (attempt["purpose"] != "reanchor" or attempt["requests"] != entry["requests"]
                    or attempt["requests"] != artifact_data(requests)
                    or any(attempt[k] != v for k, v in result.items())):
                raise ValueError
            if not attempt["output_available"]:
                if attempt["corrections"]:
                    raise ValueError
                continue
            # Summary rows omit v2 evidence. Bind the actual request IDs to the
            # complete original claims, including visually identical comments.
            invocation = record(path / "invocation.json")
            root = _flag(invocation["argv"], "--root")
            if not isinstance(root, str):
                raise ValueError
            evidence = _decode_evidence(
                read_artifact(path / "stdout.jsonl"), read_artifact(path / "session.json"),
                exit_code=attempt["exit_code"], expected_limit=invocation["invocation_limit"],
                expected_root=Path(root))
            parsed = parse_reanchor_output(evidence.output, requests)
            for item, correction in zip(attempt["corrections"], parsed, strict=True):
                original = finding_wire(correction.original)
                del original["candidate_id"], original["evidence"]
                if item != {"original": original, "anchor": artifact_data(correction.anchor)}:
                    raise ValueError
            corrections.extend(parsed)
        verified = finish_reanchor(
            check, corrections, trace_policy=policy.settings if match_reanchored_lines else None,
            root=run_dir / "review-inputs")
        if (attempts or artifact_data(verified) != panel["verification"]
                or dedupe_findings(verified.accepted, grouping=grouping) != findings):
            raise ValueError
        return verified.dropped_blockers(policy.settings)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ReplayError("panel: captured anchor decisions disagree") from None


def replay_run(run_dir: Path) -> ReplayResult:
    """Recompute captured findings with captured policy, never executing the review."""
    findings_data = decode_artifact(
        read_artifact(run_dir / "findings.json"), artifact="findings.json",
    )
    config_data = decode_artifact(read_artifact(run_dir / "config.json"), artifact="config.json")
    evidence_version = 1
    if isinstance(config_data, dict) and "findings" in config_data:
        try:
            config = parse_config(json.dumps(config_data))
        except ConfigError:
            raise ReplayError("config.findings: invalid captured evidence contract") from None
        evidence_version = 2 if config.findings.evidence == "v2" else 1
    policy = parse_policy(config_data)
    grouping = _captured_grouping(run_dir)
    findings, findings_issues = parse_findings(findings_data, evidence_version=evidence_version,
                                               grouping=grouping)
    if evidence_version == 2:
        from scrutare.findings.dedupe import dedupe_findings
        from scrutare.findings.evidence import validate_evidence
        try:
            checked = tuple(validate_evidence(source, run_dir / "review-inputs")
                            for group in findings for source in group.sources)
            if tuple(source for group in findings for source in group.sources) != checked:
                raise ValueError
            if config.findings.discussion.enabled:
                from scrutare.engine.discussion import equivalent_groups
                grouped = equivalent_groups(checked)
                if findings != grouped:
                    raise ValueError
                findings = grouped
            else:
                findings = dedupe_findings(checked, grouping=grouping)
        except (OSError, ValueError, TypeError, KeyError):
            raise ReplayError("findings: captured citation validation disagrees") from None
    issues = (findings_issues + _yaml_issues(run_dir, policy) + _context_issues(run_dir, policy)
              + _structured_output_issues(run_dir, config_data)
              + _max_output_tokens_issues(run_dir, config_data)
              + _proxy_num_retries_issues(run_dir, config_data)
              + _rail_option_issues(run_dir, config_data)
              + _session_timeout_issues(run_dir, config_data)
              + _deadline_issues(run_dir, config_data)
              + _capacity_issues(run_dir, config_data)
              + _timing_issues(run_dir)
              + _native_recovery_issues(run_dir)
              + _budget_wrapup_issues(run_dir, config_data)
              + _citation_check_issues(run_dir, config_data)
              + _prompt_input_issues(run_dir)
              + _citation_correction_issues(run_dir, config_data)
              + _protocol_correction_issues(run_dir, config_data)
              + _answer_correction_issues(run_dir, config_data, trace=True))
    posting = inspect_posting(run_dir)
    posted_sha256 = posting.verdict_sha256
    raw = None
    try:
        raw = read_artifact(run_dir / "verdict.json")
        saved = parse_saved_verdict(raw, evidence_version=evidence_version)
        _verify_batch_coverage(run_dir, config_data, saved)
    except ReplayError:
        return ReplayResult(None, None, None, sha256(raw).hexdigest() if raw is not None else None,
                            posted_sha256, posting, (), issues + (
                                AuditIssue("saved_verdict_unavailable", "verdict.json",
                                           "incomplete"),
                            ), policy.default_strategy)
    saved_sha256 = sha256(saved.raw).hexdigest()
    try:
        exhaustion = validate_exhaustion(saved, policy)
    except ReplayError:
        return ReplayResult(None, None, None, saved_sha256, posted_sha256, posting, (), issues + (
            AuditIssue("exhaustion_config_disagrees", "verdict.exhaustion", "incomplete"),
        ), policy.default_strategy)
    unresolved: tuple[str, ...] = ()
    degradation = None
    checks, check_issues = _artifact_checks(run_dir, config_data)
    issues += check_issues
    if isinstance(config_data, dict) and "findings" in config_data:
        config = parse_config(json.dumps(config_data))
        # When discovery produced no model answer, only the independently
        # reproduced file checks can stand. No assessor was invoked.
        checks_only = (saved.none_finished and not findings and checks
                       and not os.path.lexists(run_dir / "assessment.json"))
        if config.findings.assessment.enabled and not checks_only:
            from scrutare.engine.assessment import AssessmentResult, parse_assessments
            from scrutare.findings.models import finding_from_artifact
            try:
                assessment = decode_artifact(read_artifact(run_dir / "assessment.json"),
                                             artifact="assessment.json")
                # Only the opt-in policy may replace a complete assessment by a fallback.
                fallback = (isinstance(assessment, dict)
                            and assessment.get("status") != "complete"
                            and config.findings.assessment.overrun == "fallback")
                if (not isinstance(assessment, dict)
                        or assessment.get("schema_version") != 1
                        or assessment.get("kind") != "model_based_not_formal_proof"
                        or (assessment.get("status") != "complete" and not fallback)
                        or type(assessment.get("attempt_limit")) is not int
                        or assessment["attempt_limit"] != 1
                        or assessment.get("allocation_tokens") != config.findings.assessment.tokens
                        or not isinstance(assessment.get("candidates"), list)):
                    raise ValueError
                originals = tuple(finding_from_artifact(item, evidence_version=2)
                                  for item in assessment["candidates"])
                outcome = assessment.get("outcome")
                if fallback:
                    degradation = _assessment_fallback(run_dir, config, assessment, originals,
                                                       findings, grouping)
                elif originals and (not isinstance(outcome, dict)
                                  or outcome.get("status") != "complete"
                                  or outcome.get("accounting_complete") is not True
                                  or outcome.get("output_available") is not True
                                  or outcome.get("allocated_tokens")
                                  != config.findings.assessment.tokens):
                    raise ValueError
                for original in originals:
                    if validate_evidence(original, run_dir / "review-inputs") != original:
                        raise ValueError
                if fallback:
                    raise _Fallback
                rows = parse_assessments({"assessments": assessment["assessments"]}, originals,
                                         run_dir / "review-inputs", artifact=True)
                if config.findings.discussion.enabled:
                    from scrutare.replay.discussion import replay_discussion
                    rows, degradation = replay_discussion(run_dir, config, rows, exhaustion)
                result = AssessmentResult("complete", rows)
                sources = tuple(source for group in findings for source in group.sources)
                from scrutare.engine.discussion import equivalent_groups
                groups = (equivalent_groups(result.retained) if config.findings.discussion.enabled
                          else dedupe_findings(result.retained, grouping=grouping))
                if sources != tuple(source for group in groups
                                    for source in group.sources):
                    raise ValueError
                unresolved = result.unresolved_blocking(config.verdict.blocking_categories)
            except _Fallback:
                pass
            except (OSError, ValueError, TypeError, KeyError):
                raise ReplayError("assessment: captured policy or evidence disagrees") from None
    dropped = 0 if saved.none_finished else _dropped_blockers(
        run_dir, policy, findings, grouping,
        match_reanchored_lines=evidence_version == 2 and config.findings.match_reanchored_lines)
    verdict = derive_verdict(findings, policy.settings, exhaustion=exhaustion,
                             evidence_version=evidence_version, unresolved_candidates=unresolved,
                             degradation=degradation, missing=saved.missing,
                             none_finished=saved.none_finished, dropped_blockers=dropped,
                             grouping=grouping, checks=checks)
    candidate_bytes = verdict.to_bytes()
    identical = saved.raw == candidate_bytes
    differences = diff_verdicts(saved.document, verdict.to_dict())
    if not identical and not differences:
        differences = (ReplayDifference("verdict.encoding", "encoding", saved_sha256,
                                        sha256(candidate_bytes).hexdigest()),)
    posted_identical = (
        sha256(candidate_bytes).hexdigest() == posted_sha256 if posted_sha256 is not None else None
    )
    return ReplayResult(verdict, identical, posted_identical, saved_sha256, posted_sha256,
                        posting, differences, issues, policy.default_strategy)
