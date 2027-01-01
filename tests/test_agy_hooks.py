"""Exercise the native stdout and exit status together, without starting AGY."""
import asyncio
import io
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from shantytown import agy_hooks


READ = {'toolCall': {'name': 'read_file', 'args': {'Path': '/a file'}}}


def invoke(tmp_path, raw, command='exit 0', *, options=('--event', 'PreToolUse'), timeout=2):
    settings = tmp_path / 'settings.json'
    group = {'matcher': '^Read$', 'hooks': [{'command': command, 'timeout': timeout}]}
    settings.write_text(json.dumps({'hooks': {'PreToolUse': [group]}}))
    result = subprocess.run(
        [sys.executable, '-m', 'shantytown.agy_hooks', '--settings', str(settings), *options],
        input=raw, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def assert_denied(answer):
    assert answer['decision'] == 'deny'
    assert isinstance(answer['reason'], str) and answer['reason']


def test_native_read_reaches_read_matcher(tmp_path):
    payload = agy_hooks.translated('PreToolUse', READ)
    assert payload['tool_name'] == 'Read'
    assert payload['tool_input'] == {'file_path': '/a file'}
    assert invoke(tmp_path, json.dumps(READ)) == {'decision': 'allow'}
    assert invoke(tmp_path, json.dumps(READ), 'echo refused >&2; exit 2') == {
        'decision': 'deny', 'reason': 'refused\n'}


@pytest.mark.parametrize('options', [
    (), ('--help',), ('--event',), ('--event', 'Unknown'),
    ('--event=PreToolUse', '--extra'), ('--event=PreToolUse', '--event=Stop'),
])
def test_invalid_cli_cannot_skip_denial(tmp_path, options):
    assert_denied(invoke(tmp_path, json.dumps(READ), options=options))


@pytest.mark.parametrize('raw', [
    '{', '[]', 'null', '{}', '{"toolCall":[]}', '{"toolCall":{"name":"unknown","args":{}}}',
    '{"toolCall":{"name":"run_command","args":[]}}',
    '{"toolCall":{"name":"read_file","args":{"Path":"x","Path":"y"}}}',
    json.dumps(dict(READ, workspacePaths='wrong')),
    json.dumps(READ).ljust(1024 * 1024) + 'x',
], ids=['syntax', 'array', 'null', 'missing', 'call', 'unknown', 'args', 'duplicate', 'paths', 'size'])
def test_bad_event(tmp_path, raw):
    assert_denied(invoke(tmp_path, raw))


@pytest.mark.parametrize('args', [
    {}, {'path': 'a'}, {'Path': None}, {'Path': 1}, {'Path': []}, {'Path': ' '},
    {'Path': 'a\x00b'}, {'Path': 'a', 'file_path': 'b'}, {'Path': 'a', 'TargetFile': 'b'},
])
def test_read_requires_one_path(tmp_path, args):
    assert_denied(invoke(tmp_path, json.dumps({'toolCall': {'name': 'read_file', 'args': args}})))


@pytest.mark.parametrize('response', [
    'invalid', '[]', '{"hookSpecificOutput":false}', '{"decision":"deny"}',
    '{"decision":"block"}', '{"decision":"deny","decision":"allow"}', '{"decision":null}',
    '{"hookSpecificOutput":{"permissionDecision":"deny"}}', '{"continue":false}',
])
def test_invalid_or_refused_output(tmp_path, response):
    assert_denied(invoke(tmp_path, json.dumps(READ), f"echo '{response}'"))


def test_timeout(tmp_path):
    assert_denied(invoke(tmp_path, json.dumps(READ), 'sleep 5', timeout=0.05))


@pytest.mark.parametrize('failure', [
    RuntimeError(), InterruptedError(), KeyboardInterrupt(), asyncio.CancelledError(),
    subprocess.TimeoutExpired('fixture', 1), None, {'decision': 'invalid'},
])
def test_adapter_failure(monkeypatch, capsys, failure):
    def dispatch(*args, **kwargs):
        if isinstance(failure, BaseException):
            raise failure
        return failure

    monkeypatch.setattr(agy_hooks, 'dispatch', dispatch)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(READ)))
    monkeypatch.setattr('signal.signal', lambda *args: None)
    assert agy_hooks.main(['--event', 'PreToolUse', '--settings', 'fixture']) == 0
    assert_denied(json.loads(capsys.readouterr().out))


def test_pre_tool_hooks_share_deadline(tmp_path, monkeypatch, capsys):
    settings = tmp_path / 'settings.json'
    groups = [{'matcher': '^Read$', 'hooks': [{'command': cmd, 'timeout': 45}]}
              for cmd in ('first', 'second')]
    settings.write_text(json.dumps({'hooks': {'PreToolUse': groups}}))
    elapsed = 0
    timeouts = []

    class SlowHook:
        pid = 123
        returncode = None

        def communicate(self, input=None, timeout=None):
            nonlocal elapsed
            timeouts.append(timeout)
            elapsed += min(timeout, 35)
            if timeout < 35:
                raise subprocess.TimeoutExpired('hook', timeout)
            self.returncode = 0
            return b'', b''

        stdin = stdout = stderr = io.StringIO()

        def wait(self, timeout):
            nonlocal elapsed
            elapsed += timeout
            self.returncode = -9

    monkeypatch.setattr(agy_hooks, 'time', SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: SlowHook())
    monkeypatch.setattr(agy_hooks.os, 'killpg', lambda *args: None)
    monkeypatch.setattr('signal.signal', lambda *args: None)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(READ)))
    assert agy_hooks.main(['--event', 'PreToolUse', '--settings', str(settings)]) == 0
    assert timeouts == [45, 10]
    assert elapsed == 55
    assert_denied(json.loads(capsys.readouterr().out))


@pytest.mark.parametrize('count', [1, 2])
def test_expired_budget_neither_allows_nor_starts_another_hook(tmp_path, monkeypatch, count):
    settings = tmp_path / 'settings.json'
    group = {'hooks': [{'command': 'check', 'timeout': 2}] * count}
    settings.write_text(json.dumps({'hooks': {'PreToolUse': [group]}}))
    elapsed = 0
    calls = []

    def runner(command, payload, timeout, env):
        nonlocal elapsed
        calls.append(timeout)
        elapsed += 45
        return 0, '', ''

    monkeypatch.setattr(agy_hooks, 'time', SimpleNamespace(monotonic=lambda: elapsed))
    with pytest.raises(ValueError, match='deadline exhausted'):
        agy_hooks.dispatch('PreToolUse', READ, settings, runner=runner)
    assert calls == [2]
