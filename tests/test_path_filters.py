"""File selection follows the documented POSIX glob and rename policy."""

from dataclasses import FrozenInstanceError

import pytest

from scrutare.config import ConfigError, PathSettings
from scrutare.findings import FindingError


def select(names, include=(), exclude=()):
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    files = parse_changed_files([{"filename": name, "status": "modified"} for name in names])
    selected = select_changed_files(files, PathSettings(include, exclude))
    return tuple(file.filename for file in selected)


def test_default_excludes_docs_and_markdown_at_every_depth():
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    names = ("docs/index.py", "docs/deep/code.py", "README.md", "src/nested/notes.md",
             "src/main.py", "Docs/main.py", "src/README.MD", "other/docs/main.py")
    files = parse_changed_files([{"filename": name, "status": "modified"} for name in names])
    assert tuple(file.filename for file in select_changed_files(files, PathSettings())) == (
        "src/main.py", "Docs/main.py", "src/README.MD", "other/docs/main.py",
    )


@pytest.mark.parametrize("pattern,names,want", [
    ("src/**/*.py", ("src/a.py", "src/deep/a.py", "src/a/b/c.py", "other/a.py"),
     ("src/a.py", "src/deep/a.py", "src/a/b/c.py")),
    ("**/test_?.py", ("test_a.py", "a/b/test_é.py", "a/test_ab.py"),
     ("test_a.py", "a/b/test_é.py")),
    ("src/*/a.py", ("src/a.py", "src/x/a.py", "src/x/y/a.py"), ("src/x/a.py",)),
    ("src/**/deep/**/a.py", ("src/deep/a.py", "src/x/deep/y/z/a.py", "src/a.py"),
     ("src/deep/a.py", "src/x/deep/y/z/a.py")),
    ("*.py", ("a.py", "a/b.py", "a/b.PY"), ("a.py", "a/b.py")),
    ("[ab]?.py", ("a1.py", "deep/bé.py", "c1.py", "aa/b.py"), ("a1.py", "deep/bé.py")),
    ("[!a]*.py", ("a.py", "b.py", "deep/c.py"), ("b.py", "deep/c.py")),
    ("[[]draft[]].md", ("[draft].md", "deep/[draft].md", "draft.md"),
     ("[draft].md", "deep/[draft].md")),
    ("literal[*][?].py", ("literal*?.py", "deep/literal*?.py", "literalxy.py"),
     ("literal*?.py", "deep/literal*?.py")),
    ("!keep.py", ("keep.py", "!keep.py", "deep/!keep.py"), ("!keep.py", "deep/!keep.py")),
    ("café?.py", ("café1.py", "deep/caféé.py", "Café1.py"), ("café1.py", "deep/caféé.py")),
    ("src/a**b.py", ("src/ab.py", "src/axyb.py", "src/a/x/b.py"),
     ("src/ab.py", "src/axyb.py")),
    ("docs/**", ("docs/a.py", "docs/x/y.py", "other/docs/a.py"),
     ("docs/a.py", "docs/x/y.py")),
])
def test_include_glob_dialect(pattern, names, want):
    assert select(names, include=(pattern,)) == want


def test_exclusion_wins_over_include_and_empty_lists_allow_every_file():
    names = ("src/main.py", "src/test.py", "docs/a.md")
    assert select(names, include=("src/**",), exclude=("*test.py",)) == ("src/main.py",)
    assert select(names) == names
    assert select(names, include=("missing/**",)) == ()


@pytest.mark.parametrize("status", ["renamed", "copied"])
def test_previous_name_is_excluded_but_include_uses_current_name(status):
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    files = parse_changed_files([
        {"filename": "src/a.py", "previous_filename": "docs/a.py", "status": status},
        {"filename": "src/b.py", "previous_filename": "old/b.py", "status": status},
        {"filename": "docs/c.py", "previous_filename": "old/c.py", "status": status},
        {"filename": "old/d.py", "previous_filename": "src/d.py", "status": status},
    ])
    selected = select_changed_files(files, PathSettings(("src/**",), ("docs/**",)))
    assert tuple(file.filename for file in selected) == ("src/b.py",)


def test_deletions_use_filename_and_results_are_immutable_fresh_records():
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    raw = [{"filename": "src/old.py", "status": "removed", "patch": "ignored"},
           {"filename": "docs/gone.py", "status": "removed"}]
    files = parse_changed_files(raw)
    raw[0]["filename"] = "other.py"
    assert tuple(file.filename for file in select_changed_files(files, PathSettings())) == (
        "src/old.py",
    )
    with pytest.raises(FrozenInstanceError):
        files[0].filename = "other.py"


@pytest.mark.parametrize("status", ["added", "removed", "modified", "renamed", "copied",
                                   "changed", "unchanged"])
def test_known_statuses_are_preserved(status):
    from scrutare.engine.paths import ChangedFile, parse_changed_files

    assert parse_changed_files([{"filename": "a.py", "status": status}]) == (
        ChangedFile("a.py", status),
    )
    assert parse_changed_files([]) == ()


@pytest.mark.parametrize("data", [
    None, {}, (), "[]", [None], [{}], [{"filename": "a.py"}],
    [{"filename": "a.py", "status": ""}], [{"filename": "a.py", "status": "unknown"}],
    [{"filename": "a.py", "status": 1}],
    [{"filename": "a.py", "status": "modified", "previous_filename": "../secret"}],
    [{"filename": "a.py", "status": "modified"}, {"filename": "a.py", "status": "added"}],
])
def test_invalid_wire_file_records_fail_closed(data):
    from scrutare.engine.paths import parse_changed_files

    with pytest.raises(FindingError):
        parse_changed_files(data)


@pytest.mark.parametrize("name", [None, 1, "", "/secret", "../secret", "a/../secret",
                                  "a//b", "./a", "a/", "a\0b"])
def test_direct_file_constructor_reuses_path_validation(name):
    from scrutare.engine.paths import ChangedFile

    with pytest.raises(FindingError) as error:
        ChangedFile(name, "modified")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("status", [None, 1, "", " ", "MODIFIED", "unknown"])
def test_direct_file_constructor_rejects_invalid_status(status):
    from scrutare.engine.paths import ChangedFile

    with pytest.raises(FindingError):
        ChangedFile("a.py", status)


@pytest.mark.parametrize("previous", [1, "", "/a", "a/../b"])
def test_direct_constructor_validates_optional_previous_filename(previous):
    from scrutare.engine.paths import ChangedFile

    with pytest.raises(FindingError):
        ChangedFile("a.py", "renamed", previous)


@pytest.mark.parametrize("paths", [None, {}, PathSettings("*.py", ()),
                                  PathSettings([], ()), PathSettings((), ["*.md"]),
                                  PathSettings((1,), ()), PathSettings(("",), ()),
                                  PathSettings((" ",), ()), PathSettings((), ("a\0b",)),
                                  PathSettings(("../secret",), ()), PathSettings(("/a",), ())])
def test_selection_validates_settings_even_with_empty_files(paths):
    from scrutare.engine.paths import select_changed_files

    with pytest.raises(ConfigError):
        select_changed_files((), paths)


@pytest.mark.parametrize("files", [None, [], ({"filename": "a.py"},)])
def test_selection_requires_typed_immutable_files(files):
    from scrutare.engine.paths import select_changed_files

    with pytest.raises(FindingError):
        select_changed_files(files, PathSettings())


def test_selection_rejects_duplicate_direct_records_before_filtering():
    from scrutare.engine.paths import ChangedFile, select_changed_files

    with pytest.raises(FindingError):
        select_changed_files((ChangedFile("docs/a.py", "added"),
                              ChangedFile("docs/a.py", "removed")), PathSettings())


def test_defaults_exclude_lock_vendored_minified_and_snapshot_files_but_keep_manifests():
    lock_files = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock",
                  "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "web/package-lock.json",
                  "services/api/go.sum")
    bundled = ("vendor/github.com/x/y.go", "third_party/vendor/lib.rb",
               "node_modules/left-pad/index.js", "web/node_modules/a/b.js",
               "static/app.min.js", "static/app.min.css", "tests/__snapshots__/view.snap")
    manifests = ("package.json", "Gemfile", "go.mod", "Cargo.toml", "pyproject.toml",
                 "web/package.json")
    sources = ("src/vendor.py", "src/vendors/a.py", "app.js", "lock.py", "uv.locked")
    names = lock_files + bundled + manifests + sources
    assert select(names, exclude=PathSettings().exclude) == manifests + sources


def test_excluded_files_carry_their_reason_and_changed_lines():
    from scrutare.engine.paths import (
        ExcludedFile,
        count_changed_lines,
        excluded_changed_files,
        parse_changed_files,
    )

    files = parse_changed_files([
        {"filename": "src/app.py", "status": "modified"},
        {"filename": "uv.lock", "status": "modified"},
        {"filename": "src/gen/api.py", "status": "added"},
        {"filename": "docs/guide.md", "status": "modified"},
        {"filename": "other/x.py", "status": "modified"},
    ])
    excluded = excluded_changed_files(
        files, PathSettings(("src/**", "uv.lock", "docs/**")), frozenset({"src/gen/api.py"}),
        {"uv.lock": 120, "src/gen/api.py": 7, "docs/guide.md": 3, "other/x.py": 2})
    assert excluded == (
        ExcludedFile("uv.lock", "pattern", "uv.lock", 120),
        ExcludedFile("src/gen/api.py", "generated", None, 7),
        ExcludedFile("docs/guide.md", "pattern", "docs/**", 3),
        ExcludedFile("other/x.py", "not_included", None, 2),
    )
    assert excluded[0].to_dict() == {"filename": "uv.lock", "reason": "pattern",
                                     "pattern": "uv.lock", "changed_lines": 120}
    section = (b"diff --git a/uv.lock b/uv.lock\n--- a/uv.lock\n+++ b/uv.lock\n"
               b"@@ -1,3 +1,3 @@\n context\n-old\n+new\n+++plus\n---minus\n")
    assert count_changed_lines(section) == 4
    assert count_changed_lines(b"diff --git a/x.bin b/x.bin\nBinary files differ\n") == 0
    for reason, pattern, lines in (("pattern", None, 1), ("generated", "*.py", 1),
                                   ("other", None, 1), ("pattern", "x", -1)):
        with pytest.raises(FindingError):
            ExcludedFile("a.py", reason, pattern, lines)


@pytest.mark.parametrize("text,want", [
    ("gen/** linguist-generated\n", {"gen/a.py", "gen/keep.py", "gen/deep/b.py"}),
    ("*.pb.go linguist-generated=true\n", {"api.pb.go", "deep/x.pb.go"}),
    ("/root.js linguist-generated\n", {"root.js"}),
    ("gen/** linguist-generated\ngen/keep.py -linguist-generated\n",
     {"gen/a.py", "gen/deep/b.py"}),
    ("gen/** linguist-generated\ngen/keep.py linguist-generated=false\n",
     {"gen/a.py", "gen/deep/b.py"}),
    ("gen/** linguist-generated\ngen/keep.py !linguist-generated\n",
     {"gen/a.py", "gen/deep/b.py"}),
    ("# gen/** linguist-generated\n[attr]gen linguist-generated\n", set()),
    ("gen/ linguist-generated\n\"gen/a.py\" linguist-generated\n", set()),
    ("gen/** text eol=lf\n*.py linguist-vendored\n", set()),
])
def test_linguist_generated_rules_follow_gitattributes_order(text, want):
    from scrutare.engine.paths import generated_rules, is_generated

    names = ("gen/a.py", "gen/keep.py", "gen/deep/b.py", "api.pb.go", "deep/x.pb.go",
             "root.js", "deep/root.js", "src/app.py")
    rules = generated_rules(text)
    assert {name for name in names if is_generated(name, rules)} == want


def test_selection_leaves_out_generated_identities_after_patterns():
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    files = parse_changed_files([
        {"filename": "src/app.py", "status": "modified"},
        {"filename": "src/gen.py", "status": "modified"},
        {"filename": "src/new.py", "previous_filename": "gen/old.py", "status": "renamed"},
    ])
    selected = select_changed_files(files, PathSettings(), frozenset({"src/gen.py", "gen/old.py"}))
    assert tuple(file.filename for file in selected) == ("src/app.py",)
    with pytest.raises(FindingError):
        select_changed_files(files, PathSettings(), {"src/gen.py"})


def test_docs_list_every_default_exclude_and_how_to_extend_them():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs/path-filters.md").read_text(encoding="utf-8")
    reference = (root / "docs/config.md").read_text(encoding="utf-8")
    listed = "[" + ", ".join(f'"{pattern}"' for pattern in PathSettings().exclude) + "]"
    assert f"    exclude: {listed}\n" in guide
    assert listed in reference
    assert "exclude_generated" in guide and "exclude_generated" in reference
    # Keeping the defaults and adding one is spelled out with the full default list.
    assert "## Keep the defaults and add to them" in guide
    section = guide.split("## Keep the defaults and add to them", 1)[1].split("\n## ", 1)[0]
    assert all(f'"{pattern}"' in section for pattern in PathSettings().exclude)


# Documentation a code change describes (#169).

def docs_select(names, paths, generated=frozenset()):
    from scrutare.engine.paths import parse_changed_files, select_changed_files

    files = parse_changed_files([{"filename": name, "status": "modified"} for name in names])
    return tuple(file.filename for file in select_changed_files(files, paths, generated))


def test_docs_a_code_change_edits_are_reviewed_with_it():
    paths = PathSettings(review_docs_with_code=True)
    names = ("src/app.py", "docs/guide.md", "README.md", "uv.lock",
             "vendor/lib/README.md", "pkg/vendor/notes.md")
    # A file another default also matches stays out.
    assert docs_select(names, paths) == ("src/app.py", "docs/guide.md", "README.md")
    assert docs_select(names, PathSettings()) == ("src/app.py",)


def test_a_docs_only_change_still_has_nothing_to_review():
    from scrutare.engine.paths import ExcludedFile, excluded_changed_files, parse_changed_files

    paths = PathSettings(review_docs_with_code=True)
    assert docs_select(("docs/guide.md", "README.md", "uv.lock"), paths) == ()
    # Generated or not-included code does not count as code to review.
    assert docs_select(("README.md", "src/gen.py"), paths, frozenset({"src/gen.py"})) == ()
    assert docs_select(("README.md", "other/x.py"),
                       PathSettings(("src/**", "*.md"), review_docs_with_code=True)) == ()
    files = parse_changed_files([{"filename": "README.md", "status": "modified"},
                                 {"filename": "src/app.py", "status": "modified"}])
    assert excluded_changed_files(files, paths) == ()
    assert excluded_changed_files(files[:1], paths, changed_lines={"README.md": 4}) == (
        ExcludedFile("README.md", "pattern", "*.md", 4),)


def test_docs_with_code_follows_the_configuration_and_its_record():
    import json

    from scrutare.config import DEFAULT_EXCLUDE, parse_config

    minimal = "models:\n  default:\n    model: test-model\n"
    default = parse_config(minimal)
    assert default.github.paths.review_docs_with_code is True
    record = default.to_dict()
    assert record["github"]["paths"]["review_docs_with_code"] is True
    assert parse_config(json.dumps(record)) == default
    # An explicit list replaces the defaults exactly as before, even one equal to them.
    listed = json.dumps(list(DEFAULT_EXCLUDE))
    explicit = parse_config(minimal + f"github: {{paths: {{exclude: {listed}}}}}\n")
    assert explicit.github.paths == PathSettings()
    assert "review_docs_with_code" not in explicit.to_dict()["github"]["paths"]
    # So does a record from before this setting existed.
    del record["github"]["paths"]["review_docs_with_code"]
    assert parse_config(json.dumps(record)).github.paths.review_docs_with_code is False
    chosen = parse_config(minimal + "github: {paths: {exclude: ['*.md'], "
                                    "review_docs_with_code: true}}\n")
    assert docs_select(("a.py", "b.md"), chosen.github.paths) == ("a.py", "b.md")
    off = parse_config(minimal + "github: {paths: {review_docs_with_code: false}}\n")
    assert off.github.paths == PathSettings()
    with pytest.raises(ConfigError, match="github.paths.review_docs_with_code"):
        parse_config(minimal + "github: {paths: {review_docs_with_code: 1}}\n")


def test_docs_describe_reviewing_docs_with_code():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs/path-filters.md").read_text(encoding="utf-8")
    assert "## Documentation that a code change describes" in guide
    assert "| `github.paths.review_docs_with_code` |" in (
        root / "docs/config.md").read_text(encoding="utf-8")
