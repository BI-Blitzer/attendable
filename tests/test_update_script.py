"""Run the commands of update.js (the Update button in Pinokio) on a throwaway clone, with a stand-in for uv."""
import os
import re
import subprocess
from pathlib import Path

import pytest

UPDATE_JS = Path(__file__).parent.parent / "update.js"
FAILED = "UPDATE DID NOT FINISH"
BACKUP = "run --no-sync python scripts/backup.py --auto"
SYNC = "sync"
DB_INIT = "run python main.py db init"


@pytest.fixture
def install(tmp_path, monkeypatch):
    """An installed copy one release behind, whose uv.lock was rewritten by "uv sync"."""
    no_config = tmp_path / "gitconfig"
    no_config.touch()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(no_config))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")

    def git(cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    upstream, app = tmp_path / "upstream", tmp_path / "app"
    upstream.mkdir()
    git(upstream, "init")
    for release in ("old", "new"):
        for name in ("uv.lock", "code.py"):
            (upstream / name).write_text(f"{release}\n")
        git(upstream, "add", ".")
        git(upstream, "commit", "-m", release)
        if release == "old":
            git(tmp_path, "clone", str(upstream), str(app))
    (app / "uv.lock").write_text("rewritten\n")

    # The stand-in prints its arguments, and fails when they are UV_FAILS
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text('#!/bin/sh\necho "ran uv $*"\n[ "$*" != "$UV_FAILS" ]\n', newline="\n")
    (bin_dir / "uv").chmod(0o755)
    (bin_dir / "uv.cmd").write_text('@echo ran uv %*\n@if "%*"=="%UV_FAILS%" exit /b 1\n@exit /b 0\n')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("UV_FAILS", "nothing")
    return app


def click_update(app: Path) -> str:
    """Each step gets its own shell, and the next step runs whatever the last one returned."""
    steps = re.findall(r'message:\s*"([^"]*)"', UPDATE_JS.read_text())
    assert steps
    return "".join(
        subprocess.run(s, shell=True, cwd=app, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout
        for s in steps
    )


def _uv_commands(output: str) -> list[str]:
    return re.findall(r"^ran uv (.*?)\s*$", output, re.M)


def test_update_works_when_uv_has_rewritten_the_lock_file(install):
    output = click_update(install)
    assert (install / "code.py").read_text() == "new\n", output
    assert (install / "uv.lock").read_text() == "new\n"
    assert _uv_commands(output) == [BACKUP, SYNC, DB_INIT]
    assert FAILED not in output
    assert FAILED not in click_update(install)  # nothing new to pull


def test_update_stops_and_says_so_when_the_pull_fails(install):
    (install / "code.py").write_text("my own change\n")
    output = click_update(install)
    assert (install / "code.py").read_text() == "my own change\n"
    assert _uv_commands(output) == [BACKUP]
    assert FAILED in output.splitlines()[-1]


@pytest.mark.parametrize("ran", [[BACKUP], [BACKUP, SYNC], [BACKUP, SYNC, DB_INIT]])
def test_update_stops_and_says_so_when_uv_fails(install, monkeypatch, ran):
    monkeypatch.setenv("UV_FAILS", ran[-1])
    output = click_update(install)
    assert _uv_commands(output) == ran
    assert FAILED in output.splitlines()[-1]
    if ran == [BACKUP]:  # without a copy, nothing may change
        assert (install / "code.py").read_text() == "old\n"
