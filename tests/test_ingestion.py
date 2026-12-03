"""Check snapshot coherence and persisted artifacts without network requests."""

import importlib
import json
from collections import deque
from pathlib import Path

import pytest
from test_post_review import HeadTree

from scrutare import __version__
from scrutare.engine.github import GitHubClient, GitHubError, PullRequestRef, PullRequestUnavailable

REF = PullRequestRef("owner", "repo", 12)
DIFF = "diff --git a/example.py b/example.py\n+print('héllo')\n"


def metadata(sha="abc123", **changes):
    return {
        "number": 12,
        "state": "open",
        "merged": False,
        "base": {"ref": "main", "sha": "base123", "repo": {"full_name": "owner/repo"}},
        "changed_files": 1,
        "head": {"sha": sha},
        "title": "A useful change",
        "body": "Prior context",
        **changes,
    }


class FakeClient(HeadTree, GitHubClient):
    def __init__(self, reads=None, failure=None):
        self.reads = deque(reads or [metadata(), metadata()])
        self.failure = failure
        self.snapshot = 0

    def get_pr(self, ref):
        assert ref == REF
        return self.reads.popleft()

    def get_diff(self, ref):
        assert ref == REF
        self.snapshot += 1
        return DIFF

    def get_files(self, ref):
        assert ref == REF
        if self.failure:
            raise self.failure
        return [{"filename": f"attempt-{self.snapshot}.py", "status": "modified"}]

    def get_reviews(self, ref):
        assert ref == REF
        return [{"id": 1, "state": "COMMENTED", "body": "Review context"}]

    def get_comments(self, ref):
        assert ref == REF
        return [{"id": 2, "body": "Issue context"}]

    def get_review_comments(self, ref):
        assert ref == REF
        return [{"id": 3, "path": "example.py", "line": 1, "body": "Inline context"}]


def ingestion():
    return importlib.import_module("scrutare.engine.ingestion")


def read_json(run, name):
    return json.loads((run / name).read_text())


def test_complete_artifact_structure_and_verbatim_config(tmp_path):
    config = tmp_path / "source.yaml"
    raw_config = b"# preserved comment\r\nstrategy: panel\r\n"
    config.write_bytes(raw_config)
    run = ingestion().ingest_pr(FakeClient(), REF, tmp_path / "runs", config)
    assert run.parent == tmp_path / "runs"
    assert {p.name for p in run.iterdir()} == {
        "diff.patch",
        "files.json",
        "reviews.json",
        "comments.json",
        "review_comments.json",
        "metadata.json",
        "config.yaml",
    }
    assert (run / "diff.patch").read_bytes() == DIFF.encode()
    assert (run / "config.yaml").read_bytes() == raw_config
    assert read_json(run, "files.json") == [{"filename": "attempt-1.py", "status": "modified"}]
    assert read_json(run, "reviews.json") == [
        {"id": 1, "state": "COMMENTED", "body": "Review context"}
    ]
    assert read_json(run, "comments.json") == [{"id": 2, "body": "Issue context"}]
    assert read_json(run, "review_comments.json") == [
        {"id": 3, "path": "example.py", "line": 1, "body": "Inline context"}
    ]
    assert read_json(run, "metadata.json") == {
        "schema_version": 1,
        "scrutare_version": __version__,
        "head_sha": "abc123",
        "repository": "owner/repo",
        "pr_number": 12,
        "pull_request": metadata(),
        "status": "ingested",
    }


def test_provided_config_bytes_and_normalized_data_are_persisted(tmp_path):
    raw = b"# exact bytes\r\nmodels: {default: {model: test-model}}\r\n"
    normalized = {"models": {"default": {"provider": "anthropic", "model": "test-model"}}}
    run = ingestion().ingest_pr(
        FakeClient(), REF, tmp_path / "runs", config_bytes=raw, config_data=normalized
    )
    assert (run / "config.yaml").read_bytes() == raw
    assert read_json(run, "config.json") == normalized


def test_conflicting_config_bytes_and_path_fail_before_capture(tmp_path):
    source = tmp_path / "source.yaml"
    source.write_bytes(b"legacy source")
    client = FakeClient()
    with pytest.raises(ValueError, match="config_bytes.*config_path|config_path.*config_bytes"):
        ingestion().ingest_pr(client, REF, tmp_path / "runs", source, config_bytes=b"bytes")
    assert client.snapshot == 0
    assert not (tmp_path / "runs").exists()


def test_config_json_write_failure_removes_only_fresh_run(tmp_path, monkeypatch):
    existing = tmp_path / "run-existing"
    existing.mkdir()
    (existing / "keep").write_text("saved")
    original = Path.write_text

    def fail_config_json(path, *args, **kwargs):
        if path.name == "config.json":
            assert (path.parent / "config.yaml").read_bytes() == b"original"
            raise OSError("disk full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_config_json)
    with pytest.raises(OSError, match="disk full"):
        ingestion().ingest_pr(
            FakeClient(), REF, tmp_path, config_bytes=b"original", config_data={"strategy": "panel"}
        )
    assert list(tmp_path.iterdir()) == [existing]
    assert (existing / "keep").read_text() == "saved"


@pytest.mark.parametrize("changes", [{"state": "closed"}, {"merged": True}])
@pytest.mark.parametrize("final", [False, True])
def test_closed_or_merged_at_either_read_leaves_no_run(tmp_path, changes, final):
    reads = [metadata(), metadata(**changes)] if final else [metadata(**changes)]
    with pytest.raises(PullRequestUnavailable):
        ingestion().ingest_pr(FakeClient(reads), REF, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_changed_head_discards_inputs_and_retries(tmp_path):
    client = FakeClient([metadata("old"), metadata("new"), metadata("new"), metadata("new")])
    run = ingestion().ingest_pr(client, REF, tmp_path)
    assert read_json(run, "files.json") == [{"filename": "attempt-2.py", "status": "modified"}]
    assert read_json(run, "metadata.json")["head_sha"] == "new"
    assert len(list(tmp_path.iterdir())) == 1


def test_continuous_head_changes_stop_after_three_attempts(tmp_path):
    client = FakeClient([metadata(str(n)) for n in range(6)])
    with pytest.raises(GitHubError, match="head|changed|stable"):
        ingestion().ingest_pr(client, REF, tmp_path)
    assert client.snapshot == 3
    assert list(tmp_path.iterdir()) == []


def test_transport_failure_leaves_no_run(tmp_path):
    with pytest.raises(GitHubError, match="transport unavailable"):
        ingestion().ingest_pr(
            FakeClient(failure=GitHubError("transport unavailable")), REF, tmp_path
        )
    assert list(tmp_path.iterdir()) == []


def test_two_runs_preserve_existing_files(tmp_path):
    existing = tmp_path / "run-existing"
    existing.mkdir()
    sentinel = existing / "metadata.json"
    sentinel.write_bytes(b"old run")
    first = ingestion().ingest_pr(FakeClient(), REF, tmp_path)
    first_metadata = (first / "metadata.json").read_bytes()
    second = ingestion().ingest_pr(FakeClient(), REF, tmp_path)
    assert first != second
    assert len(list(tmp_path.iterdir())) == 3
    assert sentinel.read_bytes() == b"old run"
    assert (first / "metadata.json").read_bytes() == first_metadata
    assert not (first / "config.yaml").exists()


def test_write_failure_removes_only_fresh_run(tmp_path, monkeypatch):
    existing = tmp_path / "run-existing"
    existing.mkdir()
    (existing / "keep").write_text("saved")
    original = Path.write_text

    def fail_reviews(path, *args, **kwargs):
        if path.name == "reviews.json":
            assert (path.parent / "diff.patch").exists()
            raise OSError("disk full")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_reviews)
    with pytest.raises(OSError, match="disk full"):
        ingestion().ingest_pr(FakeClient(), REF, tmp_path)
    assert list(tmp_path.iterdir()) == [existing]
    assert (existing / "keep").read_text() == "saved"


def test_missing_config_cleans_up_run(tmp_path):
    with pytest.raises(FileNotFoundError):
        ingestion().ingest_pr(FakeClient(), REF, tmp_path / "runs", tmp_path / "missing.yaml")
    assert list((tmp_path / "runs").iterdir()) == []


@pytest.mark.parametrize("changes", [{"state": "closed"}, {"merged": True}])
def test_lifecycle_guard_rejects_unavailable_pr(changes):
    with pytest.raises(PullRequestUnavailable):
        ingestion().check_pr_open(FakeClient([metadata(**changes)]), REF)


def test_force_push_after_capture_keeps_stored_sha_and_lifecycle_guard_allows_it(tmp_path):
    client = FakeClient([metadata("captured"), metadata("captured"), metadata("pushed")])
    run = ingestion().ingest_pr(client, REF, tmp_path)
    ingestion().check_pr_open(client, REF)
    assert read_json(run, "metadata.json")["head_sha"] == "captured"


@pytest.mark.parametrize(
    "base",
    [
        {"ref": "release", "sha": "base123", "repo": {"full_name": "owner/repo"}},
        {"ref": "main", "sha": "base456", "repo": {"full_name": "owner/repo"}},
        {"ref": "main", "sha": "base123", "repo": {"full_name": "other/repo"}},
    ],
)
def test_base_change_with_unchanged_head_discards_diff_and_files(tmp_path, base):
    class AttemptDiffClient(FakeClient):
        def get_diff(self, ref):
            return super().get_diff(ref) + f"# attempt-{self.snapshot}\n"

    client = AttemptDiffClient(
        [
            metadata(),
            metadata(base=base),
            metadata(base=base),
            metadata(base=base),
        ]
    )
    run = ingestion().ingest_pr(client, REF, tmp_path)
    assert (run / "diff.patch").read_bytes() == (DIFF + "# attempt-2\n").encode()
    assert read_json(run, "files.json") == [{"filename": "attempt-2.py", "status": "modified"}]
    assert read_json(run, "metadata.json")["pull_request"]["base"] == base
    assert len(list(tmp_path.iterdir())) == 1


def test_continuous_base_changes_stop_without_persisting(tmp_path):
    client = FakeClient(
        [
            metadata(base={"ref": "main", "sha": str(n), "repo": {"full_name": "owner/repo"}})
            for n in range(6)
        ]
    )
    with pytest.raises(GitHubError, match="base|changed|stable"):
        ingestion().ingest_pr(client, REF, tmp_path)
    assert client.snapshot == 3
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("base", [None, {}, {"ref": "main", "sha": "base123", "repo": {}}])
def test_malformed_base_leaves_no_run(tmp_path, base):
    with pytest.raises(GitHubError, match="malformed PR metadata"):
        ingestion().ingest_pr(FakeClient([metadata(base=base), metadata(base=base)]), REF, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_real_subprocess_diff_bytes_survive_full_capture(tmp_path, fake_gh):
    run = ingestion().ingest_pr(GitHubClient(), REF, tmp_path / "runs")
    assert (run / "diff.patch").read_bytes() == fake_gh
    assert read_json(run, "files.json") == [{"filename": "example.py", "status": "modified"}]
    assert read_json(run, "metadata.json")["status"] == "ingested"


@pytest.mark.parametrize("expected, fetched", [(2, 1), (0, 1), (3001, 3000)])
def test_incomplete_file_capture_leaves_no_run(tmp_path, expected, fetched):
    class FilesClient(FakeClient):
        def get_files(self, ref):
            return [{"filename": f"file-{n}.py"} for n in range(fetched)]

    client = FilesClient([metadata(changed_files=expected), metadata(changed_files=expected)])
    with pytest.raises(GitHubError, match="Incomplete file capture.*GitHub.*limit"):
        ingestion().ingest_pr(client, REF, tmp_path / "runs")
    assert not (tmp_path / "runs").exists()


def test_file_count_is_checked_against_captured_metadata(tmp_path):
    client = FakeClient([metadata(changed_files=1), metadata(changed_files=2)])
    with pytest.raises(GitHubError, match="Incomplete file capture"):
        ingestion().ingest_pr(client, REF, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_zero_changed_files_can_be_captured_completely(tmp_path):
    class EmptyFilesClient(FakeClient):
        def get_files(self, ref):
            return []

    run = ingestion().ingest_pr(
        EmptyFilesClient([metadata(changed_files=0), metadata(changed_files=0)]), REF, tmp_path
    )
    assert read_json(run, "files.json") == []
    assert read_json(run, "metadata.json")["pull_request"]["changed_files"] == 0


@pytest.mark.parametrize("invalid", [False, True])
def test_review_config_prepares_coherent_capture_or_cleans_fresh_run(tmp_path, invalid):
    from scrutare.config import parse_config

    class CoherentClient(FakeClient):
        def get_diff(self, ref):
            super().get_diff(ref)
            return (
                "diff --git a/example.py b/example.py\n"
                "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n"
            )

        def get_files(self, ref):
            assert ref == REF
            return [{"filename": "wrong.py" if invalid else "example.py", "status": "modified"}]

    raw = b"models: {default: {model: test-model}}\n"
    config = parse_config(raw)
    existing = tmp_path / "run-existing"
    existing.mkdir()
    (existing / "keep").write_bytes(b"saved")
    if invalid:
        with pytest.raises(ValueError, match="[Pp]repar|review inputs"):
            ingestion().ingest_pr(CoherentClient(), REF, tmp_path, config_bytes=raw,
                                  config_data=config.to_dict(), review_config=config)
        assert list(tmp_path.iterdir()) == [existing]
    else:
        run = ingestion().ingest_pr(CoherentClient(), REF, tmp_path, config_bytes=raw,
                                    config_data=config.to_dict(), review_config=config)
        assert read_json(run, "effective-files.json")["files"] == ["example.py"]
        assert (run / "review-inputs/diff.patch").read_bytes() == (
            b"diff --git a/example.py b/example.py\n"
            b"--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n"
        )
        assert (run / "diff.patch").read_bytes() == (run / "review-inputs/diff.patch").read_bytes()
        assert read_json(run / "review-inputs", "files.json") == [
            {"filename": "example.py", "status": "modified"},
        ]
    assert (existing / "keep").read_bytes() == b"saved"


def test_complete_raw_count_is_checked_before_review_projection(tmp_path):
    from scrutare.config import parse_config

    raw = b"models: {default: {model: test-model}}\n"
    config = parse_config(raw)
    client = FakeClient([metadata(changed_files=2), metadata(changed_files=2)])
    with pytest.raises(GitHubError, match="Incomplete file capture"):
        ingestion().ingest_pr(client, REF, tmp_path, config_bytes=raw,
                              config_data=config.to_dict(), review_config=config)
    assert list(tmp_path.iterdir()) == []


REPLIES = (b"strategy: iterative\nmodels: {default: {model: test-model}}\n"
           b"replies: {enabled: true}\n")


def inline(identity, login, kind="User", **fields):
    return {"id": identity, "path": "example.py", "line": 1, "body": "text",
            "user": {"login": login, "type": kind}, **fields}


class ReplyClient(FakeClient):
    def __init__(self, comments, permissions):
        super().__init__()
        self.comments, self.permissions, self.lookups = comments, permissions, []

    def get_diff(self, ref):
        return ("diff --git a/example.py b/example.py\n"
                "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-old\n+new\n")

    def get_files(self, ref):
        return [{"filename": "example.py", "status": "modified"}]

    def get_review_comments(self, ref):
        return self.comments

    def get_permission(self, ref, login):
        assert ref == REF
        self.lookups.append(login)
        result = self.permissions[login]
        if isinstance(result, Exception):
            raise result
        return result


def configured(raw):
    from scrutare.config import parse_config
    config = parse_config(raw)
    return {"config_bytes": raw, "config_data": config.to_dict(), "review_config": config}


def test_reply_permissions_are_captured_once_per_human_author(tmp_path):
    client = ReplyClient(
        [inline(1, "scrutare[bot]", "Bot"), inline(2, "Lead", in_reply_to_id=1),
         inline(3, "lead", in_reply_to_id=1), inline(4, "stranger", in_reply_to_id=1),
         inline(5, "gone", in_reply_to_id=1), inline(6, "helper-bot", "Bot", in_reply_to_id=1),
         {"id": 7, "body": "no author"}, inline(8, "a/../b")],
        {"lead": "admin", "stranger": "read", "gone": GitHubError("not found")})
    run = ingestion().ingest_pr(client, REF, tmp_path / "runs", **configured(REPLIES))
    # Newest first, one lookup per account, never a bot or a malformed login.
    assert client.lookups == ["gone", "stranger", "lead"]
    assert read_json(run, "reply-permissions.json") == {
        "schema_version": 1, "policy": "write", "complete": True,
        "permissions": {"gone": "unknown", "lead": "admin", "stranger": "read"}}


def test_reply_permission_lookups_are_bounded(tmp_path):
    comments = [inline(index, f"user{index}") for index in range(1, 41)]
    client = ReplyClient(comments, {f"user{index}": "read" for index in range(1, 41)})
    run = ingestion().ingest_pr(client, REF, tmp_path / "runs", **configured(REPLIES))
    assert len(client.lookups) == 32 and client.lookups[0] == "user40"
    document = read_json(run, "reply-permissions.json")
    assert document["complete"] is False and "user8" not in document["permissions"]


@pytest.mark.parametrize("raw", [
    b"strategy: iterative\nmodels: {default: {model: test-model}}\n",
    b"strategy: iterative\nmodels: {default: {model: test-model}}\n"
    b"replies: {enabled: true, trust: anyone}\n",
])
def test_no_permission_is_read_unless_the_write_policy_is_enabled(tmp_path, raw):
    client = ReplyClient([inline(2, "lead", in_reply_to_id=1)], {})
    run = ingestion().ingest_pr(client, REF, tmp_path / "runs", **configured(raw))
    assert client.lookups == [] and not (run / "reply-permissions.json").exists()


def test_a_flood_of_outside_commenters_cannot_crowd_out_likely_maintainers(tmp_path):
    comments = [inline(1, "maintainer", author_association="MEMBER"),
                inline(2, "owner", author_association="OWNER")]
    comments += [inline(index, f"sock{index}", author_association="NONE")
                 for index in range(3, 60)]
    permissions = {f"sock{index}": "read" for index in range(3, 60)}
    client = ReplyClient(comments, permissions | {"maintainer": "write", "owner": "admin"})
    run = ingestion().ingest_pr(client, REF, tmp_path / "runs", **configured(REPLIES))
    # The association only orders the bounded lookups. The verified permission decides.
    assert client.lookups[:2] == ["owner", "maintainer"] and len(client.lookups) == 32
    saved = read_json(run, "reply-permissions.json")["permissions"]
    assert saved["maintainer"] == "write" and saved["owner"] == "admin"


def test_thread_replies_are_looked_up_before_other_outside_comments(tmp_path):
    comments = [inline(1, "private-member", author_association="NONE", in_reply_to_id=9)]
    comments += [inline(index, f"drive{index}", author_association="NONE")
                 for index in range(2, 50)]
    client = ReplyClient(comments, {f"drive{index}": "read" for index in range(2, 50)}
                         | {"private-member": "write"})
    run = ingestion().ingest_pr(client, REF, tmp_path / "runs", **configured(REPLIES))
    assert client.lookups[0] == "private-member"
    assert read_json(run, "reply-permissions.json")["permissions"]["private-member"] == "write"


class AttributedClient(FakeClient):
    """A two-file change whose head's .gitattributes marks one file generated."""

    def get_diff(self, ref):
        super().get_diff(ref)
        return ("diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
                "@@ -1 +1 @@\n-old\n+new\n"
                "diff --git a/api/client.ts b/api/client.ts\n--- a/api/client.ts\n"
                "+++ b/api/client.ts\n@@ -1 +1,2 @@\n-old\n+new\n+more\n")

    def get_files(self, ref):
        return [{"filename": "src/app.py", "status": "modified"},
                {"filename": "api/client.ts", "status": "modified"}]


def test_capture_reads_the_heads_gitattributes_and_leaves_generated_files_out(tmp_path):
    from scrutare.config import parse_config

    raw = b"models: {default: {model: test-model}}\n"
    config = parse_config(raw)
    client = AttributedClient(reads=[metadata(changed_files=2), metadata(changed_files=2)])
    client.attributes = b"* text=auto\napi/** linguist-generated=true\n"
    run = ingestion().ingest_pr(client, REF, tmp_path, config_bytes=raw,
                                config_data=config.to_dict(), review_config=config)
    assert read_json(run, "attributes.json") == {
        "schema_version": 1, "head_sha": "abc123", "path": ".gitattributes",
        "blob_sha": client.blob_sha(), "text": "* text=auto\napi/** linguist-generated=true\n"}
    manifest = read_json(run, "effective-files.json")
    assert manifest["files"] == ["src/app.py"]
    assert manifest["excluded"] == [{"filename": "api/client.ts", "reason": "generated",
                                     "pattern": None, "changed_lines": 3}]


@pytest.mark.parametrize("setting,present", [("", False), ("", True), (
    "github: {paths: {exclude_generated: false}}\n", True)])
def test_capture_records_no_gitattributes_or_skips_reading_when_turned_off(
        tmp_path, setting, present):
    from scrutare.config import parse_config

    raw = b"models: {default: {model: test-model}}\n" + setting.encode()
    config = parse_config(raw)
    client = AttributedClient(reads=[metadata(changed_files=2), metadata(changed_files=2)])
    client.attributes = b"api/** linguist-generated\n" if present else None
    run = ingestion().ingest_pr(client, REF, tmp_path, config_bytes=raw,
                                config_data=config.to_dict(), review_config=config)
    files = read_json(run, "effective-files.json")["files"]
    if setting:
        assert not (run / "attributes.json").exists() and client.tree_reads == 0
        assert files == ["src/app.py", "api/client.ts"]
    elif present:
        assert files == ["src/app.py"]
    else:
        assert read_json(run, "attributes.json")["blob_sha"] is None
        assert files == ["src/app.py", "api/client.ts"]


def test_a_failed_gitattributes_read_fails_the_capture_and_leaves_no_run(tmp_path):
    from scrutare.config import parse_config

    class Unreachable(AttributedClient):
        def get_tree(self, repository, sha):
            raise GitHubError("secret transport detail")

    raw = b"models: {default: {model: test-model}}\n"
    config = parse_config(raw)
    with pytest.raises(GitHubError) as error:
        ingestion().ingest_pr(Unreachable(reads=[metadata(changed_files=2)] * 2), REF, tmp_path,
                              config_bytes=raw, config_data=config.to_dict(),
                              review_config=config)
    assert ".gitattributes" in str(error.value) and "secret" not in str(error.value)
    assert list(tmp_path.iterdir()) == []
