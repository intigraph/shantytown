"""One administrator handoff on an empty pool transition.

# arming: library, from the final teardown commit only.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

from . import ephemeral as eph, job_names, ready_capacity
from .files import FilesRegistry, write_json_atomic
from .inbox import FilesInbox, MessageGraphInbox, TrackerInbox


def _empty(root):
    if (eph._listed(eph.queue_dir(root), eph.is_ticket_file)
            or eph._listed(ready_capacity.directory(root), lambda n: n.endswith(".json"))):
        return False
    # A missing or malformed record must never turn into spare capacity.
    # Reuse teardown's parse_once snapshot for the capacity and final checks.
    # Each pass still sees newly reserved jobs and changed files.
    expected = {p for p in eph._listed(eph.ledger_dir(root), job_names.is_record_file)
                if not p.name.endswith(eph.BINDING_SUFFIX)}
    for path, row, error in eph._hot_records(root, ended=False):
        if error:
            raise error
        if row.get("state") != eph.DONE:
            return False
        eph._validate_ended(path, row)
        expected.remove(path)
    return not expected


def last_release(root, rec):
    """Called under the ledger lock, after ENDING became DONE."""
    try:
        return bool(rec.get("administrator") and _empty(root))
    except Exception as error:
        print(f"pool refill: inventory UNKNOWN ({type(error).__name__})", file=sys.stderr)
        return False


def _admitted(args, cfg, admin, harness):
    from . import cli
    from .protocols import Agent

    if not cfg.governor.active and not cfg.accounts:
        return True
    # Only a request to inspect work. Never start a fleet census from teardown.
    probe = Agent(name="eph-task-pool", role="worker", roles=("worker", "first"),
                  harness=harness, host=cfg.host_name, reports_to=admin)
    _, governors = cli._local_governors(args)
    _, governor, missing = cli._governor_for(cfg, governors, probe, args.root)
    if missing or governor is None:
        return False
    verdict = governor.evaluate(persist=False)
    return not (verdict.signal_lost or verdict.frozen or verdict.drains
                or verdict.max_agents == 0 or verdict.excludes(probe, cfg.catalog()))


def _previous(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError("unreadable refill reservation")
    return value


def _held(root):
    from . import dream_drain, quiet_time

    quiet = quiet_time.read(root)
    if quiet.held is not False or quiet.launch_unknown is not False:
        return True
    return (dream_drain.active(root)[1] != {}
            or bool(eph.pool_refusal(eph.pool_state(root, strict=True))))


def _request(root, rec):
    from . import cli, config, inbox_count_cache, job_caller, stop_pool

    if job_caller.drain_refusal(root, source=rec["name"]):
        return
    cfg = config.load(root)
    admin = rec["administrator"]
    if (not cfg.ephemeral.declared or cfg.ephemeral.recruit or admin in cfg.ephemeral.paused_agents
            or rec.get("host") not in (None, cfg.host_name)):
        return
    registry = FilesRegistry(root / "crew")
    cards = registry.all().exact()
    owners = [c for c in cards if c.role == "administrator"
              and c.host in (None, cfg.host_name)]
    if len(owners) != 1 or owners[0].name != admin:
        return
    owner = owners[0]
    if owner.retired or _held(root):
        return
    pool = stop_pool.read(root, cfg, None, owner=owner)
    if not pool or not pool.startable or pool.used or pool.queued or pool.planned:
        return
    args = SimpleNamespace(root=root)
    if eph.harness_off(cfg.ephemeral, rec["harness"]):
        return
    if not _admitted(args, cfg, admin, rec["harness"]):
        return

    # Coalesce successive empty periods while the previous request is unread.
    # A named lookup avoids enumerating an administrator's entire inbox.
    args.backend = cli._backend(args, "beads")
    box = cli._inbox(args, default="beads")
    if not getattr(box, "supports_keyed_delivery", False):
        print(f"pool refill: {args.backend} unsupported for keyed inbox delivery", file=sys.stderr)
        return
    if isinstance(box.raw, FilesInbox):
        route, legacy = "files", "forgejo"
    elif isinstance(box.raw, MessageGraphInbox):
        route, legacy = "message-graph", "seeds"
    elif isinstance(box.raw, TrackerInbox):
        route, legacy = "seed", "seeds"
    else:
        raise ValueError("unknown refill inbox route")

    # Older reservations named the tracker. Both file aliases wrote to one
    # directory, while seeds could write to either store. A lost reply has
    # no receipt to disambiguate it, so it must still block both stores.
    path = eph.ledger_dir(root) / f"pool-refill-{route}-{admin}.json"
    legacy_path = eph.ledger_dir(root) / f"pool-refill-{legacy}-{admin}.json"
    previous = _previous(path)
    prior = _previous(legacy_path)
    key = "pool-refill:" + rec["name"]
    for name, row in ((route, previous), (legacy, prior)):
        if row is None:
            continue
        if row["admin"] != admin or row["backend"] != name or not row.get("receipt"):
            return
        receipt = row["receipt"]
        if name == "seeds" and MessageGraphInbox._is_window(receipt) != (route == "message-graph"):
            continue
        if row["key"] == key:
            return
        old = box.get_message(admin, receipt)
        if not old or old.to != admin or old.id != receipt or old.read is not True:
            return

    def blocked():
        # Inbox I/O can outlast a card rotation or a governor change. Check
        # the pinned recipient by name, never redirect an in-flight request.
        current = config.load(root)
        return (current.host_name != cfg.host_name
                or not current.ephemeral.declared or current.ephemeral.recruit
                or admin in current.ephemeral.paused_agents
                or eph.harness_off(current.ephemeral, rec["harness"])
                or not _admitted(args, current, admin, rec["harness"])
                or _held(root) or registry.get(admin) != owner)

    body = (f"Last job exited. 0 live, 0 queued, {pool.free} free slots, "
            f"{pool.startable} task openings ({pool.ordinary} ordinary). "
            "Check ready work and refill eligible slots through normal admission. "
            "Respect current ownership and holds.")
    claim = dict(key=key, admin=admin, backend=route)
    with eph.lock(root):
        if (_previous(path) != previous or _previous(legacy_path) != prior
                or not _empty(root) or _held(root)):
            return
        # Reserve before crossing the inbox boundary. A lost reply must not
        # authorize a second send, even after a controller restart.
        write_json_atomic(path, claim)

    # Evaluate admission outside the lock. Only undo our own known-unsent
    # reservation; after deliver_once starts even a lost reply must stand.
    allowed = False
    try:
        allowed = not blocked()
    finally:
        if not allowed:
            with eph.lock(root):
                if _previous(path) == claim:
                    if previous is None:
                        path.unlink()
                    else:
                        write_json_atomic(path, previous)
    if not allowed:
        return
    msg = box.deliver_once(admin, body, key, frm="st job pool")
    if not msg or not msg.id or msg.to != admin or msg.body != body:
        raise ValueError("refill receipt mismatch")
    write_json_atomic(path, dict(claim, receipt=msg.id))
    inbox_count_cache.invalidate(admin)
    if msg.read is False:
        cli._wake_result_card(cli._panes(args), owner, body, held=blocked)


def request(root, rec):
    try:
        _request(Path(root), rec)
    except (Exception, SystemExit) as error:
        # Neither a refusal nor an uncertain acknowledgement undoes disposal.
        print(f"pool refill: handoff unconfirmed ({type(error).__name__})", file=sys.stderr)
