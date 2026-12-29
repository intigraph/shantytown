import json
import subprocess
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral, job_exit, tmux
from test_ephemeral import _rec


def test_tail_never_retains_credentials_or_arbitrary_output_and_stays_bounded():
    secret = 'private-credential-9e213d'
    screen = '\n'.join([
        f'Authorization: Bearer {secret}', f'PASSWORD={secret}',
        f'https://user:{secret}@example.test',
        '\x1b[31mPermission denied\x1b[0m ' + secret,
    ] * 10000)
    lines = job_exit.safe_tail(screen)
    assert len(lines) == 32 and secret not in json.dumps(lines)
    assert 'permission denied' in lines
    assert len(json.dumps(lines).encode()) < 4096
    assert all(line in ('[content omitted]', 'permission denied') for line in lines)


def test_collect_native_exit_and_last_lines_without_inventing_a_signal():
    class Panes:
        def exit_observation(self, session):
            return dict(exit_code=137, signal=None, exited_at=12, exit_state='OBSERVED')
        def capture(self, session, **kw):
            assert kw == dict(history=32, timeout=2, check=True)
            return 'Authorization: Bearer private\nOut of memory\n'
    result = job_exit.collect(Panes(), 'st-eph-task-abcdef', {'spawned_at': 1}, 13)
    assert result['state'] == 'OBSERVED' and result['exit_code'] == 137
    assert result['signal'] is None and result['exited_at'] == 12
    assert result['last_lines'] == ['[content omitted]', 'out of memory']
    assert 'private' not in json.dumps(result)


def test_vanished_pane_leaves_unknown_without_exception_text():
    class Gone:
        def exit_observation(self, session):
            raise RuntimeError('credential-do-not-retain')
        def capture(self, session, **kw):
            raise RuntimeError('credential-do-not-retain')
    result = job_exit.collect(Gone(), 'gone', {}, 13)
    assert result['state'] == 'UNKNOWN'
    assert result['exit_code'] is None and result['signal'] is None
    assert result['last_lines'] == [] and 'credential' not in json.dumps(result)


@pytest.mark.parametrize('output,expected', [
    ('1|7||12', (7, None, 12)), ('1||9|12', (None, 9, 12)),
    ('1|137||12', (137, None, 12)), ('1|invalid|secret|invalid', (None, None, None)),
])
def test_tmux_exit_facts_are_native_numeric_fields(monkeypatch, output, expected):
    def run(argv, **kw):
        assert kw['timeout'] == 2
        return subprocess.CompletedProcess(argv, 0, output, '')
    monkeypatch.setattr(tmux.subprocess, 'run', run)
    result = tmux.Tmux().exit_observation('job')
    assert (result['exit_code'], result['signal'], result['exited_at']) == expected
    assert 'secret' not in json.dumps(result)


def test_dead_retained_pane_is_reaped_but_remains_visible_to_teardown(monkeypatch):
    panes = tmux.Tmux()
    monkeypatch.setattr(panes, 'exists', lambda name: True)
    def answer(output, code=0):
        monkeypatch.setattr(tmux.subprocess, 'run', lambda argv, **kw:
                            subprocess.CompletedProcess(argv, code, output, ''))
    answer('%1\tjob\t1\n')
    assert panes.exists('job') and not panes.job_alive('job')
    answer('%1\tjob\t0\n')
    assert panes.job_alive('job')
    answer('')
    assert not panes.job_alive('job')
    answer('', 1)
    assert panes.job_alive('job')
    answer('%1\tjob\tunknown\n')
    assert panes.job_alive('job')
    def unavailable(*a, **kw):
        raise subprocess.TimeoutExpired('tmux', 2)
    monkeypatch.setattr(tmux.subprocess, 'run', unavailable)
    assert panes.job_alive('job')


@pytest.mark.parametrize('name', ['st-eph-task-abcdef', 'st-eph-task-raptor', 'st-eph-task-raptor-2'])
def test_retained_dead_job_teardown_never_signals_a_reused_pid(monkeypatch, name):
    panes = tmux.Tmux()
    calls = []
    monkeypatch.setattr(panes, 'exists', lambda name: True)
    monkeypatch.setattr(panes, 'exit_observation', lambda name: {'exit_code': 7})
    monkeypatch.setattr(panes, '_pane_pid', lambda name: pytest.fail('dead PID may be reused'))
    monkeypatch.setattr(panes, '_kill_tree', lambda pid: pytest.fail('must not signal dead PID'))
    monkeypatch.setattr(tmux.subprocess, 'run', lambda argv, **kw: calls.append(argv))
    panes.kill_session(name)
    assert len(calls) == 1 and 'kill-session' in calls[0]


@pytest.mark.parametrize('name,retain', [('st-eph-task-abcdef', True), ('st-eph-task-raptor', True),
                                        ('st-eph-task-raptor-2', True), ('st-eph-review-abcdef', True),
                                        ('st-worker', False), ('crew-worker', False)])
def test_only_new_ephemeral_sessions_retain_native_death(tmp_path, monkeypatch, name, retain):
    from shantytown import panemem, tmux_scope
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return tmux.subprocess.CompletedProcess(argv, 1, stdout="")

    monkeypatch.setattr(tmux.subprocess, 'run', run)
    monkeypatch.setattr(tmux_scope, 'launch_argv', lambda argv: argv)
    monkeypatch.setattr(panemem, 'launch_env', lambda: {})
    panes = tmux.Tmux()
    monkeypatch.setattr(panes, 'exists', lambda name: False)
    monkeypatch.setattr(panes, '_bound_memory', lambda name: None)
    panes.new_session(name, str(tmp_path))
    launch = next(argv for argv in calls if 'new-session' in argv)
    assert launch[launch.index('-c') + 1] == str(tmp_path.resolve())
    assert any('default-size' in argv for argv in calls) is retain
    if retain:
        assert launch[launch.index('-x'):launch.index('-x') + 4] == ['-x', '160', '-y', '100']
    else:
        assert '-x' not in launch and '-y' not in launch
    assert any('remain-on-exit' in argv for argv in calls) is retain


def test_failure_diagnostic_is_saved_before_teardown_and_not_replaced(tmp_path, monkeypatch):
    rec = _rec(tmp_path)
    name = rec['name']
    class Panes:
        def exit_observation(self, session):
            return dict(exit_code=None, signal=9, exited_at=12, exit_state='OBSERVED')
        def capture(self, session, **kw):
            return 'read-only file system secret-value'
        def kill_session(self, session):
            stored = ephemeral.read(tmp_path, name)
            assert stored['exit_diagnostics']['signal'] == 9
    panes = Panes()
    monkeypatch.setattr(cli, '_panes', lambda a: panes)
    monkeypatch.setattr(cli, '_spawn_result_route', lambda *a: (None, None, None))
    monkeypatch.setattr(cli, '_spawn_item_comment', lambda a, **_: lambda *a: None)
    monkeypatch.setattr(ephemeral, 'run_end', lambda *a: None)
    monkeypatch.setattr(ephemeral, 'notify', lambda *a, **kw: [])
    def teardown(root, ended, kill_session, session_exists):
        kill_session('st-' + ended)
    monkeypatch.setattr(ephemeral, 'teardown', teardown)
    args = SimpleNamespace(root=tmp_path)
    cli._spawn_end(args, name, 'failed', 'ended by st (died)', 'died', detached=False, drain=False)
    first = ephemeral.read(tmp_path, name)['exit_diagnostics']
    assert len(json.dumps(first).encode()) < 8192
    assert 'secret-value' not in json.dumps(first)
    assert 'signal=9' in ephemeral.report_text(ephemeral.read(tmp_path, name))
    cli._spawn_end(args, name, 'failed', 'again', 'died', detached=False, drain=False)
    assert ephemeral.read(tmp_path, name)['exit_diagnostics'] == first
