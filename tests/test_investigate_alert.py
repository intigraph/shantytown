import pytest

from shantytown import ephemeral as eph
from shantytown.investigate_alert import (build_ticket, eligible, episode, episode_key,
                                          parse_hint, verify_ticket)

OWNER = dict(version=1, item='example-1', fingerprint_kind='escalation-bridge',
             fingerprint='0123456789ab', onset_utc='1970-01-01T00:00:01.000000001Z')
# The producer's request ID is opaque here; any 64-hex value is a valid one.
EVENT = 'e' * 64
ROW = dict(identity=OWNER, sre_action='investigate', complete=True, unique=True,
           firing=True, ack_known=True, owner_open=True, acked=False,
           suppressed=False, adopted=False, test=False, canary=False,
           observed_ns=4_000_000_000, ack_deadline_ns=3_000_000_000)


def check(row):
    return eligible(OWNER, row, now_ns=5_000_000_000, interval_ns=10**9)


def test_replay_and_precise_onset():
    assert check(ROW)
    assert check(dict(ROW, revision=23))
    onset = '1970-01-01T00:00:01'
    assert episode(dict(OWNER, onset_utc=onset + '.100Z')) == episode(
        dict(OWNER, onset_utc=onset + '.1Z'))
    assert episode_key(dict(OWNER, item='moved')) == episode_key(OWNER)
    assert episode_key(dict(OWNER, onset_utc=onset + 'Z')) != episode_key(OWNER)
    for change in [dict(item='example-2'), dict(onset_utc=onset + 'Z'),
                   dict(fingerprint='abcdef123456'), dict(version=True),
                   dict(fingerprint_kind='alertmanager-native', fingerprint='a' * 16)]:
        assert not check(dict(ROW, identity=OWNER | change))


@pytest.mark.parametrize('key', ROW)
def test_missing_evidence(key):
    assert not check({k: v for k, v in ROW.items() if k != key})


@pytest.mark.parametrize('key', [k for k, v in ROW.items() if isinstance(v, bool)])
def test_recheck_rejects_changed_or_unknown_state(key):
    for value in (not ROW[key], None, int(ROW[key]), 'false'):
        assert not check(ROW | {key: value})


@pytest.mark.parametrize('change', [
    dict(observed_ns=3_999_999_999), dict(observed_ns=5_000_000_001),
    dict(ack_deadline_ns=1_000_000_001), dict(ack_deadline_ns=4_000_000_000),
    dict(ack_deadline_ns=True), dict(sre_action='page'),
])
def test_boundaries(change):
    assert not check(ROW | change)



HINT = dict(reason='investigate-unacked', job='triage', alert_identity=OWNER,
            revision=2, event_id=EVENT)


@pytest.mark.parametrize('change', [
    dict(event_id='E' * 64), dict(event_id='e' * 63), dict(event_id=None),
    dict(reason='investigate-alert'), dict(observed_ns=1), dict(item=OWNER['item']),
    dict(alert_identity=['escalation-bridge', OWNER['fingerprint'], OWNER['onset_utc']]),
])
def test_only_the_normalized_request_is_accepted(change):
    assert parse_hint(dict(HINT)) == HINT
    with pytest.raises(ValueError):
        parse_hint(HINT | change)


def auth(*, require_verified):
    assert require_verified is True
    return 'drainer'


def admin(actor):
    return 'administrator'


def make_ticket():
    return build_ticket(HINT, authenticate=auth, role_of=admin,
                        harness='codex', priority=1, now=10)


def test_provenance_survives_queue_and_authority_is_rechecked(tmp_path):
    ticket, intent = make_ticket()
    eph.enqueue(tmp_path, ticket)
    stored, = eph.tickets(tmp_path)
    assert stored['requester'] == 'pool'
    assert stored['recruit'] == dict(requester='chaski', source='chaski:investigate-alert')
    assert stored['request_id'] == EVENT
    assert verify_ticket(stored, intent, authenticate=auth, role_of=admin) == 'drainer'
    for name in ('other', None):
        with pytest.raises(eph.Refused):
            verify_ticket(stored, intent, authenticate=lambda **kw: name, role_of=admin)
    with pytest.raises(eph.Refused):
        verify_ticket(stored, intent, authenticate=auth, role_of=lambda _: 'worker')


@pytest.mark.parametrize('patch', [dict(requester='chaski'), dict(recruit={}),
                                  dict(request_id=None), dict(alert_event=None),
                                  dict(item='other'), dict(repo='org/repo'),
                                  dict(despite_live='override'), dict(alert_drainer=None)])
def test_conflicting_ticket(patch):
    ticket, intent = make_ticket()
    with pytest.raises(eph.Refused):
        verify_ticket(ticket | patch, intent, authenticate=auth, role_of=admin)


def test_disabled_claim_holds_alert_and_routes_other_work(tmp_path):
    alert, _ = make_ticket()
    eph.enqueue(tmp_path, alert)
    now = 11 + eph.QUEUE_TTL_S
    other = eph.ticket_for(eph.Request(job='task', item='example-2'),
                           harness='codex', priority=2, requester='pool', now=now)
    eph.enqueue(tmp_path, other)
    claimed, _ = eph.claim_next(tmp_path, cap=2, item_state=lambda _: 'open', now=now)
    assert claimed['id'] == other['id']
    assert eph.read_ticket(tmp_path, alert['id']) == alert


def test_changing_ticket_and_actor_does_not_change_intent():
    ticket, intent = make_ticket()
    ticket['alert_drainer'] = 'other'
    with pytest.raises(eph.Refused):
        verify_ticket(ticket, intent, authenticate=lambda **kw: 'other', role_of=admin)
    with pytest.raises(eph.Refused):
        verify_ticket(ticket, None, authenticate=auth, role_of=admin)


def test_inconsistent_source_and_event_id_are_refused():
    from shantytown.investigate_alert import bind_request
    ticket, intent = make_ticket()
    req = eph.Request(job='triage', item=OWNER['item'])
    for change in (dict(source=None), dict(source='chaski:ready-work')):
        with pytest.raises(eph.Refused):
            bind_request(req, ticket | change, intent, authenticate=auth, role_of=admin)
    with pytest.raises(eph.Refused):
        bind_request(eph.Request(job='triage', item=req.item, request_id='0' * 64),
                     ticket, intent, authenticate=auth, role_of=admin)


def test_private_reservation_survives_release_and_prevents_replay(tmp_path):
    from shantytown.investigate_alert import check_intent

    directory = tmp_path / 'alert-intents'
    directory.mkdir(mode=0o700)
    ticket, expected = make_ticket()
    owner = dict(item=OWNER['item'], episode=EVENT, revision=2, open=True,
                 reportable=True, keeper='ops', assignee='ops', graph='board')
    row = dict(ROW, keeper='ops')

    def check_ticket(value=ticket, reserve=False):
        return check_intent(tmp_path, value, authenticate=auth, role_of=admin,
                            read_current=lambda item: (owner, row, 5_000_000_000, 10**9),
                            reserve=reserve)

    with pytest.raises(eph.Refused):
        check_ticket()
    expected = dict(expected, graph='board')
    assert check_ticket(reserve=True) == expected
    path = directory / (episode_key(OWNER) + '.json')
    original = path.read_bytes()
    with pytest.raises(eph.Refused):
        check_ticket(make_ticket()[0], reserve=True)
    # A second producer ID for the same episode cannot reserve a second job.
    other_id, _ = build_ticket(HINT | dict(event_id='f' * 64), authenticate=auth,
                               role_of=admin, harness='codex', priority=1, now=10)
    with pytest.raises(eph.Refused):
        check_ticket(other_id, reserve=True)
    assert path.read_bytes() == original
    owner.update(revision=3)
    assert check_ticket(dict(ticket, recoveries=1, claimed_at=20)) == expected
    for change in (dict(id='other'), dict(priority=0), dict(harness='other'),
                   dict(preflight_overrides={'test': True}), dict(forge='forgejo')):
        with pytest.raises(eph.Refused):
            check_ticket(ticket | change)
    for change in (dict(episode='other'), dict(item='other'), dict(revision=1),
                   dict(revision=True), dict(open=False), dict(reportable=False),
                   dict(assignee='other'), dict(keeper='other', assignee='other'),
                   dict(graph='other-board'), dict(graph=None), dict(graph='')):
        before = owner.copy()
        owner.update(change)
        with pytest.raises(eph.Refused):
            check_ticket()
        owner.update(before)
    owner.update(keeper='other', assignee='other')
    row.update(keeper='other')
    with pytest.raises(eph.Refused):
        check_ticket()
    owner.update(keeper='ops', assignee='ops')
    row.update(keeper='ops')
    directory.chmod(0o755)
    with pytest.raises(eph.Refused):
        check_ticket()
    directory.chmod(0o700)
    path.write_bytes(original[:-1])
    with pytest.raises(eph.Refused):
        check_ticket()
    with pytest.raises(eph.Refused):
        check_ticket(reserve=True)
    path.rename(directory / 'copy')
    path.symlink_to(directory / 'copy')
    with pytest.raises(eph.Refused):
        check_ticket()


def test_adjacent_queued_forgejo_pr_keeps_declared_file(tmp_path, monkeypatch):
    import os
    import shlex
    from pathlib import Path
    from shantytown import actor_identity, credentials
    from shantytown.protocols import Agent

    root = tmp_path / 'controller'
    home = tmp_path / 'fixture-home'
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('EXAMPLE_SOURCE', 'fixture-only-value')
    (root / 'shantytown.toml').write_text(
        '[[credentials]]\nname="SHANTY_FORGE_TOKEN_FILE"\nsource="env:EXAMPLE_SOURCE"\n'
        'deliver="file"\nto=["jobs"]\n')
    req = eph.Request(job='triage', item='example-2', repo='o/n', pr=4,
                      head='a' * 40, forge='forgejo')
    alert, _ = make_ticket()
    pr = eph.ticket_for(req, harness='codex', priority=2, requester='pool', now=10)
    with eph.lock(root):
        eph.enqueue(root, alert)
        eph.enqueue(root, pr)
        claimed, _ = eph.claim_next(root, cap=1, item_state=lambda _: 'open', now=11)
        assert claimed['id'] == pr['id'] and claimed['forge'] == 'forgejo'
        assert eph.read_ticket(root, alert['id']) == alert
        card = Agent(name='eph-triage-aabbcc')
        eph.write(root, dict(claimed, name=card.name, ticket=claimed['id']))
    monkeypatch.setattr(actor_identity, '_policy', lambda *a, **kw: None)
    seen = []
    monkeypatch.setattr(os, 'execve', lambda path, argv, env: seen.append(env))
    command = shlex.split(credentials.wrap(card, 'example', root))
    credentials.main(command[command.index('--root'):])
    env, = seen
    delivered = Path(env['SHANTY_FORGE_TOKEN_FILE'])
    assert delivered.is_relative_to(home)
    assert delivered.read_text() == 'fixture-only-value'
