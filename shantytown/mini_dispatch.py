"""Controller custody for opt-in ephemeral mini proposals.

Quipu owns merge semantics. Journal before each effect, reconcile lost replies
by the frozen incoming cursor, and retain every uncertain or held proposal.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .ephemeral import Refused

SELECTORS = ('SD_MINI', 'SD_MINI_DESCRIPTOR', 'SEEDS_MINI', 'SEEDS_MINI_DESCRIPTOR')


def home_environment(env=None):
    return {k: v for k, v in (os.environ if env is None else env).items()
            if k not in SELECTORS}


def configuration(value):
    if not isinstance(value, dict) or set(value) - {'enabled', 'owner', 'directory', 'writable', 'references'}:
        raise ValueError('mini needs enabled, owner, directory, writable and references settings')
    if type(value.get('enabled', False)) is not bool:
        raise ValueError('mini.enabled must be true or false')
    if not value.get('enabled', False):
        return dict(value)
    owner = value.get('owner')
    directory = value.get('directory')
    writable, references = value.get('writable'), value.get('references', [])
    if (not isinstance(owner, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', owner)
            or '..' in owner or owner == '.'):
        raise ValueError('mini.owner must be an opaque owner key')
    if not isinstance(directory, str) or not Path(directory).is_absolute() or '..' in Path(directory).parts:
        raise ValueError('mini.directory must be the absolute native owner mini directory')
    if (not isinstance(writable, list) or not writable or not isinstance(references, list)
            or len(writable) + len(references) > 256
            or any(not isinstance(x, str) or not re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:[^\s]+$', x)
                   for x in writable + references)
            or len(set(writable + references)) != len(writable + references)):
        raise ValueError('mini graph members must be unique exact IRIs, with at least one writable member')
    return dict(value, references=references)


def _save(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _identity(value):
    return (isinstance(value, dict) and set(value) == {'store_id', 'log_epoch'}
            and all(isinstance(v, str) and v for v in value.values()))


def _cursor(value, identity):
    return (isinstance(value, dict) and set(value) == {'store_id', 'log_epoch', 'tx'}
            and {k: value[k] for k in ('store_id', 'log_epoch')} == identity
            and type(value['tx']) is int and value['tx'] >= 0)


def descriptor(value, journal, *, require_head=True):
    keys = {'schema', 'outcome', 'fork_name', 'owner', 'home', 'mini', 'base',
            'writable', 'references', 'mini_head', 'merged_head', 'holds',
            'remainder', 'merge_id', 'receipt', 'error'}
    if (not isinstance(value, dict) or set(value) != keys
            or value['schema'] != 'quipu-mini-descriptor/v1'
            or value['outcome'] != ('OK' if require_head else 'UNKNOWN')
            or value['fork_name'] != journal['name'] or value['owner'] != journal['owner']
            or not _identity(value['home']) or not _identity(value['mini'])
            or value['home']['store_id'] == value['mini']['store_id']
            or (not _cursor(value['mini_head'], value['mini']) if require_head else value['mini_head'] is not None)
            or value['error'] is not None):
        raise Refused('mini descriptor identity or schema unproven')
    base = value['base']
    if (not isinstance(base, dict) or set(base) != {'local_tx', 'catalog_revision', 'owner_generation',
                                                   'policy_revision', 'digest', 'shapes_hash'}
            or any(type(base[k]) is not int or base[k] < 0
                   for k in ('local_tx', 'catalog_revision', 'owner_generation'))
            or any(not isinstance(base[k], str) or not base[k]
                   for k in ('policy_revision', 'digest', 'shapes_hash'))):
        raise Refused('mini base cut unproven')
    for field, expected in (('writable', journal['writable']), ('references', journal['references'])):
        rows = value[field]
        fields = {'iri', 'pinned_tx'} | ({'owner_store_id'} if field == 'references' else set())
        if (not isinstance(rows, list) or len(rows) != len(expected)
                or any(not isinstance(row, dict) or set(row) != fields
                       or type(row['pinned_tx']) is not int or row['pinned_tx'] != base['local_tx']
                       or field == 'references' and row['owner_store_id'] != value['home']['store_id']
                       for row in rows)
                or {row['iri'] for row in rows} != set(expected)):
            raise Refused('mini membership or pinned cut differs')
    return value


def _call(journal, verb, *args, run=None):
    argv = ['quipu', 'mini', verb, '--owner', journal['owner'], '--name', journal['name']]
    if verb != 'receipt':
        argv += ['--mini', journal['filename']]
    result = (run or subprocess.run)(argv + list(args), capture_output=True, text=True,
                                     timeout=60, env=home_environment())
    try:
        value = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise Refused('mini reply UNKNOWN: invalid JSON; reconcile before another write') from None
    if not isinstance(value, dict):
        raise Refused('mini reply UNKNOWN: invalid object')
    return result.returncode, value


def enroll(root, rec, policy, *, run=None):
    settings = configuration(policy)
    if not settings.get('enabled', False):
        return None
    if 'uid_binding' in rec:
        raise Refused('mini isolated descriptor projection not enrolled; no registration attempted')
    directory = Path(root) / 'minis' / rec['name']
    if directory.exists():
        raise Refused('mini journal already exists; reconcile registration before retry')
    directory.mkdir(mode=0o700, parents=True)
    journal = dict(schema='shantytown-mini-journal/v1', name=rec['name'], item=rec['item'],
                   session=rec.get('session'), owner=settings['owner'],
                   filename=rec['name'] + '.db', writable=settings['writable'],
                   references=settings['references'], phase='registering',
                   timestamp=datetime.now(timezone.utc).isoformat())
    path = directory / 'journal.json'
    _save(path, journal)
    rec['mini'] = dict(schema='shantytown-mini-binding/v1', mode='mini', journal=str(path),
                       descriptor=str(directory / 'descriptor.json'),
                       file=str(Path(settings['directory']) / journal['filename']))
    # The native register operation also materializes. Never invoke both aliases.
    args = ['--timestamp', journal['timestamp']]
    for field, flag in (('writable', '--writable'), ('references', '--reference')):
        for iri in journal[field]:
            args += [flag, iri]
    try:
        code, value = _call(journal, 'register', *args, run=run)
        journal['registration'] = value
        _save(path, journal)
        if code:
            raise Refused('mini registration refused or UNKNOWN; custody retained')
        value = descriptor(value, journal)
        _save(rec['mini']['descriptor'], value)
        journal.update(phase='active', identity=value['mini'], home=value['home'], base=value['base'])
        rec['mini'].update(identity=value['mini'], base=value['base'])
        _save(path, journal)
        return rec['mini']
    except (OSError, ValueError, subprocess.SubprocessError, Refused):
        journal['phase'] = 'registration-unknown'
        _save(path, journal)
        raise Refused('mini registration not verified; journal retained for reconciliation') from None


def _result(value, journal, verb):
    if (value.get('schema') != 'quipu-mini-result/v1' or value.get('verb') != verb
            or value.get('fork_name') != journal['name'] or value.get('owner') != journal['owner']):
        raise Refused('mini result binding unproven')
    observed = descriptor(value.get('descriptor'), journal, require_head=verb != 'receipt')
    if any(observed[k] != journal[k] for k in ('home', 'base')) or observed['mini'] != journal['identity']:
        raise Refused('mini result identity or base changed')
    return value


def settle(root, rec, *, run=None):
    binding = rec.get('mini')
    if not binding:
        return None
    path = Path(root) / 'minis' / rec['name'] / 'journal.json'
    journal = json.loads(path.read_text())
    if (journal.get('schema') != 'shantytown-mini-journal/v1'
            or journal.get('name') != rec['name'] or journal.get('item') != rec['item']
            or journal.get('identity') != binding.get('identity')
            or journal.get('base') != binding.get('base')):
        raise Refused('foreign or incomplete mini journal; custody retained')
    if journal['phase'] in ('retired', 'held', 'unknown', 'registration-unknown', 'registering'):
        return journal
    try:
        if journal['phase'] == 'active':
            code, status = _call(journal, 'status', run=run)
            status = _result(status, journal, 'status')
            head = status.get('mini_head')
            if code or status.get('outcome') != 'OK' or not _cursor(head, journal['identity']):
                raise Refused('mini final head UNKNOWN')
            journal.update(phase='merging', selected_head=head,
                           incoming=f"{head['store_id']}@{head['log_epoch']}#{head['tx']}",
                           merge_timestamp=datetime.now(timezone.utc).isoformat())
            _save(path, journal)
            try:
                code, merged = _call(journal, 'merge', '--mode', 'atomic', '--timestamp',
                                     journal['merge_timestamp'], run=run)
                merged = _result(merged, journal, 'merge')
                journal['merge'] = merged
                _save(path, journal)
                if merged.get('outcome') == 'HELD':
                    journal.update(phase='held', holds=merged.get('holds'), rows=merged.get('receipt'))
                    _save(path, journal)
                    return journal
                if code or merged.get('outcome') not in ('OK', 'ALREADY_APPLIED'):
                    journal.update(phase='unknown', diagnostic='native merge refused or UNKNOWN')
                    _save(path, journal)
                    return journal
            except (OSError, subprocess.SubprocessError, Refused):
                pass  # A lost reply is reconciled by incoming, never another merge.
        if journal['phase'] == 'merging':
            code, receipt = _call(journal, 'receipt', '--incoming', journal['incoming'],
                                  '--mode', 'atomic', run=run)
            receipt = _result(receipt, journal, 'receipt')
            native = receipt.get('receipt')
            if (code or receipt.get('outcome') not in ('OK', 'ALREADY_APPLIED')
                    or not isinstance(native, dict) or native.get('held') != 0
                    or native.get('incoming') != journal['incoming']
                    or not isinstance(native.get('merge_id'), str) or not native['merge_id']
                    or receipt.get('merge_id') != native['merge_id']
                    or receipt.get('remainder') is not None):
                raise Refused('mini receipt incomplete, foreign or pending')
            journal.update(phase='retiring', receipt=receipt)
            _save(path, journal)
            code, retired = _call(journal, 'retire', '--reason', 'final-merge',
                                  '--timestamp', journal['merge_timestamp'], run=run)
            journal['retirement'] = retired
            _save(path, journal)
            if code:
                raise Refused('mini retirement UNKNOWN')
        # Restart after an uncertain retirement is read-only reconciliation.
        code, status = _call(journal, 'status', run=run)
        status = _result(status, journal, 'status')
        retirement = status.get('retirement')
        if (code or status.get('outcome') != 'OK'
                or status.get('state') != {'registry': 'retired', 'mini_fenced': True}
                or not isinstance(retirement, dict)
                or retirement.get('store_id') != journal['identity']['store_id']
                or retirement.get('name') != journal['name']
                or retirement.get('last_merge') != journal['receipt']['merge_id']
                or retirement.get('fenced_head') != journal['selected_head']['tx']):
            raise Refused('mini retirement fence or home closure unproven')
        journal.update(phase='retired', retirement=status)
    except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.SubprocessError) as error:
        journal.update(phase='unknown', diagnostic=type(error).__name__)
    _save(path, journal)
    return journal


def proposal_instructions(rec):
    import shlex
    binding = rec.get('mini')
    if not binding:
        return ''
    command = shlex.join(['sd', '--mini', binding['file'], '--mini-descriptor', binding['descriptor']])
    return ('\n\nMini mode: item edits and draft closes are LOCAL PROPOSALS. Use ' + command
            + ' for proposal exploration and edits. Controller dispatch, plate, inbox and stop '
              'remain home-authoritative. Do not merge or retire the mini yourself.\n')
