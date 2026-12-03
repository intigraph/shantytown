"""Recruitment defaults from the jobs pack; lifecycle resolution stays in Shuttle."""
from __future__ import annotations

import os
import re
from pathlib import Path

KINDS = ('review', 'merge', 'triage', 'task')
HARNESS = dict(review='codex', merge='claude', triage='claude', task='claude')
VERDICTS = ('approve', 'request-changes', 'merged', 'blocked', 'done', 'failed', 'enqueued')
Q = 'http://aegis.gastown.local/ontology/'
SH = 'http://www.w3.org/ns/shacl#'
MAX_BYTES = 256 * 1024


class ProfileUnavailable(ValueError):
    """A missing, ambiguous or malformed recruitment definition."""


def enabled():
    mode = os.environ.get('SHANTY_JOB_DEFINITIONS', 'local')
    if mode not in ('local', 'quipu'):
        raise ProfileUnavailable('unknown job definition source; expected local or quipu')
    return mode == 'quipu'


def _one(values, field):
    values = set(values)
    if len(values) != 1:
        raise ProfileUnavailable(f'AgentType {field} must have exactly one value')
    return next(iter(values))


def _profile(kind, fields, words):
    row = {key: _one(values, f'{kind}.{key}') for key, values in fields.items()}
    if row['agentType'] != 'st:' + kind or row['kind'] != kind:
        raise ProfileUnavailable(f'AgentType identity mismatch for {kind}')
    if row['harness'] not in ('claude', 'codex', 'agy', 'opencode'):
        raise ProfileUnavailable(f'AgentType unknown harness for {kind}')
    for key in ('turns', 'seconds'):
        if not re.fullmatch(r'[1-9][0-9]{0,8}', str(row[key])):
            raise ProfileUnavailable(f'AgentType {kind}.{key} must be a positive integer')
        row[key] = int(row[key])
    if (not words or len(words) > 16 or len(set(words)) != len(words)
            or any(not isinstance(w, str) or not re.fullmatch(r'[a-z][a-z-]{0,63}', w) for w in words)
            or 'blocked' not in words):
        raise ProfileUnavailable(f'AgentType malformed verdictShape for {kind}')
    if kind in ('review', 'merge') and set(words) - set(VERDICTS):
        raise ProfileUnavailable(f'AgentType {kind} cannot rename gated verdicts')
    # The published shared shape predates triage's real report word. Preserve
    # that result explicitly until its producer publishes a separate shape.
    words = [w for w in VERDICTS if w in words] + sorted(set(words) - set(VERDICTS))
    row['verdicts'] = list(words) + (['diagnosed'] if kind == 'triage' and 'diagnosed' not in words else [])
    return row


def from_file(path):
    from rdflib import Graph, Literal, RDF, URIRef
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ProfileUnavailable('jobs pack exceeds bound')
        graph = Graph().parse(data=raw.decode('utf-8'), format='turtle')
        result = {}
        for kind in KINDS:
            subject = URIRef('st:' + kind)
            if (subject, RDF.type, URIRef(Q + 'AgentType')) not in graph:
                raise ProfileUnavailable(f'unknown job kind {kind!r} in jobs pack')
            fields = {'agentType': [str(subject)]}
            for key, predicate in dict(kind='https://schema.org/identifier', harness=Q+'harness',
                    turns=Q+'turnBudget', seconds=Q+'lifetimeSeconds',
                    capability=Q+'capabilityProfile', verdict=Q+'verdictShape').items():
                values = list(graph.objects(subject, URIRef(predicate)))
                if any((not isinstance(v, URIRef) if key in ('capability', 'verdict')
                        else not isinstance(v, Literal)) for v in values):
                    raise ProfileUnavailable(f'AgentType invalid term for {kind}.{key}')
                fields[key] = [str(v) for v in values]
            shape = URIRef(_one(fields['verdict'], kind+'.verdict'))
            head = _one(graph.objects(shape, URIRef(SH+'in')), kind+'.verdict list')
            seen, words = set(), []
            while head != RDF.nil:
                if head in seen or len(seen) >= 16:
                    raise ProfileUnavailable('AgentType malformed verdict list')
                seen.add(head)
                word = _one(graph.objects(head, RDF.first), 'verdict word')
                if not isinstance(word, Literal):
                    raise ProfileUnavailable('AgentType verdict must be literal')
                words.append(str(word))
                head = _one(graph.objects(head, RDF.rest), 'verdict rest')
            result[kind] = _profile(kind, fields, words)
        return result
    except ProfileUnavailable:
        raise
    except Exception as error:
        raise ProfileUnavailable(f'jobs pack unreadable ({type(error).__name__})') from None


def from_quipu(reader=None):
    from .quipu import QuipuRegistry
    query = f'''SELECT ?agentType ?kind ?harness ?turns ?seconds ?capability ?verdict ?word WHERE {{
      VALUES ?agentType {{ <st:task> <st:review> <st:merge> <st:triage> }}
      ?agentType a <{Q}AgentType> .
      OPTIONAL {{ ?agentType <https://schema.org/identifier> ?kind }}
      OPTIONAL {{ ?agentType <{Q}harness> ?harness }}
      OPTIONAL {{ ?agentType <{Q}turnBudget> ?turns }}
      OPTIONAL {{ ?agentType <{Q}lifetimeSeconds> ?seconds }}
      OPTIONAL {{ ?agentType <{Q}capabilityProfile> ?capability }}
      OPTIONAL {{ ?agentType <{Q}verdictShape> ?verdict .
        ?verdict <{SH}in>/<http://www.w3.org/1999/02/22-rdf-syntax-ns#rest>*/<http://www.w3.org/1999/02/22-rdf-syntax-ns#first> ?word }}
    }} LIMIT 257'''
    try:
        rows = (reader or QuipuRegistry(client_label='agent-adhoc')._query)(query)
        if len(rows) > 256:
            raise ProfileUnavailable('AgentType reply exceeds bound')
        result = {}
        for kind in KINDS:
            selected = [r for r in rows if r.get('agentType') == 'st:'+kind]
            fields = {k: [r[k] for r in selected if r.get(k) is not None]
                      for k in ('agentType', 'kind', 'harness', 'turns', 'seconds', 'capability', 'verdict')}
            words = sorted({r['word'] for r in selected if r.get('word') is not None})
            result[kind] = _profile(kind, fields, words)
        return result
    except ProfileUnavailable:
        raise
    except Exception as error:
        raise ProfileUnavailable(f'AgentType resolution UNKNOWN ({type(error).__name__})') from None


def resolve(kind):
    if kind not in KINDS:
        raise ProfileUnavailable(f'unknown job kind {kind!r}')
    if not enabled():
        return dict(kind=kind, harness=HARNESS[kind], turns=40, seconds=3600,
                    verdicts=list(VERDICTS))
    path = os.environ.get('SHANTY_JOB_DEFINITIONS_FILE')
    return (from_file(path) if path else from_quipu())[kind]
