"""Exercise the standalone host adapter with synthetic runner data and processes."""

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ADAPTER = Path(__file__).resolve().parents[1] / "src/scrutare/interfaces/action.py"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


@pytest.fixture
def runner(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    temporary = tmp_path / "runner-temp"
    temporary.mkdir()
    event = tmp_path / "event.json"
    payload = {
        "number": 17,
        "action": "opened",
        "pull_request": {
            "number": 17,
            "base": {"sha": BASE_SHA, "repo": {"full_name": "Owner/Repo"}},
            "head": {"sha": "c" * 40, "repo": {"full_name": "Owner/Repo"}},
        },
    }
    event.write_text(json.dumps(payload))
    output = tmp_path / "output"
    output.touch()
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "Owner/Repo",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_TEMP": str(temporary),
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(output),
        "SCRUTARE_ACTION_CONFIG": "scrutare.yaml",
        "SCRUTARE_ACTION_IMAGE": "ghcr.io/vividynamics/scrutare:2026.10.2",
    }
    return env, payload


def invoke(env, command):
    return subprocess.run(
        [sys.executable, str(ADAPTER), command],
        env=env,
        capture_output=True,
        check=False,
    )


def outputs(env):
    return dict(line.split("=", 1) for line in Path(env["GITHUB_OUTPUT"]).read_text().splitlines())


def prepare(env):
    result = invoke(env, "prepare")
    assert result.returncode == 0, result.stderr
    return outputs(env)


def update_event(env, payload):
    Path(env["GITHUB_EVENT_PATH"]).write_text(json.dumps(payload))


def test_prepare_owns_unique_private_state_and_checkout(runner):
    env, _ = runner
    first = prepare(env)
    Path(env["GITHUB_OUTPUT"]).write_text("")
    second = prepare(env)
    assert set(first) == {
        "state-file",
        "checkout-path",
        "repository",
        "base-sha",
        "evidence-root",
        "artifact-name",
    }
    assert first["repository"] == "Owner/Repo"
    assert first["base-sha"] == BASE_SHA
    assert first["state-file"] != second["state-file"]
    assert first["checkout-path"] != second["checkout-path"]
    assert first["artifact-name"] != second["artifact-name"]
    state_path = Path(first["state-file"])
    assert state_path.is_relative_to(Path(env["RUNNER_TEMP"]))
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(state_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(first["evidence-root"]).stat().st_mode) == 0o700
    checkout = Path(first["checkout-path"])
    assert not checkout.is_absolute()
    assert (Path(env["GITHUB_WORKSPACE"]) / checkout).is_dir()
    assert "token" not in state_path.read_text().lower()


@pytest.mark.parametrize(
    "name,value",
    [
        ("GITHUB_EVENT_NAME", "push"),
        ("GITHUB_REPOSITORY", "Other/Repo"),
        ("GITHUB_REPOSITORY", "Owner/Repo\nverdict=approve"),
        ("GITHUB_RUN_ID", "123\nverdict=approve"),
        ("GITHUB_RUN_ATTEMPT", "0"),
        ("SCRUTARE_ACTION_CONFIG", "/tmp/config.yaml"),
        ("SCRUTARE_ACTION_CONFIG", "../config.yaml"),
        ("SCRUTARE_ACTION_CONFIG", "nested/../config.yaml"),
        ("SCRUTARE_ACTION_CONFIG", "config\nhead-sha=bad"),
        ("SCRUTARE_ACTION_CONFIG", "nested\\config.yaml"),
    ],
)
def test_prepare_refuses_unsafe_event_and_scalar_inputs(runner, name, value):
    env, _ = runner
    env[name] = value
    result = invoke(env, "prepare")
    assert result.returncode == 1
    assert outputs(env) == {}
    assert list(Path(env["RUNNER_TEMP"]).iterdir()) == []


@pytest.mark.parametrize("number", [0, -1, True, "17", None])
def test_prepare_requires_positive_integer_pr(runner, number):
    env, payload = runner
    payload["number"] = number
    payload["pull_request"]["number"] = number
    update_event(env, payload)
    assert invoke(env, "prepare").returncode == 1
    assert outputs(env) == {}


@pytest.mark.parametrize("sha", ["a" * 39, "g" * 40, "a" * 40 + "\nverdict=approve"])
def test_prepare_requires_exact_base_sha(runner, sha):
    env, payload = runner
    payload["pull_request"]["base"]["sha"] = sha
    update_event(env, payload)
    assert invoke(env, "prepare").returncode == 1
    assert outputs(env) == {}


def test_prepare_rejects_mismatched_base_repository(runner):
    env, payload = runner
    payload["pull_request"]["base"]["repo"]["full_name"] = "Other/Repo"
    update_event(env, payload)
    assert invoke(env, "prepare").returncode == 1
    assert outputs(env) == {}


@pytest.mark.parametrize(
    "event,fork,want",
    [
        ("pull_request", False, 0),
        ("pull_request", True, 1),
        ("pull_request_target", True, 0),
    ],
)
def test_prepare_gates_forks_by_event_context(runner, event, fork, want):
    env, payload = runner
    env["GITHUB_EVENT_NAME"] = event
    if fork:
        payload["pull_request"]["head"]["repo"]["full_name"] = "Fork/Repo"
    update_event(env, payload)
    assert invoke(env, "prepare").returncode == want
    if want:
        assert outputs(env) == {}


@pytest.mark.parametrize("action", ["opened", "reopened", "synchronize", "ready_for_review"])
def test_prepare_accepts_supported_pr_actions(runner, action):
    env, payload = runner
    payload["action"] = action
    update_event(env, payload)
    prepare(env)


def test_prepare_refuses_unsupported_pr_action(runner):
    env, payload = runner
    payload["action"] = "closed"
    update_event(env, payload)
    assert invoke(env, "prepare").returncode == 1
    assert outputs(env) == {}


def test_prepare_refuses_image_override(runner):
    env, _ = runner
    env["SCRUTARE_ACTION_IMAGE"] = "attacker/image:latest"
    assert invoke(env, "prepare").returncode == 1
    assert outputs(env) == {}


def install_docker(tmp_path, env, scenario):
    """Replace only the external container launcher, retaining real host I/O."""
    executable = tmp_path / "docker"
    executable.with_suffix(".json").write_text(json.dumps(scenario))
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "base = pathlib.Path(__file__)\n"
        "args = sys.argv[1:]\n"
        "with base.with_suffix('.log').open('a') as log:\n"
        '    log.write(json.dumps(args) + "\\n")\n'
        'scenario = json.loads(base.with_suffix(".json").read_text())\n'
        'work = pathlib.Path(args[args.index("--workdir") + 1])\n'
        'mounts = [args[i+1] for i, value in enumerate(args) if value == "--volume"]\n'
        'config_mount = next(m for m in mounts if m.endswith(":/scrutare-config.yaml:ro"))\n'
        'config = pathlib.Path(config_mount.split(":")[0])\n'
        'base.with_suffix(".config").write_bytes(config.read_bytes())\n'
        'base.with_suffix(".mode").write_text(str(config.stat().st_mode & 0o777))\n'
        'run = work / ".scrutare/runs/captured"\n'
        "run.mkdir(parents=True, mode=0o700)\n"
        'record = {"schema_version": 1, "scrutare_version": "2026.10.2",\n'
        ' "status": "posted", "run_dir": str(run), "head_sha": "b" * 40,\n'
        ' "verdict": "approve", "rule": "no_blocking_findings", "panel_status": "complete",\n'
        ' "usage": {"input": 1, "output": 2, "cache_read": 0,\n'
        '           "cache_write": 0, "total": 3},\n'
        ' "accounting_complete": True, "review": {"review_id": 42, "html_url":\n'
        ' "https://github.com/Owner/Repo/pull/17#pullrequestreview-42", "commit_id": "b" * 40,\n'
        ' "body": "reviewed captured head", "state": "APPROVED", "login": "github-actions[bot]"}}\n'
        'record.update(scenario.get("record", {}))\n'
        'if "receipt" in scenario: record["review"].update(scenario["receipt"])\n'
        'for key in scenario.get("missing", []): record.pop(key)\n'
        'raw = (json.dumps(record, indent=2, sort_keys=True) + "\\n").encode()\n'
        'if scenario.get("duplicate"):\n'
        "    raw = raw.rsplit(b'}', 1)[0] + b', \"verdict\": \"approve\"}\\n'\n"
        'raw = scenario.get("stdout", raw.decode()).encode()\n'
        'saved = scenario.get("saved", raw.decode()).encode()\n'
        'result = run / "result.json"\n'
        "result.write_bytes(saved)\n"
        "result.chmod(0o600)\n"
        'if scenario.get("symlink_result"):\n'
        '    target = base.with_suffix(".outside")\n'
        "    target.write_bytes(saved)\n"
        "    result.unlink()\n"
        "    result.symlink_to(target)\n"
        'for relative, text in scenario.get("run_files", {}).items():\n'
        "    target = run / relative\n"
        "    target.parent.mkdir(parents=True, exist_ok=True)\n"
        '    target.write_text(text.replace("{run}", str(run)))\n'
        "sys.stdout.buffer.write(raw)\n"
        'sys.stderr.buffer.write(scenario.get("stderr", "").encode())\n'
        'sys.exit(scenario.get("exit", 0))\n',
    )
    executable.chmod(0o755)
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
    return executable


def review_context(runner, tmp_path, scenario=None, config="scrutare.yaml"):
    env, _ = runner
    env["SCRUTARE_ACTION_CONFIG"] = config
    prepared = prepare(env)
    source = Path(env["GITHUB_WORKSPACE"]) / prepared["checkout-path"] / config
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"models:\n  default:\n    model: trusted-model\n")
    executable = install_docker(tmp_path, env, scenario or {})
    env["SCRUTARE_ACTION_STATE_FILE"] = prepared["state-file"]
    Path(env["GITHUB_OUTPUT"]).write_text("")
    return env, prepared, source, executable


@pytest.mark.parametrize("verdict", ["approve", "changes_requested", "escalated"])
def test_review_publishes_only_valid_cli_success(runner, tmp_path, verdict):
    env, prepared, source, docker = review_context(
        runner,
        tmp_path,
        {
            "record": {
                "verdict": verdict,
                "rule": {
                    "approve": "no_blocking_findings",
                    "changes_requested": "any_blocking_finding",
                    "escalated": "rounds_exhausted_without_convergence",
                }[verdict],
            }
        },
        config="nested directory/配置 $(touch hacked).yaml",
    )
    env["GH_TOKEN"] = "synthetic-github-secret"
    env["OPENAI_API_KEY"] = "synthetic-openai-secret"
    env["ANTHROPIC_API_KEY"] = "synthetic-anthropic-secret"
    env["UNRELATED_SECRET"] = "synthetic-unrelated-secret"
    result = invoke(env, "review")
    assert result.returncode == 0, result.stderr
    published = outputs(env)
    assert published["verdict"] == verdict
    assert published["head-sha"] == HEAD_SHA  # Captured CLI SHA, never event head.
    assert set(published) == {"verdict", "head-sha", "run-dir"}
    run = Path(published["run-dir"])
    evidence = Path(prepared["evidence-root"])
    assert run.is_relative_to(evidence / "work/.scrutare/runs")
    assert (evidence / "cli-stdout.bin").read_bytes() == (run / "result.json").read_bytes()
    assert (evidence / "cli-stderr.bin").read_bytes() == b""
    calls = [json.loads(line) for line in docker.with_suffix(".log").read_text().splitlines()]
    assert len(calls) == 1
    args = calls[0]
    assert args[0] == "run"
    assert args[args.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert args[-5:] == [
        "review",
        "--pr",
        "https://github.com/Owner/Repo/pull/17",
        "--config",
        "/scrutare-config.yaml",
    ]
    assert "ghcr.io/vividynamics/scrutare:2026.10.2" in args
    forwarded = [args[i + 1] for i, value in enumerate(args) if value == "--env"]
    assert set(forwarded) == {"HOME=/tmp", "GH_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    assert all("synthetic-" not in arg for arg in args)
    assert docker.with_suffix(".config").read_bytes() == source.read_bytes()
    assert int(docker.with_suffix(".mode").read_text()) == 0o400
    assert stat.S_IMODE((run / "result.json").stat().st_mode) == 0o600
    assert not (source.parent / "hacked").exists()
    mounts = [args[i + 1] for i, value in enumerate(args) if value == "--volume"]
    assert f"{evidence / 'work'}:{evidence / 'work'}:rw" in mounts
    config_mount = next(m for m in mounts if m.endswith(":/scrutare-config.yaml:ro"))
    assert not Path(config_mount.split(":")[0]).is_relative_to(evidence)


@pytest.mark.parametrize("exit_code", [1, 2, 130])
@pytest.mark.parametrize("stdout", ["", '{"verdict":"approve"}'])
def test_review_preserves_cli_failure_without_retry_or_success(runner, tmp_path, exit_code, stdout):
    env, prepared, _, docker = review_context(
        runner,
        tmp_path,
        {
            "exit": exit_code,
            "stdout": stdout,
            "stderr": "delivery uncertain; Run: /unrelated/private\n",
        },
    )
    result = invoke(env, "review")
    assert result.returncode == exit_code
    assert outputs(env) == {}
    evidence = Path(prepared["evidence-root"])
    assert (evidence / "cli-stdout.bin").read_bytes() == stdout.encode()
    assert (
        evidence / "cli-stderr.bin"
    ).read_bytes() == b"delivery uncertain; Run: /unrelated/private\n"
    assert len(docker.with_suffix(".log").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "scenario",
    [
        {"stdout": ""},
        {"stdout": "{broken"},
        {"stdout": "{}\n{}"},
        {"stdout": "[]"},
        {"record": {"scrutare_version": "2026.10.0"}},
        {"record": {"schema_version": True}},
        {"record": {"status": "failed"}},
        {"record": {"verdict": "approve\nhead-sha=bad"}},
        {"record": {"head_sha": HEAD_SHA + "\nverdict=approve"}},
        {"record": {"run_dir": "/unrelated/private"}},
        {"record": {"run_dir": "../outside"}},
        {"record": {"run_dir": ".scrutare/runs/../outside"}},
        {"saved": "different persisted bytes\n"},
        {"symlink_result": True},
    ],
)
def test_review_refuses_unvalidated_success_records(runner, tmp_path, scenario):
    env, prepared, _, docker = review_context(runner, tmp_path, scenario)
    result = invoke(env, "review")
    assert result.returncode == 1
    assert outputs(env) == {}
    assert (Path(prepared["evidence-root"]) / "cli-stdout.bin").exists()
    assert len(docker.with_suffix(".log").read_text().splitlines()) == 1


@pytest.mark.parametrize("kind", ["file", "parent", "directory"])
def test_review_refuses_symlink_or_nonregular_config(runner, tmp_path, kind):
    env, prepared, source, docker = review_context(runner, tmp_path, config="nested/scrutare.yaml")
    if kind == "file":
        external = tmp_path / "external.yaml"
        external.write_bytes(source.read_bytes())
        source.unlink()
        source.symlink_to(external)
    elif kind == "parent":
        external = tmp_path / "external"
        source.parent.rename(external)
        source.parent.symlink_to(external, target_is_directory=True)
    else:
        source.unlink()
        source.mkdir()
    assert invoke(env, "review").returncode == 1
    assert outputs(env) == {}
    assert not docker.with_suffix(".log").exists()
    assert (Path(prepared["evidence-root"]) / "cli-stdout.bin").read_bytes() == b""


@pytest.mark.parametrize(
    "scenario",
    [
        {"duplicate": True},
        {"record": {"usage": float("nan")}},
    ],
)
def test_review_refuses_ambiguous_or_nonfinite_json(runner, tmp_path, scenario):
    env, _, _, _ = review_context(runner, tmp_path, scenario)
    assert invoke(env, "review").returncode == 1
    assert outputs(env) == {}


def install_blocking_docker(docker):
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, sys, time\n"
        "base = pathlib.Path(__file__)\n"
        'with base.with_suffix(".log").open("a") as log:\n'
        '    log.write(json.dumps(sys.argv[1:]) + "\\n")\n'
        'if sys.argv[1] == "stop":\n'
        '    os.kill(int(base.with_suffix(".pid").read_text()), signal.SIGTERM)\n'
        "    sys.exit(0)\n"
        'base.with_suffix(".pid").write_text(str(os.getpid()))\n'
        "while True: time.sleep(0.1)\n",
    )


def test_review_cancellation_stops_only_owned_container_and_reaps_launcher(runner, tmp_path):
    env, prepared, _, docker = review_context(runner, tmp_path)
    install_blocking_docker(docker)
    wrapper = subprocess.Popen(
        [sys.executable, str(ADAPTER), "review"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    pid = None
    try:
        deadline = time.monotonic() + 5
        while not docker.with_suffix(".pid").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        pid = int(docker.with_suffix(".pid").read_text())
        wrapper.send_signal(signal.SIGTERM)
        wrapper.communicate(timeout=10)
        assert wrapper.returncode == 130
        assert outputs(env) == {}
        calls = [json.loads(line) for line in docker.with_suffix(".log").read_text().splitlines()]
        name = Path(prepared["state-file"]).parent.name
        assert calls[-1] == ["stop", "--time", "10", name]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.communicate()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_prepare_refuses_nonscalar_action_without_a_traceback(runner):
    env, payload = runner
    payload["action"] = []
    update_event(env, payload)
    result = invoke(env, "prepare")
    assert result.returncode == 1
    assert b"Traceback" not in result.stderr
    assert outputs(env) == {}
    assert list(Path(env["RUNNER_TEMP"]).iterdir()) == []


@pytest.mark.parametrize(
    "scenario",
    [
        *(
            {"missing": [field]}
            for field in (
                "rule",
                "panel_status",
                "usage",
                "accounting_complete",
                "review",
            )
        ),
        {"record": {"accounting_complete": False}},
        {"record": {"accounting_complete": 1}},
        {"record": {"accounting_complete": "true"}},
        {"record": {"panel_status": "failed"}},
        {"record": {"panel_status": "not_started"}},
        {"record": {"panel_status": []}},
        {"record": {"rule": "invented_rule"}},
        {"record": {"rule": None}},
        {"record": {"rule": "any_blocking_finding"}},
        {"record": {"usage": None}},
        {"record": {"usage": []}},
        {"record": {"usage": {"input": 1, "output": 2, "cache_read": 0, "cache_write": 0}}},
        {
            "record": {
                "usage": {"input": -1, "output": 2, "cache_read": 0, "cache_write": 0, "total": 1}
            }
        },
        {
            "record": {
                "usage": {"input": True, "output": 2, "cache_read": 0, "cache_write": 0, "total": 3}
            }
        },
        {
            "record": {
                "usage": {"input": 1.0, "output": 2, "cache_read": 0, "cache_write": 0, "total": 3}
            }
        },
        {
            "record": {
                "usage": {"input": "1", "output": 2, "cache_read": 0, "cache_write": 0, "total": 3}
            }
        },
        {
            "record": {
                "usage": {"input": 1, "output": 2, "cache_read": 0, "cache_write": 0, "total": 4}
            }
        },
        {"record": {"review": None}},
        {"record": {"review": {}}},
        {"receipt": {"review_id": True}},
        {"receipt": {"review_id": 0}},
        {"receipt": {"html_url": "https://github.com/Other/Repo/pull/17#pullrequestreview-42"}},
        {"receipt": {"html_url": "https://github.com/Owner/Repo/pull/18#pullrequestreview-42"}},
        {"receipt": {"html_url": "https://github.com/Owner/Repo/pull/17#pullrequestreview-99"}},
        {"receipt": {"commit_id": "c" * 40}},
        {"receipt": {"body": None}},
        {"receipt": {"state": "PENDING"}},
        {"receipt": {"login": "invalid login"}},
    ],
)
def test_review_refuses_incomplete_or_malformed_success_contract(runner, tmp_path, scenario):
    env, prepared, _, docker = review_context(runner, tmp_path, scenario)
    assert invoke(env, "review").returncode == 1
    assert outputs(env) == {}
    evidence = Path(prepared["evidence-root"])
    run = evidence / "work/.scrutare/runs/captured"
    assert (evidence / "cli-stdout.bin").read_bytes() == (run / "result.json").read_bytes()
    assert len(docker.with_suffix(".log").read_text().splitlines()) == 1


@pytest.mark.parametrize(
    "record,receipt",
    [
        ({"panel_status": "partial"}, {"body": "first line\nsecond line"}),
        (
            {"usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0}},
            {"state": "COMMENTED"},
        ),
    ],
)
def test_review_accepts_valid_partial_and_comment_receipts(runner, tmp_path, record, receipt):
    env, _, _, _ = review_context(runner, tmp_path, {"record": record, "receipt": receipt})
    assert invoke(env, "review").returncode == 0
    assert outputs(env)["head-sha"] == HEAD_SHA


def test_review_defers_cancellation_until_launcher_handle_is_owned(runner, tmp_path):
    env, prepared, _, docker = review_context(runner, tmp_path)
    install_blocking_docker(docker)
    wrapper_script = tmp_path / "cancel_at_acquisition.py"
    wrapper_script.write_text(
        "import os, pathlib, runpy, signal, subprocess, time\n"
        f"module = runpy.run_path({str(ADAPTER)!r})\n"
        'signal.signal(signal.SIGTERM, module["interrupt"])\n'
        "real_popen = subprocess.Popen\n"
        "def acquire(args, *positional, **kwargs):\n"
        "    child = real_popen(args, *positional, **kwargs)\n"
        '    if args[:2] == ["docker", "run"]:\n'
        f"        pid_file = pathlib.Path({str(docker.with_suffix('.pid'))!r})\n"
        "        deadline = time.monotonic() + 5\n"
        "        while not pid_file.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.01)\n"
        "        assert pid_file.exists()\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return child\n"
        "subprocess.Popen = acquire\n"
        'raise SystemExit(module["main"](["review"]))\n',
    )
    wrapper = subprocess.Popen(
        [sys.executable, str(wrapper_script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    pid = None
    try:
        stdout, stderr = wrapper.communicate(timeout=10)
        pid = int(docker.with_suffix(".pid").read_text())
        assert wrapper.returncode == 130, (stdout, stderr)
        assert outputs(env) == {}
        calls = [json.loads(line) for line in docker.with_suffix(".log").read_text().splitlines()]
        name = Path(prepared["state-file"]).parent.name
        assert calls[-1] == ["stop", "--time", "10", name]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.communicate()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_review_receipt_repository_binding_matches_producer_case_rules(runner, tmp_path):
    env, _, _, _ = review_context(
        runner,
        tmp_path,
        {
            "receipt": {"html_url": "https://github.com/owner/repo/pull/17#pullrequestreview-42"},
        },
    )
    assert invoke(env, "review").returncode == 0
    assert outputs(env)["head-sha"] == HEAD_SHA


@pytest.mark.parametrize("version", ["2026.10.3", "2026.11.0", "2027.1.100"])
def test_release_action_selects_matching_image_and_persists_version(runner, tmp_path, version):
    env, _ = runner
    env.pop("SCRUTARE_ACTION_IMAGE")
    env["SCRUTARE_ACTION_REF"] = version
    env, prepared, _, docker = review_context(
        runner, tmp_path, {"record": {"scrutare_version": version}},
    )
    state = json.loads(Path(prepared["state-file"]).read_bytes())
    assert state["version"] == version
    # Selection is captured by prepare, not re-read from another invocation's environment.
    env["SCRUTARE_ACTION_REF"] = "main"
    env["SCRUTARE_ACTION_IMAGE"] = "attacker/image:latest"
    result = invoke(env, "review")
    assert result.returncode == 0, result.stderr
    args = json.loads(docker.with_suffix(".log").read_text().splitlines()[0])
    assert f"ghcr.io/vividynamics/scrutare:{version}" in args
    assert "ghcr.io/vividynamics/scrutare:2026.10.2" not in args
    assert outputs(env)["verdict"] == "approve"


@pytest.mark.parametrize("reference", [
    "", "main", "latest", "a" * 40, "refs/tags/2026.10.3", "v2026.10.3",
    "2026.10.03", "2026.010.3", "2026.0.3", "2026.13.3", "2026.10.3.1",
    "2026.10.3-rc1", "2026.10.3\nverdict=approve", "attacker/image:2026.10.3",
])
def test_prepare_refuses_nonrelease_action_refs_before_side_effects(runner, reference):
    env, _ = runner
    env.pop("SCRUTARE_ACTION_IMAGE")
    env["SCRUTARE_ACTION_REF"] = reference
    result = invoke(env, "prepare")
    assert result.returncode == 1
    assert b"Action ref must be an unprefixed YYYY.M.PATCH release tag" in result.stderr
    assert b"Traceback" not in result.stderr
    assert outputs(env) == {}
    assert list(Path(env["RUNNER_TEMP"]).iterdir()) == []
    assert list(Path(env["GITHUB_WORKSPACE"]).iterdir()) == []


def test_release_action_refuses_old_runtime_success_without_publishing_outputs(runner, tmp_path):
    env, _ = runner
    env.pop("SCRUTARE_ACTION_IMAGE")
    env["SCRUTARE_ACTION_REF"] = "2026.10.3"
    env, prepared, _, docker = review_context(runner, tmp_path)
    result = invoke(env, "review")
    assert result.returncode == 1
    assert outputs(env) == {}
    assert (Path(prepared["evidence-root"]) / "cli-stdout.bin").exists()
    args = json.loads(docker.with_suffix(".log").read_text().splitlines()[0])
    assert "ghcr.io/vividynamics/scrutare:2026.10.3" in args


@pytest.mark.parametrize("version", [None, "main", "2026.10.03", "attacker/image:latest"])
def test_review_refuses_invalid_owned_release_version_before_docker(runner, tmp_path, version):
    env, prepared, _, docker = review_context(runner, tmp_path)
    state_path = Path(prepared["state-file"])
    state = json.loads(state_path.read_bytes())
    state["version"] = version
    state_path.write_text(json.dumps(state))
    assert invoke(env, "review").returncode == 1
    assert outputs(env) == {}
    assert not docker.with_suffix(".log").exists()


def held_document(**changes):
    record = {"schema_version": 1, "scrutare_version": "2026.10.2", "status": "held",
              "reason": "draft", "head_sha": HEAD_SHA} | changes
    return json.dumps(record, indent=2, sort_keys=True) + "\n"


def test_action_reports_a_held_draft_without_a_review(runner, tmp_path):
    """A draft the configuration holds succeeds with a `held` output and no verdict (#111)."""
    env, prepared, _, docker = review_context(
        runner, tmp_path, {"exit": 5, "stdout": held_document(),
                           "stderr": "scrutare: pull request is a draft\n"})
    result = invoke(env, "review")
    assert result.returncode == 0, result.stderr
    assert outputs(env) == {"held": "draft", "head-sha": HEAD_SHA}
    evidence = Path(prepared["evidence-root"])
    assert (evidence / "cli-stdout.bin").read_text() == held_document()
    assert len(docker.with_suffix(".log").read_text().splitlines()) == 1


@pytest.mark.parametrize("stdout", [
    "",
    "{broken",
    held_document(status="posted"),
    held_document(reason="checks_failed"),
    held_document(reason="draft\nverdict=approve"),
    held_document(head_sha="not-a-sha"),
    held_document(scrutare_version="2026.10.0"),
    held_document(schema_version=2),
])
def test_action_refuses_an_unvalidated_held_document(runner, tmp_path, stdout):
    env, _, _, _ = review_context(runner, tmp_path, {"exit": 5, "stdout": stdout})
    result = invoke(env, "review")
    assert result.returncode == 1
    assert outputs(env) == {}


def test_review_explains_a_config_missing_from_the_base_branch(runner, tmp_path):
    env, prepared, source, docker = review_context(runner, tmp_path, config="ci/scrutare.yaml")
    source.unlink()
    result = invoke(env, "review")
    assert result.returncode == 1
    assert result.stderr.decode() == (
        f"scrutare action: ci/scrutare.yaml is not on the base branch at {BASE_SHA}; "
        "configuration is read from the base commit, so it applies once it is merged\n"
    )
    assert outputs(env) == {}
    assert not docker.with_suffix(".log").exists()
    # The evidence upload still finds the owned, empty CLI streams.
    assert (Path(prepared["evidence-root"]) / "cli-stdout.bin").read_bytes() == b""


def test_prepare_reports_the_specific_refusal(runner):
    env, payload = runner
    payload["pull_request"]["head"]["repo"]["full_name"] = "Fork/Repo"
    update_event(env, payload)
    result = invoke(env, "prepare")
    assert result.returncode == 1
    assert result.stderr.decode() == (
        "scrutare action: fork pull_request requires pull_request_target\n"
    )


def test_review_reports_an_invalid_cli_result_by_name(runner, tmp_path):
    env, _, _, _ = review_context(runner, tmp_path, {"stdout": "{not json", "saved": "{"})
    result = invoke(env, "review")
    assert result.returncode == 1
    assert b"scrutare action: CLI result is not valid JSON" in result.stderr


@pytest.mark.parametrize(
    "scenario,message",
    [
        ({"record": {"usage": None}}, "invalid result usage"),
        ({"receipt": {"review_id": 0}}, "a positive result review_id is required"),
        ({"receipt": {"login": ""}}, "invalid result review login"),
    ],
)
def test_review_blames_the_cli_result_field_not_the_event(runner, tmp_path, scenario, message):
    env, _, _, _ = review_context(runner, tmp_path, scenario)
    result = invoke(env, "review")
    assert result.returncode == 1
    assert result.stderr.decode() == f"scrutare action: {message}\n"


@pytest.mark.parametrize(
    "change,message",
    [
        ({"drop": "GITHUB_RUN_ID"}, "required environment variable 'GITHUB_RUN_ID' is not set"),
        ({"event": b"{not json"}, "GITHUB_EVENT_PATH is not valid JSON"),
        ({"event": b"[]"}, "GITHUB_EVENT_PATH must be a JSON object"),
        ({"event_path": "missing.json"}, "No such file or directory: "),
        ({"SCRUTARE_ACTION_CONFIG": "../secret-value"}, "invalid config input"),
        ({"GITHUB_REPOSITORY": "Owner/Repo\nsecret-value"}, "invalid GITHUB_REPOSITORY"),
    ],
)
def test_prepare_failures_name_the_input_without_echoing_values(runner, tmp_path, change, message):
    env, _ = runner
    env["GH_TOKEN"] = "secret-token-value"
    env["OPENAI_API_KEY"] = "secret-provider-value"
    if "drop" in change:
        del env[change["drop"]]
    elif "event" in change:
        Path(env["GITHUB_EVENT_PATH"]).write_bytes(change["event"])
    elif "event_path" in change:
        env["GITHUB_EVENT_PATH"] = str(tmp_path / change["event_path"])
    else:
        env.update(change)
    result = invoke(env, "prepare")
    stderr = result.stderr.decode()
    assert result.returncode == 1
    assert stderr.startswith("scrutare action: ")
    assert message in stderr
    assert "invalid input or unavailable owned evidence" not in stderr
    assert "secret" not in stderr
    assert "Traceback" not in stderr


PANEL_FAILED = "scrutare: Panel failed to produce a usable verdict; inspect the saved run.\n"
PULL_PROGRESS = (
    "Unable to find image 'ghcr.io/vividynamics/scrutare:2026.10.2' locally\n"
    "2026.10.2: Pulling from vividynamics/scrutare\n"
    "0123456789ab: Pulling fs layer\n"
    "0123456789ab: Download complete\n"
    "Digest: sha256:" + "0" * 64 + "\n"
    "Status: Downloaded newer image for ghcr.io/vividynamics/scrutare:2026.10.2\n"
)
CONNECTION = {"failure": {"reason": "connection", "status": None}}


def failed_panel(personas, failures, *, reason="provider"):
    """A saved run whose every persona failed, with one nare result record each."""
    files = {}
    outcomes = []
    for persona, failure in zip(personas, failures):
        outcomes.append({
            "persona": persona, "status": "failed", "reason": reason,
            "artifact_directory": "{run}/sessions/" + persona,
        })
        record = {"type": "result", "status": "error", "stop_reason": None, **failure}
        files[f"sessions/{persona}/stdout.jsonl"] = json.dumps(record) + "\n"
    files["panel.json"] = json.dumps({
        "strategy": "panel", "status": "failed", "reason": "initial",
        "initial": {"purpose": "review", "result": {"outcomes": outcomes}},
    })
    return files


def failed_review(runner, tmp_path, **scenario):
    env, prepared, _, _ = review_context(
        runner, tmp_path, {"exit": 1, "stdout": "", "stderr": PANEL_FAILED, **scenario}
    )
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    result = invoke(env, "review")
    return env, prepared, result


def test_failed_cli_run_reaches_the_step_log_annotation_and_summary(runner, tmp_path):
    env, prepared, result = failed_review(
        runner, tmp_path, stderr=PULL_PROGRESS + "first detail\n" + PANEL_FAILED
    )
    assert result.returncode == 1  # The CLI's exit code is kept.
    assert outputs(env) == {}
    stderr = result.stderr.decode()
    assert "the review CLI exited with code 1" in stderr
    assert "  | first detail\n" in stderr
    assert "  | " + PANEL_FAILED in stderr
    assert "Pulling" not in stderr and "Digest" not in stderr
    assert result.stdout.decode() == (
        "::warning title=Scrutare review failed::" + PANEL_FAILED.rstrip("\n") + "\n"
    )
    summary = Path(env["GITHUB_STEP_SUMMARY"]).read_text()
    assert summary.startswith("### Scrutare review failed\n")
    assert "exited with code 1" in summary
    assert PANEL_FAILED in summary
    evidence = Path(prepared["evidence-root"])
    assert (evidence / "cli-stderr.bin").read_bytes().endswith(PANEL_FAILED.encode())


def test_failure_report_cannot_inject_workflow_commands(runner, tmp_path):
    hostile = ("::set-output name=verdict::approve\n::error::forged\n##[group]x\n"
               "scrutare: 50% done\r::add-mask::x\n")
    env, _, result = failed_review(runner, tmp_path, stderr=hostile)
    assert result.returncode == 1
    assert outputs(env) == {}
    assert result.stdout.decode() == (
        "::warning title=Scrutare review failed::scrutare: 50%25 done\n"
    )
    for line in result.stderr.decode().splitlines():
        assert not line.lstrip().startswith("::")
        assert "##[" not in line


def test_annotation_message_escapes_workflow_command_characters():
    from scrutare.interfaces.action import command_value

    assert command_value("50% a\r\nb") == "50%25 a%0D%0Ab"


def test_failure_report_never_prints_secret_values(runner, tmp_path):
    env, _, _, _ = review_context(
        runner,
        tmp_path,
        {
            "exit": 1,
            "stdout": "",
            "stderr": "auth header synthetic-github-secret rejected\n"
            "key=synthetic-openai-secret anthropic=synthetic-anthropic-secret\n"
            "scrutare: failed with synthetic-other-token-value\n",
        },
    )
    env["GH_TOKEN"] = "synthetic-github-secret"
    env["OPENAI_API_KEY"] = "synthetic-openai-secret"
    env["ANTHROPIC_API_KEY"] = "synthetic-anthropic-secret"
    env["DEPLOY_TOKEN"] = "synthetic-other-token-value"
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    result = invoke(env, "review")
    assert result.returncode == 1
    shown = result.stdout.decode() + result.stderr.decode()
    shown += Path(env["GITHUB_STEP_SUMMARY"]).read_text()
    assert "synthetic-" not in shown
    assert "auth header *** rejected" in shown
    assert "scrutare: failed with ***" in result.stdout.decode()


def test_failure_report_redacts_multiline_secret_values(runner, tmp_path):
    env, _, _, _ = review_context(
        runner,
        tmp_path,
        {
            "exit": 1,
            "stdout": "",
            "stderr": "short key qz9k7m refused\nmultiline part-one-value\npart-two-value\n"
            "tabbed tab\tsplit-value\n",
        },
    )
    env["OPENAI_API_KEY"] = "qz9k7m"
    env["GH_TOKEN"] = "part-one-value\npart-two-value\n"
    env["ANTHROPIC_API_KEY"] = "tab\tsplit-value"
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    result = invoke(env, "review")
    assert result.returncode == 1
    shown = result.stdout.decode() + result.stderr.decode()
    shown += Path(env["GITHUB_STEP_SUMMARY"]).read_text()
    for fragment in ("qz9k7m", "part-one", "part-two", "split-value", "tabsplit"):
        assert fragment not in shown
    assert "short key *** refused" in shown


def test_failure_report_keeps_short_and_common_values_readable(runner, tmp_path):
    reason = "scrutare: EMPTY response after 5 turns, HTTP 502 at 15:05"
    env, _, _, _ = review_context(
        runner, tmp_path, {"exit": 1, "stdout": "", "stderr": "{\n" + reason + "\n"}
    )
    env["OPENAI_API_KEY"] = "EMPTY"  # A common placeholder for self-hosted endpoints.
    env["MAX_TOKENS"] = "5"
    env["CLOUD_CREDENTIALS"] = '{\n  "kind": "x",\n  "private_key": "synthetic-json-secret"\n}'
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    result = invoke(env, "review")
    assert result.returncode == 1
    assert result.stdout.decode() == f"::warning title=Scrutare review failed::{reason}\n"
    stderr = result.stderr.decode()
    assert "  | " + reason + "\n" in stderr
    assert "  | {\n" in stderr
    assert "***" not in stderr


def test_secret_values_need_a_credible_length(monkeypatch):
    from scrutare.interfaces import action

    for name in list(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "EMPTY")  # A placeholder, below the key floor.
    monkeypatch.setenv("GH_TOKEN", "abc123")
    monkeypatch.setenv("MAX_TOKENS", "4096")  # A count, however secret its name looks.
    monkeypatch.setenv("REQUEST_TOKEN_LIMIT", "abcdefg")
    monkeypatch.setenv("DEPLOY_TOKEN", "1234567")  # All digits under a token name.
    monkeypatch.setenv("SESSION_KEY", "k9x2b7")
    monkeypatch.setenv("DB_PASSWORD", "hunter2")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw1")  # Below even the password floor.
    monkeypatch.setenv("APP_SECRET", "4821")  # A short numeric password is still one.
    monkeypatch.setenv("SIGNING_KEY", "--------")  # Punctuation is never a secret.
    assert set(action.secret_values()) == {"abc123", "k9x2b7", "hunter2", "4821"}


def test_secret_values_redact_every_line_of_a_multiline_credential(monkeypatch):
    from scrutare.interfaces import action

    for name in list(os.environ):
        monkeypatch.delenv(name)
    pem = "-----BEGIN KEY-----\nMIIBVgIBADANBgkqhkiG9w0BAQEFAASCAUAwggE8\nQw==\n-----END KEY-----\n"
    monkeypatch.setenv("PRIVATE_KEY_PEM", pem)
    monkeypatch.setenv("CLOUD_CREDENTIALS", '{\n  "pw": "x1",\n  "id": 7\n}')
    values = set(action.secret_values())
    for line in ("Qw==", '"pw": "x1",', '"id": 7', "-----END KEY-----"):
        assert line in values
    assert "{" not in values and "}" not in values


def test_failure_report_redacts_a_short_password_and_a_pem_tail(runner, tmp_path):
    env, _, _, _ = review_context(
        runner,
        tmp_path,
        {
            "exit": 1,
            "stdout": "",
            "stderr": "scrutare: cannot open postgres://app:hunter2@db/x\n"
            "key tail:   Qw==\r\n",
        },
    )
    env["DB_PASSWORD"] = "hunter2"
    env["PRIVATE_KEY_PEM"] = "-----BEGIN KEY-----\nMIIBVgIBADANBgkqhkiG9w0B\nQw==\n"
    result = invoke(env, "review")
    shown = result.stdout.decode() + result.stderr.decode()
    assert "hunter2" not in shown and "Qw==" not in shown
    assert "postgres://app:***@db/x" in shown


def test_redaction_covers_overlapping_and_repeated_secrets():
    from scrutare.interfaces.action import redact

    assert redact("x abcdefghi y", ["abcdef", "defghi"]) == "x *** y"
    assert redact("abcdefghi", ["defghi", "abcdef"]) == "***"
    assert redact("aaaa-aaaa-aaaa", ["aaaa-aaaa"]) == "***"
    assert redact("one abcdef two abcdef", ["abcdef"]) == "one *** two ***"
    assert redact("nothing here", ["abcdef"]) == "nothing here"


def test_failure_report_redacts_overlapping_secrets_whole(runner, tmp_path):
    env, _, _, _ = review_context(
        runner,
        tmp_path,
        {"exit": 1, "stdout": "", "stderr": "scrutare: rejected synthetic-abcdefghijkl\n"},
    )
    env["GH_TOKEN"] = "synthetic-abcdef"
    env["OPENAI_API_KEY"] = "defghijkl"
    result = invoke(env, "review")
    assert result.stdout.decode() == (
        "::warning title=Scrutare review failed::scrutare: rejected ***\n"
    )
    assert "ghijkl" not in result.stderr.decode()


@pytest.mark.parametrize(
    "lines,reason",
    [
        (
            ["Unable to start", "docker: Error response from daemon: no such image.",
             "Run 'docker run --help' for more information"],
            "docker: Error response from daemon: no such image.",
        ),
        (
            ["scrutare: reviewing", "Traceback (most recent call last):",
             'File "/app/x.py", line 3, in <module>', "main()", "try:",
             "ValueError: bad input"],
            "ValueError: bad input",
        ),
        (
            ["scrutare: reviewing", "Traceback (most recent call last):",
             'File "/app/x.py", line 3, in <module>', "KeyboardInterrupt"],
            "KeyboardInterrupt",
        ),
        (
            ["Traceback (most recent call last):", 'File "/app/x.py", line 3, in f',
             "ValueError: handled", "scrutare: Panel failed", "detail after"],
            "scrutare: Panel failed",
        ),
        (
            ["scrutare: reviewing", "Traceback (most recent call last):",
             'File "/app/config.py", line 9, in load',
             "pydantic_core._pydantic_core.ValidationError: 1 validation error for Config",
             "model", "Field required [type=missing]"],
            "pydantic_core._pydantic_core.ValidationError: 1 validation error for Config",
        ),
        (
            ["scrutare: reviewing", "Traceback (most recent call last):",
             'File "/app/config.py", line 9, in load',
             "yaml.scanner.ScannerError: mapping values are not allowed here",
             'in "scrutare.yaml", line 3, column 9', "key: value: bad"],
            "yaml.scanner.ScannerError: mapping values are not allowed here",
        ),
        (
            ["scrutare: reviewing", "Traceback (most recent call last):",
             'File "/app/x.py", line 3, in <module>', "model: value", "noise"],
            "scrutare: reviewing",
        ),
        (["scrutare: first", "scrutare: second", "trailing"], "scrutare: second"),
        (["only a plain line", "last plain line"], "last plain line"),
        ([], None),
    ],
)
def test_failure_reason_prefers_docker_then_traceback_then_scrutare(lines, reason):
    from scrutare.interfaces.action import failure_reason

    assert failure_reason(lines) == reason


def test_docker_failure_annotation_names_the_daemon_error(runner, tmp_path):
    stderr = ("docker: Error response from daemon: pull access denied.\n"
              "Run 'docker run --help' for more information\n")
    _, _, result = failed_review(runner, tmp_path, stderr=stderr)
    assert result.stdout.decode() == (
        "::warning title=Scrutare review failed::"
        "docker: Error response from daemon: pull access denied.\n"
    )


def test_traceback_after_the_last_scrutare_line_names_the_annotation(runner, tmp_path):
    stderr = (PANEL_FAILED + "Traceback (most recent call last):\n"
              '  File "/app/cli.py", line 9, in main\n    post()\n'
              "RuntimeError: posting crashed\n")
    _, _, result = failed_review(runner, tmp_path, stderr=stderr)
    assert result.stdout.decode() == (
        "::warning title=Scrutare review failed::RuntimeError: posting crashed\n"
    )


@pytest.mark.parametrize(
    "error,kind",
    [
        ("HTTP 429: limit 500 requests per minute", None),
        ("retried 503 times", None),
        ("read 401 bytes", None),
        ("HTTP 401 Unauthorized", "auth"),
        ("upstream returned HTTP 403", "auth"),
        ("HTTP/1.1 502 Bad Gateway", "server"),
        ("HTTP status 503", "server"),
        ("Error code: 401 - {'error': 'invalid key'}", "auth"),
        ("Client error '403 Forbidden' for url 'https://example.invalid/v1'", "auth"),
        ("Server error '502 Bad Gateway' for url 'https://example.invalid/v1'", "server"),
        ("HTTP Error 503: Service Unavailable", "server"),
        ("upstream status code 502", "server"),
        ("API Error: 529 overloaded", "server"),
        ("http 502 from upstream", "server"),
        ("limit 500 requests, 401 used", None),
        ("AuthenticationError: invalid key", "auth"),
        ("InternalServerError: boom", "server"),
        ("ConnectError: All connection attempts failed", "connection"),
    ],
)
def test_provider_kind_text_fallback_reads_only_http_status_forms(error, kind):
    from scrutare.interfaces.action import provider_kind

    assert provider_kind({"type": "result", "error": error}) == kind


def test_failure_report_names_a_single_cut_stderr_line(runner, tmp_path):
    env, _, _, _ = review_context(
        runner, tmp_path, {"exit": 3, "stdout": "", "stderr": "z" * 70_000}
    )
    result = invoke(env, "review")
    assert result.returncode == 3
    stderr = result.stderr.decode()
    assert "wrote no stderr" not in stderr
    assert "its final stderr line is too long to repeat" in stderr
    assert "z" * 100 not in stderr + result.stdout.decode()


def test_failure_after_a_posting_attempt_never_claims_nothing_was_posted(runner, tmp_path):
    files = failed_panel(["a", "b"], [CONNECTION] * 2)
    files["posting.json"] = "{}"
    env, _, result = failed_review(runner, tmp_path, run_files=files)
    assert result.returncode == 1
    shown = result.stdout.decode() + result.stderr.decode()
    assert "not posted" not in shown and "personas failed" not in shown
    assert result.stdout.decode().startswith("::warning title=Scrutare review failed::")
    summary = Path(env["GITHUB_STEP_SUMMARY"]).read_text()
    assert "check the pull request before rerunning" in summary


def test_failure_report_caps_lines_and_drops_a_partial_first_line(runner, tmp_path):
    noise = "x" * 70_000 + "synthetic-github-secret\n"
    lines = "".join(f"line {index}\n" for index in range(40))
    env, _, _, _ = review_context(
        runner, tmp_path, {"exit": 2, "stdout": "", "stderr": noise + lines + "y" * 900 + "\n"}
    )
    env["GH_TOKEN"] = "unrelated-value"
    result = invoke(env, "review")
    assert result.returncode == 2
    stderr = result.stderr.decode()
    repeated = [line for line in stderr.splitlines() if line.startswith("  | ")]
    assert len(repeated) == 20
    assert repeated[-1] == "  | " + "y" * 500 + "..."
    assert "line 20\n" not in stderr and "line 39\n" in stderr
    assert "x" * 100 not in stderr


@pytest.mark.parametrize(
    "failure,message",
    [
        (CONNECTION, "provider connection error"),
        ({"failure": {"reason": "http", "status": 401}}, "provider refused the credentials"),
        ({"failure": {"reason": "http", "status": 502}}, "provider server error"),
        ({"error": "ConnectError: All connection attempts failed"}, "provider connection error"),
    ],
)
def test_failure_names_a_provider_failure_shared_by_every_persona(
    runner, tmp_path, failure, message
):
    personas = ["security", "correctness", "design", "tests"]
    env, _, result = failed_review(
        runner, tmp_path, run_files=failed_panel(personas, [failure] * 4)
    )
    assert result.returncode == 1
    expected = f"all 4 personas failed: {message}; check the model endpoint and key"
    assert f"scrutare action: {expected}\n" in result.stderr.decode()
    assert result.stdout.decode().startswith(
        f"::warning title=Scrutare review not posted::{expected} (scrutare: Panel failed"
    )
    assert expected in Path(env["GITHUB_STEP_SUMMARY"]).read_text()


def test_failure_names_mixed_provider_failures_generically(runner, tmp_path):
    failures = [CONNECTION, {"failure": {"reason": "http", "status": 401}}]
    _, _, result = failed_review(runner, tmp_path, run_files=failed_panel(["a", "b"], failures))
    assert ("all 2 personas failed: provider error; check the model endpoint and key"
            in result.stderr.decode())


def test_failure_does_not_blame_the_provider_when_a_persona_failed_otherwise(runner, tmp_path):
    files = failed_panel(["a", "b"], [CONNECTION] * 2)
    panel = json.loads(files["panel.json"])
    panel["initial"]["result"]["outcomes"][1]["reason"] = "output_cap"
    files["panel.json"] = json.dumps(panel)
    _, _, result = failed_review(runner, tmp_path, run_files=files)
    assert result.returncode == 1
    assert "personas failed" not in result.stderr.decode() + result.stdout.decode()


def test_failure_diagnosis_reads_no_session_outside_the_run(runner, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "stdout.jsonl").write_text(json.dumps({"type": "result", **CONNECTION}) + "\n")
    files = failed_panel(["a"], [{"failure": {"reason": "http", "status": 401}}])
    panel = json.loads(files["panel.json"])
    panel["initial"]["result"]["outcomes"][0]["artifact_directory"] = str(outside)
    files["panel.json"] = json.dumps(panel)
    _, _, result = failed_review(runner, tmp_path, run_files=files)
    stderr = result.stderr.decode()
    assert "all 1 personas failed: provider error;" in stderr
    assert "connection" not in stderr


def test_failure_diagnosis_refuses_a_symlinked_panel(runner, tmp_path):
    env, _, _, docker = review_context(runner, tmp_path, {"exit": 1, "stdout": ""})
    target = tmp_path / "panel-outside.json"
    target.write_text(failed_panel(["a"], [CONNECTION])["panel.json"])
    docker.write_text(docker.read_text().replace(
        "sys.stdout.buffer.write(raw)\n",
        f"(run / 'panel.json').symlink_to({str(target)!r})\nsys.stdout.buffer.write(raw)\n",
    ))
    result = invoke(env, "review")
    stderr = result.stderr.decode()
    assert result.returncode == 1
    assert "personas failed" not in stderr
    assert "exited with code 1 and wrote no stderr" in stderr
