"""The shared lint step must go red on a finding and on a revision it cannot fetch."""
import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "https://github.com/intigraph/.github"
STEP = "Lint direct forge comparisons with the pinned shared tool"


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def step(tmp_path, monkeypatch):
    """Run the workflow's own script against a local stand-in for the shared repository."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    [script] = [s["run"] for job in jobs.values() for s in job["steps"] if s.get("name") == STEP]
    shared, caller, shims = (tmp_path / name for name in ("shared", "caller", "bin"))
    for folder in (shared / "tools", caller, shims):
        folder.mkdir(parents=True)
    # The stand-in only has to prove that the fetched script decides the result.
    (shared / "tools/forge_lint.py").write_text(
        "import pathlib, sys\nsys.exit('caller.py:1: finding' if pathlib.Path('bad').exists() else 0)\n")
    git(shared, "init", "-q")
    git(shared, "add", ".")
    git(shared, "commit", "-qm", "lint")
    sleeps = tmp_path / "sleeps"
    (shims / "sleep").write_text(f'#!/bin/sh\necho "$1" >> "{sleeps}"\n')
    (shims / "sleep").chmod(0o755)
    monkeypatch.setenv("PATH", str(shims), prepend=os.pathsep)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{shared}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", UPSTREAM)

    def run(revision):
        (caller / ".forge-lint-revision").write_text(revision + "\n")
        result = subprocess.run(["bash", "-e", "-c", script], cwd=caller, capture_output=True, text=True)
        return result, sleeps.read_text().split() if sleeps.exists() else []

    run.head, run.caller = git(shared, "rev-parse", "HEAD"), caller
    return run


def test_recorded_revision_is_a_full_commit_id():
    assert len(bytes.fromhex((ROOT / ".forge-lint-revision").read_text().strip())) == 20


def test_fetched_lint_decides_the_result(step):
    result, sleeps = step(step.head)
    assert (result.returncode, sleeps) == (0, []), result.stderr
    (step.caller / "bad").touch()
    result, _ = step(step.head)
    assert result.returncode == 1 and "caller.py:1: finding" in result.stderr


def test_unknown_revision_is_red_after_three_tries(step):
    result, sleeps = step("0" * 39 + "1")
    assert result.returncode == 1 and "after 3 tries" in result.stdout
    assert sleeps == ["2", "5"]


@pytest.mark.parametrize("revision", ["", "main", "115ce7e"])
def test_anything_but_a_full_commit_id_is_red_before_a_fetch(step, revision):
    result, sleeps = step(revision)
    assert result.returncode != 0 and sleeps == []
