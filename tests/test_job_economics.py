import json

import pytest

from shantytown.job_economics import read_ledger, render, summarize, text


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


def test_text_report_counts_unknown_fields_and_never_as_zero():
    """n27d.8.1: the window report prints the outcome mix and the coverage of
    first_commit_at, terminal_turns (with source) and tokens; missing is UNKNOWN."""
    records = [
        record('a', first_commit_at=130, terminal_turns=4, terminal_turns_source='transcript',
               delivery=dict(state='verified'), usage=dict(state='known', totals=dict(total_tokens=1000))),
        record('b', verdict='blocked', terminal_turns=2, terminal_turns_source='stop_hook',
               delivery=dict(state='verified'), usage=dict(state='unknown')),
        record('c', cause='launch failed', delivery=dict(state='failed')),
    ]
    out = text(summarize(records, 0, 86400, now=86400, baselines=[]))
    assert 'jobs 3 (terminal 3, live 0)' in out
    assert 'outcomes: launch failed 1, verdict 2' in out
    assert 'verdicts: blocked 1, done 1' in out
    assert 'delivery: failed 1, verified 2' in out
    assert 'first_commit_at: 1/3 observed, 2 UNKNOWN or no commit' in out
    assert 'terminal_turns: 2/3 observed (stop_hook 1, transcript 1); median 2, 1 UNKNOWN' in out
    assert 'tokens: 1/3 known; median 1,000, total 1,000, 2 UNKNOWN' in out


def test_window_reader_keeps_half_open_cohort_after_large_irrelevant_history(tmp_path, monkeypatch, capsys):
    from shantytown import job_economics as economics
    monkeypatch.setattr(economics, 'MAX_TOTAL', 1200)
    for i in range(12):
        name = f'eph-task-old-{i}'
        (tmp_path / f'{name}.json').write_text(json.dumps(record(name, padding='x' * 200) | {'spawned_at': 1}))
    for name, spawned in [('start', 100), ('inside', 199), ('end', 200)]:
        name = 'eph-task-' + name
        (tmp_path / f'{name}.json').write_text(json.dumps(record(name) | {'spawned_at': spawned}))
    rows, errors, digest = read_ledger(tmp_path, start=100, end=200)
    assert {r['name'] for r in rows} == {'eph-task-start', 'eph-task-inside'}
    assert errors == {}
    assert len(digest) == 64
    monkeypatch.setattr('sys.argv', ['job_economics', str(tmp_path),
                        '1970-01-01T00:01:40Z', '1970-01-01T00:03:20Z', '--json'])
    economics.main()
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot['coverage_errors'] == {}
    assert snapshot['retained_records'] == 2
    assert {a['name'] for a in snapshot['attempts']} == {'eph-task-start', 'eph-task-inside'}


def test_window_reader_still_reports_unclassifiable_records_and_cohort_bounds(tmp_path, monkeypatch):
    from shantytown import job_economics as economics
    for name, raw in [('broken', '{'), ('missing-time', json.dumps({'name': 'eph-task-missing-time'}))]:
        (tmp_path / f'eph-task-{name}.json').write_text(raw)
    name = 'eph-task-valid'
    (tmp_path / f'{name}.json').write_text(json.dumps(record(name)))
    rows, errors, _ = read_ledger(tmp_path, start=100, end=200)
    assert len(rows) == 1
    assert sum(errors.values()) == 2
    monkeypatch.setattr(economics, 'MAX_TOTAL', 1)
    rows, errors, _ = read_ledger(tmp_path, start=100, end=200)
    assert not rows
    assert errors['byte bound reached'] == 1


def test_text_command_exposes_incomplete_coverage_and_each_cohort(tmp_path, monkeypatch, capsys):
    from shantytown import job_economics as economics
    for name, fields in [('known', {'usage': {'state': 'known', 'totals': {'total_tokens': 0}}}),
                         ('unknown', {}), ('other', {'model': 'other'})]:
        name = 'eph-task-' + name
        (tmp_path / f'{name}.json').write_text(json.dumps(record(name, **fields)))
    (tmp_path / 'eph-task-corrupt.json').write_text('{')
    monkeypatch.setattr('sys.argv', ['job_economics', str(tmp_path),
                        '1970-01-01T00:01:40Z', '1970-01-01T00:03:20Z', '--text'])
    economics.main()
    out = capsys.readouterr().out
    assert 'coverage_errors:' in out and 'unreadable or invalid record' in out
    assert 'PARTIAL' in out
    assert 'tokens: 1/3 known' in out
    assert 'tokens 1/2' in out and 'tokens 0/1' in out


def test_text_never_treats_missing_reader_coverage_as_complete():
    snapshot = summarize([], 0, 1000, now=1000)
    assert 'coverage_errors: UNKNOWN' in text(snapshot)
    snapshot['coverage_errors'] = {}
    assert 'coverage_errors: none' in text(snapshot)


@pytest.mark.parametrize('bounds', [(100, None), (None, 200), (100, 100), (float('nan'), 200)])
def test_reader_refuses_partial_or_invalid_windows(tmp_path, bounds):
    with pytest.raises(ValueError):
        read_ledger(tmp_path, start=bounds[0], end=bounds[1])


def test_window_reader_keeps_per_record_limit_even_for_outside_history(tmp_path, monkeypatch):
    from shantytown import job_economics as economics
    monkeypatch.setattr(economics, 'MAX_BYTES', 200)
    name = 'eph-task-oversize'
    (tmp_path / f'{name}.json').write_text(json.dumps(record(name, padding='x' * 250) | {'spawned_at': 0}))
    rows, errors, _ = read_ledger(tmp_path, start=100, end=200)
    assert not rows and errors == {'unreadable or invalid record': 1}
    snapshot = summarize(rows, 100, 200, now=1000)
    snapshot['coverage_errors'] = errors
    assert 'PARTIAL' in text(snapshot)


def test_archive_scan_rejects_directory_symlinks_and_shares_bound(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger'
    archive = ledger / 'archive'
    archive.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'eph-task-a.json').write_text(json.dumps(record('eph-task-a')))
    (archive / '2026-01').symlink_to(outside)
    rows, errors, _ = read_ledger(ledger)
    assert not rows and errors == {'unreadable archive directory': 1}
    monkeypatch.setattr('shantytown.job_economics.MAX_FILES', 1)
    assert read_ledger(ledger)[1] == {'scan bound reached': 1}


def test_mixed_counting_cohort_reports_claude_v1_totals_apart():
    """One Claude cohort with unversioned (line-sum) and version-2 totals: the
    v1 totals are 1.4x-2.9x high per job, so averaging them in is wrong."""
    def claude(name, tokens, **usage):
        return record(name, harness='claude', usage=dict(state='known', totals=dict(total_tokens=tokens), **usage))
    rows = [claude('v1-a', 3000), claude('v1-b', 5000),
            claude('v2-a', 1000, counting_version=2), claude('v2-b', 2000, counting_version=2),
            record('unknown', harness='claude') | {'usage': {'state': 'unknown'}}]
    snapshot = summarize(rows, 0, 86400, now=86400)
    cohort, = snapshot['cohorts']
    assert cohort['token_n'] == 2
    assert cohort['tokens_per_job'] == 1500
    assert cohort['tokens_by_counting'] == {'1': {'n': 2, 'per_job': 4000}, '2': {'n': 2, 'per_job': 1500}}
    by_name = {a['name']: a for a in snapshot['attempts']}
    assert by_name['v1-a']['tokens'] is None and by_name['v1-a']['tokens_earlier_counting'] == 3000
    assert by_name['v1-a']['tokens_counting_version'] == 1
    assert by_name['v2-a']['tokens'] == 1000 and by_name['v2-a']['tokens_earlier_counting'] is None
    out = text(snapshot)
    assert 'tokens: 2/5 known; median 1,000, total 3,000, 2 earlier counting, 1 UNKNOWN' in out
    assert 'tokens (earlier counting' in out and 'total 8,000, not comparable' in out
    assert ': tokens 2/5 known, 2 earlier counting, 1 UNKNOWN' in out
    assert 'tokens_by_counting' in render(snapshot)


def test_unversioned_codex_totals_stay_comparable():
    """Codex was never a line sum, so its legacy records still average in."""
    rows = [record('old', harness='codex', usage=dict(state='known', totals=dict(total_tokens=100))),
            record('new', harness='codex', usage=dict(state='known', counting_version=2,
                                                      totals=dict(total_tokens=300)))]
    cohort, = summarize(rows, 0, 86400, now=86400)['cohorts']
    assert cohort['token_n'] == 2 and cohort['tokens_per_job'] == 200
