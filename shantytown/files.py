"""files — the zero-dependency floor.

This module is BOTH the flat registry and the files tracker. It is the second
implementation of each, and its job is to fail loudly if quipu or beads have
leaked into the core. If this is hard to write, the interface is wrong.
"""
from __future__ import annotations
import json
import os
import fcntl
from contextlib import contextmanager
from pathlib import Path

from .answer import Answer
from . import operator_policy
from .deferral_notes import MARKER_PREFIX, merge_deferral_notes
from .ask_visibility import is_ask
from .inbox import is_board_message, is_ops_record, is_unworkable
from .protocols import (Agent, BLOCKER_KIND_LABELS, WorkItem, blocker_kind,
                        _PLATE_RANK, plate_key)
# The pane-naming policy lives with the tier that writes cards. Imported under a
# clear name because this module is the zero-dependency floor and a bare
# `pane_for` here would read as its own.
from .tier import pane_for as tier_pane_for


def write_json_atomic(path: Path, value) -> None:
    """Write JSON as tmp + rename — a reader sees the old file or the new one,
    never a torn one.

    THE INCIDENT (aegis-ey7n, and events.py's ev-172 before it, same night,
    same disk-full): `write_text()` straight to the final name truncates FIRST.
    A writer killed between the truncate and the write — ENOSPC at 22:37:37 did
    exactly this to notify's blocked.json — leaves a 0-byte file. Every torn
    JSON store then becomes somebody's dam downstream (ev-172 froze sattler's
    drain 47 events deep; she re-slung a closed bead twice off the stale view).
    `os.replace` within one directory is atomic on POSIX.

    events.py carries its own private copy of this pattern (franklin's a12f16e,
    which predates this helper); everything else writes through here.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True))
    os.replace(tmp, path)


def write_text_atomic(path: Path, text: str, *, expected: str | None = None,
                      private: bool = False, require_absent: bool = False) -> None:
    """write_json_atomic for TEXT a caller already rendered (TOML, JSON with its
    own layout), with the three properties a file other processes LAUNCH on
    needs (aegis-yb8ifi, emitted role settings):

    - a UNIQUE temp name in the same directory, so two concurrent writers of
      one file cannot interleave into one temp file (`st ops hooks apply` and a
      `roles set` can run at once);
    - the file's MODE is kept. Live role files differ (codex lead/worker
      config.toml 0600, the rest 0664, measured 2026-09-30); mkstemp's 0600
      would narrow shared ones, and a fixed default would widen private ones.
      A new file gets what write_text would have given it (0666 & ~umask);
    - a symlinked path is written THROUGH (the target is replaced, the link
      stays), as write_text did; os.replace on the link would swap it for a
      regular file.
    A failure at any point leaves the previous file untouched and no temp file."""
    import tempfile
    target = Path(os.path.realpath(path))
    try:
        mode = os.stat(target).st_mode & 0o7777
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600 if private else mode)
        # Detect out-of-band edits during rendering or fsync. Cooperating
        # writers still need a lock through the rename.
        if expected is not None and (path.resolve() != target or target.read_text() != expected):
            raise OSError("settings changed during update")
        if require_absent:
            # Another writer may have created an explicit distrust decision
            # since rendering began. Never follow a newly created final symlink.
            if expected is not None or path.parent.resolve() / path.name != target:
                raise OSError("settings changed during update")
            os.link(tmp, target)
            os.unlink(tmp)
        else:
            os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # The rename is durable only once the DIRECTORY entry is on disk. Best-effort:
    # the file is already correct for every reader, and some filesystems refuse it.
    try:
        dfd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


class FilesRegistry:
    """Identity from a directory of yaml-ish json. The leak detector for quipu."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def get(self, name: str) -> Agent:
        p = self.root / f"{name}.json"
        if not p.is_file():
            raise LookupError(f"no such agent: {name} (looked in {p})")
        d = json.loads(p.read_text())
        if d.get('auto_failover') is not None and type(d['auto_failover']) is not bool:
            raise ValueError('auto_failover must be an explicit boolean')
        from .harness_options import validate
        options = validate(d.get("harness_options"))
        return Agent(
            name=name, harness_options=options,
            role=d.get("role", "worker"),
            reports_to=d.get("reports_to"),
            pane=d.get("pane"),
            model=d.get("model"),
            workspace=d.get("workspace"),
            workspace_source=d.get("workspace_source"),
            harness=d.get("harness"),
            dangerous=d.get("dangerous", False),
            chrome=d.get("chrome", False),
            # No default: a card that does not carry `retired` reads None —
            # "nobody said" — so a read/write round-trip cannot invent a
            # retirement decision the card never recorded (aegis-6hfmi).
            retired=d.get("retired"),
            # Provenance for that decision. Absent = nobody recorded it (a card
            # written before this existed, or a write that carried no actor) —
            # never invented, because a manufactured attribution is exactly the
            # confident wrong answer this pair is here to prevent.
            retired_by=d.get("retired_by"),
            retired_at=d.get("retired_at"),
            # The stacked set, mirrored from the graph (GitHub #37). A card that
            # does not carry it reads () — "nobody said" — never (role,), so an
            # un-migrated card is distinguishable from a migrated one whose set
            # happens to equal its tree position.
            roles=tuple(d.get("roles", ()) or ()),
            domain=d.get("domain"),
            # No default: a card that does not name a host reads None — "nobody
            # said" — so an un-migrated card is distinguishable from one that
            # was scoped to this host on purpose (aegis-5du1bz).
            host=d.get("host"),
            account=d.get("account"),
            auto_failover=d.get("auto_failover"),
        )

    def set(self, agent: Agent) -> None:
        """Write an agent card. The write half of the registry.

        role set (the generative op in tier.py) is the only thing that should
        call this — it writes the card and emits the routing in one operation so
        the card and the hooks cannot disagree. Preserves fields the tier does
        not own (pane).
        """
        from .ephemeral import reserved_name_refusal
        from .harness_options import validate
        if why := reserved_name_refusal(self.root.parent, agent.name):
            raise ValueError(why)
        options = validate(agent.harness_options)
        self.root.mkdir(parents=True, exist_ok=True)
        p = self.root / f"{agent.name}.json"
        existing = json.loads(p.read_text()) if p.is_file() else {}
        if options is not None:
            existing["harness_options"] = options
            # A switch carries the full selection, including explicit defaults.
            existing["model"] = agent.model
            existing["chrome"] = agent.chrome
        existing["role"] = agent.role
        existing["reports_to"] = agent.reports_to
        if agent.pane is not None:
            existing["pane"] = agent.pane
        # model, like pane, is a field the tier (role set) does not own — write
        # it only when carried, so a role change preserves the persisted model
        # instead of wiping it (#9).
        if agent.model is not None:
            existing["model"] = agent.model
        # workspace + dangerous are launch config the tier does not own — preserve
        # them across a role change the same way (write only when carried).
        if agent.workspace is not None:
            existing["workspace"] = agent.workspace
        if agent.workspace_source is not None:
            existing["workspace_source"] = agent.workspace_source
        # harness, like model/workspace: launch config the tier does not own, so
        # write it only when carried. A `role set` must never silently move an
        # agent back onto the default harness.
        if agent.harness is not None:
            existing["harness"] = agent.harness
        if agent.account is not None:
            existing["account"] = agent.account
        if agent.auto_failover is not None:
            existing["auto_failover"] = agent.auto_failover
        if agent.dangerous:
            existing["dangerous"] = agent.dangerous
        # Same write-only-when-true shape as `dangerous` above: launch config the
        # tier does not own, so a `role set` preserves it rather than clearing it.
        if agent.chrome:
            existing["chrome"] = agent.chrome
        # retired is written only when EXPRESSED — but False still writes, so
        # un-retiring stays expressible and this is not a one-way door. That was
        # the original intent; the bug was that "not expressed" and "expressed
        # False" were the same value, so the unconditional write could not tell a
        # deliberate un-retirement from a caller that had never heard of
        # retirement (aegis-6hfmi: ian was silently un-retired by a projection).
        # Now `retired = False` un-retires and `retired = None` preserves.
        if agent.retired is not None:
            existing["retired"] = agent.retired
            # PROVENANCE MOVES WITH THE DECISION, AND ONLY WITH IT. Written
            # inside this branch — never beside it — so the two can never
            # describe different events. `retired` is the ONLY field here whose
            # neighbours are cleared rather than preserved when not carried,
            # and the inversion is deliberate: everywhere else "not carried"
            # means "some other owner set this, keep it", but attribution has
            # no owner other than the write it describes. A `retired_by` that
            # outlived its retirement would name the wrong actor with a
            # straight face, which is worse than naming nobody — and it is the
            # same shape as the bug that produced this field, one layer up.
            # Callers that know who they are say so; callers that do not leave
            # an honest blank.
            for k, v in (("retired_by", agent.retired_by),
                         ("retired_at", agent.retired_at)):
                if v is not None:
                    existing[k] = v
                else:
                    existing.pop(k, None)
        # The stacked role set + its per-member parameter (GitHub #37). Written
        # only when carried, like model/workspace/harness: a `role set` that
        # touches the tree position must not silently erase a set some other
        # source (the graph) declared — the tier does not own this field.
        if agent.roles:
            existing["roles"] = list(agent.roles)
        if agent.domain is not None:
            existing["domain"] = agent.domain
        # host, like roles/domain: written only when carried. A projection that
        # knows the host scopes the card; a `role set` that does not mention it
        # must not un-scope a card some other source scoped (aegis-5du1bz).
        if agent.host is not None:
            existing["host"] = agent.host
        # EVERY CARD LEAVES HERE STARTABLE. A card with no pane names no session,
        # and launch/attach/stop/tend all resolve an agent THROUGH its pane — so a
        # pane-less card is an agent that exists and cannot be run. The card
        # projection carries no pane (the graph does not describe sessions), which
        # meant a freshly projected crew needed hand-edited JSON before anything
        # could start it.
        #
        # setdefault, never assignment: this fills a GAP and can not overwrite a
        # pane a card already names. That asymmetry is the whole safety property —
        # a fleet whose live sessions are `shanty-*` must not have its cards
        # repointed at `st-*` by a projection, which would leave every card
        # addressing a session that does not exist while the real ones ran on.
        existing.setdefault("pane", tier_pane_for(agent.name))
        from .roster_events import mutation
        with mutation(self.root.parent):
            write_text_atomic(p, json.dumps(existing, indent=2, sort_keys=True))

    def restore_selection(self, agent: Agent) -> None:
        """Restore an exact account choice, including formerly absent fields.

        set() preserves omissions for identity projection. A refused account
        restart needs the opposite semantics, without overwriting unrelated card
        fields changed by another identity writer.
        """
        if not agent.name or Path(agent.name).name != agent.name or agent.name in {'.', '..'}:
            raise ValueError('unsafe agent name')
        path = self.root / (agent.name + '.json')
        existing = json.loads(path.read_text())
        for key in ('account', 'harness', 'model', 'auto_failover'):
            value = getattr(agent, key, None)
            if value is None:
                existing.pop(key, None)
            else:
                existing[key] = value
        from .roster_events import mutation
        with mutation(self.root.parent):
            write_text_atomic(path, json.dumps(existing, indent=2, sort_keys=True))

    def all(self) -> Answer[list[Agent]]:
        """Every agent. RAISES if there is no registry to read.

        This distinction is load-bearing and it was a real bug: glob() on a
        MISSING directory returns [] — no error — so `roles --check` against a
        nonexistent registry reported "0 agents, every one reports somewhere"
        and EXITED 0. That is exactly the defect cli.md says exit code 2 exists
        for: "a check that couldn't reach its target reported CLEAR."

        An empty registry (dir present, no cards) and an absent registry (no dir)
        are DIFFERENT ANSWERS. The first is "nobody exists". The second is "I
        could not look". Only the second is exit 2, and glob() collapses them.
        """
        if not self.root.is_dir():
            raise OSError(f"no registry to read: {self.root} does not exist")
        return Answer.complete_read(
            [self.get(p.stem) for p in sorted(self.root.glob("*.json"))],
            how=f"FilesRegistry: every *.json card under {self.root}",
        )


    def empty_note(self) -> str | None:
        """None: an empty answer from HERE really does mean "nobody exists".

        This registry has earned that, and the reason is the paragraph above: the
        directory is the entire search space, and `all()` already RAISES when the
        directory is absent. So reaching an empty list means the whole space was
        read and nothing was in it — a complete observation, not a place a
        misconfiguration can hide. A fresh install with no cards yet is a real,
        honest zero.

        Contrast QuipuRegistry.empty_note, which cannot say this.
        """
        return None

class FilesTracker:
    """A work item is a json file. That's the whole tracker."""

    _structured_defer = True
    _supports_closed_children = True

    def __init__(self, root: Path):
        # NO mkdir here. Constructing a tracker must not touch the disk.
        # `st anchor` wires one, and cli.md is explicit: "prime is a read. It
        # must never write." A mkdir in __init__ meant merely ASKING who you are
        # created a directory — a write nobody requested and nobody could see.
        # The mkdir belongs in update(), the only method that writes.
        self.root = Path(root)

    def _path(self, item_id: str) -> Path:
        return self.root / f"{item_id}.json"

    @contextmanager
    def _item_lock(self, item_id):
        self.root.mkdir(parents=True, exist_ok=True)
        import hashlib
        name = hashlib.sha256(item_id.encode()).hexdigest()
        with (self.root / ('.item-' + name + '.lock')).open('a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def get(self, item_id: str) -> WorkItem:
        p = self._path(item_id)
        if not p.is_file():
            raise LookupError(f"no such item: {item_id}")
        return self._read(p, item_id)

    def _read(self, p: Path, item_id: str) -> WorkItem:
        d = json.loads(p.read_text())
        from .beads import _priority          # ONE reading of "priority", shared
        return WorkItem(
            id=item_id,
            close_reason=d.get("close_reason"),
            title=d.get("title", ""),
            status=d.get("status", "open"),
            description=(None if "description" not in d else
                         "" if d["description"] is None else d["description"]),
            assignee=d.get("assignee"),
            priority=_priority(d),
            rank=d.get("rank"), due_at=d.get("due_at"), created_at=d.get("created_at"),
            issue_type=d.get("issue_type"), unblocks=d.get("unblocks"),
            default=d.get("default"), expires_at=d.get("expires_at"),
            open_blockers=tuple(d.get("open_blockers") or ()),
            unreadable_deps=d.get("unreadable_deps", 0),
            blocker_kind=blocker_kind(d.get("labels")),
            labels=tuple(d.get("labels") or ()),
            defer_until=(d.get("defer_until") or None),
            notes=(d.get("notes") or None),
            updated_at=d.get("updated_at"),
            # The unversioned files format is revision one. Every cooperating
            # writer now increments it under the same item lock.
            revision=d.get('revision', 1),
        )

    def update(self, item_id: str, **fields) -> None:
        with self._item_lock(item_id):
            self._update_locked(item_id, **fields)

    def _update_locked(self, item_id: str, **fields) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        p = self._path(item_id)
        d = json.loads(p.read_text()) if p.is_file() else {}
        revision = d.get('revision', 1) if p.is_file() else 0
        expected = fields.pop('if_revision', None)
        if expected is not None and expected != revision:
            from .br import UpdateConflict
            raise UpdateConflict(dict(code='CONFLICT', message='item revision changed',
                                      details=dict(expected=expected, actual=revision)))
        comment = fields.pop('transition_comment', None)
        selected = fields.pop("blocker_kind", None)
        reason = fields.pop("defer_reason", None)
        added, removed = (tuple(fields.pop(verb + "_labels", ())) for verb in ("add", "remove"))
        # Older updates stored CLI comma strings. Iterating one would erase every hold.
        if (selected is not None or added or removed) and isinstance(d.get("labels"), str):
            d["labels"] = [v.strip() for v in d["labels"].split(",") if v.strip()]
        if selected is not None:
            labels = [v for v in (d.get("labels") or [])
                      if v not in set(BLOCKER_KIND_LABELS.values())]
            labels.append(selected)
            d["labels"] = labels
        if reason is not None:
            notes = (d.get("notes") or "").rstrip()
            d["notes"] = (merge_deferral_notes(notes, reason)[0]
                          if MARKER_PREFIX.search(reason) else f"{notes}\n{reason}".strip())
        if added or removed:
            d["labels"] = [v for v in d.get("labels") or [] if v not in {*added, *removed}] + list(added)
        d.update({k: v for k, v in fields.items() if v is not None})
        if comment is not None:
            d.setdefault('comments', []).append(dict(text=comment))
        d['revision'] = revision + 1
        write_json_atomic(p, d)


    def create(self, title: str, **fields) -> WorkItem:
        """New item. Returns it, because the caller needs the id it did not have.

        The id is content-free and monotonic: creation must not need a server.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        n = 1 + max(
            (int(f.stem[3:]) for f in self.root.glob("st-*.json") if f.stem[3:].isdigit()),
            default=0,
        )
        item_id = f"st-{n}"
        d = {"title": title, "status": "open", "revision": 1}
        d.update({k: v for k, v in fields.items() if v is not None})
        # Producers pass labels as the comma string the sd/br CLIs take. Stored
        # raw, get() turned "dream,dream-cycle" into one label per character, so
        # a lead-stop dream cycle lost every label that identifies it as one.
        if isinstance(d.get("labels"), str):
            d["labels"] = [v.strip() for v in d["labels"].split(",") if v.strip()]
        write_json_atomic(self._path(item_id), d)
        return self.get(item_id)


# Plate precedence is now ONE definition in protocols, imported by every backend
# rather than restated per adapter (aegis-fxx3y). The comment this replaces said
# the copy was "identical to beads._PLATE_RANK" — which was true, and is exactly
# the arrangement that lets two backends drift apart without anything failing.
# _PLATE_RANK is re-exported here because this module's readers refer to it.


def review_results(tracker: FilesTracker, repo: str, pr: int):
    """Recorded review results of one pull request, oldest first (review_gate).

    A function for the reason that plate is one: Tracker stays three methods."""
    from . import review_gate
    from .answer import Answer
    out = []
    if tracker.root.is_dir():
        # The numeric id is the only creation order that this format keeps.
        for path in sorted(tracker.root.glob("st-*.json"), key=lambda p: (len(p.stem), p.stem)):
            row = json.loads(path.read_text())
            text = row.get("description")
            if (row.get("close_reason") != "Completed run evidence" or not isinstance(text, str)
                    or not text.startswith(review_gate.result_prefix(repo, pr))):
                continue
            parent = json.loads(tracker._path(row["parent"]).read_text())
            bodies = [str(c.get("body") or c.get("text") or "") for c in parent.get("comments") or ()]
            # This format stores no creation time. The file's own is that time
            # only until the first update; after it, the time is unknown.
            at = path.stat().st_mtime if row.get("revision") == 1 else None
            out.append(review_gate.result(repo, pr, path.stem, row.get("created_by"), text, bodies, at))
    return Answer.complete_read(out, how="run evidence in the files tracker")


def plate(tracker: FilesTracker, agent: str) -> WorkItem | None:
    """The ONE thing on an agent's plate, or None. A module function, not a method.

    WHY IT LIVES HERE AND NOT ON THE PROTOCOL: `st anchor` must
    answer "what's on my plate" and Tracker cannot — get() needs an id you do not
    have yet. I first solved that by adding a third method, mine(), to Tracker.
    That broke test_swap's two-function assertion AND the BeadsTracker isinstance
    check — ellie's test caught a shared-contract change I had no business making
    alone. It was right; this is the holding position until arnold rules.

    Reading `tracker.root` here is not a leak: this module OWNS the files layout.
    It is the files adapter answering a question about its own storage. It IS a
    debt — every new tracker now owes a plate reader the protocol does not
    describe, and beads.py has none, so prime against beads shows an empty plate
    rather than a wrong one.

    Returns AT MOST ONE item, by construction. cli.md: "One item, or none. A
    primer that prints a backlog is a dashboard." Ties broken by id so two runs
    agree — a primer that reorders itself is a primer nobody trusts.
    """
    root = Path(tracker.root)
    if not root.is_dir():
        return None
    mine = [
        item
        for p in sorted(root.glob("*.json"))
        if (item := tracker._read(p, p.stem)).assignee == agent
        and item.status != "closed"
        # A MESSAGE is not work (inbox.py). The plate holds at most one item, so
        # a message that reached it would EVICT the agent's actual work. Shared
        # predicate with beads.plate — one judgment, both backends.
        and not is_board_message(item.title)
        # BLOCKED and DEFERRED are not workable — same exclusion, same reason,
        # same composed predicate as beads.plate. Either on a plate cycles the
        # agent AND makes it read as busy to the coordinator. Deferred is a
        # DECISION not to work it now, which is at least as strong as blocked.
        and not is_ask(item)
        # An operations record is not backlog work, whether it is marked by
        # producer label or only by its type.
        and not is_ops_record(item)
        and not is_unworkable(getattr(item, "status", None))
    ]
    if not mine:
        return None
    # Shared precedence with beads.plate: in-hand outranks
    # not-started, then id. Was pure filename order, which would surface an
    # unstarted open item over one you're mid-flight on — the wrong plate.
    # ready_ids is None ON PURPOSE, and it is not a shortcut. This backend stores
    # flat JSON items with NO dependency graph, so blockedness is not merely
    # unqueried here, it is undefined. None is the honest value: plate_key then
    # orders by rank, priority and id without inventing a blocker it cannot see.
    # Passing an empty set would mark every item blocked; passing all ids would
    # claim everything is ready. Both would be fabrications, and both would make
    # this backend disagree with the others for a reason no reader could find.
    mine.sort(key=lambda it: plate_key(it.status, getattr(it, "priority", None),
                                       it.id, None, rank=it.rank,
                                       due_at=it.due_at, created_at=it.created_at,
                                       lane=getattr(it, "lane", None),
                                       directive=bool(set(operator_policy.current().directive_labels) & set(it.labels))))
    return mine[0]


def items(tracker: FilesTracker) -> list[WorkItem]:
    """EVERY item in this store. The per-backend LISTER, injected into
    TrackerInbox exactly the way plate() is injected into anchor — a query, and
    queries stay off the three-function Tracker protocol (aegis-gqr8).

    Returns [] for an absent store, which is correct HERE and would not be in
    all(): a tracker directory that does not exist yet is a store with no items,
    and update()/create() will make it on the first write. (Contrast
    FilesRegistry.all, which RAISES — you cannot have an agent whose identity you
    cannot read, but you can absolutely have an empty tracker.)
    """
    root = Path(tracker.root)
    if not root.is_dir():
        return []
    return [tracker._read(p, p.stem) for p in sorted(root.glob("*.json"))]


def handoff_statuses(tracker: FilesTracker, identifiers):
    from .item_status import ITEM_STATUSES

    statuses = dict.fromkeys(identifiers)
    for ident in statuses:
        if Path(ident).name != ident:
            continue
        try:
            status = json.loads(tracker._path(ident).read_text())['status']
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if status in ITEM_STATUSES:
            statuses[ident] = status == 'closed'
    return Answer.complete_read(statuses, how="local handoff status map")
