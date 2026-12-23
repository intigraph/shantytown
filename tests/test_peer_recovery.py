"""Offline peer delivery with a controller queue and separate peer ledgers."""
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from shantytown import cli, config, ephemeral as eph, job_broker, job_runs
from test_ephemeral import store  # noqa: F401
from test_offload import publish, register


def signed_run(root, rec):
    # A public test vector seed stands in for the disconnected broker.
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    signer = job_broker.BrokerSigner(root, rec)
    registration = signer._binding(rec['name'], key.public_key().public_bytes_raw().hex())
    entry = rec['shuttle_run'] = dict(registration=registration, definition=job_runs.TASK['name'],
                                    steps=[], signed=[], state='spawned')
    for step in ('claim', 'work', 'report'):
        state = entry['state']
        target = job_runs.next_state(job_runs.TASK, state, step)
        fields = [signer.iri, step, state, target, '2030-01-01T00:00:00Z', signer.identity]
        signature = key.sign('|'.join(['shuttle-transition-v1', *fields]).encode())
        entry['signed'].append(dict(run_iri=signer.iri, step=step, from_state=state,
                                    to_state=target, at=fields[4], agent=signer.identity,
                                    signature=signature.hex()))
        entry['steps'].append(step)
        entry['state'] = target
    eph.write(root, rec)
    return registration


@pytest.mark.parametrize('late_first', [True, False])
def test_lost_peer_recovery(tmp_path, monkeypatch, late_first):
    monkeypatch.setenv('SHANTY_JOB_DEFINITIONS', 'local')
    controller = tmp_path / 'controller'
    controller.mkdir()
    req = eph.Request(job='task', item='sample', repo='o/n')
    now = time.time()
    with eph.lock(controller):
        eph.enqueue(controller, eph.ticket_for(req, harness='codex', priority=1,
                                              requester='boss', now=now))
    notes = []

    def drain(connected, cap=1):
        with eph.lock(controller):
            ticket, lines = eph.claim_next(controller, cap=cap, now=now, pid=42,
                                           pid_alive=lambda _: connected,
                                           item_state=lambda _: 'open')
            notes.extend(lines)
            return ticket

    def dispatch(peer):
        root = tmp_path / peer
        root.mkdir(exist_ok=True)
        signal = root / 'foreground.json'
        publish(signal, gaming=peer == 'busy')
        policy = config.Ephemeral(max_agents=1, foreground_signal=str(signal))
        rec = eph.plan(req, root=root, policy=policy, actor='boss', administrator='boss',
                       host=peer, now=now, role_of=lambda _: 'administrator')
        return root, rec['name'], signed_run(root, rec)

    def deliver(ticket, attempt):
        root, name, registration = attempt
        rec = eph.read(root, name)
        entry = rec['shuttle_run']
        assert entry['registration'] == registration
        assert job_broker.BrokerSigner(root, rec).verify(name)
        assert entry['state'] == 'reported'
        with eph.lock(controller):
            if not eph.owns_claim(controller, ticket):
                return False
            eph.write(controller, dict(rec, ticket=ticket['id']))
            eph.settle(controller, ticket['id'])
        eph.record_result(controller, name, 'done', 'completed', 'report', now)
        return True

    original = drain(True)
    lost = dispatch('free')
    # The remote report is buffered while the local forwarding process dies.
    for _ in range(3):
        with pytest.raises(eph.OverCap, match='foreground'):
            dispatch('busy')
        assert drain(False, cap=0) is None
    [waiting] = eph.tickets(controller)
    assert waiting['state'] == eph.QUEUED and waiting['recoveries'] == 1
    assert sum('back in the queue' in line for line in notes) == 1
    assert not list(eph.records(tmp_path / 'busy'))
    retry = drain(True)
    assert retry['id'] == original['id']
    replacement = dispatch('replacement')
    if late_first:
        assert not deliver(original, lost)
    assert deliver(retry, replacement)
    assert not deliver(original, lost)
    assert not deliver(retry, replacement)
    assert drain(True) is None and not eph.tickets(controller)
    [winner] = eph.records(controller)
    assert winner['name'] == replacement[1] and winner['result']['verdict'] == 'done'
    assert winner['shuttle_run'] == eph.read(replacement[0], replacement[1])['shuttle_run']
    assert job_broker.BrokerSigner(controller, winner).verify(winner['name'])
    winner['shuttle_run']['signed'][-1]['signature'] = '00' * 64
    with pytest.raises(job_runs.RunRefused, match='invalid broker signature'):
        job_broker.BrokerSigner(controller, winner).verify(winner['name'])


def test_resumed_drain_cannot_reserve_reassigned_ticket(store, capsys):
    root, _, launches = store
    publish(register(root))
    req = eph.Request(job='task', item='sample', repo='o/n')
    now = time.time()
    with eph.lock(root):
        eph.enqueue(root, eph.ticket_for(req, harness='codex', priority=1,
                                        requester='boss', now=now))
        old, _ = eph.claim_next(root, cap=1, now=now, item_state=lambda _: 'open')
        new, _ = eph.claim_next(root, cap=1, now=now, item_state=lambda _: 'open',
                                pid_alive=lambda _: False)
    ns = cli._parse_args(['--root', str(root), 'agent', 'spawn', '--ephemeral',
                          '--job', 'task', '--item', req.item, '--repo', req.repo])
    ns.root = root
    ns._ticket = old
    assert cli._cmd_spawn(ns) == cli.REFUSED
    assert 'queue claim expired or replaced' in capsys.readouterr().err
    assert not launches and eph.tickets(root) == [new]


def test_drain_recovers_legacy_claim_once(store, monkeypatch, capsys):
    root, _, launches = store
    monkeypatch.setattr(cli, '_spawn_item_state', lambda a, item: 'open')
    req = eph.Request(job='task', item='sample', repo='o/n')
    now = time.time()
    ticket = eph.ticket_for(req, harness='codex', priority=1, requester='boss', now=now)
    legacy = dict(ticket, state=eph.CLAIMED, claimed_by=999_999_999, claimed_at=now)
    with eph.lock(root):
        eph._put(root, legacy)
        assert 'claim_id' not in legacy and not eph.owns_claim(root, legacy)

    argv = ['--root', str(root), 'agent', 'spawn', '--drain']
    assert cli.main(argv) == cli.OK
    assert capsys.readouterr().err.count('back in the queue') == 1
    [record] = eph.records(root)
    assert record['ticket'] == legacy['id']
    assert len(launches) == 1 and not eph.tickets(root)

    # A crash between the ledger write and ticket removal leaves both on disk.
    with eph.lock(root):
        eph._put(root, legacy)
    assert cli.main(argv) == cli.OK
    assert 'back in the queue' not in capsys.readouterr().err
    assert len(launches) == 1 and not eph.tickets(root)
    assert not eph.dropped(root, time.time())
