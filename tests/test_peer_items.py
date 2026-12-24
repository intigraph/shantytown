"""One item must not run as a job on two hosts: the peer census names its jobs."""
import json
import time
from types import SimpleNamespace

from shantytown import cli, ephemeral as eph, fleet_governor as fg, peer_items
from shantytown.config import HostPeer

HOSTS = ['desktop', 'laptop']
PEERS = {'laptop': HostPeer('laptop', 'user@example.test', '/remote')}


def job(root, name, item, state=eph.LIVE, kind='task'):
    eph.write(root, dict(name=name, item=item, state=state, job=kind,
                         repo='example/repo', harness='claude'))


def census(host, root, now):
    return fg.snapshot(host, {}, [], now=now, hosts=HOSTS, admission_owner='desktop', root=root)


def two_hosts(tmp_path):
    """(local root, peer root, fleet builder) with each host's own job ledger."""
    local, peer = tmp_path / 'desktop', tmp_path / 'laptop'
    local.mkdir()
    peer.mkdir()

    def fleet():
        now = time.time()
        return fg.FleetGovernor(census('desktop', local, now), [(census('laptop', peer, now), '')],
                                tmp_path / 'cache', peer_config=PEERS)
    return local, peer, fleet


def test_census_carries_live_and_queued_task_jobs_only(tmp_path):
    job(tmp_path, 'eph-task-aaaaaa', 'item-1')
    job(tmp_path, 'eph-task-bbbbbb', 'item-2', state=eph.DONE)
    job(tmp_path, 'eph-review-cccccc', 'item-3', kind='review')
    eph.enqueue(tmp_path, dict(id='q-000000000001', item='item-4', job='task', repo='example/repo',
                               state=eph.QUEUED, enqueued_at=1))
    rows = census('desktop', tmp_path, time.time())[peer_items.KEY]
    assert [(r['item'], r['name'], r['state']) for r in rows] == [
        ('item-1', 'eph-task-aaaaaa', 'live'), ('item-4', 'q-000000000001', 'queued ticket')]


def test_item_live_on_the_peer_refuses_and_names_the_holder(tmp_path):
    _local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1')
    refusal, warning = peer_items.admission(fleet(), 'item-1')
    assert 'laptop eph-task-aaaaaa (live)' in refusal and not warning


def test_launching_and_queued_on_the_peer_also_refuse(tmp_path):
    _local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1', state=eph.LAUNCHING)
    eph.enqueue(peer, dict(id='q-000000000009', item='item-2', job='task', repo='example/repo',
                           state=eph.QUEUED, enqueued_at=1))
    assert 'eph-task-aaaaaa (launching)' in peer_items.admission(fleet(), 'item-1')[0]
    assert 'q-000000000009 (queued ticket)' in peer_items.admission(fleet(), 'item-2')[0]


def test_bound_haul_member_on_the_peer_refuses(tmp_path):
    _local, peer, fleet = two_hosts(tmp_path)
    eph.write(peer, dict(name='eph-task-aaaaaa', item='haul-1', state=eph.LIVE, job='task',
                         repo='example/repo', harness='claude', bound_members=['item-7']))
    assert 'eph-task-aaaaaa' in peer_items.admission(fleet(), 'item-7')[0]


def test_different_item_admits(tmp_path):
    _local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1')
    assert peer_items.admission(fleet(), 'item-2') == ('', '')
    assert peer_items.admission(fleet(), 'item-2', recruit=True) == ('', '')


def test_job_that_ended_on_the_peer_no_longer_blocks(tmp_path):
    _local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1')
    assert peer_items.admission(fleet(), 'item-1')[0]
    job(peer, 'eph-task-aaaaaa', 'item-1', state=eph.DONE)
    assert peer_items.admission(fleet(), 'item-1') == ('', '')


def test_unreachable_peer_refuses_a_recruit_pick_and_warns_an_explicit_launch(tmp_path, monkeypatch):
    def disconnected(*args, **kwargs):
        raise ConnectionRefusedError('peer asleep')
    monkeypatch.setattr(fg.subprocess, 'run', disconnected)
    fleet = fg.FleetGovernor(census('desktop', tmp_path, time.time()), fg.collect(PEERS),
                             tmp_path, peer_config=PEERS)
    refusal, warning = peer_items.admission(fleet, 'item-1', recruit=True)
    assert 'UNKNOWN' in refusal and 'laptop' in refusal and 'recruit' in refusal
    refusal, warning = peer_items.admission(fleet, 'item-1')
    assert not refusal and 'UNKNOWN' in warning and 'laptop' in warning


def test_peer_census_without_a_job_list_is_unknown_not_empty(tmp_path):
    _local, peer, _fleet = two_hosts(tmp_path)
    now = time.time()
    older = census('laptop', peer, now)
    del older[peer_items.KEY]
    fleet = fg.FleetGovernor(census('desktop', tmp_path / 'desktop', now), [(older, '')],
                             tmp_path / 'cache', peer_config=PEERS)
    assert 'UNKNOWN' in peer_items.admission(fleet, 'item-1', recruit=True)[0]
    assert peer_items.admission(fleet, 'item-1')[1]


def test_unreadable_local_ledger_travels_as_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(eph, 'live', lambda root: (_ for _ in ()).throw(OSError('denied')))
    assert peer_items.census_rows(tmp_path) is None


def test_census_survives_the_wire(tmp_path):
    job(tmp_path, 'eph-task-aaaaaa', 'item-1')
    now = time.time()
    wire = json.loads(json.dumps(census('laptop', tmp_path, now)))
    assert fg.validate(wire, 'laptop', now=now)[peer_items.KEY][0]['item'] == 'item-1'


def _launch_args(tmp_path, monkeypatch, fleet):
    (tmp_path / 'shantytown.toml').write_text(
        '[host]\nname = "desktop"\nadmission_owner = "desktop"\n'
        '[host.peers.laptop]\nssh = "user@example.test"\nroot = "/remote"\n')
    a = SimpleNamespace(root=str(tmp_path), local=False, _account_governor=fleet)
    monkeypatch.setattr(cli, '_governors', lambda args: (None, {}))
    return a


def test_launch_refuses_an_ephemeral_job_whose_item_a_peer_holds(tmp_path, monkeypatch):
    local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1')
    job(local, 'eph-task-bbbbbb', 'item-1', state=eph.LAUNCHING)
    a = _launch_args(local, monkeypatch, fleet())
    card = SimpleNamespace(name='eph-task-bbbbbb')
    assert 'laptop eph-task-aaaaaa (live)' in cli._peer_job_refusal(a, card)
    job(local, 'eph-task-cccccc', 'item-2', state=eph.LAUNCHING)
    assert cli._peer_job_refusal(a, SimpleNamespace(name='eph-task-cccccc')) == ''


def test_launch_despite_live_is_not_refused(tmp_path, monkeypatch):
    local, peer, fleet = two_hosts(tmp_path)
    job(peer, 'eph-task-aaaaaa', 'item-1')
    eph.write(local, dict(name='eph-task-bbbbbb', item='item-1', state=eph.LAUNCHING, job='task',
                          repo='example/repo', harness='claude',
                          despite_live={'reason': 'parallel slice', 'by': 'operator'}))
    a = _launch_args(local, monkeypatch, fleet())
    assert cli._peer_job_refusal(a, SimpleNamespace(name='eph-task-bbbbbb')) == ''


def test_unknown_peer_explicit_launch_warns_once_and_recruit_refuses(tmp_path, monkeypatch, capsys):
    local = tmp_path / 'desktop'
    local.mkdir()
    a = _launch_args(local, monkeypatch, None)
    assert cli._peer_item_refusal(a, 'item-1') == ''
    assert cli._peer_item_refusal(a, 'item-1') == ''
    assert capsys.readouterr().err.count('UNKNOWN') == 1
    assert 'recruit pick is refused' in cli._peer_item_refusal(a, 'item-1', recruit=True)


def test_no_declared_peers_is_not_checked(tmp_path):
    a = SimpleNamespace(root=str(tmp_path), local=False)
    assert cli._peer_item_refusal(a, 'item-1', recruit=True) == ''
