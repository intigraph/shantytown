import json

import pytest

from shantytown.job_economics import read_ledger, render, summarize


def record(name, cause='report', verdict='done', **extra):
    return dict(name=name, job='task', spawned_at=100, ended_at=160,
                result=dict(cause=cause, verdict=verdict), **extra)


def test_arithmetic_launch_cluster_usage_and_baseline():
    records = [record(str(i)) for i in range(10)]
    for i, rec in enumerate(records):
        rec['ended_at'] = 100 + (i+1)*60
    records[0]['result']['cause'] = 'launch failed'
    records[1]['result']['cause'] = 'timeout'
    records[2]['result']['cause'] = 'turn budget'
    records[3]['result']['cause'] = 'context budget'
    records[4]['result']['cause'] = 'stopped'
    records[5]['retry_of'] = 'earlier'
    records[5]['usage'] = dict(state='known', totals=dict(total_tokens=100))
    records[6]['usage'] = dict(state='partial', totals=dict(total_tokens=999))
    records[7]['usage'] = dict(state='known', truncated=True, totals=dict(total_tokens=999))
    records[8]['usage'] = dict(state='known', totals=dict(total_tokens=0))
    samples = [dict(job='task', active_minutes=n, source='measured-session', observed_at='2026-01-01T00:00:00Z') for n in (10, 20, 30)]
    result = summarize(records, 0, 86400, now=86400, baselines=samples)
    row = result['cohorts'][0]
    assert row['median_minutes'] == 5
    assert row['p90_minutes'] == 9
    assert row['outcomes'] == {'launch failed':1, 'budget':3, 'other/unknown':1, 'verdict':5}
    assert row['budget_share'] == .3
    assert row['tokens_per_job'] == 50
    assert row['token_n'] == 2
    assert row['crew_minutes_replaced'] == 100
    assert row['retries'] == 1
    assert result['days'] == {'1970-01-01': {'task':10}}


def test_unknown_live_invalid_boundaries_and_cohorts():
    a = record('a')
    b = record('b', model='other')
    live = dict(name='live', job='task', spawned_at=86400, result=None)
    invalid = record('bad'); invalid['ended_at'] = 99
    result = summarize([a, b, a, live, invalid, record('out') | {'spawned_at':172800}], 0, 172800, now=172800)
    assert result['invalid_records'] == 1
    assert result['days']['1970-01-02'] == {'task':1}
    assert sum(r['jobs'] for r in result['cohorts']) == 4
    row = next(r for r in result['cohorts'] if r['cohort'][2] == 'UNKNOWN')
    assert row['duration_n'] == 1
    assert row['invalid_duration'] == 1
    assert row['outcomes']['live'] == 1
    assert row['tokens_per_job'] is None
    assert row['crew_minutes_replaced'] is None


def test_reader_discloses_corrupt_symlink_and_identity(tmp_path):
    (tmp_path/'eph-task-a.json').write_text(json.dumps(record('eph-task-a')))
    (tmp_path/'eph-task-b.json').write_text('{')
    (tmp_path/'eph-task-c.json').symlink_to(tmp_path/'eph-task-a.json')
    (tmp_path/'eph-task-d.json').write_text(json.dumps(record('wrong')))
    rows, errors, digest = read_ledger(tmp_path)
    assert len(rows) == 1
    assert errors == {'unreadable or invalid record':3}
    assert len(digest) == 64


def test_reader_bound_can_fail(tmp_path, monkeypatch):
    monkeypatch.setattr('shantytown.job_economics.MAX_FILES', 0)
    (tmp_path/'eph-task-a.json').write_text('{}')
    assert read_ledger(tmp_path)[1] == {'scan bound reached':1}


def test_html_escape_and_empty_day():
    snapshot = summarize([record('<script>') | {'job':'<script>alert(1)</script>'}], 0, 172800, now=172800)
    html = render(snapshot)
    assert '<script>' not in html
    assert '&lt;script&gt;' in html
    assert '1970-01-02' in html
    assert 'UNKNOWN' in html
    assert 'launch' in html


@pytest.mark.parametrize('start,end', [(0,0),(2,1),(0,32*86400),(0,10000000)])
def test_bad_windows(start,end):
    with pytest.raises(ValueError):
        summarize([], start, end, now=32*86400)


def test_baseline_without_provenance_refuses():
    with pytest.raises(ValueError):
        summarize([], 0, 1, now=2, baselines=[dict(job='task', active_minutes=50)])


def test_malformed_usage_and_result_preserve_unknown():
    rec = record('a')
    rec['result'] = {'cause': [], 'verdict': {}}
    rec['usage'] = ['invalid']
    row = summarize([rec], 0, 86400, now=86400)['cohorts'][0]
    assert row['outcomes'] == {'other/unknown': 1}
    assert row['tokens_per_job'] is None


def test_future_end_is_not_a_duration():
    rec = record('a'); rec['ended_at'] = 100000
    row = summarize([rec], 0, 86400, now=86400)['cohorts'][0]
    assert row['duration_n'] == 0
    assert row['invalid_duration'] == 1


def test_retries_do_not_multiply_replaced_crew_time():
    samples = [dict(job='task', active_minutes=12, source='crew-session',
                    observed_at='2026-12-01T00:00:00Z')]
    original = record('original', item='aegis-example', repo='owner/repo')
    retry = record('retry', item='aegis-example', repo='owner/repo', retry_of='original')
    invalid = record('future', item='different') | {'ended_at': 999999}
    row = summarize([original, retry, invalid], 0, 86400, now=86400,
                    baselines=samples)['cohorts'][0]
    assert row['crew_minutes_replaced'] == 12
    assert row['jobs'] == 3
    assert row['retries'] == 1


def test_exhaustion_bounds_and_per_job_observations():
    rows = [record('budget', cause='timeout'), record('unknown', cause='gone'),
            record('reported', usage={'state':'known', 'totals':{'total_tokens':42}}),
            dict(name='live', job='task', spawned_at=100)]
    snapshot = summarize(rows, 0, 86400, now=86400)
    cohort = snapshot['cohorts'][0]
    assert cohort['budget_share'] == pytest.approx(1/3)
    assert cohort['budget_share_upper'] == pytest.approx(2/3)
    reported = next(row for row in snapshot['attempts'] if row['name'] == 'reported')
    assert reported['wall_minutes'] == 1
    assert reported['tokens'] == 42
    live = next(row for row in snapshot['attempts'] if row['name'] == 'live')
    assert live['wall_minutes'] is None
    assert live['tokens'] is None
    assert 'Per-job observations' in render(snapshot)


def test_per_job_instrumentation_and_legacy_unknown():
    rows = [record('observed', first_commit_at=120, terminal_turns=4,
                   delivery={'state': 'verified'}), record('legacy')]
    snapshot = summarize(rows, 0, 1000, now=1000)
    observed, legacy = snapshot['attempts']
    assert observed['first_commit_at'] == 120
    assert observed['terminal_turns'] == 4 and observed['delivery'] == 'verified'
    assert legacy['first_commit_at'] is None and legacy['terminal_turns'] is None
    assert legacy['tokens'] is None and legacy['delivery'] == 'unknown'
    assert 'first_commit_at' in render(snapshot)


def test_json_command_prints_window_outcomes(tmp_path, monkeypatch, capsys):
    from shantytown import job_economics
    (tmp_path/'eph-task-a.json').write_text(json.dumps(record('eph-task-a')))
    monkeypatch.setattr('sys.argv', ['job_economics', str(tmp_path),
                        '1970-01-01T00:00:00Z', '1970-01-02T00:00:00Z', '--json'])
    job_economics.main()
    result = json.loads(capsys.readouterr().out)
    assert result['outcome_mix'] == {'verdict': 1}
    assert result['attempts'][0]['first_commit_at'] is None
