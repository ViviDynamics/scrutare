"""Preview routing for hypothetical changes without reading the project or calling a model."""

import argparse
import json
from pathlib import Path

from scrutare.config import load_config
from scrutare.engine.paths import ChangedFile, excluded_changed_files, select_changed_files
from scrutare.engine.routing import plan_routing
from scrutare.personas import resolve_personas


def preview(args: argparse.Namespace) -> dict[str, object]:
    config = load_config(args.config)
    files = tuple(ChangedFile(path, "modified") for path in args.paths) + tuple(
        ChangedFile(new, "renamed", old) for old, new in args.rename)
    generated = frozenset(args.generated)
    excluded = excluded_changed_files(files, config.github.paths, generated)
    selected = select_changed_files(files, config.github.paths, generated)
    result: dict[str, object] = {
        "excluded": {item.filename: item.reason for item in excluded},
        "reviewers": [], "activated": {}, "groups": {},
    }
    if not selected:
        return result
    if not config.routing.enabled:
        personas = resolve_personas(config.personas, procedures=config.inspection.procedures)
        result["reviewers"] = [p.name for p in personas]
        return result
    # Only changed files are known here. A real capture can add supporting paths to groups.
    rows = [dict(filename=f.filename, previous_filename=f.previous_filename, status=f.status)
            for f in selected]
    plan = plan_routing(rows, (), config).record
    result["reviewers"] = plan["effective_personas"]
    result["activated"] = {rule["name"]: rule["matched_paths"] for rule in plan["activated"]}
    result["groups"] = {g["name"]: g["roles"] for g in plan["groups"]
                        if g["rationale"] == "trusted_config_selectors"}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Trusted Scrutare YAML draft")
    parser.add_argument("paths", nargs="*", help="Changed repository-relative paths")
    parser.add_argument("--rename", nargs=2, metavar=("OLD", "NEW"), action="append", default=[])
    parser.add_argument("--generated", metavar="PATH", action="append", default=[],
                        help="Mark a supplied path as generated (attributes are not read)")
    args = parser.parse_args()
    if not args.paths and not args.rename:
        parser.error("supply a changed path or --rename OLD NEW")
    try:
        print(json.dumps(preview(args), indent=2))
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
