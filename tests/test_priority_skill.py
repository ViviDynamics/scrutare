"""Exercise the portable skill with Scrutare's real path selection and routing."""

import json
import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "scrutare-priorities"
EXAMPLE = SKILL / "assets" / "example.yaml"


def preview(*args, config=EXAMPLE, expected=0):
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SKILL / "scripts" / "preview.py"),
         "--config", str(config), *args], capture_output=True, text=True, timeout=15)
    assert result.returncode == expected, result.stderr
    if expected:
        assert not result.stdout
        return result.stderr
    assert "system_prompt" not in result.stdout and "model" not in result.stdout
    return json.loads(result.stdout)


def test_project_priorities_activate_independently_and_together():
    billing = "src/billing/retries.py"
    exports = "src/reports/export.py"
    paths = preview(billing, exports, "tests/billing/test_retry.py")
    assert set(paths["reviewers"]) == {"senior-dev", "security", "payment-retries", "report-export"}
    assert paths["activated"] == {"payment-retries": [billing], "report-export": [exports]}
    assert paths["groups"]["billing"]["tests"] == ["tests/billing/test_retry.py"]
    assert preview("src/unrelated.py")["activated"] == {}
    assert preview("--rename", billing, "src/legacy/payment.py")["activated"] == {
        "payment-retries": [billing]}
    assert preview("tests/billing/test_retry.py")["activated"] == {}


def test_priority_preview_respects_exclusions_and_disabled_routing(tmp_path):
    path = "src/billing/retries.py"
    excluded = preview(path, "--generated", path)
    assert excluded["excluded"] == {path: "generated"}
    assert not excluded["reviewers"] and not excluded["activated"]
    config = tmp_path / "scrutare.yaml"
    raw = "personas: [senior-dev]\nmodels: {default: {model: example}}\n"
    config.write_text(raw)
    assert preview(path, config=config)["reviewers"] == ["senior-dev"]
    assert config.read_text() == raw
    config.write_text(raw + "inspection: {batch_lines: 500}\nrouting: {enabled: true}\n")
    assert "batch_lines" in preview(path, config=config, expected=2)
