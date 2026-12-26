"""CI-red notices survive admission refusals without guessing an owner."""
from types import SimpleNamespace

import pytest

from shantytown import ci_red_notify as notify, pr_events as pe

HEAD = 'a' * 40


@pytest.fixture
def harness(tmp_path):
    ev = dict(event_id=pe.event_id('org/project', 7, HEAD, 'task'), repo='org/project',
              pr=7, head=HEAD, job='task', item='work-1', reason='ci-red', forge='forgejo')
    pe.settle(tmp_path, ev, 'refused', 1, 'pool capped')
    info = dict(state='open', merged=False, head=dict(sha=HEAD, ref='owner/change'))
    notices, reads = [], []
    cards = {'owner', 'lead', 'fallback'}

    class Registry:
        def get(self, name):
            if name not in cards:
                raise LookupError(name)
            return SimpleNamespace(name=name)

    def api(path, **kwargs):
        reads.append(path)
        if '/pulls/' in path:
            return info
        return [dict(id=1, context='lint', status='failure', url='https://forge.example/statuses/' + HEAD)], 1

    options = dict(registry=Registry(), jobs=[], assignee=lambda item: None,
                   fallbacks={}, api_for=lambda ev: api,
                   deliver=lambda owner, text, key: notices.append((owner, text, key)))
    return tmp_path, ev, info, options, notices, reads


def run(h, events=None):
    root, ev, _, options, _, _ = h
    notify.drain(root, [ev] if events is None else events, **options)


def test_refused_notice_is_once_across_drains(harness):
    run(harness)
    run(harness)
    _, ev, _, _, notices, reads = harness
    assert len(notices) == 1
    assert notices[0] == ('owner', f"CI RED org/project#7 head {HEAD[:12]}: failing lint"
                          f" | job refused: pool capped | event {ev['event_id'][:12]}",
                          'ci-red:' + ev['event_id'])
    assert len(reads) == 3


@pytest.mark.parametrize('assignee,branch,fallback,want', [
    ('owner', 'unknown/change', {}, 'owner'),
    ('eph-task-abcdef', 'unknown/change', {}, 'lead'),
    (None, 'owner/change', {}, 'owner'),
    (None, 'wt/eph-task-abcdef', {}, 'lead'),
    (None, 'eph-task-abcdef/change', {}, 'lead'),
    (None, 'unknown/change', {'org/project': 'fallback'}, 'fallback'),
    (None, 'unknown/change', {}, None),
    (None, 'unknown/change', {'org/project': 'stranger'}, None),
])
def test_recipient_paths(harness, assignee, branch, fallback, want):
    root, _, info, options, notices, _ = harness
    info['head']['ref'] = branch
    options.update(assignee=lambda item: assignee, fallbacks=fallback,
                   jobs=[dict(name='eph-task-abcdef', reports_to='lead')])
    run(harness)
    assert [n[0] for n in notices] == ([want] if want else [])
    if not want:
        assert pe._ledger(root)[-1]['detail'] == 'owner UNKNOWN'


@pytest.mark.parametrize('when', [1, 2])
def test_superseded_head_never_delivers(harness, when):
    _, _, info, options, notices, _ = harness
    api = options['api_for'](None)
    pulls = 0

    def moved(path):
        nonlocal pulls
        if '/pulls/' in path:
            pulls += 1
            if pulls == when:
                info['head']['sha'] = 'b' * 40
        return api(path)

    options['api_for'] = lambda ev: moved
    run(harness)
    assert notices == []


def test_check_read_failure_keeps_notice(harness):
    _, _, _, options, notices, _ = harness
    api = options['api_for'](None)

    def unavailable(path, **kwargs):
        if '/status' in path:
            raise RuntimeError('unavailable')
        return api(path)

    options['api_for'] = lambda ev: unavailable
    run(harness)
    assert 'failing checks UNKNOWN' in notices[0][1]


def test_failure_retries_once_on_next_drain_even_without_event(harness):
    root, _, _, options, notices, _ = harness

    def fail(*args):
        notices.append(args)
        raise RuntimeError('inbox unavailable')

    options['deliver'] = fail
    run(harness)
    assert len(notices) == 1
    run(harness, [])
    run(harness, [])
    assert len(notices) == 2
    assert pe._ledger(root)[-1]['attempts'] == 2


def test_successful_retry_stops(harness):
    _, _, _, options, notices, _ = harness
    deliver = options['deliver']
    options['deliver'] = lambda *args: (_ for _ in ()).throw(RuntimeError('down'))
    run(harness)
    options['deliver'] = deliver
    run(harness, [])
    run(harness)
    assert len(notices) == 1


@pytest.mark.parametrize('outcome', ['admitted', 'capped'])
def test_spawn_outcome_does_not_silence_red(harness, outcome):
    root, ev, _, options, notices, _ = harness
    pe.settle(root, ev, outcome, 2, 'review cap')
    options['jobs'] = [dict(name='eph-task-123abc', reports_to='lead', request_id=ev['event_id'],
                            repo=ev['repo'], pr=7, head=HEAD, job='task', forge='forgejo')]
    run(harness)
    assert ('job eph-task-123abc' if outcome == 'admitted' else 'refused: review cap') in notices[0][1]


def test_unknown_head_suppresses_notice(harness):
    _, _, info, _, notices, _ = harness
    info['head'].pop('sha')
    run(harness)
    assert notices == []


def test_non_red_status_suppresses_notice(harness):
    _, _, _, options, notices, _ = harness
    api = options['api_for'](None)
    options['api_for'] = lambda ev: lambda path, **kwargs: (([], 0)
                                                if '/status' in path else api(path))
    run(harness)
    assert notices == []


def test_github_rollup_bounds_names_and_counts_extra(harness):
    _, ev, _, options, notices, reads = harness
    ev['forge'] = 'github'
    api = options['api_for'](None)

    def github(*args):
        if args[0] != 'graphql':
            return api(args[0])
        reads.append('graphql')
        nodes = [dict(__typename='CheckRun', name=f'check-{n}', status='COMPLETED',
                      conclusion='FAILURE') for n in range(7)]
        nodes.append(dict(__typename='StatusContext', context='status', state='FAILURE'))
        return dict(data=dict(repository=dict(object=dict(oid=HEAD, statusCheckRollup=dict(
            contexts=dict(pageInfo=dict(hasNextPage=False), nodes=nodes))))))

    options['api_for'] = lambda ev: github
    run(harness)
    assert 'check-0, check-1, check-2, check-3, check-4 +3' in notices[0][1]
    assert reads.count('graphql') == 1


def test_duplicate_events_in_one_drain(harness):
    run(harness, [harness[1], harness[1]])
    assert len(harness[4]) == 1


def test_unknown_reason_is_not_a_red_event(harness):
    harness[1]['reason'] = 'pr-blocked'
    run(harness)
    assert harness[4] == []


def test_keyed_delivery_recovers_after_receipt_write_crash(harness, monkeypatch):
    from shantytown.inbox import FilesInbox
    root, _, _, options, _, _ = harness
    box = FilesInbox(root / 'inbox')
    options['deliver'] = lambda owner, text, key: box.deliver_once(owner, text, key, frm='pr-events')
    real_open = type(root).open

    def failing_open(path, *args, **kwargs):
        if path == pe.ledger_path(root) and args == ('a',):
            raise OSError('ledger unavailable after delivery')
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(root), 'open', failing_open)
        with pytest.raises(OSError):
            run(harness)
    run(harness)
    assert len(box.unread('owner')) == 1


@pytest.mark.parametrize('state', [None, 'spawning', 'preflight-deferred'])
def test_notice_waits_for_outcome_and_uses_resolved_item(harness, state):
    root, original, _, options, notices, reads = harness
    ev = dict(original, pr=8, item=None, event_id=pe.event_id('org/project', 8, HEAD, 'task'))
    options['assignee'] = lambda item: 'lead'
    if state:
        pe.settle(root, ev, state, 1)
    notify.drain(root, [ev], **options)
    assert not notices and not reads
    pe.settle(root, dict(ev, item=original['item']), 'refused', 2, 'pool capped')
    notify.drain(root, [ev], **options)
    notify.drain(root, [ev], **options)
    assert len(notices) == 1
    assert notices[0][0] == 'lead'
    assert '| job refused: pool capped |' in notices[0][1]


@pytest.mark.parametrize('launched', [True, False])
def test_admission_ignores_unrelated_jobs_on_the_same_head(harness, launched):
    root, ev, _, options, notices, _ = harness
    pe.settle(root, ev, 'admitted', 2, 'ci-red')
    if launched:
        options['jobs'].append(dict(ev, name='eph-task-111aaa', request_id=ev['event_id']))
    options['jobs'].append(dict(ev, name='eph-task-999zzz', request_id=None))
    run(harness)
    expected = 'eph-task-111aaa' if launched else 'admitted (name UNKNOWN)'
    assert f'| job {expected} |' in notices[0][1]


def test_admission_without_job_record_is_not_a_refusal(harness):
    root, ev, _, _, notices, _ = harness
    pe.settle(root, ev, 'admitted', 2, 'ci-red')
    run(harness)
    assert '| job admitted (name UNKNOWN) |' in notices[0][1]


def _itemless(root, repo, pr, at, job='task', why=pe.ITEMLESS):
    ev = dict(event_id=pe.event_id(repo, pr, HEAD, job), repo=repo, pr=pr, head=HEAD,
              job=job, item=None, reason='ci-red')
    pe.settle(root, ev, 'refused', at, why)


def test_itemless_digest_one_line_per_repo_per_day(harness):
    root, _ev, _info, options, notices, _reads = harness
    day = 1797033600.0  # 2026-12-12T00:00:00Z
    _itemless(root, 'org/project', 7, day + 60)
    _itemless(root, 'org/project', 8, day + 120, why=pe.SHARED_CONFLICT + ' (it-1, it-2)')
    _itemless(root, 'org/project', 8, day + 130, job='review', why=pe.SHARED_UNREAD)
    _itemless(root, 'org/other', 9, day + 60)
    _itemless(root, 'org/project', 10, day - 60)          # the day before: not counted
    pe.settle(root, dict(event_id=pe.event_id('org/project', 7, HEAD, 'task'), repo='org/project',
              pr=7, head=HEAD, job='task', item=None), 'refused', day + 900, pe.ITEMLESS)  # repeat
    opts = dict(registry=options['registry'], fallbacks={'org/project': 'lead'},
                deliver=options['deliver'])
    now = day + 86400 + 3600
    notes = notify.itemless_digest(root, now, **opts)
    assert notices == [('lead', 'ITEM-LESS org/project 2026-12-12: 3 PR events got no job '
                        '(PRs #7, #8); no job record or title/body item named one work item',
                        notify.itemless_key('org/project', '2026-12-12'))]
    assert any('org/other' in n and 'owner UNKNOWN' in n for n in notes)
    # Same day again: the keyed delivery repeats the same key, never a new line.
    notify.itemless_digest(root, now + 60, **opts)
    assert {k for _o, _t, k in notices} == {notify.itemless_key('org/project', '2026-12-12')}


def test_itemless_digest_key_passes_the_inbox_key_grammar(harness):
    """A repo name holds '/', which the delivery-key grammar refuses: the
    digest went out keyed by it and every delivery failed as UNKNOWN."""
    from shantytown.inbox import validate_delivery_key
    root, _ev, _info, options, notices, _reads = harness
    day = 1797033600.0
    long_repo = 'org/' + 'r' * 100
    for repo in ('org/project', long_repo):
        _itemless(root, repo, 7, day + 60)

    def strict(owner, text, key):
        validate_delivery_key(key)
        notices.append((owner, text, key))
    notes = notify.itemless_digest(root, day + 86400 + 1, registry=options['registry'],
                                   fallbacks={'org/project': 'lead', long_repo: 'lead'},
                                   deliver=strict)
    assert not any('UNKNOWN' in n for n in notes), notes
    assert len({k for _o, _t, k in notices}) == 2
    assert notify.itemless_key('a.b/c', 'd') != notify.itemless_key('a/b.c', 'd')
    with pytest.raises(ValueError):
        validate_delivery_key('itemless:org/project:2026-12-12')


def test_itemless_digest_ignores_other_refusals_and_survives_a_broken_inbox(harness):
    root, ev, _info, options, _notices, _reads = harness  # harness refusal is 'pool capped'
    day = 1797033600.0
    _itemless(root, 'org/project', 7, day + 60)

    def broken(owner, text, key):
        raise OSError('inbox down')
    notes = notify.itemless_digest(root, day + 86400 + 1, registry=options['registry'],
                                   fallbacks={'org/project': 'lead'}, deliver=broken)
    assert notes == ['item-less digest org/project 2026-12-12: delivery UNKNOWN (inbox down)']
    assert notify.itemless_digest(root, day + 86400 * 3, registry=options['registry'],
                                  fallbacks={'org/project': 'lead'}, deliver=broken) == []


def _triage_and_task(harness):
    root, ev, _, _, _, _ = harness
    triage = dict(ev, job='triage', event_id=pe.event_id('org/project', 7, HEAD, 'triage'))
    pe.settle(root, triage, 'refused', 1, 'pool capped')
    return triage, ev


def test_one_red_head_notifies_its_owner_once_across_triage_and_task_events(harness):
    """aegis-fh6.7: the triage event notified; a later fix-task event for the SAME
    head (a different event_id) notified the owner again, up to 73 minutes later."""
    root, _, _, _, notices, _ = harness
    triage, task = _triage_and_task(harness)
    run(harness, [triage])
    run(harness, [triage, task])
    assert [n[2] for n in notices] == ['ci-red:' + triage['event_id']]
    rows = {r['event_id']: r['outcome'] for r in pe._ledger(root) if r['outcome'].startswith('notify-')}
    assert rows == {triage['event_id']: 'notify-sent', task['event_id']: 'notify-duplicate'}
    run(harness, [triage, task])
    assert len(notices) == 1


def test_unsettled_triage_does_not_claim_the_task_notice(harness):
    root, task, _, options, notices, _ = harness
    triage = dict(task, job='triage', event_id=pe.event_id('org/project', 7, HEAD, 'triage'))
    pe.settle(root, triage, 'spawning', 2)
    pe.settle(root, task, 'admitted', 3)
    options['jobs'] = [dict(task, name='eph-task-example', request_id=task['event_id'])]
    run(harness, [triage, task])
    assert len(notices) == 1
    assert '| job eph-task-example |' in notices[0][1]
    pe.settle(root, triage, 'refused', 4, 'pool capped')
    run(harness, [triage])
    assert len(notices) == 1


def test_both_events_in_one_drain_still_notify_once(harness):
    _, _, _, _, notices, _ = harness
    run(harness, list(_triage_and_task(harness)))
    assert len(notices) == 1


def test_a_failed_first_notice_does_not_silence_the_other_event(harness):
    """Only a SENT notice settles the head; a failed one must not suppress the red."""
    root, _, _, options, notices, _ = harness
    triage, task = _triage_and_task(harness)
    deliver = options['deliver']
    options['deliver'] = lambda *a: (_ for _ in ()).throw(OSError('inbox down'))
    run(harness, [triage])
    options['deliver'] = deliver
    run(harness, [task])
    assert [n[2] for n in notices] == ['ci-red:' + task['event_id']]


def test_a_new_head_on_the_same_pr_is_a_new_red(harness):
    root, ev, info, _, notices, _ = harness
    run(harness)
    new = 'b' * 40
    info['head']['sha'] = new
    later = dict(ev, head=new, event_id=pe.event_id('org/project', 7, new, 'task'))
    pe.settle(root, later, 'refused', 1, 'pool capped')
    options = harness[3]
    api = options['api_for'](None)
    rows = [dict(id=1, context='lint', status='failure', url='https://forge.example/statuses/' + new)]
    options['api_for'] = lambda e: (lambda path, **kwargs: api(path) if '/pulls/' in path else (rows, 1))
    run(harness, [later])
    assert len(notices) == 2 and all('failing lint' in n[1] for n in notices)
