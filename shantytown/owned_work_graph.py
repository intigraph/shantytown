"""Observed lifecycle facts for the held-work reader, separate from identity.

Opt-in publication from existing lifecycle/tend hooks; no listener or polling
agent. A launch fact clears earlier explicit stops, even on a backwards clock.
These are observations of lifecycle intent, NOT native expiry or proof that a
process remains alive. Heartbeats renew observations at most once per five
minutes; an explicit stop cannot be renewed or cleared by a delayed heartbeat.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from .host_identity import physical_hostname
import sys
import time
import urllib.error
import urllib.request

from .files import write_json_atomic
from .owned_work import OwnedWork, _agent, _time

RDFS = 'http://www.w3.org/2000/01/rdf-schema#'
SCHEMA = 'https://schema.org/'
CONTRACT = 'shantytown-owned-work/v1'
HEAD_CONTRACT = 'shantytown-owned-work-head/v1'


_COVERAGE_ERROR = 'lifecycle writer exceeds 100-agent coverage cap'
_READBACK_ERROR = 'lifecycle read-back ambiguous or changed'


def producer(root):
    # This head belongs to ONE host and crew root. graph.lock is host-local;
    # another host has a different producer/head and must not be merged into
    # this reader scope merely because it names the same agent.
    identity = physical_hostname() + '\0' + str(root.resolve())
    return 'urn:shantytown:owned-work:' + hashlib.sha256(identity.encode()).hexdigest()


def fact(agent, state, onto, source):
    agent = _agent(agent)
    if len(agent) > 64:
        raise ValueError('lifecycle agent name exceeds reader bound')
    revision = state.get('graph_revision', 0)
    if type(revision) is not int or not 0 <= revision <= 9007199254740991:
        raise ValueError('invalid lifecycle revision')
    status = state['state']
    if status not in {'live', 'stopped', 'ceiling', 'expired'}:
        raise ValueError('invalid lifecycle state')
    observed = _time(state.get('graph_observed_at', state['observed_at']))
    generation = state['generation']
    if not isinstance(generation, str) or not generation or len(generation) > 128:
        raise ValueError('invalid lifecycle generation')
    payload = json.dumps(dict(contract=CONTRACT, agent=agent, state=status,
                              generation=generation, revision=revision,
                              observed_at=observed), sort_keys=True, separators=(',', ':'))
    digest = hashlib.sha256((source + '\0' + payload).encode()).hexdigest()
    iri = onto + 'owned-work-' + digest
    stamp = datetime.fromtimestamp(observed, timezone.utc).isoformat().replace('+00:00', 'Z')
    lit = json.dumps
    turtle = '\n'.join([
        f'<{iri}> a <{onto}OperationalFact> ;',
        f' <{RDFS}label> {lit("Lifecycle observation " + agent + " " + str(revision))} ;',
        f' <{onto}sourceKind> "observed" ;',
        f' <{onto}source> {lit(source)} ;',
        f' <{onto}ownedBy> <{onto}{agent}> ;',
        f' <{onto}observedAt> {lit(stamp)} ;',
        f' <{SCHEMA}version> {revision} ;',
        f' <{RDFS}comment> {lit(payload)} .',
    ]) + '\n'
    return iri, payload, turtle


def _value(value):
    return value.get('value') if isinstance(value, dict) else value


def present(registry, iri, payload, revision):
    rows = registry._query(
        f'SELECT ?payload ?revision WHERE {{ <{iri}> <{RDFS}comment> ?payload ; '
        f'<{SCHEMA}version> ?revision }} LIMIT 3')
    if not rows:
        return False
    if (len(rows) != 1 or _value(rows[0].get('payload')) != payload
            or str(_value(rows[0].get('revision'))) != str(revision)):
        raise ValueError(_READBACK_ERROR)
    return True


def _set_comment(registry, iri, payload):
    from . import quipu_auth
    headers = quipu_auth.write_headers(registry.server)
    headers['X-Quipu-Client'] = registry.client_label or 'shantytown'
    body = dict(entity=iri, predicate=RDFS + 'comment', value={'str': payload},
                source='shantytown-owned-work')
    request = urllib.request.Request(registry.server + '/set',
                                     data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=registry.timeout) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise quipu_auth.refuse(registry.server, 'rejected (HTTP 401)') from None
        raise RuntimeError('lifecycle head HTTP refusal') from None
    if (not isinstance(result, dict) or type(result.get('tx_id')) is not int or result['tx_id'] < 0
            or result.get('entity') != iri or result.get('predicate') != RDFS + 'comment'
            or type(result.get('asserted')) is not int or result['asserted'] not in (0, 1)
            or type(result.get('retracted')) is not int or result['retracted'] < 0):
        raise ValueError('lifecycle head receipt unproven')


def _head(registry, source):
    iri = registry.onto + 'owned-work-head-' + hashlib.sha256(source.encode()).hexdigest()
    rows = registry._query(
        f'SELECT ?payload WHERE {{ <{iri}> a <{registry.onto}OperationalFact> ; '
        f'<{registry.onto}source> {json.dumps(source)} ; <{RDFS}comment> ?payload }} LIMIT 3')
    if not rows:
        return iri, None
    if len(rows) != 1:
        raise ValueError('lifecycle head ambiguous')
    value = json.loads(_value(rows[0].get('payload')))
    if (not isinstance(value, dict) or value.get('contract') != HEAD_CONTRACT
            or value.get('source') != source or type(value.get('revision')) is not int
            or value['revision'] < 1 or type(value.get('state_revision')) is not int
            or value['state_revision'] < 0 or type(value.get('complete')) is not bool
            or type(value.get('source_agents')) is not int
            or not 0 <= value['source_agents'] <= 100
            or not isinstance(value.get('agents'), list)
            or len(value['agents']) > value['source_agents']):
        raise ValueError('lifecycle head malformed')
    if value.get('host') != physical_hostname():
        raise ValueError('lifecycle head belongs to another source host')
    return iri, value


def _agent_versions(head, onto):
    """Keep published fences even when a partial head omits a pending agent."""
    versions = head.get('agent_versions', {})
    if not isinstance(versions, dict) or len(versions) > head['source_agents']:
        raise ValueError('lifecycle agent version fences malformed')
    versions = dict(versions)
    for name, value in versions.items():
        if (len(_agent(name)) > 64 or not isinstance(value, list) or len(value) != 2
                or type(value[0]) is not int or not 1 <= value[0] <= 9007199254740991
                or not isinstance(value[1], str) or len(value[1]) != 64
                or any(c not in '0123456789abcdef' for c in value[1])):
            raise ValueError('lifecycle agent version fences malformed')
    seen = set()
    for entry in head['agents']:
        name = entry['agent']
        iri, payload, _ = fact(name, dict(state=entry['state'], generation=entry['generation'],
                                        observed_at=entry['observed_at'],
                                        graph_revision=entry['revision']), onto, head['source'])
        value = [entry['revision'], iri[-64:]]
        if (name in seen or entry != dict(fact=iri, **json.loads(payload))
                or name in versions and versions[name] != value):
            raise ValueError('lifecycle head agent content changed')
        seen.add(name)
        versions[name] = value
    return versions


def _publication_inputs(states, receipts, onto, source):
    """Fingerprint the acknowledged projection, including unchanged partiality."""
    if not states or len(states) > 100 or not isinstance(receipts, dict):
        return None
    inputs = []
    for name, state in sorted(states.items()):
        iri, payload, _ = fact(name, state, onto, source)
        receipt = receipts.get(name, {})
        if not isinstance(receipt, dict):
            return None
        if (receipt.get('payload') is not None
                and receipt.get('revision') == state.get('graph_revision', 0)
                and (receipt.get('iri') != iri or receipt.get('payload') != payload)):
            return None  # The ordinary flush must report this changed receipt.
        inputs.append([name, iri, payload, receipt.get('iri'),
                       receipt.get('payload'), receipt.get('revision')])
    return hashlib.sha256(json.dumps([source, inputs], separators=(',', ':')).encode()).hexdigest()


def _publication_pending(root, registry, agents=None):
    """Local scheduling hint only; never establishes current remote truth.

    A missing/legacy/changed receipt requires the ordinary fenced flush. A
    matching receipt lets stats skip work it has already published; explicit
    lifecycle/tend flushes still check the remote head even when unchanged.
    """
    service = OwnedWork(root)
    try:
        proof = json.loads((service.root / 'graph-head.json').read_text())
        receipts = json.loads((service.root / 'graph-receipts.json').read_text())
        source = producer(service.root)
        iri = registry.onto + 'owned-work-head-' + hashlib.sha256(source.encode()).hexdigest()
        states = service.snapshot()
        fingerprint = _publication_inputs(states, receipts, registry.onto, source)
        if fingerprint is None:
            return True
        # A partial head can be unchanged for this hook while another agent
        # awaits delivery. That agent's own hook must still retry its fact.
        for name in states if agents is None else agents:
            if name not in states:
                return True
            state = states[name]
            expected_iri, payload, _ = fact(name, state, registry.onto, source)
            receipt = receipts.get(name, {})
            if (receipt.get('iri') != expected_iri or receipt.get('payload') != payload
                    or receipt.get('revision') != state.get('graph_revision', 0)):
                return True
        if (not isinstance(proof, dict) or proof.get('iri') != iri
                or type(proof.get('revision')) is not int or proof['revision'] < 1
                or not isinstance(proof.get('sha256'), str)
                or len(proof['sha256']) != 64):
            return True
        return proof.get('inputs_sha256') != fingerprint
    except (OSError, ValueError, KeyError, TypeError):
        return True


def _advance_head(registry, service, receipts):
    # One bounded current projection. The immutable facts remain history, but
    # the reader never aggregates that history on every poll.
    if not any(r.get('payload') for r in receipts.values()):
        return
    states = service.snapshot()
    if len(states) > 100:
        raise ValueError(_COVERAGE_ERROR)
    source = producer(service.root)
    inputs_sha256 = _publication_inputs(states, receipts, registry.onto, source)
    iri, previous = _head(registry, source)
    head_receipt_file = service.root / 'graph-head.json'
    has_head_receipt = head_receipt_file.exists()
    head_receipt = json.loads(head_receipt_file.read_text()) if has_head_receipt else None
    if has_head_receipt:
        if (not isinstance(head_receipt, dict) or head_receipt.get('iri') != iri
                or type(head_receipt.get('revision')) is not int
                or head_receipt['revision'] < 1
                or not isinstance(head_receipt.get('sha256'), str)
                or len(head_receipt['sha256']) != 64):
            raise ValueError('local lifecycle head receipt malformed')
        if previous is None or previous['revision'] < head_receipt['revision']:
            raise ValueError('previously observed lifecycle head missing or rolled back')
        previous_hash = hashlib.sha256(json.dumps(previous, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if previous['revision'] == head_receipt['revision'] and previous_hash != head_receipt['sha256']:
            raise ValueError('previously observed lifecycle head changed')
    revision = max([0, *(s.get('graph_revision', 0) for s in states.values())])
    if previous and previous.get('state_revision', previous['revision']) > revision:
        raise ValueError('remote lifecycle head is newer; local replay refused')
    agents, complete = [], bool(states)
    for name, state in sorted(states.items()):
        receipt = receipts.get(name, {})
        payload = receipt.get('payload')
        if payload is None or receipt.get('revision') != state.get('graph_revision', 0):
            complete = False
            continue
        expected_iri, expected_payload, _ = fact(name, state, registry.onto, source)
        if receipt.get('iri') != expected_iri or payload != expected_payload:
            raise ValueError('local lifecycle receipt changed')
        agents.append(dict(fact=receipt['iri'], **json.loads(payload)))
    versions = _agent_versions(previous, registry.onto) if previous else {}
    if any(name not in states for name in versions):
        raise ValueError('known lifecycle agent disappeared; replay refused')
    for entry in agents:
        name = entry['agent']
        current = [entry['revision'], entry['fact'][-64:]]
        prior = versions.get(name)
        if prior and (current[0] < prior[0] or current[0] == prior[0] and current != prior):
            raise ValueError('agent lifecycle revision or content replay refused')
        versions[name] = current
    value = dict(contract=HEAD_CONTRACT, source=source, host=physical_hostname(), state_revision=revision,
                 complete=complete, source_agents=len(states), agents=agents, agent_versions=versions)
    if previous and {k: v for k, v in previous.items() if k != 'revision'} == value:
        payload = json.dumps(previous, sort_keys=True, separators=(',', ':'))
        write_json_atomic(head_receipt_file, dict(iri=iri, revision=previous['revision'],
                                                 sha256=hashlib.sha256(payload.encode()).hexdigest(),
                                                 inputs_sha256=inputs_sha256))
        return
    # graph.lock is held from the remote revision read through /set and its
    # read-back. /set is NOT CAS: this serialized writer is the monotonicity
    # mechanism, including a partially delivered head becoming complete.
    value['revision'] = previous['revision'] + 1 if previous else 1
    payload = json.dumps(value, sort_keys=True, separators=(',', ':'))
    if len(payload.encode()) > 65536:
        raise ValueError('lifecycle head byte cap exceeded')
    if previous is None:
        registry._knot(f'<{iri}> a <{registry.onto}OperationalFact> ; '
                       f'<{RDFS}label> "Lifecycle writer current head" ; '
                       f'<{registry.onto}sourceKind> "observed" ; '
                       f'<{registry.onto}source> {json.dumps(source)} ; '
                       f'<{RDFS}comment> {json.dumps(payload)} .\n')
    else:
        _set_comment(registry, iri, payload)
    if _head(registry, source)[1] != value:
        raise RuntimeError('lifecycle head read-back unproven')
    write_json_atomic(head_receipt_file, dict(iri=iri, revision=value['revision'],
                                             sha256=hashlib.sha256(payload.encode()).hexdigest(),
                                             inputs_sha256=inputs_sha256))


def flush(root, registry, *, agents=None, limit=4, budget=5):
    """Only exact pending facts; a failed read never authorizes a write.

    Graph lock serializes delivery, not heartbeat/lifecycle state. Before each
    post recheck the local generation/revision; newer state remains pending.
    A lost ACK is reconciled by exact immutable fact read-back on the next hook.
    """
    service = OwnedWork(root)
    service.version_graph_observations(agents=agents)
    service.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (service.root / 'graph.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        receipt_file = service.root / 'graph-receipts.json'
        receipts = json.loads(receipt_file.read_text()) if receipt_file.exists() else {}
        states = service.snapshot()
        if len(states) > 100:
            raise ValueError(_COVERAGE_ERROR)
        pending = []
        for name, state in states.items():
            if agents is not None and name not in agents:
                continue
            revision = state.get('graph_revision', 0)
            if revision == 0:
                continue  # A concurrent first heartbeat awaits versioning.
            if receipts.get(name, {}).get('revision', -1) < revision:
                pending.append((name, state))
        # Fairness: delivered older revisions first; a failed owner rotates next
        # pass rather than starving all subsequent owners.
        pending.sort(key=lambda pair: (receipts.get(pair[0], {}).get('attempt', 0), pair[0]))
        started, delivered = time.monotonic(), []
        for name, state in pending[:limit]:
            if time.monotonic() - started >= budget:
                break
            old = receipts.get(name, {})
            receipts[name] = {**old, 'attempt': time.time()}
            write_json_atomic(receipt_file, receipts)
            iri, payload, turtle = fact(name, state, registry.onto, producer(service.root))
            revision = state.get('graph_revision', 0)
            if not present(registry, iri, payload, revision):
                current = service.snapshot().get(name, {})
                if (current.get('generation'), current.get('graph_revision', 0)) != (
                        state['generation'], revision):
                    continue
                registry._knot(turtle)
                if not present(registry, iri, payload, revision):
                    raise RuntimeError('lifecycle write not observed')
            receipts[name] = dict(revision=revision, iri=iri, payload=payload, attempt=time.time())
            write_json_atomic(receipt_file, receipts)
            delivered.append(iri)
        _advance_head(registry, service, receipts)
        return delivered


def enabled(root=None):
    override = os.environ.get('SHANTY_OWNED_WORK_PUBLISH')
    if override is not None:
        return override == '1'
    if root is None:
        return False
    from . import config
    cfg, error = config.load_or_default(root)
    if error:
        raise ValueError('lifecycle publication configuration unreadable')
    return cfg.env.get('SHANTY_OWNED_WORK_PUBLISH') == '1'


def publish(root, *, agents=None, only_if_changed=False):
    from .quipu import QuipuRegistry
    try:
        if not enabled(root):
            return
        registry = QuipuRegistry(root=root, timeout=3, client_label='shantytown')
        if only_if_changed and not _publication_pending(root, registry, agents):
            return
        flush(root, registry, agents=agents)
    except Exception as exc:
        # Both failures look like a parse error without context. Never print
        # arbitrary registry errors, which can contain private payloads.
        reason = ''
        if isinstance(exc, ValueError) and str(exc) in (_COVERAGE_ERROR, _READBACK_ERROR):
            reason = ' ' + str(exc)
        print(f'  stopped-owner graph: UNKNOWN ({type(exc).__name__}){reason}; '
              'local evidence retained', file=sys.stderr)
