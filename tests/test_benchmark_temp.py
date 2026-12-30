"""Exercise benchmark scratch lifetime in a separate, real pytest session."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest


def run_check(root, base, outcome="pass"):
    tests = root / "tests"
    (tests / "helpers").mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("conftest.py"), tests / "conftest.py")
    helper = Path(__file__).with_name("helpers") / "benchmark_scratch.py"
    shutil.copyfile(helper, tests / "helpers" / helper.name)
    (tests / "test_check.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_check(tmp_path):\n"
        "    Path('used').write_text(str(tmp_path.parent))\n"
        "    (tmp_path / 'config.json').write_text('test fixture')\n"
        "    (tmp_path / 'link').symlink_to(Path('report').resolve())\n"
        "    tmp_path.chmod(0o555)\n"
        f"    {outcome}\n",
        encoding="utf-8",
    )
    (root / "report").write_text("keep", encoding="utf-8")
    scratch = root / "scratch"
    scratch.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", TMPDIR=str(scratch))
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(base), "tests"],
        cwd=root, env=env, capture_output=True, text=True, timeout=30,
    )
    assert (root / "used").is_file(), result.stdout + result.stderr
    assert (root / "report").read_text() == "keep"
    return result, Path((root / "used").read_text())


@pytest.mark.parametrize(("name", "outcome", "code"), [
    ("tmp0", "pass", 0),
    ("tmp-py314-2", "assert False", 1),
    ("tmpExtra", "raise KeyboardInterrupt", 2),
    ("tmp-rerun", "os._exit(17)", 17),
])
def test_benchmark_removes_its_own_read_only_fixtures_on_exit(tmp_path, name, outcome, code):
    run = tmp_path / "scrutare-bench/results/20260101T000000Z"
    checks = run / "checks"
    checks.mkdir(parents=True)
    (run / "assessment.md").write_text("saved")
    (checks / "tmp-other").mkdir()
    (checks / "tmp-other/active").write_text("busy")
    result, used = run_check(tmp_path, checks / name, outcome)
    assert result.returncode == code, result.stdout + result.stderr
    if code == 17:
        # A killed test process can't wait for cleanup itself.
        deadline = time.monotonic() + 5
        while any((tmp_path / "scratch").iterdir()) and time.monotonic() < deadline:
            time.sleep(0.02)
    assert not used.exists()
    assert not (checks / name).exists()
    assert not list((tmp_path / "scratch").iterdir())
    assert (run / "assessment.md").read_text() == "saved"
    assert (checks / "tmp-other/active").read_text() == "busy"


def test_existing_benchmark_folder_is_never_claimed_by_a_second_check(tmp_path):
    base = tmp_path / "scrutare-bench/results/20260101T000000Z/checks/tmp314_0"
    base.mkdir(parents=True)
    (base / "active").write_text("busy")
    result, used = run_check(tmp_path, base)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (base / "active").read_text() == "busy"
    assert not used.exists()


@pytest.mark.parametrize("path", [
    "other/results/20260101T000000Z/checks/tmp0",
    "scrutare-bench/results/manual/checks/tmp0",
    "scrutare-bench/results/20260101T000000Z/checks/diagnostic",
])
def test_other_explicit_basetemps_keep_pytest_behavior(tmp_path, path):
    base = tmp_path / path
    base.parent.mkdir(parents=True)
    result, used = run_check(tmp_path, base)
    assert result.returncode == 0, result.stdout + result.stderr
    assert used == base.resolve()
    assert any(used.glob("*/config.json"))
