"""Skill generator permissions must never open the surrounding trust surface."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from shantytown import config, ephemeral as eph
from shantytown.job_writable_tracked import writable_files


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    for rel in (".agents/skills/generated/SKILL.md", ".agents/hooks.json"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "fixture")
    (root / ".agents/skills/generated/untracked.md").write_text("untracked")
    (root / ".agents/skills/generated/staged.md").write_text("new")
    git(root, "add", ".agents/skills/generated/staged.md")
    return root


def sandbox_roots(repo, prefixes):
    rec = dict(name="eph-task-test", job="task", harness="codex", workspace=str(repo),
               writable_tracked=prefixes)
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=repo.parent / "cache")
    value = next(a for a in args if a.startswith("sandbox_workspace_write.writable_roots="))
    return json.loads(value.split("=", 1)[1])


def test_declared_profile_grants_only_existing_committed_skill_file(repo):
    roots = sandbox_roots(repo, [".agents/skills/"])
    assert str(repo / ".agents/skills/generated/SKILL.md") in roots
    for rel in (".agents", ".agents/skills", ".agents/skills/generated",
                ".agents/hooks.json", ".agents/skills/generated/untracked.md",
                ".agents/skills/generated/staged.md", ".agents/skills/generated/new.md"):
        assert str(repo / rel) not in roots


def test_default_profile_preserves_protected_skills(repo):
    assert not any("/.agents/" in p for p in sandbox_roots(repo, []))


def test_narrow_prefix_does_not_match_a_sibling(repo):
    assert writable_files(repo, [".agents/skills/other/"]) == []
    assert writable_files(repo, [".agents/skills/generated/"]) == [
        str(repo / ".agents/skills/generated/SKILL.md")]


def test_undeclared_jobs_need_no_worktree():
    assert writable_files(None, []) == []
    with pytest.raises(ValueError, match="require a job worktree"):
        writable_files(None, [".agents/skills/"])


@pytest.mark.parametrize("kind", ["file-symlink", "directory-symlink", "hardlink", "directory", "missing"])
def test_replaced_tracked_paths_do_not_grant_access(repo, kind):
    path = repo / ".agents/skills/generated/SKILL.md"
    path.unlink()
    if kind == "file-symlink":
        path.symlink_to(repo / ".agents/hooks.json")
    elif kind == "directory-symlink":
        shutil.rmtree(path.parent)
        path.parent.symlink_to(repo.parent)
    elif kind == "hardlink":
        os.link(repo / ".agents/hooks.json", path)
    elif kind == "directory":
        path.mkdir()
    assert writable_files(repo, [".agents/skills/"]) == []


def test_tracked_symlinks_are_excluded_even_when_replaced_with_regular_file(repo):
    path = repo / ".agents/skills/link"
    path.symlink_to("generated/SKILL.md")
    git(repo, "add", str(path))
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "link")
    path.unlink()
    path.write_text("replacement")
    assert str(path) not in writable_files(repo, [".agents/skills/"])


@pytest.mark.parametrize("value", ['".agents/skills/"', '[".agents/"]', '[".agents/hooks/"]',
                                   '[".agents/skills/../hooks/"]', '["/tmp/"]',
                                   '[".agents/skills"]', '[false]'])
def test_bad_declarations_fail_closed(tmp_path, value):
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral.repo_limits."owner/repo"]\nwritable_tracked = ' + value + '\n')
    with pytest.raises(config.ConfigError, match="writable_tracked"):
        config.load(tmp_path)


def test_declaration_is_bound_to_matching_job_record(tmp_path):
    (tmp_path / "shantytown.toml").write_text(
        '[ephemeral.repo_limits."owner/repo"]\nwritable_tracked = [".agents/skills/"]\n')
    policy = config.load(tmp_path).ephemeral
    kwargs = dict(root=tmp_path, policy=policy, actor=None, administrator="lead",
                  host="example", now=1000., role_of=lambda _: "administrator")
    declared = eph.plan(eph.Request(job="task", item="example", repo="owner/repo"), **kwargs)
    other = eph.plan(eph.Request(job="task", item="example", repo="owner/other"), **kwargs)
    assert declared["writable_tracked"] == [".agents/skills/"]
    assert "writable_tracked" not in other


def test_declared_worktree_must_have_readable_head(tmp_path):
    with pytest.raises(ValueError, match="cannot resolve"):
        writable_files(tmp_path, [".agents/skills/"])


def test_real_sandbox_allows_declared_file_and_refuses_other_surfaces(repo):
    codex = shutil.which("codex")
    if not codex:
        pytest.skip("Codex CLI unavailable")
    base = [codex, "sandbox", "-c", 'sandbox_mode="workspace-write"']
    probe = subprocess.run(base + ["--", "true"], cwd=repo, capture_output=True, timeout=30)
    if probe.returncode:
        pytest.skip("Codex sandbox unavailable in this runner")
    script = ('from pathlib import Path; import sys; '
              'Path(sys.argv[1]).write_text("regenerated")')
    import sys
    skill = ".agents/skills/generated/SKILL.md"
    # The same operation must fail before the declaration is applied.
    plain = subprocess.run(base + ["--", sys.executable, "-c", script, skill],
                           cwd=repo, capture_output=True, timeout=30)
    assert plain.returncode != 0
    roots = writable_files(repo, [".agents/skills/"])
    fixed = base + ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(roots), "--"]
    for rel, allowed in ((skill, True), (".agents/hooks.json", False),
                         (".agents/skills/generated/untracked.md", False),
                         (".agents/skills/generated/new.md", False)):
        result = subprocess.run(fixed + [sys.executable, "-c", script, rel], cwd=repo,
                                capture_output=True, timeout=30)
        assert (result.returncode == 0) == allowed, result.stderr
