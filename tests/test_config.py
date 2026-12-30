"""Configuration boundary tests with literal, independently specified expectations."""

import subprocess
import sys
from dataclasses import FrozenInstanceError

import pytest
import yaml

from scrutare.config import ConfigError, PersonaDefinition, VerdictSettings, parse_config

MINIMAL = "models:\n  default:\n    model: test-model\n"
SPEC_EXAMPLE = """
strategy: panel
rounds: {max: 3}
personas: [senior-dev, junior-dev, security, devops]
budgets: {per_persona_tokens: 100000, review_max_tokens: 500000}
models:
  default: {provider: anthropic, base_url: null, model: test-model}
  overrides:
    security: {provider: openai, base_url: https://litellm.internal/v1, model: secure-model}
verdict:
  blocking_categories: [correctness, security, regression]
  advisory_categories: [style, consistency, docs]
github:
  post_mode: review
  human_reviewers: []
  paths: {include: [], exclude: ["docs/**", "*.md"]}
"""


def test_programmatic_verdict_settings_canonicalize_immutable_category_order():
    settings = VerdictSettings(
        ("docs", "style"), ("consistency", "regression", "security", "correctness")
    )
    assert settings.blocking_categories == ("style", "docs")
    assert settings.advisory_categories == ("correctness", "security", "regression", "consistency")
    with pytest.raises(FrozenInstanceError):
        settings.blocking_categories = ()


@pytest.mark.parametrize("field", ["blocking_categories", "advisory_categories"])
@pytest.mark.parametrize("value", [None, [], {}, "secret-category", 1, True])
def test_programmatic_verdict_settings_require_tuples(field, value):
    with pytest.raises(ConfigError, match=f"verdict.{field}: expected a tuple") as error:
        VerdictSettings(**{field: value})
    assert "secret-category" not in str(error.value)


@pytest.mark.parametrize("field", ["blocking_categories", "advisory_categories"])
@pytest.mark.parametrize("value", [None, [], {}, "secret-category", 1, True, " "])
def test_programmatic_verdict_settings_reject_invalid_categories(field, value):
    with pytest.raises(ConfigError, match=rf"verdict.{field}\[0\]") as error:
        VerdictSettings(**{field: (value,)})
    assert "secret-category" not in str(error.value)


@pytest.mark.parametrize("field", ["blocking_categories", "advisory_categories"])
def test_programmatic_verdict_settings_reject_duplicate_categories(field):
    with pytest.raises(ConfigError, match=rf"verdict.{field}\[1\]: duplicate category"):
        VerdictSettings(**{field: ("style", "style")})


@pytest.mark.parametrize("blocking,advisory,diagnostic", [
    (("correctness", "security", "regression", "style"),
     ("style", "consistency", "docs"), "must not overlap"),
    (("correctness", "security"), ("style", "consistency", "docs"),
     "partition missing: regression"),
    ((), (), "partition missing"),
])
def test_programmatic_verdict_settings_require_complete_disjoint_partition(
    blocking, advisory, diagnostic
):
    with pytest.raises(ConfigError, match=diagnostic):
        VerdictSettings(blocking, advisory)


def test_minimal_config_resolves_spec_defaults():
    from scrutare.config import parse_config

    config = parse_config(MINIMAL)
    assert config.strategy == "panel"
    assert config.rounds.max == 3
    assert config.personas == ("senior-dev", "junior-dev", "security", "devops")
    assert config.budgets.per_persona_tokens == 100000
    assert config.budgets.review_max_tokens == 500000
    assert config.models.default.provider == "anthropic"
    assert config.models.default.base_url is None
    assert config.models.default.model == "test-model"
    assert config.models.for_persona("security") == config.models.default
    assert config.verdict.blocking_categories == ("correctness", "security", "regression")
    assert config.verdict.advisory_categories == ("style", "consistency", "docs")
    assert config.github.post_mode == "comment"
    assert config.github.inline_comments == "all"
    assert "inline_comments" not in config.to_dict()["github"]
    assert config.github.human_reviewers == ()
    assert config.github.paths.include == ()
    assert config.github.paths.exclude == (
        "docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock",
        "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**",
        "*.min.js", "*.min.css", "*.snap")
    assert config.github.paths.exclude_generated is True
    with pytest.raises(FrozenInstanceError):
        config.strategy = "debate"


def test_complete_spec_example_resolves_override():
    from scrutare.config import parse_config

    config = parse_config(SPEC_EXAMPLE.encode())
    rail = config.models.for_persona("security")
    assert (rail.provider, rail.base_url, rail.model) == (
        "openai",
        "https://litellm.internal/v1",
        "secure-model",
    )
    assert config.models.for_persona("devops").model == "test-model"


def test_load_config_reads_bytes_from_path(tmp_path):
    from scrutare.config import load_config

    path = tmp_path / "scrutare.yaml"
    path.write_bytes(MINIMAL.encode())
    assert load_config(path).models.default.model == "test-model"


def configured(**fields):
    return {"models": {"default": {"model": "test-model"}}, **fields}


@pytest.mark.parametrize(
    "fields,path,accepted",
    [
        ({"models": {"default": {}}}, "models.default.model", "nonempty string"),
        ({"models": {}}, "models.default.model", "nonempty string"),
        ({"strategy": "secret-unknown"}, "strategy", "panel, iterative, debate"),
        ({"strategy": 1}, "strategy", "string"),
        (
            {"models": {"default": {"model": "m", "provider": "secret-provider"}}},
            "models.default.provider",
            "anthropic, openai",
        ),
        ({"github": {"post_mode": "unknown"}}, "github.post_mode", "review, comment"),
        ({"github": {"inline_comments": False}}, "github.inline_comments", "all or blocking"),
        ({"personas": ["unknown"]}, "personas[0]", "senior-dev"),
        ({"personas": []}, "personas", "at least one"),
        ({"personas": ["security", "security"]}, "personas[1]", "duplicate"),
        (
            {"personas": ["security", {"name": "security", "system_prompt": "secret-prompt"}]},
            "personas[1].name",
            "duplicate",
        ),
        ({"personas": [{}]}, "personas[0].name", "nonempty string"),
        ({"personas": [{"name": "custom"}]}, "personas[0].system_prompt", "nonempty string"),
        (
            {"personas": [{"name": "../../secret", "system_prompt": "secret-prompt"}]},
            "personas[0].name",
            "slug",
        ),
        ({"personas": [5]}, "personas[0]", "mapping"),
        (
            {"models": {"default": {"model": "m"}, "overrides": {"absent": {}}}},
            "models.overrides.absent",
            "configured persona",
        ),
        (
            {
                "personas": ["security"],
                "models": {"default": {"model": "m"}, "overrides": {"devops": {}}},
            },
            "models.overrides.devops",
            "configured persona",
        ),
    ],
)
def test_invalid_fields_have_actionable_safe_diagnostics(fields, path, accepted):
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(configured(**fields)))
    message = str(error.value)
    assert path in message
    assert accepted in message
    assert "secret" not in message


@pytest.mark.parametrize(
    "path",
    [
        "rounds",
        "budgets",
        "models",
        "models.default",
        "models.overrides",
        "verdict",
        "github",
        "github.paths",
        "models.overrides.security",
    ],
)
@pytest.mark.parametrize("value", [None, [], "wrong", 3])
def test_sections_require_mappings(path, value):
    raw = configured()
    set_field(raw, path, value)
    with pytest.raises(ConfigError, match=path):
        parse_config(yaml.safe_dump(raw))


def set_field(raw, path, value):
    section = raw
    parts = path.split(".")
    for part in parts[:-1]:
        section = section.setdefault(part, {})
    section[parts[-1]] = value


@pytest.mark.parametrize(
    "path",
    [
        "personas",
        "github.human_reviewers",
        "github.paths.include",
        "github.paths.exclude",
        "verdict.blocking_categories",
        "verdict.advisory_categories",
    ],
)
@pytest.mark.parametrize("value", [None, {}, "wrong", 3])
def test_collection_fields_require_lists(path, value):
    raw = configured()
    set_field(raw, path, value)
    with pytest.raises(ConfigError, match=path):
        parse_config(yaml.safe_dump(raw))


@pytest.mark.parametrize(
    "path",
    [
        "rounds.max",
        "budgets.per_persona_tokens",
        "budgets.review_max_tokens",
    ],
)
@pytest.mark.parametrize("value", [None, True, False, 1.0, 0, -1, "3", [], {}])
def test_bounds_require_positive_integers_excluding_booleans(path, value):
    raw = configured()
    set_field(raw, path, value)
    with pytest.raises(ConfigError, match=path):
        parse_config(yaml.safe_dump(raw))


@pytest.mark.parametrize(
    "path",
    [
        "models.default.model",
        "models.default.provider",
        "models.overrides.security.model",
        "models.overrides.security.provider",
        "github.post_mode",
        "strategy",
    ],
)
@pytest.mark.parametrize("value", [None, "", "  ", True, 5, [], {}])
def test_required_strings_reject_invalid_values(path, value):
    raw = configured()
    set_field(raw, path, value)
    with pytest.raises(ConfigError, match=path):
        parse_config(yaml.safe_dump(raw))


@pytest.mark.parametrize(
    "path",
    [
        "github.human_reviewers",
        "github.paths.include",
        "github.paths.exclude",
    ],
)
@pytest.mark.parametrize("value", [None, True, 5, {}, [], "", "  "])
def test_string_lists_reject_invalid_members(path, value):
    raw = configured()
    set_field(raw, path, [value])
    with pytest.raises(ConfigError, match=path):
        parse_config(yaml.safe_dump(raw))


@pytest.mark.parametrize(
    "path",
    [
        "unexpected",
        "rounds.unexpected",
        "budgets.unexpected",
        "models.unexpected",
        "models.default.unexpected",
        "models.overrides.security.unexpected",
        "verdict.unexpected",
        "github.unexpected",
        "github.paths.unexpected",
    ],
)
def test_unknown_fields_rejected_at_each_section(path):
    raw = configured()
    set_field(raw, path, "secret-value")
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(raw))
    assert path in str(error.value)
    assert "unknown field" in str(error.value)
    assert "secret-value" not in str(error.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", ""),
        ("name", None),
        ("name", 3),
        ("name", "has spaces"),
        ("system_prompt", ""),
        ("system_prompt", "  "),
        ("system_prompt", 3),
        ("system_prompt", None),
        ("unexpected", "secret-prompt"),
    ],
)
def test_inline_definition_validation(field, value):
    persona = {"name": "custom", "system_prompt": "secret-prompt", field: value}
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(configured(personas=[persona])))
    assert f"personas[0].{field}" in str(error.value)
    assert "secret-prompt" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "",
        " ",
        "https://",
        "ftp://example.com",
        "example.com",
        "http:///path",
        "http://[",
        "https://host:wrong",
        "https://host:99999",
        "https://bad host",
        4,
        [],
        {},
        True,
    ],
)
@pytest.mark.parametrize("path", ["models.default.base_url", "models.overrides.security.base_url"])
def test_model_urls_require_http_or_https_host(path, url):
    raw = configured()
    set_field(raw, path, url)
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(raw))
    assert path in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        None,
        "http://localhost:8000/v1",
        "http://127.0.0.1:11434",
        "https://models.internal/v1",
        "http://[::1]:8000/v1",
    ],
)
def test_local_and_https_model_urls_are_allowed(url):
    config = parse_config(yaml.safe_dump({"models": {"default": {"model": "m", "base_url": url}}}))
    assert config.models.default.base_url == url


@pytest.mark.parametrize(
    "blocking,advisory,path",
    [
        (["unknown"], ["style", "consistency", "docs"], "verdict.blocking_categories[0]"),
        (["correctness", "security", "regression"], ["unknown"], "verdict.advisory_categories[0]"),
        (
            ["correctness", "correctness", "security", "regression"],
            ["style", "consistency", "docs"],
            "verdict.blocking_categories[1]",
        ),
        (
            ["correctness", "security", "regression"],
            ["style", "style", "consistency", "docs"],
            "verdict.advisory_categories[1]",
        ),
        (
            ["correctness", "security", "regression", "style"],
            ["style", "consistency", "docs"],
            "verdict",
        ),
        (["correctness", "security"], ["style", "consistency", "docs"], "verdict"),
        ([None], ["style", "consistency", "docs"], "verdict.blocking_categories[0]"),
    ],
)
def test_category_partition_validation(blocking, advisory, path):
    raw = configured(verdict={"blocking_categories": blocking, "advisory_categories": advisory})
    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(raw))
    assert path in str(error.value)


def test_category_reclassification_is_normalized_and_roundtrips():
    raw = configured(
        verdict={
            "blocking_categories": ["docs", "security"],
            "advisory_categories": ["style", "regression", "consistency", "correctness"],
        }
    )
    config = parse_config(yaml.safe_dump(raw))
    assert config.verdict.blocking_categories == ("security", "docs")
    assert config.verdict.advisory_categories == (
        "correctness",
        "regression",
        "style",
        "consistency",
    )
    assert parse_config(yaml.safe_dump(config.to_dict())) == config


def test_empty_category_side_is_valid_when_other_side_covers_vocabulary():
    raw = configured(
        verdict={
            "blocking_categories": [],
            "advisory_categories": [
                "docs",
                "style",
                "security",
                "consistency",
                "regression",
                "correctness",
            ],
        }
    )
    config = parse_config(yaml.safe_dump(raw))
    assert config.verdict.blocking_categories == ()
    assert config.verdict.advisory_categories == (
        "correctness",
        "security",
        "regression",
        "style",
        "consistency",
        "docs",
    )


def test_model_override_inherits_omissions_and_null_clears_url():
    raw = configured(
        models={
            "default": {"provider": "openai", "base_url": "http://localhost:8000/v1", "model": "m"},
            "overrides": {
                "security": {"base_url": None},
                "devops": {"model": "other"},
                "junior-dev": {},
                "senior-dev": {"provider": "anthropic"},
            },
        }
    )
    config = parse_config(yaml.safe_dump(raw))
    assert config.models.for_persona("security").base_url is None
    assert config.models.for_persona("security").model == "m"
    assert config.models.for_persona("security").provider == "openai"
    assert config.models.for_persona("devops").base_url == "http://localhost:8000/v1"
    assert config.models.for_persona("devops").model == "other"
    assert config.models.for_persona("junior-dev") == config.models.default
    assert config.models.for_persona("senior-dev").provider == "anthropic"


def test_canonical_settings_include_custom_personas_and_effective_defaults():
    raw = configured(
        strategy="debate",
        rounds={"max": 4},
        budgets={"per_persona_tokens": 1, "review_max_tokens": 2},
        personas=[{"name": "custom", "system_prompt": "Keep this prompt.\n"}],
        models={"default": {"model": "m"}, "overrides": {"custom": {"model": "c"}}},
        github={
            "post_mode": "comment",
            "human_reviewers": ["alice"],
            "paths": {"include": ["src/**"], "exclude": []},
        },
    )
    config = parse_config(yaml.safe_dump(raw))
    assert config.personas == (PersonaDefinition("custom", "Keep this prompt.\n"),)
    canonical = config.to_dict()
    assert canonical == {
        "strategy": "debate",
        "rounds": {"max": 4},
        "personas": raw["personas"],
        "budgets": {"per_persona_tokens": 1, "review_max_tokens": 2},
        "models": {
            "default": {"provider": "anthropic", "base_url": None, "model": "m"},
            "overrides": {"custom": {"provider": "anthropic", "base_url": None, "model": "c"}},
        },
        "verdict": {
            "blocking_categories": ["correctness", "security", "regression"],
            "advisory_categories": ["style", "consistency", "docs"],
        },
        "github": {
            "post_mode": "comment",
            "human_reviewers": ["alice"],
            "paths": {"include": ["src/**"], "exclude": []},
        },
    }
    assert parse_config(yaml.safe_dump(canonical)) == config
    canonical["github"]["paths"]["exclude"].append("mutated")
    assert config.github.paths.exclude == ()


@pytest.mark.parametrize("strategy", ["panel", "iterative", "debate"])
def test_all_approved_strategies_are_accepted(strategy):
    assert parse_config(yaml.safe_dump(configured(strategy=strategy))).strategy == strategy


@pytest.mark.parametrize(
    "data",
    [
        "",
        "null",
        "[]",
        "5",
        "secret-value",
        "models: [secret-value",
        "[secret-value",
        "!!python/object/apply:os.system ['secret-value']",
        "models: !secret-tag value",
        b"models: \xff",
        "models: {}\n---\nmodels: {}",
        "&loop {rounds: *loop}",
        "models: {default: {model: !!int secret-value}}",
        "models: {default: {model: !!bool secret-value}}",
        "models: {default: {model: !!timestamp 2026-99-99}}",
        "models: {default: {model: !!timestamp secret-value}}",
        'models: {default: {model: !!int ""}}',
    ],
)
def test_yaml_failures_are_config_errors_without_source_values(data):
    with pytest.raises(ConfigError) as error:
        parse_config(data)
    message = str(error.value)
    assert "config" in message
    assert len(message) < 250
    assert "secret" not in message
    assert "os.system" not in message


@pytest.mark.parametrize(
    "data,path",
    [
        ("strategy: panel\nstrategy: debate\n", "strategy"),
        ("rounds: {max: 2, max: 3}", "rounds.max"),
        ("budgets: {per_persona_tokens: 1, per_persona_tokens: 2}", "budgets.per_persona_tokens"),
        ("models: {default: {}, default: {}}", "models.default"),
        ("models: {default: {model: secret-one, model: secret-two}}", "models.default.model"),
        ("models: {overrides: {security: {}, security: {}}}", "models.overrides.security"),
        (
            "models: {overrides: {security: {provider: openai, provider: anthropic}}}",
            "models.overrides.security.provider",
        ),
        (
            "verdict: {blocking_categories: [], blocking_categories: []}",
            "verdict.blocking_categories",
        ),
        ("github: {post_mode: review, post_mode: comment}", "github.post_mode"),
        ("github: {paths: {include: [], include: []}}", "github.paths.include"),
        (
            "personas: [{name: secret-one, name: secret-two, system_prompt: secret-prompt}]",
            "personas[0].name",
        ),
    ],
)
def test_duplicate_yaml_keys_are_rejected_with_full_path(data, path):
    with pytest.raises(ConfigError) as error:
        parse_config(data)
    assert path in str(error.value)
    assert "duplicate key" in str(error.value)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "data,path",
    [
        ("1: secret-value", "config"),
        ("null: secret-value", "config"),
        ("? [a, b]\n: secret-value", "config"),
        ("rounds: {true: secret-value}", "rounds"),
        ("models: {default: {false: secret-value}}", "models.default"),
        ("models: {overrides: {1: secret-value}}", "models.overrides"),
        ("personas: [{name: custom, system_prompt: secret-prompt, 3: bad}]", "personas[0]"),
    ],
)
def test_nonstring_yaml_keys_are_rejected_before_construction(data, path):
    with pytest.raises(ConfigError) as error:
        parse_config(data)
    assert path in str(error.value)
    assert "keys must be strings" in str(error.value)
    assert "secret" not in str(error.value)


def test_yaml_aliases_cannot_hide_duplicate_keys():
    data = (
        "models:\n  default: &rail {model: secret-one, model: secret-two}\n"
        "  overrides:\n    security: *rail\n"
    )
    with pytest.raises(ConfigError, match="models.default.model: duplicate key"):
        parse_config(data)


def test_large_acyclic_alias_graph_reaches_schema_validation_promptly():
    data = "a0: &a0 [secret-leaf]\n" + "".join(
        f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]\n" for i in range(1, 41)
    )
    # A compact graph must not expand into trillions of validation visits.
    # Isolate the parse so a regression is killed, with ample CI startup time.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from scrutare.config import ConfigError, parse_config

try:
    parse_config(sys.stdin.read())
except ConfigError as error:
    print(error)
else:
    raise AssertionError("Expected schema validation to reject unknown fields")
""",
        ],
        input=data,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert "a0: unknown field" in result.stdout
    assert "secret-leaf" not in result.stdout
    assert result.stderr == ""


def test_nonrecursive_mapping_and_sequence_aliases_are_valid_config():
    config = parse_config(
        "models:\n"
        "  default: &rail {provider: openai, model: alias-model}\n"
        "  overrides: {security: *rail, devops: *rail}\n"
        "github:\n"
        "  paths: {include: &paths [src/**, tests/**], exclude: *paths}\n"
    )
    for name in ("security", "devops"):
        rail = config.models.for_persona(name)
        assert (rail.provider, rail.base_url, rail.model) == ("openai", None, "alias-model")
    assert config.github.paths.include == ("src/**", "tests/**")
    assert config.github.paths.exclude == ("src/**", "tests/**")


@pytest.mark.parametrize(
    "data",
    [
        "models: &loop {default: *loop}",
        "github: {paths: {include: &loop [*loop]}}",
        "github: &loop {paths: {include: [*loop]}}",
    ],
)
def test_recursive_mapping_and_sequence_aliases_are_rejected(data):
    with pytest.raises(ConfigError, match="config: recursive YAML aliases are not supported"):
        parse_config(data)


def test_missing_model_is_actionable():
    with pytest.raises(ConfigError, match="models.default.model: expected a nonempty string"):
        parse_config("{}")


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_load_config_io_errors_are_concise_config_errors(tmp_path, kind):
    from scrutare.config import load_config

    path = tmp_path / "scrutare.yaml"
    if kind == "directory":
        path.mkdir()
    with pytest.raises(ConfigError, match="config: cannot read configuration file"):
        load_config(path)


def test_invalid_path_is_a_config_error():
    from pathlib import Path

    from scrutare.config import load_config

    with pytest.raises(ConfigError, match="config: cannot read configuration file"):
        load_config(Path("bad\x00path"))


MODEL = "models: {default: {model: test-model}}\n"


def test_replies_are_off_by_default_and_absent_from_canonical_configuration():
    config = parse_config(MODEL + "strategy: iterative\n")
    assert config.replies.enabled is False and config.replies.trust == "write"
    assert "replies" not in config.to_dict()
    explicit = parse_config(MODEL + "strategy: iterative\nreplies: {enabled: false}\n")
    assert explicit.to_dict() == config.to_dict()


def test_enabled_replies_round_trip_with_their_trust_policy():
    config = parse_config(
        MODEL + "strategy: iterative\nreplies: {enabled: true, trust: anyone}\n")
    assert config.replies.enabled is True and config.replies.trust == "anyone"
    assert config.to_dict()["replies"] == {"enabled": True, "trust": "anyone"}
    assert parse_config(yaml.safe_dump(config.to_dict())) == config
    default = parse_config(MODEL + "strategy: iterative\nreplies: {enabled: true}\n")
    assert default.to_dict()["replies"] == {"enabled": True, "trust": "write"}


@pytest.mark.parametrize("strategy", ["panel", "debate"])
def test_replies_are_refused_outside_iterative(strategy):
    with pytest.raises(ConfigError, match="replies.enabled: requires strategy iterative"):
        parse_config(MODEL + f"strategy: {strategy}\nreplies: {{enabled: true}}\n")
    # The disabled setting stays valid everywhere.
    assert parse_config(MODEL + f"strategy: {strategy}\nreplies: {{enabled: false}}\n")


@pytest.mark.parametrize(("text", "field"), [
    ("replies: {enabled: yes-please}", "replies.enabled"),
    ("replies: {enabled: 1}", "replies.enabled"),
    ("replies: {trust: owners}", "replies.trust"),
    ("replies: {trust: 3}", "replies.trust"),
    ("replies: {budget: 9}", "replies.budget"),
    ("replies: []", "replies"),
])
def test_invalid_reply_settings_name_their_field(text, field):
    with pytest.raises(ConfigError, match=field):
        parse_config(MODEL + "strategy: iterative\n" + text + "\n")


def test_explicit_exclude_replaces_the_default_list():
    defaults = parse_config(MINIMAL).github.paths.exclude
    replaced = parse_config(MINIMAL + 'github: {paths: {exclude: ["*.lock"]}}\n')
    assert replaced.github.paths.exclude == ("*.lock",)
    assert replaced.to_dict()["github"]["paths"] == {"include": [], "exclude": ["*.lock"]}
    assert parse_config(MINIMAL + "github: {paths: {exclude: []}}\n").github.paths.exclude == ()
    # The documented way to keep the defaults and add one: the full list, plus the addition.
    listed = ", ".join(f'"{pattern}"' for pattern in defaults)
    kept = parse_config(MINIMAL + f'github: {{paths: {{exclude: [{listed}, "*.pb.go"]}}}}\n')
    assert kept.github.paths.exclude == defaults + ("*.pb.go",)
    # Generated-file detection is its own setting, which an explicit list leaves on.
    assert replaced.github.paths.exclude_generated is True


def test_exclude_generated_is_a_recorded_boolean_only_when_turned_off():
    import json

    default = parse_config(MINIMAL)
    assert "exclude_generated" not in default.to_dict()["github"]["paths"]
    off = parse_config(MINIMAL + "github: {paths: {exclude_generated: false}}\n")
    assert off.github.paths.exclude_generated is False
    assert off.to_dict()["github"]["paths"]["exclude_generated"] is False
    assert parse_config(json.dumps(off.to_dict())) == off
    for value in ("'false'", "1", "[]", "null"):
        with pytest.raises(ConfigError, match="github.paths.exclude_generated"):
            parse_config(MINIMAL + f"github: {{paths: {{exclude_generated: {value}}}}}\n")


def test_review_drafts_and_require_checks_default_off():
    """Without the settings every draft and every head is reviewed, as before (#111)."""
    config = parse_config(MINIMAL)
    assert config.github.review_drafts is True
    assert config.github.require_checks == ()
    assert config.github.checks_timeout_seconds == 3600
    # The recorded configuration keeps its bytes: the new fields appear only when set.
    assert set(config.to_dict()["github"]) == {"post_mode", "human_reviewers", "paths"}


def test_hold_settings_parse_record_and_round_trip():
    import json

    config = parse_config(MINIMAL + "github:\n  review_drafts: false\n"
                          "  require_checks: [test, lint]\n  checks_timeout_seconds: 900\n")
    assert config.github.review_drafts is False
    assert config.github.require_checks == ("test", "lint")
    assert config.github.checks_timeout_seconds == 900
    recorded = config.to_dict()["github"]
    assert recorded["review_drafts"] is False
    assert recorded["require_checks"] == ["test", "lint"]
    assert recorded["checks_timeout_seconds"] == 900
    assert parse_config(json.dumps(config.to_dict())) == config
    # A timeout without named checks is recorded too, so a replay sees the same settings.
    timeout = parse_config(MINIMAL + "github: {checks_timeout_seconds: 60}\n")
    assert timeout.to_dict()["github"]["checks_timeout_seconds"] == 60


@pytest.mark.parametrize(("text", "field"), [
    ("github: {review_drafts: 'false'}", "github.review_drafts"),
    ("github: {review_drafts: null}", "github.review_drafts"),
    ("github: {require_checks: test}", "github.require_checks"),
    ("github: {require_checks: ['']}", r"github.require_checks\[0\]"),
    ("github: {require_checks: [test, test]}", "github.require_checks"),
    ("github: {require_checks: [" + ", ".join(f"c{i}" for i in range(21)) + "]}",
     "github.require_checks"),
    ("github: {require_checks: ['" + "x" * 201 + "']}", "github.require_checks"),
    ("github: {checks_timeout_seconds: 0}", "github.checks_timeout_seconds"),
    ("github: {checks_timeout_seconds: 1.5}", "github.checks_timeout_seconds"),
    ("github: {checks_timeout_seconds: true}", "github.checks_timeout_seconds"),
    ("github: {checks_timeout_seconds: 86401}", "github.checks_timeout_seconds"),
])
def test_invalid_hold_settings_name_their_field(text, field):
    with pytest.raises(ConfigError, match=field):
        parse_config(MINIMAL + text + "\n")


def test_quiet_period_and_stopping_superseded_reviews_default_off():
    """The quiet period defaults to zero and stopping is opt-in (#112)."""
    config = parse_config(MINIMAL)
    assert config.github.quiet_seconds == 0
    assert config.github.stop_superseded is False
    assert set(config.to_dict()["github"]) == {"post_mode", "human_reviewers", "paths"}


def test_quiet_period_and_stopping_parse_record_and_round_trip():
    import json

    config = parse_config(MINIMAL + "github: {quiet_seconds: 90, stop_superseded: true}\n")
    assert (config.github.quiet_seconds, config.github.stop_superseded) == (90, True)
    recorded = config.to_dict()["github"]
    assert (recorded["quiet_seconds"], recorded["stop_superseded"]) == (90, True)
    assert parse_config(json.dumps(config.to_dict())) == config


@pytest.mark.parametrize(("text", "field"), [
    ("github: {quiet_seconds: -1}", "github.quiet_seconds"),
    ("github: {quiet_seconds: 3601}", "github.quiet_seconds"),
    ("github: {quiet_seconds: 1.5}", "github.quiet_seconds"),
    ("github: {quiet_seconds: true}", "github.quiet_seconds"),
    ("github: {stop_superseded: 'yes'}", "github.stop_superseded"),
    ("github: {stop_superseded: null}", "github.stop_superseded"),
])
def test_invalid_debounce_settings_name_their_field(text, field):
    with pytest.raises(ConfigError, match=field):
        parse_config(MINIMAL + text + "\n")


# Operator default strategy (#110): the App's operator may name a strategy for files that
# name none. The run records which default applied, and an explicit strategy is untouched.

REFUSES_ITERATIVE = (MINIMAL + "context: {enabled: true}\nfindings: {evidence: v2, "
                     "assessment: {enabled: true, tokens: 100, overrun: fallback}}\n")


def test_operator_default_strategy_is_recorded_and_parses_back():
    import json

    assert "operator_defaults" not in parse_config(MINIMAL).to_dict()
    config = parse_config(MINIMAL + "operator_defaults: {strategy: iterative}\n")
    assert (config.strategy, config.default_strategy) == ("iterative", "iterative")
    recorded = config.to_dict()
    assert recorded["operator_defaults"] == {"strategy": "iterative"}
    assert recorded["strategy"] == "iterative"
    assert parse_config(json.dumps(recorded)) == config


@pytest.mark.parametrize(("text", "field"), [
    ("strategy: panel\noperator_defaults: {strategy: iterative}", "operator_defaults.strategy"),
    ("operator_defaults: {strategy: fast}", "operator_defaults.strategy"),
    ("operator_defaults: {strategy: null}", "operator_defaults.strategy"),
    ("operator_defaults: {rounds: 2}", "operator_defaults"),
    ("operator_defaults: iterative", "operator_defaults"),
])
def test_invalid_operator_defaults_name_their_field(text, field):
    with pytest.raises(ConfigError, match=field):
        parse_config(MINIMAL + text + "\n")


def test_operator_default_strategy_fills_only_a_file_that_names_none():
    from dataclasses import replace

    from scrutare.config import apply_operator_defaults

    raw = MINIMAL.encode() + b"rounds: {max: 2}  # kept\n"
    assert apply_operator_defaults(raw, None) == raw
    explicit = b"strategy: panel\n" + raw
    assert apply_operator_defaults(explicit, "iterative") == explicit
    applied = parse_config(apply_operator_defaults(raw, "iterative"))
    assert applied == replace(parse_config(raw), strategy="iterative",
                              default_strategy="iterative")
    assert applied.to_dict()["operator_defaults"] == {"strategy": "iterative"}
    profiled = (b"profile: self-hosted@1\nmodels:\n  default:\n    provider: openai\n"
                b"    model: test-model\n")
    filled = parse_config(apply_operator_defaults(profiled, "iterative"))
    assert (filled.profile, filled.strategy) == ("self-hosted@1", "iterative")


def test_operator_default_the_file_settings_refuse_is_not_applied():
    from scrutare.config import apply_operator_defaults

    raw = REFUSES_ITERATIVE.encode()
    assert parse_config(raw).strategy == "panel"
    assert apply_operator_defaults(raw, "iterative") == raw
    broken = b"strategy: [\n"
    assert apply_operator_defaults(broken, "iterative") == broken


def test_a_repository_file_cannot_claim_an_operator_default():
    from scrutare.config import apply_operator_defaults

    claimed = (MINIMAL + "operator_defaults: {strategy: iterative}\n").encode()
    for default in (None, "iterative"):
        with pytest.raises(ConfigError, match="operator_defaults"):
            apply_operator_defaults(claimed, default)


def test_a_repository_configuration_refuses_an_operator_default_on_every_path():
    """Only the operator adds operator_defaults, after the file is read (#171)."""
    from scrutare.config import parse_repository_config

    for text in (MINIMAL + "operator_defaults: {strategy: debate}\n",
                 MINIMAL + "strategy: debate\noperator_defaults: {strategy: debate}\n"):
        with pytest.raises(ConfigError, match="operator_defaults: set by the App operator"):
            parse_repository_config(text)
        with pytest.raises(ConfigError, match="operator_defaults: set by the App operator"):
            parse_repository_config(text.encode())
    assert parse_repository_config(MINIMAL) == parse_config(MINIMAL)


def test_the_operator_default_is_added_without_rewriting_the_file():
    from scrutare.config import apply_operator_defaults

    raw = (MINIMAL + "rounds: {max: 2}  # kept as written\n").encode()
    applied = apply_operator_defaults(raw, "iterative")
    assert applied == b"operator_defaults: {strategy: iterative}\n" + raw


@pytest.mark.parametrize("raw", [
    # A flow mapping and a document marker cannot take a line in front of them.
    b'{"models": {"default": {"model": "test-model"}}}\n',
    b"---\n" + MINIMAL.encode(),
])
def test_a_file_that_cannot_take_the_record_in_front_is_rewritten_and_checked(raw):
    from dataclasses import replace

    from scrutare.config import apply_operator_defaults

    applied = apply_operator_defaults(raw, "iterative")
    assert applied != raw
    assert parse_config(applied) == replace(parse_config(raw), strategy="iterative",
                                            default_strategy="iterative")


def test_a_rewrite_that_would_change_a_setting_is_refused():
    """U+0085 in a flow mapping's prompt would reload as a space after safe_dump (#171)."""
    from scrutare.config import apply_operator_defaults

    raw = (b'{"models": {"default": {"model": "test-model"}}, "personas": [{"name": "custom", '
           b'"system_prompt": "line\\u0085next"}]}\n')
    config = parse_config(raw)
    assert "\x85" in config.personas[0].system_prompt
    # The record cannot go in front of a flow mapping, and a rewrite would alter the prompt.
    assert apply_operator_defaults(raw, "iterative") == raw
    block = (MINIMAL + 'personas:\n  - name: custom\n'
             '    system_prompt: "line\\u0085next"\n').encode()
    filled = parse_config(apply_operator_defaults(block, "iterative"))
    assert filled.strategy == "iterative"
    assert filled.personas[0].system_prompt == config.personas[0].system_prompt


def test_a_default_never_makes_a_refused_file_valid():
    """Reply-triggered reviews need the repository itself to name strategy iterative."""
    from scrutare.config import apply_operator_defaults

    replies = (MINIMAL + "replies: {enabled: true}\n").encode()
    with pytest.raises(ConfigError, match="replies.enabled: requires strategy iterative"):
        parse_config(replies)
    assert apply_operator_defaults(replies, "iterative") == replies
    with pytest.raises(ConfigError, match="replies.enabled"):
        parse_config(apply_operator_defaults(replies, "iterative"))
    chosen = b"strategy: iterative\n" + replies
    assert parse_config(apply_operator_defaults(chosen, "iterative")).replies.enabled



@pytest.mark.parametrize(("budgets", "share", "record"), [
    ("{}", 0.85, None), ("{wrapup: 0.85}", 0.85, None), ("{wrapup: 0.5}", 0.5, 0.5),
    ("{wrapup: 1}", 1.0, 1.0), ("{wrapup: false}", None, False), ("{wrapup: off}", None, False),
])
def test_budget_wrapup_share_parses_and_records_only_a_change(budgets, share, record):
    import json

    config = parse_config(MINIMAL + f"budgets: {budgets}\n")
    assert config.budgets.wrapup == share
    recorded = config.to_dict()["budgets"]
    assert recorded.get("wrapup") == record and ("wrapup" in recorded) is (record is not None)
    # The record parses back to the same settings.
    assert parse_config(json.dumps(config.to_dict())).budgets == config.budgets


@pytest.mark.parametrize("value", ["0", "-0.1", "1.5", "true", "'0.85'", ".nan", "null"])
def test_budget_wrapup_rejects_values_outside_its_share(value):
    with pytest.raises(ConfigError, match="^budgets.wrapup: "):
        parse_config(MINIMAL + f"budgets: {{wrapup: {value}}}\n")
