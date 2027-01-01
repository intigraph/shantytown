import json
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from shantytown import agy_hooks, agy_stop


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{'command': 'fixture'}]}]}}))
    return path


def native(**changes):
    return dict({'conversationId': 'session', 'fullyIdle': True,
                 'terminationReason': 'NO_TOOL_CALL'}, **changes)


def block(*args):
    return 2, '', 'more'


def stop(settings, runner=block, **changes):
    return agy_hooks.dispatch('Stop', native(**changes), settings, runner=runner)


def test_process_restart_replay_and_new_user_turn(settings, tmp_path):
    log = tmp_path / 'flags'
    script = f"""import json, sys
with open({str(log)!r}, 'a') as f:
    print(json.load(sys.stdin)['stop_hook_active'], file=f)
print(json.dumps(dict(decision='block', reason='more')))
"""
    command = shlex.join([sys.executable, '-c', script])
    settings.write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{'command': command}]}]}}))

    def invoke(event, payload):
        result = subprocess.run([sys.executable, '-m', 'shantytown.agy_hooks',
                                 '--settings', str(settings), '--event', event],
                                input=json.dumps(payload), text=True, check=True, capture_output=True)
        return json.loads(result.stdout)

    prompt = dict(conversationId='session', invocationNum=0, lastUserInput='same text')
    invoke('PreInvocation', prompt)
    first = invoke('Stop', native())
    assert first == {'decision': 'continue', 'reason': 'more'}
    invoke('SessionStart', {'conversationId': 'session'})
    invoke('PreInvocation', dict(prompt, invocationNum=1))
    assert invoke('Stop', native()) == {}
    assert invoke('Stop', native()) == {}
    directory = tmp_path / '.agy-stop'
    marker, = directory.iterdir()
    assert marker.stat().st_mode & 0o777 == 0o600
    assert marker.read_bytes() == b''
    invoke('PreInvocation', prompt)
    assert list(directory.iterdir()) == [marker]
    assert len(marker.read_bytes()) == 32
    assert invoke('Stop', native()) == first
    assert log.read_text().splitlines() == ['False', 'True', 'True', 'False']


@pytest.mark.parametrize('rotation_error', [None, 'write', 'lock'])
def test_delayed_stop_cannot_claim_the_next_prompt(settings, monkeypatch, rotation_error):
    entered, release = Event(), Event()
    flags = []

    def observe(command, payload, timeout, env):
        flags.append(payload['stop_hook_active'])
        return block()

    def delayed(*args):
        result = observe(*args)
        entered.set()
        assert release.wait(timeout=5)
        return result

    prompt = dict(conversationId='session', invocationNum=0, lastUserInput='same text')
    agy_hooks.dispatch('PreInvocation', prompt, settings)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(stop, settings, delayed)
        try:
            assert entered.wait(timeout=5)
            if rotation_error:
                events = []

                original_lock = agy_stop._locked
                attempts = []

                def fail_first_lock(path):
                    attempts.append(path)
                    if len(attempts) == 1:
                        raise OSError('temporary lock failure')
                    return original_lock(path)

                def fail_write(*args):
                    raise OSError('temporary write failure')

                def record(command, payload, *args):
                    events.append(payload['hook_event_name'])
                    return 0, '', ''

                group = [{'hooks': [{'command': 'fixture'}]}]
                settings.write_text(json.dumps({'hooks': {'Stop': group, 'UserPromptSubmit': group}}))
                with monkeypatch.context() as patch:
                    if rotation_error == 'lock':
                        patch.setattr(agy_stop, '_locked', fail_first_lock)
                    else:
                        patch.setattr(agy_stop, 'private_write', fail_write)
                    agy_hooks.dispatch('PreInvocation', prompt, settings, runner=record)
                assert events == ['UserPromptSubmit']
            else:
                assert stop(settings, observe)['decision'] == 'continue'
                agy_hooks.dispatch('PreInvocation', prompt, settings)
        finally:
            release.set()
        assert pending.result() == {}
    assert stop(settings, observe)['decision'] == 'continue'
    assert stop(settings, observe) == {}
    assert flags == ([False, False, True] if rotation_error else [False, False, False, True])


def test_racing_stops_and_independent_sessions(settings):
    barrier = Barrier(4)

    def race(*args):
        barrier.wait(timeout=5)
        return block()

    def invoke(session):
        return stop(settings, race, conversationId=session)

    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(invoke, ['one', 'two', 'one', 'two']))
    for pair in (answers[::2], answers[1::2]):
        assert pair.count({}) == 1
        assert pair.count({'decision': 'continue', 'reason': 'more'}) == 1
    agy_hooks.dispatch('PreInvocation', dict(conversationId='one', invocationNum=0,
                                            lastUserInput='next'), settings)
    assert stop(settings, conversationId='one')['decision'] == 'continue'
    assert stop(settings, conversationId='two') == {}


@pytest.mark.parametrize('bad', [
    None, [], {}, native(conversationId=None), native(conversationId='../bad'),
    native(conversationId=1), native(conversationId=' '), native(fullyIdle=1),
    native(terminationReason=[]), native(workspacePaths='bad'), native(toolCall='bad'),
    native(lastUserInput=1), native(workspacePaths=[' ']),
])
def test_invalid_stop_never_runs_hooks_or_claims(settings, bad):
    def unexpected(*args):
        pytest.fail('invalid Stop reached hook')

    assert agy_hooks.dispatch('Stop', bad, settings, runner=unexpected) == {}
    assert not (settings.parent / '.agy-stop').exists()
    assert stop(settings)['decision'] == 'continue'


@pytest.mark.parametrize('changes', [
    {'invocationNum': False}, {'invocationNum': 0.0}, {'invocationNum': 1},
    {'lastUserInput': ''}, {'lastUserInput': ' '}, {'lastUserInput': ['bad']},
    {'workspacePaths': [' ']},
])
def test_unproven_turn_does_not_rearm(settings, changes):
    assert stop(settings)['decision'] == 'continue'
    prompt = dict(conversationId='session', invocationNum=0, lastUserInput='next')
    agy_hooks.dispatch('PreInvocation', {**prompt, **changes}, settings)
    assert stop(settings) == {}


def test_only_emitted_continuation_arms_guard(settings):
    assert stop(settings, fullyIdle=False) == {}
    assert stop(settings, terminationReason='USER_CANCELED') == {}
    assert stop(settings, lambda *a: (0, '', '')) == {}
    assert stop(settings)['decision'] == 'continue'


def test_unavailable_state_cannot_force_continuation(settings, tmp_path, capsys):
    (tmp_path / '.agy-stop').symlink_to(tmp_path)
    group = [{'hooks': [{'command': 'fixture'}]}]
    settings.write_text(json.dumps({'hooks': {'Stop': group, 'UserPromptSubmit': group}}))
    events = []

    def observe(command, payload, timeout, env):
        events.append(payload['hook_event_name'])
        return block()

    prompt = dict(conversationId='session', invocationNum=0, lastUserInput='next')
    agy_hooks.dispatch('PreInvocation', prompt, settings, runner=observe)
    assert stop(settings, observe) == {}
    assert events == ['UserPromptSubmit', 'Stop']
    assert 'Stop turn boundary unrecorded' in capsys.readouterr().err


def test_retire_only_finished_conversations(settings):
    directory = settings.parent / '.agy-stop'
    for session in ('unblocked', 'finished', 'restartable', 'active'):
        prompt = dict(conversationId=session, invocationNum=0, lastUserInput='hello')
        agy_hooks.dispatch('PreInvocation', prompt, settings)
    assert stop(settings, lambda *args: (0, '', ''), conversationId='unblocked') == {}
    for session in ('finished', 'restartable'):
        assert stop(settings, conversationId=session)['decision'] == 'continue'
    assert len(list(directory.iterdir())) == 4
    for session in ('finished', 'unblocked', 'finished'):
        subprocess.run([sys.executable, '-m', 'shantytown.agy_stop', '--settings', str(settings),
                        '--retire', session], check=True)
    assert len(list(directory.iterdir())) == 2
    agy_hooks.dispatch('SessionStart', dict(conversationId='restartable'), settings)
    assert stop(settings, conversationId='restartable') == {}
    assert stop(settings, conversationId='active')['decision'] == 'continue'


def test_retirement_invalidates_stop_before_first_prompt(settings):
    snapshot, continuing = agy_stop.state(settings, native())
    with pytest.raises(ValueError):
        agy_stop.retire(settings, '../session')
    agy_stop.retire(settings, 'session')
    assert agy_stop.response(snapshot, continuing, native(), ['more'], []) == {}
    assert list((settings.parent / '.agy-stop').iterdir()) == []
