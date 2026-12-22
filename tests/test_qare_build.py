"""The hosted QA build runs without access to GitHub."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_qa_build_uses_the_pinned_runtime_without_cloning():
    dockerfile = (ROOT / "qa.Dockerfile").read_text()
    assert "git clone" not in dockerfile
    assert re.search(
        r"^COPY --from=ghcr\.io/vividynamics/scrutare:[\d.]+"
        r"@sha256:[0-9a-f]{64} /opt/nare /opt/nare$",
        dockerfile, re.MULTILINE,
    )
    assert 'test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"' in dockerfile
    assert "SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare/bin/nare" in dockerfile
