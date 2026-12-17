"""The controller checks out an approved PR head before the job sees its kit."""
import subprocess
from pathlib import Path

import pytest

from shantytown import cli, ephemeral as eph, workspace
from test_ephemeral import store, _st, _git  # noqa: F401


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


def heads(repo):
    skill = repo / '.agents/skills/x/SKILL.md'
    skill.parent.mkdir(parents=True)
    skill.write_text('base skill\n')
    _git('add', '.', cwd=repo)
    _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'base skill', cwd=repo)
    base = git(repo, 'rev-parse', 'HEAD')
    skill.write_text('approved skill\n')
    _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'change skill', cwd=repo)
    head = git(repo, 'rev-parse', 'HEAD')
    _git('update-ref', 'refs/remotes/origin/main', base, cwd=repo)
    return base, head


def record(head):
    return dict(name='eph-task-example', job='task', repo='o/n', pr=7,
                head=head, publication_binding=dict(repo='o/n', pr=7, head=head, branch='fix'))


def test_controller_checks_out_approved_skill_bytes(store):
    repo = cli._resolve_repo('o/n')
    base, head = heads(repo)
    rec = record(head)
    ws = Path(eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree))
    assert git(ws, 'rev-parse', 'HEAD') == head != base
    assert (ws / '.agents/skills/x/SKILL.md').read_text() == 'approved skill\n'
    rec.update(workspace=str(ws), worktree_base_sha=head)
    assert eph.trust_surface_refusal(rec, before_provision=True) == ''
    (ws / '.agents/skills/x/SKILL.md').write_text('foreign skill\n')
    assert 'tracked trust surface differs' in eph.trust_surface_refusal(rec, before_provision=True)


def test_head_move_refuses_without_mutating_existing_tree(store):
    repo = cli._resolve_repo('o/n')
    base, head = heads(repo)
    rec = record(base)
    ws = eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree)
    rec = record(head)
    with pytest.raises(eph.Refused, match='head-move-needs-controller'):
        eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree)
    assert git(ws, 'rev-parse', 'HEAD') == base


def test_missing_approved_commit_never_falls_back(store):
    repo = cli._resolve_repo('o/n')
    with pytest.raises(eph.Refused, match='approved head unavailable'):
        eph.prepare_source_worktree(repo, record('f' * 40), ensure=workspace.ensure_worktree)
    assert not workspace.worktree_for(repo, 'eph-task-example').exists()


def test_requested_and_leased_head_must_agree(store):
    rec = record('a' * 40)
    rec['head'] = 'b' * 40
    with pytest.raises(eph.Refused, match='approved head moved'):
        eph.prepare_source_worktree(cli._resolve_repo('o/n'), rec, ensure=workspace.ensure_worktree)


def test_spawn_uses_bound_head_before_settings(store, monkeypatch):
    root, _, launched = store
    repo = cli._resolve_repo('o/n')
    _, head = heads(repo)
    monkeypatch.setattr(cli, '_spawn_task_publication_binding', lambda rec, *, cfg, task_args=None: record(head)['publication_binding'])
    original = eph.write_attended_settings
    def settings(rec, **kwargs):
        assert git(rec['workspace'], 'rev-parse', 'HEAD') == head
        assert (Path(rec['workspace']) / '.agents/skills/x/SKILL.md').read_text() == 'approved skill\n'
        return original(rec, **kwargs)
    monkeypatch.setattr(eph, 'write_attended_settings', settings)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n', '--pr', '7',
               '--item', 'it-1') == cli.OK
    [rec] = eph.records(root)
    assert rec['worktree_base_sha'] == head
    assert launched


@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_real_provisioning_preserves_approved_repository_skill(store, monkeypatch, harness):
    from test_spawn_provision_trust import exercise_spawn
    repo = cli._resolve_repo('o/n')
    _, head = heads(repo)
    exercise_spawn(store, monkeypatch, harness, False, None, repository=repo, pr_head=head)
    [rec] = eph.records(store[0])
    ws = Path(rec['workspace'])
    assert (ws / '.agents/skills/x/SKILL.md').read_text() == 'approved skill\n'
    assert not (ws / '.agents/skills/x').is_symlink()
    assert eph.trust_surface_refusal(rec, expected_servers=['bobbin']) == ''


def test_pr_repair_head_moves_have_a_named_exec_policy_refusal(tmp_path):
    from test_codex_job_rules import _codex
    import json
    codex = _codex()
    if not codex:
        pytest.skip('Codex execpolicy unavailable')
    rec = dict(record('a' * 40), harness='codex')
    rules = eph.write_codex_job_rules(rec, tmp_path, unattended=False)
    for command in (['git', 'switch', 'other'], ['git', 'checkout', 'b' * 40]):
        result = subprocess.run([codex, 'execpolicy', 'check', '-r', str(rules), *command],
                                capture_output=True, text=True, check=True)
        assert json.loads(result.stdout)['decision'] == 'forbidden'
        assert 'head-move-needs-controller' in result.stdout
    for command in (['git', 'merge', 'origin/main'],
                    ['git', 'restore', '--ours', '--worktree', '--', 'source'],
                    ['git', 'restore', '--theirs', '--worktree', '--', 'source']):
        result = subprocess.run([codex, 'execpolicy', 'check', '-r', str(rules), *command],
                                capture_output=True, text=True, check=True)
        assert json.loads(result.stdout).get('decision') != 'forbidden'


def test_approved_checkout_does_not_make_skills_writable(store, tmp_path):
    from test_codex_job_rules import _codex, _bwrap_ok
    import sys
    repo = cli._resolve_repo('o/n')
    _, head = heads(repo)
    rec = dict(record(head), harness='codex', worktree_of=str(repo))
    ws = eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree)
    rec['workspace'] = ws
    args = eph.codex_job_sandbox(rec, unattended=False, cache_home=tmp_path / 'cache')
    assert not any(str(Path(ws) / '.agents') in arg for arg in args)
    codex = _codex()
    if not codex or not _bwrap_ok():
        pytest.skip('Codex sandbox unavailable in this runner')
    script = 'from pathlib import Path; import sys; Path(sys.argv[1]).write_text("changed")'
    skill = Path(ws) / '.agents/skills/x/SKILL.md'
    result = subprocess.run([codex, 'sandbox', *args, '--', sys.executable, '-c', script, str(skill)],
                            cwd=ws, capture_output=True, timeout=30)
    assert result.returncode != 0
    assert skill.read_text() == 'approved skill\n'


@pytest.mark.parametrize('job', ['task', 'triage'])
def test_repair_prompt_allows_merge_and_path_resolution_without_head_switch(job):
    rec = dict(record('a' * 40), job=job, item='it-1', harness='codex',
               worktree_of='/example/repo', workspace='/example/work', deadline=1800000000,
               administrator='admin', max_turns=40)
    prompt = eph.prompt(rec)
    assert 'merge the current base branch into this branch' in prompt
    # A merge into a mergeable PR adds only main's history, which a stale scrub refused.
    assert 'If the PR reads mergeable, do not merge the base branch' in prompt
    assert 'If the PR reads\n   mergeable, do not merge the base branch' in eph._PR_TRIAGE
    assert 'git restore --ours --worktree -- <paths>' in prompt
    assert 'fresh controller launch if a head move is needed' not in prompt
