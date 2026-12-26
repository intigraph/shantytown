"""The offline CI-red acceptance check says no on late, unproved or duplicate notices."""
from forge_fixtures import FORGEJO
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import ci_red_acceptance as acc, ci_red_notify as notify, pr_events as pe

BASE = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc).timestamp()


def iso(offset):
    return datetime.fromtimestamp(BASE + offset, timezone.utc).isoformat().replace('+00:00', 'Z')


def drained(tmp_path, n, forge, *, sent_offset=60, observed_offset=30):
    """Probe heads, a ledger written by the real notice drain, and its receipts."""
    probes, receipts, clock = [], [], {'now': 0}
    for i in range(n):
        head = f'{i + 1:x}' * 40
        head = head[:40]
        ev = dict(event_id=pe.event_id('org/project', 10 + i, head, 'task'), repo='org/project',
                  pr=10 + i, head=head, job='task', item=f'work-{i}', reason='ci-red',
                  observed_at=iso(observed_offset))
        if forge == FORGEJO:
            ev['forge'] = 'forgejo'
        pe.settle(tmp_path, ev, 'refused', BASE, 'pool capped')
        probes.append(dict(forge=forge, repo='org/project', pr=10 + i, head=head, item=f'work-{i}'))

        class Registry:
            def get(self, name):
                return SimpleNamespace(name=name)

        def api(path, *rest, pr=10 + i, head=head, counted=False):
            if '/pulls/' in path:
                return dict(state='open', merged=False, head=dict(sha=head, ref='owner/change'))
            if forge == FORGEJO:
                return [dict(id=1, context='lint', status='failure',
                             url='https://forge.example/statuses/' + head)], 1
            return {'data': {'repository': {'object': {'oid': head, 'statusCheckRollup': {
                'contexts': {'pageInfo': {'hasNextPage': False}, 'nodes': [
                    {'__typename': 'CheckRun', 'name': 'lint', 'status': 'COMPLETED',
                     'conclusion': 'FAILURE'}]}}}}}}

        def deliver(owner, text, key):
            receipts.append(dict(key=key, recipient=owner, received_at=iso(sent_offset)))

        notify.drain(tmp_path, [ev], registry=Registry(), jobs=[], assignee=lambda item: None,
                     fallbacks={}, api_for=lambda e, api=api: api, deliver=deliver)
    checks = [dict(forge=forge, repo='org/project', head=p['head'], name='lint', required=True,
                   conclusion='failure', completed_at=iso(0)) for p in probes]
    checks += [dict(forge=forge, repo='org/project', head=p['head'], name='docs', required=False,
                    conclusion='failure', completed_at=iso(-500)) for p in probes]
    return probes, pe._ledger(tmp_path), checks, receipts


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_seven_prompt_receipts_pass(tmp_path, forge):
    probes, ledger, checks, receipts = drained(tmp_path, 7, forge)
    report = acc.evaluate(probes, ledger, checks, receipts)
    assert report['verdict'] == 'PASS', report
    assert report['coverage'] == '7/7'
    assert {r['latency_s'] for r in report['probes']} == {60.0}


def test_late_receipt_fails_though_observation_latency_looks_fine(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'github',
                                               sent_offset=610, observed_offset=541)
    report = acc.evaluate(probes, ledger, checks, receipts)
    assert report['verdict'] == 'FAIL'
    assert all(r['state'] == 'FAIL' and r['latency_s'] == 610.0 for r in report['probes'])


def test_superseded_event_cannot_prove_delivery(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'forgejo')
    gone = probes[0]
    ledger = [dict(r, outcome='notify-superseded')
              if r.get('outcome') == 'notify-sent' and r['event']['head'] == gone['head'] else r
              for r in ledger]
    report = acc.evaluate(probes, ledger, checks, receipts)
    assert report['verdict'] == 'UNKNOWN'
    assert report['coverage'] == '6/7'
    assert report['probes'][0]['reason'] == 'no notify-sent record for the head'


def test_receipt_must_be_keyed_by_the_sending_event(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'github')
    receipts[0] = dict(receipts[0], key='ci-red:' + 'f' * 64)
    report = acc.evaluate(probes, ledger, checks, receipts)
    assert report['verdict'] == 'UNKNOWN'
    assert report['probes'][0]['state'] == 'UNKNOWN'


def test_duplicate_notice_or_receipt_fails(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'github')
    sent = next(r for r in ledger if r.get('outcome') == 'notify-sent')
    assert acc.evaluate(probes, ledger + [sent], checks, receipts)['verdict'] == 'FAIL'
    assert acc.evaluate(probes, ledger, checks, receipts + [receipts[0]])['verdict'] == 'FAIL'


def test_item_and_recipient_must_match(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'github')
    wrong_item = [dict(probes[0], item='other')] + probes[1:]
    assert acc.evaluate(wrong_item, ledger, checks, receipts)['verdict'] == 'FAIL'
    no_item = [dict(probes[0], item=None)] + probes[1:]
    assert acc.evaluate(no_item, ledger, checks, receipts)['verdict'] == 'UNKNOWN'
    rerouted = [dict(receipts[0], recipient='someone-else')] + receipts[1:]
    assert acc.evaluate(probes, ledger, checks, rerouted)['verdict'] == 'FAIL'


@pytest.mark.parametrize('mutate', [
    lambda c: [x for x in c if x['required'] is False],
    lambda c: [dict(x, completed_at='2026-01-05T12:00:00') for x in c],
    lambda c: [],
])
def test_missing_completion_evidence_is_unknown(tmp_path, mutate):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'forgejo')
    report = acc.evaluate(probes, ledger, mutate(checks), receipts)
    assert report['verdict'] == 'UNKNOWN'
    assert report['counts']['UNKNOWN'] == 7


def test_fewer_probes_than_required_is_unknown(tmp_path):
    probes, ledger, checks, receipts = drained(tmp_path, 6, 'github')
    report = acc.evaluate(probes, ledger, checks, receipts)
    assert report['verdict'] == 'UNKNOWN'
    assert report['coverage'] == '6/7'
    assert acc.evaluate([], [], [], [])['verdict'] == 'UNKNOWN'


def test_cli_exit_codes(tmp_path, capsys):
    probes, ledger, checks, receipts = drained(tmp_path, 7, 'github')

    def write(name, rows, lines=True):
        path = tmp_path / name
        path.write_text('\n'.join(json.dumps(r) for r in rows) if lines else json.dumps(rows))
        return str(path)

    args = ['--probes', write('probes.json', probes, lines=False),
            '--ledger', str(pe.ledger_path(tmp_path)),
            '--checks', write('checks.jsonl', checks)]
    assert acc.main(args + ['--receipts', write('r.jsonl', receipts)]) == 0
    assert json.loads(capsys.readouterr().out)['coverage'] == '7/7'
    assert acc.main(args + ['--receipts', write('r.jsonl', receipts), '--limit', '30']) == 1
    capsys.readouterr()
    assert acc.main(args) == 2
