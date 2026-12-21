"""Recruit a hosted performer from a pinned Shuttle run; never adopt its signer."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime

from . import ephemeral as eph
from .pr_binding import primary
from .agent_types import HOSTED
from .deployment_values import ontology_base
from .deployment import deployment_default
from .shuttle_runs import OPEN_DATASET

RDF = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'
CORE = 'https://w3id.org/intigraph/camayoc/core/ns#'
Q = 'https://w3id.org/intigraph/quechua/ns#'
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


ROOT = 'urn:quipu:graph:root'
MAX_HISTORY = 1024


def select(quipu, graph, fields, pattern, limit=1):
    rows = quipu.query(f'SELECT {fields} WHERE {{ {pattern} }} LIMIT {limit + 1}',
                       graph=graph)
    if len(rows) > limit:
        raise eph.Refused(f'workflow {fields} missing or ambiguous (overflow)')
    return rows


def members(quipu, graph, predicate, target):
    rows = select(quipu, graph, '?id', f'?id <{predicate}> {target}', MAX_HISTORY)
    ids = [row['id'] for row in rows]
    if len(set(ids)) != len(ids):
        raise eph.Refused('workflow history ambiguous')
    return ids


def values(quipu, graph, ids, predicate):
    # Quipu can probe a fixed subject directly. A join from an unbound
    # subject can build the entire graph's read model before applying LIMIT.
    result = {}
    for offset in range(0, len(ids), 64):
        batch = ids[offset:offset + 64]
        terms = ' '.join(map(iri, batch))
        rows = select(quipu, graph, '?id ?value',
                      f'VALUES ?id {{ {terms} }} ?id <{predicate}> ?value', len(batch))
        for row in rows:
            key = row['id']
            if key in result or key not in batch:
                raise eph.Refused('workflow history ambiguous')
            result[key] = row['value']
    if len(result) != len(ids):
        raise eph.Refused('workflow history incomplete')
    return result


def latest_head(quipu, graph, focus, ns):
    activities = members(quipu, graph, ns + 'aboutGitHubEntity', focus)
    kinds = values(quipu, graph, activities, ns + 'githubEventKind')
    pulls = [key for key in activities if kinds[key].startswith('pull_request.')]
    times = values(quipu, graph, pulls, ns + 'occurredAt')
    if not times:
        raise eph.Refused('workflow head missing or ambiguous')
    try:
        times = {key: datetime.fromisoformat(at) for key, at in times.items()}
        if any(at.tzinfo is None for at in times.values()):
            raise ValueError
    except (TypeError, ValueError):
        raise eph.Refused('workflow observation timestamp malformed') from None
    latest = max(times.values())
    tied = [key for key in pulls if times[key] == latest]
    heads = values(quipu, graph, tied, ns + 'commitSha')
    return one([{'head': head} for head in heads.values()], 'head')


@dataclass(frozen=True)
class Binding:
    workflow_run: str
    step: str
    firing: str | None
    request: eph.Request

    def ledger(self):
        return dict(workflow_run=self.workflow_run, step=self.step, firing=self.firing,
                    wasInformedBy=self.workflow_run)


def resolve(run, *, quipu, gh, root=None):
    """Read exported start/event records and the immutable definition digest.

    currentState is append-only convenience in Shuttle, so fold event records
    instead of choosing an arbitrary currentState triple.
    """
    subject = iri(run)
    root = root or os.environ.get('SHANTY_ROOT')
    windows = deployment_default(root, 'SHUTTLE_OPEN_DATASET') or OPEN_DATASET
    definitions = deployment_default(root, 'SHUTTLE_DEFINITIONS_GRAPH') or 'urn:shuttle:definitions'
    plane = deployment_default(root, 'CAMAYOC_PLANE_NS') or 'https://camayoc.local/plane/'
    github = plane.replace('/plane/', '/operational/') + 'github'
    ns = ontology_base(root)
    rows = select(quipu, windows, '?record', f'{subject} <{RDF}value> ?record')
    start = json.loads(one(rows, 'record'))
    if start.get('type') != 'start' or not run.endswith(':run:' + start.get('run', '')):
        raise eph.Refused('workflow start identity unproved')
    digest = start.get('definition_digest', '')
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise eph.Refused('workflow run needs a pinned definition')
    rows = select(quipu, definitions, '?record',
                  f'<urn:shuttle:definition:sha256:{digest}> <{RDF}value> ?record')
    definition = json.loads(one(rows, 'record'))
    encoded = json.dumps(definition, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
                         allow_nan=False).encode('ascii')
    if (hashlib.sha256(encoded).hexdigest() != digest
            or definition.get('name') != start.get('definition')
            or definition.get('version') != start.get('definition_version')
            or definition.get('initial') != start.get('state')):
        raise eph.Refused('workflow definition pin mismatch')
    # An inner join silently drops an event whose record is missing.
    ids = members(quipu, windows, CORE + 'inRun', subject)
    events = values(quipu, windows, ids, RDF + 'value')
    state, seen = definition['initial'], set()
    try:
        # Sequence numbers index the whole log, so unrelated runs leave gaps.
        for key in sorted(events, key=lambda key: int(key.rsplit(':', 1)[1])):
            seq = int(key.rsplit(':', 1)[1])
            event = json.loads(events[key])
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
    rows = select(quipu, ROOT, '?performer',
                  f'VALUES ?performer {{ {iri(performer)} }} ?performer a <{ns}AgentType>')
    if rows != [{'performer': performer}]:
        raise eph.Refused('hosted AgentType class read-back unproved')
    focus = start.get('parameters', {}).get('focus')
    focus_term = iri(focus)
    rows = select(quipu, github, '?repository ?pr',
                  f'{focus_term} a <{ns}GitHubPullRequest> ; '
                  f'<{ns}inGitHubRepository> ?repository ; <{ns}githubNumber> ?pr')
    repository = iri(one(rows, 'repository'))
    pr = int(one(rows, 'pr'))
    repo = one(select(quipu, github, '?repo', f'{repository} <{ns}githubFullName> ?repo'), 'repo')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or pr < 1:
        raise eph.Refused('workflow focus PR malformed')
    info = gh(f'repos/{repo}/pulls/{pr}')
    head = info.get('head', {}).get('sha')
    if (info.get('number') != pr or info.get('state') != 'open' or info.get('draft')
            or info.get('base', {}).get('repo', {}).get('full_name') != repo
            or info.get('head', {}).get('repo', {}).get('full_name') != repo
            or not eph._SHA.fullmatch(head or '')):
        raise eph.Refused('workflow focus is not a current open in-repository PR')
    if latest_head(quipu, github, focus_term, ns) != head:
        raise eph.Refused('workflow focus head moved or is unproved')
    # Reactions can link a run in ROOT or alongside its exported history.
    predicates = dict.fromkeys((Q, CORE, ns))
    pattern = ' UNION '.join(f'{{ {subject} <{prefix}firedBy> ?firing }}' for prefix in predicates)
    rows = [row for graph in (ROOT, windows)
            for row in select(quipu, graph, '?firing', pattern, len(predicates))]
    firing = one(rows, 'firing') if rows else None
    if firing is not None:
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
