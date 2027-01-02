"""The signed-choice executor, driven by real in-memory passkey signatures."""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from pyshacl import validate
from rdflib import Graph

from shantytown import actor_identity
from shantytown import decision_execution as de
from shantytown.br import TrackerUpdateError, UpdateConflict, UpdateIndeterminate

ROOT = Path(__file__).parents[1]
SHAPES = Path(__file__).parents[1] / "docs/knowledge/decision-execution.shapes.ttl"
# Validate against the namespace declared by the published shape.
ONTO = str(dict(Graph().parse(SHAPES).namespaces())["a"])
NONCE = 'ab' * 32
RECEIPT = de.RECEIPT + NONCE
OP = 'cd' * 32
ITEM = 'https://board.example/item/demo-1'
AT = '2026-12-20T10:00:00Z'


def signer(kind='es256'):
    if kind == 'eddsa':
        key = ed25519.Ed25519PrivateKey.generate()
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return key.sign, bytes.fromhex('a4010103272006215820') + raw
    key = ec.generate_private_key(ec.SECP256R1())
    n = key.public_key().public_numbers()
    cose = (bytes.fromhex('a5010203262001215820') + n.x.to_bytes(32, 'big')
            + bytes.fromhex('225820') + n.y.to_bytes(32, 'big'))
    return (lambda data: key.sign(data, ec.ECDSA(hashes.SHA256()))), cose


def policy(cose, **changes):
    return de.Policy(**{**dict(
        server='https://graph.example', audience='store-1', origin='https://sign.example',
        rp_id='sign.example', actor='urn:human:operator', signer='c2lnbmVy', cose_key=cose.hex(),
        label='decided:operator', writer='executor', request_graph='urn:g:requests',
        answer_graph='urn:g:answers', item_graph='urn:g:items',
        item_prefix='https://board.example/item/', execution_graph='urn:g:executions',
        revision_predicate='https://schema.org/version', status_predicate='urn:p:status',
        open_status='urn:s:open'), **changes})


def ref(value):
    return {'kind': 'iri', 'value': value}


def text(value):
    return {'kind': 'str', 'value': value}


def number(value):
    return {'kind': 'int', 'value': value}


def challenge(p, revision=7, action='choose'):
    op, request = 'urn:rikuy:operation:' + OP, 'urn:request:1'
    D, slot = de.DECK, request + '#revision-2'
    return {'domain': de.DOMAIN, 'audience': p.audience, 'nonce': NONCE, 'origin': p.origin,
            'rp_id': p.rp_id, 'actor': p.actor, 'expires_at': 2000, 'proposal': {
                'signer': p.signer, 'graph': p.answer_graph, 'datums': [
                    {'s': op, 'p': de.RDF_TYPE, 'o': ref(D + 'Decision')},
                    {'s': op, 'p': D + 'request', 'o': ref(request)},
                    {'s': op, 'p': D + 'revision', 'o': number(2)},
                    {'s': op, 'p': D + 'seed', 'o': ref(ITEM)},
                    {'s': op, 'p': D + 'action', 'o': text(action)},
                    {'s': op, 'p': D + 'operationId', 'o': text(OP)},
                    {'s': op, 'p': D + 'optionLabel', 'o': text('Ship it, déjà vu')},
                    {'s': slot, 'p': D + 'decided', 'o': ref(op)}],
                'expect': [
                    {'graph': p.request_graph, 's': request, 'p': D + 'currentRevision', 'o': number(2)},
                    {'graph': p.answer_graph, 's': slot, 'p': D + 'decided', 'o': None},
                    {'graph': p.item_graph, 's': ITEM, 'p': p.revision_predicate, 'o': number(revision)},
                    {'graph': p.item_graph, 's': ITEM, 'p': p.status_predicate, 'o': ref(p.open_status)},
                    {'graph': p.answer_graph, 's': op, 'p': de.RDF_TYPE, 'o': None}]}}


def reply(sign, cose, c, *, flags=5, origin=None, client=None):
    message = de.signed_message(c)
    wanted = hashlib.sha256(de.CHALLENGE_DOMAIN + message).digest()
    raw = json.dumps({'type': 'webauthn.get', 'origin': origin or c['origin'],
                      'challenge': base64.urlsafe_b64encode(wanted).rstrip(b'=').decode(),
                      **(client or {})}).encode()
    data = hashlib.sha256(c['rp_id'].encode()).digest() + bytes([flags]) + bytes(4)
    receipt = {'challenge': c, 'content_hash': 'sha256:' + hashlib.sha256(message).hexdigest(),
               'cose_key': list(cose), 'scheme': 'x', 'authenticator_data': list(data),
               'client_data_json': list(raw), 'recorded_at': 1900,
               'signature': list(sign(data + hashlib.sha256(raw).digest()))}
    # The server's JSON object order is not the signed order.
    return json.loads(json.dumps({'found': True, 'verified': True, 'receipt_iri': RECEIPT,
                                  'receipt': receipt, 'tx': 4}, sort_keys=True))


class Store:
    """Receipt, record graph and SPARQL read, with the real Turtle parsed back."""

    def __init__(self, answer):
        self.answer, self.graph, self.writes = answer, Graph(), 0

    def receipt(self, nonce):
        assert nonce == NONCE
        return copy.deepcopy(self.answer)

    def knot(self, turtle, graph):
        assert graph == 'urn:g:executions'
        self.writes += 1
        self.graph.parse(data=turtle, format='turtle')

    def query(self, sparql):
        body = sparql.replace('GRAPH <urn:g:executions> ', '')
        return [{'p': str(r.p), 'o': {'value': str(r.o)} if getattr(r.o, 'datatype', None) else str(r.o)}
                for r in self.graph.query(body)]


class Tracker:
    def __init__(self, revision=7, error=None, land=True, author='executor'):
        self.revision, self.error, self.land, self.author = revision, error, land, author
        self.comments, self.updates = [], 0

    def prove_store(self):
        return SimpleNamespace(graph='urn:g:items', quipu_url='https://graph.example/')

    def show_with_comments(self, item):
        return None, {'id': item, 'revision': self.revision, 'comments': list(self.comments),
                      'comments_total': len(self.comments)}

    def update(self, item, *, add_labels, if_revision, transition_comment):
        assert (item, add_labels) == ('demo-1', ('decided:operator',))
        self.updates += 1
        if if_revision != self.revision:
            raise UpdateConflict({'code': 'CONFLICT'})
        if self.land:
            self.revision += 1
            self.comments.append({'author': self.author, 'created_at': AT, 'text': transition_comment})
        if self.error:
            raise self.error


@pytest.fixture(autouse=True)
def identity(tmp_path_factory, monkeypatch):
    """Install a synthetic identity policy; the real verifier reads it.

    The default is the trusted writer. `identity(None)` removes the policy, as
    on a host that has none. The key check itself is a local stand-in for `sd`.
    """
    home = tmp_path_factory.mktemp('identity')
    path, sd = home / 'identity.json', home / 'sd'
    monkeypatch.setattr(actor_identity, 'POLICY_PATH', path)
    monkeypatch.setattr(actor_identity, 'TRUSTED_POLICY_OWNER', os.getuid())
    monkeypatch.setattr(actor_identity.os, 'geteuid', lambda: 51001)
    for name in ('SHANTY_AGENT', 'SEEDS_ACTOR', 'QUIPU_AGENT'):
        monkeypatch.delenv(name, raising=False)

    def install(principal, /, **answer):
        path.unlink(missing_ok=True)
        if principal is None:
            return
        proof = {'authenticated': True, 'auth_class': 'attested_session', 'principal': principal,
                 'key_id': 'sha256:' + 'a' * 64, 'session': 'synthetic', **answer}
        sd.write_text(f"#!/bin/sh\ncat <<'END'\n{json.dumps(proof)}\nEND\n")
        sd.chmod(0o700)
        path.write_text(json.dumps({'version': 1, 'required': True, 'users': {'51001': {
            'principal': principal, 'home': str(home), 'endpoint': 'https://graph.example',
            'sd': str(sd)}}}))
        path.chmod(0o600)
    install('executor')
    return install


@pytest.fixture
def signed(tmp_path):
    sign, cose = signer()
    p = policy(cose)

    def run(tracker, store=None, **kw):
        store = store or Store(reply(sign, cose, challenge(p)))
        return de.execute(RECEIPT, policy=p, quipu=store, tracker=tracker, root=tmp_path,
                          onto=ONTO, now=lambda: '2026-12-21T00:00:00Z', **kw), store
    run.sign, run.cose, run.policy, run.root = sign, cose, p, tmp_path
    return run


def test_signed_message_matches_the_published_frozen_vector():
    """Quipu's own v1 vector: a drift here would refuse every real receipt."""
    s = 'https://example.org/answer/1'
    c = {'expires_at': 1792900000, 'domain': de.DOMAIN, 'audience': 'golden-store',
         'nonce': '0123456789abcdef' * 4, 'origin': 'https://sign.example.org',
         'rp_id': 'sign.example.org', 'actor': 'golden-human', 'proposal': {
             'graph': 'https://example.org/graph/answers', 'signer': 'Z29sZGVu', 'datums': [
                 {'s': s, 'p': 'https://example.org/said', 'o': text('approve')},
                 {'s': s, 'p': 'https://example.org/count', 'o': number(3)},
                 {'s': s, 'p': 'https://example.org/about', 'o': ref('https://example.org/item/1')}],
             'expect': [
                 {'graph': 'https://example.org/graph/items', 's': 'https://example.org/item/1',
                  'p': 'https://example.org/status', 'o': text('open')},
                 {'graph': 'https://example.org/graph/answers', 's': s,
                  'p': 'https://example.org/said', 'o': None}]}}
    message = de.signed_message(c)
    assert hashlib.sha256(message).hexdigest() == (
        '70c6e46b205c0917aedd8099aed098d885f3a448ce1b762b0a373991fa671677')


@pytest.mark.parametrize('kind', ['es256', 'eddsa'])
def test_a_choice_is_applied_recorded_and_replayed_once(tmp_path, kind):
    sign, cose = signer(kind)
    p = policy(cose)
    store, tracker = Store(reply(sign, cose, challenge(p))), Tracker()
    first, second = (de.execute(RECEIPT, policy=p, quipu=store, tracker=tracker, root=tmp_path,
                                onto=ONTO) for _ in range(2))
    assert first == second
    assert (first['outcome'], first['item'], first['item_revision'], first['result_revision'],
            first['receipt'], first['executed_at']) == ('succeeded', 'demo-1', 7, 8, RECEIPT, AT)
    assert (tracker.updates, store.writes, len(tracker.comments)) == (1, 1, 1)
    assert RECEIPT in tracker.comments[0]['text'] and 'déjà vu' in tracker.comments[0]['text']


def test_a_stale_revision_is_refused_and_stays_refused(signed):
    tracker = Tracker(revision=9)
    result, store = signed(tracker)
    assert (result['outcome'], result['result_revision']) == ('refused-stale-revision', 9)
    assert tracker.updates == 0 and not tracker.comments
    tracker.revision = 7   # even a rolled-back item cannot revive a refusal
    assert signed(tracker, store)[0]['outcome'] == 'refused-stale-revision'
    assert tracker.updates == 0


def test_a_concurrent_edit_is_refused_by_the_guarded_write(signed):
    class Raced(Tracker):
        def update(self, *a, **kw):
            self.revision += 1
            super().update(*a, **kw)
    result, _ = signed(Raced())
    assert result['outcome'] == 'refused-stale-revision'


def test_a_lost_reply_reconciles_without_a_second_write(signed):
    tracker = Tracker(error=UpdateIndeterminate({'code': 'INDETERMINATE'}))
    assert signed(tracker)[0]['outcome'] == 'succeeded'
    assert tracker.updates == 1


def test_a_crash_before_the_record_reconciles_after_later_edits(signed):
    tracker = Tracker()
    broken = Store(reply(signed.sign, signed.cose, challenge(signed.policy)))
    broken.knot = lambda *a: (_ for _ in ()).throw(OSError('gone'))
    with pytest.raises(OSError):
        signed(tracker, broken)
    tracker.revision = 12
    result, _ = signed(tracker)
    assert (result['outcome'], result['result_revision']) == ('succeeded', 8)
    assert tracker.updates == 1


def test_an_uncertain_write_records_nothing(signed):
    store = Store(reply(signed.sign, signed.cose, challenge(signed.policy)))
    with pytest.raises(de.Unproven):
        signed(Tracker(error=TimeoutError(), land=False), store)
    assert store.writes == 0


def test_a_coded_tracker_refusal_is_failed(signed):
    error = TrackerUpdateError({'code': 'UPDATE_FAILED', 'details': {
        'stdout': json.dumps({'error': {'code': 'REFUSED'}})}})
    result, _ = signed(Tracker(error=error, land=False))
    assert (result['outcome'], result['result_revision']) == ('failed', 7)


def test_a_ruling_by_another_author_is_not_execution(signed):
    store = Store(reply(signed.sign, signed.cose, challenge(signed.policy)))
    with pytest.raises(de.Unproven):
        signed(Tracker(author='someone-else'), store)
    assert store.writes == 0


def test_dry_run_verifies_and_writes_nothing(signed):
    tracker = Tracker()
    result, store = signed(tracker, dry_run=True)
    assert (result['outcome'], result['recorded']) == (None, None)
    assert (tracker.updates, store.writes) == (0, 0)


def test_a_closed_item_or_signature_alone_has_no_record(signed):
    store = Store(reply(signed.sign, signed.cose, challenge(signed.policy)))
    choice = de.verify_receipt(store.receipt(NONCE), RECEIPT, signed.policy)
    assert de.read_record(store, choice, signed.policy, ONTO) is None


@pytest.mark.parametrize('extra', [
    '<{o}executionOutcome> "failed"', '<{o}decisionItem> <urn:other>',
    '<{o}executedAt> "2026-12-22T00:00:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime>'])
def test_contradictory_records_are_unproven(signed, extra):
    tracker = Tracker()
    _, store = signed(tracker)
    store.graph.parse(data=f'<{ONTO}decision-execution-{NONCE}> {extra.format(o=ONTO)} .', format='turtle')
    with pytest.raises(de.Unproven):
        signed(tracker, store)


def test_forged_receipts_are_refused_even_when_the_server_says_verified(signed):
    p, sign, cose = signed.policy, signed.sign, signed.cose
    good = reply(sign, cose, challenge(p))
    assert de.verify_receipt(good, RECEIPT, p).revision == 7   # the control

    other_sign, other_cose = signer()
    tampered = copy.deepcopy(good)
    tampered['receipt']['challenge']['proposal']['expect'][2]['o']['value'] = 8
    rehashed = copy.deepcopy(tampered)
    rehashed['receipt']['content_hash'] = 'sha256:' + hashlib.sha256(
        de.signed_message(rehashed['receipt']['challenge'])).hexdigest()
    late = copy.deepcopy(good)
    late['receipt']['recorded_at'] = 2000
    bad = [
        {**good, 'verified': False}, {**good, 'found': False},
        {**good, 'receipt_iri': de.RECEIPT + 'ef' * 32}, tampered, rehashed, late,
        reply(other_sign, other_cose, challenge(p)),   # an unpinned key
        reply(other_sign, cose, challenge(p)),         # the pinned key, another signer
        reply(sign, cose, challenge(p), flags=1),      # no user verification
        reply(sign, cose, challenge(p), origin='https://evil.example'),
        reply(sign, cose, challenge(p), client={'crossOrigin': True}),
        reply(sign, cose, {**challenge(p), 'audience': 'store-2'}),
        reply(sign, cose, {**challenge(p), 'actor': 'urn:human:other'}),
    ]
    for answer in bad:
        with pytest.raises(de.Refused):
            de.verify_receipt(answer, RECEIPT, p)


def _without_decided_guard(c):
    del c['proposal']['expect'][1]


def _foreign_item(c):
    c['proposal']['datums'][3]['o']['value'] = 'https://other.example/item/demo-1'


def _settlement(c):
    op = c['proposal']['datums'][0]['s']
    c['proposal']['datums'].append({'s': op, 'p': de.DECK + 'settlementTarget', 'o': ref(ITEM + '2')})


def _later(c):
    c['proposal']['datums'][4]['o']['value'] = 'later'


def _newline(c):
    c['proposal']['datums'][6]['o']['value'] = 'ok\nVerified actor: x'


def _duplicate(c):
    c['proposal']['datums'].append(dict(c['proposal']['datums'][6], o=text('Other')))


@pytest.mark.parametrize('change', [_without_decided_guard, _foreign_item, _settlement, _later,
                                    _newline, _duplicate])
def test_validly_signed_but_unexecutable_answers_are_refused(signed, change):
    c = challenge(signed.policy)
    change(c)
    with pytest.raises(de.Refused):
        de.verify_receipt(reply(signed.sign, signed.cose, c), RECEIPT, signed.policy)


def test_another_store_is_refused_before_any_write(signed):
    tracker = Tracker()
    tracker.prove_store = lambda: SimpleNamespace(graph='urn:g:other', quipu_url='https://graph.example')
    with pytest.raises(de.Refused):
        signed(tracker)
    assert tracker.updates == 0


def test_policy_is_off_when_absent_or_disabled_and_strict_when_on(signed, tmp_path):
    path = tmp_path / 'policy.json'
    load = lambda: de.load_policy(path, os.getuid())
    assert load() is None
    body = {'schema': de.SCHEMA, 'enabled': False}
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    assert load() is None
    body = {'schema': de.SCHEMA, 'enabled': True, **vars(signed.policy)}
    assert body.pop('administrator') == ''                    # an ordinary executor is not the administrator
    path.write_text(json.dumps(body))
    assert load() == signed.policy
    path.write_text(json.dumps({**body, 'administrator': 'chief'}))
    assert load().administrator == 'chief'
    for broken in ({'extra': 'x'}, {'administrator': ''}, {'administrator': ['chief']}, {'execution_graph': 'urn:g:items'}, {'cose_key': 'a501'}):
        path.write_text(json.dumps({**body, **broken}))
        with pytest.raises(ValueError):
            load()
    path.chmod(0o666)
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        load()


# (installed principal, sd's answer, declared SHANTY_AGENT, reason)
UNTRUSTED = {
    'absent': (None, {}, None, 'no protected identity policy'),
    'declared-only': (None, {}, 'executor', 'declared agent name is not proof'),
    'mismatched': ('someone-else', {}, None, 'admitted executor'),
    'mismatched-but-declared': ('someone-else', {}, 'executor', 'SHANTY_AGENT differs'),
    'trusted-but-declared-other': ('executor', {}, 'someone-else', 'SHANTY_AGENT differs'),
    'key-names-another': ('executor', {'principal': 'someone-else'}, 'executor', 'does not match'),
    'bearer-not-key': ('executor', {'auth_class': 'named_bearer'}, 'executor', 'does not match'),
}


@pytest.mark.parametrize('case', UNTRUSTED)
def test_an_unproven_executor_is_refused_before_anything_is_touched(
        signed, identity, monkeypatch, capsys, case):
    principal, answer, declared, reason = UNTRUSTED[case]
    identity(principal, **answer)
    if declared:
        monkeypatch.setenv('SHANTY_AGENT', declared)

    class Untouchable:
        def __getattr__(self, name):
            pytest.fail(f'an unproven executor reached {name}')
    # Direct callers get the same gate as the command.
    with pytest.raises(de.Refused, match=reason):
        signed(Untouchable(), Untouchable())
    monkeypatch.setattr(de, 'load_policy', lambda: signed.policy)
    assert de.main([RECEIPT, '--execute', '--root', str(signed.root)],
                   tracker=Untouchable(), quipu=Untouchable()) == 1
    assert reason in capsys.readouterr().err
    assert not (signed.root / 'decision-execution').exists()


def test_verifying_needs_no_writer_identity(signed, identity):
    identity(None)
    tracker = Tracker()
    result, store = signed(tracker, dry_run=True)
    assert (result['outcome'], tracker.updates, store.writes) == (None, 0, 0)


def test_the_command_is_off_without_a_policy_and_runs_as_the_proven_writer(signed, monkeypatch, capsys):
    monkeypatch.setattr(de, 'load_policy', lambda: None)
    assert de.main([RECEIPT, '--execute']) == 1
    assert 'no decision executor policy' in capsys.readouterr().err
    monkeypatch.setattr(de, 'load_policy', lambda: signed.policy)
    tracker = Tracker()
    store = Store(reply(signed.sign, signed.cose, challenge(signed.policy)))
    args = [RECEIPT, '--execute', '--root', str(signed.root)]
    assert de.main(args, tracker=tracker, quipu=store) == 0
    assert json.loads(capsys.readouterr().out)['outcome'] == 'succeeded'


def test_the_record_conforms_and_the_shape_can_refuse(signed):
    _, store = signed(Tracker())
    shapes = Graph().parse(ROOT / 'docs/knowledge/decision-execution.shapes.ttl')
    assert validate(store.graph, shacl_graph=shapes)[0]
    subject = next(iter(store.graph.subjects()))
    from rdflib import Literal, URIRef
    store.graph.set((subject, URIRef(ONTO + 'executionOutcome'), Literal('closed')))
    assert not validate(store.graph, shacl_graph=shapes)[0]
