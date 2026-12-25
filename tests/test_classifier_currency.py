"""The PR classifier's answer counts only from a current execution copy."""
import os
import subprocess
import sys
import time

import pytest

from shantytown import classifier_currency as currency, ephemeral as eph
from shantytown.forge_lifecycle import _helper


def git(cwd, *argv):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *argv],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def publish(source, path, text):
    (source / path).parent.mkdir(parents=True, exist_ok=True)
    (source / path).write_text(text)
    git(source, "add", "-A")
    git(source, "commit", "-qm", f"change {path}")


@pytest.fixture
def copies(tmp_path, monkeypatch):
    """A classifier repository and this host's execution copy of it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-qb", "main")
    publish(source, "scripts/pr-risk.py", "import json\nx = Path(__file__).with_name('scorer.py')\n"
            "def skips():\n    from head_skips import source_head_skips\n")
    publish(source, "scripts/scorer.py", "y = Path(__file__).with_name(\"bridge.py\")\n")
    publish(source, "scripts/bridge.py", "")
    publish(source, "scripts/head_skips.py", "import os, base_skips as base\n")
    publish(source, "scripts/base_skips.py", "z = Path(__file__).with_name('budget.py')\n")
    publish(source, "scripts/budget.py", "")
    publish(source, "scripts/lib/helper.py", "")
    root = _helper().parents[1]
    root.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(source), str(root))
    git(root, "fetch", "-q", "origin", "main")
    return source, root


def test_a_matching_copy_is_current(copies):
    source, root = copies
    revision, line = currency.read(_helper())
    assert revision == git(source, "rev-parse", "HEAD") and line.startswith("current: ")


def test_commits_that_do_not_touch_the_classifier_leave_it_current(copies):
    source, root = copies
    publish(source, "scripts/unrelated.sh", "true\n")
    git(root, "fetch", "-q", "origin", "main")
    assert currency.read(_helper())[0] == git(root, "rev-parse", "HEAD")


# with_name: scorer, and bridge behind it. from-import: head_skips. import:
# base_skips, a sibling of a sibling, and budget behind that one.
SIBLINGS = [f"scripts/{name}.py" for name in ("scorer", "bridge", "head_skips", "base_skips", "budget")]


def test_only_files_beside_the_script_are_followed(copies):
    source, root = copies
    paths = currency._closure(root / "scripts")
    assert set(SIBLINGS) <= set(paths)
    # `json` and `os` have no file here. Their names are compared, nothing more.
    assert [p for p in paths if p.endswith(".py") and not (root / p).exists()] == [
        "scripts/json.py", "scripts/os.py"]


@pytest.mark.parametrize("path", ["scripts/pr-risk.py", *SIBLINGS,
                                  "scripts/lib/helper.py", "config/pr-risk/policy.json"])
def test_a_copy_behind_the_classifier_is_unknown(copies, path):
    source, root = copies
    publish(source, path, "changed = 1\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and "behind main" in line


@pytest.mark.parametrize("case,why", [("modified", "local changes"), ("old-fetch", "last fetched"),
                                      ("never-fetched", "FileNotFoundError"), ("no-main", "rev-parse"),
                                      ("missing", "FileNotFoundError")])
def test_an_unproved_copy_is_unknown(copies, case, why):
    source, root = copies
    if case == "modified":
        (root / "scripts/lib/helper.py").write_text("edited = 1\n")
    elif case == "old-fetch":
        then = time.time() - currency.MAX_FETCH_AGE - 60
        os.utime(root / ".git/FETCH_HEAD", (then, then))
    elif case == "never-fetched":
        (root / ".git/FETCH_HEAD").unlink()
    elif case == "no-main":
        git(root, "update-ref", "-d", "refs/remotes/origin/main")
    elif case == "missing":
        (root / "scripts/pr-risk.py").unlink()
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line


@pytest.mark.parametrize("path", SIBLINGS)
def test_an_edited_sibling_is_unknown(copies, path):
    source, root = copies
    (root / path).write_text("edited = 1\n")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and "local changes" in line


@pytest.mark.parametrize("path", SIBLINGS)
@pytest.mark.parametrize("how", ["deleted", "directory", "dangling-link", "not-text", "not-python"])
def test_a_sibling_that_cannot_be_read_is_unknown(copies, path, how):
    source, root = copies
    script = root / path
    script.unlink()
    if how == "directory":
        script.mkdir()
    elif how == "dangling-link":
        script.symlink_to("nowhere.py")
    elif how == "not-text":
        script.write_bytes(b"\xff\xfe\x00")
    elif how == "not-python":
        script.write_text("def (:\n")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN")


@pytest.mark.parametrize("how,why", [("dangling-link", "FileNotFoundError"), ("not-python", "SyntaxError")])
def test_an_unreadable_sibling_that_matches_main_is_still_unknown(copies, how, why):
    """git sees no difference here, so only the read itself can say no."""
    source, root = copies
    script = source / "scripts/head_skips.py"
    script.unlink()
    if how == "dangling-link":
        script.symlink_to("nowhere.py")
    else:
        script.write_text("def (:\n")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "unreadable sibling")
    git(root, "pull", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line


def test_a_sibling_that_exists_only_on_main_is_unknown(copies):
    source, root = copies
    publish(source, "scripts/json.py", "shadow = 1\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line


def test_the_command_a_job_runs_exits_2_unless_current(copies):
    source, root = copies
    def check():
        return subprocess.run([sys.executable, "-m", "shantytown.classifier_currency"],
                              capture_output=True, text=True)
    assert check().returncode == 0
    (root / ".git/FETCH_HEAD").unlink()
    result = check()
    assert result.returncode == 2 and result.stdout.startswith("UNKNOWN")


@pytest.mark.parametrize("job", ["task", "review", "triage"])
def test_a_job_is_told_what_to_do_with_an_approved_unarmed_pull_request(tmp_path, job):
    from test_ephemeral import _rec
    assert "not yours to arm" not in eph.prompt(_rec(tmp_path, job="task"))  # no repository, no PR
    text = " ".join(eph.prompt(_rec(tmp_path, job=job, repo="o/n", pr=7)).split())
    assert "not yours to arm" in text and "`gh pr merge` is denied to jobs on purpose" in text
    assert "-m shantytown.classifier_currency`" in text and "the tier is UNKNOWN" in text
