"""Grant observations must describe refusals without becoming a launch gate."""
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shantytown import grants


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / 'grants'
    directory.mkdir()
    (directory / 'commands.json').write_text(json.dumps([
        {'name': 'memory.query', 'reach': 'read'},
        {'name': 'memory.record', 'reach': 'write'},
        {'name': 'home.play', 'reach': 'outward'},
    ]))
    (directory / 'lifegraph.toml').write_text(
        Path('examples/grants/lifegraph.toml').read_text())
    return tmp_path


def test_resolution_precedence_and_heuristic_cannot_add_authority(root):
    seed = {'id': 'test-1', 'labels': ['lifegraph']}
    parent = {'commands': [{'name': 'home.play', 'bound': {'device': 'speaker'}}]}
    grant = grants.resolve(root, seed, parent_grant=parent, principal='worker')
    assert (grant['rule'], grant['template']) == (2, 'lifegraph')
    assert grant['commands'][1]['bound'] == {'subject': 'test-1', 'principal': 'worker'}
    seed['labels'] = ['grant:lifegraph']
    grant = grants.resolve(root, seed, assignment={'assigned_by': 'admin',
        'add': ['home.play'], 'remove': ['memory.query']})
    assert grant['rule'] == 1 and grant['assigned_by'] == 'admin'
    assert 'memory.query' not in [c['name'] for c in grant['commands']]
    assert grant['removed'] == [{'name': 'home.play', 'reason': 'unresolvable-bind'}]
    assert grants.resolve(root, {'id': 'child'}, parent_grant=parent)['rule'] == 3
    default = grants.resolve(root, {'id': 'child'}, heuristic={
        'knowledge': ['context'], 'commands': ['home.play']})
    assert default['rule'] == 5 and default['heuristic'] == 'not-used'
    assert default['knowledge'] == ['context']
    assert [c['name'] for c in default['commands']] == ['memory.query']


@pytest.mark.parametrize('value,reason', [(None, 'unresolvable-bind'),
    (['one', 'two'], 'ambiguous-bind')])
def test_missing_and_ambiguous_binds_remove_only_observed_command(root, value, reason):
    grant = grants.resolve(root, {'id': value, 'labels': ['lifegraph']})
    assert grant['removed'] == [{'name': 'memory.record', 'reason': reason}]
    assert bool(grant['asks']) == (reason == 'ambiguous-bind')
    if grant['asks']:
        assert grant['asks'][0]['default'] == 'one'


def test_digest_is_stable_across_key_order():
    assert grants.digest({'b': {'y': 2, 'x': 1}, 'a': 1}) == grants.digest(
        {'a': 1, 'b': {'x': 1, 'y': 2}, 'digest': 'ignored'})


def test_non_admin_assignment_is_refused_before_tracker_write(root):
    args = SimpleNamespace(grant_action='assign', root=root)
    with pytest.raises(ValueError, match='administrator'):
        grants.command(args, None, role='worker')


@pytest.mark.parametrize("deadline", [1800000000, None])
def test_failed_resolver_falls_back_without_stopping_job_and_file_is_private(root, deadline):
    def broken(*args, **kwargs):
        raise ValueError('private seed data')
    rec = {'name': 'eph-task-123abc', 'item': 'test-1', 'deadline': deadline}
    grant = grants.bind_job(root, rec, {}, resolver=broken)
    assert grant['rule'] == 5 and grant['error'] == 'ValueError'
    assert 'private seed data' not in grants.briefing(grant)
    assert 'fallback: ValueError' in grants.briefing(grant)
    path = Path(rec['grant_path'])
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())['digest'] == grants.digest(grant)


def test_dry_run_has_briefing_but_no_file(root):
    rec = {'name': 'eph-task-123abc', 'item': 'test-1', 'deadline': 1800000000}
    grants.bind_job(root, rec, {'id': 'test-1'}, persist=False)
    assert 'Grant (observe): rule 5 default' in grants.briefing(rec['grant'])
    assert not (root / 'ephemeral').exists()


def test_stats_distinguishes_missing_empty_result_and_unknown(root, monkeypatch):
    from shantytown import ephemeral
    rec = {'name': 'eph-task-123abc', 'item': 'test-1', 'deadline': 1800000000}
    grant = grants.bind_job(root, rec, {'id': 'test-1'})
    monkeypatch.setattr(ephemeral, 'records', lambda root, **_: [rec])
    assert grants.stats(root)['state'] == 'not-run'
    path = Path(rec['grant_path'] + '.observe.jsonl')
    path.write_text('')
    assert grants.stats(root)['state'] == 'empty'
    path.write_text(json.dumps({'grant_digest': grant['digest'], 'command': 'home.play',
        'verdict': 'would-refuse', 'reason': 'not-granted'}) + '\n')
    stats = grants.stats(root)
    assert stats['state'] == 'result'
    assert stats['would_refuse_commands'] == {'home.play': 1}
    assert stats['would_refuse'] == {'not-granted': 1}
    path.write_text('invalid json')
    assert grants.stats(root)['state'] == 'unknown'


def test_label_without_assignment_comment_is_not_rule_one(root):
    grant = grants.resolve(root, {'id': 'test-2', 'labels': ['grant:lifegraph']})
    assert grant['rule'] != 1 and grant.get('assignment_unverified') is True
    assert grant['assigned_by'] is None


@pytest.mark.parametrize('invalid', [
    [], None, 'record', 1,
    {'command': []}, {'command': {}}, {'command': None},
    {'verdict': []}, {'verdict': None},
    {'reason': []}, {'reason': {}}, {'reason': None},
    {'grant_digest': []}, {'grant_digest': None},
])
def test_stats_invalid_observe_record_is_unknown(root, monkeypatch, invalid):
    from shantytown import ephemeral
    rec = {'name': 'eph-task-123abc', 'item': 'test-1', 'deadline': 1800000000}
    grant = grants.bind_job(root, rec, {'id': 'test-1'})
    monkeypatch.setattr(ephemeral, 'records', lambda root, **_: [rec])
    row = {'grant_digest': grant['digest'], 'command': 'home.play',
           'verdict': 'would-refuse', 'reason': 'not-granted'}
    if isinstance(invalid, dict):
        row.update(invalid)
    else:
        row = invalid
    Path(rec['grant_path'] + '.observe.jsonl').write_text(json.dumps(row) + '\n')
    result = grants.stats(root)
    assert result['state'] == 'unknown'
    assert result['unknown_logs'] == 1
    assert result['calls'] == 0
    assert result['would_refuse'] == {}
    assert result['would_refuse_commands'] == {}


def test_act_reach_commands_are_a_valid_catalog(root):
    rows = json.loads((root / 'grants' / 'commands.json').read_text())
    rows.append({'name': 'home.pause', 'reach': 'act'})
    (root / 'grants' / 'commands.json').write_text(json.dumps(rows))
    commands, coverage = grants.catalog(root)
    assert coverage == 'snapshot' and 'home.pause' in [c['name'] for c in commands]


def _assignment(template, by):
    return grants.ASSIGNMENT + json.dumps({'template': template, 'add': [], 'remove': [],
                                           'assigned_by': by}, sort_keys=True)


def test_assignment_attribution_is_the_tracker_author_not_the_body():
    admins = frozenset({'sattler'})
    real = {'author': 'sattler', 'body': _assignment('lifegraph', 'sattler')}
    # A board writer forging an administrator's name in the body.
    forged = {'author': 'mallory', 'body': _assignment('lifegraph', 'sattler')}
    # An administrator's own comment that names someone else is not attributable.
    mismatched = {'author': 'sattler', 'body': _assignment('lifegraph', 'someone')}
    assert grants.assignment_from([forged], 'lifegraph', admins) == {}
    assert grants.assignment_from([mismatched], 'lifegraph', admins) == {}
    assert grants.assignment_from([real], 'lifegraph', admins)['assigned_by'] == 'sattler'
    # A later forgery neither masks nor replaces the real assignment.
    forged_other = {'author': 'mallory', 'body': _assignment('other', 'sattler')}
    assert grants.assignment_from([real, forged_other], 'lifegraph', admins)['assigned_by'] == 'sattler'
    # No recorded author (files backend) or no administrator set: no rule 1.
    assert grants.assignment_from([{'body': real['body']}], 'lifegraph', admins) == {}
    assert grants.assignment_from([real], 'lifegraph', frozenset()) == {}
    assert grants.assignment_from([real['body']], 'lifegraph', admins) == {}


def test_forged_assignment_does_not_reach_rule_one(root):
    forged = {'author': 'mallory', 'body': _assignment('lifegraph', 'sattler')}
    assignment = grants.assignment_from([forged], 'lifegraph', frozenset({'sattler'}))
    grant = grants.resolve(root, {'id': 'test-3', 'labels': ['grant:lifegraph']},
                           assignment=assignment)
    assert grant['rule'] != 1 and grant.get('assignment_unverified') is True


def test_recursive_parent_inherits_spawning_context(root, monkeypatch):
    seeds = {
        'child': {'id': 'child', 'parent': 'middle'},
        'middle': {'id': 'middle', 'parent': 'parent'},
        'parent': {'id': 'parent', 'labels': ['lifegraph']},
    }
    template = root / 'grants' / 'lifegraph.toml'
    template.write_text(template.read_text().replace(
        'principal = "pendant.principal"',
        'principal = "pendant.principal"\njob = "pendant.job"'))
    monkeypatch.setattr(grants, 'read_seed', lambda tracker, item: seeds[item])
    grant = grants.resolve_item(root, object(), 'child', job='eph-task-123abc',
                                principal='worker', deadline=1800000000)
    assert grant['rule'] == 3
    assert grant['commands'][1]['bound'] == {
        'subject': 'parent', 'principal': 'worker', 'job': 'eph-task-123abc'}
    assert grant['expires'] == datetime.fromtimestamp(1800000000, timezone.utc).isoformat()


@pytest.mark.parametrize('bounds,expected', [([True], 1.0), ([False], 0.0),
                                          ([True, False], 0.5)])
def test_stats_counts_bound_and_unbound_act_commands(root, monkeypatch, bounds, expected):
    from shantytown import ephemeral
    commands = [{'name': f'home.command{i}', 'reach': 'act',
                 'bound': {'device': 'speaker'} if bound else {}}
                for i, bound in enumerate(bounds)]
    commands.append({'name': 'memory.query', 'reach': 'read', 'bound': {}})
    rec = {'name': 'eph-task-123abc', 'grant': {
        'rule_name': 'template', 'commands': commands}}
    monkeypatch.setattr(ephemeral, 'records', lambda root, **_: [rec])
    assert grants.stats(root)['bound_argument_share'] == expected
