"""Contract 1 and 2 runtimes, and the advertised structured-output capability."""

import asyncio
import json

import pytest
from test_nare_session import (
    contract3_capability,
    executable,
    flag_map,
    module,
    run,
    running_executable,
    setup,
)
from test_review_inputs import capture as capture

from scrutare.engine.session_models import NareCapability, NareRuntime

STRUCTURED = {"flag": "--structured-output", "modes": ["json_schema"], "requires": "--schema",
              "providers": ["openai"], "constrained_turns": ["schema_correction", "tool_free_run"],
              "event": "progress", "event_detail": "structured_output"}


WRAPUP = {"--budget-wrapup": {"takes_value": True, "choices": None}}


def advertised(tmp_path, *, version, contract, structured=None, extra=None):
    path = executable(tmp_path, version=version, contract=contract)
    if contract in (3, 4):
        # Every contract 3 or 4 release lists its run options; inspection refuses one that does not.
        flags = flag_map(extra=extra)
        path.write_text(path.read_text().replace(
            f'"nare": {version!r}}}', f'"nare": {version!r}, "flags": {flags!r}}}'))
        return path
    if structured is not None:
        path.write_text(path.read_text().replace(
            f'"nare": {version!r}}}',
            f'"nare": {version!r}, "structured_output": {structured!r}}}'))
    return path


def inspect(path):
    return asyncio.run(module().inspect_nare_runtime(NareRuntime(path)))


@pytest.mark.parametrize(("version", "contract"), [
    ("2026.10.0", 1), ("2026.10.6", 1), ("2026.10.7", 2), ("2026.10.12", 2)])
def test_each_contract_is_accepted_from_the_release_that_speaks_it(tmp_path, version, contract):
    capability = inspect(advertised(tmp_path, version=version, contract=contract))
    assert capability == NareCapability(version, contract)
    assert capability.structured_output == ()


@pytest.mark.parametrize(("version", "contract"), [
    ("2026.10.6", 2), ("2026.10.7", 1), ("2026.10.12", 3), ("2026.10.12", True)])
def test_a_contract_its_release_does_not_speak_is_refused(tmp_path, version, contract):
    with pytest.raises(module().SessionRuntimeError, match="^contract:"):
        inspect(advertised(tmp_path, version=version, contract=contract))


def test_the_advertised_structured_output_modes_are_read(tmp_path):
    capability = inspect(advertised(tmp_path, version="2026.10.12", contract=2,
                                    structured=STRUCTURED))
    assert capability == NareCapability("2026.10.12", 2, ("json_schema",))


@pytest.mark.parametrize("structured", [
    "json_schema", {**STRUCTURED, "modes": "json_schema"},
    {**STRUCTURED, "modes": [{"name": "json_schema"}]}, {**STRUCTURED, "providers": {}},
    {**STRUCTURED, "flag": "--other"}, {**STRUCTURED, "providers": ["anthropic"]}])
def test_a_malformed_or_foreign_structured_output_entry_is_not_a_capability(tmp_path, structured):
    # An unfamiliar shape must not break inspection for waves that never ask for the
    # constraint; a wave that asks is refused by require_structured_output instead.
    path = advertised(tmp_path, version="2026.10.12", contract=2, structured=structured)
    assert inspect(path) == NareCapability("2026.10.12", 2)


def streaming(path):
    path.write_text(path.read_text().replace(
        'a = parser.parse_args()',
        'parser.add_argument("--stream", action="store_true")\na = parser.parse_args()'))
    return path


def contract2(path):
    path.write_text(path.read_text().replace('"contract": 1', '"contract": 2')
                    .replace('"2026.10.0"', '"2026.10.12"'))
    return streaming(path)


def test_a_contract_2_session_speaks_the_inspected_contract(capture, tmp_path):
    descriptor, ledger, lease, attempt = setup(capture)
    path = contract2(running_executable(tmp_path))
    outcome = asyncio.run(module().run_persona_session(
        descriptor, __import__("scrutare.config").config.ModelRail("openai", None, "m"), lease,
        ledger=ledger, artifact_directory=attempt, runtime=NareRuntime(path, 7, 5),
        capability=NareCapability("2026.10.12", 2)))
    assert outcome.status == "complete"
    args = json.loads((attempt / "cwd" / "observed.json").read_bytes())["argv"]
    assert args[args.index("--contract") + 1] == "2"
    invocation = json.loads((attempt / "invocation.json").read_bytes())
    assert invocation["contract"] == 2 and invocation["nare_version"] == "2026.10.12"


def test_contract_1_evidence_under_a_contract_2_capability_fails(capture, tmp_path):
    descriptor, ledger, lease, attempt = setup(capture)
    path = streaming(running_executable(tmp_path))
    path.write_text(path.read_text().replace('"2026.10.0"', '"2026.10.12"'))
    outcome = asyncio.run(module().run_persona_session(
        descriptor, __import__("scrutare.config").config.ModelRail("openai", None, "m"), lease,
        ledger=ledger, artifact_directory=attempt, runtime=NareRuntime(path, 7, 5),
        capability=NareCapability("2026.10.12", 2)))
    assert outcome.status == "failed" and outcome.reason == "protocol"


def test_contract_1_sessions_are_unchanged(capture, tmp_path):
    descriptor, ledger, lease, attempt = setup(capture)
    outcome = run(descriptor, ledger, lease, attempt, running_executable(tmp_path))
    assert outcome.status == "complete"
    args = json.loads((attempt / "cwd" / "observed.json").read_bytes())["argv"]
    assert args[args.index("--contract") + 1] == "1"


@pytest.mark.parametrize("version", ["2026.11.33", "2026.11.80"])
def test_contract_3_is_accepted_from_its_first_release(tmp_path, version):
    assert inspect(advertised(tmp_path, version=version, contract=3)) == contract3_capability(
        version=version)


@pytest.mark.parametrize(("version", "contract"), [
    ("2026.11.32", 3), ("2026.11.33", 2), ("2026.11.80", 4)])
def test_contract_3_boundary_and_unknown_contract_fail_closed(tmp_path, version, contract):
    with pytest.raises(module().SessionRuntimeError, match="^contract:"):
        inspect(advertised(tmp_path, version=version, contract=contract))


@pytest.mark.parametrize(("version", "extra"), [
    ("2026.11.135", None), ("2026.12.1", WRAPUP), ("2026.12.40", WRAPUP)])
def test_contract_4_is_accepted_from_its_first_release(tmp_path, version, extra):
    assert inspect(advertised(tmp_path, version=version, contract=4, extra=extra)) == (
        contract3_capability(version=version, contract=4, extra=extra))


@pytest.mark.parametrize("version", ["2026.12.1", "2026.12.40", "2027.1.0"])
def test_a_release_with_the_final_turn_must_list_its_option(tmp_path, version):
    # From 2026.12.1 nare takes a final answer turn by default; a runtime that does not
    # list --budget-wrapup could not be sent the configured share.
    with pytest.raises(module().SessionRuntimeError, match="^contract: expected advertised"):
        inspect(advertised(tmp_path, version=version, contract=4))


@pytest.mark.parametrize(("version", "contract"), [
    ("2026.11.134", 4), ("2026.11.135", 3), ("2026.11.135", 5)])
def test_contract_4_boundary_and_unknown_contract_fail_closed(tmp_path, version, contract):
    with pytest.raises(module().SessionRuntimeError, match="^contract:"):
        inspect(advertised(tmp_path, version=version, contract=contract))


def test_contract_3_session_bounds_native_recovery_and_records_contract(capture, tmp_path):
    descriptor, ledger, lease, attempt = setup(capture)
    path = streaming(running_executable(tmp_path))
    path.write_text(path.read_text().replace('"contract": 1', '"contract": 3')
                    .replace('"2026.10.0"', '"2026.11.80"')
                    .replace('a = parser.parse_args()',
                             'for flag in ("max-cutoffs", "request-retries", "max-corrections",\n'
                             '             "compaction", "compaction-trigger",\n'
                             '             "compaction-target"):\n'
                             '    parser.add_argument("--" + flag)\na = parser.parse_args()'))
    outcome = asyncio.run(module().run_persona_session(
        descriptor, __import__("scrutare.config").config.ModelRail("openai", None, "m"), lease,
        ledger=ledger, artifact_directory=attempt, runtime=NareRuntime(path, 7, 5),
        capability=contract3_capability(version="2026.11.80")))
    assert outcome.status == "complete"
    invocation = json.loads((attempt / "invocation.json").read_bytes())
    assert invocation["contract"] == 3 and invocation["nare_version"] == "2026.11.80"
    for flag, value in (("--max-cutoffs", "0"), ("--request-retries", "0"),
                        ("--max-corrections", "1")):
        assert invocation["argv"][invocation["argv"].index(flag) + 1] == value
