"""The controller checks out an approved PR head before the job sees its kit."""
import fcntl
import os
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


def test_requeued_launch_names_never_hand_a_job_another_prs_branch(store, monkeypatch):
    # Two --pr task jobs requeued after their worktrees were cut came back with
    # each other's names; worktree add reused the other's wt/<name> branch, so
    # each started at the other PR's head and the head guard refused both.
    root, _, _ = store
    repo = cli._resolve_repo('o/n')
    first_head, second_head = heads(repo)
    monkeypatch.setattr(eph, '_teardown_io', lambda root, name, rec, *, git: {
        'workspace_teardown': 'kept (holds work): ' + str(rec['workspace'])})
    names = ('ankylo', 'cory')

    def launch(pr, head):
        with eph.lock(root):
            rec = dict(record(head), name=eph.new_name('task', root=root, names=names),
                       pr=pr, state=eph.LAUNCHING, item=f'it-{pr}')
            rec['publication_binding']['pr'] = pr
            rec['workspace'] = str(workspace.worktree_for(repo, rec['name']).absolute())
            rec['worktree_of'] = str(repo)
            rec['worktrees'] = [dict(workspace=rec['workspace'], worktree_of=str(repo))]
            eph.write(root, rec)
        return rec, eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree)

    def requeue(rec):
        ticket = eph.ticket_for(eph.Request(job='task', item=rec['item']), harness='claude',
                                priority=1, requester='boss', now=1)
        eph.teardown(root, rec['name'], kill_session=lambda _: None,
                     session_exists=lambda _: False, requeue=ticket)

    # The first attempt: PR 1 takes ankylo, PR 2 takes cory, both requeue.
    a, _ = launch(1, first_head)
    b, _ = launch(2, second_head)
    assert (a['name'], b['name']) == ('eph-task-ankylo', 'eph-task-cory')
    requeue(a)
    requeue(b)
    assert eph.records(root) == []

    # The check can fail: without the holds the names are free again and the
    # retry for PR 2 lands on ankylo's branch at PR 1's head.
    holds = {p.name: p.read_bytes() for p in (eph.ledger_dir(root) / 'held-names').iterdir()}
    assert sorted(holds) == ['eph-task-ankylo.json', 'eph-task-cory.json']
    for p in (eph.ledger_dir(root) / 'held-names').iterdir():
        p.unlink()
    with eph.lock(root):
        assert eph.new_name('task', root=root, names=names) == 'eph-task-ankylo'
    for name, body in holds.items():
        (eph.ledger_dir(root) / 'held-names' / name).write_bytes(body)

    # The retries arrive in the other order; each still starts at its own head.
    second, second_ws = launch(2, second_head)
    first, first_ws = launch(1, first_head)
    assert {second['name'], first['name']}.isdisjoint({'eph-task-ankylo', 'eph-task-cory'})
    assert git(second_ws, 'rev-parse', 'HEAD') == second_head
    assert git(first_ws, 'rev-parse', 'HEAD') == first_head

    # Once its tree and branch are gone, a held name is free again; a branch
    # left behind keeps it held.
    _git('worktree', 'remove', '--force', a['workspace'], cwd=repo)
    assert eph.name_held(root, 'eph-task-ankylo')
    _git('branch', '-D', 'wt/eph-task-ankylo', cwd=repo)
    assert not eph.name_held(root, 'eph-task-ankylo')
    assert not (eph.ledger_dir(root) / 'held-names' / 'eph-task-ankylo.json').exists()
    assert eph.name_held(root, 'eph-task-cory')


def test_unreadable_name_hold_keeps_the_name(tmp_path):
    hold = eph.ledger_dir(tmp_path) / 'held-names' / 'eph-task-rex.json'
    hold.parent.mkdir(parents=True)
    hold.write_text('{not json')
    assert eph.name_held(tmp_path, 'eph-task-rex')
    assert eph.new_name('task', root=tmp_path, names=('rex',)) == 'eph-task-rex-2'


def test_requeue_without_a_worktree_holds_no_name(tmp_path):
    name = 'eph-task-rex'
    eph.write(tmp_path, dict(name=name, state=eph.LAUNCHING, item='it-1'))
    ticket = eph.ticket_for(eph.Request(job='task', item='it-1'), harness='claude',
                            priority=1, requester='boss', now=1)
    eph.teardown(tmp_path, name, kill_session=lambda _: None,
                 session_exists=lambda _: False, requeue=ticket)
    assert not (eph.ledger_dir(tmp_path) / 'held-names').exists()
    assert eph.new_name('task', root=tmp_path, names=('rex',)) == name


@pytest.mark.parametrize("same_repo", [True, False])
def test_parallel_task_branches_leave_shared_config_alone(store, tmp_path, monkeypatch, same_repo):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    monkeypatch.setenv("HOME", str(tmp_path))
    first = cli._resolve_repo('o/n')
    base, _ = heads(first)
    second = first
    if not same_repo:
        second = tmp_path / 'other'
        git(first, 'clone', '--shared', str(first), str(second))
        git(second, 'update-ref', 'refs/remotes/origin/main', base)
    for repo in {first, second}:
        git(repo, 'config', 'branch.autoSetupMerge', 'always')
        # Model another writer holding the lock for the entire launch.
        (repo / '.git/config.lock').write_text('busy')

    ready = Barrier(2)
    run = subprocess.run

    def rendezvous(args, *rest, **kwargs):
        if not same_repo and args[3:5] == ['worktree', 'add']:
            ready.wait(timeout=10)
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, 'run', rendezvous)

    def prepare(repo, name):
        if same_repo:
            ready.wait(timeout=10)
        rec = dict(name=name, job='task', repo='o/n')
        return eph.prepare_source_worktree(repo, rec, ensure=workspace.ensure_worktree)

    with ThreadPoolExecutor(max_workers=2) as pool:
        trees = list(pool.map(prepare, [first, second], ['eph-task-one', 'eph-task-two']))
    for tree, repo in zip(trees, [first, second]):
        assert git(tree, 'rev-parse', 'HEAD') == base
        assert git(tree, 'for-each-ref', '--format=%(upstream)', 'refs/heads/wt/') == ''
        assert (repo / '.git/config.lock').read_text() == 'busy'


@pytest.mark.parametrize('linked', [False, True])
def test_adds_exclude_other_writers_in_common_directory(store, tmp_path, monkeypatch, linked):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    monkeypatch.setenv('HOME', str(tmp_path))
    repo = cli._resolve_repo('o/n')
    second = repo
    if linked:
        second = tmp_path / 'linked'
        git(repo, 'worktree', 'add', '--detach', str(second))

    ready = Barrier(2)
    contended = Event()
    flock = fcntl.flock
    run = subprocess.run

    def observe(fd, operation):
        if operation == fcntl.LOCK_EX:
            ready.wait(timeout=10)
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                contended.set()
        return flock(fd, operation)

    def check_add(args, *rest, **kwargs):
        if args[3:5] == ['worktree', 'add']:
            # Keep the winner inside add until the other caller actually
            # encounters its lock, regardless of scheduler order.
            assert contended.wait(timeout=10)
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(fcntl, 'flock', observe)
    monkeypatch.setattr(subprocess, 'run', check_add)

    def add(source, name):
        workspace.git_worktree_add(source, tmp_path / name, name, 'HEAD')

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(add, [repo, second], ['one', 'two']))
    for name in ['one', 'two']:
        assert git(tmp_path / name, 'branch', '--show-current') == f'wt/{name}'


def test_failed_add_releases_common_directory(store, tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    repo = cli._resolve_repo('o/n')
    git(repo, 'branch', 'wt/existing')
    git(repo, 'config', 'branch.wt/existing.remote', 'origin')
    dest = tmp_path / 'occupied'
    dest.mkdir()
    (dest / 'keep').touch()
    with pytest.raises(workspace.WorkspaceError, match='git worktree add for existing'):
        workspace.git_worktree_add(repo, dest, 'existing', 'HEAD')

    # Fail immediately on a leaked lock instead of hanging the next add.
    fd = os.open(repo / '.git', os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    workspace.git_worktree_add(repo, tmp_path / 'fresh', 'existing', 'HEAD')
    assert git(repo, 'config', 'branch.wt/existing.remote') == 'origin'
