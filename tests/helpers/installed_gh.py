"""Offline gh executable: preserve stdin and emulate only the fixture endpoints."""

import hashlib
import json
import os
import sys
from pathlib import Path

spec = json.loads(Path(os.environ["SCRUTARE_GH_SPEC"]).read_bytes())
log = Path(os.environ["SCRUTARE_GH_LOG"])
args = sys.argv[1:]
payload = sys.stdin.buffer.read() if "POST" in args else b""
endpoint = next((arg for arg in args if arg.startswith("repos/")), None)
metadata = None
if args == ["api", "repos/owner/repo/pulls/12"]:
    reads = 1 + (sum(json.loads(line)["args"] == args
                     for line in log.read_text().splitlines()) if log.exists() else 0)
    metadata = spec["metadata"]
    if spec["case"] == "closed" and reads >= 3:
        metadata["state"] = "closed"
    if spec["case"] == "force-push" and reads >= 3:
        metadata["head"]["sha"] = "b" * 40
snapshots = {}
if payload:
    run = max(Path(".scrutare/runs").glob("run-*"), key=lambda path: path.stat().st_mtime_ns)
    snapshots = {name: hashlib.sha256((run / name).read_bytes()).hexdigest()
                 for name in ("diff.patch", "config.yaml", "config.json", "findings.json",
                              "verdict.json")}
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"args": args, "stdin": payload.decode("utf-8"),
                             "metadata_response": metadata,
                             "artifacts_before_post": snapshots,
                             "credential_names": [n for n in os.environ
                                                  if "KEY" in n or "TOKEN" in n]}) + "\n")
if args == ["repo", "view", "--json", "nameWithOwner"]:
    print(json.dumps({"nameWithOwner": "owner/repo"}))
elif "POST" in args and endpoint.endswith("/replies"):
    thread = int(endpoint.split("/")[-2])
    assert endpoint == f"repos/owner/repo/pulls/12/comments/{thread}/replies"
    assert "--include" in args and args[args.index("--input") + 1] == "-"
    created = {"id": 9000 + thread, "in_reply_to_id": thread,
               "body": json.loads(payload)["body"],
               "html_url": f"https://github.com/owner/repo/pull/12#discussion_r{9000 + thread}",
               "user": {"login": "offline-reviewer"}}
    sys.stdout.buffer.write(b"HTTP/2 201 Created\r\nContent-Type: application/json\r\n\r\n"
                            + json.dumps(created, ensure_ascii=False).encode())
elif "POST" in args:
    assert endpoint == "repos/owner/repo/pulls/12/reviews"
    assert "--include" in args and args[args.index("--input") + 1] == "-"
    if spec["case"] == "uncertain":
        print("connection ended before a receipt", file=sys.stderr)
        raise SystemExit(1)
    posted = json.loads(payload)
    states = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED",
              "COMMENT": "COMMENTED"}
    receipt = {"id": 901, "html_url": "https://github.com/owner/repo/pull/12#pullrequestreview-901",
               "commit_id": posted["commit_id"], "body": posted["body"],
               "state": states[posted["event"]], "user": {"login": "offline-reviewer"}}
    sys.stdout.buffer.write(b"HTTP/2 201 Created\r\nContent-Type: application/json\r\n\r\n"
                            + json.dumps(receipt, ensure_ascii=False).encode())
elif "user" in args and "--include" in args:
    print('HTTP/2 200 OK\r\nContent-Type: application/json\r\n\r\n'
          '{"login":"offline-reviewer"}')
elif "Accept: application/vnd.github.v3.diff" in args:
    sys.stdout.buffer.write(spec["diff"].encode("utf-8"))
elif "--paginate" in args:
    if endpoint.endswith("/files"):
        print(json.dumps([spec["files"]]))
    elif endpoint.endswith("/pulls/12/comments") and "review_comments" in spec:
        print(json.dumps([spec["review_comments"]]))
    else:
        print(json.dumps([[{"body": "DISCUSSION_SENTINEL"}]]))
elif endpoint.startswith("repos/owner/repo/collaborators/"):
    login = endpoint.split("/")[4]
    assert endpoint == f"repos/owner/repo/collaborators/{login}/permission"
    print(json.dumps({"permission": spec["permissions"][login], "user": {"login": login}}))
elif endpoint in spec.get("objects", {}):
    print(json.dumps(spec["objects"][endpoint]))
elif "/git/commits/" in endpoint:
    # A head the fixture does not describe has an empty root tree: no .gitattributes.
    print(json.dumps({"sha": endpoint.rsplit("/", 1)[1], "tree": {"sha": "f" * 40}}))
elif endpoint.endswith("/git/trees/" + "f" * 40):
    print(json.dumps({"sha": "f" * 40, "truncated": False, "tree": []}))
elif endpoint == "repos/owner/repo/pulls/12":
    print(json.dumps(metadata))
else:
    raise AssertionError(f"Unexpected gh arguments: {args}")
