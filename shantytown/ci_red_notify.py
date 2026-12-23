"""Opt-in, durable CI notices after PR event admission has finished."""
from . import publication_providers as providers
import fnmatch
import hashlib
import json
import re
import time
from urllib.parse import quote

from . import ephemeral as eph, pr_events as pe


def recipient(ev, info, *, registry, jobs, assignee, fallbacks, read=None):
    def resolve(name):
        if not isinstance(name, str) or not name:
            return None
        if eph.is_ephemeral_name(name):
            # The PR's job may have ended days ago: `read` (by name) also
            # finds an archived record (aegis-wye3.2).
            job = next((j for j in jobs if j.get('name') == name), None)
            if job is None and read is not None:
                job = read(name)
            job = job or {}
            name = job.get('reports_to')
        if not isinstance(name, str) or not name or eph.is_ephemeral_name(name):
            return None
        try:
            return registry.get(name).name
        except (LookupError, ValueError, OSError):
            return None

    try:
        owner = resolve(assignee(ev['item'])) if ev.get('item') else None
    except (LookupError, ValueError, OSError, RuntimeError):
        owner = None
    branch = (info.get('head') or {}).get('ref', '')
    if branch.startswith('wt/'):
        branch = branch[3:]
    return owner or resolve(branch.split('/')[0]) or resolve(fallbacks.get(ev['repo']))


_FAILED = ('failure', 'error')


def _status_state(row):
    state = row.get('state', row.get('status'))
    if state not in (*_FAILED, 'success', 'pending', 'warning') or (
            row.get('status', state) != state):
        raise ValueError('status state unproved')
    return state


def _forgejo_statuses(ev, api):
    # The default page can omit the only failure. Keep the 100-row budget
    # even on servers that cap each request at 50.
    head = ev['head']
    if not isinstance(head, str) or not re.fullmatch('[0-9a-fA-F]{40}', head):
        raise ValueError('status head unproved')
    path = f"repos/{ev['repo']}/commits/{head}/status"
    aggregates = []
    rows = []
    for page in (1, 2):
        doc = api(f'{path}?limit=50&page={page}')
        if not isinstance(doc, dict) or doc.get('sha') != head:
            raise ValueError('status head unproved')
        if 'state' in doc or 'status' in doc:
            aggregates.append(_status_state(doc))
        batch = doc.get('statuses')
        if not isinstance(batch, list) or len(batch) > 50:
            raise ValueError('status coverage unknown')
        if page == 1:
            # Keep compact responses with only sha and statuses. A full
            # page or a combined verdict needs explicit coverage.
            total = doc.get('total_count')
            if set(doc) == {'sha', 'statuses'} and len(batch) < 50:
                total = len(batch)
            if type(total) is not int or not 0 <= total <= 100:
                raise ValueError('status coverage unknown')
        elif type(doc.get('total_count')) is not int or doc['total_count'] != total:
            raise ValueError('status count changed')
        if len(batch) != min(50, total - len(rows)):
            raise ValueError('status coverage incomplete')
        rows.extend(batch)
        if len(rows) == total:
            return rows, aggregates
    raise ValueError('status coverage incomplete')


def _forgejo_checks(ev, api):
    rows, aggregates = _forgejo_statuses(ev, api)
    head = ev['head']
    latest = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get('sha', head) != head:
            raise ValueError('status head unproved')
        name = row.get('context')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('status context unproved')
        state = _status_state(row)
        # A rerun can supersede a failure. Response order alone cannot
        # establish which result is current.
        ident = row.get('id')
        if 'id' in row:
            if type(ident) is not int or ident <= 0 or ident in seen:
                raise ValueError('status identity unproved')
            seen.add(ident)
        if name in latest:
            previous, _ = latest[name]
            if ident is None or previous is None:
                raise ValueError('status order unproved')
            if ident < previous:
                continue
        latest[name] = ident, state

    names = sorted(name for name, (_, state) in latest.items() if state in _FAILED)
    if aggregates and any(state in _FAILED for state in aggregates) != bool(names):
        raise ValueError('combined status unproved')
    return names


def checks(ev, api):
    """Return proven failing names or raise when the bounded read is inconclusive."""
    if providers.for_record(ev).combined_status:
        return _forgejo_checks(ev, api)
    owner, name = ev['repo'].split('/')
    query = ('query { repository(owner:' + json.dumps(owner) + ',name:' + json.dumps(name)
             + ') { object(oid:' + json.dumps(ev['head']) + ') { ... on Commit { oid '
             + 'statusCheckRollup { contexts(first:100) { pageInfo { hasNextPage } nodes { '
             + '__typename ... on CheckRun { name status conclusion } '
             + '... on StatusContext { context state } } } } } } } }')
    raw = api('graphql', '-f', 'query=' + query)
    if raw.get('errors'):
        raise ValueError('status query failed')
    commit = raw['data']['repository']['object']
    if commit['oid'] != ev['head']:
        raise ValueError('status head unproved')
    contexts = commit['statusCheckRollup']['contexts']
    if contexts['pageInfo']['hasNextPage']:
        raise ValueError('status coverage incomplete')
    names = []
    for row in contexts['nodes']:
        if row['__typename'] == 'CheckRun':
            if row['status'] == 'COMPLETED' and row['conclusion'] in (
                    'FAILURE', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE'):
                names.append(row['name'])
        elif row['__typename'] == 'StatusContext':
            if row['state'] in ('FAILURE', 'ERROR'):
                names.append(row['context'])
        else:
            raise ValueError('unknown check type')
    return sorted(set(names))



def required_contexts(repo, branch, forge, api):
    """The status contexts the forge REQUIRES to merge into branch.

    A frozenset of names (GitHub: exact) or patterns (Forgejo: globs). A
    readable branch that requires nothing gives the empty set. Raises when
    the set cannot be read: that is UNKNOWN, never "all checks" and never
    "none" (aegis-xkx)."""
    ref = quote(branch, safe='')
    info = api(f"repos/{repo}/branches/{ref}")
    if not isinstance(info, dict) or info.get('name') != branch:
        raise ValueError('branch protection unproved')
    if providers.provider_for(forge).inline_protection:
        if not info.get('protected') or not info.get('enable_status_check'):
            return frozenset()
        names = info.get('status_check_contexts')
        if not isinstance(names, list):
            raise ValueError('required contexts unreadable')
        return frozenset(n for n in names if isinstance(n, str) and n)
    if not isinstance(info.get('protected'), bool):
        raise ValueError('branch protection unproved')
    names = set()
    if info['protected']:
        checks = (info.get('protection') or {}).get('required_status_checks')
        if not isinstance(checks, dict):
            raise ValueError('required contexts unreadable')
        if checks.get('enforcement_level', 'everyone') != 'off':
            names.update(n for n in checks.get('contexts') or [] if isinstance(n, str))
            names.update(c.get('context') for c in checks.get('checks') or []
                         if isinstance(c, dict) and isinstance(c.get('context'), str))
    rules = api(f"repos/{repo}/rules/branches/{ref}")
    if not isinstance(rules, list):
        raise ValueError('ruleset rules unreadable')
    for rule in rules:
        if isinstance(rule, dict) and rule.get('type') == 'required_status_checks':
            for c in (rule.get('parameters') or {}).get('required_status_checks') or []:
                if isinstance(c, dict) and isinstance(c.get('context'), str):
                    names.add(c['context'])
    names.discard('')
    return frozenset(names)


def required_failing(failing, required, forge):
    """The failing names that a required context matches, in order."""
    if providers.provider_for(forge).context_globs:
        return [n for n in failing if any(fnmatch.fnmatchcase(n, p) for p in required)]
    return [n for n in failing if n in required]

def bounded(value, limit):
    return ' '.join(str(value).split()).encode('utf-8')[:limit].decode('utf-8', errors='ignore')


def drain(root, events, *, registry, jobs, assignee, fallbacks, api_for, deliver,
          retries=True, skip=()):
    """Run under the PR-event lock. Only the initial pass picks up orphan retries."""
    ledger = pe._ledger(root)
    notices, outcomes = {}, {}
    for row in ledger:
        if row.get('outcome', '').startswith('notify-'):
            notices[row['event_id']] = row
        else:
            outcomes[row['event_id']] = row
    candidates = {e['event_id']: e for e in events if e.get('reason') == 'ci-red'
                  and not pe.is_main_red(e)}
    candidates.update({eid: r['event'] for eid, r in notices.items()
                       if retries and r['outcome'] == 'notify-failed' and r['attempts'] < 2})

    def red_head(ev):
        return (ev.get('forge', 'github'), ev['repo'], ev['pr'], ev['head'])

    # One notice per red head (aegis-fh6.7). The triage event and a later fix
    # task for the same head carry different event_ids; keyed on event_id alone,
    # the owner got the same red twice, the second up to 73 minutes later.
    notified = {red_head(r['event']) for r in notices.values()
                if r['outcome'] == 'notify-sent' and isinstance(r.get('event'), dict)}

    def record(ev, outcome, attempts=0, detail=''):
        row = dict(ev, outcome='notify-' + outcome, attempts=attempts,
                   detail=bounded(detail, 300), event=ev, at=time.time())
        with pe.ledger_path(root).open('a') as stream:
            stream.write(json.dumps(row, sort_keys=True) + '\n')

    for eid, ev in candidates.items():
        if eid in skip:
            continue
        previous = notices.get(eid, {})
        if previous and (previous['outcome'] != 'notify-failed' or previous['attempts'] >= 2):
            continue
        outcome = outcomes.get(eid, {})
        if not outcome or outcome.get('outcome') in ('spawning', 'preflight-deferred'):
            continue
        if outcome.get('outcome') == 'superseded':
            record(ev, 'superseded')
            continue
        if red_head(ev) in notified:
            record(ev, 'duplicate', detail='owner already notified for this red head')
            continue
        attempts = previous.get('attempts', 0)
        try:
            api = api_for(ev)
            info = api(f"repos/{ev['repo']}/pulls/{ev['pr']}")
            if pe.pr_state(ev, info):
                record(ev, 'superseded')
                continue
            if (info.get('head') or {}).get('sha') != ev['head']:
                raise ValueError('head UNKNOWN')
            # Admission can resolve a missing item from the PR or job record.
            if outcome.get('item'):
                ev = dict(ev, item=outcome['item'])
            owner = recipient(ev, info, registry=registry, jobs=jobs,
                              read=lambda n: eph.read(root, n),
                              assignee=assignee, fallbacks=fallbacks)
            if not owner:
                record(ev, 'owner-unknown', detail='owner UNKNOWN')
                continue
            try:
                names = checks(ev, api)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError):
                names = None
            if names == []:
                record(ev, 'not-red', detail='current checks do not prove red')
                continue
            failing = ('checks UNKNOWN' if names is None else
                       ', '.join(bounded(n, 40) for n in names[:5])
                       + (f' +{len(names) - 5}' if len(names) > 5 else ''))
            # A manual job can share the head while this event is still queued.
            matched = [j for j in jobs if j.get('request_id') == eid
                       and (j.get('repo'), j.get('pr'), j.get('head'),
                            j.get('job'), j.get('forge', 'github')) ==
                       (ev['repo'], ev['pr'], ev['head'], ev['job'], ev.get('forge', 'github'))]
            if matched and outcome.get('outcome') == 'admitted':
                job = matched[-1]['name']
            elif outcome['outcome'] == 'admitted':
                # A queued admission has no ephemeral name yet.
                job = 'admitted (name UNKNOWN)'
            else:
                job = 'refused: ' + bounded(outcome.get('detail') or outcome['outcome'], 70)
            text = (f"CI RED {ev['repo']}#{ev['pr']} head {ev['head'][:12]}: failing {failing}"
                    f" | job {job} | event {eid[:12]}")
            fresh = api(f"repos/{ev['repo']}/pulls/{ev['pr']}")
            if pe.pr_state(ev, fresh):
                record(ev, 'superseded')
                continue
            if (fresh.get('head') or {}).get('sha') != ev['head']:
                raise ValueError('delivery head UNKNOWN')
            attempts += 1
            deliver(owner, text, 'ci-red:' + eid)
            record(ev, 'sent', attempts, owner)
            notified.add(red_head(ev))
        except Exception as error:  # noqa: BLE001 -- a broken inbox must not stop the drain
            record(ev, 'failed', max(attempts, previous.get('attempts', 0) + 1), str(error))


def itemless_key(repo, day):
    """The digest's delivery key. The repository name cannot go in verbatim:
    its '/' fails the delivery-key grammar, so every digest was refused and
    reported as delivery UNKNOWN, and a long name could pass the 128-character
    cap. A digest of the name keeps one key per repository and day."""
    return f"itemless:{day}:{hashlib.sha256(repo.encode()).hexdigest()[:32]}"


def itemless_digest(root, now, *, registry, fallbacks, deliver):
    """Once a day per repository, one line to its owner: how many PR events in
    the previous UTC day stayed item-less (no job, no minted item). Counted by
    event, dated by its first item-less refusal. Delivery is keyed per repo and
    day, so a repeat drain sends nothing twice. Returns printable notes."""
    import datetime as dt
    day = (dt.datetime.fromtimestamp(now, dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
    first = {}
    for row in pe._ledger(root):
        if row.get('outcome') in ('refused', 'expired') and pe.ITEMLESS in str(row.get('detail', '')):
            eid = row.get('event_id')
            if eid and (eid not in first or row.get('at', 0) < first[eid].get('at', 0)):
                first[eid] = row
    per_repo = {}
    for row in first.values():
        try:
            when = dt.datetime.fromtimestamp(float(row['at']), dt.timezone.utc).date().isoformat()
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if when == day and isinstance(row.get('repo'), str):
            per_repo.setdefault(row['repo'], []).append(row)
    notes = []
    for repo, rows in sorted(per_repo.items()):
        try:
            owner = registry.get(fallbacks.get(repo)).name if fallbacks.get(repo) else None
        except (LookupError, ValueError, OSError):
            owner = None
        prs = sorted({r.get('pr') for r in rows if isinstance(r.get('pr'), int)})
        shown = ', '.join(f'#{n}' for n in prs[:8]) + (f' +{len(prs) - 8}' if len(prs) > 8 else '')
        text = (f"ITEM-LESS {repo} {day}: {len(rows)} PR events got no job "
                f"(PRs {shown}); no job record or title/body item named a work item")
        if not owner:
            notes.append(f"item-less digest {repo} {day}: owner UNKNOWN; {len(rows)} events")
            continue
        try:
            deliver(owner, text, itemless_key(repo, day))
            notes.append(f"item-less digest {repo} {day} -> {owner}: {len(rows)} events")
        except Exception as error:  # noqa: BLE001 -- a broken inbox must not stop the drain
            notes.append(f"item-less digest {repo} {day}: delivery UNKNOWN ({bounded(error, 120)})")
    return notes
