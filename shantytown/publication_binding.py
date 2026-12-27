"""Private GitHub lifecycle evidence produced only at final controller read-back."""
from __future__ import annotations

import json

from . import publication_providers as providers
from . import ephemeral as eph
from .pr_preflight import BEAD


def _repo(value):
    return (isinstance(value, str) and eph._REPO.fullmatch(value)
            and all(part not in ('.', '..') for part in value.split('/')))


def items(primary, additional):
    if not isinstance(additional, list) or len(additional) > 4:
        raise ValueError('expected at most four additional items')
    ordered = [primary, *additional]
    if (not all(isinstance(item, str) and BEAD.fullmatch(item) for item in ordered)
            or len(set(ordered)) != len(ordered)):
        raise ValueError('expected distinct concrete item IDs')
    return ordered


def configuration(table):
    if not isinstance(table, dict):
        raise ValueError('expected a table keyed by owner/repo:primary')
    for key, extra in table.items():
        repo, _, primary = key.partition(':')
        if not _repo(repo):
            raise ValueError('invalid repository')
        items(primary, extra)
    return table


def _final(rec, name, repo, pr, branch):
    pub = rec.get('publication') or {}
    end = rec.get('end_publication') or {}
    head = pub.get('head')
    return (rec.get('name') == name and eph.record_is_job(rec, 'task') and providers.for_record(rec).result_urls
            and not rec.get('publication_refusal')
            and rec.get('repo') == pub.get('repo') == repo and pub.get('branch') == branch
            and all(type(n) is int and n == pr for n in (rec.get('pr'), pub.get('pr'), end.get('pr')))
            and isinstance(head, str) and eph._SHA.fullmatch(head) and head == end.get('head')
            and pub.get('verified') is True and pub.get('final') is True
            and end.get('state') == 'published' and end.get('final') is True)


def publish(root, rec, additional, *, board_binding=False):
    """Caller holds the ledger lock and just saved this DONE checkpoint."""
    pub = rec['publication']
    branch = pub.get('branch')
    if not providers.for_record(rec).result_urls or not isinstance(branch, str) or not branch.startswith('wt/'):
        return
    owner = branch[3:]
    publisher = rec['name']
    repo, pr = rec.get('repo'), rec.get('pr')
    if (not eph.lock_held(root) or rec.get('result') is not None
            or not eph.name_fits(owner, 'task') or not _repo(repo) or type(pr) is not int or pr < 1
            or not _final(rec, publisher, repo, pr, branch)):
        raise eph.Refused('invalid final publication identity')
    original = rec
    if publisher != owner:
        # A repair lease proves the new head, never which item opened the PR.
        original = eph._read_record(root, eph.record_path(root, owner), trusted=True)
        group = original.get('bound_haul') or {}
        # A haul that hands over ends as blocked, but _final proves that its
        # finished members were delivered in this pull request.
        delivered = group.get('handoff') and not group.get('undelivered')
        if (not _final(original, owner, repo, pr, branch)
                or not delivered
                and (original.get('result') or {}).get('verdict') not in ('done', 'yielded')):
            raise eph.Refused('unproved branch owner')
    primary = original.get('item')
    if original.get('bound_haul'):
        from .bound_haul import completed
        # Only delivered members enter the landing lifecycle. Seeds closes
        # the grouping itself at finish, even after a partial run.
        keys = [row['id'] for row in completed(original)]
        if not keys:
            raise eph.Refused('no completed bound haul members')
        linked = items(keys[0], keys[1:])
    else:
        linked = items(primary, additional.get(f'{repo}:{primary}', []))
    document = dict(version=1, forge='github', repo=repo, pr=pr, branch=branch,
                    head=pub['head'], owner_job=owner, publisher_job=publisher,
                    items=linked, verified=True, final=True)
    if board_binding:
        # A crash after the branch file is replaced must leave enough evidence
        # to distinguish this publication from a later repair, even at the same head.
        rec['board_binding_intent'] = document
        eph.write(root, rec)
    eph._write_record(root, eph.ledger_dir(root) / (owner + eph.BINDING_SUFFIX), document)
    return document


def recover(root, rec):
    """Consume an interrupted intent under the result commit's ledger lock."""
    document = rec.pop('board_binding_intent', None)
    if not document:
        return
    try:
        owner = document['owner_job']
        if (not eph.name_fits(owner, 'task') or document['publisher_job'] != rec['name']
                or document['head'] != rec['end_publication']['head']):
            return
        path = eph.ledger_dir(root) / (owner + eph.BINDING_SUFFIX)
        if eph._read_record(root, path, trusted=True) == document:
            rec['board_binding'] = document
    except (OSError, ValueError, eph.Refused, TypeError, KeyError):
        # An unreadable local record proves nothing and cannot prevent ending.
        return


def board_notes(document):
    key = f"binding-v1 {document['forge']}:{document['repo']}#{document['pr']};"
    return key + "\n" + json.dumps(document, separators=(',', ':'))
