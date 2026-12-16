"""Recruit a hosted performer from a pinned Shuttle run; never adopt its signer."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from . import ephemeral as eph
from .pr_binding import primary
from .agent_types import HOSTED

RDF = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
CORE = 'https://w3id.org/intigraph/camayoc/core/ns#'
Q = 'https://w3id.org/intigraph/quechua/ns#'
from .deployment_values import ontology_base
IRI = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"{}|^`\\]+')


def iri(value):
    if not isinstance(value, str) or not IRI.fullmatch(value):
        raise eph.Refused('workflow recruitment requires an absolute IRI')
    return '<' + value + '>'


def one(rows, key):
    values = {row[key] for row in rows if key in row}
    if len(values) != 1:
        raise eph.Refused(f'workflow {key} missing or ambiguous')
    return values.pop()


@dataclass(frozen=True)
class Binding:
    workflow_run: str
    step: str
    firing: str | None
    request: eph.Request

    def ledger(self):
        return dict(workflow_run=self.workflow_run, step=self.step, firing=self.firing,
                    wasInformedBy=self.workflow_run)


def resolve(run, *, quipu, gh):
    """Read exported start/event records and the immutable definition digest.

    currentState is append-only convenience in Shuttle, so fold event records
    instead of choosing an arbitrary currentState triple.
    """
    subject = iri(run)
    rows = quipu.query(f'SELECT ?record WHERE {{ GRAPH ?g {{ {subject} <{RDF}value> ?record }} }} LIMIT 3')
    start = json.loads(one(rows, 'record'))
    if start.get('type') != 'start' or not run.endswith(':run:' + start.get('run', '')):
        raise eph.Refused('workflow start identity unproved')
    digest = start.get('definition_digest', '')
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise eph.Refused('workflow run needs a pinned definition')
    rows = quipu.query(f'SELECT ?record WHERE {{ GRAPH <urn:shuttle:definitions> {{ '
                       f'<urn:shuttle:definition:sha256:{digest}> <{RDF}value> ?record }} }} LIMIT 3')
    definition = json.loads(one(rows, 'record'))
    encoded = json.dumps(definition, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                         allow_nan=False).encode('ascii')
    if (hashlib.sha256(encoded).hexdigest() != digest
            or definition.get('name') != start.get('definition')
            or definition.get('version') != start.get('definition_version')
            or definition.get('initial') != start.get('state')):
        raise eph.Refused('workflow definition pin mismatch')
    events = quipu.query(f'SELECT ?event ?record WHERE {{ GRAPH ?g {{ ?event <{CORE}inRun> {subject} ; '
                        f'<{RDF}value> ?record }} }} LIMIT 1025')
    if len(events) >= 1025:
        raise eph.Refused('workflow event history incomplete')
    state, seen = definition['initial'], set()
    try:
        ordered = sorted(events, key=lambda row: int(row['event'].rsplit(':', 1)[1]))
        for row in ordered:
            seq = int(row['event'].rsplit(':', 1)[1])
            event = json.loads(row['record'])
            if (seq in seen or event['run'] != start['run'] or event['from'] != state
                    or event.get('definition_digest') != digest):
                raise eph.Refused('workflow event history inconsistent')
            seen.add(seq)
            legal = [t for t in definition['transitions'] if t['from'] == state
                     and t['step'] == event['step'] and t['to'] == event['to']]
            if len(legal) != 1:
                raise eph.Refused('workflow event is not a definition transition')
            state = event['to']
    except (KeyError, TypeError, ValueError):
        raise eph.Refused('workflow history malformed') from None
    if state in definition['terminal']:
        raise eph.Refused('workflow run is terminal')
    next_steps = [t for t in definition['transitions'] if t['from'] == state and t.get('performer')]
    if len(next_steps) != 1 or next_steps[0]['performer'] not in HOSTED:
        raise eph.Refused('next workflow performer is not a hosted AgentType')
    performer = next_steps[0]['performer']
    rows = quipu.query(f'SELECT ?performer WHERE {{ VALUES ?performer {{ {iri(performer)} }} '
                       f'?performer a <{ontology_base()}AgentType> }} LIMIT 2')
    if rows != [{'performer': performer}]:
        raise eph.Refused('hosted AgentType class read-back unproved')
    focus = start.get('parameters', {}).get('focus')
    focus_term = iri(focus)
    rows = quipu.query(f'SELECT ?repo ?pr WHERE {{ GRAPH ?g {{ {focus_term} a <{ontology_base()}GitHubPullRequest> ; '
                       f'<{ontology_base()}inGitHubRepository> ?repository ; <{ontology_base()}githubNumber> ?pr . '
                       f'?repository <{ontology_base()}githubFullName> ?repo }} }} LIMIT 3')
    repo, pr = one(rows, 'repo'), int(one(rows, 'pr'))
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or pr < 1:
        raise eph.Refused('workflow focus PR malformed')
    info = gh(f'repos/{repo}/pulls/{pr}')
    head = info.get('head', {}).get('sha')
    if (info.get('number') != pr or info.get('state') != 'open' or info.get('draft')
            or info.get('base', {}).get('repo', {}).get('full_name') != repo
            or info.get('head', {}).get('repo', {}).get('full_name') != repo
            or not eph._SHA.fullmatch(head or '')):
        raise eph.Refused('workflow focus is not a current open in-repository PR')
    # Repeated observations must not crowd a conflicting latest head out of the limit.
    rows = quipu.query(f'SELECT DISTINCT ?head ?at WHERE {{ GRAPH ?g {{ ?activity <{ontology_base()}aboutGitHubEntity> {focus_term} ; '
                       f'<{ontology_base()}commitSha> ?head ; <{ontology_base()}occurredAt> ?at ; <{ontology_base()}githubEventKind> ?kind . '
                       'FILTER(STRSTARTS(?kind, "pull_request.")) } } ORDER BY DESC(?at) LIMIT 2')
    latest = [r for r in rows if r.get('at') == rows[0].get('at')] if rows else []
    if one(latest, 'head') != head:
        raise eph.Refused('workflow focus head moved or is unproved')
    rows = quipu.query(f'SELECT DISTINCT ?firing WHERE {{ VALUES ?predicate {{ <{Q}firedBy> <{ontology_base()}firedBy> }} '
                       f'{{ {subject} ?predicate ?firing }} UNION {{ GRAPH ?g {{ {subject} ?predicate ?firing }} }} }} LIMIT 3')
    firing = one(rows, 'firing') if rows else None
    if firing:
        iri(firing)
    try:
        item = primary(info.get('body'))
    except ValueError as error:
        raise eph.Refused(str(error)) from None
    return Binding(run, next_steps[0]['step'], firing,
                   eph.Request(job='review', item=item, repo=repo, pr=pr, head=head, harness='codex'))


def refuse_duplicate(root, binding):
    """Caller holds the ledger lock through storing the replacement claim."""
    key = (binding.workflow_run, binding.step)
    holders = [r for r in eph.records(root, include_archive=True,
                                      where=lambda row: (row.get('workflow_run'), row.get('step')) == key)
               if (r.get('workflow_run'), r.get('step')) == (binding.workflow_run, binding.step)]
    blocking = [r['name'] for r in holders
                if r.get('state') in (eph.LAUNCHING, eph.LIVE, eph.ENDING)
                or r.get('state') == eph.DONE and (r.get('result') or {}).get('verdict')
                not in (None, 'blocked', 'failed')
                and (r.get('result') or {}).get('cause') == 'report']
    if blocking:
        raise eph.Refused(f'{binding.workflow_run} step {binding.step} already held by '
                          + ', '.join(blocking))
    superseded = {r.get('supersedes') for r in holders}
    latest = [r['name'] for r in holders if r['name'] not in superseded]
    if len(latest) > 1:
        raise eph.Refused('workflow replacement history is ambiguous: ' + ', '.join(latest))
    return latest[0] if latest else None
