"""beads — the first-class tracker.

Two functions. If this needs more, the tracker is driving the harness.

Deliberately shells out to `bd` rather than opening its own Dolt connection.
That is not laziness, it is the finding: `gt sling --dry-run` makes 63 sequential
Dolt connections during resolution and takes 51s, while `bd show` makes 3 and
takes 0.20s. Connections predict latency. The cheapest correct thing
is to make ONE `bd` call per operation and let bd own its pool.

If a future version opens its own connection, the budget test is what will catch
it — count the connections, don't hold a stopwatch.
"""
from __future__ import annotations
import json
from dataclasses import replace
import re
import os
import subprocess
from pathlib import Path

from . import stores
from .ask_visibility import is_ask
from .inbox import is_board_message, is_ops_record, is_unworkable
from .protocols import (BLOCKER_KIND_LABELS, WorkItem, blocker_kind,
                        _PLATE_RANK, is_blocked, plate_key)


# The deployment key naming stores BEYOND the primary. One name, declared once,
# because three construction sites read it (cli._tracker, stop_event._plate_reader,
# untracked.plate_reader) and three copies of a parse is the duplicated constant
# this repo refuses everywhere else.
EXTRA_REPOS_KEY = "SHANTY_BEADS_REPOS_EXTRA"


def parse_extra_repos(value: "str | list | None") -> list[str]:
    """Parse the extra-store config into a list of paths.

    Accepts a JSON array or a separated string (os.pathsep, comma, or newline),
    because env.json carries JSON while an exported env var carries text and the
    same key has to survive both. Blank entries are dropped.

    NEVER raises on a malformed value — it returns []. That is deliberate and it
    is the conservative direction: a bad config here must degrade to TODAY'S
    single-store behaviour, not take down the plate reader for every agent on
    the fleet. A store you forgot to add is a bug someone notices; a stop-event
    drain that crashes fleet-wide because one path had a stray comma is an
    outage.
    """
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        text = str(value).strip()
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                parts = [str(v) for v in loaded] if isinstance(loaded, list) else []
            except json.JSONDecodeError:
                parts = []
        else:
            parts = re.split(r"[,\n" + re.escape(__import__("os").pathsep) + r"]", text)
    return [p.strip() for p in parts if p and p.strip()]


# bd's WARNINGS SHARE STDERR WITH ITS ERRORS, and a warning is not a cause
# (aegis-2bjel). Reporting `stderr[:120]` made whichever line came FIRST the
# stated reason, so an unrelated advisory — `warning: beads.role not configured
# (GH#2950)` — was surfaced as why a create failed. It reads as "your write was
# rejected because beads.role is unset", which is a config claim about the
# operator's clone; ellie surveyed the fleet on it, found 17 of 23 crew clones
# UNSET, and was one step from remediating all 17. `beads.role` is not a gate:
# with it unset, `bd create` warns, creates the issue, and exits 0. The whole
# implication was manufactured by the truncation.
#
# So: take bd's STRUCTURED error when it has one, then an `Error:`/`error:` line,
# and only then fall back to whole stderr — with warning lines dropped, because
# they are context and never the reason.
_BD_WARNING = re.compile(r"^\s*(warning|note|hint)\b", re.IGNORECASE)


class BeadsValidationError(RuntimeError):
    """bd REFUSED the write on its own validation — permanent, not transient.

    Distinguished so a caller can say REFUSED (act on it) rather than "could not
    tell" (retry later). Retrying an invalid title reproduces it exactly.
    """


def _bd_error_text(r, tool: str = "bd") -> str:
    """The reason bd failed, in bd's own words — never a warning that rode along."""
    for stream in (r.stdout or "", r.stderr or ""):
        for line in stream.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and d.get("error"):
                return str(d["error"]).strip()
    lines = [ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()]
    substantive = [ln for ln in lines if not _BD_WARNING.match(ln)]
    for ln in substantive:
        if ln.lower().startswith("error"):
            return ln
    if substantive:
        return " ".join(substantive)
    # Nothing but warnings, or nothing at all. Say THAT rather than quoting a
    # warning as the cause; "bd failed and said only <warning>" is honest and
    # does not send anyone to fix beads.role.
    if lines:
        return (f"{tool} exited {r.returncode} and emitted only advisories: "
                f"{lines[0][:120]}")
    return f"{tool} exited {r.returncode} with no output"


def _bd_failure(what: str, r, tool: str = "bd") -> RuntimeError:
    detail = _bd_error_text(r, tool=tool)
    if "validation failed" in detail.lower():
        return BeadsValidationError(f"{what} refused by {tool}: {detail}")
    return RuntimeError(f"{what} failed: {detail}")


def is_open_blocker(dep: dict) -> bool:
    """Share the spawn gate's edge direction and placeholder exclusions.

    A deleted blocker reads back as "tombstone". Counting it as open refused the
    start of an item the plate already showed as ready. Only these exact statuses
    release the item: an absent or unknown one proves nothing and still blocks.
    """
    return (dep.get("dependency_type") == "blocks"
            and dep.get("status") not in ("closed", "tombstone")
            and bool(dep.get("id"))
            and not _is_placeholder_dep(dep))


def _is_placeholder_dep(dep: dict) -> bool:
    """Is this dependency row a PLACEHOLDER rather than a bead we can read?

    br never omits a dependency row. When the target does not resolve it hands
    back a stand-in with an honest marker, measured against br 0.5.8-aegis.2:

        id=external:hq-v88  status=blocked     title='⏳ external:hq-v88'
        id=gt-9h8wbq8       status=tombstone   title='[missing issue: gt-9h8wbq8]'

    That is the difference from bd, and it is why the old arithmetic died: bd
    COUNTED rows it did not LIST, so `dependency_count - len(dependencies)` was
    the blind spot. br lists them, so that subtraction is 0 by construction and
    cannot be revived by emitting `dependency_count` — it would report ALL-CLEAR
    while detecting nothing, which is the exact failure the old comment here
    warned about (aegis-kt7jr).

    The status is deliberately not the sole test: a genuine bead may legitimately
    be `tombstone`. The title marker is what br writes only for a stand-in.
    """
    dep_id = str(dep.get("id") or "")
    if dep_id.startswith("external:"):
        return True
    return (dep.get("status") or "") == "tombstone" and str(
        dep.get("title") or ""
    ).startswith("[missing issue:")


class BeadsTracker:
    _structured_defer = True
    #: THE BINARY THIS TRACKER ACTUALLY RUNS, used in every error message below.
    #: BrTracker inherits nearly all of these methods and overrides only `_bd`,
    #: so a hardcoded "bd" in an error reported a RETIRED tool for a failure the
    #: LIVE one produced (aegis-7okaae). A codex worker's read-only-store failure
    #: surfaced as "bd create failed: bd exited 7", which read as a regression
    #: back onto the dead Dolt store and sent the reader hunting for that instead
    #: of the sandbox policy that actually caused it. The message must name the
    #: program that ran.
    _tool = "bd"
    # bd caps a title at 500 **UTF-8 BYTES**, though its error says "characters"
    # (aegis-2bjel, measured 2026-08-24 with an em dash in the title):
    #
    #     498 chars / 500 bytes -> CREATED
    #     499 chars / 501 bytes -> "title must be 500 characters or less (got 501)"
    #     500 chars / 502 bytes -> "... (got 502)"
    #
    # `got N` tracks BYTES exactly. bd is Go, where `len(s)` on a string is bytes.
    #
    # The 2026-07-20 measurement recorded here previously ("a 500-char title
    # creates, 501 fails") was run on ASCII, where the two units coincide, so it
    # could not see the difference — and this crew writes em dashes, arrows and
    # ✓ constantly, each costing 2-3 bytes while Python's `len` counts 1. Every
    # such character made the advertised budget too generous, the pre-flight
    # refusal silently miss, and bd's rejection escape as a "could not tell"
    # store error. Declared here because the limit is bd's; not every Tracker has
    # one (FilesTracker does not).
    _TITLE_MAX = 500
    # The unit the cap is measured in. TrackerInbox measures the same way rather
    # than assuming; a tracker that really did count characters would set this
    # to "chars" and the arithmetic would follow it.
    _TITLE_MAX_UNIT = "bytes"

    def __init__(self, repo: str | None = None, timeout: int = 30,
                 extra_repos: "list[str] | None" = None):
        # RESOLVED TO ABSOLUTE (GitHub #31). `repo` is handed to bd as `-C <dir>`,
        # so a RELATIVE value silently means "relative to whatever cwd invoked
        # st" — the same store read from the checkout and from an agent's
        # workspace are then two different stores, and the narrower read returns
        # a partial answer at exit 0. Resolve once, here, at the only place the
        # value enters the adapter.
        self.repo = str(Path(repo).expanduser().resolve()) if repo else None
        self.timeout = timeout
        # EXTRA STORES (aegis-qmfa1). An agent whose work lives in a repo's own
        # embedded store could never SELF-FEED: `hauls()` decides who is
        # self-feeding, and a self-feeding worker is EXCLUDED from the Rule Zero
        # feedable list — so an embedded-store agent got both halves wrong at
        # once. Its haul was invisible, so it never advanced; and it correctly
        # read as having no queue, so it landed back on the coordinator every
        # cycle. Measured: ellie required a hand `st go` for every single na item
        # while the rest of the fleet self-fed.
        #
        # Deliberately a LIST on the tracker and not a second tracker: `hauls()`
        # and `plate()` are already store-agnostic (they take rows), so the union
        # belongs at the one seam where rows are fetched. Everything above it is
        # unchanged.
        self.extra_repos = [
            str(Path(p).expanduser().resolve()) for p in (extra_repos or []) if p
        ]
        # Primary first: it is the tie-break for an id that somehow resolves in
        # two stores, and it keeps single-store behaviour bit-identical.
        self.repos = ([self.repo] if self.repo else []) + [
            p for p in self.extra_repos if p != self.repo
        ]

    def _bd_in(self, repo: "str | None", *args: str) -> subprocess.CompletedProcess:
        """One `bd` invocation against ONE store. The only place bd is spawned."""
        cmd = ["bd"]
        if repo:
            cmd += ["-C", repo]
        cmd += list(args)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)

    def _bd(self, *args: str) -> subprocess.CompletedProcess:
        """The PRIMARY store. Unchanged: writes and single-store reads land here."""
        return self._bd_in(self.repo, *args)

    def _bd_for(self, item_id: str, *args: str) -> subprocess.CompletedProcess:
        """Run against whichever configured store actually holds `item_id`.

        Primary first, then extras, returning the first success. On a total miss
        the PRIMARY's failure is returned — so the error a caller sees still
        names the store it would have expected, rather than an arbitrary extra.

        The primary hop goes through `_bd`, NOT `_bd_in`, and that is load-bearing
        rather than stylistic: `_bd` is the seam every existing test and the
        conftest sentinel patch. Reaching past it to `_bd_in` made a test that
        fakes a failing `bd show` silently execute the REAL bd instead — caught by
        test_a_broken_enumeration_never_replaces_the_real_error, which passes on a
        clean tree and failed here. Single-store behaviour must be bit-identical,
        including which method a fake has to intercept.
        """
        first = self._bd(*args)
        if first.returncode == 0 or not self.extra_repos:
            return first
        for repo in self.extra_repos:
            r = self._bd_in(repo, *args)
            if r.returncode == 0:
                return r
        return first

    def _get_failure(self, item_id, result) -> str:
        msg = f"{self._tool} show {item_id} failed: {result.stderr.strip()[:120]}"
        try:
            msg += f" — {stores.not_found_here(self.repo, item_id)}"
        except Exception:
            pass
        return msg

    def _read_tx(self, result) -> int | None:
        """Legacy transports do not supply a source-cut observation."""
        return None

    def get(self, item_id: str) -> WorkItem:
        r = self._bd_for(item_id, "show", item_id, "--json")
        return self._shown(item_id, r)[0]

    def _shown(self, item_id: str, r) -> "tuple[WorkItem, dict]":
        """(item, raw row) from one `show --json` result: one parser, so a
        caller that also needs the raw row cannot drift from get()."""
        if r.returncode != 0:
            # exit 2 territory: could not tell vs does not exist. Say which.
            #
            # ABSENCE WITH A NAMED BOUNDARY (aegis-81zyb). This used to report only
            # bd's stderr, so a miss read as "that id does not exist" when all it
            # ever meant was "not in the ONE store this tracker was pointed at" —
            # and there are 125 bd stores on this host. That gap is not academic:
            # an agent generalised a single-store miss into "it exists in no store"
            # and published it as confidence:extracted. So the store searched is
            # named, and the unsearched remainder is counted. The enumeration is
            # best-effort and never raises: a diagnostic that fails must not
            # replace the real error with its own.
            raise LookupError(self._get_failure(item_id, r))
        d = json.loads(r.stdout)
        if isinstance(d, list):
            d = d[0]
        return WorkItem(
            id=d.get("id", item_id),
            tx=self._read_tx(r),
            revision=(d.get("revision") if type(d.get("revision")) is int
                      and 1 <= d["revision"] <= 18446744073709551615 else None),
            close_reason=d.get("close_reason"),
            title=d.get("title", ""),
            status=d.get("status", "open"),
            description=(None if "description" not in d else
                         "" if d["description"] is None else d["description"]),
            assignee=d.get("assignee"),
            assignee_missing="assignee" not in d,
            # bd's own numbering, 0 = highest. _priority never invents one: a
            # bead with no priority arrives as None so a governed dispatch can
            # say "nobody stated how important this is" instead of guessing.
            priority=_priority(d),
            rank=d.get("rank"), due_at=d.get("due_at"), created_at=d.get("created_at"),
            lane=d.get("lane"),
            issue_type=d.get("issue_type"), unblocks=d.get("unblocks"),
            default=d.get("default"), expires_at=d.get("expires_at"),
            blocker_kind=blocker_kind(d.get("labels")),
            labels=tuple(d.get("labels") or ()),
            agent_context=d.get("agent_context"),
            # Same read, no extra round trip. Empty string is normalised to None
            # so "the tracker returned nothing" and "the tracker returned blank"
            # cannot render differently to a caller checking for absence.
            defer_until=(d.get("defer_until") or None),
            notes=(d.get("notes") or None),
            updated_at=d.get("updated_at"),
            # From the SAME `bd show --json` read — no extra round trip, so the
            # module's one-tracker-read budget is unchanged. Only `blocks`-type
            # deps count: a `relates-to` link is context, not a gate. Only
            # not-closed ones count: a closed blocker holds nothing.
            # A PLACEHOLDER row is excluded here on purpose, and this is the
            # line that keeps sattler's 2026-08-05 ruling true under br.
            #
            # br renders an unresolvable `blocks` target as status `tombstone`,
            # which is not "closed", so without this guard it would land in
            # open_blockers and `st go` would REFUSE the bead — the blocking that
            # was explicitly ruled against, because a cross-store reference is
            # not an unfinished one and refusing on it strands real work
            # permanently and silently. We cannot tell, from here, whether such a
            # target is unfinished or merely elsewhere; so we WARN via
            # unreadable_deps below and do not gate (aegis-kt7jr).
            open_blockers=tuple(
                dep["id"] for dep in (d.get("dependencies") or [])
                if is_open_blocker(dep)
            ),
            # HOW MANY DEPENDENCY ROWS ARE STAND-INS RATHER THAN READABLE BEADS.
            #
            # This was `dependency_count - len(dependencies)` and it was DEAD
            # under br: `br show --json` emits no `dependency_count`, so the
            # expression was `max(0, 0 - n)` = 0 on every bead forever —
            # including aegis-8y80, the specimen it was built for (aegis-kt7jr).
            #
            # ⚠ EMITTING `dependency_count` DOES NOT FIX IT, which is why the
            # obvious upstream change was not made. Measured against br
            # 0.5.8-aegis.2 on a store seeded with one resolvable, one external
            # and one missing target: the dependencies array came back with ALL
            # THREE, so count(3) - len(3) = 0 even on the exact dangling edge
            # this detector exists for. bd counted rows it did not list; br
            # lists them. The subtraction has nothing left to measure.
            #
            # So detect on what br actually hands us: rows rendered as
            # placeholders. Same meaning as before — SOME DEPENDENCY IS INVISIBLE
            # TO US, never THIS IS BLOCKED — and still a warning, never a gate.
            unreadable_deps=sum(
                1 for dep in (d.get("dependencies") or [])
                if _is_placeholder_dep(dep)
            ),
        ), d

    def create(self, title: str, **fields) -> WorkItem:
        """`bd create`. Returns the item, because the caller needs the new id.

        bd prints the id on stdout; we parse it rather than re-query, so create
        costs one bd invocation and not two. bd update is ~3.9s against bd show's
        0.18s — every avoided round trip is real money here.
        """
        args = ["create", title, "--json"]
        for k, v in fields.items():
            if v is None:
                continue
            flag = "due" if k == "due_at" else k.replace('_', '-')
            args.append(f"--{flag}={v}")
        r = self._bd(*args)
        if r.returncode != 0:
            raise _bd_failure(f"{self._tool} create", r, tool=self._tool)
        try:
            d = json.loads(r.stdout)
            if isinstance(d, list):
                d = d[0]
            item_id = d.get("id", "")
        except json.JSONDecodeError:
            # bd's human output: "✓ Created issue: st-x1y2 — title"
            m = re.search(r"\b([a-z][a-z0-9_]*-[a-z0-9]+)\b", r.stdout)
            item_id = m.group(1) if m else ""
        if not item_id:
            # Never invent an id. A create that cannot name what it made did not
            # create anything the caller can use.
            raise RuntimeError(f"{self._tool} create gave no id: {r.stdout.strip()[:120]}")
        return WorkItem(id=item_id, title=title, status="open", assignee=fields.get("assignee"),
                        due_at=fields.get("due_at"))

    def update(self, item_id: str, **fields) -> None:
        args = ["update", item_id]
        selected = fields.pop("blocker_kind", None)
        reason = fields.pop("defer_reason", None)
        for k, v in fields.items():
            if v is None:
                continue
            args.append(f"--{k.replace('_', '-')}={v}")
        if selected is not None:
            args.append(f"--add-label={selected}")
            args.extend(
                f"--remove-label={old}"
                for old in sorted(set(BLOCKER_KIND_LABELS.values()) - {selected}))
        if reason is not None:
            args.append(f"--append-notes={reason}")
        r = self._bd_for(item_id, *args)
        if r.returncode != 0:
            raise RuntimeError(f"{self._tool} update {item_id} failed: {r.stderr.strip()[:120]}")

def _priority(d: dict) -> int | None:
    """bd's `priority` field, or None if it did not say.

    NEVER a default. `int(d.get("priority", 2))` would be the obvious line and it
    is the bug: the usage governor refuses an item whose importance nobody
    stated, and a manufactured 2 would sail through a P2 floor on the strength of
    a value no human ever chose. A non-integer is also None — a value we cannot
    compare is a value we did not read.
    """
    v = d.get("priority")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v)


def name_the_blocker(tracker, item: "WorkItem") -> "WorkItem":
    """Re-read ONE item so a blocked plate can say what is blocking it.

    A plate that serves a blocked item must SAY SO and name the blocker — an
    instruction the reader cannot act on is worse than no instruction, and
    "blocked by X" is what turns it back into one. The blocker ids live on
    `open_blockers`, which the row listing does not carry; only `get()` does.

    Paid for exactly ONE item, and only when it is already known to be blocked —
    so the ordinary path (an unblocked plate) costs nothing at all, and the
    expensive case is the one that was about to waste an agent's whole turn.

    Any failure returns the item UNCHANGED rather than raising. The plate reader
    survives an unreadable store by design; degrading a nice-to-have annotation
    into an outage of the propulsion loop would invert that.
    """
    try:
        full = tracker.get(item.id)
    except Exception:
        return item
    if not getattr(full, "open_blockers", ()):
        return item
    return replace(item, open_blockers=tuple(full.open_blockers),
                   unreadable_deps=getattr(full, "unreadable_deps", 0))


def ready_ids_or_none(tracker) -> "set[str] | None":
    """Ids the tracker calls ready, or None if it could not say.

    Returns None on ANY failure rather than an empty set, and the distinction is
    the entire point. An empty set means "nothing is ready", which would mark
    every not-started item blocked and reorder the whole plate on the strength of
    a call that did not work. None means "could not look", and plate_key degrades
    to the previous ordering — the same could-not-look-is-not-empty rule this
    module's readers are built around.

    Measured before being put on this path: ~0.08s, the same order as the row
    listing plate() already pays. Cheap enough that no caller needs a flag to opt
    out, which is what keeps one item from being plate for one caller and not for
    another.
    """
    try:
        r = tracker._bd("ready", "--json", "--limit", "0")
        if r.returncode != 0:
            return None
        payload = json.loads(r.stdout) if r.stdout.strip() else []
        rows_ = payload.get("issues", []) if isinstance(payload, dict) else payload
        return {x.get("id", "") for x in rows_ if x.get("id")}
    except Exception:
        return None


def rows(tracker: "BeadsTracker") -> list[dict]:
    """Every row across EVERY store the tracker is configured for, unioned.

    A MODULE FUNCTION, not a tracker method, and that is not cosmetic. The
    Tracker interface is pinned at get/update/create by test_swap, whose own
    words are the argument: "a shared contract widened by its owner is a
    decision; widened at 2am to unblock yourself it is a bug." I am not that
    contract's owner, and a fourth method here to make one command work is the
    precise defect that guard already caught once (mine()). So this follows the
    same shape arnold ruled for plate(): a per-backend reader taking the tracker,
    injected where it is needed.

    RAISES if any single store cannot be read, and never returns the partial
    union. A reader that quietly drops one store returns a SHORTER answer at
    exit 0 — indistinguishable from "that agent has no work", which is the exact
    bug this exists to fix. Half a haul is not a haul; it is a wrong haul that
    looks right.
    """
    extra = getattr(tracker, "extra_repos", None)
    if not extra:
        # BIT-IDENTICAL to the single-store path that came before, deliberately:
        # one bd call through the same seam, so every existing caller and fake
        # behaves exactly as it did.
        r = tracker._bd("list", "--json", "--limit", "0")
        if r.returncode != 0:
            raise RuntimeError(f"bd list failed: {r.stderr.strip()[:120]}")
        return json.loads(r.stdout) if r.stdout.strip() else []
    out: list[dict] = []
    for repo in tracker.repos:
        r = tracker._bd_in(repo, "list", "--json", "--limit", "0")
        if r.returncode != 0:
            raise RuntimeError(
                f"bd list failed for store {repo or '(default)'}: "
                f"{r.stderr.strip()[:120]}")
        out.extend(json.loads(r.stdout) if r.stdout.strip() else [])
    return out


def plate_signals(row):
    """Keep stop advice on the same snapshot as plate selection."""
    labels = tuple(v.get("name") if isinstance(v, dict) else v
                   for v in row.get("labels") or ())
    return dict(labels=tuple(v for v in labels if isinstance(v, str)),
                issue_type=row.get("issue_type") or row.get("type"),
                defer_until=row.get("defer_until"), blocker_kind=row.get("blocker_kind"),
                open_blockers=tuple(row.get("open_blockers") or row.get("blocked_by") or ()),
                unreadable_deps=row.get("unreadable_deps", 0))


def plate(tracker: "BeadsTracker", agent: str) -> "WorkItem | None":
    """The ONE thing on an agent's plate, or None. A module function, not a method.

    Pays the debt files.plate() names: prime against the beads tracker used to
    show an empty plate because only the files backend had a reader. Now both do.

    THE RULING (arnold): "what's on my plate" is NOT a third Tracker
    method — the two-function Tracker (get/update) is load-bearing; ellie's test
    and the BeadsTracker swap both depend on it, and malcolm's mine() broke both.
    It is a per-backend PLATE READER, injected into prime. malcolm's files
    implementation was the right pattern; this is its beads sibling.

    Returns AT MOST ONE item, by construction — cli.md: "one item, or none; a
    primer that prints a backlog is a dashboard." A function that cannot return
    two things cannot grow into a query API, which is what keeps the tracker from
    driving the harness. Ties broken deterministically (hooked before in_progress,
    then by id) so two runs agree.
    """
    # UNIONED across every configured store (aegis-qmfa1). list_rows() raises
    # rather than returning a partial union, preserving this reader's rule that
    # could-not-look must never render as empty-plate.
    from .directive_rank import annotate
    rows_ = annotate(rows(tracker), None)
    ready_ids = ready_ids_or_none(tracker)
    mine = [
        x for x in rows_
        if x.get("assignee") in (agent, agent.split("/")[-1])
        and x.get("status") != "closed"
        # A MESSAGE is not work (inbox.py). On THIS backend the exclusion is not
        # structural — a tracker-backed inbox lives on the same store by design —
        # so the marker is the mechanism, and it is the same predicate files.plate
        # uses. Measured need: `st mail -d` items titled "mail: ..." are open and
        # assigned on the live aegis store today, i.e. sitting on real plates.
        and not is_board_message(x.get("title", ""))
        and not is_ask(x)
        # Same exclusion as files.plate: an operations record is not work.
        and not is_ops_record(x)
        # BLOCKED and DEFERRED are not workable, so serving either cycles the
        # agent: it burns a turn discovering that, stops, and the next stop hands
        # it back. Measured 2026-08-02: 16 blocked beads, all 16 assigned, all
        # served. Measured 2026-08-04: 41 deferred, 38 assigned, and `st anchor
        # ellie` served a deferred bead over eight workable ones. ONE composed
        # predicate, shared with files.plate, so a third such status cannot land
        # on one backend and not the other.
        and not is_unworkable(x)     # the ROW: deferral is a FIELD on br (aegis-vyc3aa)
    ]
    if not mine:
        return None
    # OPEN-ASSIGNED belongs on the plate (malcolm): returning None
    # while 3 beads are assigned to you reports "nothing" when it means "nothing
    # STARTED" — the same silent-degradation class this reader is built to refuse.
    # This used to filter to hooked/in_progress and DIVERGED from files.plate's
    # "not closed"; the two-implementation rule exists to catch exactly that. Now
    # both include not-closed, with one shared precedence: in-hand outranks
    # not-started, then lowest id (deterministic across runs and across backends).
    mine.sort(key=lambda x: plate_key(x.get("status"), _priority(x),
                                      x.get("id", ""), ready_ids, rank=x.get("rank"),
                                      due_at=x.get("due_at"), created_at=x.get("created_at"),
                                      lane=x.get("lane"), directive=bool(x.get("directive_links"))))
    top = mine[0]
    item = WorkItem(
        id=top.get("id", ""),
        title=top.get("title", ""),
        status=top.get("status", "open"),
        assignee=top.get("assignee"),
        priority=_priority(top),
        rank=top.get("rank"), due_at=top.get("due_at"), created_at=top.get("created_at"),
        updated_at=top.get("updated_at"),
        **plate_signals(top),
    )
    # Only when the served item is BLOCKED: name what is blocking it, so the
    # plate is an instruction the agent can act on rather than one they discover
    # is impossible a turn later.
    if is_blocked(top.get("status"), top.get("id", ""), ready_ids):
        item = name_the_blocker(tracker, item)
    return item


def items(tracker: "BeadsTracker") -> list[WorkItem]:
    """EVERY item on the store — the beads sibling of files.items, injected into
    TrackerInbox. ONE `bd` call (the connection budget is the test, not a
    stopwatch — see this module's docstring), and it RAISES rather than returning
    [] when bd could not answer: an inbox that reports "no messages" because it
    could not look is the could-not-tell-rendered-as-fine bug this repo names in
    every other reader.

    DELIBERATELY NOT UNIONED across extra stores, unlike plate() (aegis-qmfa1).
    The two answer different questions: a plate asks "what work is mine", which
    genuinely spans stores; an inbox asks "what was DELIVERED to me", and
    delivery has one destination by construction — `st inbox -d` writes to the
    configured repo and nowhere else. Unioning here would spend one bd call per
    extra store, against this module's stated connection budget, to look for
    messages that cannot be there. Revisit only if delivery itself gains a
    second destination."""
    r = tracker._bd("list", "--json", "--limit", "0")
    if r.returncode != 0:
        raise RuntimeError(f"bd list failed: {r.stderr.strip()[:120]}")
    rows = json.loads(r.stdout) if r.stdout.strip() else []
    return [WorkItem(id=x.get("id", ""), title=x.get("title", ""),
                     status=x.get("status", "open"), assignee=x.get("assignee"),
                     priority=_priority(x), rank=x.get("rank"),
                     due_at=x.get("due_at"), created_at=x.get("created_at"))
            for x in rows]


def append_comment(repo: "str | None", item_id: str, body: str, timeout: int = 30) -> None:
    """Append a comment to a bead. A MODULE FUNCTION, deliberately not a tracker method.

    I first added this as `BeadsTracker.comment()` and test_swap caught it. That
    guard pins the tracker interface at exactly {get, update, create} and its
    docstring names this precise mistake: "a shared contract widened by its owner
    is a decision; widened at 2am to unblock yourself it is a bug." Mine was the
    second kind — I needed one command to work.

    So the contract stays at three. This lives outside it, and the cost is honest
    rather than hidden: appending a checkpoint comment is a BEADS capability, not a
    tracker-agnostic one, and a caller on another backend must degrade instead of
    pretending. Whether a checkpoint-to-bead deserves to be a fourth tracker verb
    is a real question — and it belongs to whoever owns that contract, not to the
    change that happened to need it first.

    THE BODY GOES THROUGH A FILE. `bd comment -m` does not exist on the deployed bd
    (it errors), and a body passed as a shell-visible argument is a body that can be
    expanded — checkpoints are the worst case for that, since they quote the very
    commands the agent was mid-way through.
    """
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(body)
        path = fh.name
    try:
        cmd = ["bd"] + (["-C", repo] if repo else []) + ["comment", item_id, "--file", path]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"{self._tool} comment {item_id} failed: {r.stderr.strip()[:160]}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
