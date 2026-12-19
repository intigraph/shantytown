from datetime import datetime,timezone
from types import SimpleNamespace

import pytest

from shantytown import ranking_check as ranking
from shantytown.answer import Answer
from shantytown.protocols import Agent


def work(ident,priority=1,**extra):
    return {"id":ident,"title":ident,"status":"open","priority":priority,"labels":[],**extra}


def test_digest_names_every_live_lower_plate_and_every_unowned_p0_without_mutation():
    cards=[Agent(name=n,pane=n) for n in ("a","b","down")]
    rows=[work("a-active",2,assignee="a",status="in_progress"),
          work("a-open",0,assignee="a"),work("b-active",1,assignee="b",status="in_progress"),
          work("down-active",3,assignee="down",status="in_progress"),work("urgent",0),
          work("p0-wait",0,status="deferred"),work("owned",0,assignee="other"),
          work("message",0,title="inbox: message")]
    before=repr(rows)
    text,actionable=ranking.digest([rows[4],rows[6]],rows,cards,{"a","b"},counts="P0 created 4, closed 2")
    assert "a: a-active P2" in text and "b: b-active P1" in text
    assert "down:" not in text and "2 P0 active" in text
    assert "p0-wait P0 (not READY)" in text and "urgent P0" in text
    assert "< 1 unowned P0 READY" in text and "READY owned" not in text
    assert actionable and repr(rows)==before
    assert "no auto-reassignment" in text


def test_equal_priority_and_owned_waiters_never_invent_priority_violation():
    rows=[work("held",0,assignee="a",status="in_progress"),work("same",0),work("owned",0,assignee="b")]
    text,_=ranking.digest(rows[1:],rows,[Agent(name="a")],{"a"},counts="counts")
    assert "no proven live-agent priority mismatch" in text


@pytest.mark.parametrize("change", [
    {"title": "ASK operator: choose an account"},
    {"labels": ["needs-operator"]}, {"labels": ["desk"]},
    {"labels": ["decision-needed"]}, {"labels": ["blocked:bead"]},
    {"labels": ["blocked:external"]}, {"labels": ["parked:by-design"]},
])
def test_ranking_only_compares_feedable_unowned_work(change):
    held = work("held", 2, assignee="worker", status="in_progress")
    gated = work("gated", **change)
    cards = [Agent(name="worker")]
    text, page = ranking.digest([gated], [held, gated], cards, {"worker"}, counts="counts")
    assert "no proven live-agent priority mismatch" in text
    assert "unowned: 0 READY" in text and not page
    # Excluding a human decision must not suppress a real priority mismatch.
    real = work("real")
    text, page = ranking.digest([gated, real], [held, gated, real], cards,
                                {"worker"}, counts="counts")
    assert "worker: held P2 < 1 unowned P1 READY" in text
    assert "real P1" in text and "gated P1" not in text and not page


def controls():
    return [{"metric":"coverage","value":1},{"metric":"aggregation_control","value":1}]


def test_counts_reconcile_work_separately_from_inbox_and_disclose_calendar_window():
    rows=controls()+[
        {"metric":"created","priority":"0","kind":"work","value":5,"day":"2026-10-25"},
        {"metric":"created","priority":"0","kind":"inbox","value":20,"day":"2026-10-25"},
        {"metric":"created_total","value":25},
        {"metric":"closed","priority":"0","kind":"work","value":3,"day":"2026-10-20"},
        {"metric":"closed_total","value":3}]
    calls=[]
    def reader(root,name,params,**kw):calls.append(params);return rows
    text=ranking.cohorts(None,now=datetime(2026,10,25,15,tzinfo=timezone.utc),reader=reader)
    assert "created 5, closed 3" in text and "2026-10-19..2026-10-25" in text
    assert calls[0]['day00'] < calls[0]['day31']


@pytest.mark.parametrize("rows",[[],[{"metric":"coverage","value":1}],
                                  controls()+[{"metric":"created_total","value":7}],
                                  controls()+[{"metric":"invalid","value":1,"invalid":1}]])
def test_failed_controls_or_unreconciled_counts_are_unknown(rows):
    with pytest.raises(ValueError):ranking.cohorts(None,reader=lambda *a,**k:rows)


def test_report_preserves_unknown_counts_instead_of_zero():
    cards=[Agent(name="a",pane="p")]
    reg=SimpleNamespace(all=lambda:Answer.complete_read(cards,how="fixture"))
    def fail(root):raise OSError("down")
    text,_,actionable=ranking.report(None,[],[],reg,SimpleNamespace(exists=lambda p:True),counts_reader=fail)
    assert "counts UNKNOWN" in text and "created 0" not in text and not actionable


def test_actual_tend_digest_routes_once_to_administrator_and_changes_no_items(tmp_path):
    cards=[Agent(name="chief",role="administrator",pane="chief"),Agent(name="worker",pane="worker")]
    reg=SimpleNamespace(all=lambda:Answer.complete_read(cards,how="fixture"))
    panes=SimpleNamespace(exists=lambda p:True)
    rows=[work("active",2,assignee="worker",status="in_progress"),work("urgent",0)]
    before=repr(rows);sent=[];logs=[]
    def push(reg,panes,text):sent.append(("chief",text));return "chief"
    def counts(root):return "P0 work, 7 UTC dates: created 5, closed 2"
    assert ranking.sweep(tmp_path,reg,panes,snapshot=lambda:([rows[1]],rows),
                         counts_reader=counts,push=push,log=logs.append,directive_reader=lambda root:{})==['fleet']
    assert ranking.sweep(tmp_path,reg,panes,snapshot=lambda:([rows[1]],rows),
                         counts_reader=counts,push=push,log=logs.append,directive_reader=lambda root:{})==[]
    assert len(sent)==1 and sent[0][0]=='chief'
    assert 'worker: active P2 < 1 unowned P0 READY' in sent[0][1]
    assert 'created 5, closed 2' in sent[0][1]
    assert 'urgent P0' in logs[0] and repr(rows)==before


def test_unknown_snapshot_cannot_send_or_claim_no_unowned_work(tmp_path):
    logs=[]
    def fail():raise OSError('unreadable')
    assert ranking.sweep(tmp_path,None,None,snapshot=fail,log=logs.append)==[]
    assert 'UNKNOWN' in logs[0] and 'none' not in logs[0]


def test_lane_digest_reports_directive_wait_and_displaced_non_directive():
    rows = [work('waiting', 0, lane='later'), work('ordinary', 2, lane='next'), work('unlaned', 1)]
    rows[0]['directive_links'] = ['om-real']
    rows[1]['directive_links'] = []
    rows[2]['directive_links'] = None
    text, _ = ranking.digest([], rows, [], set(), counts='counts')
    assert '1 unlaned; 1 directive-linked outside now/next; 1 directive linkage UNKNOWN' in text
    assert 'directive-linked waiting: waiting' in text
    assert 'non-directive in now/next while directives wait: ordinary' in text


def test_two_focus_epics_progress_and_off_focus_dispatch():
    rows = [work('alpha', issue_type='epic', lane='now', created_at='2026-12-01T00:00:00Z'),
            work('beta', issue_type='epic', lane='next', created_at='2026-12-03T00:00:00Z'),
            work('a', parent='alpha', labels=['critical-path']),
            work('b', parent='alpha', status='closed', labels=['critical-path']),
            work('nested', parent='a', status='in_progress'),
            work('c', parent='beta', status='closed', labels=['critical-path']),
            work('outside', status='in_progress', assignee='job'),
            work('queued', lane='next'),
            work('incident', 0, issue_type='incident', status='in_progress'),
            work('ops', lane='ops', status='in_progress')]
    text, _ = ranking.digest([], rows, [], set(), counts='counts',
                             now=datetime(2026,12,6,tzinfo=timezone.utc))
    assert 'focus epic alpha: children 2 open / 1 closed; critical-path 1 open / 1 closed; days open 5' in text
    assert 'focus epic beta: children 0 open / 1 closed; critical-path 0 open / 1 closed; days open 3' in text
    assert 'in progress, finishing owner job: 1; examples: outside' in text
    assert 'OFF-FOCUS owner unassigned: 1; examples: queued' in text
    assert 'in progress, finishing: 1 total across 1 owners' in text
    assert 'OFF-FOCUS: 1 total across 1 owners' in text
    explicit, _ = ranking.digest([], rows, [], set(), counts='counts', focus_epics=('beta',))
    assert 'focus epic alpha:' not in explicit
    assert 'in progress, finishing owner unassigned: 1; examples: nested' in explicit


def test_focus_membership_handles_cycles_and_missing_epics():
    from shantytown.epic_focus import belongs, report
    rows = [work('a', parent='b'), work('b', parent='a')]
    assert not belongs(rows[0], {'other'}, {r['id']: r for r in rows})
    assert report(rows, ('other',))[0] == 'focus epic other: UNKNOWN (outside snapshot)'


def test_focus_config_is_explicit_and_validated(tmp_path):
    from shantytown.config import load, ConfigError
    from shantytown.epic_focus import configured
    path = tmp_path / 'shantytown.toml'
    path.write_text('[fleet]\nfocus_epics = ["alpha", "beta", "alpha"]\n')
    assert configured(tmp_path) == ('alpha', 'beta')
    path.write_text('[fleet]\nfocus_epics = "alpha"\n')
    with pytest.raises(ConfigError):
        load(tmp_path)


def test_unmarked_critical_path_is_unknown_and_custom_marker_counts_nested_children():
    from shantytown.epic_focus import report
    rows = [work('alpha', issue_type='epic', lane='now'),
            work('branch', parent='alpha'),
            work('leaf', parent='branch', status='closed', labels=['milestone']),
            work('other', parent='alpha', labels=['milestone'])]
    text = '\n'.join(report(rows))
    assert 'critical path: not marked (UNKNOWN)' in text
    assert 'critical-path 0 open / 0 closed' not in text
    text = '\n'.join(report(rows, critical_path_label='milestone'))
    assert 'critical-path 1 open / 1 closed' in text


def test_off_focus_owner_counts_examples_exemptions_and_finishing():
    from shantytown.epic_focus import report
    rows = [work('alpha', issue_type='epic', lane='now')]
    rows += [work(f'queued-{i}', lane='next', assignee='owner-a') for i in range(8)]
    rows += [work('hooked', status='hooked', assignee='owner-b'),
             work('unowned', lane='next'),
             work('finishing', lane='next', status='in_progress', assignee='owner-b'),
             work('ops-lane', lane='ops', status='hooked'),
             work('ops-label', labels=['lane:ops'], lane='next'),
             work('directive', 0, directive_links=['directive'], lane='next'),
             work('incident', 0, issue_type='incident', lane='next'),
             work('ordinary-p0', 0, directive_links=[], lane='next'),
             work('unknown-p0', 0, directive_links=None, lane='next'),
             work('directive-p1', 1, directive_links=['directive'], lane='next')]
    lines = report(rows)
    text = '\n'.join(lines)
    assert 'OFF-FOCUS: 13 total across 3 owners' in text
    assert 'OFF-FOCUS owner owner-a: 8; examples: queued-0, queued-1, queued-2, queued-3, queued-4; +3 more' in text
    assert lines.index(next(x for x in lines if x.startswith('OFF-FOCUS owner owner-a'))) < lines.index(next(x for x in lines if x.startswith('OFF-FOCUS owner unassigned')))
    assert 'queued-5' not in text
    assert 'in progress, finishing owner owner-b: 1; examples: finishing' in text
    for ident in ('ops-lane', 'ops-label', 'incident'):
        assert ident not in text
    assert 'examples: directive,' not in text
    assert 'ordinary-p0' in text and 'unknown-p0' in text and 'directive-p1' in text


def test_focus_report_has_fixed_line_budget_and_preserves_totals():
    from shantytown.epic_focus import report
    rows = [work(f'epic-{i}', issue_type='epic', lane='now') for i in range(20)]
    rows += [work(f'queued-{i}', lane='next', assignee=f'owner-{i}') for i in range(30)]
    rows += [work(f'active-{i}', status='in_progress', assignee=f'owner-{i}') for i in range(30)]
    lines = report(rows)
    assert len(lines) == 35
    assert 'focus epics: +10 more' in lines
    assert 'OFF-FOCUS: 30 total across 30 owners' in lines
    assert 'OFF-FOCUS: +20 more owners' in lines
    assert 'in progress, finishing: 30 total across 30 owners' in lines


def test_ranking_report_uses_configured_marker_and_ops_label(tmp_path):
    (tmp_path / 'shantytown.toml').write_text(
        '[fleet]\ncritical_path_label = "milestone"\nops_lane_label = "maintenance"\n')
    reg = SimpleNamespace(all=lambda: Answer.complete_read([], how='fixture'))
    rows = [work('alpha', issue_type='epic', lane='now'),
            work('child', parent='alpha', labels=['milestone']),
            work('upkeep', lane='next', labels=['maintenance']),
            work('default-label', lane='next', labels=['lane:ops'])]
    text, _, _ = ranking.report(tmp_path, [], rows, reg, None, counts_reader=lambda root: 'counts')
    assert 'critical-path 1 open / 0 closed' in text
    assert 'OFF-FOCUS: 1 total' in text
    assert 'examples: default-label' in text
    assert 'upkeep' not in text


@pytest.mark.parametrize('key', ['critical_path_label', 'ops_lane_label'])
@pytest.mark.parametrize('value', ['""', '" "', 'false', '[]', '1'])
def test_focus_label_config_rejects_invalid_values(tmp_path, key, value):
    from shantytown.config import load, ConfigError
    (tmp_path / 'shantytown.toml').write_text(f'[fleet]\n{key} = {value}\n')
    with pytest.raises(ConfigError, match=key):
        load(tmp_path)


def test_ready_witnesses_use_snapshot_links_after_priority_and_exact_rank():
    ready = [work('a', rank='2'), work('z', rank='2.0'), work('first', rank='1'),
             work('urgent', 0), work('last', 2)]
    rows = [dict(r, directive_links=['operator'] if r['id'] in ('z', 'last') else [])
            for r in ready]
    text, _ = ranking.digest(ready, rows, [], set(), counts='counts')
    assert 'urgent P0, first P1, z P1, a P1, last P2' in text
    assert all('directive_links' not in r for r in ready)


@pytest.mark.parametrize("lane", ["now", "next"])
def test_digest_recognizes_ordinary_p0_ahead_of_linked_p1(lane):
    owned = [work("linked", 1, lane=lane, assignee="a", directive_links=["operator"]),
             work("urgent", 0, lane=lane, assignee="a", directive_links=[])]
    ready = owned + [work("waiting", 0)]
    text, _ = ranking.digest(ready, ready, [Agent(name="a")], {"a"}, counts="counts")
    assert "no proven live-agent priority mismatch" in text
