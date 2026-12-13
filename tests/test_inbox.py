"""The inbox — a THIRD type on the substrate, kept OFF the plate (inbox.py).

Two implementations, one set of tests, same as test_events.py: FilesInbox (its own
directory under the .shanty root) and TrackerInbox (a ticket item on the selected
tracker). If one behaves differently, the concept leaked its backend.

The properties that matter, in order of what they cost when wrong:

  1. unread() MARKS NOTHING. `st inbox --count` polls it. A read that consumed
     what it reported would delete the message before the recipient ever saw it —
     the same class of bug as a stop-event counter that drained (events.py's RAIL),
     and we are not shipping it twice.
  2. A MESSAGE IS NOT WORK. The plate holds at most ONE item, so a message that
     reached it EVICTS the agent's real work. This was not hypothetical: `st mail
     -d` created plain tracker items assigned to the recipient, and they are on
     the live aegis store today.
  3. mark_read is the ACK, and it is idempotent-ish: acked messages do not come
     back, and a NEW message after an ack still arrives (the same block-once shape
     the events store needs, for the same reason).
"""
from __future__ import annotations
import json
from pathlib import Path

import pytest

from shantytown.files import FilesTracker, items as files_items, plate as files_plate
from shantytown.inbox import FilesInbox, Inbox, MessageTooLong, TrackerInbox, is_message
from shantytown.protocols import WorkItem


@pytest.fixture(params=["files", "tracker"])
def box(request, tmp_path):
    if request.param == "files":
        return FilesInbox(tmp_path / "inbox")
    trk = FilesTracker(tmp_path / "items")
    return TrackerInbox(trk, lambda: files_items(trk))


# --- the protocol -----------------------------------------------------------

def test_both_implementations_satisfy_the_protocol(box):
    assert isinstance(box, Inbox)


# --- delivery: it survives a recipient who is not there ---------------------

def test_a_message_survives_a_recipient_who_never_looked(box):
    box.deliver("maldoon", "HANDOFF: finish qdal.2")
    got = box.unread("maldoon")
    assert [m.body for m in got] == ["HANDOFF: finish qdal.2"]


def test_only_my_messages(box):
    box.deliver("maldoon", "yours")
    box.deliver("ellie", "hers")
    assert [m.body for m in box.unread("maldoon")] == ["yours"]
    assert [m.body for m in box.unread("ellie")] == ["hers"]


def test_an_empty_inbox_is_empty_not_an_error(box):
    assert box.unread("nobody-wrote-to-me") == []


# --- 1. counting must not consume -------------------------------------------

def test_unread_marks_nothing(box):
    """Read it three times, get the same answer three times, and it is STILL
    there for the ack. `st inbox --count` runs on a timer."""
    box.deliver("maldoon", "one")
    box.deliver("maldoon", "two")
    assert len(box.unread("maldoon")) == 2
    assert len(box.unread("maldoon")) == 2
    assert len(box.unread("maldoon")) == 2
    assert len(box.mark_read("maldoon")) == 2, "unread() consumed what it counted"


# --- 3. the ack -------------------------------------------------------------

def test_acked_messages_do_not_come_back(box):
    box.deliver("maldoon", "one")
    box.mark_read("maldoon")
    assert box.unread("maldoon") == []


def test_a_new_message_after_an_ack_still_arrives(box):
    """Otherwise the recipient goes deaf after their first message — the same
    failure block-once has to avoid one type over."""
    box.deliver("maldoon", "one")
    box.mark_read("maldoon")
    box.deliver("maldoon", "two")
    assert [m.body for m in box.unread("maldoon")] == ["two"]


def test_ack_can_name_the_ones_it_acks(box):
    box.deliver("maldoon", "one")
    box.deliver("maldoon", "two")
    first = box.unread("maldoon")[0]
    marked = box.mark_read("maldoon", ids=[first.id])
    assert [m.id for m in marked] == [first.id]
    assert [m.body for m in box.unread("maldoon")] == ["two"]


# --- 2. a message is not work ----------------------------------------------

def test_a_tracker_backed_message_never_reaches_the_plate(tmp_path: Path):
    """THE ONE THAT COST SOMETHING. TrackerInbox writes to the SAME store the
    plate reads, so the exclusion is a marker, and this is the test that the
    marker works. Without it, `st inbox ellie "nice work"` becomes ellie's plate
    and her actual P1 disappears behind it."""
    trk = FilesTracker(tmp_path / "items")
    box = TrackerInbox(trk, lambda: files_items(trk))
    trk.update("aegis-9h2", title="Restore the den service",
               status="in_progress", assignee="ellie")
    box.deliver("ellie", "nice work")

    on_plate = files_plate(trk, "ellie")
    assert on_plate is not None and on_plate.id == "aegis-9h2", (
        "a message evicted the agent's work from the plate")
    # ...and it is genuinely there, in the inbox, not simply dropped.
    assert [m.body for m in box.unread("ellie")] == ["nice work"]


def test_a_files_inbox_is_structurally_off_the_plate(tmp_path: Path):
    """The other implementation does not NEED a marker: it is a different
    directory, which no plate reader globs. Same guarantee, stronger mechanism —
    that asymmetry is why there are two implementations."""
    trk = FilesTracker(tmp_path / "items")
    FilesInbox(tmp_path / "inbox").deliver("ellie", "nice work")
    assert files_plate(trk, "ellie") is None
    assert not list((tmp_path / "items").glob("*.json")) if (tmp_path / "items").is_dir() else True


def test_the_legacy_mail_prefix_is_excluded_too(tmp_path: Path):
    """`st mail -d` items titled "mail: ..." are open and assigned on the live
    store RIGHT NOW, i.e. sitting on real plates. Excluding the old prefix is not
    tidiness — it un-breaks the plates that are already broken."""
    trk = FilesTracker(tmp_path / "items")
    trk.update("aegis-old", title="mail: HANDOFF from before the inbox",
               status="open", assignee="ellie")
    assert is_message("mail: anything")
    assert files_plate(trk, "ellie") is None


def test_work_that_merely_mentions_a_message_is_still_work():
    """The predicate is a PREFIX, not a substring. "fix the inbox: it drops
    messages" is work, and a plate that hid it would be worse than the bug."""
    assert not is_message("fix the inbox: it drops messages")
    assert not is_message("audit mail: routing")
    assert is_message("inbox: hello")
    assert is_message("  inbox: leading space still counts")


# --- the tracker mapping, stated ------------------------------------------

def test_the_tracker_mapping_is_an_ordinary_item_a_human_can_see(tmp_path: Path):
    """Not an opaque blob: a message on the tracker is a normal item, assigned to
    the recipient, labelled `inbox`, that anyone can list with the tracker's own
    tools. That is the whole point of mapping it onto the ticket system."""
    trk = FilesTracker(tmp_path / "items")
    msg = TrackerInbox(trk, lambda: files_items(trk)).deliver(
        "ellie", "read st-1", frm="sattler")
    raw = json.loads((tmp_path / "items" / f"{msg.id}.json").read_text())
    assert raw["title"] == "inbox: read st-1"
    assert raw["assignee"] == "ellie"
    assert raw["labels"] == ["inbox"]
    assert "sattler" in raw["description"]


def test_a_tracker_message_reports_an_unknown_sender_rather_than_guessing(tmp_path: Path):
    """A WorkItem carries id/title/status/assignee — there is nowhere honest to
    read `frm` back from, so unread() says None. None means "we do not know",
    which is a different claim from naming somebody."""
    trk = FilesTracker(tmp_path / "items")
    box = TrackerInbox(trk, lambda: files_items(trk))
    box.deliver("ellie", "hi", frm="sattler")
    assert box.unread("ellie")[0].frm is None


def test_the_files_inbox_does_keep_the_sender(tmp_path: Path):
    """...and the implementation that CAN carry it, does. The asymmetry is real
    and is reported, not smoothed over."""
    box = FilesInbox(tmp_path / "inbox")
    box.deliver("ellie", "hi", frm="sattler")
    assert box.unread("ellie")[0].frm == "sattler"


# --- the durable channel is thin, and refuses cleanly when a message won't fit
# (aegis-csuo). The cap is the TRACKER's (bd = 500), not the inbox's — so only a
# backend that declares one refuses; the files store carries any length.

class _CappedTracker:
    """A tracker with bd's 500-char title cap, and nothing else."""
    _TITLE_MAX = 500

    def __init__(self):
        self.created = []

    def create(self, title, **fields):
        self.created.append(title)
        return WorkItem(id="st-c1", title=title, status="open",
                        assignee=fields.get("assignee"))


def test_tracker_inbox_refuses_a_message_over_the_title_cap(tmp_path: Path):
    """A body that would push the `inbox: <body>` title past the tracker's cap is
    refused with MessageTooLong BEFORE any write — never a leaked bd error, never a
    silent truncation. The message names the remedy (a bead + a pointer)."""
    tracker = _CappedTracker()
    box = TrackerInbox(tracker, lambda: [])
    with pytest.raises(MessageTooLong) as ei:
        box.deliver("ellie", "x" * 494)          # "inbox: " + 494 = 501 > 500
    assert "item" in str(ei.value)
    assert tracker.created == [], "a refused message must not be written"


def test_tracker_inbox_delivers_at_the_cap_boundary(tmp_path: Path):
    tracker = _CappedTracker()
    box = TrackerInbox(tracker, lambda: [])
    box.deliver("ellie", "x" * 493)              # title == 500, exactly fits
    assert len(tracker.created) == 1


def test_a_backend_with_no_title_cap_carries_a_long_message(tmp_path: Path):
    """The cap is the tracker's, not the inbox's: FilesInbox (no title, no cap) and
    a TrackerInbox over an uncapped tracker both carry a 2000-char body. The refusal
    is not a blanket inbox limit — it is honouring the concrete store's real one."""
    long = "y" * 2000
    fbox = FilesInbox(tmp_path / "inbox")
    fbox.deliver("ellie", long)
    assert fbox.unread("ellie")[0].body == long

    trk = FilesTracker(tmp_path / "items")        # FilesTracker declares no TITLE_MAX
    tbox = TrackerInbox(trk, lambda: files_items(trk))
    tbox.deliver("maldoon", long)                 # must not raise
    assert tbox.unread("maldoon")[0].body == long


# --- ATTRIBUTION: an unsigned pane message reads as the OPERATOR -------------
# The operator, 2026-08-02: "crew comms could be more clear afa who is saying what,
# some of those msgs could seem as they're from me."
#
# send-keys types at the SAME prompt the human uses. The operator's word carries
# authority no agent has (approvals, one-way doors, permission to push a public
# repo), so an unsigned coordinator message can be read as an operator approval
# and the recipient cannot tell. These two tests are a DIFFERENTIAL: the second
# is what makes the first mean anything, because a test that only ever asserts
# the prefix cannot distinguish "attributed correctly" from "prefixes always".

def _dry_send(argv, env, root):
    """Run the CLI in a subprocess against a store THIS TEST BUILT.

    `--root` is not optional here, and the reason is a two-day CI outage. These
    two tests originally ran the CLI with no root at all, so it fell back to
    store DISCOVERY, and the leg that answered was **$SHANTY_ROOT**: every crew
    agent in this deployment runs with it exported at the live store, and
    `_dry_send` copied os.environ into the subprocess while stripping only
    SHANTY_AGENT. So the CLI found a real store with a real `dearing` card and
    succeeded. In CI there is no SHANTY_ROOT and no store: it refuses with "no
    such agent: dearing" on STDERR, `_dry_send` returns only stdout, and both
    assertions compare against an empty string.

    (The first diagnosis of this blamed the POINTER file at
    ~/.config/shantytown/root. That was WRONG — conftest's `_no_real_pointer`
    had already isolated the pointer, which should have been the tell. The repro
    cleared HOME *and* SHANTY_ROOT in one command and credited HOME. Varying one
    at a time: ambient passes, SHANTY_ROOT-cleared FAILS, HOME-cleared passes.
    conftest's `_no_ambient_store_root` now closes that leg for every test.)

    They therefore passed for everyone, forever, and failed on every CI run from
    the day CI was created (2026-08-02) until 2026-08-05 — ~20 consecutive red
    runs on main. Same shape as the bobbin-on-PATH test that made the suite
    unexecutable anywhere bobbin was absent: a test coupled to the author's
    environment does not test the software, it tests the author's laptop.

    Also strips SHANTY_ROOT rather than only SHANTY_AGENT, so an exported root in
    the developer's shell cannot silently re-introduce the same coupling.
    """
    import subprocess, sys, os
    e = dict(os.environ)
    for k in ("SHANTY_AGENT", "SHANTY_ROOT", "TMUX_PANE"):
        e.pop(k, None)
    e.update(env)
    return subprocess.run(
        [sys.executable, "-m", "shantytown.cli", "--root", str(root), *argv],
        capture_output=True, text=True, env=e).stdout


def _store_with_dearing(tmp_path):
    """The minimum store the dry-run path needs: a card with a pane. `--dry-run`
    returns before any tmux call, so no pane has to exist."""
    crew = tmp_path / "crew"
    crew.mkdir(parents=True, exist_ok=True)
    (crew / "dearing.json").write_text(json.dumps(
        {"role": "lead", "reports_to": "sattler", "pane": "shanty-dearing"}))
    return tmp_path


def test_a_pane_message_names_its_sender(tmp_path):
    out = _dry_send(["inbox", "dearing", "hello", "--dry-run"],
                    {"SHANTY_AGENT": "sattler"}, _store_with_dearing(tmp_path))
    assert "[from sattler] hello" in out, out


def test_a_stale_remote_control_pane_refuses_a_false_signature(tmp_path):
    """4vnzp: a pre-fix shared daemon carried Franklin's whole environment.

    TMUX_PANE was stale too, so it cannot corroborate SHANTY_AGENT.  A present
    but unresolvable pane marker must fail closed before even a dry-run claims
    Franklin spoke; falling back to the environment recreates the live defect.
    """
    import subprocess, sys, os
    root = _store_with_dearing(tmp_path)
    env = dict(os.environ)
    env.update({"SHANTY_AGENT": "franklin", "SHANTY_ROOT": str(root),
                "TMUX_PANE": "%stale-remote-control"})
    got = subprocess.run(
        [sys.executable, "-m", "shantytown.cli", "--root", str(root),
         "inbox", "dearing", "hello", "--dry-run"],
        capture_output=True, text=True, env=env)
    assert got.returncode == 1
    assert "nothing was sent" in got.stderr
    assert "[from franklin]" not in got.stdout + got.stderr


def test_an_unattributable_send_stays_BARE_rather_than_inventing_a_name(tmp_path):
    """The control. Claiming a sender we cannot establish is worse than none —
    a wrong name is authority laundering, which is the exact harm the prefix
    exists to prevent."""
    out = _dry_send(["inbox", "dearing", "hello", "--dry-run"], {},
                    _store_with_dearing(tmp_path))
    assert "hello" in out, out
    assert "[from" not in out, out


def test_one_slow_close_does_not_abandon_the_batch_ack(tmp_path: Path):
    """aegis-6sws17. A 178-pointer `st inbox --read` died on ONE `br close` that
    hit the 30s subprocess timeout: 60 closed, the rest never attempted, and the
    60 that DID close were never returned, so their bodies were never shown.
    The ack must keep going, return what it marked, and name what it could not
    confirm."""
    import subprocess
    from shantytown.inbox import MarkReadIncomplete

    trk = FilesTracker(tmp_path / "items")
    box = TrackerInbox(trk, lambda: files_items(trk))
    msgs = [box.deliver("dearing", f"note {i}") for i in range(3)]
    slow = msgs[1].id
    real_update = trk.update

    def flaky(item_id, **fields):
        if item_id == slow and fields.get("status") == "closed":
            raise subprocess.TimeoutExpired(["br", "close", item_id], 30)
        return real_update(item_id, **fields)

    trk.update = flaky
    with pytest.raises(MarkReadIncomplete) as ei:
        box.mark_read("dearing")
    assert sorted(m.body for m in ei.value.marked) == ["note 0", "note 2"], (
        "the closes on either side of the slow one must both land and be returned")
    assert [m.id for m, _ in ei.value.failed] == [slow]
    # The whole message rides along, so its body can still be shown.
    assert ei.value.failed[0][0].body == "note 1"
    assert "TimeoutExpired" in ei.value.failed[0][1]
    # The unconfirmed one is still unread here, so a re-run acks exactly it.
    trk.update = real_update
    assert [m.id for m in box.unread("dearing")] == [slow]
    assert [m.id for m in box.mark_read("dearing")] == [slow]


def test_known_receipt_ack_survives_incomplete_listing_without_resending(tmp_path):
    from shantytown.answer import Answer
    trk = FilesTracker(tmp_path / 'items')
    box = TrackerInbox(trk, lambda: [],
                       items_for=lambda *_: Answer.capped([], how='recipient listing',
                                                          caveat='timeout'))
    first = box.deliver('sattler', 'one durable delivery')
    with pytest.raises(Exception, match='incomplete'):
        box.unread('sattler')
    assert [m.id for m in box.mark_read('sattler', ids=[first.id, first.id])] == [first.id]
    assert box.mark_read('sattler', ids=[first.id]) == []
    assert len(files_items(trk)) == 1
    assert trk.get(first.id).status == 'closed'


@pytest.mark.parametrize('invalid', ['foreign', 'work', 'mismatch', 'unavailable'])
def test_known_receipt_ack_validates_entire_selection_before_closing(tmp_path, invalid):
    trk = FilesTracker(tmp_path / 'items')
    box = TrackerInbox(trk, lambda: [])
    first = box.deliver('sattler', 'valid')
    other = (trk.create('ordinary work', assignee='sattler') if invalid == 'work'
             else box.deliver('wu' if invalid == 'foreign' else 'sattler', 'other'))
    real_get = trk.get
    def get(item_id):
        if item_id == other.id and invalid == 'unavailable':
            raise LookupError('exact read unavailable')
        row = real_get(item_id)
        if item_id == other.id and invalid == 'mismatch':
            from dataclasses import replace
            return replace(row, id='different-id')
        return row
    trk.get = get
    with pytest.raises((RuntimeError, LookupError)):
        box.mark_read('sattler', ids=[first.id, other.id])
    assert real_get(first.id).status == 'open'
    assert real_get(other.id).status == 'open'


def test_empty_known_receipt_selection_never_lists_or_closes(tmp_path):
    trk = FilesTracker(tmp_path / 'items')
    def forbidden():
        raise AssertionError('must not enumerate')
    box = TrackerInbox(trk, forbidden)
    assert box.mark_read('sattler', ids=[]) == []


# --- `st inbox <agent> -` reads the body from stdin (2026-12-02) ----------------

import io

from shantytown.cli import _inbox_stdin_body


class _Pipe(io.StringIO):
    def isatty(self):
        return False


class _Tty(io.StringIO):
    def isatty(self):
        return True


def test_lone_dash_reads_the_body_from_stdin():
    """`cat <<EOF | st inbox -d sattler -` used to deliver the literal '-'."""
    msg, err = _inbox_stdin_body(["-"], _Pipe("harding status: 6av DONE\nline two\n"))
    assert err is None
    assert msg == ["harding status: 6av DONE\nline two"]


def test_lone_dash_with_empty_stdin_refuses_instead_of_sending_a_dash():
    msg, err = _inbox_stdin_body(["-"], _Pipe("   \n"))
    assert msg is None and "empty" in err


def test_lone_dash_on_a_terminal_refuses():
    msg, err = _inbox_stdin_body(["-"], _Tty(""))
    assert msg is None and "terminal" in err


def test_ordinary_messages_pass_through_untouched():
    for m in (["hello", "world"], ["-", "x"], ["a-b"], [], None):
        assert _inbox_stdin_body(m, _Pipe("ignored")) == (m, None)
