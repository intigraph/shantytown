"""Offline acceptance check for CI-red owner notices, from recorded evidence.

Latency measured from the drain's own observation (`at - observed_at`) hides
discovery lag: a run reported every notice within two minutes of observation
while the same notice reached its owner over ten minutes after the failing
required check completed. A notice row that was superseded or deduplicated
carries an event ID that never sent anything, so matching on it proved a
delivery that did not happen.

This check measures from the latest failing required-check completion on the
probe head to the inbox receipt keyed by the exact event that sent the notice.
It reads only local files. Every probe ends PASS, FAIL or UNKNOWN; a missing
record is UNKNOWN, never a pass and never a guessed failure.

Inputs, one JSON object per line unless noted:
  probes    JSON list: {forge, repo, pr, head, item}; the expected probe set.
  ledger    The PR-event ledger; only `notify-*` rows are read.
  checks    {forge, repo, head, name, required, conclusion, completed_at}.
  receipts  {key, recipient, received_at}; inbox messages as delivered.
"""
import argparse
import json
import sys
from datetime import datetime

LIMIT_SECONDS = 120
PROBES_REQUIRED = 7
FAILED = {'failure', 'error', 'timed_out', 'startup_failure', 'action_required'}


def stamp(value):
    """An aware datetime, or None. A naive stamp is UNKNOWN here: guessing its
    zone could move a receipt across the 120-second line."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else None


def head_key(row):
    return (row.get('forge') or 'github', row.get('repo'), row.get('pr'), row.get('head'))


def completion(probe, checks):
    """(latest failing required completion, names) or (None, reason)."""
    rows = [c for c in checks if (c.get('forge') or 'github', c.get('repo'), c.get('head'))
            == (probe['forge'], probe['repo'], probe['head']) and c.get('required') is True]
    failing = [c for c in rows if str(c.get('conclusion', '')).lower() in FAILED]
    if not failing:
        return None, 'no failing required-check completion recorded for the head'
    times = [stamp(c.get('completed_at')) for c in failing]
    if any(t is None for t in times):
        return None, 'a failing required check has no timezone completion stamp'
    return max(times), sorted({str(c.get('name')) for c in failing})


def evaluate(probes, ledger, checks, receipts, *, limit=LIMIT_SECONDS,
             required=PROBES_REQUIRED):
    """A report dict: per-probe results and the overall verdict."""
    sent = {}
    for row in ledger:
        event = row.get('event') if isinstance(row.get('event'), dict) else None
        if row.get('outcome') == 'notify-sent' and event:
            sent.setdefault(head_key(event), []).append(row)
    results = []
    for raw in probes:
        probe = dict(raw, forge=raw.get('forge') or 'github')
        out = {'probe': {k: probe.get(k) for k in ('forge', 'repo', 'pr', 'head', 'item')}}
        results.append(out)

        def finish(state, reason):
            out.update(state=state, reason=reason)

        done, names = completion(probe, checks)
        if done is None:
            finish('UNKNOWN', names)
            continue
        out.update(failed_at=done.isoformat(), failing=names)
        rows = sent.get(head_key(probe), [])
        if not rows:
            # Superseded and duplicate rows never delivered; they cannot stand in.
            finish('UNKNOWN', 'no notify-sent record for the head')
            continue
        if len(rows) > 1:
            finish('FAIL', f'{len(rows)} notices sent for one red head')
            continue
        row = rows[0]
        eid, owner = row.get('event_id'), row.get('detail')
        out.update(event_id=eid, recipient=owner)
        sent_at = row.get('at')
        observed = stamp(row['event'].get('observed_at'))
        if isinstance(sent_at, (int, float)) and observed is not None:
            # Reported beside the real figure so the masking stays visible.
            out['after_observation_s'] = round(sent_at - observed.timestamp(), 3)
        item = row['event'].get('item')
        if not probe.get('item') or not item:
            finish('UNKNOWN', 'item evidence missing on the probe or the sent event')
            continue
        if item != probe['item']:
            finish('FAIL', f'sent event names item {item}, probe expects {probe["item"]}')
            continue
        key = f'ci-red:{eid}'
        matches = [r for r in receipts if r.get('key') == key]
        if not matches:
            finish('UNKNOWN', f'no inbox receipt keyed {key[:19]}')
            continue
        if len(matches) > 1:
            finish('FAIL', f'{len(matches)} inbox receipts for one notice')
            continue
        receipt = matches[0]
        if not owner or receipt.get('recipient') != owner:
            finish('FAIL', 'receipt recipient differs from the sent notice')
            continue
        got = stamp(receipt.get('received_at'))
        if got is None:
            finish('UNKNOWN', 'receipt has no timezone stamp')
            continue
        latency = (got - done).total_seconds()
        out['latency_s'] = round(latency, 3)
        if latency < 0:
            finish('UNKNOWN', 'receipt precedes the check completion; clocks unproved')
        elif latency > limit:
            finish('FAIL', f'receipt {latency:.0f}s after completion, limit {limit}s')
        else:
            finish('PASS', f'receipt {latency:.0f}s after completion')
    counts = {s: sum(r['state'] == s for r in results) for s in ('PASS', 'FAIL', 'UNKNOWN')}
    if counts['FAIL']:
        verdict = 'FAIL'
    elif results and counts['PASS'] == len(results) and len(results) >= required:
        verdict = 'PASS'
    else:
        verdict = 'UNKNOWN'
    return {'verdict': verdict, 'coverage': f"{counts['PASS']}/{max(len(results), required)}",
            'limit_s': limit, 'counts': counts, 'probes': results}


def _lines(path):
    if path is None:
        return []
    rows = []
    with open(path) as stream:
        for line in stream:
            if line.strip():
                row = json.loads(line)
                if isinstance(row, dict):
                    rows.append(row)
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m shantytown.ci_red_acceptance',
                                description=__doc__.splitlines()[0])
    p.add_argument('--probes', required=True, help='JSON list of expected probe heads')
    p.add_argument('--ledger', help='PR-event ledger (JSON lines)')
    p.add_argument('--checks', help='required-check completions (JSON lines)')
    p.add_argument('--receipts', help='inbox receipts (JSON lines)')
    p.add_argument('--limit', type=float, default=LIMIT_SECONDS)
    p.add_argument('--required', type=int, default=PROBES_REQUIRED)
    a = p.parse_args(argv)
    with open(a.probes) as stream:
        probes = json.load(stream)
    if not isinstance(probes, list) or not all(isinstance(x, dict) for x in probes):
        p.error('--probes must be a JSON list of objects')
    report = evaluate(probes, _lines(a.ledger), _lines(a.checks), _lines(a.receipts),
                      limit=a.limit, required=a.required)
    print(json.dumps(report, indent=2, sort_keys=True))
    return {'PASS': 0, 'FAIL': 1}.get(report['verdict'], 2)


if __name__ == '__main__':
    sys.exit(main())
