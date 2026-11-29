"""Old-PR repair uses the ordinary drain and fails closed on ownership/holds."""
from datetime import datetime, timezone

import pytest

from shantytown import cli, ephemeral as eph, pr_events as pe, pr_triage as pt
from test_ephemeral import _st, store  # noqa: F401
from test_pr_events import _ev, _write, HEAD, NEWER

NOW = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()


def info(**over):
    return dict(number=7, state='open', merged=False, draft=False,
                author_association='MEMBER', labels=[], body='Bead: it-1',
                created_at='2026-11-27T23:59:59Z', mergeable_state='clean',
                head=dict(sha=HEAD, ref='topic', repo=dict(full_name='o/n')),
                base=dict(ref='main', repo=dict(full_name='o/n')), **over)


def forge(pr, *, status='success', conclusion='success'):
    def gh(path):
        if '/pulls?' in path:
            return [pr] if '&page=1' in path else []
        if '/pulls/' in path:
            return pr
        if '/status' in path:
            return dict(state=status)
        if '/check-runs' in path:
            return dict(total_count=1, check_runs=[dict(conclusion=conclusion)])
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
    def gh(path):
        calls.append(path)
        return forge(pr)(path)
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
    monkeypatch.setattr(cli, '_gh_json', lambda p: dict(state='closed') if p.endswith('/pulls/1') else base_gh(p))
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
    root, panes, launched = store
    with (root / 'shantytown.toml').open('a') as f:
        f.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    pr = info()
    pr.update(created_at='2026-11-28T12:00:00Z', mergeable_state='blocked')
    monkeypatch.setattr(cli.time, 'time', lambda: NOW)
    monkeypatch.setattr(cli, '_gh_json', forge(pr, status=status, conclusion=conclusion))
    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a: 'required')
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
    root, panes, launched = store
    with (root / 'shantytown.toml').open('a') as f:
        f.write('[ephemeral.harness_by_job]\nreview = \"claude\"\n')
    old = _ev(job='triage', reason='pr-old')
    pe.settle(root, old, 'admitted', NOW)
    pr = info(); pr['head']['sha'] = NEWER
    monkeypatch.setattr(cli, '_gh_json', forge(pr))
    monkeypatch.setattr(cli, '_spawn_review_mode', lambda *a: 'required')
    path = _write(tmp_path / 'events', _ev(job='review', head=NEWER))
    assert _st(root, '--drain-events', str(path)) == cli.OK
    assert [r['job'] for r in eph.records(root)] == ['review']


@pytest.mark.parametrize('fault', [None, 'outside', 'hold', 'unmerged', 'uncontained', 'moved', 'readback'])
def test_supersession_proves_replacement_and_records_reason(fault):
    rec = dict(job='triage', state=eph.LIVE, repo='o/n', pr=7, head=HEAD)
    pr = info()
    replacement = dict(merged=True, merge_commit_sha=NEWER, base=pr['base'])
    if fault == 'outside': pr['author_association'] = 'NONE'
    if fault == 'hold': pr['labels'] = [dict(name='hold')]
    if fault == 'unmerged': replacement['merged'] = False
    calls, reads = [], [0]
    def gh(path, *args):
        calls.append((path, args))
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
            pt.close_superseded(rec, HEAD, 8, 'covered by replacement', gh=gh)
        if fault != 'readback': assert not any(args for _, args in calls)
    else:
        assert pt.close_superseded(rec, HEAD, 8, 'covered by replacement', gh=gh)['verified']
        assert any('body=Superseded by #8: covered by replacement' in args for _, args in calls)


def test_protected_triage_cannot_close_any_pr():
    with pytest.raises(eph.Refused, match='live attended'):
        pt.close_superseded(dict(job='triage', repo='o/n', pr=7, state=eph.LIVE,
                                uid_binding={'uid': 123}), HEAD, 8, 'reason',
                            gh=lambda *a: pytest.fail('protected job reached forge'))
