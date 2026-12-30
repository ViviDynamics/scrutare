"""Short read names must still bind exact source bytes, scope and replay."""
import json
import re
from hashlib import sha256

import pytest
from test_contract_context import RAW, fixture
from test_post_review import REF

from scrutare.config import ConfigError, parse_config
from scrutare.engine.ingestion import ingest_pr
from scrutare.engine.persona_inputs import prepare_persona_inputs
from scrutare.engine.review_inputs import (
    ReviewInputError,
    prepare_review_inputs,
    validate_prepared_inputs,
)
from scrutare.findings.citation_check import cited_read_map

SHORT = RAW.replace(b"compact_context: true", b"compact_context: true, short_paths: true")


def test_short_paths_require_a_compact_index():
    assert "short_paths" not in parse_config(RAW).to_dict()["inspection"]
    for broken in (SHORT.replace(b"short_paths: true", b"short_paths: 1"),
                   SHORT.replace(b"compact_context: true", b"compact_context: false")):
        with pytest.raises(ConfigError, match="short_paths"):
            parse_config(broken)
    cfg = parse_config(SHORT)
    assert parse_config(json.dumps(cfg.to_dict())) == cfg


def test_one_read_lists_real_short_names_and_the_patch_without_new_read_grants(tmp_path):
    raw = SHORT.replace(b"enabled: true", b"enabled: true, exclude: [api.md]")
    cfg = parse_config(raw)
    project = fixture()
    run = ingest_pr(project, REF, tmp_path, config_bytes=raw, config_data=cfg.to_dict(),
                    review_config=cfg)
    inputs = prepare_review_inputs(run, cfg)
    root = inputs.root
    prompt = prepare_persona_inputs(inputs, cfg.personas)[0].prompt
    assert "review.txt" in prompt and "sources.jsonl" not in prompt
    packet = root / "review.txt"
    data, patch = packet.read_bytes().split(b"\n\n", 1)
    assert patch == project.get_diff(REF).encode()
    header, *rows = map(json.loads, data.splitlines())
    assert header["revisions"]["head"] == "a" * 40
    names = set()
    read_map = cited_read_map(root)
    for row in rows:
        if row["status"] != "captured":
            assert "artifact" not in row
            continue
        name = row["artifact"]
        assert re.fullmatch(r"f[0-9]{3,}\.txt", name) and name not in names
        names.add(name)
        assert name in read_map[row["path"]]
        assert (root / name).read_bytes() == project.content[row["path"]]
        assert sha256((root / name).read_bytes()).hexdigest() == row["sha256"]
    assert len(read_map["src/page.js"]) == 2 and "api.md" not in read_map
    assert names == set().union(*read_map.values())
    assert "review.txt" not in names and not list(root.glob("repository-head-*.txt"))
    packet.write_bytes(packet.read_bytes().replace(b"f002.txt", b"f001.txt"))
    with pytest.raises(ReviewInputError):
        validate_prepared_inputs(inputs)
