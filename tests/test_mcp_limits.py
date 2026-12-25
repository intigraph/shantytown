import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from shantytown import gaming_scopes, launch_health, mcp_limits, panemem


def test_projection_is_explicit_and_preserves_http_and_credentials(tmp_path):
    data = {'mcpServers': {'playwright': {'command': 'server', 'args': ['--headless'],
                          'env': {'TOKEN': 'fixture'}}, 'remote': {'url': 'https://example.test'}, 'lookup': {'command':'lookup'}}}
    assert mcp_limits.project(data, tmp_path, 'one') == data
    (tmp_path/'provision').mkdir()
    (tmp_path/'provision/mcp-limits.json').write_text(json.dumps({'enabled': True, 'agents': ['one']}))
    assert mcp_limits.project(data, tmp_path, 'two') == data
    got = mcp_limits.project(data, tmp_path, 'one')
    assert got['mcpServers']['remote'] == data['mcpServers']['remote']
    server = got['mcpServers']['playwright']
    assert server['env'] == {'TOKEN': 'fixture'}
    assert server['args'][server['args'].index('--idle-seconds')+1] == '300'
    other=got['mcpServers']['lookup']['args']
    assert other[other.index('--idle-seconds')+1] == '0'
    assert server['args'][-3:] == ['--', 'server', '--headless']
    assert data['mcpServers']['playwright']['command'] == 'server'
    (tmp_path/'provision/mcp-limits.json').write_text(json.dumps({'enabled': True, 'agents': ['*']}))
    assert mcp_limits.enabled(tmp_path, 'future-card')
    assert mcp_limits.project(data, tmp_path, 'future-card')['mcpServers']['playwright']['command'] != 'server'


def test_missing_controllers_refuses_before_child_creation(tmp_path):
    (tmp_path/'cgroup.subtree_control').write_text('memory')
    with pytest.raises(ValueError, match='unbounded'):
        mcp_limits.child_group(tmp_path)
    assert len(list(tmp_path.iterdir())) == 1


def test_descendant_lookup_keeps_parent_scope(monkeypatch):
    monkeypatch.setattr(Path, 'read_text', lambda self: '0::/user.slice/tmux-spawn-fixture.scope/st-mcp-child\n')
    assert panemem.scope_of_pid(1) == 'tmux-spawn-fixture.scope'
    assert panemem._cgroup_path_of_pid(1) == '/user.slice/tmux-spawn-fixture.scope'


def test_recursive_ownership_rejects_foreign_child(monkeypatch, tmp_path):
    base = tmp_path/'scope'
    (base/'child').mkdir(parents=True)
    (base/'cgroup.procs').write_text('')
    (base/'child/cgroup.procs').write_text('777\n')
    original = panemem.Path
    monkeypatch.setattr(panemem, 'Path', lambda path: base if str(path) == '/sys/fs/cgroup/scope' else original(path))
    monkeypatch.setattr(panemem, '_is_descendant', lambda pid, ancestor: pid == ancestor)
    assert panemem.scope_pids('/scope') == [777]
    assert not panemem.scope_is_exclusive_to(123, '/scope')[0]


def test_prepare_rejects_shared_scope_before_property_write(monkeypatch, tmp_path):
    monkeypatch.setattr(panemem, 'scope_of_pid', lambda pid: 'tmux-spawn-fixture.scope')
    monkeypatch.setattr(panemem, '_cgroup_path_of_pid', lambda pid: '/fixture')
    monkeypatch.setattr(gaming_scopes, 'owned_scope', lambda *args: (False, 'foreign child'))
    run = Mock()
    with pytest.raises(ValueError, match='foreign child'):
        mcp_limits.prepare(tmp_path, 'one', 123, run=run)
    run.assert_not_called()


def test_launch_waits_for_exclusive_scope_before_delegation(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_limits, 'enabled', lambda *args: True)
    monkeypatch.setattr(panemem, 'resolve_pane_scope', lambda pid, **kw: (None, 'launcher scope'))
    prepare = Mock()
    monkeypatch.setattr(mcp_limits, 'prepare', prepare)
    with pytest.raises(ValueError, match='launcher scope'):
        mcp_limits.prepare_launch(tmp_path, 'one', Mock(pane_pid=lambda _: '123'), 'session')
    prepare.assert_not_called()


GROUP = '/user.slice/tmux-spawn-own.scope'


def _drop_ins(tmp_path, monkeypatch, *scopes):
    units = tmp_path/'run/systemd/user'
    units.mkdir(parents=True)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path/'run'))
    for scope in scopes:
        (units/f'{scope}.scope.d').mkdir()
        (units/f'{scope}.scope.d'/mcp_limits.DROP_IN).write_text('[Scope]\n')
    return units


def _names(units):
    return sorted(d.name for d in units.iterdir())


def _listing(*scopes):
    return lambda *a, **kw: Mock(stdout=''.join(
        f'{s}.scope loaded active running tmux child pane\n' for s in scopes))


def test_drop_ins_of_dead_pane_scopes_are_removed_and_live_ones_kept(monkeypatch, tmp_path):
    units = _drop_ins(tmp_path, monkeypatch, 'tmux-spawn-dead', 'tmux-spawn-live', 'other-dead')
    (units/'tmux-spawn-edited.scope.d').mkdir()
    (units/'tmux-spawn-edited.scope.d/90-operator.conf').write_text('[Scope]\n')
    assert mcp_limits.prune_dead_drop_ins(
        GROUP, run=_listing('tmux-spawn-own', 'tmux-spawn-live')) == 1
    assert _names(units) == ['other-dead.scope.d', 'tmux-spawn-edited.scope.d',
                             'tmux-spawn-live.scope.d']


def test_a_scope_whose_cgroup_exists_keeps_its_drop_in(monkeypatch, tmp_path):
    units = _drop_ins(tmp_path, monkeypatch, 'tmux-spawn-unlisted')
    real = mcp_limits.Path
    monkeypatch.setattr(mcp_limits, 'Path', lambda p: (
        tmp_path/'cg/own.scope' if str(p).startswith('/sys/fs/cgroup') else real(p)))
    (tmp_path/'cg/tmux-spawn-unlisted.scope').mkdir(parents=True)
    assert mcp_limits.prune_dead_drop_ins('/own.scope', run=_listing('own')) == 0
    assert _names(units) == ['tmux-spawn-unlisted.scope.d']


@pytest.mark.parametrize('listed', [[], ['tmux-spawn-somebody-else']])
def test_a_live_list_without_this_pane_removes_nothing(monkeypatch, tmp_path, listed):
    units = _drop_ins(tmp_path, monkeypatch, 'tmux-spawn-dead')
    with pytest.raises(RuntimeError, match='does not name this pane'):
        mcp_limits.prune_dead_drop_ins(GROUP, run=_listing(*listed))
    assert _names(units) == ['tmux-spawn-dead.scope.d']


def test_a_scope_started_during_the_listing_keeps_its_drop_in(monkeypatch, tmp_path):
    units = _drop_ins(tmp_path, monkeypatch, 'tmux-spawn-dead')

    def run(*a, **kw):
        (units/'tmux-spawn-new.scope.d').mkdir()       # after the names were read
        return _listing('tmux-spawn-own')()
    assert mcp_limits.prune_dead_drop_ins(GROUP, run=run) == 1
    assert _names(units) == ['tmux-spawn-new.scope.d']


@pytest.mark.parametrize('prune_fails', [False, True])
def test_delegation_prunes_first_and_survives_a_failed_prune(monkeypatch, tmp_path, prune_fails):
    monkeypatch.setattr(panemem, 'scope_of_pid', lambda pid: 'tmux-spawn-own.scope')
    monkeypatch.setattr(panemem, '_cgroup_path_of_pid', lambda pid: GROUP)
    monkeypatch.setattr(gaming_scopes, 'owned_scope', lambda *args: (True, 'ok'))
    order = []

    def prune(group, *, run):
        order.append('prune')
        if prune_fails:
            raise subprocess.TimeoutExpired('systemctl', 10)

    def run(command, **kw):
        if 'edit' in command:
            order.append('edit')
        return Mock(stdout='')              # delegation never arrives
    monkeypatch.setattr(mcp_limits, 'prune_dead_drop_ins', prune)
    with pytest.raises(RuntimeError, match='delegation read-back differs'):
        mcp_limits.prepare(tmp_path, 'one', 123, run=run)
    assert order == ['prune', 'edit']


@pytest.mark.parametrize('ready_after,settles', [(6.1, True), (14, True), (16, False)])
def test_a_late_scope_is_waited_for_up_to_the_launch_limit(monkeypatch, tmp_path, ready_after, settles):
    """6.1 s is the latest scope measured; the former 5 s limit replaced that pane."""
    clock = [0.0]
    monkeypatch.setattr(panemem.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(panemem.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + .25))
    monkeypatch.setattr(panemem, 'own_scope', lambda: 'launcher.scope')
    monkeypatch.setattr(panemem, 'scope_of_pid', lambda pid: (
        'tmux-spawn-own.scope' if clock[0] >= ready_after else 'launcher.scope'))
    monkeypatch.setattr(panemem, '_cgroup_path_of_pid', lambda pid: GROUP)
    monkeypatch.setattr(panemem, '_under_user_manager', lambda path: True)
    monkeypatch.setattr(panemem, 'scope_is_exclusive_to', lambda pid, path: (True, 'ok'))
    monkeypatch.setattr(mcp_limits, 'enabled', lambda *args: True)
    prepare = Mock()
    monkeypatch.setattr(mcp_limits, 'prepare', prepare)
    panes = Mock(pane_pid=lambda _: '123')
    if settles:
        mcp_limits.prepare_launch(tmp_path, 'one', panes, 'session')
        prepare.assert_called_once()
    else:
        with pytest.raises(mcp_limits.PaneScopeUnsettled):
            mcp_limits.prepare_launch(tmp_path, 'one', panes, 'session')
        prepare.assert_not_called()
    outcome = 'late' if settles else 'timeout'
    assert f'st_launch_scope_wait_total{{outcome="{outcome}"}} 1\n' in launch_health.metrics(tmp_path)
