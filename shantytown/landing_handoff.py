"""One visible decision for each landing that the drain cannot finish by itself.

A `landing-refused` settlement is terminal: the drain never offers that head
again. It was written to the event ledger and to the drain's stderr, and nobody
reads either, so a green PR waited days for a person who was never told. This
module gives each such refusal one owned item on the work board. It decides
nothing: no landing, retry or review starts from here.

A head whose hold still stands in a job's record gets an item too, on either
forge, once its label and draft are off: it is offered again at every drain, but
only a decision moves it, and a `held` line on stderr is read by nobody either.
That is another notice than a refusal. One ledger row once stood for both, so a
head that was held first and then refused for good kept only the older item, which
said that the next drain would land it.

The caller holds pr_events.lock throughout.
"""
from __future__ import annotations

import hashlib
import json
import re

from . import pr_events as pe, publication_providers as providers
from .ask_visibility import is_ask
from .files import FilesTracker
from .sd import SdTracker

# Ledger rows, none of which settles an event: the item of the refusal or of the
# hold is on the board, or the PR merged and there is nothing left to decide.
HANDED_OFF = "landing-handoff"
HELD_HANDED_OFF = "landing-held-handoff"
MOOT = "landing-handoff-moot"
# "decision" in a label keeps the job pool off the item. It is deliberately not
# one of the operator's ask labels: the administrator owns this decision.
LABEL = "landing-decision"
MARKER = "landing-handoff-key: "
# Shortest head prefix that names a commit in a hand-written ask.
_PREFIX = 12


def identity(rec) -> tuple:
    return rec.get("forge") or "github", rec["repo"], rec["pr"], rec["head"]


def _notice(rec) -> str:
    """The ledger row of this kind of notice. Each kind is filed once per head."""
    return HELD_HANDED_OFF if rec["outcome"] == pe.MERGE_HELD else HANDED_OFF


def key(rec) -> str:
    held = ("held",) if _notice(rec) == HELD_HANDED_OFF else ()
    return hashlib.sha256(json.dumps(identity(rec) + held).encode()).hexdigest()


def _filed(root, rec, notice):
    """The item that this head got for this kind of notice, or None."""
    return next((r.get("detail") for r in reversed(pe._ledger(root))
                 if r.get("outcome") == notice and identity(r) == identity(rec)), None)


def handed_off(root, rec) -> bool:
    """Whether this head already has its item of this kind."""
    return _filed(root, rec, _notice(rec)) is not None


def pending(root, heads) -> list[dict]:
    """Terminal refusals with no recorded handoff, one per PR head.

    A confirmed HTTP 405 (`triage`) is left out: the drain gives it a triage job.
    A head the stream has moved past is left out: its successor is a new event."""
    rows = pe._ledger(root)
    done = {identity(r) for r in rows if r.get("outcome") in (HANDED_OFF, MOOT)}
    out = {}
    for rec in pe.settled(root).values():
        if (rec.get("outcome") == pe.LANDING_REFUSED and not rec.get("triage")
                and heads.get(pe.scope(rec)) == rec["head"] and identity(rec) not in done):
            # Two merge events can be refused at one head. That is one decision.
            out.setdefault(identity(rec), rec)
    return list(out.values())


def names(text, rec) -> bool:
    """Whether an ask written by hand is about this exact PR head."""
    forge, repo, pr, head = identity(rec)
    other = providers.provider_for(forge).not_foreign
    subject = re.search(r"(?<![\w.-])" + other + re.escape(repo) + r"(?:/pulls?/|\s*#)" + str(pr) + r"(?!\d)",
                        text, re.IGNORECASE)
    return bool(subject) and any(head.startswith(sha) for sha in re.findall(
        r"\b[0-9a-f]{%d,40}\b" % _PREFIX, text.lower()))


def _rows(tracker, rec):
    """The board rows that could already hold this decision, or raise."""
    if isinstance(tracker, FilesTracker):
        return [json.loads(p.read_text()) | {"id": p.stem} for p in sorted(tracker.root.glob("*.json"))]
    # Seeds leaves asks out of an untyped list, so an untyped read would miss
    # every ask filed by hand. Closed ones count: that head was decided.
    result = tracker._bd("list", "--type", "ask", "--all", "--deferred", "--desc-contains",
                         rec["head"][:_PREFIX], "--json", "--limit", "0")
    if result.returncode:
        raise RuntimeError("existing ask read UNKNOWN")
    page = json.loads(result.stdout)
    if isinstance(page, dict):
        if page.get("has_more") is not False:
            raise RuntimeError("existing ask read incomplete")
        page = page.get("issues")
    if not isinstance(page, list) or not all(isinstance(r, dict) and r.get("id") for r in page):
        raise RuntimeError("existing ask read unreadable")
    return page


def existing(tracker, rec, older=None) -> str | None:
    """`older` served as the other notice of this head, so it cannot be this one too."""
    mark = MARKER + key(rec)
    for row in _rows(tracker, rec):
        body = row.get("description") or ""
        if mark in body.splitlines():
            return row["id"]
        if row["id"] != older and MARKER not in body and names(f"{row.get('title') or ''}\n{body}", rec) and is_ask(row):
            return row["id"]
    return None


def content(rec, owner, url=None, older=None) -> tuple[str, str]:
    """(title, description), built from the ledger rows so that a replay after a
    lost reply asks for the same item. `older` is the item of the held notice."""
    forge, repo, pr, head = identity(rec)
    where = f"{repo}#{pr}"
    if rec["outcome"] == pe.MERGE_HELD:
        return f"Landing decision: {where} at {head[:12]}", "\n".join([
            f"The automatic landing of {forge} {where} is held and goes on only after a decision.",
            "",
            f"Reason: {rec['detail']}",
            f"Owner: {owner} (administrator)",
            f"PR: {url or where}",
            f"Head: {head}",
            f"Work item: {rec.get('item') or 'UNKNOWN'}",
            "",
            "OPTIONS:",
            "A. Do what the reason names. The next drain then asks every gate again, and lands this "
            "head only if all of them agree. If it is refused for good, a second item says so.",
            "B. Return it for changes. A new head needs its own review and its own release.",
            "C. Close the PR.",
            "REC: A. This item approves nothing, releases nothing and overrides no gate.",
            "",
            MARKER + key(rec),
        ])
    body = [
        f"The automatic landing of {forge} {where} ended with a refusal. It will not be retried at this head.",
        *([f"This replaces {older}, which says that a later drain can land this head. No drain will."]
          if older else []),
        "",
        f"Reason: {rec.get('detail') or 'UNKNOWN (the refusal recorded no detail)'}",
        f"Owner: {owner} (administrator)",
        f"PR: {url or where}",
        f"Head: {head}",
        f"Work item: {rec.get('item') or 'UNKNOWN'}",
        f"Evidence: PR-event ledger row {rec['event_id']}, outcome {rec['outcome']}, at {rec['at']}",
        "",
        "OPTIONS:",
        "A. Get an independent non-author review, confirm that this is still the head and that its "
        "checks are green, then land it deliberately.",
        "B. Return it for changes. A new head is a new landing attempt.",
        "C. Close the PR.",
        "REC: A. This item approves nothing and overrides no gate.",
        "",
        MARKER + key(rec),
    ]
    return f"Landing decision: {where} at {head[:12]}", "\n".join(body)


def hand_off(root, rec, *, tracker, owner, now, url=None) -> tuple[str, str]:
    """(item, "created" or "existing"). Raises when the board state is UNKNOWN;
    nothing is recorded then, and the next drain asks again."""
    if not isinstance(tracker, (SdTracker, FilesTracker)):
        raise RuntimeError("landing handoff unsupported by selected tracker")
    older = _filed(root, rec, HELD_HANDED_OFF) if _notice(rec) == HANDED_OFF else None
    item, how = existing(tracker, rec, older), "existing"
    if item is None:
        title, body = content(rec, owner, url, older)
        fields = dict(description=body, assignee=owner, labels=LABEL, priority=2)
        if isinstance(tracker, SdTracker):
            # Seeds derives the ID from these, so repeating a create whose reply
            # was lost returns the first item and not a second one.
            fields.update(workflow_run="urn:shantytown:landing-handoff:" + key(rec),
                          step="decide", visit=1)
        item, how = tracker.create(title, **fields).id, "created"
        seen = tracker.get(item)
        if seen.id != item or MARKER + key(rec) not in (seen.description or "").splitlines():
            raise RuntimeError(f"landing handoff {item} read-back UNKNOWN")
    pe.settle(root, rec, _notice(rec), now, item)
    return item, how
