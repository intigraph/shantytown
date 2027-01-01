"""The `chaski.live-jobs/v1` snapshot: every job that holds a PR or an item now.

Chaski's PR state backstop offers no work for a PR or item that already has a
job, so a job missing from this file becomes a duplicate. The snapshot is
therefore all or nothing. It covers every forge and job kind in the shared pool,
read once under the ledger lock, and a single active record that cannot be
described makes the whole document `complete: false`.

`stale_draft.snapshot` is a different contract for a different reader: one forge,
no expiry, and a job it cannot describe is left out.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import ephemeral as eph, job_names
from .publication_providers import provider_for
from .stale_draft import FORGES, stamp, write_atomic

SCHEMA = "chaski.live-jobs/v1"
# The longest validity the reader accepts.
VALID_S = 300
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class Unknown(ValueError):
    """What the pool holds could not be established."""


def _unique(pairs):
    # A plain load keeps the last of two values, so a second "state" could hide a holder.
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Unknown("repeated field")
    return obj


def _read(root, path):
    with eph._open_record(root, path) as (stream, _meta):
        return json.load(stream, object_pairs_hook=_unique)


def _names(repo: str, forge: str, aliases) -> list[str]:
    """`repo` and every name a configured rename links to it. A job keeps the name
    it was launched with, and the reader may use either side of the rename. The
    provider decides which configured renames apply on its forge."""
    aliases = provider_for(forge).repository_aliases(aliases)
    names = {repo.casefold(): repo}
    while True:
        linked = {n.casefold(): n for pair in aliases for n in pair
                  if any(m.casefold() in names for m in pair)}
        if not linked.keys() - names.keys():
            break
        names = linked | names
    return [names[key] for key in sorted(names)]


def _rows(rec: dict, state: str, aliases) -> list[dict]:
    """What one active job or ticket holds: its item, each haul member and its PR."""
    members = rec.get("bound_members", [])
    if not isinstance(members, list):
        raise Unknown("haul members unreadable")
    items = [rec["item"]] if rec.get("item") is not None else []
    if not all(isinstance(i, str) and i and not re.search(r"\s", i) for i in [*items, *members]):
        raise Unknown("item unreadable")
    if members and not items:
        raise Unknown("haul item missing")
    repo, forge = rec.get("repo"), rec.get("forge")
    if forge is not None and (not isinstance(forge, str) or forge not in FORGES):
        raise Unknown("forge unreadable")
    if repo is not None and (not isinstance(repo, str) or not _REPO.fullmatch(repo) or forge is None):
        raise Unknown("repository or its forge unreadable")
    published = rec.get("publication")
    if published is not None and not isinstance(published, dict):
        raise Unknown("publication unreadable")
    # A job launched without a PR can publish one while it runs.
    # Check each value before the set: it needs hashable members, and True == 1.
    raw = [n for n in (rec.get("pr"), (published or {}).get("pr")) if n is not None]
    if not all(type(n) is int and n > 0 for n in raw) or (raw and repo is None):
        raise Unknown("PR unreadable")
    prs = set(raw)
    if not prs and not items:
        raise Unknown("holds neither an item nor a PR")
    named = {"item": items[0]} if items else {}
    rows = [{"state": state, "forge": forge, "repo": name, "pr": n, **named}
            for n in sorted(prs) for name in _names(repo, forge, aliases)]
    return (rows or [{"state": state, **named}]) + [{"state": state, "item": m} for m in members]


def _held(root, aliases) -> list[dict]:
    """Every row the pool holds. The caller holds the ledger lock.

    A retained job whose slot was released is still ENDING, and still holds its
    item and PR, so capacity is never the question here."""
    out = []
    sources = ((eph.ledger_dir(root), job_names.is_record_file, "name", "live",
                (eph.LAUNCHING, eph.LIVE, eph.ENDING), (eph.DONE,)),
               (eph.queue_dir(root), eph.is_ticket_file, "id", "queued",
                (eph.QUEUED, eph.CLAIMED), ()))
    for directory, wanted, identity, state, holding, idle in sources:
        for path in eph._listed(directory, wanted):
            if path.name.endswith(eph.BINDING_SUFFIX):
                continue
            try:
                rec = _read(root, path)
                if not isinstance(rec, dict):
                    raise Unknown("not a record")
                if rec.get("state") in idle:
                    continue
                if rec.get("state") not in holding or rec.get(identity) != path.stem:
                    raise Unknown("state or identity unreadable")
                out += [row for row in _rows(rec, state, aliases) if row not in out]
            except Exception as error:  # noqa: BLE001 - whatever went wrong, this record is unknown
                why = str(error) if isinstance(error, Unknown) else type(error).__name__
                raise Unknown(f"{path.name}: {why}") from error
    return out


def _document(observed: int, jobs: list[dict], complete: bool) -> dict:
    return {"schema": SCHEMA, "complete": complete, "observed_at": stamp(observed),
            "expires_at": stamp(observed + VALID_S), "jobs": jobs}


def snapshot(root, aliases, clock=time.time) -> tuple[dict, str | None]:
    """(document, None), or an incomplete document and why. Caller holds the lock."""
    observed = int(clock())  # nothing can change between here and the last read
    try:
        jobs = _held(root, aliases)
        if not observed <= clock() < observed + VALID_S:
            raise Unknown("the read outlasted the snapshot")
    except (OSError, Unknown) as error:
        why = str(error) if isinstance(error, Unknown) else type(error).__name__
        return _document(observed, [], False), why
    return _document(observed, jobs, True), None


def publish(root, path: Path | None, clock=time.time) -> tuple[dict, str | None]:
    """Replace `path` with the pool as it is now; `path` None only builds it.

    The file is replaced under the same lock as the read, so a slower run never
    puts an older view over a newer one. When nothing can be written the earlier
    file is removed: it must not be read as the result of this run."""
    from . import config
    try:
        try:
            # lock() would create an empty ledger, and an empty pool is a real answer.
            if not eph.ledger_dir(root).is_dir():
                raise Unknown("no job ledger under this root")
            cfg, problem = config.load_or_default(root)
            if problem:
                raise Unknown("configuration unreadable")
            with eph.lock(root):
                doc, why = snapshot(root, cfg.operator.repository_aliases, clock)
                if path is not None:
                    write_atomic(path, doc)
                return doc, why
        except (Unknown, eph.Refused) as error:
            doc = _document(int(clock()), [], False)
            if path is not None:
                write_atomic(path, doc)
            return doc, str(error)
    except BaseException:
        if path is not None:
            Path(path).unlink(missing_ok=True)
        raise
