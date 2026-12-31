# Organization configuration

Use one private YAML catalog to share review settings and limits across repositories.
You can run a preview from an operator's checkout without adding a file to every
project. Existing standalone files work unchanged when no catalog is selected.

## Try it offline

The [example catalog](../examples/organizations.yaml) covers two organizations
and three repositories. From the source checkout, run

```sh
uv run --locked scrutare config show --org-config examples/organizations.yaml \
  --repository example-org/library
```

The library inherits its organization's model and context settings, keeps the
shared budget per reviewer and switches to one reviewer with a smaller total
budget. Compare the output for `example-org/service` and `second-org/service`.
This command needs no credentials, GitHub access or model runtime.

Copy the example to an operator-controlled location, replace the placeholder
names and routes, and keep the file outside the checkout under review. Keep
credentials in the worker environment. Always review the catalog and project
inputs before activating them.

## Choose the inputs

```yaml
version: 1
defaults:
  personas: [senior-dev, security]
  github:
    review_drafts: false
policy:
  preview_only: true
  locked: [github.review_drafts]
organizations:
  example-org:
    defaults:
      models:
        default:
          provider: openai
          base_url: https://models.example.invalid/v1
          model: local-review
    policy:
      max_review_tokens: 500000
    repositories:
      service: {}
      library:
        personas: [senior-dev]
```

Use the exact GitHub owner and repository names. Matching ignores ASCII case.
Unlisted targets, wildcard entries, invalid names and case collisions in the
selected maps fail closed. Quote YAML keys that could parse as numbers or
booleans. A repository value of `{}` inherits all its defaults.

Scrutare applies the following layers in order. Each contains a partial
[review configuration](config.md).

1. The catalog's top-level `defaults` apply to every listed organization.
2. The selected organization's `defaults` customize them for that owner.
3. Its `repositories` entry supplies operator-managed project settings.
4. An explicitly supplied `--config` file can override those settings within
   policy. With `--org-config`, the CLI ignores any ambient `scrutare.yaml`.
   A missing file named on the command line is an error.

Nested mappings merge by key. An empty mapping keeps inherited keys. Lists
replace the entire previous list, including the reviewer roster, path patterns
and routing rules. An empty list clears a list where the field permits it.
Explicit `false` and `null` replace earlier values. Normal validation still
applies, so `null` can clear a model option but cannot remove a required model.
There are no includes, remote lookups or repository-selected parent files.

Scrutare validates the combined settings and fills [profile](config.md#profiles)
and built-in defaults afterwards. Each model override inherits missing fields
from the resulting default model. The App's optional default strategy applies
only when no layer names one. All input layers reject `operator_defaults`.
The selected inputs together are limited to 100,000 expanded YAML nodes,
8,388,608 string characters and 64 levels of nesting, including the catalog envelope.

## Set limits separately from defaults

Both policy sections apply. A project cannot supply policy. A more permissive
organization policy cannot cancel a shared restriction. Scrutare rejects
violations before model preflight, review or posting.

| Policy field | Effect |
| --- | --- |
| `preview_only` | When true at either level, requires CLI `review --no-post`. The App and MCP post reviews, so both refuse these projects. Offline inspection remains available. |
| `max_per_persona_tokens` | Maximum positive configured `budgets.per_persona_tokens` after defaults. |
| `max_review_tokens` | Maximum positive configured `budgets.review_max_tokens`, including any automatic increase for repository context. |
| `locked` | List of dotted paths explicitly set in defaults at that level or inherited from shared defaults. The final value must match exactly, including type, list order and mapping contents. |
| `allowed_routes` | List of exact provider, base URL and model combinations. Every effective model, including each persona override, must appear in every supplied list. |

Lock `github.paths.exclude` or `routing.rules` to preserve a mandatory list.
For requirements spanning several settings, lock the relevant mappings.
Locking a single field of the default model still permits a separate per-persona
setting. The budget limits bound configured thresholds. Actual usage can exceed
a threshold during a model turn. Enforce hard usage quotas at the provider.

With no `allowed_routes` at either level, Scrutare derives permitted routes from
the operator's merged default model and overrides, including the trusted
`repositories` entry. Supply a default model in the catalog in this mode.
A project file may tune other model options but cannot add a new destination.
To let a project select from a set of approved routes, put the complete list
under its organization's `policy`, for example

```yaml
policy:
  allowed_routes:
    - {provider: openai, base_url: https://models.example.invalid/v1, model: local-review}
    - {provider: openai, base_url: https://models.example.invalid/v1, model: local-fast}
```

An explicit list replaces the derived route set. Include the default route too.
Matching is exact, including path and trailing slash. An explicit `base_url: null`
selects the provider default and must be authorized as such. The App separately
checks its installation and HTTPS origin allowlists.

## Inspect and run

```sh
scrutare config show --org-config "$catalog" --repository example-org/service \
  --config "$project"
scrutare review --org-config "$catalog" --config "$project" --no-post \
  --pr https://github.com/example-org/service/pull/12
```

Omit `--config "$project"` from both commands for a catalog-only review.
Only the first command is offline. A live review always takes its repository
from the PR. Numeric PRs use `gh repo view` once before policy selection.
The [priorities skill](../.agents/skills/scrutare-priorities/SKILL.md) can also
preview which reviewers and rules would activate for sample paths.

In `config show`, `config` remains the canonical run record. `inheritance`
adds the normalized repository, preview requirement, a SHA-256 digest and
a `sources` mapping keyed by dotted field path. Sources distinguish `defaults`,
`organization`, `repository`, `file`, `profile` and `builtin`. Some fields set
to built-in values are omitted from the canonical record. The source map still
names explicit settings. The existing profile `options` treats all merged
inputs as one file.

The digest covers the selected layers, both policies, repository and catalog
schema version. A change limited to a different project leaves it unchanged.
Compare each affected project's `config` and digest before a rollout. The
digest identifies inputs. Authenticate the catalog separately. A run saves a
self-contained merged `config.yaml` with the digest in a comment, alongside the
usual `config.json`. Offline replay needs neither the catalog nor the original
project file. Keep reports and captures private because they contain selected
model routes and reviewer prompts. A catalog change starts no reviews on its own.

## Run a service

- The [GitHub App](app.md) accepts `SCRUTARE_APP_ORG_CONFIG`. Mount the file
  read-only. The required default-branch `scrutare.yaml` becomes the final
  layer. Use `{}` for a repository with no overrides. Each job resolves once
  for preflight and execution.
- The [MCP server](mcp.md) accepts `SCRUTARE_MCP_ORG_CONFIG` in its process
  environment. Its usual config file supplies the final layer. Only a trusted
  operator should control the server, working directory and executable.
- The packaged GitHub Action still reads one complete base-branch file. Keep
  private catalogs on the trusted CLI or service host.

These settings apply to invocations that opt in. Keep the launch command,
runtime, catalog and credentials under operator control. Use separate workers,
network rules and credentials where organizations need access isolation. A
catalog never switches credentials or grants access to a repository.
