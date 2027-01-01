"""Real connected socket/signature/store/spawn; synthetic enrollment/launcher."""
from dataclasses import replace
from contextlib import contextmanager
import json
import os
import select
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from shantytown import recruit_channel as channel, recruit_transport as transport
from shantytown import cli, recruit_handoff as handoff, recruit_receiver, recruit_store as rs
from shantytown import recruit_request as rr
from shantytown.actor_identity import IdentityError
from test_recruit_channel import delay_reply  # noqa: F401
from test_recruit_launch import native, ctx, private_store  # noqa: F401

LINUX_ONLY = pytest.mark.linux_only('the recruit controller state store (directory FDs) and SO_PEERCRED')


# Only a hang guard for event-driven waits; never an I/O budget under test.
HANG_GUARD = 30


@contextmanager
def event_driven_budget():
    """Hold the recruit I/O budgets still so only socket readiness decides.

    The budgets also cover the in-process spawn, which took 0.3-0.5s here and
    overran a 1s budget under host load, so success-path tests failed with
    expiry or DeliveryUnknown. Reply expiry is tested separately.
    """
    def wait(read, write, error, _budget):
        return select.select(read, write, error, HANG_GUARD)
    with pytest.MonkeyPatch.context() as patch:
        for module in (transport, channel, recruit_receiver):
            patch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: 0.0))
            patch.setattr(module, 'select', SimpleNamespace(select=wait))
        yield


def exchange(native, monkeypatch, *, envelope=None, timeout=1, use_channel_budget=False):
    if not use_channel_budget:
        with event_driven_budget():
            return exchange(native, monkeypatch, envelope=envelope,
                            timeout=timeout, use_channel_budget=True)
    monkeypatch.setattr(channel, '_peer_uid', lambda _: native.pin.uid)
    sender, receiver = socket.socketpair()
    observed = []

    def send():
        with sender:
            try:
                observed.append(transport.exchange(sender,
                    native.signed() if envelope is None else envelope, peer_uid=os.getuid()))
            except Exception as error:
                observed.append(error)

    worker = threading.Thread(target=send)
    worker.start()
    try:
        with receiver:
            result = channel.launch_connected(receiver, args=native.args,
                                              timeout=timeout, **native.kwargs)
        return result, observed
    finally:
        worker.join(HANG_GUARD)
        assert not worker.is_alive()


@LINUX_ONLY
def test_signed_connected_request_enters_existing_spawn_once(native, monkeypatch):
    result, observed = exchange(native, monkeypatch)
    assert observed == [result]
    assert result['state'] == 'launched' and result['live'] is True
    assert len(native.launched) == 1
    with rs.Store(native.pin) as store:
        assert store.db.execute('SELECT state FROM operations').fetchall() == [('launched',)]
    with pytest.raises(IdentityError, match='replay'):
        exchange(native, monkeypatch)
    assert len(native.launched) == 1


@LINUX_ONLY
def test_success_path_does_not_depend_on_scheduler_delay(native, monkeypatch):
    original = cli._launch

    def stalled(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(0.08)
        return result

    monkeypatch.setattr(cli, '_launch', stalled)
    result, observed = exchange(native, monkeypatch, timeout=0.04)
    assert observed == [result] and result['state'] == 'launched'
    assert len(native.launched) == 1


def test_launch_gate_precedes_channel_or_store_access(native, monkeypatch):
    native.kwargs['policy'] = replace(native.kwargs['policy'], recruitment_launch_ready=False)
    def forbidden(*args, **kwargs):
        pytest.fail('channel touched before activation gate')
    monkeypatch.setattr(channel, '_peer_uid', forbidden)
    with pytest.raises(IdentityError, match='activation is gated'):
        channel.launch_connected(None, args=native.args, **native.kwargs)
    assert not list(native.directory.iterdir()) and not native.launched


@LINUX_ONLY
def test_real_wrong_peer_refuses_before_nonce(native):
    sender, receiver = socket.socketpair()
    with sender, receiver, pytest.raises(IdentityError, match='UID mismatch'):
        channel.launch_connected(receiver, args=native.args, **native.kwargs)
    assert not list(native.directory.iterdir()) and not native.launched


@LINUX_ONLY
def test_binding_change_between_channel_and_launch_refuses_before_store(native, monkeypatch):
    pins = iter([native.pin, native.pin, replace(native.pin, uid=native.pin.uid + 1)])
    monkeypatch.setattr(rr, 'load_controller_binding', lambda: next(pins))
    with pytest.raises(IdentityError, match='changed after peer authentication'):
        exchange(native, monkeypatch)
    assert not list(native.directory.iterdir()) and not native.launched


@LINUX_ONLY
def test_prepared_receipt_is_not_execution_input(native, monkeypatch):
    receipt = handoff.prepare(native.signed(), **native.kwargs)
    sender, receiver = socket.socketpair()
    monkeypatch.setattr(channel, '_peer_uid', lambda _: native.pin.uid)
    with sender, receiver:
        sender.sendall(json.dumps(receipt).encode())
        sender.shutdown(socket.SHUT_WR)
        with pytest.raises(IdentityError, match='invalid signed recruitment envelope'):
            channel.launch_connected(receiver, args=native.args, **native.kwargs)
    assert not native.launched
    with rs.Store(native.pin) as store:
        assert store.db.execute('SELECT state FROM operations').fetchall() == [('prepared',)]


@LINUX_ONLY
def test_lost_launch_reply_retains_live_attempt_and_replay_refuses(native, monkeypatch):
    monkeypatch.setattr(channel, '_peer_uid', lambda _: native.pin.uid)
    sender, receiver = socket.socketpair()
    sender.sendall(json.dumps(native.signed()).encode())
    sender.close()
    with receiver, pytest.raises(transport.DeliveryUnknown, match='retain durable state'):
        channel.launch_connected(receiver, args=native.args, **native.kwargs)
    assert len(native.launched) == 1
    with rs.Store(native.pin) as store:
        assert store.db.execute('SELECT state FROM operations').fetchall() == [('launched',)]
    with pytest.raises(IdentityError, match='replay'):
        exchange(native, monkeypatch)
    assert len(native.launched) == 1


@LINUX_ONLY
def test_late_native_launch_retains_attempt_after_response_budget(native, monkeypatch, delay_reply):
    original = cli._launch

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        delay_reply(0.08)
        return result

    monkeypatch.setattr(cli, '_launch', slow)
    with pytest.raises(transport.DeliveryUnknown, match='retain durable state'):
        exchange(native, monkeypatch, timeout=0.04, use_channel_budget=True)
    assert len(native.launched) == 1
    with rs.Store(native.pin) as store:
        assert store.db.execute('SELECT state FROM operations').fetchall() == [('launched',)]
