"""Recruitment defaults from the jobs pack; lifecycle resolution stays in Shuttle."""
from __future__ import annotations

import os
import re

KINDS = ('review', 'merge', 'triage', 'task')
SPAWN_KINDS = (*KINDS, 'apply')
# aegis-87h (sattler 2026-12-13): every PR-lifecycle job defaults to codex. The
# deployed [ephemeral.harness_by_job] already said so; this makes the code agree
# when that table is absent. An explicit --harness still wins.
HARNESS = dict(review='codex', merge='codex', triage='codex', task='codex', apply='codex')
LIFETIME_HOURS = dict(review=1, merge=1, triage=2, task=6, apply=6)
VERDICTS = ('approve', 'request-changes', 'merged', 'blocked', 'done', 'failed', 'enqueued')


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
    # ephemeral.record_result writes rec['result']['verdict'] (ephemeral.py:3093);
    # report_head renders that stored word. Kind alone never proves diagnosed.
    row['verdicts'] = [w for w in VERDICTS if w in words] + sorted(set(words) - set(VERDICTS))
    return row


def from_quipu(reader=None, *, kinds=KINDS):
    from types import SimpleNamespace
    from . import agent_types
    from .gate_verdict import Quipu
    from .quipu import resolve_server
    try:
        client = SimpleNamespace(query=reader) if reader else Quipu(resolve_server(None))
        result = {}
        for kind in kinds:
            # The pack is published here; default-scope lookalikes are not its data.
            rows = agent_types.read(kind, client, verdict_words=True, graph=agent_types.JOBS_GRAPH)
            if len(rows) > 256:
                raise ProfileUnavailable('AgentType reply exceeds bound')
            fields = {key: [r[source] for r in rows if r.get(source) is not None]
                      for key, source in dict(harness='harness', turns='turns', seconds='seconds',
                                              capability='profile', verdict='verdict').items()}
            fields.update(agentType=['st:'+kind], kind=[kind])
            words = sorted({r['word'] for r in rows if r.get('word') is not None})
            result[kind] = _profile(kind, fields, words)
        return result
    except ProfileUnavailable:
        raise
    except Exception as error:
        raise ProfileUnavailable(f'AgentType resolution UNKNOWN ({type(error).__name__})') from None


def resolve(kind):
    if kind not in SPAWN_KINDS:
        raise ProfileUnavailable(f'unknown job kind {kind!r}')
    if not enabled():
        return dict(kind=kind, harness=HARNESS[kind], turns=40, seconds=LIFETIME_HOURS[kind] * 3600,
                    verdicts=list(VERDICTS))
    # Existing registries can keep serving PR jobs before adding apply.
    if kind == 'apply':
        return from_quipu(kinds=(kind,))[kind]
    return from_quipu()[kind]
