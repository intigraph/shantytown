"""Read-only, private HTML economics snapshot from the ephemeral job ledger."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import stat
import time

from . import job_names
from .harness import USAGE_COUNTING_VERSION
from .job_usage import comparable_totals, counting_version

MAX_FILES = 10000
MAX_BYTES = 64 * 1024
MAX_TOTAL = 32 * 1024 * 1024  # retained record bytes, not unrelated ledger history
BUDGET_CAUSES = {"timeout", "turn budget", "context budget"}



def _verdict(result):
    """aegis-n27d.8.2.7: delivered work that reported blocked stays visible."""
    if result.get('delivered_with_residuals') is True:
        return 'done (delivered with residuals)'
    return str(result.get('verdict') or 'UNKNOWN')

def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)] if values else None


def read_ledger(directory, *, start=None, end=None):
    """Stream bounded records and retain only the optional spawn cohort.

    Every candidate must be parsed: file mtimes change after a job spawns and
    cannot establish membership. Unclassifiable records still disclose loss.
    The digest covers all validated records examined, including outside-window
    records; the memory budget applies only to retained records.
    """
    if start is not None or end is not None:
        if not number(start) or not number(end) or not start < end:
            raise ValueError('require both finite spawn window bounds with start < end')
    records, errors, digest, retained = [], Counter(), hashlib.sha256(), 0
    with closing(iter_ledger(directory, start=start, end=end, errors=errors,
                             digest=digest, limit_scan=True)) as entries:
        for rec, size in entries:
            retained += size
            if retained > MAX_TOTAL:
                errors['byte bound reached'] += 1
                break
            records.append(rec)
    return records, dict(errors), digest.hexdigest()


def iter_ledger(directory, *, start, end, errors, digest=None, limit_scan=False):
    """Yield one validated record and its byte size at a time.

    Only the interactive economics snapshot needs a file and time cutoff.
    Weekly joins must exhaust the directory, including archived records.
    """
    started = time.monotonic()
    from .ephemeral import ledger_entries

    def note(kind):
        errors[kind] += 1
    # Hot and archived records (aegis-wye3.2), through the ledger module.
    with closing(ledger_entries(directory, since=start, on_error=note)) as entries:
        for index, (parent, name) in enumerate(entries):
            if limit_scan and (index >= MAX_FILES or time.monotonic() - started > 3):
                errors['scan bound reached'] += 1
                break
            if not name or not job_names.is_record_file(name):
                continue
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, 'rb') as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
                        raise ValueError('not a bounded regular record')
                    data = stream.read(MAX_BYTES + 1)
                    after = os.fstat(stream.fileno())
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
                if len(data) > MAX_BYTES or identity(before) != identity(after) or identity(after) != identity(current):
                    raise ValueError('record changed during read')
                rec = json.loads(data)
                if not isinstance(rec, dict) or rec.get('name') != name[:-5]:
                    raise ValueError('record identity mismatch')
                if digest is not None:
                    digest.update(name.encode() + b'\0' + data + b'\0')
                if start is not None:
                    spawned = rec.get('spawned_at')
                    if not number(spawned):
                        raise ValueError('unclassifiable spawn timestamp')
                    if not start <= spawned < end:
                        continue
                yield rec, len(data)
            except (OSError, ValueError, RecursionError):
                errors['unreadable or invalid record'] += 1


def summarize(records, start, end, *, now, baselines=()):
    if not all(number(v) for v in (start, end, now)) or not start < end <= now or end - start > 31 * 86400:
        raise ValueError('require a past UTC window of at most 31 days')
    days = {}
    day = datetime.fromtimestamp(start, timezone.utc).date()
    while day < datetime.fromtimestamp(end - .000001, timezone.utc).date() + timedelta(days=1):
        days[str(day)] = Counter()
        day += timedelta(days=1)
    groups = defaultdict(list)
    invalid, seen = 0, set()
    for rec in records:
        name, spawned = rec.get('name'), rec.get('spawned_at')
        if not isinstance(name, str) or name in seen or not number(spawned):
            invalid += 1
            continue
        seen.add(name)
        if not start <= spawned < end:
            continue
        job = str(rec.get('job') or 'UNKNOWN')
        # Budgets and harness/model changes must not become one misleading cohort.
        key = tuple('UNKNOWN' if v is None else str(v) for v in (job, rec.get('harness'), rec.get('model'),
                    (rec.get('deadline') - spawned) if number(rec.get('deadline')) else None,
                    rec.get('max_turns'), rec.get('max_context_k')))
        groups[key].append(rec)
        days[str(datetime.fromtimestamp(spawned, timezone.utc).date())][str(job)] += 1
    baseline_samples = defaultdict(list)
    for sample in baselines:
        if (isinstance(sample, dict) and isinstance(sample.get('job'), str)
                and number(sample.get('active_minutes')) and sample.get('source')
                and sample.get('observed_at')):
            baseline_samples[sample['job']].append(sample['active_minutes'])
        else:
            raise ValueError('baseline needs job, active_minutes, source and observed_at')
    rows = []
    attempts = []
    for key, jobs in sorted(groups.items()):
        durations, tokens, outcomes, verdicts = [], [], Counter(), Counter()
        by_counting = defaultdict(list)
        successful_work = set()
        retries = invalid_duration = ended = 0
        for rec in jobs:
            retries += bool(rec.get('retry_of'))
            result = rec.get('result') if isinstance(rec.get('result'), dict) else {}
            finish = rec.get('ended_at')
            is_ended = number(finish) and rec['spawned_at'] <= finish <= now
            if is_ended:
                ended += 1
                durations.append((finish - rec['spawned_at']) / 60)
            elif finish is not None:
                invalid_duration += 1
            cause = result.get('cause')
            cause = cause if isinstance(cause, str) else None
            category = ('live' if not result and finish is None else
                        'launch failed' if cause == 'launch failed' else
                        'budget' if cause in BUDGET_CAUSES else
                        'verdict' if cause == 'report' else 'other/unknown')
            outcomes[category] += 1
            if category == 'verdict':
                verdicts[_verdict(result)] += 1
                if str(result.get('verdict')) in {'done', 'approve', 'merged'} and is_ended:
                    # A successful retry is another attempt at the same work.
                    target = (rec.get('item'), rec.get('repo'), rec.get('pr'))
                    identity = tuple(str(v) for v in target) if any(target) else (str(rec.get('retry_of') or rec['name']),)
                    successful_work.add(identity)
            usage = rec.get('usage') or {}
            totals = (usage.get('totals') or {}) if isinstance(usage, dict) else {}
            value = totals.get('total_tokens') if isinstance(totals, dict) else None
            version = earlier = None
            if isinstance(usage, dict) and usage.get('state') == 'known' and not usage.get('truncated') and number(value):
                version = counting_version(rec)
                by_counting[version].append(value)
                # A Claude total of counting 1 is 1.4x-2.9x high per job, so it
                # is reported beside the current totals, never averaged in.
                if comparable_totals(rec):
                    tokens.append(value)
                else:
                    value, earlier = None, value
            else:
                value = None
            attempts.append(dict(name=rec['name'], job=key[0],
                                 wall_minutes=(finish-rec['spawned_at'])/60 if is_ended else None,
                                 first_commit_at=rec.get('first_commit_at'),
                                 terminal_turns=rec.get('terminal_turns'),
                                 terminal_turns_source=rec.get('terminal_turns_source'),
                                 delivery=(rec.get('delivery') or {}).get('state', 'unknown'),
                                 tokens=value, tokens_earlier_counting=earlier,
                                 tokens_counting_version=version, outcome=category,
                                 verdict=_verdict(result)))
        baseline = percentile(baseline_samples[key[0]], .5)
        terminal = sum(outcomes.values()) - outcomes['live']
        rows.append(dict(cohort=key, jobs=len(jobs), retries=retries, ended=ended,
                         duration_n=len(durations), invalid_duration=invalid_duration,
                         median_minutes=percentile(durations, .5), p90_minutes=percentile(durations, .9),
                         token_n=len(tokens), tokens_per_job=sum(tokens)/len(tokens) if tokens else None,
                         tokens_by_counting={str(v): dict(n=len(t), per_job=sum(t)/len(t))
                                             for v, t in sorted(by_counting.items())},
                         outcomes=dict(outcomes), verdicts=dict(verdicts),
                         budget_share=outcomes['budget']/terminal if terminal else None,
                         budget_share_upper=(outcomes['budget']+outcomes['other/unknown'])/terminal if terminal else None,
                         baseline_n=len(baseline_samples[key[0]]), baseline_minutes=baseline,
                         crew_minutes_replaced=baseline*len(successful_work) if baseline is not None else None))
    return dict(start=start, end=end, observed_at=now, days={d:dict(c) for d,c in days.items()},
                invalid_records=invalid, cohorts=rows, attempts=attempts)


def render(snapshot):
    def show(value):
        return 'UNKNOWN' if value is None else escape(json.dumps(value, ensure_ascii=False))
    columns = ('cohort', 'jobs', 'retries', 'median_minutes', 'p90_minutes', 'duration_n',
               'tokens_per_job', 'token_n', 'tokens_by_counting', 'outcomes', 'verdicts', 'budget_share', 'budget_share_upper',
               'baseline_minutes', 'baseline_n', 'crew_minutes_replaced')
    types = sorted({kind for counts in snapshot['days'].values() for kind in counts})
    daily = '<table><tr><th>UTC day</th>' + ''.join('<th>'+escape(kind)+'</th>' for kind in types) + '</tr>'
    for day, counts in snapshot['days'].items():
        daily += '<tr><th>'+escape(day)+'</th>' + ''.join('<td>'+show(counts.get(kind, 0))+'</td>' for kind in types) + '</tr>'
    daily += '</table>'
    rows = ''.join('<tr>' + ''.join('<td>'+show(r[k])+'</td>' for k in columns)+'</tr>' for r in snapshot['cohorts'])
    attempt_columns = ('name', 'job', 'wall_minutes', 'first_commit_at', 'terminal_turns', 'delivery', 'tokens',
                       'tokens_earlier_counting', 'tokens_counting_version', 'outcome', 'verdict')
    attempt_rows = ''.join('<tr>'+''.join('<td>'+show(row[k])+'</td>' for k in attempt_columns)+'</tr>'
                           for row in snapshot['attempts'])
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>Ephemeral job economics</title><style>body{font:16px system-ui;margin:2rem}td,th{padding:.5rem;border:1px solid #aaa;text-align:left}table{border-collapse:collapse}.scroll{overflow:auto}</style>'
            '<h1>Ephemeral job economics</h1><p>Private read-only ledger snapshot. UTC, spawn cohort [start,end). '
            'Nearest-rank median and p90; duration includes waiting. Fewer than 20 samples is low n. '
            'Tokens use only complete per-job harness captures; governor utilization percentages are not tokens. '
            'tokens_per_job uses only the current counting; Claude captures of counting 1 counted each message once per '
            'content block (1.4x-2.9x high per job) and are shown apart in tokens_by_counting, never averaged in. '
            'Budget share denominator: terminal attempts, including failed launches and unknown causes. '
            'The upper bound treats unknown causes as exhausted. Live jobs are censored. Retries count as attempts, not extra delivered work.</p>'
            '<h2>Coverage and provenance</h2><pre>'+show({k:v for k,v in snapshot.items() if k not in ('cohorts','days','attempts')})+'</pre>'
            '<h2>Jobs per UTC day by type</h2><div class="scroll">'+daily+'</div>'
            '<p>Empty days mean no observed attempts; missing files/history cannot be distinguished from quiet days. '
            'Coverage errors make all counts partial.</p><h2>Job cohorts</h2><p>Cohort: work type, harness, model, lifetime seconds, turns, context k.</p>'
            '<div class="scroll"><table><tr>'+''.join('<th>'+escape(k)+'</th>' for k in columns)+'</tr>'+rows+'</table></div>'
            '<h2>Per-job observations</h2><div class="scroll"><table><tr>'+
            ''.join('<th>'+k+'</th>' for k in attempt_columns)+'</tr>'+attempt_rows+'</table></div>'
            '<p>Crew-minutes replaced is a gross estimate: median measured crew active minutes for the same work type '
            'times ended reports with verdicts done/approve/merged, counted once per work target within each cohort. Reports do not prove delivery. Retry costs and human intervention '
            'are not deducted; net time savings is UNKNOWN without that evidence. Missing baselines remain UNKNOWN.</p></html>')


def text(snapshot):
    """Plain-text window report: outcome mix and per-field coverage.

    Every field is reported as observed/total; a missing value is UNKNOWN and is
    never counted as zero (n27d.8.1)."""
    attempts = snapshot['attempts']
    terminal = [a for a in attempts if a['outcome'] != 'live']
    lines = [f"jobs {len(attempts)} (terminal {len(terminal)}, live {len(attempts) - len(terminal)})"]
    errors = snapshot.get('coverage_errors')
    if errors is None:
        lines.append('coverage_errors: UNKNOWN (reader coverage not supplied)')
    elif errors:
        lines.append('coverage_errors: ' + json.dumps(errors, sort_keys=True) + ' — PARTIAL counts')
    else:
        lines.append('coverage_errors: none')
    lines.append(f"invalid_records: {snapshot['invalid_records']}")
    mix = Counter(a['outcome'] for a in attempts)
    lines.append('outcomes: ' + ', '.join(f'{k} {v}' for k, v in sorted(mix.items())) if mix else 'outcomes: none')
    verdicts = Counter(a['verdict'] for a in terminal if a['outcome'] == 'verdict')
    if verdicts:
        lines.append('verdicts: ' + ', '.join(f'{k} {v}' for k, v in sorted(verdicts.items())))
    delivery = Counter(a['delivery'] for a in terminal)
    lines.append('delivery: ' + ', '.join(f'{k} {v}' for k, v in sorted(delivery.items())))
    n = len(terminal)
    def seen(key):
        return [a[key] for a in terminal if a.get(key) is not None]
    commits = [a for a in terminal if a.get('first_commit_at') is not None]
    lines.append(f"first_commit_at: {len(commits)}/{n} observed, {n - len(commits)} UNKNOWN or no commit")
    turns = seen('terminal_turns')
    sources = Counter(a.get('terminal_turns_source') for a in terminal if a.get('terminal_turns') is not None)
    src = ', '.join(f'{k or "legacy"} {v}' for k, v in sorted(sources.items(), key=lambda kv: str(kv[0])))
    lines.append(f"terminal_turns: {len(turns)}/{n} observed" + (f" ({src}); median {percentile(turns, .5):g}" if turns else '') + f", {n - len(turns)} UNKNOWN")
    tokens, earlier = seen('tokens'), seen('tokens_earlier_counting')
    lines.append(f"tokens: {len(tokens)}/{n} known" + (f"; median {percentile(tokens, .5):,.0f}, total {sum(tokens):,.0f}" if tokens else '')
                 + (f", {len(earlier)} earlier counting" if earlier else '')
                 + f", {n - len(tokens) - len(earlier)} UNKNOWN")
    if earlier:
        # Not summed with the line above: one factor cannot convert them.
        lines.append(f"tokens (earlier counting, Claude once per content block, 1.4x-2.9x high): {len(earlier)}/{n}; "
                     f"median {percentile(earlier, .5):,.0f}, total {sum(earlier):,.0f}, not comparable")
    for cohort in snapshot['cohorts']:
        known, jobs = cohort['token_n'], cohort['jobs']
        older = sum(c['n'] for v, c in cohort['tokens_by_counting'].items()
                    if v != str(USAGE_COUNTING_VERSION))
        lines.append('cohort ' + json.dumps(cohort['cohort'], ensure_ascii=False)
                     + f": tokens {known}/{jobs} known" + (f", {older} earlier counting" if older else '')
                     + f", {jobs - known - older} UNKNOWN (all attempts)")
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ledger', type=Path)
    parser.add_argument('start', help='inclusive ISO UTC timestamp')
    parser.add_argument('end', help='exclusive ISO UTC timestamp')
    parser.add_argument('--json', action='store_true', help='print outcome mix and per-job fields as JSON; null means UNKNOWN')
    parser.add_argument('--text', action='store_true', help='print a plain-text outcome mix and field coverage summary')
    parser.add_argument('--baseline', type=Path, help='JSON list of measured crew work samples')
    args = parser.parse_args()
    def utc(value):
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() != timedelta(0):
            raise ValueError('timestamps must be UTC with an explicit offset')
        return parsed.timestamp()
    try:
        start, end, now = utc(args.start), utc(args.end), time.time()
        if not all(number(v) for v in (start, end, now)) or not start < end <= now or end - start > 31 * 86400:
            raise ValueError('require a past UTC window of at most 31 days')
        records, errors, digest = read_ledger(args.ledger, start=start, end=end)
        if args.baseline and args.baseline.stat().st_size > MAX_BYTES:
            raise ValueError('baseline exceeds 64 KiB')
        baselines = json.loads(args.baseline.read_text()) if args.baseline else []
        if not isinstance(baselines, list):
            raise ValueError('baseline must be a list')
        snapshot = summarize(records, start, end, now=now, baselines=baselines)
        snapshot.update(coverage_errors=errors, source_sha256=digest, reader_version=2,
                        baseline_samples=baselines, retained_records=len(records))
        snapshot['outcome_mix'] = dict(Counter(row['outcome'] for row in snapshot['attempts']))
        print(json.dumps(snapshot, ensure_ascii=False) if args.json else
              text(snapshot) if args.text else render(snapshot))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
