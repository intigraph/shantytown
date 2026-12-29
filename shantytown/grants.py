"""Unsigned grant observations. This module never admits or denies execution."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib

SCHEMA = 'st-grant/v0'
ASSIGNMENT = 'st-grant-assignment/v0 '
READ = {'read'}


def digest(value):
    return hashlib.sha256(json.dumps({k: v for k, v in value.items() if k != 'digest'},
        sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def seed_data(item):
    if item is None:
        return {}
    return asdict(item) if is_dataclass(item) else dict(item)


def templates(root):
    result = []
    for path in sorted((Path(root) / 'grants').glob('*.toml')):
        raw = tomllib.loads(path.read_text())
        name = raw.get('name')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError(f'invalid template name: {path.name}')
        if any(t['name'] == name for t in result):
            raise ValueError('duplicate grant template')
        result.append(raw)
    return result


def catalog(root):
    """Explicit snapshot of Camayoc command reach; unknown catalog stays visible."""
    path = Path(root) / 'grants' / 'commands.json'
    if not path.exists():
        return [], 'UNKNOWN: no Camayoc command catalog snapshot'
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or any(not isinstance(r, dict) or
            not isinstance(r.get('name'), str) or r.get('reach') not in
            {'read', 'write', 'act', 'outward', 'spend'} for r in rows):
        raise ValueError('invalid Camayoc command catalog')
    if len({r['name'] for r in rows}) != len(rows):
        raise ValueError('duplicate command in catalog')
    return rows, 'snapshot'


def matches(template, seed):
    match = template.get('match', {})
    if not match or set(match) - {'labels', 'type', 'parent'}:
        return False
    return (set(match.get('labels', [])) <= set(seed.get('labels') or [])
        and ('type' not in match or match['type'] == seed.get('issue_type', seed.get('type')))
        and ('parent' not in match or match['parent'] == seed.get('parent')))


def value_of(binding, seed, pendant):
    if not isinstance(binding, str) or not binding.startswith(('seed.', 'pendant.')):
        return binding
    parts = binding.split('.')
    value = {'seed': seed, 'pendant': pendant}
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def assignment_from(comments, template, admins=frozenset()):
    """The newest assignment written by a current administrator, or {}.

    Attribution comes from the tracker-recorded comment author, never from the
    body: a board writer can type any `assigned_by`. A comment counts only when
    its author is in `admins` and equals the body's `assigned_by`. Comments by
    anyone else are ignored entirely, so a forged later comment cannot mask or
    replace a real assignment. No author (files backend) or no admin set means
    no rule 1. Clear/reassign never revives an older template's list."""
    for row in reversed(comments):
        if not isinstance(row, dict):
            continue
        body = row.get('body', row.get('text', ''))
        if not isinstance(body, str) or not body.startswith(ASSIGNMENT):
            continue
        author = row.get('author')
        try:
            data = json.loads(body[len(ASSIGNMENT):])
        except ValueError:
            continue
        if (not isinstance(data, dict) or not isinstance(author, str) or author not in admins
                or data.get('assigned_by') != author):
            continue
        return data if data.get('template') == template else {}
    return {}


def resolve(root, seed, *, job='', principal='', deadline=None, now=None,
            parent_grant=None, assignment=None, pendant=None, heuristic=None):
    seed = seed_data(seed)
    pendant = {'principal': principal, 'job': job, **(pendant or {})}
    now = datetime.now(timezone.utc) if now is None else now
    commands, coverage = catalog(root)
    available = templates(root)
    assigned = [x[6:] for x in seed.get('labels', []) if x.startswith('grant:')]
    selected = None
    rule, name = 5, 'default'
    # A label alone is not an assignment: anyone with board access can set one.
    # Rule 1 needs the parseable assignment comment `st work grant assign` writes.
    unverified = bool(assigned) and not (assignment or {}).get('assigned_by')
    if unverified:
        assigned = []
    if assigned:
        if len(assigned) != 1:
            raise ValueError('multiple grant assignments')
        selected = next((t for t in available if t['name'] == assigned[0]), None)
        if selected is None:
            raise ValueError('assigned grant template missing')
        rule, name = 1, 'assignment'
    else:
        selected = next((t for t in available if matches(t, seed)), None)
        if selected:
            rule, name = 2, 'template'
        elif parent_grant:
            rule, name = 3, 'parent'
    raw = (selected.get('commands', []) if selected else
           parent_grant.get('commands', []) if parent_grant else
           [{'name': c['name']} for c in commands if c['reach'] in READ])
    raw = [dict(c) if isinstance(c, dict) else {'name': c} for c in raw]
    assignment = assignment or {}
    if rule == 1:
        raw += [{'name': c} for c in assignment.get('add', [])
                if c not in {r['name'] for r in raw}]
        raw = [c for c in raw if c['name'] not in assignment.get('remove', [])]
    kept, removed, asks = [], [], []
    reaches = {c['name']: c['reach'] for c in commands}
    for command in raw:
        cmd = command['name']
        bound = dict(command.get('bound', {}))
        bindings = command.get('binds', {})
        if selected:
            bindings = {**selected.get('binds', {}).get(cmd, {}), **bindings}
        reason = None
        for param, binding in bindings.items():
            value = value_of(binding, seed, pendant or {})
            if isinstance(value, list):
                if len(value) > 1:
                    reason = 'ambiguous-bind'
                    asks.append({'command': cmd, 'parameter': param, 'candidates': value,
                                 'default': value[0]})
                value = value[0] if len(value) == 1 else None
            if value is None:
                reason = reason or 'unresolvable-bind'
            else:
                bound[param] = value
        if reaches.get(cmd) in {'outward', 'spend'} and not bound:
            reason = reason or 'unresolvable-bind'
        if reason:
            removed.append({'name': cmd, 'reason': reason})
        else:
            kept.append({'name': cmd, 'bound': bound, 'limits': command.get('limits', {}),
                         'reach': reaches.get(cmd, command.get('reach', 'unknown'))})
    result = dict(schema=SCHEMA, mode='observe', signed=False, item=seed.get('id', ''),
        job=job, principal=principal, resolved_at=now.isoformat(),
        expires=datetime.fromtimestamp(deadline, timezone.utc).isoformat() if deadline else None,
        rule=rule, rule_name=name, template=selected['name'] if selected else None,
        assigned_by=assignment.get('assigned_by') if rule == 1 else None,
        commands=kept, removed=removed, knowledge=[], asks=asks,
        heuristic='not-used', catalog=coverage)
    if unverified:
        result['assignment_unverified'] = True
    # Heuristics never select commands, even if a future caller supplies one.
    if heuristic:
        result['knowledge'] = list(heuristic.get('knowledge', []))
    result['digest'] = digest(result)
    return result


def briefing(grant):
    bound = sum(bool(c['bound']) for c in grant['commands'])
    return (f"Grant (observe): rule {grant['rule']} {grant['rule_name']}"
        f"{(' ' + grant['template']) if grant.get('template') else ''} — "
        f"{len(grant['commands'])} commands, {bound} bound, {len(grant['removed'])} removed; "
        f"digest {grant['digest'][:12]}" + (f"; fallback: {grant['error']}" if grant.get('error') else ''))


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out, sort_keys=True)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def bind_job(root, rec, seed, *, tracker=None, resolver=resolve, persist=True, admins=frozenset(),
             shown=None):
    """Grant errors are observations, never spawn gates.

    `shown` is the spawn's (item, raw row) from its one `sd show` read; the
    grant reuses it instead of reading the item twice more."""
    try:
        grant = (resolve_item(root, tracker, rec['item'], admins=admins, job=rec['name'],
                              principal=rec['name'], deadline=rec['deadline'], shown=shown)
                 if tracker and resolver is resolve else
                 resolver(root, seed_data(seed), job=rec['name'], principal=rec['name'],
                          deadline=rec['deadline']))
        if tracker and persist:
            from .work_item import _comments, comment_verified
            for ask in grant['asks']:
                body = 'Grant observe Ask (nonblocking): ' + json.dumps(ask, sort_keys=True)
                receipt = _comments(tracker, rec['item'], body)
                if not comment_verified(tracker, rec['item'], body, receipt):
                    raise ValueError('grant Ask readback unproven')
    except Exception as error:
        # Do not retry a possibly committed Ask or expose exception values from
        # seed metadata in the public briefing.
        grant = dict(schema=SCHEMA, mode='observe', signed=False, item=rec['item'],
            job=rec['name'], principal=rec['name'], resolved_at=datetime.now(timezone.utc).isoformat(),
            expires=(datetime.fromtimestamp(rec['deadline'], timezone.utc).isoformat()
                     if rec['deadline'] is not None else None),
            rule=5, rule_name='default', template=None, assigned_by=None,
            commands=[], removed=[], knowledge=[], asks=[], heuristic='not-used',
            error=type(error).__name__)
        try:
            reads, coverage = catalog(root)
            grant['commands'] = [{'name': c['name'], 'bound': {}, 'limits': {}, 'reach': 'read'}
                                 for c in reads if c['reach'] == 'read']
            grant['catalog'] = coverage
        except Exception:
            grant['catalog'] = 'UNKNOWN'
        grant['digest'] = digest(grant)
    rec['grant'] = grant
    if not persist:
        return grant
    path = Path(root).resolve() / 'ephemeral' / rec['name'] / 'grant.json'
    try:
        private_json(path, grant)
        rec['grant_path'] = str(path)
    except OSError as error:
        rec['grant_file_error'] = type(error).__name__
    return grant


def environment(root, name):
    if not root:
        return {}
    from .ephemeral import is_ephemeral_name, read
    if not is_ephemeral_name(name):
        return {}
    rec = read(root, name)
    return {'CAMAYOC_GRANT': rec['grant_path']} if rec and rec.get('grant_path') else {}


def stats(root, since=None):
    from .ephemeral import records
    rows = [r for r in records(root, include_archive=True) if r.get('grant') and
            (not since or r['grant']['resolved_at'] >= since)]
    rules, reasons, never, refused_commands = Counter(), Counter(), Counter(), Counter()
    calls, bound, total, logs, empty, unknown = 0, 0, 0, 0, 0, 0
    for rec in rows:
        grant = rec['grant']
        rules[grant['rule_name']] += 1
        for c in grant['commands']:
            if c.get('reach') in {'write', 'act', 'outward', 'spend'}:
                bound += bool(c['bound'])
                total += 1
        path = Path(rec.get('grant_path', str(Path(root) / 'ephemeral' / rec['name'] / 'grant.json')) + '.observe.jsonl')
        if not path.exists():
            continue
        logs += 1
        called = set()
        try:
            lines = path.read_text().splitlines()
            empty += not lines
            for line in lines:
                row = json.loads(line)
                # Valid JSON can still be a malformed observation, not an empty log.
                if not isinstance(row, dict):
                    raise ValueError('observe record must be an object')
                observed_digest = row.get('grant_digest', row.get('digest'))
                if not isinstance(observed_digest, str):
                    raise ValueError('observe digest must be a string')
                if observed_digest != grant['digest']:
                    continue
                if not all(isinstance(row.get(key), str) for key in ('command', 'verdict')):
                    raise ValueError('observe command and verdict must be strings')
                if row['verdict'] == 'would-refuse' and not isinstance(row.get('reason'), str):
                    raise ValueError('observe refusal reason must be a string')
                calls += 1
                called.add(row['command'])
                if row['verdict'] == 'would-refuse':
                    reasons[row['reason']] += 1
                    refused_commands[row['command']] += 1
            never.update(c['name'] for c in grant['commands'] if c['name'] not in called)
        except (OSError, ValueError, KeyError):
            unknown += 1
    return dict(state='unknown' if unknown else 'not-run' if not logs else 'empty' if not calls else 'result',
        jobs=len(rows), rules=dict(rules), shares={k: v / len(rows) for k, v in rules.items()},
        default_rate=rules['default'] / len(rows) if rows else None,
        bound_argument_share=bound / total if total else None,
        granted_never_called=dict(never), would_refuse=dict(reasons),
        would_refuse_commands=dict(refused_commands), calls=calls,
        logs=logs, empty_logs=empty, unknown_logs=unknown, not_run_logs=len(rows)-logs)


def _shows(shown, item):
    return (isinstance(shown, tuple) and len(shown) == 2 and getattr(shown[0], 'id', None) == item
            and isinstance(shown[1], dict) and shown[1].get('id') == item)


def read_seed(tracker, item, *, shown=None):
    """Retain bind inputs discarded by the generic WorkItem view."""
    from .work_item import exact
    if _shows(shown, item):
        data = seed_data(shown[0])
    else:
        shown = None
        data = seed_data(exact(tracker, item))
    if shown is not None or hasattr(tracker, '_bd_for'):
        if shown is not None:
            raw = shown[1]
        else:
            from . import spawn_attempt
            spawn_attempt.item_read()
            response = tracker._bd_for(item, 'show', item, '--json')
            if response.returncode:
                raise ValueError('grant seed detail unavailable')
            raw = json.loads(response.stdout)
        if isinstance(raw, dict) and 'issues' in raw:
            raw = raw['issues']
        if isinstance(raw, list):
            raw = raw[0] if len(raw) == 1 else {}
        if raw.get('id') != item:
            raise ValueError('grant seed identity mismatch')
        data['metadata'] = raw.get('metadata') or {}
        parents = [d.get('depends_on_id', d.get('id')) for d in raw.get('dependencies', [])
                   if d.get('type', d.get('dependency_type')) == 'parent-child']
        data['parent'] = raw.get('parent') or (parents[0] if len(parents) == 1 else None)
    return data


def resolve_item(root, tracker, item, *, seen=(), admins=frozenset(), shown=None, **kwargs):
    if item in seen or len(seen) > 8:
        raise ValueError('grant parent cycle or depth exceeded')
    shown = shown if _shows(shown, item) else None
    seed = read_seed(tracker, item, shown=shown) if shown else read_seed(tracker, item)
    assigned = [x[6:] for x in seed.get('labels', []) if x.startswith('grant:')]
    assignment = None
    if assigned:
        from .job_context import complete_comments
        from .work_item import _comments
        rows = complete_comments(shown[1]) if shown else None
        assignment = assignment_from(rows if rows is not None else _comments(tracker, item),
                                     assigned[0], admins)
    parent = seed.get('parent')
    # Parent lookup is lower priority than assignment/template. An unavailable
    # parent must not prevent an explicit assignment from resolving.
    parent_grant = None
    verified = bool(assigned) and bool((assignment or {}).get('assigned_by'))
    if parent and not verified and not any(matches(t, seed) for t in templates(root)):
        # Inherited binds describe the spawning job, even across multiple parents.
        parent_grant = resolve_item(root, tracker, parent, seen=(*seen, item),
                                    admins=admins, **kwargs)
    return resolve(root, seed, assignment=assignment, parent_grant=parent_grant, **kwargs)


def command(args, tracker, *, actor=None, role=None, admins=frozenset()):
    action = args.grant_action
    if action == 'stats':
        return stats(args.root, args.since)
    if action == 'replay':
        return {'state': 'not-run', 'reason': 'closed-seed replay deferred beyond slice A'}
    if action == 'show':
        return resolve_item(args.root, tracker, args.item, admins=admins)
    if role != 'administrator':
        raise ValueError('grant assign/clear requires caller st role administrator')
    from .work_item import exact, _comments, comment_verified
    item = exact(tracker, args.item)
    labels = [x for x in item.labels if not x.startswith('grant:')]
    if action == 'assign':
        if args.template not in {t['name'] for t in templates(args.root)}:
            raise ValueError('unknown grant template')
        labels.append('grant:' + args.template)
    change = {'template': args.template if action == 'assign' else None,
              'add': args.add if action == 'assign' else [],
              'remove': args.remove if action == 'assign' else [], 'assigned_by': actor}
    result = {'item': args.item, 'labels': labels, 'assignment': change, 'dry_run': args.dry_run}
    if args.dry_run:
        return result
    # The parseable comment is written first; if labels fail to land, its
    # template cannot activate on another template's label.
    body = ASSIGNMENT + json.dumps(change, sort_keys=True, separators=(',', ':'))
    receipt = _comments(tracker, args.item, body)
    if not comment_verified(tracker, args.item, body, receipt):
        raise ValueError('grant assignment comment readback unproven; do not retry')
    tracker.update(args.item, labels=','.join(labels))
    if set(exact(tracker, args.item).labels) != set(labels):
        raise ValueError('grant assignment label readback unproven; do not retry')
    return result


def add_parser(parser):
    actions = parser.add_subparsers(dest='grant_action', required=True)
    actions.add_parser('show').add_argument('item')
    assign = actions.add_parser('assign')
    assign.add_argument('item')
    assign.add_argument('template')
    assign.add_argument('--add', action='append', default=[])
    assign.add_argument('--remove', action='append', default=[])
    assign.add_argument('--dry-run', action='store_true')
    clear = actions.add_parser('clear')
    clear.add_argument('item')
    clear.add_argument('--dry-run', action='store_true')
    actions.add_parser('stats').add_argument('--since', help='UTC ISO timestamp')
    actions.add_parser('replay', help='report deferred closed-seed replay')
