"""Scoped job declarations: adversarial RDF cells and complete-read controls."""
import copy
import io
import json
import urllib.error

import pytest

from shantytown import quipu_jobs as q

JOB = 'urn:example:job'
EVENT = 'urn:example:occurrences'
SCHEDULE = 'urn:example:schedule'


def catalogue():
    rows = []
    def fact(s, p, o, iri=False, datatype=q.XSD+'string'):
        row = dict(s=s, p=p, o=o, subjectIRI=True, objectIRI=iri)
        if not iri:
            row['datatype'] = datatype
        rows.append(row)
    for s, kind in ((JOB, 'Action'), (EVENT, 'Event'), (SCHEDULE, 'Schedule')):
        fact(s, q.RDF_TYPE, q.SCHEMA+kind, True)
    fact(EVENT, q.SCHEMA+'eventSchedule', SCHEDULE, True)
    fact(EVENT, q.SCHEMA+'potentialAction', JOB, True)
    for field, value in (('name', 'review'), ('identifier', 'revision1')):
        fact(JOB, q.SCHEMA+field, value)
    fact(JOB, q.QUECHUA+'sourceKind', 'declared')
    fact(JOB, q.QUECHUA+'owner', 'operator')
    fact(JOB, q.QUECHUA+'enabled', True, datatype=q.XSD+'boolean')
    fact(JOB, q.SCHEMA+'location', 'urn:example:host', True)
    fact(JOB, q.SCHEMA+'target', 'urn:example:manifest:revision1', True)
    fact(SCHEDULE, q.SCHEMA+'repeatFrequency', 'PT10M', datatype=q.XSD+'duration')
    fact(SCHEDULE, q.SCHEMA+'scheduleTimezone', 'UTC')
    fact(SCHEDULE, q.SCHEMA+'startDate', '2026-01-01T00:00:00Z', datatype=q.XSD+'dateTime')
    return dict(count=len(rows), rows=rows, truncated=False)


def row_for(body, predicate):
    return next(r for r in body['rows'] if r['p'] == predicate)


def weekly_catalogue():
    body = catalogue()
    row_for(body, q.SCHEMA+'repeatFrequency')['o'] = 'P7D'
    row_for(body, q.SCHEMA+'scheduleTimezone')['o'] = 'America/New_York'
    row_for(body, q.SCHEMA+'startDate')['o'] = '2026-10-26T09:17:00-04:00'
    row_for(body, q.QUECHUA+'enabled')['o'] = False
    body['rows'].extend([
        dict(s=SCHEDULE, p=q.SCHEMA+'byDay', o=q.SCHEMA+'Monday',
             subjectIRI=True, objectIRI=True),
        dict(s=SCHEDULE, p=q.SCHEMA+'startTime', o='09:17:00',
             subjectIRI=True, objectIRI=False, datatype=q.XSD+'time'),
    ])
    body['count'] = len(body['rows'])
    return body


def test_weekly_declaration_is_explicit_civil_time_not_elapsed_seconds():
    from dataclasses import asdict
    body = weekly_catalogue()
    before = copy.deepcopy(body)
    job, = q.decode_catalogue(body)
    assert isinstance(job, q.CalendarDeclaredJob)
    assert (job.interval_s, job.weekday, job.local_time, job.anchor_s, job.enabled) == (
        None, 0, '09:17', 1793020620, False)
    assert body == before
    fixed, = q.decode_catalogue(catalogue())
    assert 'weekday' not in asdict(fixed) and 'local_time' not in asdict(fixed)
    assert asdict(fixed)['interval_s'] == 600  # preserve fixed JSON compatibility


@pytest.mark.parametrize('predicate,value', [
    ('repeatFrequency', 'P1D'), ('repeatFrequency', 'PT168H'),
    ('startTime', '9:17:00'), ('startTime', '09:17:01'),
    ('startTime', '09:17:00Z'), ('startTime', '09:17:00.1'),
    ('byDay', q.SCHEMA+'Funday'),
    ('startDate', '2026-10-27T09:17:00-04:00'),
    ('startDate', '2026-10-26T10:17:00-04:00'),
    ('startDate', '2026-10-26T09:17:00-05:00'),
])
def test_weekly_mutations_cannot_be_treated_as_fixed_or_shifted(predicate, value):
    body = weekly_catalogue()
    row_for(body, q.SCHEMA+predicate)['o'] = value
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('predicate', ['byDay', 'startTime'])
def test_partial_or_multivalued_calendar_qualifiers_refuse(predicate):
    body = weekly_catalogue()
    body['rows'] = [r for r in body['rows'] if r['p'] != q.SCHEMA+predicate]
    body['count'] = len(body['rows'])
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)
    body = weekly_catalogue()
    extra = dict(row_for(body, q.SCHEMA+predicate))
    extra['o'] = q.SCHEMA+'Tuesday' if predicate == 'byDay' else '10:17:00'
    body['rows'].append(extra)
    body['count'] += 1
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('predicate', ['byDay', 'startTime'])
def test_weekly_rdf_term_kind_is_not_lexical_guessing(predicate):
    body = weekly_catalogue()
    row = row_for(body, q.SCHEMA+predicate)
    row.update(objectIRI=not row['objectIRI'], datatype=q.XSD+'string')
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('anchor,time', [
    ('2026-11-01T01:30:00-04:00', '01:30:00'),
    ('2026-11-01T01:30:00-05:00', '01:30:00'),
    ('2026-03-08T02:30:00-05:00', '02:30:00'),
])
def test_calendar_gap_and_overlap_anchor_refuse(anchor, time):
    body = weekly_catalogue()
    row_for(body, q.SCHEMA+'byDay')['o'] = q.SCHEMA+'Sunday'
    row_for(body, q.SCHEMA+'startTime')['o'] = time
    row_for(body, q.SCHEMA+'startDate')['o'] = anchor
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('as_json', [False, True])
def test_weekly_cli_keeps_unknown_runtime_and_explicit_cadence(
        tmp_path, monkeypatch, capsys, as_json):
    from shantytown import cli, jobs
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(weekly_catalogue()))
    monkeypatch.setattr(jobs, 'load', lambda *a: pytest.fail('read local TOML'))
    argv = ['--root', str(tmp_path), 'work', 'jobs', '--graph',
            'urn:example:catalogue', '--expect-job', JOB]
    assert cli.main(argv + (['--json'] if as_json else []) + ['list']) == 0
    out = capsys.readouterr().out
    if as_json:
        data = json.loads(out)
        assert data['jobs'][0]['interval_s'] is None
        assert data['jobs'][0]['weekday'] == 0 and data['jobs'][0]['local_time'] == '09:17'
        assert all(data[k] == 'UNKNOWN' for k in (
            'executable_admission', 'signed_run_status', 'firing_eligibility'))
    else:
        assert 'weekly Monday 09:17' in out and 'None' not in out
    assert not list(tmp_path.rglob('*'))


def test_decode_uses_actual_rdf_kinds_and_preserves_disabled_declarations():
    body = catalogue()
    before = copy.deepcopy(body)
    job, = q.decode_catalogue(body)
    assert (job.iri, job.host, job.target, job.interval_s, job.anchor_s) == (
        JOB, 'urn:example:host', 'urn:example:manifest:revision1', 600, 1767225600)
    assert body == before, 'read/parse must not mutate the snapshot'
    row_for(body, q.QUECHUA+'enabled')['o'] = False
    disabled, = q.decode_catalogue(body)
    assert disabled.enabled is False and disabled.iri == job.iri


@pytest.mark.parametrize('predicate', [q.SCHEMA+'name', q.SCHEMA+'identifier',
    q.QUECHUA+'owner', q.QUECHUA+'sourceKind', q.QUECHUA+'enabled',
    q.SCHEMA+'location', q.SCHEMA+'target', q.SCHEMA+'eventSchedule',
    q.SCHEMA+'potentialAction', q.SCHEMA+'startDate', q.SCHEMA+'scheduleTimezone'])
def test_missing_field_does_not_drop_a_job_into_an_empty_success(predicate):
    body = catalogue()
    body['rows'] = [r for r in body['rows'] if r['p'] != predicate]
    body['count'] = len(body['rows'])
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('predicate', [q.SCHEMA+'location', q.SCHEMA+'target'])
def test_uri_looking_literal_is_not_an_admitted_iri(predicate):
    body = catalogue()
    row_for(body, predicate).update(o='https://example.org/command', objectIRI=False,
                                    datatype=q.XSD+'string')
    with pytest.raises(q.JobRefused, match='RDF term kind'):
        q.decode_catalogue(body)


def test_duplicate_revision_refuses_instead_of_selecting_one():
    body = catalogue()
    row = dict(row_for(body, q.SCHEMA+'identifier'), o='revision2')
    body['rows'].append(row)
    body['count'] += 1
    with pytest.raises(q.JobRefused, match='exactly one'):
        q.decode_catalogue(body)


@pytest.mark.parametrize('value,datatype', [('true', q.XSD+'string'), ('maybe', q.XSD+'boolean')])
def test_nonempty_string_is_not_true_enablement(value, datatype):
    body = catalogue()
    row_for(body, q.QUECHUA+'enabled').update(o=value, datatype=datatype)
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('anchor', ['2026-01-01T00:00:00', '2026-01-01T00:00:00-00:00',
                                    '2026-01-01T00:00:00.000000001Z', '2026-02-30T00:00:00Z'])
def test_naive_unknown_offset_fractional_or_invalid_anchor_refuses(anchor):
    body = catalogue()
    row_for(body, q.SCHEMA+'startDate')['o'] = anchor
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


@pytest.mark.parametrize('duration', ['PT0S', '-PT1M', 'PT1S', 'P1M', 'P', 'P1DT', 'not-a-duration'])
def test_unsupported_interval_is_not_approximated(duration):
    body = catalogue()
    row_for(body, q.SCHEMA+'repeatFrequency')['o'] = duration
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


def test_invalid_zone_refuses_and_calendar_qualifier_cannot_be_ignored():
    body = catalogue()
    row_for(body, q.SCHEMA+'scheduleTimezone')['o'] = 'Invalid/Nowhere'
    with pytest.raises(q.JobRefused, match='timezone'):
        q.decode_catalogue(body)
    body = catalogue()
    body['rows'].append(dict(s=SCHEDULE, p=q.SCHEMA+'byDay', o=q.SCHEMA+'Monday',
                             subjectIRI=True, objectIRI=True))
    body['count'] += 1
    with pytest.raises(q.JobRefused, match='exactly one'):
        q.decode_catalogue(body)


@pytest.mark.parametrize('change', [dict(truncated=True), dict(count=0, rows=[]),
                                   dict(error='HTTP408'), dict(count=999), dict(truncated=None)])
def test_partial_failed_or_empty_snapshot_is_unknown(change):
    body = catalogue()
    body.update(change)
    with pytest.raises(q.JobsUnavailable):
        q.decode_catalogue(body)


def test_loss_of_query_typing_capability_is_unknown():
    body = catalogue()
    body['rows'][0].pop('objectIRI')
    with pytest.raises(q.JobsUnavailable):
        q.decode_catalogue(body)


class Response(io.BytesIO):
    pass


def test_transport_always_uses_explicit_graph_verbose_and_bounded_projection(monkeypatch):
    seen = []
    def answer(req, timeout):
        seen.append((req, timeout))
        return Response(json.dumps(catalogue()).encode())
    monkeypatch.setattr(q.urllib.request, 'urlopen', answer)
    jobs = q.JobCatalogue('urn:example:catalogue', server='http://localhost:3030').read()
    req, timeout = seen[0]
    assert len(jobs) == 1 and timeout == 10
    body = json.loads(req.data)
    assert body['graph'] == 'urn:example:catalogue' and body['verbose'] is True
    assert 'DATATYPE(?o)' in body['query'] and 'isIRI(?o)' in body['query']
    assert body['query'].endswith('LIMIT 4097')
    assert req.get_header('X-quipu-client') == 'st-jobs'


def test_http_refusal_does_not_retry_or_fall_back_to_default_graph(monkeypatch):
    calls = []
    def refused(req, timeout):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, 408, 'timeout', {}, None)
    monkeypatch.setattr(q.urllib.request, 'urlopen', refused)
    with pytest.raises(q.JobsUnavailable):
        q.JobCatalogue('urn:example:catalogue', server='http://localhost:3030').read()
    assert len(calls) == 1


def test_missing_graph_refuses_before_http(monkeypatch):
    monkeypatch.setattr(q.urllib.request, 'urlopen', lambda *a, **k: pytest.fail('network'))
    with pytest.raises(q.JobRefused):
        q.JobCatalogue('')


def test_orphaned_job_cannot_disappear_when_occurrence_type_is_removed():
    body = catalogue()
    body['rows'] = [r for r in body['rows'] if r['s'] != EVENT]
    body['count'] = len(body['rows'])
    with pytest.raises(q.JobsUnavailable):
        q.decode_catalogue(body)


def test_same_job_name_on_two_hosts_is_not_a_conflicting_identity():
    body = catalogue()
    second = copy.deepcopy(body['rows'])
    for row in second:
        row['s'] += ':other'
        if row['objectIRI'] and row['o'].startswith('urn:example:'):
            row['o'] += ':other'
    body['rows'] += second
    body['count'] = len(body['rows'])
    assert len(q.decode_catalogue(body)) == 2


def test_receiver_does_not_accept_a_pre_epoch_slot_anchor():
    body = catalogue()
    row_for(body, q.SCHEMA+'startDate')['o'] = '1960-01-01T00:00:00Z'
    with pytest.raises(q.JobRefused, match='epoch'):
        q.decode_catalogue(body)


def test_graph_cli_lists_typed_declarations_without_loading_toml(tmp_path, monkeypatch, capsys):
    from shantytown import cli, jobs
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(catalogue()))
    monkeypatch.setattr(jobs, 'load', lambda *a: pytest.fail('graph mode read local TOML'))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                     'urn:example:catalogue', '--expect-job', JOB, 'list']) == cli.OK
    out = capsys.readouterr().out
    assert 'revision1' in out and '1 required identities verified' in out
    assert 'signed run status are UNKNOWN' in out
    assert not list(tmp_path.rglob('*')), 'read-only command created local state'


def test_graph_cli_deletion_control_does_not_accept_another_live_job(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(catalogue()))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                     'urn:example:catalogue', '--expect-job', 'urn:example:removed',
                     'list']) == cli.CANNOT_TELL
    assert 'required job identities missing' in capsys.readouterr().err


@pytest.mark.parametrize('verb', [['list'], ['check'], ['run', 'review'], ['history', 'review']])
def test_graph_cli_never_falls_back_to_toml_on_unavailable_or_unimplemented_lane(
        tmp_path, monkeypatch, capsys, verb):
    from shantytown import cli, jobs
    monkeypatch.setattr(jobs, 'load', lambda *a: pytest.fail('unsafe TOML fallback'))
    def unavailable(self):
        raise q.JobsUnavailable('measured query refusal')
    monkeypatch.setattr(q.JobCatalogue, 'read', unavailable)
    rc = cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                   'urn:example:catalogue', *verb])
    assert rc in (cli.CANNOT_TELL, cli.REFUSED)
    assert capsys.readouterr().err


def test_graph_check_cannot_claim_would_fire_from_declarations_alone(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(catalogue()))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                     'urn:example:catalogue', 'check', 'review']) == cli.CANNOT_TELL
    out = capsys.readouterr().out
    assert 'firing eligibility is UNKNOWN' in out
    assert 'would fire' not in out and 'Membership coverage: UNKNOWN' in out


@pytest.mark.parametrize('verb,expected_rc', [('list', 0), ('check', 2)])
def test_json_catalogue_retains_typed_values_and_unknown_runtime(
        tmp_path, monkeypatch, capsys, verb, expected_rc):
    from shantytown import cli, jobs
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(catalogue()))
    monkeypatch.setattr(jobs, 'load', lambda *a: pytest.fail('JSON read local TOML'))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                     'urn:example:catalogue', '--expect-job', JOB, '--json', verb]) == expected_rc
    data = json.loads(capsys.readouterr().out)
    assert data['schema_version'] == 1 and data['source'] == 'declarations_only'
    assert data['membership'] == {'status': 'required_identities_verified', 'required': [JOB]}
    assert data['jobs'][0]['enabled'] is True
    assert data['jobs'][0]['interval_s'] == 600
    assert data['jobs'][0]['iri'] == JOB
    assert all(data[key] == 'UNKNOWN' for key in
               ('executable_admission', 'signed_run_status', 'firing_eligibility'))
    assert not list(tmp_path.rglob('*'))


def test_json_deletion_control_never_emits_healthy_catalogue(tmp_path, monkeypatch, capsys):
    from shantytown import cli
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(catalogue()))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--graph',
                     'urn:example:catalogue', '--expect-job', 'urn:example:removed',
                     '--json', 'list']) == cli.CANNOT_TELL
    result = capsys.readouterr()
    assert result.out == '' and 'required job identities missing' in result.err


def test_json_without_graph_refuses_before_local_execution(tmp_path, monkeypatch, capsys):
    from shantytown import cli, jobs
    monkeypatch.setattr(jobs, 'load', lambda *a: pytest.fail('JSON fell back to TOML'))
    assert cli.main(['--root', str(tmp_path), 'work', 'jobs', '--json', 'list']) == cli.REFUSED
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('factory', [catalogue, weekly_catalogue])
def test_verbose_typed_literals_decode_without_mutating_response(factory, monkeypatch):
    body = factory()
    expected = q.decode_catalogue(body)
    for row in body['rows']:
        if not row['objectIRI']:
            row['o'] = {'value': row['o'], 'datatype': row['datatype']}
    original = copy.deepcopy(body)
    assert q.decode_catalogue(body) == expected
    assert body == original
    # Exercise the real transport boundary, still with explicit verbose scope.
    monkeypatch.setattr(q.urllib.request, 'urlopen',
                        lambda req, timeout: Response(json.dumps(body).encode()))
    assert q.JobCatalogue('urn:example:catalogue', server='http://127.0.0.1:1').read() == expected


@pytest.mark.parametrize('cell', [
    {'value': 'PT10M', 'datatype': q.XSD+'string'},
    {'value': 'PT10M'},
    {'value': 'PT10M', 'datatype': q.XSD+'duration', 'language': 'en'},
    {'value': {'value': 'PT10M'}, 'datatype': q.XSD+'duration'},
    {'value': ['PT10M'], 'datatype': q.XSD+'duration'},
    {'value': None, 'datatype': q.XSD+'duration'},
])
def test_verbose_literal_refuses_unknown_or_contradictory_wrappers(cell):
    body = catalogue()
    row_for(body, q.SCHEMA+'repeatFrequency')['o'] = cell
    with pytest.raises(q.JobsUnavailable):
        q.decode_catalogue(body)


def test_verbose_literal_cannot_relabel_an_iri():
    body = catalogue()
    row = row_for(body, q.SCHEMA+'target')
    row['datatype'] = q.XSD+'string'
    row['o'] = {'value': 'urn:example:manifest:revision1', 'datatype': q.XSD+'string'}
    with pytest.raises(q.JobsUnavailable, match='contradicts'):
        q.decode_catalogue(body)


def test_published_quechua_declaration_preserves_rdf_kinds_and_wire_body():
    body = catalogue()
    for row in body['rows']:
        if row['p'].startswith(q.QUECHUA):
            row['p'] = q.QUECHUA_CANONICAL + row['p'][len(q.QUECHUA):]
    before = copy.deepcopy(body)
    assert q.decode_catalogue(body) == q.decode_catalogue(catalogue())
    assert body == before


LEGACY = 'https://legacy.example/quechua/ns#'


@pytest.fixture
def legacy_namespace(monkeypatch):
    """A deployment whose stored facts still use an earlier namespace spelling
    declares it in [operator] vocabulary_aliases."""
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, 'current',
                        lambda root=None: config.OperatorPolicy(vocabulary_aliases=(LEGACY,)))


def test_conflicting_legacy_and_published_enablement_refuses(legacy_namespace):
    body = catalogue()
    row = copy.deepcopy(row_for(body, q.QUECHUA + 'enabled'))
    row.update(p=LEGACY + 'enabled', o=False)
    body['rows'].append(row)
    body['count'] = len(body['rows'])
    with pytest.raises(q.JobRefused, match='exactly one'):
        q.decode_catalogue(body)


CROSSWALK = 'docs/vocabulary/quechua-reader-ownership.json'


def crosswalk_rows():
    """The published crosswalk's reader-owned terms, copied verbatim with their
    old IRIs. It lives under docs/ because it quotes another project's earlier
    namespace, which no product source may name. A test that rewrote the old
    IRIs would only check itself against itself."""
    from pathlib import Path
    return json.loads((Path(__file__).parent.parent / CROSSWALK).read_text())


def _split(iri):
    head, _, term = iri.rpartition('#')
    return head + '#', term


def test_crosswalk_keeps_published_old_and_canonical_iris():
    rows = crosswalk_rows()
    assert {_split(row['new'])[1] for row in rows} == {'blockedOn', 'enabled', 'owner', 'sourceKind'}
    assert all(row['new'] == q.QUECHUA_CANONICAL + _split(row['new'])[1] for row in rows)
    old_namespaces = {_split(row['old'])[0] for row in rows}
    # One earlier namespace, distinct from the canonical one, spelling the same terms.
    assert len(old_namespaces) == 1 and q.QUECHUA_CANONICAL not in old_namespaces
    assert all(_split(row['old'])[1] == _split(row['new'])[1] for row in rows)


def test_configuring_the_published_old_namespace_reads_every_crosswalk_term(monkeypatch):
    from shantytown import config, operator_policy, seeds_plate
    rows = crosswalk_rows()
    old, = {_split(row['old'])[0] for row in rows}
    monkeypatch.setattr(operator_policy, 'current', lambda root=None: config.OperatorPolicy(
        vocabulary_aliases=(old,)))
    actual = dict(q._read_aliases())
    canonical, *legacy = seeds_plate.blocked_on()
    assert canonical == q.QUECHUA_CANONICAL + 'blockedOn'
    actual.update({iri: canonical for iri in legacy})
    assert actual == {row['old']: row['new'] for row in rows}


def test_each_configured_alias_reads_every_crosswalk_term(monkeypatch):
    from shantytown import config, operator_policy, seeds_plate
    first, second = 'https://first.example/quechua/ns#', 'https://second.example/vocab/'
    monkeypatch.setattr(operator_policy, 'current', lambda root=None: config.OperatorPolicy(
        vocabulary_aliases=(first, second)))
    actual = dict(q._read_aliases())
    canonical, *legacy = seeds_plate.blocked_on()
    assert canonical == q.QUECHUA_CANONICAL + 'blockedOn'
    actual.update({iri: canonical for iri in legacy})
    terms = [_split(row['new'])[1] for row in crosswalk_rows()]
    expected = {ns + term: q.QUECHUA_CANONICAL + term for ns in (first, second) for term in terms}
    assert actual == expected


def test_no_alias_is_read_without_configuration(monkeypatch):
    from shantytown import config, operator_policy, seeds_plate
    monkeypatch.setattr(operator_policy, 'current', lambda root=None: config.OperatorPolicy())
    assert q._read_aliases() == {}
    assert seeds_plate.blocked_on() == (q.QUECHUA_CANONICAL + 'blockedOn',)


def test_legacy_spelling_is_read_only_when_configured(legacy_namespace, monkeypatch):
    body = catalogue()
    for row in body['rows']:
        if row['p'].startswith(q.QUECHUA_CANONICAL):
            row['p'] = LEGACY + row['p'][len(q.QUECHUA_CANONICAL):]
    assert len(q.decode_catalogue(copy.deepcopy(body))) == len(q.decode_catalogue(catalogue()))
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, 'current', lambda root=None: config.OperatorPolicy())
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


def one_shot_catalogue():
    body = catalogue()
    body['rows'].append(dict(s=SCHEDULE, p=q.SCHEMA+'repeatCount', o=1,
        subjectIRI=True, objectIRI=False, datatype=q.XSD+'integer'))
    body['count'] += 1
    return body


def test_single_occurrence_is_explicit_and_keeps_runtime_unknown():
    from dataclasses import asdict
    job, = q.decode_catalogue(one_shot_catalogue())
    assert isinstance(job, q.SingleOccurrenceDeclaredJob)
    assert job.repeat_count == 1 and job.interval_s is None
    assert job.anchor_s == 1767225600
    assert 'repeat_count' not in asdict(q.decode_catalogue(catalogue())[0])


@pytest.mark.parametrize('value', [0, 2, True, 1.0, '01', '+1', '1.0'])
def test_single_occurrence_refuses_other_counts(value):
    body = one_shot_catalogue()
    row_for(body, q.SCHEMA+'repeatCount')['o'] = value
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)


def test_single_occurrence_refuses_wrong_type_and_calendar_mix():
    for change in ('type', 'calendar', 'duplicate'):
        body = one_shot_catalogue()
        if change == 'type':
            row_for(body, q.SCHEMA+'repeatCount')['datatype'] = q.XSD+'string'
        elif change == 'calendar':
            body['rows'].append(dict(s=SCHEDULE, p=q.SCHEMA+'byDay', o=q.SCHEMA+'Monday', subjectIRI=True, objectIRI=True))
        else:
            extra = dict(row_for(body, q.SCHEMA+'repeatCount')); extra['o'] = 2
            body['rows'].append(extra)
        body['count'] = len(body['rows'])
        with pytest.raises(q.JobRefused):
            q.decode_catalogue(body)


@pytest.mark.parametrize('as_json', [False, True])
def test_single_occurrence_cli_preserves_runtime_unknown(tmp_path, monkeypatch, capsys, as_json):
    from shantytown import cli
    monkeypatch.setattr(q.JobCatalogue, 'read', lambda self: q.decode_catalogue(one_shot_catalogue()))
    argv = ['--root', str(tmp_path), 'work', 'jobs', '--graph', 'urn:example:catalogue', '--expect-job', JOB]
    assert cli.main(argv + (['--json'] if as_json else []) + ['list']) == 0
    out = capsys.readouterr().out
    if as_json:
        body = json.loads(out)
        assert body['jobs'][0]['repeat_count'] == 1
        assert body['jobs'][0]['interval_s'] is None
        assert all(body[k] == 'UNKNOWN' for k in ('executable_admission', 'signed_run_status', 'firing_eligibility'))
    else:
        assert 'once at UTC epoch 1767225600' in out and 'None' not in out
    assert not list(tmp_path.rglob('*'))


def test_single_occurrence_cannot_hide_boolean_cell_by_rdf_set_equality():
    body = one_shot_catalogue()
    extra = dict(row_for(body, q.SCHEMA+'repeatCount')); extra['o'] = True
    body['rows'].append(extra); body['count'] += 1
    with pytest.raises(q.JobRefused):
        q.decode_catalogue(body)
