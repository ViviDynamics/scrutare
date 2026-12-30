"""A trusted, read-only fixture. Read the same fixed data file at either revision."""
import argparse
import json
import os
import re
import subprocess
import sys


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository")
    parser.add_argument("side", choices=("base", "head"))
    args = parser.parse_args()
    data = json.load(sys.stdin)
    revision = data[args.side]
    if not re.fullmatch("[0-9a-f]{40}", revision):
        parser.error("expected a full commit ID")
    blob = subprocess.check_output(
        ["git", "--no-replace-objects", "-C", args.repository, "cat-file", "blob",
         revision + ":aliases.json"],
        env={"PATH": os.environ["PATH"], "GIT_NO_LAZY_FETCH": "1"}, timeout=10)
    aliases = json.loads(blob)
    if not isinstance(aliases, dict) or not all(isinstance(v, str) for v in aliases.values()):
        parser.error("expected a string map")
    results = {}
    for case in data["tests"]:
        given = case["given"]
        if (case.get("file", "aliases.json") != "aliases.json" or case.get("preconditions", [])
                or case["observe"] != "value" or not isinstance(given, dict)
                or set(given) != {"key"} or not isinstance(given["key"], str)):
            results[case["id"]] = None
            continue
        key = given["key"]
        results[case["id"]] = aliases.get(key, key)
    print(json.dumps({"revision": revision, "observations": results}))


if __name__ == "__main__":
    main()
