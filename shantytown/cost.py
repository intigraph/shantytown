"""Task bindings and cost projections. Camayoc owns every token calculation."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from subprocess import SubprocessError
import sys
import tempfile
import time
from datetime import datetime

from .surface import ungroup


def epoch(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def bindings(root, rig, records, agents=None):
    """Read paired session-local starts, clipped by next start and real closes."""
    path = Path(root) / 'stats.sqlite'
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('SELECT * FROM task_contexts ORDER BY agent,session,ts,id').fetchall()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        ends = conn.execute('SELECT * FROM cost_focus_ends').fetchall() if 'cost_focus_ends' in tables else []
    result = []
    for i, row in enumerate(rows):
        if (agents is not None and row["agent"] not in agents) or not row['paired_start']:
            continue
        end, reason = None, 'open'
        if i + 1 < len(rows) and (rows[i+1]['agent'], rows[i+1]['session']) == (row['agent'], row['session']):
            end, reason = rows[i+1]['ts'], 'next declaration'
        candidates = [(r['ts'], r['reason']) for r in ends if r['session'] == row['session']
                      and r['agent'] == row['agent'] and r['task'] == row['task'] and r['ts'] >= row['ts']]
        record = records.get(row['task'])
        if record and record.get('closed_at'):
            closed = epoch(record['closed_at'])
            # A previous close cannot terminate an explicitly reopened focus.
            if closed >= row['ts']:
                candidates.append((closed, 'tracker close'))
        for stamp, why in candidates:
            if end is None or stamp < end:
                end, reason = stamp, why
        result.append({'schema_version': 1, 'rig': rig, 'bead': row['task'],
                       'agent': row['agent'], 'session': row['session'],
                       'interval': str(row['id']), 'start': row['ts'], 'end': end,
                       'boundary_reason': reason, 'evidence': 'st task_contexts paired_start'})
    return result


def capture_end(conn, payload, now, agent):
    """Only confirmed, standalone defer closes a focus through this hook.

    Direct br closes are clipped using public tracker read-back at retrieval.
    Compound shell commands cannot prove which mutation succeeded.
    """
    import shlex
    if payload.get('hook_event_name') != 'PostToolUse' or payload.get('tool_name') != 'Bash':
        return
    try:
        args = shlex.split((payload.get('tool_input') or {}).get('command', ''))
    except (ValueError, TypeError):
        return
    response = json.dumps(payload.get('tool_response', ''))
    args = ungroup(args)        # `st work defer` and `st defer` both close a focus
    if len(args) < 4 or Path(args[0]).name != 'st' or args[1] != 'defer' or 'deferred as' not in response:
        return
    if any(a in {';', '&&', '||', '|'} for a in args):
        return
    session = payload.get('session_id')
    if not session:
        return
    conn.execute('CREATE TABLE IF NOT EXISTS cost_focus_ends '
                 '(session TEXT,agent TEXT,task TEXT,ts REAL,reason TEXT,call_id TEXT, '
                 'UNIQUE(session,agent,call_id))')
    conn.execute('INSERT OR IGNORE INTO cost_focus_ends VALUES (?,?,?,?,?,?)',
                 (session, agent, args[2], now, 'confirmed defer',
                  payload.get('tool_use_id') or payload.get('tool_call_id') or str(now)))


def _br(config, *args):
    if config.get('_tracker') is None and '_authority_args' in config:
        # Pause/heartbeat-only paths need no board read. Resolve lazily at the
        # first real item operation, retaining those independent health paths.
        from . import cli
        from types import SimpleNamespace
        command_args=config['_authority_args']
        authority=SimpleNamespace(root=command_args.root,backend=None,repo=None)
        backend=cli._backend(authority,default='')
        if backend not in ('seeds','br','beads'):
            raise RuntimeError('cost requires an explicit deployment tracker backend')
        if getattr(command_args,'backend',None) and command_args.backend != backend:
            raise RuntimeError('cost backend override differs from deployment authority')
        tracker=cli._tracker(authority)
        if backend == 'seeds':
            tracker.prove_store()
        config.update(_backend=backend,_tracker=tracker)
    tracker=config.get('_tracker')
    if tracker is not None:
        from .sd import SdTracker
        # Closure deduplication searches historical receipt digests. Seeds'
        # default comment window can hide one and cause a duplicate write.
        if isinstance(tracker, SdTracker) and args and args[0] == 'show':
            args = (*args, '--all-comments')
        response=tracker._bd(*args)
    elif config.get('_backend') == 'seeds':
        raise RuntimeError('native cost authority missing; refusing retired tracker fallback')
    else:
        # Legacy library callers remain explicit. The CLI always supplies its
        # selected tracker before source reads, metrics or closure receipts.
        response = subprocess.run([config.get('br', 'br'), *args], cwd=config['tracker_repo'],
                                  capture_output=True, text=True, timeout=30)
    if response.returncode:
        raise RuntimeError(response.stderr[:300] or 'tracker command failed')
    return json.loads(response.stdout)


def show(config, bead):
    result = _br(config, 'show', bead, '--json')
    if isinstance(result, list):
        result = result[0] if len(result) == 1 else None
    if not isinstance(result, dict) or result.get('id') != bead:
        raise ValueError('tracker read did not return the requested item')
    return result


def discover_sources(root, since_h=24):
    """Use existing harness/card path resolvers; discovery never reads counts."""
    from .files import FilesRegistry
    from .harness import for_card
    from .stats import _claude_project_dir, _codex_cwd
    from .cli import _default_settings
    cards = FilesRegistry(Path(root) / 'crew').all().exact()
    settings = _default_settings(Path(root))
    cutoff = time.time() - since_h * 3600
    sources = []
    for card in cards:
        fmt = for_card(card, root=root).name
        if fmt == 'claude':
            paths = (Path.home() / '.claude/projects' / _claude_project_dir(card.workspace)).glob('*.jsonl')
        elif fmt == 'codex':
            # Harness compose redirects runtime sessions into this durable home.
            # A role settings file lives elsewhere and is not CODEX_HOME.
            state = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
            homes = [state / 'shantytown/codex' / card.name / 'sessions']
            configured = settings(card)
            if configured:
                homes.append(Path(configured).parent / 'sessions')
            paths = dict.fromkeys(p.resolve() for home in homes for p in home.glob('*/*/*/*.jsonl'))
        else:
            continue
        for path in paths:
            if path.stat().st_mtime < cutoff:
                continue
            if fmt == 'codex' and _codex_cwd(path) != str(Path(card.workspace)):
                continue
            sources.append({'agent': card.name, 'harness': fmt, 'path': str(path)})
    return sources


MISSING_MARKERS = ('no seed with id',)


def read_records(config, beads):
    """Read each bound item; one bad item never aborts the others (aegis-59jx).

    An item the tracker says does not exist is "missing": a definitive answer,
    so its bindings simply get no close clipping. Any other failure (a read
    timeout, a malformed answer) is "unreadable": its close state is unknown.
    """
    records, unresolved = {}, []
    for bead in beads:
        try:
            records[bead] = show(config, bead)
        except (RuntimeError, ValueError, OSError, SubprocessError) as exc:
            text = str(exc)
            missing = any(marker in text.lower() for marker in MISSING_MARKERS)
            unresolved.append({'bead': bead, 'reason': 'missing' if missing else 'unreadable',
                               'detail': text[:200]})
    return records, unresolved


def retrieve(root, config):
    # Read the metadata first to discover only the tracker IDs actually needed.
    sources = config.get('sources')
    if sources is None:
        sources = discover_sources(root, config.get('since_hours', 24))
    agents = {source['agent'] for source in sources}
    # Camayoc attributes a request only to a binding with the same agent and
    # session, so a binding for a session absent from these sources can never
    # match. Without this filter every historical declaration of every agent
    # was read from the tracker one by one: 2149 items for 18 sources on
    # 2026-11-02, against 11 that could match (aegis-59jx).
    seen, bases = _sessions(config, sources)
    provisional = [b for b in bindings(root, config['rig'], {}, agents)
                   if (b['agent'], b['session']) in seen]
    records, unresolved = read_records(config, sorted({b['bead'] for b in provisional}))
    declared = [b for b in bindings(root, config['rig'], records, agents)
                if (b['agent'], b['session']) in seen]
    # Inferred-held bindings only when Camayoc says it ranks them below declared
    # focus. An older Camayoc would treat them as declared, i.e. as observed.
    inference = {'basis': INFERRED_HELD, 'status': 'unavailable: Camayoc lacks the basis'}
    held = []
    if INFERRED_HELD in bases:
        held = held_bindings(root, config['rig'], seen,
                             time.time() - config.get('since_hours', 24) * 3600 - 3600)
        inference = {'basis': INFERRED_HELD, 'status': 'used', 'intervals': len(held)}
    method = {'system': 'session_usage', 'query': 'work_cost', 'params': {
        'bindings': declared + held, 'sources': sources}}
    payload = _camayoc(config, method)
    return {**payload['result'], 'unresolved_items': unresolved,
            'inference': inference}, records, method


def _camayoc(config, method):
    # The method file contains source paths and bindings, never transcript bodies.
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as handle:
        json.dump(method, handle); handle.flush()
        response = subprocess.run([sys.executable, config['retrieve_script'], handle.name],
                                  capture_output=True, text=True, timeout=120)
    if response.returncode:
        raise RuntimeError(response.stderr[:300] or response.stdout[:300])
    payload = json.loads(response.stdout)
    if payload.get('status') != 'retrieved':
        raise ValueError('Camayoc could not retrieve costs')
    return payload


def _sessions(config, sources):
    """(agent, session) pairs with measured requests in these sources.

    One Camayoc pass with no bindings: the same reader, so the sessions are
    exactly those the attribution pass can match.
    """
    payload = _camayoc(config, {'system': 'session_usage', 'query': 'work_cost',
                                'params': {'bindings': [], 'sources': sources}})
    result = payload['result']
    return ({(r['agent'], r['session']) for r in result.get('records', [])},
            set(result.get('binding_bases') or ()))


INFERRED_HELD = 'inferred-held'
HELD_STATUSES = ('in_progress', 'hooked')


def held_bindings(root, rig, seen, since):
    """Inferred-held intervals from st's own stop events (aegis-59jx step 2a).

    A stop event records the item the agent held when its turn ended. Between
    two consecutive stops of one agent that name the same item, in progress at
    both ends, the agent held that item. That is an assignment, not proof of the
    work, so these bindings carry basis inferred-held: Camayoc ranks them below
    any declared focus and reports their spend separately, never as observed.
    """
    stops = {}
    directory = Path(root) / 'events'
    if not directory.is_dir():
        return []
    for entry in os.scandir(directory):
        try:
            if entry.stat().st_mtime < since:
                continue
            event = json.loads(Path(entry.path).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(event, dict) or event.get('kind') != 'stop':
            continue
        agent, stamp = event.get('frm'), event.get('ts')
        if not isinstance(agent, str) or type(stamp) not in (int, float):
            continue
        stops.setdefault(agent, []).append((stamp, event.get('item'), event.get('item_status')))
    sessions = {}
    for agent, session in seen:
        sessions.setdefault(agent, []).append(session)
    result = []
    for agent, rows in stops.items():
        if agent not in sessions:
            continue
        rows.sort(key=lambda row: row[0])
        runs = []                       # [item, start, end]
        for (t1, item1, status1), (t2, item2, status2) in zip(rows, rows[1:]):
            held = (isinstance(item1, str) and item1 and item1 == item2
                    and status1 in HELD_STATUSES and status2 in HELD_STATUSES and t2 > t1)
            if not held:
                continue
            if runs and runs[-1][0] == item1 and runs[-1][2] == t1:
                runs[-1][2] = t2        # the same item continues from the previous stop
            else:
                runs.append([item1, t1, t2])
        for item, start, end in runs:
            for session in sorted(sessions[agent]):
                result.append({'schema_version': 1, 'rig': rig, 'bead': item, 'agent': agent,
                               'session': session, 'start': start, 'end': end,
                               'basis': INFERRED_HELD,
                               'boundary_reason': 'same held item at consecutive stops',
                               'evidence': 'st stop events'})
    return result


def receipt(result, bead):
    # Closure receipts carry declared spend only; inferred spend is never a receipt.
    groups = [g for g in result['groups'] if g['bead'] == bead and g.get('basis') != INFERRED_HELD]
    if not groups:
        return None
    body = {'scope': result['scope'], 'groups': groups}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    lines = [f'cost receipt: {digest}', f"Scope: {result['scope']}. Provisional; later transcript flushes may revise this receipt."]
    for g in groups:
        counts = '/'.join(str(g['counts'][k]) if g['counts'][k] is not None else 'UNKNOWN'
                          for k in ('input_uncached', 'output', 'cache_read_input', 'cache_write_input'))
        lines.append(f"cost: {counts} tokens (uncached in/out/cache read/cache write), model {g['model'] or 'UNKNOWN'}, "
                     f"harness {g['harness']}, agent {g['agent']}, sessions {len(g['sessions'])}, coverage {g['coverage']}")
    return digest, '\n'.join(lines)


def _atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
        json.dump(value, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
        temporary = handle.name
    os.replace(temporary, path)


def comment_closed(config, result, records, pending_path):
    pending = json.loads(pending_path.read_text()) if pending_path.exists() else {}
    posted = []
    for bead, record in records.items():
        if record.get('status') != 'closed':
            continue
        value = receipt(result, bead)
        if not value:
            continue
        digest, body = value
        prior = pending.get(bead)
        if prior:
            digest, body = prior['digest'], prior['body']
        current = show(config, bead)
        # A reopened item must not receive a closure receipt.
        if current.get('status') != 'closed':
            continue
        if digest in json.dumps(current.get('comments', [])):
            if prior:
                del pending[bead]
                _atomic_json(pending_path, pending)
            continue
        if prior:
            # Two successful absent reads separated in time before a SAME-BODY
            # retry. A failed read above never advances this evidence counter.
            if time.time() - prior.get('last_read', 0) < 5:
                continue
            prior['absent_reads'] = prior.get('absent_reads', 0) + 1
            prior['last_read'] = time.time()
            _atomic_json(pending_path, pending)
            if prior['absent_reads'] < 2:
                continue
        pending[bead] = {'digest': digest, 'body': body, 'absent_reads': 0, 'last_read': time.time()}
        _atomic_json(pending_path, pending)
        with tempfile.NamedTemporaryFile(mode='w', suffix='.md') as handle:
            handle.write(body); handle.flush()
            _br(config, 'comments', 'add', bead, '--file', handle.name, '--json')
        if digest not in json.dumps(show(config, bead).get('comments', [])):
            raise RuntimeError(f'{bead}: cost write indeterminate; verify before retry')
        del pending[bead]
        _atomic_json(pending_path, pending)
        posted.append(bead)
    return posted


def price_description(result, bead):
    """Display Camayoc's projection without repricing or changing receipts."""
    costs = result.get('costs') or {}
    groups = [g for g in costs.get('groups', []) if g.get('bead') == bead]
    from . import cost_plan_share
    measured = cost_plan_share.describe(result.get('plan_share'), bead)
    if not groups:
        # Plan share is measured from account readings, not from Camayoc's
        # per-request prices, so a missing price projection does not hide it.
        line = 'API-equivalent USD: UNKNOWN (' + costs.get('reason', 'no priced request projection') + ')'
        return line + ('\n' + measured if measured else '')
    lines = ['API-equivalent USD; current published rates, not an invoice:']
    for group in groups:
        dollars = group.get('usd')
        value = dollars if dollars is not None else 'UNKNOWN (known subtotal ' + str(group.get('known_usd', 'UNKNOWN')) + ')'
        lines.append(f"  {group.get('model') or 'UNKNOWN'} / {group['harness']} / {group['basis']}: {value}; "
                     f"priced tokens {group['priced_tokens']}/{group['tokens']}")
        for reason, count in sorted(group.get('unknown_reasons', {}).items()):
            lines.append(f'    {reason}: {count} request(s)')
    lines.append('Price table SHA-256: ' + str(costs.get('price_table_sha256', 'UNKNOWN')))
    lines.append(measured or 'Plan share USD: UNKNOWN (' + costs.get('plan_share_reason', 'no measured allocation') + ')')
    return '\n'.join(lines)


def metrics(result):
    # Corrected allocations can decrease, so these absolute totals are gauges.
    lines = ['# TYPE st_bead_tokens_total gauge', '# TYPE st_bead_cost_coverage gauge',
             '# TYPE st_bead_tokens_inferred_total gauge',
             '# TYPE st_bead_cost_last_success_timestamp_seconds gauge']
    for group in result['groups']:
        if group.get('basis') == INFERRED_HELD:
            # Its own series, so observed totals and their history never include it.
            labels = {k: group[k] or 'UNKNOWN' for k in ('rig', 'bead', 'agent', 'harness', 'model')}
            label = ','.join(f'{k}={json.dumps(str(v))}' for k, v in labels.items())
            for kind, count in group['counts'].items():
                if count is not None:
                    lines.append(f'st_bead_tokens_inferred_total{{{label},kind="{kind}"}} {count}')
            continue
        labels = {k: group[k] or 'UNKNOWN' for k in ('rig', 'bead', 'agent', 'harness', 'model')}
        label = ','.join(f'{k}={json.dumps(str(v))}' for k, v in labels.items())
        for kind, count in group['counts'].items():
            if count is not None:
                lines.append(f'st_bead_tokens_total{{{label},kind="{kind}"}} {count}')
        lines.append(f'st_bead_cost_coverage{{{label}}} {int(group["coverage"] == "observed")}')
    # Currency samples use Camayoc's exact per-request price projection. A
    # partial known subtotal has its own name; never emit it as a complete cost.
    costs = result.get('costs') or {}
    for name in ('st_bead_api_equivalent_usd', 'st_bead_api_equivalent_known_usd', 'st_bead_priced_token_share'):
        lines.append('# TYPE ' + name + ' gauge')
    for group in costs.get('groups', []):
        labels = {k: group.get(k) or 'UNKNOWN' for k in ('rig', 'bead', 'agent', 'harness', 'model', 'basis')}
        labels['price_table_sha256'] = costs.get('price_table_sha256', 'UNKNOWN')
        label = ','.join(f'{k}={json.dumps(str(v))}' for k, v in labels.items())
        if group.get('usd') is not None:
            lines.append(f"st_bead_api_equivalent_usd{{{label}}} {group['usd']}")
        if group.get('priced_tokens', 0):
            lines.append(f"st_bead_api_equivalent_known_usd{{{label}}} {group['known_usd']}")
        if group.get('tokens', 0):
            lines.append(f"st_bead_priced_token_share{{{label}}} {group['priced_tokens'] / group['tokens']}")
    if result.get('plan_share') is not None:
        from . import cost_plan_share
        lines.extend(cost_plan_share.metrics(result['plan_share']).splitlines())
    lines.append(f'st_bead_cost_last_success_timestamp_seconds {time.time()}')
    return '\n'.join(lines) + '\n'


def _publish_metrics(config, result=None, *, paused=False):
    destination = Path(config['metric_path'])
    # A pause is a live scheduler, not a fresh cost observation. Keep the last
    # sample (including its success timestamp) when refreshing the heartbeat.
    if result is not None:
        text = metrics(result)
        if config.get('sample_active_sources') is True:
            identities = {(g['agent'], g['harness'], session)
                          for g in result['groups'] for session in g['sessions']}
            if len(identities) != 1:
                raise RuntimeError('active cost metrics require one parser-verified source')
            source = dict(zip(('agent', 'harness', 'session'), next(iter(identities))))
            # The marker and counts are replaced atomically together. A separate
            # identity file could route a new sample into the previous session's
            # group after a crash between the two writes.
            text = '# st-bead-cost-source ' + json.dumps(source, sort_keys=True) + '\n' + text
    else:
        text = destination.read_text() if destination.exists() else ''
    names = ('st_bead_cost_sync_last_run_timestamp_seconds',
             'st_bead_cost_paused_for_review')
    lines = [line for line in text.splitlines()
             if not any(line.startswith((name + ' ', '# TYPE ' + name + ' '))
                        for name in names)]
    for name, value in zip(names, (time.time(), int(paused))):
        lines.extend((f'# TYPE {name} gauge', f'{name} {value}'))
    with tempfile.NamedTemporaryFile(mode='w', dir=destination.parent, delete=False) as handle:
        handle.write('\n'.join(lines) + '\n')
        temporary = handle.name
    os.replace(temporary, destination)
    if config.get('metrics_script'):
        pushed = subprocess.run([sys.executable, config['metrics_script'], str(destination),
                                 '--rig', config['rig']], capture_output=True, text=True, timeout=30)
        if pushed.returncode:
            raise RuntimeError('cost metric publication failed')


def _scheduler_status(config, state, phase):
    response = subprocess.run(
        [sys.executable, config['publish_script'], '--actor', 'st-cost',
         '--state', str(state), '--scheduler-only', phase, '--publish-status'],
        capture_output=True, text=True, timeout=30)
    if response.returncode:
        raise RuntimeError('scheduler status publication failed')


def run(args):
    if (getattr(args, 'review_window', False) or getattr(args, 'accept_window', None)
            or getattr(args, 'decision_file', None) or getattr(args, 'execute', False)):
        from . import cost_review
        return cost_review.run(args)
    try:
        config = json.loads((Path(args.root) / 'cost.json').read_text())
        config={**config,'_authority_args':args}
        with (Path(args.root) / 'cost.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _run_locked(args, config)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f'cost: UNKNOWN: {exc}', file=sys.stderr)
        return 2


def _run_locked(args, config):
    # Status and failed receipts share the same lock as graph publication.
    status_ready = False
    phase = 'preflight'
    rotation = None
    try:
        graph_state = Path(args.root) / 'cost-graph-state.json'
        if config.get('sample_active_sources') is True:
            from . import cost_sampling
            graph_state = cost_sampling.state_path(args.root)
        if args.sync and config.get('publish_script'):
            status_ready = True
            _scheduler_status(config, graph_state, 'tick')
        if args.sync and config.get('sample_active_sources') is True:
            from . import cost_sampling
            # Changing population must not bypass the previous producer's
            # request cooldown or an unresolved write.
            for state in cost_sampling.guard_states(args.root):
                if state.with_suffix('.pending.json').exists() or state.with_suffix('.pending.json').is_symlink():
                    raise RuntimeError('indeterminate cost snapshot requires reconciliation')
            report = cost_sampling.review(args.root)
            if report:
                from . import cost_review
                if cost_review.rollover(args.root):
                    report = None
            if report:
                _atomic_json(Path(args.root) / 'cost-active-review.json', report)
                refreshed = subprocess.run([sys.executable, config['publish_script'],
                    '--actor', 'st-cost', '--state', str(cost_sampling.state_path(args.root)),
                    '--review-only', '--publish-status'], capture_output=True, text=True, timeout=30)
                if refreshed.returncode:
                    raise RuntimeError('review status publication failed: ' + refreshed.stderr[:300])
                _publish_metrics(config, paused=True)
                print(json.dumps(report, sort_keys=True))
                return 0
            for state in cost_sampling.guard_states(args.root):
                receipt_path = state.with_suffix('.receipt.json')
                prior = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
                if prior.get('next_request_after', 0) > time.time():
                    _publish_metrics(config)
                    print(json.dumps({'status': 'BACKOFF', 'until': prior['next_request_after']}))
                    return 0
            if not config.get("publish_script"):
                raise ValueError("active sampling requires the Camayoc publisher")
            phase = 'source_selection'
            rotation = cost_sampling.select(args.root)
            attempted_at = time.time()
            config = {**config, 'sources': [rotation]}
            graph_state = cost_sampling.state_path(args.root)
        try:
            phase = 'projection'
            return _run_selected(args, config, graph_state)
        finally:
            if rotation is not None:
                cost_sampling.attempted(args.root, rotation, attempted_at)
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if status_ready:
            try:
                # Keep Camayoc's richer failure receipt if publication itself
                # already recorded this attempt. Earlier failures need one.
                path = graph_state.with_suffix('.receipt.json')
                latest = json.loads(path.read_text()) if path.exists() else {}
                if (phase != 'projection' or latest.get('scheduler_only') or not latest
                        or latest.get('status') == 'OK'):
                    _scheduler_status(config, graph_state, phase)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                print('cost: scheduler status could not be published', file=sys.stderr)
        print(f'cost: UNKNOWN: {exc}', file=sys.stderr)
        return 2


def _run_selected(args, config, graph_state):
    result, records, method = retrieve(args.root, config)
    if config.get('plan_share'):
        from . import cost_plan_share
        declared = [b for b in method['params']['bindings'] if b.get('basis') != INFERRED_HELD]
        # Every declared focus fleet-wide, so a concurrent one outside the
        # sampled sources still marks the account as shared.
        everyone = bindings(args.root, config['rig'], records)
        result = {**result, 'plan_share': cost_plan_share.project(args.root, config, declared, everyone)}
    from . import cost_coverage
    result = {**result, 'cost_coverage': cost_coverage.completed(records, args.bead)}
    unreadable = [u['bead'] for u in result.get('unresolved_items', []) if u['reason'] == 'unreadable']
    if args.sync:
        # Do not publish a clean-looking replacement on a failed source.
        if result['errors']:
            raise RuntimeError('Camayoc source coverage UNKNOWN: ' + '; '.join(result['errors']))
        # A missing item is a definitive answer; an unreadable one is not. Sync
        # publishes receipts and metrics, so it still refuses, naming the item.
        if unreadable:
            raise RuntimeError('tracker read UNKNOWN for ' + ', '.join(unreadable))
        if config.get('daily_output'):
            from . import cost_daily
            cost_daily.update(config['daily_output'], result, now=time.time())
        _publish_metrics(config, result)
        if config.get('publish_script'):
            with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as handle:
                json.dump(method, handle); handle.flush()
                published = subprocess.run([sys.executable, config['publish_script'], handle.name,
                    '--actor', 'st-cost', '--state', str(graph_state),
                    '--post', '--publish-status'], capture_output=True, text=True, timeout=120)
            if published.returncode:
                raise RuntimeError('Camayoc cost graph publication failed: ' + published.stderr[:300])
        posted = comment_closed(config, result, records, Path(args.root) / 'cost-pending.json')
        print(json.dumps({'receipt': result['receipt'], 'commented': posted}))
    elif args.bead:
        value = receipt(result, args.bead)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(value[1] if value else 'cost: UNKNOWN (no attributable requests)')
            print(price_description(result, args.bead))
            print(cost_coverage.describe(result['cost_coverage']))
            for item in result.get('unresolved_items', []):
                print(f"cost: item {item['bead']} {item['reason']}: {item['detail']}")
    else:
        print(json.dumps(result, indent=2))
    return 0
