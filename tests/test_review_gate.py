"""A review result that is recorded only on the tracker stops the automatic landing.

A review job could not post its REQUEST CHANGES on the pull request, and the
ci-green lane merged the rejected head 21 minutes later."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from shantytown import (cli, ephemeral as eph, files, fleet_governor as fg, forge_lifecycle as lifecycle,
                        ephemeral_archive, job_evidence, peer_items, pr_events as pe, review_gate, seeds_plate)
from shantytown.config import HostPeer

from test_ephemeral import _st, store  # noqa: F401
from test_forge_lifecycle import SHA, Lane, ci_green_event, holds, paged  # noqa: F401

OLD = 'c' * 40
REJECTER, SECOND = 'eph-review-ccc333', 'eph-review-aaa111'
PEER = HostPeer('laptop', 'user@example.test', '/remote')


def review(verdict, name=REJECTER, head=SHA, repo='owner/repo', pr=7, **over):
    """A finished review job's ledger record."""
    return dict(dict(name=name, job='review', item='st-1', repo=repo, pr=pr, head=head, forge='forgejo',
                     harness='claude', state=eph.DONE, spawned_at=1.0,
                     result=dict(verdict=verdict, cause='report', at=2.0, summary='the findings')), **over)


def live(name=SECOND, head=SHA, **over):
    return dict(name=name, job='review', item='st-1', repo='owner/repo', pr=7, head=head, forge='forgejo',
                harness='claude', state=eph.LIVE, spawned_at=time.time(), **over)


def record(tracker, rec, receipt=True):
    """The two writes of job_evidence.deliver, in st's own words."""
    child = tracker.create(f"Ephemeral run result: {rec['name']}", parent=rec['item'], status='closed',
                           description=eph.report_text(rec), close_reason='Completed run evidence')
    if receipt:
        from shantytown.work_item import _comments
        _comments(tracker, rec['item'], job_evidence.summary(rec, child.id))
    return child.id


@pytest.fixture
def drain(store, monkeypatch, tmp_path, holds, capsys):  # noqa: F811
    """The real drain, tracker and lane; only the forge and pr-risk are fakes."""
    root, _, launched = store
    monkeypatch.setenv('SHANTY_LANDING_AUTHOR', 'landing-bot')
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(ci_green_event()) + '\n')
    event_id = pe.parse(json.dumps(ci_green_event()))['event_id']
    fake = Lane(tmp_path)
    real = lifecycle.land_ci_green
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: fake.request)
    monkeypatch.setattr(lifecycle, 'land_ci_green', lambda *a, **kw: real(
        *a, **dict(kw, checkout=fake.checkout, request=paged(fake.request), run=fake.run)))
    tracker = files.FilesTracker(root / 'items')
    tracker.create('the work item')

    def run():
        rc = _st(root, '--drain-events', str(stream))
        return SimpleNamespace(rc=rc, out=capsys.readouterr().out,
                               merged=any('--execute' in c for c in fake.calls),
                               settled=pe.settled(root).get(event_id))
    return SimpleNamespace(run=run, root=root, tracker=tracker, fake=fake)


def held(result, *words, unknown=False):
    assert not result.merged and result.settled is None      # offered again next pass
    assert 'held ' in result.out and all(word in result.out for word in words), result.out
    assert result.rc == (cli.CANNOT_TELL if unknown else cli.OK)


# 1. A rejection of this head.

def test_replay_a_head_rejected_only_on_the_tracker(drain):
    """Green, no hold, no comment on the pull request, REQUEST-CHANGES on the item."""
    rec = review('request-changes')
    rec['result']['summary'] += '\n\nforge verdict comment acknowledgement UNKNOWN: ForgejoError'
    evidence = record(drain.tracker, rec)
    held(drain.run(), REJECTER, 'REQUEST-CHANGES', f'evidence {evidence}')
    assert drain.fake.calls == []                            # not even classified
    held(drain.run(), f'evidence {evidence}')


@pytest.mark.parametrize('verdict', ['request-changes', 'blocked'])
def test_a_later_approve_of_the_same_head_lifts_a_rejection(drain, verdict):
    evidence = record(drain.tracker, review(verdict))
    held(drain.run(), verdict.upper(), f'evidence {evidence}')
    record(drain.tracker, review('approve', SECOND, head=OLD))
    held(drain.run(), f'evidence {evidence}')                # an approval of another head does not
    record(drain.tracker, review('failed', SECOND))
    held(drain.run(), f'evidence {evidence}')                # nor a job that ended without an opinion
    record(drain.tracker, review('approve', SECOND))
    result = drain.run()
    assert result.merged and result.settled['outcome'] == 'admitted'


def test_a_rejection_after_an_approve_stops_the_landing(drain):
    record(drain.tracker, review('approve', SECOND))
    evidence = record(drain.tracker, review('request-changes'))
    held(drain.run(), f'evidence {evidence}')


def test_a_rejection_recorded_while_the_classifier_ran_stops_the_execute(drain):
    run, wrote = drain.fake.run, []
    def during(argv, **kwargs):
        if 'classify' in argv:
            wrote.append(record(drain.tracker, review('request-changes')))
        return run(argv, **kwargs)
    drain.fake.run = during
    held(drain.run(), wrote[0] if wrote else 'evidence')


def test_the_receipt_names_the_head_that_was_reviewed(drain):
    """The pull request moved after the launch; the verdict is about the new head."""
    record(drain.tracker, review('request-changes', head=OLD, reviewed_head=SHA))
    held(drain.run(), 'REQUEST-CHANGES')


# 1b. A rejection of this head whose tracker write failed: only a job ledger has it.

def end_unposted(root, verdict='request-changes', name=REJECTER, **over):
    """The real ending of a review whose evidence write timed out."""
    eph.write(root, live(name, administrator='boss', by='boss', **over))
    def create(rec, body):
        raise subprocess.TimeoutExpired('sd create', 60)
    _, problems = eph.finish(root, name, verdict, 'the findings', 'report', now=time.time(),
                             persist_event=lambda **kw: None, comment=lambda *a: None,
                             create_evidence=create, schedule_teardown=lambda name: None)
    assert any('evidence UNKNOWN' in problem for problem in problems)
    assert eph.read(root, name)['report_evidence']['state'] == 'unknown'


def tear_down(root, name=REJECTER):
    eph.teardown(root, name, kill_session=lambda session: None)
    assert eph.read(root, name)['state'] == eph.DONE


@pytest.mark.parametrize('verdict', ['request-changes', 'blocked'])
def test_a_rejection_whose_tracker_write_failed_holds_past_the_teardown(drain, verdict):
    end_unposted(drain.root, verdict)
    held(drain.run(), REJECTER, verdict.upper(), 'not proved on the tracker')
    tear_down(drain.root)
    held(drain.run(), REJECTER, verdict.upper(), 'not proved on the tracker')
    assert drain.fake.calls == []
    record(drain.tracker, review('approve', SECOND, head=OLD))
    held(drain.run(), REJECTER)                              # an approval of another head does not lift it
    record(drain.tracker, review('approve', SECOND))
    assert drain.run().merged


def test_an_unposted_rejection_is_not_archived(drain, monkeypatch):
    """Every reader of the landing reads hot records only."""
    monkeypatch.setattr(ephemeral_archive, 'result_event_delivered', lambda root, name: True)
    end_unposted(drain.root)
    tear_down(drain.root)
    ephemeral_archive.archive_pass(drain.root, time.time() + 3 * 86400)
    held(drain.run(), REJECTER, 'not proved on the tracker')
    rec = eph.read(drain.root, REJECTER)
    rec['report_evidence'] = dict(state='posted', kind='child', item='st-2')
    eph.write(drain.root, rec)
    ephemeral_archive.archive_pass(drain.root, time.time() + 3 * 86400)
    assert ephemeral_archive.archived_path(drain.root, REJECTER)


def test_an_earlier_approve_does_not_lift_an_unposted_rejection(drain):
    record(drain.tracker, review('approve', SECOND))
    time.sleep(0.02)                                         # file times are coarser than the clock
    end_unposted(drain.root)
    tear_down(drain.root)
    held(drain.run(), REJECTER)


def test_an_approve_of_unknown_age_does_not_lift_an_unposted_rejection(drain):
    end_unposted(drain.root)
    evidence = record(drain.tracker, review('approve', SECOND))
    drain.tracker.update(evidence, title='changed since')
    held(drain.run(), REJECTER)


@pytest.mark.parametrize('state', [None, 'creating', 'created', 'posting', 'posted'])
def test_only_posted_evidence_is_proof(drain, state):
    """A reporter killed in the middle leaves the state that it had claimed."""
    eph.write(drain.root, review('request-changes', report_evidence=state and dict(state=state)))
    result = drain.run()
    assert result.merged is (state == 'posted')


def test_an_unposted_ending_without_a_rejection_holds_nothing(drain):
    end_unposted(drain.root, 'approve', SECOND)
    tear_down(drain.root, SECOND)
    end_unposted(drain.root, 'failed')
    tear_down(drain.root)
    end_unposted(drain.root, name='eph-review-ddd444', head=OLD)
    tear_down(drain.root, 'eph-review-ddd444')
    assert drain.run().merged


def test_an_unposted_rejection_names_the_head_that_was_reviewed(drain):
    eph.write(drain.root, review('request-changes', head=OLD, reviewed_head=SHA))
    held(drain.run(), REJECTER)


# 2. UNKNOWN, or a review that still runs.

@pytest.mark.parametrize('fault', ['raises', 'no-reader', 'incomplete', 'malformed'])
def test_an_unreadable_tracker_holds_until_it_can_be_read(drain, monkeypatch, fault):
    from shantytown.answer import Answer
    def unread(tracker, repo, pr):
        raise OSError('store down')
    bad = None
    with monkeypatch.context() as patch:
        if fault == 'malformed':
            bad = drain.tracker.create('x', parent='st-1', status='closed', close_reason='Completed run evidence',
                                       description='[ephemeral review owner/repo#7] words of someone')
        else:
            patch.setattr(files, 'review_results', {
                'raises': unread, 'no-reader': lambda *a: None,
                'incomplete': lambda *a: Answer.capped([], how='t', caveat='cut')}[fault], raising=False)
        held(drain.run(), 'UNKNOWN', unknown=True)
    if bad:
        (drain.root / 'items' / f'{bad.id}.json').unlink()
    assert drain.run().merged


def test_a_rejection_whose_receipt_was_lost_is_unknown(drain):
    evidence = record(drain.tracker, review('request-changes'), receipt=False)
    held(drain.run(), 'UNKNOWN head', f'evidence {evidence}', unknown=True)


def test_a_running_review_of_this_head_holds_until_it_ends(drain):
    eph.write(drain.root, live())
    held(drain.run(), f'{SECOND} on this host', 'not finished')
    eph.write(drain.root, review('approve', SECOND))
    record(drain.tracker, review('approve', SECOND))
    assert drain.run().merged


def test_a_queued_review_holds_and_one_of_another_head_does_not(drain):
    ticket = dict(id='q-' + 'a' * 12, job='review', item='st-1', repo='owner/repo', pr=7, forge='forgejo',
                  head=None, seen_head=SHA, state='queued', enqueued_at=1.0, priority=2, harness='claude')
    eph._put(drain.root, ticket)
    held(drain.run(), ticket['id'])
    eph._put(drain.root, dict(ticket, seen_head=OLD))
    assert drain.run().merged


def test_an_unreadable_local_ledger_is_unknown(drain, monkeypatch):
    monkeypatch.setattr(peer_items, 'review_rows', lambda root: None, raising=False)
    held(drain.run(), 'running reviews UNKNOWN on this host', unknown=True)


def test_a_damaged_job_record_makes_the_rows_unknown(tmp_path):
    eph.write(tmp_path, live())
    assert [(r['name'], r['head']) for r in peer_items.review_rows(tmp_path)] == [(SECOND, SHA)]
    (eph.ledger_dir(tmp_path) / 'eph-review-bbb222.json').write_text('{')
    assert peer_items.review_rows(tmp_path) is None


@pytest.fixture
def peer(drain, tmp_path):
    """Another declared host, seen through the census this host saved."""
    with (drain.root / 'shantytown.toml').open('a') as config:
        config.write(f'[host]\nname = "here"\n[host.peers.{PEER.name}]\nssh = "{PEER.ssh}"\nroot = "{PEER.root}"\n')
    theirs = tmp_path / 'peer'

    def census(*jobs, age=0, **drop):
        for job in jobs:
            eph.write(theirs, job)
        snap = fg.snapshot(PEER.name, {}, [], now=time.time() - age, root=theirs)
        for key in drop.get('without', ()):
            snap.pop(key, None)
        fg._save_peer(fg._peer_cache(drain.root, PEER), snap, '')
    return census


def test_a_review_that_runs_on_another_host_holds(drain, peer):
    peer(live())
    held(drain.run(), f'{SECOND} on laptop')
    # Its result reaches the tracker before the next census does.
    record(drain.tracker, review('approve', SECOND))
    assert drain.run().merged


def test_an_unposted_rejection_on_another_host_holds(drain, peer, tmp_path):
    end_unposted(tmp_path / 'peer')
    tear_down(tmp_path / 'peer')
    peer(age=3 * 86400)
    held(drain.run(), f'{REJECTER} on laptop', 'not proved on the tracker')
    record(drain.tracker, review('approve', SECOND))
    assert drain.run().merged


@pytest.mark.parametrize('census', ['none', 'older-st', 'off', 'off-other-head'])
def test_a_peer_that_is_off_does_not_hold_a_head_without_a_review(drain, peer, census):
    if census == 'older-st':
        peer(without=['pr_reviews'])
    elif census != 'none':
        peer(*[live(head=OLD)] * (census == 'off-other-head'), age=peer_items.JOBS_MAX_AGE + 60)
    result = drain.run()
    assert result.merged and result.rc == cli.OK


def test_a_peer_that_is_off_with_a_started_review_of_this_head_holds(drain, peer):
    peer(live(), age=3 * 86400)
    held(drain.run(), f'{SECOND} on laptop', 'not finished')


def test_an_unreadable_local_ledger_holds_when_every_peer_is_readable(drain, peer):
    peer()
    eph.write(drain.root, live(head=OLD))
    eph.record_path(drain.root, SECOND).write_text('{')
    held(drain.run(), 'running reviews UNKNOWN on this host', unknown=True)


# 3. No review of this head: as before.

@pytest.mark.parametrize('case', ['none', 'other-head', 'other-pr', 'other-repo', 'running-other-head'])
def test_no_review_of_this_head_lands_unchanged(drain, case):
    if case == 'running-other-head':
        eph.write(drain.root, live(head=OLD))
    elif case != 'none':
        record(drain.tracker, review('request-changes', **{
            'other-head': dict(head=OLD), 'other-pr': dict(pr=77), 'other-repo': dict(repo='owner/repo2')}[case]))
    result = drain.run()
    assert result.merged and result.settled['outcome'] == 'admitted' and result.rc == cli.OK


# The Seeds read.

SEEDS = 'https://seeds.local/'
PROOF = SimpleNamespace(graph=SEEDS + 'project/x', quipu_url='http://quipu.invalid')


def seeds_rows(rec, evidence, at, author=None):
    return (dict(item=SEEDS + 'item/' + evidence, of=SEEDS + 'item/it-9', created=at, text=eph.report_text(rec),
                 author=SEEDS + 'principal/' + (author or rec['name'])),
            dict(of=SEEDS + 'item/it-9', text=job_evidence.summary(rec, evidence)))


def wire(monkeypatch, *pairs):
    seen = []
    def query(proof, text, timeout):
        seen.append(text)
        return {'rows': [pair[len(seen) - 1] for pair in pairs]}
    monkeypatch.setattr(seeds_plate, '_query', query)
    return seen


def test_the_seeds_read_is_exact_and_ordered_by_time(monkeypatch):
    first = seeds_rows(review('approve', SECOND), 'it-9.2', '2026-12-31T05:49:20Z')
    second = seeds_rows(review('request-changes'), 'it-9.1', '2026-12-31T05:49:20Z')
    seen = wire(monkeypatch, second, first)
    rows = seeds_plate.review_results(PROOF, 'owner/repo', 7).exact()
    # Whole seconds: of two results in one second the rejection counts as newer.
    assert [(r['evidence'], r['verdict'], r['head']) for r in rows] == [
        ('it-9.2', 'approve', SHA), ('it-9.1', 'request-changes', SHA)]
    assert '"Completed run evidence"' in seen[0] and '"[ephemeral review owner/repo#7] "' in seen[0]
    assert f'parentItem> <{SEEDS}item/it-9>' in seen[1] and len(seen) == 2


def test_only_the_jobs_own_approval_lifts(monkeypatch):
    wire(monkeypatch, seeds_rows(review('approve'), 'it-9.1', '2026-12-31T05:49:20Z', author='someone'))
    assert seeds_plate.review_results(PROOF, 'owner/repo', 7).exact()[0]['verdict'] == 'failed'


@pytest.mark.parametrize('bad', [dict(created='soon'), dict(created='2026-12-31T05:49:20'), dict(text='x'),
                                 dict(item='https://elsewhere/1'), dict(author=None)])
def test_an_odd_or_cut_seeds_answer_is_never_an_answer(monkeypatch, bad):
    evidence, receipt = seeds_rows(review('request-changes'), 'it-9.1', '2026-12-31T05:49:20Z')
    wire(monkeypatch, (dict(evidence, **bad), receipt))
    with pytest.raises((ValueError, TypeError)):
        seeds_plate.review_results(PROOF, 'owner/repo', 7)
    wire(monkeypatch, *[(evidence, receipt)] * 200)
    with pytest.raises(ValueError, match='budget'):
        seeds_plate.review_results(PROOF, 'owner/repo', 7)


def test_two_heads_on_one_evidence_item_are_unreadable():
    rec = review('request-changes')
    with pytest.raises(ValueError, match='two heads'):
        review_gate.result('owner/repo', 7, 'e-1', None, eph.report_text(rec), [
            job_evidence.summary(rec, 'e-1'), job_evidence.summary(dict(rec, head=OLD), 'e-1')])
