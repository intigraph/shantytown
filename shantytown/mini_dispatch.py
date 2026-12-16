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
    if not isinstance(value, dict) or set(value) - {'enabled', 'owner', 'directory', 'writable', 'references', 'merge'}:
        raise ValueError('mini needs enabled, owner, directory, writable and references settings')
    if type(value.get('enabled', False)) is not bool:
        raise ValueError('mini.enabled must be true or false')
    if value.get('merge', 'atomic') not in ('atomic', 'held'):
        raise ValueError('mini.merge must be atomic or held')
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
    unbound = isinstance(value, dict) and value.get('base') == 'UNBOUND'
    if unbound:
        keys = keys | {'state'}
    if (not isinstance(value, dict) or set(value) != keys
            or value['schema'] != 'quipu-mini-descriptor/v1'
            or value['outcome'] != ('OK' if require_head else 'UNKNOWN')
            or value['fork_name'] != journal['name'] or value['owner'] != journal['owner']
            or not _identity(value['mini'])
            or (value['home'] is not None if unbound else
                not _identity(value['home']) or value['home']['store_id'] == value['mini']['store_id'])
            or (not _cursor(value['mini_head'], value['mini']) if require_head else value['mini_head'] is not None)
            or value['error'] is not None):
        raise Refused('mini descriptor identity or schema unproven')
    if unbound:
        if (journal.get('merge') != 'held' or value['state'] != 'unbound'
                or value['writable'] != journal['writable']
                or value['references'] != [] or journal['references'] != []):
            raise Refused('unbound mini requires held mode and exact standalone membership')
        return value
    if journal.get('merge') == 'held':
        raise Refused('held mode requires an UNBOUND mini')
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
                   references=settings['references'], merge=settings.get('merge', 'atomic'),
                   phase='registering',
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
    if journal['phase'] in ('held-unbound', 'retired', 'held', 'unknown', 'registration-unknown', 'registering'):
        return journal
    try:
        if journal['phase'] == 'active':
            code, status = _call(journal, 'status', run=run)
            status = _result(status, journal, 'status')
            head = status.get('mini_head')
            if code or status.get('outcome') != 'OK' or not _cursor(head, journal['identity']):
                raise Refused('mini final head UNKNOWN')
            if journal.get('merge') == 'held':
                state = status.get('state')
                if (journal['base'] != 'UNBOUND'
                        or not isinstance(state, dict)
                        or state.get('registry') != 'unbound'
                        or type(state.get('mini_fenced')) is not bool
                        or status['descriptor']['mini_head'] != head):
                    raise Refused('held mini status or fence unproven')
                journal.update(phase='held-unbound', selected_head=head, status=status)
                _save(path, journal)
                return journal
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
    hold = (' Base UNBOUND; merge held until an explicit lead decision.'
            if binding.get('base') == 'UNBOUND' else '')
    return ('\n\nMini mode: item edits and draft closes are LOCAL PROPOSALS. Use ' + command
            + ' for proposal exploration and edits. Controller dispatch, plate, inbox and stop '
              'remain home-authoritative.' + hold + ' Do not merge or retire the mini yourself.\n')


# Stranded-mini recovery. A job that dies before a clean stop leaves an open
# home registration whose proposals home has not admitted; deleting or ignoring
# it drops that work silently. Tend reuses settle() for the merge, and anything
# it cannot prove merged is fenced with a recovery lease, given a durable hold
# receipt and reported to the lead. Nothing here ever retires as "abandoned".

def unmerged(root, rec):
    """True unless this job's mini is proven retired, or it never had one."""
    if not rec.get('mini'):
        return False
    try:
        journal = json.loads((Path(root) / 'minis' / rec['name'] / 'journal.json').read_text())
    except (OSError, ValueError, KeyError, TypeError):
        return True     # An unreadable journal is UNKNOWN, never "nothing to keep".
    return journal.get('phase') != 'retired'


def _control(owner, name, verb, *args, run):
    argv = ['quipu', 'mini', verb, '--owner', owner] + (['--name', name] if name else [])
    result = run(argv + list(args), capture_output=True, text=True, timeout=60,
                 env=home_environment())
    try:
        value = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise Refused(f'mini {verb} reply UNKNOWN: invalid JSON') from None
    if not isinstance(value, dict):
        raise Refused(f'mini {verb} reply UNKNOWN: invalid object')
    return result.returncode, value


def registrations(owner, *, run=None):
    """Every registration for owner from one complete native listing.

    A partial, truncated or foreign listing refuses: recovering from part of
    the registry would read an unlisted stranded mini as absent.
    """
    code, value = _control(owner, None, 'list', run=run or subprocess.run)
    listing = value.get('listing')
    if (not code and value.get('outcome') == 'OK' and value.get('owner') == owner
            and value.get('base') == 'UNBOUND' and isinstance(listing, list)
            and all(isinstance(row, dict) and row.get('owner') == owner
                    and isinstance(row.get('name'), str) and _identity(
                        {k: row.get(k) for k in ('store_id', 'log_epoch')})
                    for row in listing)):
        return [dict(entry=row, state='unbound') for row in listing]
    rows = listing.get('registrations') if isinstance(listing, dict) else None
    if (code or value.get('outcome') != 'OK' or value.get('owner') != owner
            or not isinstance(rows, list) or listing.get('schema') != 'quipu-mini-list/v1'
            or listing.get('complete') is not True or listing.get('truncated') is not False
            or type(listing.get('total')) is not int or listing['total'] != len(rows)):
        raise Refused('mini listing incomplete, truncated or foreign; nothing recovered')
    return rows


def _held_rows(journal):
    return {k: journal[k] for k in ('holds', 'rows', 'diagnostic') if journal.get(k) is not None}


def _fence(root, owner, name, journal, *, run):
    """Lease, then a durable hold receipt; the record stays in controller custody."""
    path = Path(root) / 'minis' / name / 'recovery.json'
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        record = None
    except (OSError, ValueError):
        record = {}
    if record and record.get('phase') == 'held':
        return record
    code, value = _control(owner, name, 'recover', run=run)
    lease = value.get('recovery')
    if (code or value.get('outcome') != 'OK' or not isinstance(lease, dict)
            or lease.get('schema') != 'quipu-mini-recovery-lease/v1' or lease.get('name') != name
            or not isinstance(lease.get('token'), str) or not lease['token']):
        # Exit 44 is a fence another recoverer holds: theirs to finish, not ours.
        return dict(phase='fenced-elsewhere' if code == 44 else 'unknown',
                    diagnostic=str(value.get('error') or 'recovery lease refused or UNKNOWN')[:200])
    # The token is a spent capability once held; persist only its evidence.
    record = dict(schema='shantytown-mini-recovery/v1', name=name, phase='leased',
                  lease=dict(principal=lease.get('principal'), expires_at=lease.get('expires_at')),
                  journal_phase=(journal or {}).get('phase'), held=_held_rows(journal or {}))
    _save(path, record)
    code, value = _control(owner, name, 'hold', '--lease-token', lease['token'], run=run)
    receipt = value.get('recovery')
    if (code or value.get('outcome') != 'OK' or not isinstance(receipt, dict)
            or receipt.get('schema') != 'quipu-mini-recovery-hold/v1' or receipt.get('name') != name):
        record.update(phase='unknown', diagnostic='hold receipt refused or UNKNOWN')
    else:
        record.update(phase='held', receipt=receipt)
    _save(path, record)
    return record


def recover(root, policy, *, live, report=None, run=None):
    """Recover every open registration with no live owner; one finding each.

    `live` is the set of job names whose owner may still write or settle.
    `report(finding)` tells the lead and returns True once delivered; delivery
    is recorded so a held mini is reported once, not on every tend pass.
    """
    settings = configuration(policy)
    if not settings.get('enabled', False):
        return []
    from .ephemeral import is_ephemeral_name, run_lock
    run = run or subprocess.run
    owner, findings = settings['owner'], []
    for row in registrations(owner, run=run):
        entry = row.get('entry') if isinstance(row, dict) else None
        name = entry.get('name') if isinstance(entry, dict) else None
        if not isinstance(name, str) or row.get('state') in ('retired', 'unbound') or name in live:
            continue
        if not is_ephemeral_name(name):
            # Another writer's registration: no journal here proves it is dead.
            findings.append(dict(name=name[:128], outcome='foreign', state=row.get('state')))
            continue
        with run_lock(root, name):
            finding = _recover_one(root, owner, name, row, run, report)
            if finding is not None:
                findings.append(finding)
    return findings


def _recover_one(root, owner, name, row, run, report):
    path = Path(root) / 'minis' / name / 'journal.json'
    try:
        journal = json.loads(path.read_text())
    except FileNotFoundError:
        journal = None
    except (OSError, ValueError):
        journal = {}
    if journal and journal.get('phase') == 'held-unbound':
        return None
    finding = dict(name=name, state=row.get('state'), item=(journal or {}).get('item'))
    if journal and journal.get('phase') in ('active', 'merging', 'retiring'):
        rec = dict(name=name, item=journal.get('item'),
                   mini=dict(identity=journal.get('identity'), base=journal.get('base')))
        try:
            journal = settle(root, rec, run=run)
        except (OSError, ValueError, KeyError, TypeError, Refused, subprocess.SubprocessError) as error:
            journal = dict(journal, phase='unknown', diagnostic=type(error).__name__)
        if journal.get('phase') == 'held-unbound':
            return None
        if journal.get('phase') == 'retired':
            return dict(finding, outcome='retired',
                        merge_id=(journal.get('receipt') or {}).get('merge_id'))
    try:
        record = _fence(root, owner, name, journal, run=run)
    except (OSError, ValueError, Refused, subprocess.SubprocessError) as error:
        record = dict(phase='unknown', diagnostic=type(error).__name__)
    finding.update(outcome='held' if record.get('phase') == 'held' else record.get('phase', 'unknown'),
                   journal='missing' if journal is None else (journal or {}).get('phase', 'unreadable'),
                   held=_held_rows(journal or {}))
    if record.get('diagnostic'):
        finding['diagnostic'] = record['diagnostic']
    if finding['outcome'] == 'fenced-elsewhere' or report is None or record.get('reported_at'):
        return finding
    try:
        delivered = report(finding)
    except Exception:  # noqa: BLE001 — undelivered stays unmarked and is retried next pass
        delivered = False
    finding['reported'] = bool(delivered)
    if delivered and record.get('schema'):
        record['reported_at'] = datetime.now(timezone.utc).isoformat()
        _save(Path(root) / 'minis' / name / 'recovery.json', record)
    return finding


def finding_text(finding):
    if finding['outcome'] == 'retired':
        return f"stranded mini {finding['name']} merged and retired (merge {finding.get('merge_id')})"
    if finding['outcome'] == 'foreign':
        return f"open mini {finding['name']} is not an ephemeral job's; left untouched"
    text = (f"stranded mini {finding['name']} ({finding.get('item') or 'item UNKNOWN'}): "
            f"{finding['outcome']}; journal {finding.get('journal')}. Proposals are NOT admitted; "
            "the mini file and journal are retained. Decide recovery into the merge path or an "
            "explicitly authorized abandonment.")
    if finding.get('diagnostic'):
        text += f" Diagnostic: {finding['diagnostic']}."
    if finding.get('held'):
        text += ' Held rows: ' + json.dumps(finding['held'], sort_keys=True)
    return text
