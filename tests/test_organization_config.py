"""Operator-controlled inheritance, including real CLI capture and offline replay."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from test_app import settings
from test_app_http import environment
from test_app_worker import TrustedClient, claimed, cli_result, journal
from test_installed_review import wheel_cli as wheel_cli
from test_panel import install
from test_post_review import REF, CaptureClient

from scrutare.config import apply_operator_defaults, parse_config
from scrutare.engine.review import review_pr
from scrutare.interfaces import cli
from scrutare.interfaces.app import AppError
from scrutare.interfaces.app_server import load_settings
from scrutare.interfaces.app_worker import run_job
from scrutare.replay import replay_run

ROUTE = {"provider": "openai", "base_url": "https://models.example/v1", "model": "local"}
PR = "https://github.com/owner/repo/pull/12"


@pytest.fixture
def catalog():
    return {
        "version": 1,
        "defaults": {
            "personas": ["security", "senior-dev"],
            "models": {"default": ROUTE},
            "github": {"review_drafts": False, "paths": {"exclude": ["generated/**"]}},
        },
        "organizations": {
            "owner": {
                "defaults": {
                    "personas": ["security"],
                    "github": {"review_drafts": True},
                    "budgets": {"per_persona_tokens": 80000},
                },
                "repositories": {"repo": {"github": {"quiet_seconds": 10}}, "empty": {}},
            },
            "other": {"repositories": {"repo": {"strategy": "debate"}}},
        },
    }


def write(tmp_path, catalog, fragment=None):
    path = tmp_path / "orgs.yaml"
    path.write_text(catalog if isinstance(catalog, str) else yaml.safe_dump(catalog))
    args = ["--org-config", str(path)]
    if fragment is not None:
        config = tmp_path / "project.yaml"
        config.write_text(fragment if isinstance(fragment, str) else yaml.safe_dump(fragment))
        args += ["--config", str(config)]
    return args


def show(tmp_path, capsys, catalog, fragment=None, *, repo="Owner/REPO", error=None):
    args = ["config", "show", *write(tmp_path, catalog, fragment)]
    if repo is not None:
        args.extend(["--repository", repo])
    status = cli.main(args)
    output = capsys.readouterr()
    if error:
        assert status == 1, output
        assert output.out == ""
        assert error in output.err and "private-value" not in output.err
        return
    assert status == 0, output
    return json.loads(output.out)


def test_selected_layers_before_profile_and_rail_defaults(tmp_path, capsys, catalog):
    catalog["defaults"]["profile"] = "self-hosted@1"
    fragment = {"github": {"timing_footer": False, "paths": {"exclude": []}},
                "models": {"overrides": {"security": {"max_output_tokens": None}}}}
    result = show(tmp_path, capsys, catalog, fragment)
    config = result["config"]
    assert config["personas"] == ["security"]
    assert parse_config(json.dumps(config)).github.review_drafts is True
    assert config["github"]["quiet_seconds"] == 10
    assert config["github"]["timing_footer"] is False
    assert config["github"]["paths"]["exclude"] == []
    assert config["budgets"]["per_persona_tokens"] == 80000
    assert config["models"]["default"]["max_output_tokens"] == 20000
    assert config["models"]["overrides"]["security"]["max_output_tokens"] is None
    info = result["inheritance"]
    assert info["repository"] == "owner/repo"
    assert len(info["sha256"]) == 64
    sources = info["sources"]
    assert sources["github.review_drafts"] == "organization"
    assert sources["github.quiet_seconds"] == "repository"
    assert sources["github.paths.exclude"] == "file"
    assert sources["models.default.base_url"] == "defaults"
    assert sources["models.overrides.security.max_output_tokens"] == "file"
    assert sources["models.default.max_output_tokens"] == "profile"
    assert sources["models.overrides.security.model"] == "defaults"


def test_exact_selection_no_ambient_file_or_other_tenant_effect(
        tmp_path, capsys, catalog, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("scrutare.yaml").write_text("bad: input")
    before = show(tmp_path, capsys, catalog)
    assert before["config"]["strategy"] == "panel"
    catalog["organizations"]["other"]["defaults"] = {"personas": ["senior-dev"]}
    catalog["organizations"]["owner"]["repositories"]["empty"] = {"rounds": {"max": 4}}
    assert before == show(tmp_path, capsys, catalog)
    other = show(tmp_path, capsys, catalog, repo="other/repo")
    assert other["config"]["strategy"] == "debate"
    assert other["config"]["personas"] == ["senior-dev"]
    assert other["config"]["github"]["review_drafts"] is False
    owner = catalog["organizations"]["owner"]
    owner["policy"] = {"max_review_tokens": 999999}
    changed = show(tmp_path, capsys, catalog)
    assert before["config"] == changed["config"]
    assert before["inheritance"]["sha256"] != changed["inheritance"]["sha256"]


@pytest.mark.parametrize("repo", [None, "unknown/repo", "other/empty", "owner/repo2",
                                  "owner/../repo", "owner", "owner/.", "owner/*"])
def test_missing_or_unlisted_repository_fails_closed(tmp_path, capsys, catalog, repo):
    show(tmp_path, capsys, catalog, repo=repo, error="repository")


@pytest.mark.parametrize("fragment, message", [
    ("operator_defaults: {strategy: debate}", "operator_defaults"),
    ("strategy: panel\nstrategy: debate", "duplicate"),
    ("profile: private-value", "profile"),
    ("policy: {preview_only: false}", "unknown field"),
    ("models: {default: {api_key: private-value}}", "unknown field"),
    ("context: {enabled: 1}", "boolean"),
    ("github: {paths: {exclude: null}}", "list"),
    ("github: &loop {paths: *loop}", "recursive"),
])
def test_partials_use_existing_strict_parser(tmp_path, capsys, catalog, fragment, message):
    show(tmp_path, capsys, catalog, fragment, error=message)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"organizations": []}, {"extra": 4},
    {"defaults": {"operator_defaults": None}},
    {"policy": {"preview_only": 1}}, {"policy": {"max_review_tokens": True}},
    {"policy": {"allowed_routes": [{"model": "local"}]}},
    {"policy": {"locked": ["github.unknown"]}}, {"policy": {"allow_all": True}},
])
def test_malformed_catalog_rejected(tmp_path, capsys, catalog, change):
    show(tmp_path, capsys, catalog | change, error="org")


def test_case_collisions_and_duplicate_catalog_keys_are_rejected(tmp_path, capsys, catalog):
    owners = catalog["organizations"]
    owners["OWNER"] = {"repositories": {"repo": {}}}
    show(tmp_path, capsys, catalog, error="duplicate")
    del owners["OWNER"]
    owners["owner"]["repositories"]["Repo"] = {}
    show(tmp_path, capsys, catalog, error="duplicate")
    show(tmp_path, capsys, "version: 1\n" + yaml.safe_dump(catalog), error="duplicate")


@pytest.mark.parametrize("section, change", [
    ("default", {"model": "private-value"}), ("default", {"base_url": None}),
    ("default", {"provider": "anthropic"}),
    ("overrides", {"security": {"base_url": "https://models.example/v2"}}),
    ("overrides", {"security": {"base_url": None}}),
    ("overrides", {"security": {"model": "private-value"}}),
])
def test_no_project_route_change_even_before_preflight(tmp_path, capsys, catalog,
                                                      monkeypatch, section, change):
    def never(*args, **kwargs):
        pytest.fail("unauthorized target reached runtime")
    monkeypatch.setattr(cli, "preflight_review", never)
    args = write(tmp_path, catalog, {"models": {section: change}})
    assert cli.main(["review", "--pr", PR, *args]) == 1
    err = capsys.readouterr().err
    assert "route" in err and "private-value" not in err


def test_policy_intersection_after_defaults_and_explicit_narrowing(tmp_path, capsys, catalog):
    alternate = ROUTE | {"model": "alternate"}
    catalog["policy"] = {"allowed_routes": [ROUTE, alternate], "max_review_tokens": 600000,
                         "locked": ["github.paths.exclude"], "preview_only": True}
    owner = catalog["organizations"]["owner"]
    owner["policy"] = {"max_per_persona_tokens": 90000, "preview_only": False}
    override = {"models": {"overrides": {"security": {"model": "alternate"}}}}
    result = show(tmp_path, capsys, catalog, override)
    assert result["inheritance"]["preview_only"] is True
    owner["policy"]["allowed_routes"] = [ROUTE]
    show(tmp_path, capsys, catalog, override, error="route")
    show(tmp_path, capsys, catalog, {"context": {"enabled": True}}, error="review_max_tokens")
    show(tmp_path, capsys, catalog, {"budgets": {"per_persona_tokens": 90001}},
         error="per_persona_tokens")
    show(tmp_path, capsys, catalog, {"github": {"paths": {"exclude": []}}}, error="locked")
    owner["defaults"]["github"]["paths"] = {"exclude": []}
    show(tmp_path, capsys, catalog, error="locked")


def test_live_target_preview_only_and_replay_without_catalog(
        tmp_path, capsys, monkeypatch, catalog):
    monkeypatch.chdir(tmp_path)
    catalog["organizations"]["owner"]["policy"] = {"preview_only": True}
    args = write(tmp_path, catalog)
    assert cli.main(["review", "--pr", PR, *args]) == 1
    assert "--no-post" in capsys.readouterr().err
    assert not Path(".scrutare").exists()
    assert cli.main(["review", "--pr", PR.replace("owner", "unknown"), *args, "--no-post"]) == 1
    assert "repository" in capsys.readouterr().err
    info = show(tmp_path, capsys, catalog)["inheritance"]
    install(monkeypatch, {"security": ()})
    resolved = []
    def target(value):
        resolved.append(value)
        return REF
    async def capture(ref, config, **kwargs):
        assert ref == REF
        return await review_pr(ref, config, **kwargs, capture_client=CaptureClient())
    monkeypatch.setattr(cli, "resolve_pr", target)
    monkeypatch.setattr(cli, "review_pr", capture)
    # The panel is stubbed. Keep executable resolution real and independent of PATH.
    assert cli.main(["review", "--pr", "12", *args, "--no-post",
                     "--nare-executable", sys.executable]) == 0
    assert resolved == ["12"]
    result = json.loads(capsys.readouterr().out)
    run = Path(result["run_dir"])
    Path(args[1]).unlink()
    recorded = (run / "config.yaml").read_text()
    assert info["sha256"] in recorded
    assert "other" not in recorded and "orgs.yaml" not in recorded
    assert replay_run(run).exit_code == 0


class Project(TrustedClient):
    def configuration(self, repository, token):
        assert repository == "owner/repo"
        return b"github: {timing_footer: false}"


def test_app_inherits_once_and_hands_only_selected_snapshot_to_cli(
        tmp_path, catalog, monkeypatch):
    catalog["defaults"]["models"]["preflight"] = {"route": True}
    path = Path(write(tmp_path, catalog)[1])
    for key, value in environment(tmp_path).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SCRUTARE_APP_DEFAULT_STRATEGY", "iterative")
    monkeypatch.setenv("SCRUTARE_APP_ORG_CONFIG", str(path))
    app = load_settings()
    assert app.org_config == path
    store, job = claimed(tmp_path)
    checked = []

    def preflight(config, *args):
        checked.append(config)
        assert config.default_strategy == "iterative"
        assert config.github.timing_footer is False
        assert config.github.quiet_seconds == 10
        path.unlink()

    def runner(argv, **kwargs):
        raw = Path(argv[argv.index("--config") + 1]).read_bytes()
        assert b"other" not in raw and b"operator_defaults" not in raw
        assert "--org-config" not in argv and "SCRUTARE_APP_ORG_CONFIG" not in kwargs["env"]
        default = argv[argv.index("--operator-default-strategy") + 1]
        assert [parse_config(apply_operator_defaults(raw, default))] == checked
        return subprocess.CompletedProcess(argv, 0, cli_result(journal(kwargs, None)), b"")

    run_job(app, store, job, client=Project(), runner=runner, preflight=preflight)
    assert store.get(job["id"])["status"] == "posted"
    with pytest.raises(AppError):
        load_settings()


@pytest.mark.parametrize("reason", ["origin", "preview_only", "unlisted", "missing"])
def test_app_applies_both_operator_and_organization_restrictions(tmp_path, catalog, reason):
    if reason == "origin":
        catalog["defaults"]["models"]["default"] = ROUTE | {"base_url": "https://other.example"}
    if reason == "unlisted":
        del catalog["organizations"]["owner"]
    if reason == "preview_only":
        catalog["policy"] = {"preview_only": True}
    catalog["defaults"]["models"]["preflight"] = {"route": True}
    path = Path(write(tmp_path, catalog)[1])
    if reason == "missing":
        path.unlink()
    app = replace(settings(tmp_path), org_config=path)
    store, job = claimed(tmp_path)

    def never(*args, **kwargs):
        pytest.fail("unapproved review reached preflight or CLI")

    run_job(app, store, job, client=Project(), runner=never, preflight=never)
    saved = store.get(job["id"])
    assert saved["status"] == "failed" and saved["result"]["delivery"] == "not_sent"
    assert ("origin" if reason == "origin" else "org") in saved["result"]["error"]


def test_catalog_can_supply_only_policy_and_let_project_choose_an_approved_model(
        tmp_path, capsys, catalog):
    del catalog["defaults"]["models"]
    catalog["policy"] = {"allowed_routes": [ROUTE]}
    result = show(tmp_path, capsys, catalog, {"models": {"default": ROUTE}})
    assert result["config"]["models"]["default"] == ROUTE
    show(tmp_path, capsys, catalog, {"models": {"default": {"model": "local"}}}, error="route")


def test_missing_explicit_project_never_falls_back_and_target_is_offline_only(
        tmp_path, capsys, catalog):
    args = write(tmp_path, catalog)
    assert cli.main(["config", "show", "--repository", "owner/repo", *args,
                     "--config", str(tmp_path / "missing")]) == 1
    assert "cannot read config file" in capsys.readouterr().err
    assert cli.main(["config", "show", "--repository", "owner/repo"]) == 1
    assert "--org-config" in capsys.readouterr().err
    assert cli.main(["review", "--pr", PR, "--repository", "other/repo", *args]) == 2
    assert "unrecognized" in capsys.readouterr().err


def test_skill_previews_the_same_inherited_path_filters_and_roster(tmp_path, catalog):
    from test_priority_skill import preview

    args = write(tmp_path, catalog, {"github": {"timing_footer": False}})
    common = [*args[:2], "--repository", "owner/repo"]
    assert preview("src/change.py", *common, config=args[3])["reviewers"] == ["security"]
    assert not preview("generated/change.py", *common, config=args[3])["reviewers"]
    assert "repository" in preview("a.py", *args[:2], config=args[3], expected=2)


def test_mcp_operator_catalog_cannot_be_selected_or_bypassed_by_caller(
        tmp_path, monkeypatch, catalog):
    from test_mcp import call, request

    from scrutare.interfaces import mcp

    def never(*args, **kwargs):
        pytest.fail("MCP preflight started")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mcp, "preflight_review", never)
    catalog["policy"] = {"preview_only": True}
    path = write(tmp_path, catalog)[1]
    monkeypatch.setenv("SCRUTARE_MCP_ORG_CONFIG", path)
    Path("scrutare.yaml").write_text("{}")
    params = {"name": "review", "arguments": {"pr": PR}}
    response = call(request("tools/call", params))["result"]
    assert response["isError"] and "preview_only" in response["content"][0]["text"]
    params["arguments"]["org_config"] = path
    assert call(request("tools/call", params))["error"]["code"] == -32602


def test_expanding_yaml_aliases_are_refused_before_digest(tmp_path, capsys, catalog):
    aliases = ["a: &a [x, y]"] + [
        f"{cur}: &{cur} [*{prev}, *{prev}]" for prev, cur in zip("abcdefghijklmnop",
                                                               "bcdefghijklmnopq")]
    show(tmp_path, capsys, catalog, "github:\n  " + "\n  ".join(aliases), error="expansion")


def test_installed_offline_example_resolves_three_isolated_projects(wheel_cli, tmp_path):
    _, _, cli_path, _ = wheel_cli
    example = Path(__file__).resolve().parents[1] / "examples" / "organizations.yaml"
    results = {}
    for repository in ("example-org/service", "example-org/library", "second-org/service"):
        result = subprocess.run(
            [cli_path, "config", "show", "--org-config", example, "--repository", repository],
            cwd=tmp_path, capture_output=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report["inheritance"]["preview_only"]
        assert report["inheritance"]["repository"] == repository
        results[repository] = report["config"]
    assert results["example-org/service"]["personas"] == ["senior-dev", "security"]
    assert results["example-org/library"]["personas"] == ["senior-dev"]
    first = results["example-org/service"]["models"]["default"]
    other = results["second-org/service"]["models"]["default"]
    assert first["model"] != other["model"] and first["base_url"] != other["base_url"]
    assert not list(tmp_path.iterdir())
