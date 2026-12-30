"""Old-PR repair uses the ordinary drain and fails closed on ownership/holds."""
from forge_fixtures import GITHUB, FORGEJO
from datetime import datetime, timezone

import pytest

from shantytown import cli, ephemeral as eph, pr_events as pe, pr_triage as pt
from test_ephemeral import _st, store  # noqa: F401
from test_pr_events import _ev, _write, HEAD, NEWER, offline_source_checkout  # noqa: F401

NOW = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()


def info(**over):
    return dict(number=7, state='open', merged=False, draft=False,
                author_association='MEMBER', labels=[], body='Bead: it-1',
                created_at='2026-11-27T23:59:59Z', mergeable_state='clean',
                head=dict(sha=HEAD, ref='topic', repo=dict(full_name='o/n')),
                base=dict(ref='main', repo=dict(full_name='o/n')), **over)


def queue_answer(pr, *, queued=False, state=None, head=None):
    entry = dict(state=state) if state else None
    return dict(data=dict(repository=dict(pullRequest=dict(
        headRefOid=head or pr['head']['sha'], isInMergeQueue=queued, mergeQueueEntry=entry))))


def forge(pr, *, status='success', conclusion='success', queue=None, reads=None,
          required=None, steps=None, job=None):
    job = job if job is not None else [41]
    def gh(path, *args):
        if reads is not None:
            reads.append(path)
        if path == 'graphql':
            if isinstance(queue, Exception):
                raise queue
            return queue if queue is not None else queue_answer(pr)
        if '/pulls?' in path:
            return [pr] if '&page=1' in path else []
        if '/pulls/' in path:
            return pr
        if '/status' in path:
            return dict(state=status)
        if '/check-runs' in path:
            return dict(total_count=1, check_runs=[dict(id=job[0], name='test', head_sha=pr['head']['sha'],
                status='completed' if conclusion else 'in_progress', conclusion=conclusion)])
        if required is not None and path == 'repos/o/n/branches/main':
            return dict(name='main', protected=True,
                        protection=dict(required_status_checks=dict(contexts=list(required))))
        if required is not None and path == 'repos/o/n/rules/branches/main':
            return []
        if steps is not None and path == f'repos/o/n/actions/jobs/{job[0]}':
            return dict(id=job[0], head_sha=pr['head']['sha'], conclusion='failure', steps=[
                dict(name=name, conclusion=result) for name, result in steps])
        if '/issues/' in path and '/comments' in path:
            page = int(path.split('&page=')[1]) if '&page=' in path else 1
            return pr.get('verdict_comments', [])[(page - 1) * 100:page * 100]
        if path.startswith('repos/o/n/issues/7/events?'):
            return []               # never labelled: nothing stops the expiry clock
        raise RuntimeError('unexpected fixture endpoint: ' + path)
    return gh


@pytest.mark.parametrize('change,want', [
    ({}, 'pr-old'),
    ({'created_at': '2026-11-29T00:00:00Z', 'mergeable_state': 'dirty'}, 'pr-dirty'),
])
def test_age_or_merge_state_discovers_a_pinned_triage(change, want):
    pr = info(); pr.update(change)
    events, problems = pt.discover([_ev()], gh=forge(pr), now=NOW)
    assert problems == []
    assert [(e['job'], e['reason'], e['head'], e['item']) for e in events] == [
        ('triage', want, HEAD, 'it-1')]
    assert pe.argv(events[0])[2:4] == ['triage', '--item']


@pytest.mark.parametrize('merge_state', ['clean', 'blocked'])
@pytest.mark.parametrize('status,conclusion,want', [
    ('failure', 'success', True), ('success', 'failure', True),
    ('pending', None, False), ('success', 'success', False),
])
def test_recent_pr_needs_observed_red(merge_state, status, conclusion, want):
    pr = info(); pr.update(created_at='2026-11-28T12:00:00Z', mergeable_state=merge_state)
    events, problems = pt.discover([_ev()], gh=forge(pr, status=status, conclusion=conclusion), now=NOW)
    assert problems == []
    assert bool(events) == want


@pytest.mark.parametrize('fault', ['outside', 'fork', 'hold', 'draft', 'closed'])
def test_no_automatic_repair_of_outside_fork_held_draft_or_closed(fault):
    pr = info()
    if fault == 'outside': pr['author_association'] = 'CONTRIBUTOR'
    if fault == 'fork': pr['head']['repo']['full_name'] = 'elsewhere/n'
    if fault == 'hold': pr['labels'] = [dict(name='hold')]
    if fault == 'draft': pr['draft'] = True
    if fault == 'closed': pr['state'] = 'closed'
    assert pt.discover([_ev()], gh=forge(pr), now=NOW) == ([], [])


def test_discovery_pages_and_reports_unreadable_coverage(monkeypatch):
    monkeypatch.setattr(pt, 'PAGE_SIZE', 1)
    pr = info()
    calls = []
    def gh(path, *args):
        calls.append(path)
        return forge(pr)(path, *args)
    assert len(pt.discover([_ev()], gh=gh, now=NOW)[0]) == 1
    assert any('page=2' in p for p in calls)
    events, problems = pt.discover([_ev()], gh=lambda _: (_ for _ in ()).throw(RuntimeError('offline')), now=NOW)
    assert events == [] and 'UNKNOWN' in problems[0]
    monkeypatch.setattr(pt, 'MAX_PAGES', 1)
    assert 'page bound' in pt.discover([_ev()], gh=forge(pr), now=NOW)[1][0]


def test_drain_discovers_a_pr_without_its_own_event_once(store, tmp_path, monkeypatch):
    root, panes, launched = store
    pr = info(); pr['number'] = 8
    base_gh = forge(pr)
    monkeypatch.setattr(cli, '_gh_json', lambda p, *a: dict(state='closed') if p.endswith('/pulls/1') else base_gh(p, *a))
    # Repository coverage comes from another historical PR in the stream.
    path = _write(tmp_path / 'events', _ev(pr=1, item='it-other'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    (rec,) = eph.records(root)
    assert (rec['job'], rec['pr'], rec['head']) == ('triage', 8, HEAD)
    assert rec['publication_binding'] == dict(repo='o/n', pr=8, branch='topic', head=HEAD)
    assert len(launched) == 1
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(launched) == 1


def test_triage_takes_precedence_over_review_and_auto_merge(store, tmp_path, monkeypatch):
    root, panes, launched = store
    monkeypatch.setattr(cli, '_gh_json', forge(info()))
    path = _write(tmp_path / 'events', _ev(job='review'),
                  _ev(job='auto-merge', reason='review-satisfied'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert [r['job'] for r in eph.records(root)] == ['triage']
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(launched) == 1


@pytest.mark.parametrize('status,conclusion', [('success', 'success'), ('pending', None)])
def test_blocked_waiting_pr_still_recruits_review(store, tmp_path, monkeypatch,
                                                status, conclusion):
    from shantytown import pr_auto_merge
    monkeypatch.setattr(pr_auto_merge, 'disarm', lambda *a, **k: ('unarmed', 'verified'))
    root, panes, launched = store
    with (root / 'shantytown.toml').open('a') as f:
        f.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    pr = info()
    pr.update(created_at='2026-11-28T12:00:00Z', mergeable_state='blocked')
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, status=status, conclusion=conclusion))
    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a, **k: 'required')
    path = _write(tmp_path / 'events', _ev(job='review'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert [r['job'] for r in eph.records(root)] == ['review']
    assert len(launched) == 1


def test_forged_outside_triage_event_cannot_launch(store, tmp_path, monkeypatch):
    root, panes, launched = store
    pr = info(); pr['author_association'] = 'NONE'
    monkeypatch.setattr(cli, '_gh_json', forge(pr))
    path = _write(tmp_path / 'events', _ev(job='triage', reason='pr-old'))
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert launched == []


def test_pr_triage_can_repair_but_protected_alert_triage_cannot():
    rec = dict(name='eph-triage-abc123', job='triage', harness='codex', repo='o/n', pr=7,
               head=HEAD, item='it-1', administrator='boss', deadline=NOW, max_turns=40)
    assert 'st agent spawn --publish' in eph.prompt(rec)
    assert '"--publish"' in eph.codex_job_rules(rec, unattended=False)
    assert '("git",)' not in eph.codex_job_rules(rec, unattended=False)
    protected = dict(rec, uid_binding={'uid': 123})
    assert 'READ-ONLY ALERT TRIAGE' in eph.prompt(protected)
    assert 'st agent spawn --publish' not in eph.prompt(protected)
    assert not eph.source_job(protected)
    assert eph.codex_job_sandbox(protected, unattended=False) is None
    assert not eph.source_job(dict(rec, pr=None))


def test_repaired_clean_new_head_returns_to_review(store, tmp_path, monkeypatch):
    from shantytown import pr_auto_merge
    monkeypatch.setattr(pr_auto_merge, 'disarm', lambda *a, **k: ('unarmed', 'verified'))
    root, panes, launched = store
    with (root / 'shantytown.toml').open('a') as f:
        f.write('[ephemeral.harness_by_job]\nreview = \"claude\"\n')
    old = _ev(job='triage', reason='pr-old')
    pe.settle(root, old, 'admitted', NOW)
    pr = info(); pr['head']['sha'] = NEWER
    monkeypatch.setattr(cli, '_gh_json', forge(pr))
    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a, **k: 'required')
    path = _write(tmp_path / 'events', _ev(job='review', head=NEWER))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert [r['job'] for r in eph.records(root)] == ['review']


@pytest.mark.parametrize('fault', [None, 'outside', 'hold', 'unmerged', 'uncontained', 'moved', 'readback'])
def test_supersession_proves_replacement_and_records_reason(fault, store):
    rec = dict(job='triage', state=eph.LIVE, repo='o/n', pr=7, head=HEAD)
    pr = info()
    replacement = dict(number=8, state='closed', merged=True, merge_commit_sha=NEWER, base=pr['base'])
    if fault == 'outside': pr['author_association'] = 'NONE'
    if fault == 'hold': pr['labels'] = [dict(name='hold')]
    if fault == 'unmerged': replacement['merged'] = False
    calls, reads = [], [0]
    posted = []
    def gh(path, *args, payload=None):
        if payload is not None:
            assert '--input' in args
            posted.append(payload)
        assert args[-2:] == ('--hostname', 'github.com')
        args = args[:-2]
        calls.append((path, args))
        if path == 'repos/o/n': return dict(id=1, full_name='o/n')
        if path.endswith('/pulls/8'): return replacement
        if '/compare/' in path:
            return dict(status='ahead', merge_base_commit=dict(sha=NEWER if fault == 'uncontained' else HEAD))
        if path.endswith('/comments'): return dict(id=1)
        if args: return dict(state='closed')
        reads[0] += 1
        if fault == 'moved' and reads[0] == 2:
            return dict(pr, head=dict(pr['head'], sha=NEWER))
        if reads[0] >= 3 and fault != 'readback': return dict(pr, state='closed')
        return pr
    if fault:
        with pytest.raises(eph.Refused):
            pt.close_superseded(rec, HEAD, 8, 'covered by replacement', gh=gh,
                                checkout=cli._spawn_checkout, forge_by_repo={})
        if fault != 'readback': assert not any(args for _, args in calls)
    else:
        assert pt.close_superseded(rec, HEAD, 8, 'covered by replacement', gh=gh,
                                checkout=cli._spawn_checkout, forge_by_repo={})['verified']
        assert posted == [{'body': 'Superseded by #8: covered by replacement'}]


def test_protected_triage_cannot_close_any_pr():
    with pytest.raises(eph.Refused, match='live attended'):
        pt.close_superseded(dict(job='triage', repo='o/n', pr=7, state=eph.LIVE,
                                uid_binding={'uid': 123}), HEAD, 8, 'reason',
                            checkout=cli._spawn_checkout, forge_by_repo={},
                            gh=lambda *a: pytest.fail('protected job reached forge'))


@pytest.mark.parametrize('conclusion', ['cancelled', 'startup_failure', 'neutral', None])
def test_latest_nonfailure_never_recruits(conclusion):
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    calls = []
    def gh(path, *args):
        calls.append(path)
        if '/check-runs?' in path and 'filter=latest' not in path:
            return dict(total_count=2, check_runs=[
                dict(name='test', head_sha=HEAD, status='completed', conclusion='cancelled'),
                dict(name='test', head_sha=HEAD, status='in_progress', conclusion=None)])
        return forge(pr, conclusion=conclusion)(path, *args)
    assert pt.discover([_ev()], gh=gh, now=NOW) == ([], [])
    assert any('filter=latest' in path for path in calls)


class _Inbox:
    def __init__(self, fail=False):
        self.sent, self.fail = {}, fail

    def deliver_once(self, to, body, key, frm=None):
        if self.fail:
            raise RuntimeError('store down')
        assert self.sent.setdefault(key, (to, body, frm)) == (to, body, frm)


@pytest.mark.parametrize('conclusion', ['failure', 'timed_out', 'action_required'])
def test_a_refused_spawn_is_retried_next_drain_and_told_to_the_lead_once(
        store, tmp_path, monkeypatch, capsys, conclusion):
    """#1419: "spawn refused (review cap reached; lead intervention required)"
    ran nothing, yet was latched like a failed job for that head, and the
    lead intervention it asked for existed only as a journal line."""
    root, panes, launched = store
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, conclusion=conclusion))
    inbox = _Inbox()
    monkeypatch.setattr(cli, '_inbox', lambda a, default=None: inbox)
    path = _write(tmp_path / 'events', _ev())
    original = cli._cmd_spawn
    attempts = []
    refuse = [True]
    def spawn(ns):
        if not ns.drain_events:
            attempts.append(ns.head)
            if refuse[0]:
                print('st: refused: review cap reached; lead intervention required')
                return cli.CANNOT_TELL
        return original(ns)
    monkeypatch.setattr(cli, '_cmd_spawn', spawn)
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert attempts == [HEAD, HEAD] and launched == []
    (sent,) = inbox.sent.items()
    key, (to, body, frm) = sent
    assert key.startswith('spawn-refused:') and to == 'boss' and frm == 'pr-events'
    assert 'refused before any job ran' in body and 'o/n#7' in body
    assert 'same failing state will not be offered again' not in capsys.readouterr().err
    # Once the refusal clears, the same failing state launches its repair once.
    refuse[0] = False
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert attempts == [HEAD] * 3 and len(launched) == 1
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert attempts == [HEAD] * 3 and len(launched) == 1


def test_an_expired_spawn_refusal_is_not_offered_again(store, tmp_path, monkeypatch, capsys):
    """The retry of a refused spawn is bounded: at PENDING_TTL_S plus one
    second the event expires, and a refusal that clears later launches
    nothing for that head."""
    root, panes, launched = store
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    clock = [NOW]
    monkeypatch.setattr(cli.time, 'time', lambda: clock[0])
    monkeypatch.setattr(cli, '_gh_json', forge(pr, conclusion='failure'))
    monkeypatch.setattr(cli, '_inbox', lambda a, default=None: _Inbox())
    original = cli._cmd_spawn
    attempts, refuse = [], [True]
    def spawn(ns):
        if not ns.drain_events:
            attempts.append(ns.head)
            if refuse[0]:
                print('st: refused: review cap reached; lead intervention required')
                return cli.CANNOT_TELL
        return original(ns)
    monkeypatch.setattr(cli, '_cmd_spawn', spawn)
    path = _write(tmp_path / 'events', _ev())
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert attempts == [HEAD]
    eid = next(r['event_id'] for r in pe._ledger(root) if r.get('outcome') == 'spawn-refused')
    assert eid in pe.spawn_refusals(root)
    clock[0] = NOW + pe.PENDING_TTL_S + 1
    _st(root, '--drain-events', str(path))
    assert attempts == [HEAD, HEAD]
    assert pe.settled(root)[eid]['outcome'] == 'expired' and eid not in pe.spawn_refusals(root)
    assert 'expired' in capsys.readouterr().err
    refuse[0] = False
    clock[0] += 60
    assert _st(root, '--drain-events', str(path)) == cli.OK
    # The stream's own task event may run now; the expired triage may not.
    assert 'triage' not in [r.get('job') for r in eph.records(root)]
    assert 'already settled 1' in capsys.readouterr().out


def test_an_undelivered_refusal_notice_is_unknown_and_retried(store, tmp_path, monkeypatch, capsys):
    root, panes, launched = store
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, conclusion='failure'))
    inbox = _Inbox(fail=True)
    monkeypatch.setattr(cli, '_inbox', lambda a, default=None: inbox)
    original = cli._cmd_spawn
    monkeypatch.setattr(cli, '_cmd_spawn', lambda ns: cli.CANNOT_TELL if not ns.drain_events
                        else original(ns))
    path = _write(tmp_path / 'events', _ev())
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert 'NOT delivered' in capsys.readouterr().err
    inbox.fail = False
    assert _st(root, '--drain-events', str(path)) == cli.CANNOT_TELL
    assert len(inbox.sent) == 1


def test_a_launched_failure_is_still_attempted_once_per_failing_state(tmp_path):
    ev = _ev(job='triage', reason='ci-red')
    pe.settle(tmp_path, ev, 'spawning', 1)
    pe.settle(tmp_path, ev, 'launch-failure', 2, 'eph-triage-x: died')
    assert pe.spawn_refusals(tmp_path) == set()
    pe.settle(tmp_path, ev, 'spawning', 3)
    pe.settle(tmp_path, ev, 'spawn-refused', 4, 'pool full')
    assert pe.spawn_refusals(tmp_path) == {ev['event_id']}
    pe.settle(tmp_path, ev, 'spawning', 5)          # a crash after this intent
    assert pe.spawn_refusals(tmp_path) == set()


def test_a_refusal_latched_by_an_older_drain_is_freed(tmp_path):
    ev = _ev(job='triage', reason='ci-red')
    pe.settle(tmp_path, ev, 'spawning', 1)
    pe.settle(tmp_path, ev, 'refused', 2, 'review cap reached')
    assert pe.spawn_refusals(tmp_path) == {ev['event_id']}


def test_failing_set_identity_is_stable_and_rearms_for_different_checks():
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    names = ['test', 'lint']
    def gh(path, *args):
        if '/check-runs?' in path:
            return dict(total_count=len(names), check_runs=[dict(
                name=name, head_sha=HEAD, status='completed', conclusion='failure') for name in names])
        return forge(pr)(path, *args)
    def event():
        return pt.discover([_ev()], gh=gh, now=NOW)[0][0]
    first = event()
    names.reverse()
    assert event()['event_id'] == first['event_id']
    names.pop()
    assert event()['event_id'] != first['event_id']


def test_cancelled_rerun_and_stale_red_event_launch_nothing(store, tmp_path, monkeypatch):
    root, panes, launched = store
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, conclusion=None))
    path = _write(tmp_path / 'events', _ev(job='triage', reason='ci-red'))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert launched == []
    assert eph.records(root) == []


@pytest.mark.parametrize('failed_launch', [False, True])
def test_latest_failure_launches_once(store, tmp_path, monkeypatch, failed_launch):
    root, panes, launched = store
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, conclusion='failure'))
    path = _write(tmp_path / 'events', _ev())
    original = cli._cmd_spawn
    attempts = []
    def spawn(ns):
        if not ns.drain_events:
            attempts.append(ns.head)
            out = original(ns)
            return cli.CANNOT_TELL if failed_launch else out
        return original(ns)
    monkeypatch.setattr(cli, '_cmd_spawn', spawn)
    assert _st(root, '--drain-events', str(path)) == (cli.CANNOT_TELL if failed_launch else cli.OK)
    assert len(launched) == 1
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert attempts == [HEAD]
    assert len(launched) == 1


@pytest.mark.parametrize('change', [dict(head_sha=NEWER), dict(status='in_progress')])
def test_failure_requires_completed_current_head(change):
    pr = info(); pr['created_at'] = '2026-11-28T12:00:00Z'
    def gh(path, *args):
        data = forge(pr, conclusion="failure")(path, *args)
        if '/check-runs?' in path:
            data['check_runs'][0].update(change)
        return data
    assert pt.discover([_ev()], gh=gh, now=NOW) == ([], [])


@pytest.mark.parametrize("reason", ["pr-old", "pr-dirty", "ci-red"])
@pytest.mark.parametrize("verdict", ["blocked", "done"])
@pytest.mark.parametrize("blocker", ["hold", "transport"])
@pytest.mark.parametrize("launch_delay", [0, 180])
def test_blocked_triage_reoffers_same_head_after_hold_clears(store, tmp_path, monkeypatch, reason, verdict, blocker, launch_delay):
    root, panes, launched = store
    clock = [NOW]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    pr = info()
    if reason == "pr-dirty":
        pr["mergeable_state"] = "dirty"
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure" if reason == "ci-red" else "success"))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    (job,) = eph.records(root)
    clock[0] += launch_delay
    job["spawned_at"] = clock[0]
    eph.write(root, job)
    # A live repair must never recruit a duplicate.
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1
    job.update(state=eph.DONE, result=dict(verdict=verdict))
    eph.write(root, job)
    clock[0] += 10
    if blocker == "hold":
        pr["labels"] = [dict(name="hold")]
    else:
        def unavailable(*args):
            raise OSError("transport UNKNOWN")
        monkeypatch.setattr(cli, "_gh_json", unavailable)
    assert _st(root, "--drain-events", str(path)) == (cli.OK if blocker == "hold" else cli.CANNOT_TELL)
    assert len(launched) == 1
    pr["labels"] = []
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure" if reason == "ci-red" else "success"))
    clock[0] += 10
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == (2 if verdict == "blocked" else 1)
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == (2 if verdict == "blocked" else 1)


@pytest.mark.parametrize("state,verdict", [(eph.LIVE, "blocked"), (eph.ENDING, "blocked"),
                                           (eph.DONE, "done"), (eph.DONE, None)])
def test_triage_retry_needs_explicit_blocked_and_teardown(tmp_path, state, verdict):
    event = _ev(job="triage", reason="pr-old")
    pe.settle(tmp_path, event, "spawning", 10)
    pe.settle(tmp_path, event, "admitted", 12)
    job = dict(job="triage", repo="o/n", pr=7, head=HEAD, spawned_at=11,
               state=state, result=dict(verdict=verdict))
    assert pe.blocked_triages(tmp_path, [job]) == set()
    job.update(state=eph.DONE, result=dict(verdict="blocked"))
    assert pe.blocked_triages(tmp_path, [job]) == {event["event_id"]}
    pe.settle(tmp_path, event, "spawning", 20)
    pe.settle(tmp_path, event, "admitted", 22)
    assert pe.blocked_triages(tmp_path, [job]) == set()


@pytest.mark.parametrize("reason", ["pr-old", "pr-dirty", "ci-red"])
def test_fourth_blocked_triage_settles_head_at_retry_cap(store, tmp_path, monkeypatch, reason):
    root, panes, launched = store
    clock = [NOW]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    pr = info()
    if reason == "pr-dirty":
        pr["mergeable_state"] = "dirty"
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure" if reason == "ci-red" else "success"))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    for attempt in range(4):
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(launched) == attempt + 1
        job = max(eph.records(root), key=lambda j: j["spawned_at"])
        job.update(state=eph.DONE, result=dict(verdict="blocked"))
        eph.write(root, job)
        clock[0] += 10
    for _ in range(2):
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(launched) == 4
    capped = [r for r in pe.settled(root).values() if r["outcome"] == "capped"]
    assert len(capped) == 1
    assert capped[0]["detail"] == "retry cap reached"


def test_blocked_triage_cap_is_per_head_and_counts_only_finished_blocked_jobs():
    def job(**over):
        return dict(dict(job="triage", repo="o/n", pr=7, head=HEAD,
                         state=eph.DONE, result=dict(verdict="blocked")), **over)
    jobs = [job(reason=reason) for reason in ("pr-old", "pr-dirty", "ci-red")]
    jobs += [job(head=NEWER), job(pr=8), job(repo="other/repo"),
             job(state=eph.ENDING), job(result=dict(verdict="done")), job(job="review")]
    assert pe.blocked_triage_caps(jobs) == set()
    jobs.append(job(reason="ci-red", failing=["new-check"]))
    assert pe.blocked_triage_caps(jobs) == {("o/n", 7, HEAD)}


@pytest.mark.parametrize("verdict,cause", [("failed", "timeout"), (None, "timeout"),
                                           ("failed", "report"), ("failed", "failed")])
def test_failed_triage_reoffers_after_fresh_discovery(store, tmp_path, monkeypatch, verdict, cause):
    root, panes, launched = store
    clock = [NOW]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])
    monkeypatch.setattr(cli, "_gh_json", forge(info()))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    for attempt, result in enumerate([(verdict, cause), ("blocked", "report"),
                                      ("failed", "timeout"), ("blocked", "report")]):
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(launched) == attempt + 1
        job = max(eph.records(root), key=lambda j: j["spawned_at"])
        # Neither a live job nor a result awaiting teardown can re-offer.
        for state in (eph.LIVE, eph.ENDING):
            job.update(state=state, result=dict(verdict=result[0], cause=result[1]))
            eph.write(root, job)
            count = len(launched)
            assert _st(root, "--drain-events", str(path)) == cli.OK
            assert len(launched) == count
        job.update(state=eph.DONE)
        eph.write(root, job)
        clock[0] += 10
    assert len(launched) == 4
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 4
    assert any(r.get("detail") == "retry cap reached" for r in pe.settled(root).values())


@pytest.mark.parametrize("verdict,cause", [("diagnosed", "timeout"), ("done", "timeout"),
    (None, "report"), ("failed", "launch refused"), ("failed", "launch failed"),
    ("failed", "launch requeued")])
def test_success_and_launch_handling_do_not_reoffer(tmp_path, verdict, cause):
    event = _ev(job="triage", reason="pr-old")
    pe.settle(tmp_path, event, "spawning", 10)
    pe.settle(tmp_path, event, "admitted", 12)
    job = dict(job="triage", repo="o/n", pr=7, head=HEAD, spawned_at=11,
               state=eph.DONE, result=dict(verdict=verdict, cause=cause))
    assert pe.blocked_triages(tmp_path, [job]) == set()
    assert pe.blocked_triage_caps([job] * 4) == set()


def test_slow_blocked_attempts_match_until_next_spawn(tmp_path):
    event = _ev(job="triage", reason="pr-old")
    jobs = []
    for start in (10, 300):
        pe.settle(tmp_path, event, "spawning", start)
        pe.settle(tmp_path, event, "admitted", start + 2)
        assert pe.blocked_triages(tmp_path, jobs) == set()
        job = dict(job="triage", repo="o/n", pr=7, head=HEAD,
                   spawned_at=start + 180, state=eph.LIVE,
                   result=dict(verdict="blocked"))
        jobs.append(job)
        for state in (eph.LIVE, eph.ENDING):
            job["state"] = state
            assert pe.blocked_triages(tmp_path, jobs) == set()
        job["state"] = eph.DONE
        assert pe.blocked_triages(tmp_path, jobs) == {event["event_id"]}
    job["result"] = dict(verdict="done")
    assert pe.blocked_triages(tmp_path, jobs) == set()


@pytest.mark.parametrize("next_spawn", [190, 191])
def test_triage_attempt_window_excludes_next_check_set(tmp_path, next_spawn):
    old = _ev(job="triage", reason="pr-old")
    new = _ev(job="triage", reason="ci-red",
              event_id=pe.triage_id("o/n", 7, HEAD, ["test"]))
    assert old["event_id"] != new["event_id"]
    pe.settle(tmp_path, old, "spawning", 10)
    pe.settle(tmp_path, old, "admitted", 12)
    pe.settle(tmp_path, new, "spawning", next_spawn)
    pe.settle(tmp_path, new, "admitted", next_spawn + 2)
    job = dict(job="triage", repo="o/n", pr=7, head=HEAD,
               spawned_at=190, state=eph.DONE, result=dict(verdict="blocked"))
    expected = new if next_spawn == 190 else old
    assert pe.blocked_triages(tmp_path, [job]) == {expected["event_id"]}


@pytest.mark.parametrize('summary', ['public publication refused: commit 1: configured-tracker-id',
                                    'policy refusal', 'startup delivery failed'])
def test_terminal_refusal_survives_later_startup_retry(tmp_path, summary):
    event = _ev(job='triage', reason='pr-old')
    pe.settle(tmp_path, event, 'spawning', 10)
    pe.settle(tmp_path, event, 'admitted', 12)
    job = dict(job='triage', repo='o/n', pr=7, head=HEAD, spawned_at=11,
               state=eph.DONE, result=dict(verdict='blocked', summary=summary))
    retry = dict(job, spawned_at=15, result=dict(verdict='failed', cause='timeout'))
    assert pe.blocked_triages(tmp_path, [job, retry]) == set()
    job['head'] = NEWER
    assert pe.blocked_triages(tmp_path, [job, retry]) == {event['event_id']}


def test_terminal_refusal_blocks_new_check_set_at_same_head(store, tmp_path, monkeypatch):
    root, panes, launched = store
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(info(), conclusion='failure'))
    pe.settle(root, _ev(), 'admitted', NOW)
    path = _write(tmp_path / 'events', _ev())
    assert _st(root, '--drain-events', str(path)) == cli.OK
    (job,) = eph.records(root)
    job.update(state=eph.DONE, publication_refusal='public publication refused')
    eph.write(root, job)
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert len(launched) == 1
    assert any(r.get('detail') == 'terminal refusal at this head' for r in pe.settled(root).values())


@pytest.mark.parametrize('state', sorted(pt.QUEUED))
def test_a_pr_in_the_merge_queue_recruits_no_triage_and_says_so(state, capsys):
    pr = info()
    gh = forge(pr, queue=queue_answer(pr, queued=True, state=state))
    events, problems = pt.discover([_ev()], gh=gh, now=NOW)
    assert (events, problems) == ([], [])
    assert f'skip triage o/n#7@{HEAD[:8]} (pr-old): in merge queue ({state})' in capsys.readouterr().err


def test_an_ejected_queue_entry_is_repair_work_again():
    pr = info()
    gh = forge(pr, queue=queue_answer(pr, queued=True, state='UNMERGEABLE'))
    events, problems = pt.discover([_ev()], gh=gh, now=NOW)
    assert problems == []
    assert [e['reason'] for e in events] == ['pr-old']


@pytest.mark.parametrize('queue', [
    RuntimeError('gh api graphql failed: rate limited'),
    dict(data=dict(repository=dict(pullRequest=None))),
    'moved-head',
    'no-entry-state',
])
def test_an_unproved_queue_state_is_unknown_and_recruits_nothing(queue):
    pr = info()
    if queue == 'moved-head':
        queue = queue_answer(pr, queued=False, head='f' * 40)
    elif queue == 'no-entry-state':
        queue = queue_answer(pr, queued=True)
    events, problems = pt.discover([_ev()], gh=forge(pr, queue=queue), now=NOW)
    assert events == []
    assert len(problems) == 1 and 'merge-queue state UNKNOWN' in problems[0]


def test_a_pr_with_no_repair_reason_never_reads_the_queue():
    pr = info(); pr.update(created_at='2026-11-28T12:00:00Z')
    reads = []
    events, problems = pt.discover([_ev()], gh=forge(pr, reads=reads), now=NOW)
    assert (events, problems) == ([], [])
    assert 'graphql' not in reads


_budgeted_gh = cli._gh_json


def _budgeted_ci_drain(tmp_path, monkeypatch, comments=None):
    pr = info(verdict_comments=comments or [])
    pr["created_at"] = "2026-11-28T12:00:00Z"
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    gh = forge(pr, conclusion="failure")
    def request(path, *args):
        if path == "rate_limit":
            return {"resources": {"core": {"remaining": 5000}}}
        return gh(path, *args)

    monkeypatch.setattr(cli, "_gh_json", _budgeted_gh)
    monkeypatch.setattr(cli, "_gh_request", request)
    path = _write(tmp_path / "events", _ev())
    return ("--drain-events", str(path), "--github-rest-budget")


# aegis-87h added one counted read (the PR's verdict comments, for the hold
# check) between the PR re-read and publication, so each later stage is +1.
@pytest.mark.parametrize("limit", ["6", "7", "8", "9"], ids=["pr", "verdicts", "publication", "binding"])
def test_budget_defers_ci_preflight_without_consuming_attempt(store, tmp_path, monkeypatch, limit):
    root, _, launched = store
    args = _budgeted_ci_drain(tmp_path, monkeypatch)
    assert _st(root, *args, limit, "1000") == cli.CANNOT_TELL
    assert not eph.live(root) and not eph.tickets(root)
    assert not launched and not pe.attempted(root) and not pe.first_refused(root)
    assert not eph.records(root)
    for _ in range(2):
        assert _st(root, *args, "200", "1000") == cli.OK
        assert len(launched) == 1


@pytest.mark.parametrize("fault", ["replaced", "refused", "not-removed", "io-error"])
def test_binding_stop_needs_proven_reservation_release(store, tmp_path, monkeypatch, fault):
    root, _, launched = store
    args = _budgeted_ci_drain(tmp_path, monkeypatch)
    if fault == "replaced":
        original = cli._spawn_task_publication_binding

        def replace(rec, **kwargs):
            with eph.lock(root):
                saved = eph.read(root, rec["name"])
                eph.write(root, dict(saved, request_id="other-attempt"))
            return original(rec, **kwargs)

        monkeypatch.setattr(cli, "_spawn_task_publication_binding", replace)
    else:
        def unreserve(root, name):
            if fault == "io-error":
                raise OSError("ledger unavailable")
            return fault == "not-removed"

        monkeypatch.setattr(eph, "unreserve", unreserve)

    assert _st(root, *args, "9", "1000") == cli.CANNOT_TELL   # binding stage (see above)
    assert pe.attempted(root) and not pe.first_refused(root)
    pending, = eph.live(root)
    if fault == "replaced":
        assert pending["request_id"] == "other-attempt"
    assert _st(root, *args, "200", "1000") == cli.OK
    assert eph.live(root) == [pending] and not launched and not eph.tickets(root)


def test_deferred_retry_preserves_prior_and_indeterminate_intents(tmp_path):
    ev = _ev(job="triage", reason="ci-red")
    pe.settle(tmp_path, ev, "spawning", 1)
    pe.settle(tmp_path, ev, "spawning", 2)
    pe.settle(tmp_path, ev, "preflight-deferred", 3)
    assert pe.attempted(tmp_path) == {ev["event_id"]: 1}
    pe.settle(tmp_path, ev, "spawning", 4)
    assert pe.attempted(tmp_path) == {ev["event_id"]: 4}


@pytest.mark.parametrize("hold,reason", [("armed", "ci-red"), ("approved", "ci-red"),
                                         ("approved", "pr-dirty"), ("armed", "pr-old")])
def test_discovered_triage_is_held_on_an_armed_or_approved_pr(store, tmp_path, monkeypatch, capsys, hold, reason):
    """aegis-87h: #1332 was armed when a ci-red triage pushed a docs commit
    onto it, which disarmed it and cancelled its CI."""
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info()
    if reason == "pr-dirty":
        pr["mergeable_state"] = "dirty"
    if hold == "armed":
        pr["auto_merge"] = {"merge_method": "squash"}
    else:
        pr["verdict_comments"] = [{"author_association": "MEMBER", "created_at": "t",
                                   "body": f"APPROVE at head {HEAD}\n\nok"}]
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure" if reason == "ci-red" else "success",
                                               required=["other"]))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    out = capsys.readouterr().out
    assert launched == [] and eph.records(root) == [] and eph.tickets(root) == []
    assert "held 1" in out and "no triage job launched" in out
    held = [r for r in pe.settled(root).values() if r.get("outcome") == "held"]
    assert len(held) == 1 and held[0]["job"] == "triage"
    # Same head next drain: settled, no relaunch.
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert launched == []


@pytest.mark.parametrize("required,launches", [(["test"], True), (["other"], False)])
def test_armed_pr_red_on_a_required_check_recruits_triage(
        store, tmp_path, monkeypatch, capsys, required, launches):
    """#1419: armed auto-merge held every repair while required checks were
    red. Auto-merge can never fire on red, so arming deadlocked the PR."""
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(auto_merge={"merge_method": "squash"})
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure", required=required))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == int(launches)
    out = capsys.readouterr().out
    assert ("no triage job launched" in out) == (not launches)
    if launches:
        assert "auto-merge cannot fire" in out


def test_armed_pr_with_pending_checks_is_still_held(store, tmp_path, monkeypatch):
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(auto_merge={"merge_method": "squash"})
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion=None, required=["test"]))
    pe.settle(root, _ev(), "admitted", NOW)
    assert _st(root, "--drain-events", str(_write(tmp_path / "events", _ev()))) == cli.OK
    assert launched == []
    assert any(r.get("outcome") == "held" for r in pe.settled(root).values())


def test_armed_pr_with_a_base_conflict_recruits_triage_once(store, tmp_path, monkeypatch, capsys):
    """Auto-merge cannot fire on a conflict either: an armed PR sat 43 hours
    conflicting while every repair was held."""
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(auto_merge={"merge_method": "squash"}, mergeable=False)
    pr["mergeable_state"] = "dirty"
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion=None))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    for _ in range(2):
        assert _st(root, "--drain-events", str(path)) == cli.OK
        assert len(launched) == 1
    assert "conflicting with its base; auto-merge cannot fire" in capsys.readouterr().out


def test_armed_pr_with_unreadable_required_checks_is_pending_not_launched(store, tmp_path, monkeypatch):
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(auto_merge={"merge_method": "squash"})
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure"))
    pe.settle(root, _ev(), "admitted", NOW)
    assert _st(root, "--drain-events", str(_write(tmp_path / "events", _ev()))) == cli.CANNOT_TELL
    assert launched == [] and not any(
        r.get("outcome") == "held" for r in pe.settled(root).values())


TITLE_FAIL = [("Set up job", "success"), ("Conventional squash title", "failure"), ("Install", "skipped")]


@pytest.mark.parametrize("title,steps,fixed", [
    ("fix(ranking): exclude closed leaves", TITLE_FAIL, True),
    ("Exclude closed leaves", TITLE_FAIL, False),           # the title still fails: retitle
    ("fix(ranking): exclude closed leaves", [("Conventional squash title", "success"),
                                              ("Test", "failure")], False),
])
def test_a_title_only_failure_with_a_fixed_title_settles_with_no_notice_and_no_rerun(
        store, tmp_path, monkeypatch, capsys, title, steps, fixed):
    """#1419 went red on "Conventional squash title" against its title before
    the retitle; a title edit does not re-run the step, and rerunning the job
    replays the old title and fails again under a NEW job id. The second
    drain sees that new id: no rerun, no loop. Nothing needs a decision, so
    no lead is told to watch CI re-run."""
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(title=title)
    job = [41]
    reads = []
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure", steps=steps, job=job,
                                               reads=reads))
    inbox = _Inbox()
    monkeypatch.setattr(cli, "_inbox", lambda a, default=None: inbox)
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    job[0] = 4242                                   # what a rerun of the job would leave
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert not any("rerun" in path for path in reads)
    outcomes = [r.get("outcome") for r in pe._ledger(root)]
    if fixed:
        assert launched == [] and eph.records(root) == []
        assert outcomes.count(pe.TITLE_FIXED) == 1 and inbox.sent == {}
    else:
        assert inbox.sent == {} and len(launched) == 1 and pe.TITLE_FIXED not in outcomes


def test_a_real_failure_after_a_title_fixed_settlement_recruits_one_triage(
        store, tmp_path, monkeypatch, capsys):
    """The settlement is keyed by failing check names, and the title step runs
    first, so the tests behind it never ran. The edited/synchronize run then
    fails a real test in the same job: the same event id. Settled for good,
    that head stayed red with no fixer; it must reopen and recruit once."""
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(title="fix(ranking): exclude closed leaves")
    job, steps = [41], list(TITLE_FAIL)
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure", steps=steps, job=job))
    inbox = _Inbox()
    monkeypatch.setattr(cli, "_inbox", lambda a, default=None: inbox)
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert launched == [] and inbox.sent == {}
    job[0] = 4242
    steps[:] = [("Conventional squash title", "success"), ("Test", "failure")]
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1 and "reopened triage o/n#7" in capsys.readouterr().out
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1 and inbox.sent == {}


def test_an_unreadable_title_fixed_recheck_keeps_the_settlement(store, tmp_path, monkeypatch):
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info(title="fix(ranking): exclude closed leaves")
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure", steps=TITLE_FAIL))
    monkeypatch.setattr(cli, "_inbox", lambda a, default=None: _Inbox())
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure"))  # the job read now fails
    assert _st(root, "--drain-events", str(path)) == cli.CANNOT_TELL
    assert launched == []


@pytest.mark.parametrize("second,same", [
    ("review cap reached (4/4 rounds); retry after 06:12", True),
    ("governor hold: weekly budget", False),
])
def test_a_refusal_notice_is_keyed_by_refusal_class(second, same):
    ev = _ev(job="triage", reason="ci-red")
    first = pe.refusal_notice(ev, "o/n#7", "review cap reached (3/3 rounds); retry after 05:47")
    # deliver_once binds the body to the key: equal keys need equal bodies.
    assert (first == pe.refusal_notice(ev, "o/n#7", second)) is same
    assert (first[0] == pe.refusal_notice(ev, "o/n#7", second)[0]) is same


def test_discovered_triage_still_launches_without_a_hold(store, tmp_path, monkeypatch):
    root, _, launched = store
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    pr = info()
    pr["verdict_comments"] = [{"author_association": "MEMBER", "created_at": "t",
                               "body": "APPROVE at head " + "b" * 40}]      # an older head
    monkeypatch.setattr(cli, "_gh_json", forge(pr, conclusion="failure"))
    pe.settle(root, _ev(), "admitted", NOW)
    path = _write(tmp_path / "events", _ev())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1


@pytest.mark.parametrize("withdraw", [False, True])
def test_second_page_verdict_controls_triage(store, tmp_path, monkeypatch, withdraw):
    root, _, launched = store
    approval = {"author_association": "MEMBER", "body": f"APPROVE at head {HEAD}"}
    changes = {"author_association": "MEMBER", "body": f"REQUEST CHANGES at head {HEAD}"}
    comments = [{}] * 99 + ([approval, changes] if withdraw else [{}, approval])
    args = _budgeted_ci_drain(tmp_path, monkeypatch, comments)

    # The first page alone would give the opposite decision in both cases.
    assert _st(root, *args, "7", "1000") == cli.CANNOT_TELL
    assert not launched and not pe.attempted(root) and not pe.settled(root)
    assert _st(root, *args, "200", "1000") == cli.OK
    assert len(launched) == int(withdraw)
    assert any(r["outcome"] == "held" for r in pe.settled(root).values()) == (not withdraw)


@pytest.mark.parametrize('kind', ['forgejo', 'github'])
@pytest.mark.parametrize('fault', [None, 'signed', 'unmerged', 'missing-sha', 'uncontained', 'hold',
                                   'moved', 'config', 'identity', 'base', 'unknown',
                                   'retarget', 'job', 'no-origin', 'missing-labels'])
def test_close_superseded_cli(store, monkeypatch, tmp_path, kind, fault, request):
    import subprocess
    from shantytown import actor_identity, pr_preflight

    signed = None
    if fault == "signed":
        # Keep the CLI's attested triage actor when installing the fake renderer.
        actor = actor_identity.authenticated_actor
        signed = request.getfixturevalue("publication_tool")
        monkeypatch.setattr(actor_identity, "authenticated_actor", actor)
        fault = None

    root, panes, _ = store
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    host = 'forge.example' if kind == FORGEJO else 'github.com'
    subprocess.run(['git', '-C', str(cli._resolve_repo('n')), 'remote', 'set-url',
                    'origin', f'https://{host}/o/n.git'], check=True)
    if fault == 'no-origin':
        subprocess.run(['git', '-C', str(cli._resolve_repo('n')), 'remote', 'remove', 'origin'],
                       check=True)
    with (root / 'shantytown.toml').open('a') as config:
        configured = ('github' if kind == FORGEJO else 'forgejo') if fault == 'config' else kind
        config.write(f'[ephemeral.forge_by_repo]\n"o/n" = "{configured}"\n')
    panes.verified_actor = 'eph-triage-abc123'
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **kw: panes.verified_actor)
    rec = dict(name=panes.verified_actor, job='triage', state=eph.LIVE, repo='o/n', pr=7, head=HEAD, forge=kind)
    if fault is None:
        eph.write(root, rec)
    if fault == 'job':
        rec['forge'] = 'github' if kind == FORGEJO else 'forgejo'
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    pr = info()
    if fault == 'missing-labels':
        del pr['labels']
    if kind == FORGEJO:
        del pr['author_association']
    if fault == 'hold':
        pr['labels'] = [{'name': 'hold'}]
    writes = []
    reads = []

    def request(path, method, body):
        assert fault not in ('config', 'job', 'no-origin')
        if method != 'GET':
            writes.append((path, method, body))
            return {'id': 1}
        reads.append(path)
        if path == 'repos/o/n':
            return dict(id=1, full_name='other/n' if fault == 'identity' else 'o/n')
        if path == 'repos/o/n/pulls/7':
            if fault == 'retarget' and reads.count(path) == 2:
                return dict(pr, base=dict(pr['base'], ref='dev'))
            if fault == 'moved' and reads.count(path) == 2:
                return dict(pr, head=dict(pr['head'], sha=NEWER))
            return dict(pr, state='closed') if writes else pr
        if path == 'repos/o/n/pulls/8':
            return dict(number=8, state='closed', merged=fault != 'unmerged',
                        merge_commit_sha=None if fault == 'missing-sha' else NEWER,
                        base=dict(pr['base'], ref='dev') if fault == 'base' else pr['base'])
        if fault == 'unknown':
            raise RuntimeError('offline')
        if kind == GITHUB:
            assert path == f'repos/o/n/compare/{HEAD}...{NEWER}'
            return dict(status='ahead', merge_base_commit=dict(
                sha=NEWER if fault == 'uncontained' else HEAD))
        middle = 'd' * 40
        if path == f'repos/o/n/git/commits/{NEWER}':
            return dict(sha=NEWER, parents=[dict(sha=middle)])
        assert path == f'repos/o/n/git/commits/{middle}'
        return dict(sha=middle, parents=[] if fault == 'uncontained' else [dict(sha=HEAD)])

    def github(path, *args, payload=None):
        assert kind == GITHUB, 'wrong forge'
        assert args[-2:] == ('--hostname', 'github.com')
        args = args[:-2]
        return request(path, args[1] if args else 'GET',
                       payload or (dict([args[3].split('=', 1)]) if args else None))

    def forgejo(api, path, body=None, *, method=None):
        assert kind == FORGEJO and api.base == 'https://forge.example'
        return request(path, method or ('POST' if body else 'GET'), body)

    monkeypatch.setattr(cli, '_gh_json', github)
    monkeypatch.setattr(pr_preflight.ForgejoAPI, '__call__', forgejo)
    result = _st(root, '--close-superseded', '8', '--head', HEAD, '--summary', 'covered')
    if fault:
        assert result != cli.OK
        assert writes == []
    else:
        assert result == cli.OK
        body = 'Superseded by #8: covered'
        if signed is not None and kind == GITHUB:
            publication, = signed
            assert publication['agent'] == rec['name'] and publication['body'] == body
            body += '\n\n-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `eph-triage-abc123`'
        elif signed is not None:
            assert signed == []
        assert writes == [('repos/o/n/issues/7/comments', 'POST', {'body': body}),
                          ('repos/o/n/pulls/7', 'PATCH', {'state': 'closed'})]
        assert reads.count('repos/o/n/pulls/7') == 3
