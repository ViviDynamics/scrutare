"""Test session setup and the local gh executable for subprocess tests."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Give each benchmark check private scratch before pytest sets up tmp_path."""
    requested = config.getoption("basetemp")
    if not requested:
        return
    path = Path(os.path.abspath(requested)).as_posix()
    if not re.search(r"/scrutare-bench/results/\d{8}T\d{6}Z/checks/tmp[\w-]*\Z", path):
        return

    # Pytest empties an explicit basetemp on first use. Never hand it a shared
    # path. The helper owns its directory and sees EOF even if pytest is killed.
    helper = Path(__file__).with_name("helpers") / "benchmark_scratch.py"
    owner = subprocess.Popen(
        [sys.executable, "-I", "-B", str(helper)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )

    def finish():
        owner.communicate()  # Close the pipe and wait for removal on normal exit.
        if owner.returncode:
            raise pytest.UsageError("Benchmark scratch directory cleanup failed")

    config.add_cleanup(finish)
    directory = json.loads(owner.stdout.readline())
    config.option.basetemp = str(Path(directory) / "fixtures")


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    raw_diff = b"diff --git a/example.py b/example.py\r\n+print('h\xc3\xa9llo')\r\n"
    executable = tmp_path / "gh"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if '--header' in args:\n"
        f"    sys.stdout.buffer.write({raw_diff!r})\n"
        "elif '--paginate' in args:\n"
        "    print(json.dumps([[{'filename': 'example.py', 'status': 'modified'}]]))\n"
        "else:\n"
        "    print(json.dumps({'number': 12, 'state': 'open', 'merged': False,\n"
        "        'head': {'sha': 'abc123'}, 'changed_files': 1,\n"
        "        'base': {'ref': 'main', 'sha': 'base123',\n"
        "                 'repo': {'full_name': 'owner/repo'}}}))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    return raw_diff
