"""Resolve an operator's private organization catalog for exactly one repository."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from scrutare.config import (
    _SECTIONS,
    ConfigError,
    ModelRail,
    ReviewConfig,
    Strategy,
    _list,
    _load_yaml,
    _mapping,
    _positive,
    _rail,
    _same_value,
    _strings,
    apply_operator_defaults,
    explain_config,
    parse_config,
)
from scrutare.engine.github import GitHubError, _repository

_Settings = dict[str, Any]
_POLICY = ("allowed_routes", "max_review_tokens", "max_per_persona_tokens", "preview_only",
           "locked")
_MISSING = object()


@dataclass(frozen=True)
class OrganizationConfig:
    """The selected snapshot before and after the App's optional strategy default."""

    snapshot: bytes
    data: bytes
    config: ReviewConfig
    repository: str
    sha256: str
    preview_only: bool
    layers: dict[str, _Settings]

    def explain(self) -> _Settings:
        report = explain_config(self.data)
        # The canonical record omits several explicitly set values equal to built-ins.
        sources = dict.fromkeys(_paths(report["config"]), "builtin")
        for name, layer in self.layers.items():
            sources.update(dict.fromkeys(_paths(layer), name))
        for option in report["options"]:
            if option["source"] == "profile":
                sources[option["path"]] = "profile"
        # Absent override fields inherit the source of the filled default rail.
        for name, rail in report["config"]["models"]["overrides"].items():
            for field in rail:
                path = f"models.overrides.{name}.{field}"
                if sources[path] == "builtin":
                    sources[path] = sources[f"models.default.{field}"]
        if self.config.default_strategy is not None:
            sources["strategy"] = sources["operator_defaults.strategy"] = "operator"
        report["inheritance"] = {"repository": self.repository, "sha256": self.sha256,
                                 "preview_only": self.preview_only, "sources": sources}
        return report


def _paths(settings: _Settings, prefix: str = "") -> list[str]:
    paths = []
    for key, value in settings.items():
        path = prefix + key
        if isinstance(value, dict):
            paths.extend(_paths(value, path + "."))
        else:
            paths.append(path)
    return paths


def _get(settings: _Settings, path: str) -> object:
    value: Any = settings
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


def _merge(base: _Settings, overlay: _Settings) -> _Settings:
    """Copy mappings on the way down. Lists, false and null replace in full."""
    result = base.copy()
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            value = _merge(base[key], value)
        result[key] = value
    return result


def _fragment(raw: object, path: str) -> _Settings:
    fields = _mapping(raw, path, _SECTIONS)
    if "operator_defaults" in fields:
        raise ConfigError(f"{path}.operator_defaults: reserved for the App operator")
    return fields


def _bound_expansion(inputs: _Settings) -> None:
    """Count aliases each time they occur, before merging or expanding them as JSON."""
    remaining_nodes = 100_000
    remaining_chars = 8 * 1024 * 1024

    def visit(value: object, depth: int) -> None:
        nonlocal remaining_nodes, remaining_chars
        remaining_nodes -= 1
        if isinstance(value, str):
            remaining_chars -= len(value)
        if remaining_nodes < 0 or remaining_chars < 0 or depth > 64:
            raise ConfigError("org config: YAML expansion exceeds the supported size or depth")
        if isinstance(value, dict):
            for key, item in value.items():
                visit(key, depth + 1)
                visit(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item, depth + 1)

    visit(inputs, 0)


def _select(entries: object, target: str, *, owners: bool) -> _Settings:
    field = "organizations" if owners else "repositories"
    seen = set()
    selected = _MISSING
    for key, value in _mapping(entries, f"org config.{field}", None).items():
        try:
            _repository(f"{key}/repo" if owners else f"owner/{key}")
        except GitHubError:
            raise ConfigError(f"org config.{field}: invalid repository identifier") from None
        if key.lower() in seen:
            raise ConfigError(f"org config.{field}: duplicate name ignoring case")
        seen.add(key.lower())
        if key.lower() == target:
            selected = value
    if selected is _MISSING:
        raise ConfigError("org config: repository is not listed")
    if owners:
        return _mapping(selected, "org config.organization", ("defaults", "policy", "repositories"))
    return _fragment(selected, "org config.repository")


def _catalog(path: Path) -> _Settings:
    try:
        if not path.is_file():
            raise OSError
        raw = _load_yaml(path.read_bytes())
    except OSError:
        raise ConfigError("org config: cannot read catalog file") from None
    except ConfigError as exc:
        # YAML errors can contain key paths in an unrelated organization's settings.
        reason = "duplicate key" if "duplicate key" in str(exc) else "invalid YAML"
        raise ConfigError(f"org config: {reason}") from None
    fields = _mapping(raw, "org config", ("version", "defaults", "policy", "organizations"))
    if type(fields.get("version")) is not int or fields["version"] != 1:
        raise ConfigError("org config: expected version 1")
    return fields


def _route(rail: ModelRail) -> tuple[str, str | None, str]:
    return rail.provider, rail.base_url, rail.model


def _check_routes(config: ReviewConfig, policies: tuple[_Settings, ...],
                  trusted: _Settings) -> None:
    """Authorize complete triples, including the implicit vendor endpoint (null)."""
    actual = {_route(rail) for rail in config.models.rails}
    explicit = False
    for policy in policies:
        if "allowed_routes" not in policy:
            continue
        explicit = True
        path = "org policy.allowed_routes"
        allowed = set()
        fields = ("provider", "base_url", "model")
        for item in _list(policy["allowed_routes"], path):
            route = _mapping(item, path, fields)
            if set(route) != set(fields):
                raise ConfigError(f"{path}: specify provider, base_url and model for every route")
            allowed.add(_route(_rail(route, path)))
        if not actual <= allowed:
            raise ConfigError("org policy: model route is not allowed")
    if not explicit:
        # Without an explicit list, a repository file cannot introduce a destination.
        models = _mapping(trusted.get("models", {}), "org config.models", None)
        default = _rail(models.get("default", {}), "org config.models.default")
        overrides = _mapping(models.get("overrides", {}), "org config.models.overrides", None)
        allowed = {_route(default)}
        for rail in overrides.values():
            allowed.add(_route(_rail(rail, "org config.models.overrides", default)))
        if not actual <= allowed:
            raise ConfigError("org policy: model route is not configured by the operator")


def _check_policy(policy: _Settings, baseline: _Settings, merged: _Settings,
                  config: ReviewConfig) -> bool:
    preview = policy.get("preview_only", False)
    if type(preview) is not bool:
        raise ConfigError("org policy.preview_only: expected a boolean")
    for key, field in (("max_review_tokens", "review_max_tokens"),
                       ("max_per_persona_tokens", "per_persona_tokens")):
        if key in policy and getattr(config.budgets, field) > _positive(
                policy[key], f"org policy.{key}"):
            raise ConfigError(f"org policy: budgets.{field} exceeds {key}")
    for path in _strings(policy.get("locked", []), "org policy.locked"):
        value = _get(baseline, path)
        if value is _MISSING:
            raise ConfigError("org policy.locked: set every locked field in defaults")
        if not _same_value(value, _get(merged, path)):
            raise ConfigError(f"org policy: {path} is locked")
    return preview


def resolve_organization(path: Path, repository: str, project: bytes | None = None, *,
                         posting: bool, strategy: Strategy | None = None) -> OrganizationConfig:
    """Resolve one trusted catalog entry and optional repository file before any model use."""
    try:
        owner, repo = _repository(repository)
    except GitHubError:
        raise ConfigError("org config: expected repository in owner/repo form") from None
    repository = repository.lower()
    catalog = _catalog(path)
    org = _select(catalog.get("organizations"), owner.lower(), owners=True)
    entry = _select(org.get("repositories"), repo.lower(), owners=False)
    shared = _fragment(catalog.get("defaults", {}), "org config.defaults")
    defaults = _fragment(org.get("defaults", {}), "org config.organization.defaults")
    file = _fragment(_load_yaml(project), "file") if project is not None else {}
    layers = {"defaults": shared, "organization": defaults, "repository": entry, "file": file}
    policies = (_mapping(catalog.get("policy", {}), "org config.policy", _POLICY),
                _mapping(org.get("policy", {}), "org config.organization.policy", _POLICY))
    inputs = {"version": 1, "repository": repository, "layers": layers, "policies": policies}
    _bound_expansion(inputs)
    baseline = _merge(shared, defaults)
    trusted = _merge(baseline, entry)
    merged = _merge(trusted, file)
    # Capture only the selected configuration. A digest of the selected inputs records
    # policy changes without putting the private catalog or its path in the run directory.
    try:
        encoded = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        header = f"# scrutare org config v1 {repository} sha256={digest}\n"
        snapshot = (header + yaml.safe_dump(merged, sort_keys=True)).encode()
    except (TypeError, ValueError, RecursionError, yaml.YAMLError):
        raise ConfigError("org config: invalid YAML value") from None
    if not _same_value(_load_yaml(snapshot), merged):
        raise ConfigError("org config: cannot preserve merged settings")
    data = apply_operator_defaults(snapshot, strategy)
    config = parse_config(data)
    common_preview = _check_policy(policies[0], shared, merged, config)
    org_preview = _check_policy(policies[1], baseline, merged, config)
    _check_routes(config, policies, trusted)
    preview = common_preview or org_preview
    if posting and preview:
        raise ConfigError("org policy: preview_only requires review --no-post")
    return OrganizationConfig(snapshot, data, config, repository, digest, preview, layers)
