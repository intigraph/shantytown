"""A job's "has main moved?" decision must see main as the remote has it now.

Reproduces the stale case: a job worktree is cut, main moves on the remote,
and only then does the job decide. A decision taken from the checkout's own
refs (local `main` or the origin/main fetched at the cut) says "not moved";
the check must fetch and say "moved", naming the new sha.
"""
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import venv

import pytest

from shantytown import ephemeral as eph
from shantytown import main_check


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(cwd, name):
    (cwd / name).write_text(name + "\n")
    git(cwd, "add", name)
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", name)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    upstream = tmp_path / "upstream"
    subprocess.run(["git", "clone", "-q", str(remote), str(upstream)], check=True,
                   capture_output=True)
    git(upstream, "checkout", "-qb", "main")
    first = commit(upstream, "a")
    git(upstream, "push", "-q", "origin", "main")
    # The job's checkout, cut while main is `first`, with a PR branch on it.
    job = tmp_path / "job"
    subprocess.run(["git", "clone", "-q", str(remote), str(job)], check=True, capture_output=True)
    git(job, "checkout", "-qb", "wt/job")
    commit(job, "work")
    return upstream, job, first


def move_main(upstream):
    moved = commit(upstream, "landed")
    git(upstream, "push", "-q", "origin", "main")
    return moved


def test_stale_snapshot_says_not_moved_but_check_sees_new_sha(repos):
    upstream, job, first = repos
    moved = move_main(upstream)
    # The stale decision: the checkout's own refs still say main is `first`.
    for ref in ("main", "origin/main"):
        stale = git(job, "rev-parse", ref)
        assert stale == first
        assert subprocess.run(["git", "-C", str(job), "merge-base", "--is-ancestor", stale,
                               "HEAD"]).returncode == 0
    result = main_check.check(job)
    assert result["main"] == moved
    assert result["moved"] is True
    line = main_check.render(result)
    assert f"origin/main={moved}" in line and "verdict=moved" in line


def test_contained_when_head_already_has_main(repos):
    upstream, job, first = repos
    moved = move_main(upstream)
    git(job, "fetch", "-q", "origin")
    git(job, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q",
        "--no-edit", moved)
    result = main_check.check(job)
    assert result == dict(result, main=moved, moved=False)
    assert "verdict=contained" in main_check.render(result)


def test_force_moved_main_is_taken_from_the_remote(repos):
    upstream, job, first = repos
    old_tip = move_main(upstream)
    git(job, "fetch", "-q", "origin")
    assert git(job, "rev-parse", "origin/main") == old_tip
    git(upstream, "reset", "-q", "--hard", first)
    rewritten = commit(upstream, "rewritten")
    assert subprocess.run(["git", "-C", str(upstream), "merge-base", "--is-ancestor",
                           old_tip, rewritten]).returncode == 1
    git(upstream, "push", "-qf", "origin", "main")
    assert main_check.check(job)["main"] == rewritten


def test_unreachable_remote_is_unknown_never_not_moved(repos, capsys, monkeypatch):
    _, job, _ = repos
    git(job, "remote", "set-url", "origin", str(job.parent / "gone.git"))
    monkeypatch.chdir(job)
    assert main_check.main([]) == 2
    out = capsys.readouterr().out
    assert "verdict=UNKNOWN" in out and "verdict=contained" not in out


def test_cli_exit_codes_name_the_sha(repos, capsys, monkeypatch):
    upstream, job, _ = repos
    monkeypatch.chdir(job)
    assert main_check.main([]) == 0
    moved = move_main(upstream)
    assert main_check.main([]) == 1
    assert f"origin/main={moved}" in capsys.readouterr().out


@pytest.mark.parametrize("branch", ["--upload-pack=x", "a..b", "main;rm"])
def test_refuses_option_like_or_odd_branch_names(repos, branch):
    _, job, _ = repos
    with pytest.raises(main_check.Unknown):
        main_check.check(job, branch=branch)


def test_source_job_brief_points_at_the_fresh_main_check():
    text = eph.main_check_guidance()
    assert "-m shantytown.main_check" in text and "Quote" in text
    assert "local `main`" in text


def test_main_check_command_ignores_older_checkout(repos, monkeypatch):
    _, job, first = repos
    # Model the host installation even when pytest runs from an uninstalled tree.
    host = job.parent / "host"
    venv.create(host, with_pip=False)
    python = host / "bin" / "python"
    site = subprocess.check_output(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()
    installed = Path(site) / "shantytown"
    installed.mkdir()
    (installed / "__init__.py").touch()
    shutil.copy(main_check.__file__, installed)
    checkout = job / "shantytown"
    checkout.mkdir()
    (checkout / "__init__.py").touch()

    monkeypatch.setattr(sys, "executable", str(python))
    result = subprocess.run(shlex.split(eph.main_check_command()), cwd=job,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert f"origin/main={first}" in result.stdout and "verdict=contained" in result.stdout
