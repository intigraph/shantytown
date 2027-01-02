"""Execute one signed operator choice and record what actually happened.

A signed choice proves what the operator chose. It never proved that anything
was done about it, and a reader that guessed from a signature or a closed item
showed work as finished that nobody had started. This module is the executor:
it checks the signature itself, applies the choice to the exact item revision
it was signed against, and writes one execution record that says succeeded,
failed or refused-stale-revision.

Off unless a root-owned policy pins the signer key, graphs and writer. Only a
process whose key-derived identity is that writer may execute; a declared name
such as SHANTY_AGENT is never enough.

An uncertain step raises `Unproven` and records nothing: a missing record reads
as unknown, while a guessed one would read as fact. Running again is safe,
because the ruling comment carries the receipt and is looked for before any write.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .deployment_values import ontology_base

POLICY_PATH = Path('/etc/shantytown/decision-executor.json')
POLICY_OWNER = 0
SCHEMA = 'shantytown.decision-executor/v1'
DOMAIN = 'quipu-attested-write-v1'
CHALLENGE_DOMAIN = b'quipu-verdict-webauthn-v1\x00'
RECEIPT = 'urn:quipu:attest:'
DECK = 'https://intigraph.github.io/rikuy/ns#'
RDF_TYPE = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type'
XSD = 'http://www.w3.org/2001/XMLSchema#'
# The disposition adds the policy's label, so this is the item predicate it changes.
TARGET_PREDICATE = 'https://schema.org/keywords'
OUTCOMES = ('succeeded', 'failed', 'refused-stale-revision')
MAX_REVISION = 2 ** 53 - 1

_HEX64 = re.compile(r'[0-9a-f]{64}')
_ITEM = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,255}')
_IRI = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|\\^`\x00-\x20]+')
_TEXT_FIELDS = ('server', 'audience', 'origin', 'rp_id', 'actor', 'signer', 'cose_key',
                'label', 'writer')
_IRI_FIELDS = ('request_graph', 'answer_graph', 'item_graph', 'item_prefix', 'execution_graph',
               'revision_predicate', 'status_predicate', 'open_status')


class Refused(Exception):
    """The receipt is not an executable signed choice. Nothing was written."""


class Unproven(Exception):
    """The outcome could not be established. No outcome was recorded; read back."""


@dataclass(frozen=True)
class Policy:
    server: str
    audience: str
    origin: str
    rp_id: str
    actor: str
    signer: str
    cose_key: str
    label: str
    writer: str
    request_graph: str
    answer_graph: str
    item_graph: str
    item_prefix: str
    execution_graph: str
    revision_predicate: str
    status_predicate: str
    open_status: str
    #: The crew name of the administrator, when root says that this key is theirs
    #: alone. Empty for an executor of ordinary choices: then no signature here ends
    #: a decision hold (landing_disposition).
    administrator: str = ''


@dataclass(frozen=True)
class Choice:
    """A verified signed choice; only `verify_receipt` builds one."""
    receipt: str
    item: str
    revision: int
    option: str
    actor: str
    recorded_at: str

    @property
    def nonce(self):
        return self.receipt[len(RECEIPT):]


def load_policy(path=None, owner=None):
    """Return the pinned policy, or None when no executor is installed."""
    from .advise_signing import _read
    path = POLICY_PATH if path is None else Path(path)
    try:
        raw = _read(path, POLICY_OWNER if owner is None else owner, 65536)
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get('schema') != SCHEMA:
        raise ValueError('decision executor policy has an unknown schema')
    fields = {k: v for k, v in value.items() if k not in ('schema', 'enabled')}
    if value.get('enabled') is not True:
        return None
    if set(fields) - {'administrator'} != set(_TEXT_FIELDS + _IRI_FIELDS):
        raise ValueError('decision executor policy fields are incomplete or unknown')
    if not all(isinstance(v, str) and v and v == v.strip() for v in fields.values()):
        raise ValueError('decision executor policy values must be nonempty text')
    if not all(_IRI.fullmatch(fields[k]) for k in _IRI_FIELDS):
        raise ValueError('decision executor policy names an invalid IRI')
    graphs = {fields[k] for k in ('request_graph', 'answer_graph', 'item_graph', 'execution_graph')}
    if len(graphs) != 4:
        # An execution record in the answer or item graph could be mistaken for
        # the signed answer, or for an item, by readers of those graphs.
        raise ValueError('decision executor policy requires four distinct graphs')
    _public_key(bytes.fromhex(fields['cose_key']))
    return Policy(**fields)


def _public_key(cose):
    """(scheme, key) for the two exact COSE encodings authenticators emit.

    The key is pinned by the operator, so a general CBOR parser would only add
    ways to read one byte string as two different keys.
    """
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    if (len(cose) == 77 and cose[:10] == bytes.fromhex('a5010203262001215820')
            and cose[42:45] == bytes.fromhex('225820')):
        point = b'\x04' + cose[10:42] + cose[45:]
        return 'es256', ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    if len(cose) == 42 and cose[:10] == bytes.fromhex('a4010103272006215820'):
        return 'eddsa', ed25519.Ed25519PublicKey.from_public_bytes(cose[10:])
    raise ValueError('unsupported signer key encoding')


def _exact(value, *names):
    if not isinstance(value, dict) or set(value) != set(names):
        raise Refused('signed receipt has missing or unknown fields')
    return {name: value[name] for name in names}


def _typed(value):
    value = _exact(value, 'kind', 'value')
    kinds = {'int': int, 'str': str, 'iri': str}
    if type(value['value']) is not kinds.get(value['kind']):
        raise Refused('signed receipt has an invalid typed value')
    return value


def signed_message(challenge):
    """Rebuild the exact signed bytes: fixed field order, compact JSON.

    The server's JSON reply does not promise field order, so the bytes are
    re-derived here and never taken from the reply.
    """
    c = _exact(challenge, 'domain', 'audience', 'nonce', 'origin', 'rp_id', 'actor',
               'proposal', 'expires_at')
    p = _exact(c['proposal'], 'signer', 'graph', 'datums', 'expect')
    if not isinstance(p['datums'], list) or not isinstance(p['expect'], list):
        raise Refused('signed proposal is malformed')
    p['datums'] = [{**d, 'o': _typed(d['o'])}
                   for d in (_exact(row, 's', 'p', 'o') for row in p['datums'])]
    p['expect'] = [{**e, 'o': None if e['o'] is None else _typed(e['o'])}
                   for e in (_exact(row, 'graph', 's', 'p', 'o') for row in p['expect'])]
    c['proposal'] = p
    return json.dumps(c, separators=(',', ':'), ensure_ascii=False).encode()


def _bytes(value, limit=16384):
    if (not isinstance(value, list) or not 0 < len(value) <= limit
            or not all(type(b) is int and 0 <= b <= 255 for b in value)):
        raise Refused('retained assertion is malformed')
    return bytes(value)


def _check_assertion(receipt, message, policy):
    """The passkey signature, checked here and not taken from the server's word."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    cose = _bytes(receipt.get('cose_key'))
    if cose.hex() != policy.cose_key:
        raise Refused('receipt was signed by a key this executor does not pin')
    scheme, key = _public_key(cose)
    raw_client = _bytes(receipt.get('client_data_json'))
    data = _bytes(receipt.get('authenticator_data'))
    signature = _bytes(receipt.get('signature'), 512)
    try:
        client = json.loads(raw_client)
    except ValueError:
        client = None
    wanted = base64.urlsafe_b64encode(
        hashlib.sha256(CHALLENGE_DOMAIN + message).digest()).rstrip(b'=').decode()
    if (not isinstance(client, dict) or client.get('type') != 'webauthn.get'
            or client.get('challenge') != wanted or client.get('origin') != policy.origin
            or client.get('crossOrigin') is True):
        raise Refused('assertion was made for another challenge or origin')
    if len(data) < 37 or data[:32] != hashlib.sha256(policy.rp_id.encode()).digest():
        raise Refused('assertion was made for another relying party')
    if data[32] & 0x05 != 0x05:
        raise Refused('assertion lacks user presence or verification')
    signed = data + hashlib.sha256(raw_client).digest()
    try:
        if scheme == 'es256':
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(signature, signed)
    except InvalidSignature:
        raise Refused('receipt signature does not verify') from None


def verify_receipt(reply, receipt_iri, policy):
    """Turn one native receipt reply into a `Choice`, or raise `Refused`."""
    nonce = receipt_iri[len(RECEIPT):] if isinstance(receipt_iri, str) else ''
    if not str(receipt_iri).startswith(RECEIPT) or not _HEX64.fullmatch(nonce):
        raise Refused('not a native attestation receipt IRI')
    if (not isinstance(reply, dict) or reply.get('found') is not True
            or reply.get('verified') is not True or reply.get('receipt_iri') != receipt_iri
            or not isinstance(reply.get('receipt'), dict)):
        raise Refused('the store has no verified receipt with this identity')
    receipt = reply['receipt']
    message = signed_message(receipt.get('challenge'))
    c = json.loads(message)
    proposal = c['proposal']
    if ((c['domain'], c['audience'], c['nonce'], c['origin'], c['rp_id'], c['actor'])
            != (DOMAIN, policy.audience, nonce, policy.origin, policy.rp_id, policy.actor)
            or proposal['signer'] != policy.signer or proposal['graph'] != policy.answer_graph):
        raise Refused('receipt belongs to another store, signer, operator or graph')
    if receipt.get('content_hash') != 'sha256:' + hashlib.sha256(message).hexdigest():
        raise Refused('receipt hash does not match its signed content')
    recorded, expires = receipt.get('recorded_at'), c['expires_at']
    if type(recorded) is not int or type(expires) is not int or not 0 < recorded < expires:
        raise Refused('receipt was recorded outside its signed deadline')
    _check_assertion(receipt, message, policy)
    return _choice(proposal, receipt_iri, recorded, policy)


def _choice(proposal, receipt_iri, recorded, policy):
    facts = {}
    operations = {d['s'] for d in proposal['datums'] if d['p'] == RDF_TYPE}
    if len(operations) != 1:
        raise Refused('signed answer must name exactly one operation')
    operation = operations.pop()
    decided = []
    for d in proposal['datums']:
        if d['s'] == operation and d['p'] not in facts:
            facts[d['p']] = (d['o']['kind'], d['o']['value'])
        elif d['p'] == DECK + 'decided' and d['s'] != operation:
            decided.append(d)
        else:
            raise Refused('signed answer has duplicate or foreign facts')

    def fact(name, kind):
        found = facts.pop(name, None)
        if found is None or found[0] != kind:
            raise Refused('signed answer is missing a required fact')
        return found[1]

    if DECK + 'settlementTarget' in facts or DECK + 'settlementTargetRevision' in facts:
        # Closing an Ask and ruling on linked work is one atomic Seeds transition
        # with its own custody. A second executor could apply half of it.
        raise Refused('this choice settles linked work; use the native Ask settlement')
    if fact(DECK + 'action', 'str') != 'choose' or fact(RDF_TYPE, 'iri') != DECK + 'Decision':
        raise Refused('only a choice can be executed; later and comment change nothing')
    seed = fact(DECK + 'seed', 'iri')
    request, revision = fact(DECK + 'request', 'iri'), fact(DECK + 'revision', 'int')
    option, op_id = fact(DECK + 'optionLabel', 'str'), fact(DECK + 'operationId', 'str')
    facts.pop(DECK + 'comment', None)
    slot = f'{request}#revision-{revision}'
    if (facts or not _HEX64.fullmatch(op_id) or operation != 'urn:rikuy:operation:' + op_id
            or [(d['s'], d['o']) for d in decided] != [(slot, {'kind': 'iri', 'value': operation})]):
        raise Refused('signed answer is not a complete decision')
    # A control character could forge extra lines in the ruling comment.
    if not option.strip() or len(option.encode()) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in option):
        raise Refused('signed option label is invalid')
    item = seed[len(policy.item_prefix):]
    if not seed.startswith(policy.item_prefix) or not _ITEM.fullmatch(item):
        raise Refused('signed item is outside the admitted prefix')
    versions = [e['o']['value'] for e in proposal['expect']
                if e['o'] and e['o']['kind'] == 'int'
                and (e['graph'], e['s'], e['p']) == (policy.item_graph, seed, policy.revision_predicate)]
    if len(versions) != 1 or not 0 < versions[0] < MAX_REVISION:
        raise Refused('signed choice is not bound to one item revision')
    integer, iri = (lambda n: {'kind': 'int', 'value': n}), (lambda v: {'kind': 'iri', 'value': v})
    expected = [
        (policy.request_graph, request, DECK + 'currentRevision', integer(revision)),
        (policy.answer_graph, slot, DECK + 'decided', None),
        (policy.item_graph, seed, policy.revision_predicate, integer(versions[0])),
        (policy.item_graph, seed, policy.status_predicate, iri(policy.open_status)),
        (policy.answer_graph, operation, RDF_TYPE, None),
    ]
    if [(e['graph'], e['s'], e['p'], e['o']) for e in proposal['expect']] != expected:
        # Without the empty "decided" slot, two competing choices could both verify.
        raise Refused('signed choice lacks its complete preconditions')
    stamp = datetime.fromtimestamp(recorded, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return Choice(receipt_iri, item, versions[0], option, policy.actor, stamp)


def ruling(choice):
    """The comment the disposition commits; its text is the idempotency key."""
    return (f'Operator ruling: {choice.option}\nVerified actor: {choice.actor}\n'
            f'Recorded at: {choice.recorded_at}\nItem revision: {choice.revision}\n'
            f'Answer receipt: {choice.receipt}')


def _observe(tracker, choice, policy):
    """(current revision, landed comment or None) from one item read."""
    try:
        _, row = tracker.show_with_comments(choice.item)
    except Exception as error:
        raise Unproven(f'item could not be read: {type(error).__name__}') from error
    revision, comments = row.get('revision'), row.get('comments')
    if (row.get('id') != choice.item or type(revision) is not int or not isinstance(comments, list)
            or row.get('comments_total', len(comments)) != len(comments)):
        raise Unproven('item revision or comments are incomplete')
    if revision < choice.revision:
        raise Unproven('item read is older than the signed revision')
    bearing = [c for c in comments if isinstance(c, dict) and choice.receipt in str(c.get('text'))
               and str(c.get('text')).startswith('Operator ruling: ')]
    if not bearing:
        return revision, None
    if (len(bearing) != 1 or bearing[0].get('text') != ruling(choice)
            or bearing[0].get('author') != policy.writer or revision <= choice.revision
            or _instant(bearing[0].get('created_at')) is None):
        raise Unproven('item carries a contradictory ruling for this receipt')
    return revision, bearing[0]


def _definite_refusal(error):
    """True only for the tracker's own coded refusal, which writes nothing."""
    details = getattr(error, 'details', None)
    try:
        return json.loads(details['stdout'])['error']['code'] == 'REFUSED'
    except (KeyError, TypeError, ValueError):
        return False


def apply(tracker, choice, policy, *, now):
    """Apply the choice at most once. Returns (outcome, result revision, time)."""
    revision, landed = _observe(tracker, choice, policy)
    failure = None
    if landed is None and revision == choice.revision:
        try:
            tracker.update(choice.item, add_labels=(policy.label,), if_revision=choice.revision,
                           transition_comment=ruling(choice))
        except Exception as error:   # a timeout can hide a committed write
            failure = error
        revision, landed = _observe(tracker, choice, policy)
    if landed is not None:
        # The guarded write commits exactly the next revision, so a late
        # reconciliation reports the same result as the original run.
        return 'succeeded', choice.revision + 1, _instant(landed['created_at'])
    if revision != choice.revision:
        return 'refused-stale-revision', revision, now()
    if failure is not None and _definite_refusal(failure):
        return 'failed', revision, now()
    raise Unproven('the write neither landed nor was refused; run again to reconcile')


def _instant(value):
    """One canonical whole-second UTC spelling, or None.

    Stores may return `+00:00` for a `Z` they were given; comparing spellings
    would call a good record contradictory.
    """
    try:
        at = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return None if at.tzinfo is None else at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _iri(choice, onto):
    return f'{onto}decision-execution-{choice.nonce}'


def _facts(choice, outcome, revision, at, policy, onto):
    return {
        RDF_TYPE: onto + 'DecisionExecution',
        onto + 'decisionReceipt': choice.receipt,
        onto + 'decisionItem': policy.item_prefix + choice.item,
        onto + 'decisionItemRevision': choice.revision,
        onto + 'targetPredicate': TARGET_PREDICATE,
        onto + 'executionOutcome': outcome,
        onto + 'resultItemRevision': revision,
        onto + 'executedAt': at,
    }


def record_turtle(choice, outcome, revision, at, policy, onto):
    refs = {RDF_TYPE, onto + 'decisionItem', onto + 'targetPredicate'}
    lines = []
    for predicate, value in _facts(choice, outcome, revision, at, policy, onto).items():
        if predicate in refs:
            term = f'<{value}>'
        elif isinstance(value, int):
            term = f'"{value}"^^<{XSD}integer>'
        elif predicate == onto + 'executedAt':
            term = f'"{value}"^^<{XSD}dateTime>'
        else:
            term = json.dumps(value)
        lines.append(f'  <{predicate}> {term}')
    return f'<{_iri(choice, onto)}>\n' + ' ;\n'.join(lines) + ' .\n'


def read_record(quipu, choice, policy, onto):
    """The complete record for this exact decision, or None when there is none.

    Partial, duplicated or differently bound facts are Unproven, never a result.
    """
    rows = quipu.query(f'SELECT ?p ?o WHERE {{ GRAPH <{policy.execution_graph}> '
                       f'{{ <{_iri(choice, onto)}> ?p ?o }} }} LIMIT 65')
    if len(rows) > 64:
        raise Unproven('execution record is not bounded')
    found = {}
    for row in rows:
        value = row.get('o')
        if isinstance(value, dict):
            value = value.get('value')
        found.setdefault(row.get('p'), []).append(value)
    if not found:
        return None
    outcome = found.get(onto + 'executionOutcome', [None])[0]
    revision = found.get(onto + 'resultItemRevision', [None])[0]
    times = found.get(onto + 'executedAt', [])
    found[onto + 'executedAt'] = [_instant(value) for value in times]
    at = found[onto + 'executedAt'][0] if times else None
    if isinstance(revision, str) and revision.isdecimal():
        revision = int(revision)
    if outcome not in OUTCOMES or type(revision) is not int or at is None:
        raise Unproven('execution record is incomplete')
    if not {'succeeded': revision == choice.revision + 1, 'failed': revision == choice.revision,
            'refused-stale-revision': revision > choice.revision}[outcome]:
        raise Unproven('execution record contradicts its own revision')
    for predicate, value in _facts(choice, outcome, revision, at, policy, onto).items():
        if [str(v) for v in found.get(predicate, [])] != [str(value)]:
            raise Unproven('execution record is incomplete, duplicated or bound elsewhere')
    return {'receipt': choice.receipt, 'item': choice.item, 'item_revision': choice.revision,
            'target_predicate': TARGET_PREDICATE, 'outcome': outcome,
            'result_revision': revision, 'executed_at': at, 'record': _iri(choice, onto)}


@contextlib.contextmanager
def _exclusive(root, nonce):
    # Two executors would both reconcile one comment, then write two times into
    # one record, which readers must refuse as contradictory.
    path = Path(root) / 'decision-execution'
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path / f'{nonce}.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Unproven('another executor holds this receipt') from None
        yield
    finally:
        os.close(fd)


def _now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _require_writer(policy):
    """Refuse unless this process is proven to be the policy's writer.

    This accepted SHANTY_AGENT where no identity policy was installed, so any
    process that exported the writer's name could apply a signed choice.
    """
    from .actor_identity import IdentityError, authenticated_actor
    try:
        actor = authenticated_actor()
    except IdentityError as error:
        raise Refused(f'the executor identity is not proven: {error}') from error
    if actor is None:
        raise Refused('the executor identity is not proven: this host has no protected '
                      'identity policy, and a declared agent name is not proof')
    if actor != policy.writer:
        # The ruling would land under another name, and every later run
        # would then have to call that comment contradictory.
        raise Refused('this process does not write as the admitted executor')


def require_store(tracker, policy):
    """Refuse unless the tracker holds the very items that the policy's receipts sign."""
    proof = tracker.prove_store()
    if proof.graph != policy.item_graph or (proof.quipu_url or '').rstrip('/') != policy.server.rstrip('/'):
        raise Refused('the tracker writes to another store than the signed item')


def execute(receipt_iri, *, policy, quipu, tracker, root, onto=None, now=_now, dry_run=False):
    """Verify, apply and record one signed choice; returns the read-back record."""
    if not dry_run:
        # Here and not in `main`, so that no caller can reach a write without it.
        _require_writer(policy)
    onto = ontology_base(root) if onto is None else onto
    if not _HEX64.fullmatch(str(receipt_iri)[len(RECEIPT):]):
        raise Refused('not a native attestation receipt IRI')
    reply = quipu.receipt(receipt_iri[len(RECEIPT):])
    choice = verify_receipt(reply, receipt_iri, policy)
    require_store(tracker, policy)
    if dry_run:
        return {'receipt': choice.receipt, 'item': choice.item, 'item_revision': choice.revision,
                'outcome': None, 'recorded': read_record(quipu, choice, policy, onto)}
    with _exclusive(root, choice.nonce):
        # A recorded outcome is final. A refusal must not turn into a success
        # because somebody ran the command again.
        existing = read_record(quipu, choice, policy, onto)
        if existing is not None:
            return existing
        outcome, revision, at = apply(tracker, choice, policy, now=now)
        quipu.knot(record_turtle(choice, outcome, revision, at, policy, onto), policy.execution_graph)
        recorded = read_record(quipu, choice, policy, onto)
        if recorded is None or recorded['outcome'] != outcome:
            raise Unproven('execution record did not read back')
        return recorded


def _port(server):
    from .gate_verdict import Quipu
    from .quipu import request_headers

    class Port(Quipu):
        def receipt(self, nonce):
            return self._post('/attest/receipt', {'nonce': nonce}, request_headers())

    return Port(server, client='st-decision-execution')


def main(argv=None, *, tracker=None, quipu=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('receipt', help='native receipt IRI, urn:quipu:attest:<64 hex>')
    parser.add_argument('--root', default=os.environ.get('SHANTY_ROOT') or '.')
    parser.add_argument('--execute', action='store_true',
                        help='apply the choice and record the outcome; the default only verifies')
    args = parser.parse_args(argv)
    from .gate_verdict import VerdictError
    from .sd import StoreUnproven
    try:
        policy = load_policy()
        if policy is None:
            raise Refused('no decision executor policy is installed and enabled')
        if tracker is None:
            from .deployment import deployment_default
            from .sd import br_like_tracker
            tracker = br_like_tracker(lambda key: deployment_default(args.root, key), 'seeds')
        result = execute(args.receipt, policy=policy, quipu=quipu or _port(policy.server),
                         tracker=tracker, root=args.root, dry_run=not args.execute)
    except Refused as error:
        print(f'decision execution REFUSED: {error}', file=sys.stderr)
        return 1
    except (Unproven, VerdictError, StoreUnproven, OSError, ValueError) as error:
        print(f'decision execution UNKNOWN: {error}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result['outcome'] in (None, 'succeeded') else 1


if __name__ == '__main__':
    raise SystemExit(main())
