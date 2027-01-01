"""An independent approval of the merged head on the pull request settles a lost review."""
import json
import re
import time

import pytest

from shantytown import config, ephemeral as eph, gate_verdict, lost_review_evidence as ev
from shantytown import lost_starts as ls, stranded_starts

NOW = 1_790_000_000.0
HOUR = 3600
HEAD, OTHER = "a" * 40, "b" * 40
T1, T2, T3 = (f"2026-01-0{day}T10:00:00Z" for day in (1, 2, 3))


@pytest.fixture
def root(tmp_path):
    root = tmp_path / ".shanty"
    eph.queue_dir(root).mkdir(parents=True)
    (root / "shantytown.toml").write_text('[operator]\nname = "operator"\n')
    return root


class Forge:
    """The recorded answers of one forge. An unknown path fails, as on the real one."""

    def __init__(self):
        self.answers, self.calls, self.down = {}, [], False

    def repo(self, name, number, *also):
        for asked in (name, *also):
            self.answers[f"repos/{asked}"] = {"id": number, "full_name": name}
        return self

    def pull(self, name="o/n", number=7, *, head=HEAD, merged=True, author="writer",
             reviews=(), comments=(), **extra):
        self.answers[f"repos/{name}/pulls/{number}"] = {
            "number": number, "merged": merged, "state": "closed" if merged else "open",
            "node_id": "PR_x", "user": {"login": author}, "head": {"sha": head},
            "base": {"repo": dict(self.answers[f"repos/{name}"])}, **extra}
        self.answers[f"repos/{name}/pulls/{number}/reviews"] = list(reviews)
        self.answers[f"repos/{name}/issues/{number}/comments"] = list(comments)
        return self

    def __call__(self, path):
        self.calls.append(path)
        path, _, query = path.partition("?")
        if self.down or path not in self.answers:
            raise RuntimeError("gh api failed")
        answer = self.answers[path]
        if isinstance(answer, list):
            size, page = (int(n) for n in re.findall(r"=(\d+)", query))
            return answer[(page - 1) * size:page * size]
        return answer


@pytest.fixture
def forge(monkeypatch):
    forge = Forge().repo("o/n", 11)
    monkeypatch.setattr(ev, "_api_for", lambda _root, _forge: forge)
    return forge


_ids = iter(range(1, 100_000))


def review(state="APPROVED", login="reader", head=HEAD, at=T1, inside="MEMBER", **extra):
    return {"id": next(_ids), "state": state, "user": {"login": login}, "commit_id": head,
            "submitted_at": at, "author_association": inside, **extra}


def comment(body=f"APPROVE at head {HEAD}", login="reader", at=T1, edited=None, inside="MEMBER"):
    return {"id": next(_ids), "body": body, "user": {"login": login}, "created_at": at,
            "updated_at": edited or at, "author_association": inside}


def lose(root, n=1, item="it-1", repo="o/n", pr=7, **extra):
    """A queued review whose pull request merged: the closed item dropped it."""
    ticket = {"id": f"q-{n:012x}", "job": "review", "item": item, "repo": repo, "pr": pr,
              "head": HEAD, "priority": 1, "requester": "lead1", "state": "dropped",
              "dropped_at": NOW - 2 * HOUR, "reason": f"item {item} is closed", **extra}
    place = eph.queue_dir(root) / "dropped"
    place.mkdir(exist_ok=True)
    (place / f"{ticket['id']}.json").write_text(json.dumps(ticket))


def tend(root, now=NOW):
    return {r["item"]: r["approval"] for r in ls.refresh(root, now=now, reads=20)["lost"]}


def saved(root, now=NOW):
    return {r["item"]: r["approval"] for r in ls.evaluate(root, now=now)["lost"]}


# --- what counts ------------------------------------------------------------------------

@pytest.mark.parametrize("record", [
    {"reviews": [review()]}, {"comments": [comment()]},
    {"comments": [comment(f"APPROVE at head {HEAD}\r\n\r\nRead it all.")]},
    {"reviews": [review("CHANGES_REQUESTED", at=T1), review(at=T2)]},
    {"reviews": [review(at=T1), review("COMMENTED", at=T2)]},
    {"reviews": [review(), review("CHANGES_REQUESTED", login="another", at=T2)]}])
def test_an_independent_approval_of_the_merged_head_settles_it(root, forge, record):
    lose(root)
    assert saved(root) == {"it-1": None}                # nothing was read yet
    assert "[approvals on the pull request UNKNOWN]" in ls.render(ls.evaluate(root, now=NOW))[0]
    forge.pull(**record)
    assert tend(root) == {}
    calls = len(forge.calls)
    assert saved(root) == {}                            # hooks and lists use what was saved
    assert 'reason="merged-without-review"} 1' not in ls.metrics(root, now=NOW)
    assert len(forge.calls) == calls


@pytest.mark.parametrize("record", [
    {},
    {"reviews": [review(head=OTHER)]},                                   # an older head
    {"comments": [comment(f"APPROVE at head {OTHER}")]},
    {"reviews": [review("DISMISSED")]},
    {"reviews": [review(at=T1), review("DISMISSED", at=T2)]},
    {"reviews": [review(at=T1), review("CHANGES_REQUESTED", at=T2)]},
    {"reviews": [review(at=T1)], "comments": [comment(f"REQUEST CHANGES at head {HEAD}", at=T2)]},
    {"reviews": [review("CHANGES_REQUESTED", at=T3)], "comments": [comment(at=T2)]},
    {"reviews": [review("COMMENTED")]},
    {"reviews": [review(inside="NONE")]}, {"comments": [comment(inside="CONTRIBUTOR")]},
    {"comments": [comment(edited=T2)]},                 # what it said at first is not known
    {"comments": [comment(f"> APPROVE at head {HEAD}")]},
    {"comments": [comment(f"APPROVE at head {HEAD[:12]}")]},
    {"comments": [comment(f"Not yet.\nAPPROVE at head {HEAD}")]},
    {"merged": False, "reviews": [review()]}])
def test_any_other_word_on_the_pull_request_settles_nothing(root, forge, record):
    lose(root)
    forge.pull(**record)
    assert tend(root) == {"it-1": "none"}
    assert "UNKNOWN" not in ls.render(ls.evaluate(root, now=NOW))[0]


def test_the_merged_head_is_the_one_the_forge_names_not_the_ticket(root, forge):
    """The author pushed once more while the review waited, and only the old head was read."""
    lose(root)
    forge.pull(head=OTHER, reviews=[review(head=HEAD)])
    assert tend(root) == {"it-1": "none"}
    forge.pull(head=OTHER, reviews=[review(head=HEAD), review(head=OTHER, at=T2)])
    assert tend(root, NOW + ev.RECHECK_S) == {}


def test_an_approval_on_another_pull_request_settles_nothing(root, forge):
    lose(root)
    forge.pull().pull(number=8, reviews=[review()])
    forge.repo("x/n", 12).pull("x/n", reviews=[review()])
    assert tend(root) == {"it-1": "none"}


def test_an_approval_on_a_later_page_is_found(root, forge):
    lose(root)
    forge.pull(reviews=[*(review("COMMENTED") for _ in range(100)), review(at=T2)])
    assert tend(root) == {}


# --- one login for author and reviewer -----------------------------------------------------

@pytest.mark.parametrize("record", [{"reviews": [review(login="Writer")]},
                                    {"comments": [comment(login="writer")]}])
@pytest.mark.parametrize("signed, state", [
    (lambda *_a: True, {}),
    (lambda *_a: False, {"it-1": "unproved"}),
    (None, {"it-1": "unproved"})])
def test_the_authors_own_login_needs_a_signed_verdict_of_another_agent(
        root, forge, monkeypatch, record, signed, state):
    if signed:                  # without one, the suite's reader fails as an unread store does
        monkeypatch.setattr(ev, "_signed_for", lambda _root: signed)
    lose(root)
    forge.pull(**record)
    assert tend(root) == state
    if state:
        assert "its author's own login, reviewer UNKNOWN]" in ls.render(ls.evaluate(root, now=NOW))[0]


@pytest.mark.parametrize("graph, approved, proved", [
    ("urn:g", True, True), ("urn:g", False, False), ("", True, False)])
def test_the_signed_verdict_is_the_one_the_merge_gate_trusts(
        root, monkeypatch, graph, approved, proved):
    monkeypatch.undo()                                   # the real reader, not the suite's stop
    cfg = config.load_or_default(root)[0]
    object.__setattr__(cfg.ephemeral, "verdict_graph", graph)
    monkeypatch.setattr(config, "load_or_default", lambda _root: (cfg, None))
    asked = []
    monkeypatch.setattr(gate_verdict, "trusted_signers", lambda: {"s": "k"})
    monkeypatch.setattr(gate_verdict, "approval",
                        lambda _quipu, **kw: asked.append(kw) or {"approved": approved})
    signed = ev._signed_for(root)
    assert signed("github", "o/n", 7, {"node_id": "PR_x"}, HEAD) is proved
    assert asked == ([dict(repo="o/n", pr=7, node_id="PR_x", head=HEAD, graph="urn:g",
                           signers={"s": "k"})] if graph else [])


# --- the approvals people wrote ---------------------------------------------------------------

# First lines of approvals on three merged pull requests, each at its merged head. Only the
# names of the reviewers and of the items are replaced.
WRITTEN = [
    ("0044f834f55937781095683b6f32ba120488b731",
     "APPROVE at head 0044f834f55937781095683b6f32ba120488b731 (reader, live non-author review "
     "for item-1; native pr-risk review e9873dc5 accepted on record cfdb2d75)"),
    ("7b03e4f05587122e277b2671efdc7c58002a9057",
     "APPROVE at 7b03e4f05587122e277b2671efdc7c58002a9057 (independent non-author review)."),
    ("8d3c8d1876973a7795b1a2b1baa5b4f606e1c240",
     "APPROVE at head 8d3c8d1876973a7795b1a2b1baa5b4f606e1c240 (reader, item-1.20; carries my "
     "APPROVE at a658af9a5092bb7ecc295e6603696c5e1d03de88).")]


@pytest.mark.parametrize("head, first", WRITTEN)
@pytest.mark.parametrize("login, signed, state, asked", [
    ("reader", False, {}, 0), ("writer", True, {}, 1), ("writer", False, {"it-1": "unproved"}, 1)])
def test_an_approval_with_a_note_behind_the_head_counts_like_a_bare_one(
        root, forge, monkeypatch, head, first, login, signed, state, asked):
    heads = []
    monkeypatch.setattr(ev, "_signed_for", lambda _root: lambda *a: heads.append(a[-1]) or signed)
    lose(root)
    forge.pull(head=head, comments=[comment(f"{first}\r\n\r\nRead it all.", login=login)])
    assert tend(root) == state
    assert heads == [head] * asked


@pytest.mark.parametrize("record", [
    # The head that was read comes first. One quoted in the note is another, older approval.
    {"comments": [comment(f"APPROVE at head {OTHER} (reader; carries my APPROVE at {HEAD}).")]},
    {"comments": [comment(f"APPROVE at {OTHER} (not {HEAD})")]},
    {"comments": [comment(f"APPROVE at head {HEAD} (reader)", edited=T2)]},
    {"comments": [comment(f"APPROVE at head {HEAD} (reader)", inside="NONE")]},
    {"comments": [comment(f"> APPROVE at head {HEAD} (reader)")]},
    {"comments": [comment(f"APPROVE at head {HEAD}{HEAD} (reader)")]},
    {"comments": [comment(f"APPROVE at head {HEAD[:12]} (reader)")]},
    {"comments": [comment(f"APPROVE at head {HEAD} (reader) once the tests pass (all)")]},
    {"comments": [comment(f"APPROVE at head {HEAD} (reader")]},
    {"comments": [comment(f"APPROVE at head {HEAD}?")]},
    {"comments": [comment(f"APPROVE at head {HEAD} is wrong")]}])
def test_a_note_does_not_make_an_approval_of_another_text(root, forge, record):
    lose(root)
    forge.pull(**record)
    assert tend(root) == {"it-1": "none"}


@pytest.mark.parametrize("first", [
    f"REQUEST CHANGES at head {HEAD} (reader)", f"REQUEST CHANGES at {HEAD}.",
    f"REQUEST CHANGES at head {HEAD}: see below", f"REQUEST CHANGES at head {HEAD[:12]}",
    "REQUEST CHANGES", "REQUEST CHANGES (reader), I missed a case"])
def test_a_later_change_request_takes_an_approval_back_however_it_goes_on(root, forge, first):
    """Reading too little here would hide a change that its reviewer refused in the end."""
    lose(root)
    forge.pull(comments=[comment(at=T1), comment(first, at=T2)])
    assert tend(root) == {"it-1": "none"}
    forge.pull(comments=[comment(first, at=T1), comment(at=T2)])
    assert tend(root, NOW + ev.RECHECK_S) == {}


def test_a_long_note_is_read_in_one_go(root, forge):
    lose(root)
    forge.pull(comments=[comment(f"APPROVE at head {HEAD} (" + "(a) " * 15_000)])
    began = time.monotonic()
    assert tend(root) == {"it-1": "none"}
    assert time.monotonic() - began < 2


def test_the_pattern_of_the_merge_gates_still_takes_only_the_bare_line():
    assert eph._VERDICT_COMMENT.fullmatch(f"APPROVE at head {HEAD}")
    for _head, first in WRITTEN:
        assert not eph._VERDICT_COMMENT.fullmatch(first)


# --- evidence that is not there ---------------------------------------------------------------

@pytest.mark.parametrize("spoil", [
    lambda f: setattr(f, "down", True),
    lambda f: f.answers.pop("repos/o/n/pulls/7/reviews"),
    lambda f: f.answers.pop("repos/o/n/issues/7/comments"),
    lambda f: f.answers.update({"repos/o/n": {"id": 99, "full_name": "o/n"}}),
    lambda f: f.answers.update({"repos/o/n": {"full_name": "o/n"}}),
    lambda f: f.pull(number=7, user=None, reviews=[review()]),
    lambda f: f.pull(number=7, merged=None, reviews=[review()]),
    lambda f: f.pull(head="", reviews=[review()]),
    lambda f: f.pull(reviews=[review(), review(user=None)]),
    lambda f: f.pull(reviews=[review(), review("SOMETHING")]),
    lambda f: f.pull(reviews=[review(at="yesterday")]),
    lambda f: f.pull(reviews=[review(inside=None)]),
    lambda f: f.pull(reviews=[review("COMMENTED") for _ in range(1100)] + [review()])])
def test_unavailable_or_odd_evidence_is_unknown_and_keeps_the_line(root, forge, spoil):
    lose(root)
    forge.pull(reviews=[review()])
    spoil(forge)
    assert tend(root) == {"it-1": None}
    assert "[approvals on the pull request UNKNOWN]" in ls.render(ls.evaluate(root, now=NOW))[0]
    forge.down = False
    forge.repo("o/n", 11).pull(reviews=[review()])
    assert tend(root, NOW + 60) == {}                    # a failure is tried again at once


def test_a_failed_read_keeps_the_last_answer_and_a_dismissal_takes_it_back(root, forge):
    lose(root)
    forge.pull(reviews=[review()])
    assert tend(root) == {}
    forge.down = True
    later = NOW + ev.RECHECK_APPROVED_S
    assert tend(root, later) == {} == saved(root, later)
    forge.down = False
    forge.pull(reviews=[review("DISMISSED")])
    assert tend(root, later + ev.RECHECK_APPROVED_S) == {"it-1": "none"}


def test_a_name_taken_by_another_repository_does_not_answer_for_the_first(root, forge):
    lose(root)
    forge.pull()
    assert tend(root) == {"it-1": "none"}
    forge.repo("o/n", 99).pull(reviews=[review()])
    assert tend(root, NOW + ev.RECHECK_S) == {"it-1": "none"}


def test_a_slow_forge_ends_at_the_time_limit(root, forge, monkeypatch):
    from threading import Event
    never = Event()
    monkeypatch.setattr(ev, "READS_SECONDS", 0.05)
    monkeypatch.setattr(ev, "_api_for", lambda *_a: lambda _path: never.wait(5))
    lose(root)
    began = time.monotonic()
    try:
        assert tend(root) == {"it-1": None}
        assert time.monotonic() - began < 2
    finally:
        never.set()


def test_one_pass_reads_a_limited_number_and_the_rest_come_next(root, forge):
    for n in range(1, ev.READS_PER_PASS + 3):
        lose(root, n, item=f"it-{n}", pr=n)
        forge.pull(number=n, reviews=[review()])
    assert list(tend(root).values()) == [None, None]
    assert tend(root, NOW + 60) == {}


def test_a_torn_record_of_the_reads_is_named_and_read_again(root, forge):
    lose(root)
    forge.pull(reviews=[review()])
    path = ls.directory(root) / "review-reads.json"
    path.parent.mkdir(parents=True)
    path.write_text("{")
    result = ls.evaluate(root, now=NOW)
    assert result["unknown"] == ["review-reads"] and len(result["lost"]) == 1
    tend(root)
    assert ls.evaluate(root, now=NOW)["unknown"] == []
    assert saved(root) == {}


def test_only_a_pass_that_may_read_asks_the_forge(root, forge):
    lose(root)
    forge.pull(reviews=[review()])
    saved(root), ls.metrics(root, now=NOW), ls.notice(root, "boss", administrator=True, now=NOW)
    assert forge.calls == []
    stranded_starts.evaluate(root, now=NOW)
    assert forge.calls and saved(root) == {}


def test_an_open_item_still_waits_for_its_review_job(root, forge):
    """While the item is open this is a failed start, and an approval replaces no start."""
    lose(root, reason="queue age limit: waited 24h")
    ls.save_board(root, [{"id": "it-1", "status": "open", "priority": 1}], now=NOW)
    forge.pull(reviews=[review()])
    (row,) = ls.refresh(root, now=NOW, reads=20)["lost"]
    assert row["class"] == "expired" and forge.calls == []


# --- a self-hosted forge ------------------------------------------------------------------------

@pytest.mark.parametrize("row, state", [
    ({}, {}), ({"dismissed": True}, {"it-1": "none"}), ({"head": OTHER}, {"it-1": "none"}),
    ({"dismissed": None}, {"it-1": None}), ({"login": "writer"}, {"it-1": "unproved"})])
def test_a_forgejo_review_is_judged_by_its_own_fields(root, monkeypatch, row, state):
    forge = Forge().repo("o/n", 11)
    forge.pull(reviews=[review(**{"dismissed": False, "inside": None, **row})],
               comments=[comment()])                     # no association: proves nobody
    asked = []
    monkeypatch.setattr(ev, "_api_for", lambda _root, name: asked.append(name) or forge)
    # This forge has no last short page: an empty one ends the history.
    lose(root, forge="forgejo")
    assert tend(root) == state and asked == ["forgejo"]


# --- a renamed repository --------------------------------------------------------------------------

def queue_review(root, repo, pr=7, **extra):
    row = {"id": "q-00000000000f", "job": "review", "item": "it-9", "state": "queued",
           "repo": repo, "pr": pr, **extra}
    (eph.queue_dir(root) / f"{row['id']}.json").write_text(json.dumps(row))


def report(root, repo, pr=7, name="eph-review-abc123", at=NOW - HOUR, **extra):
    rec = {"name": name, "item": "it-9", "job": "review", "attempt": 1, "repo": repo, "pr": pr,
           "spawned_at": at, "state": eph.DONE, "ended_at": at, "reviewed_head": HEAD,
           "result": {"verdict": "approve", "cause": "report", "summary": "", "at": at}, **extra}
    eph.write(root, rec)
    return rec


@pytest.mark.parametrize("old, new", [("old/n", "o/n"), ("o/n", "old/n")])
@pytest.mark.parametrize("held", [queue_review, report])
def test_a_review_under_the_other_name_of_a_renamed_repository_counts(root, forge, held, old, new):
    forge.repo("o/n", 11, "old/n").pull()
    lose(root, repo=old)
    held(root, new)
    assert saved(root) == {"it-1": None}                 # the names alone prove nothing
    assert tend(root) == {} == saved(root)
    lose(root, 2, item="it-2", pr=8)                     # a pass for another one keeps the proof
    forge.pull(number=8)
    assert tend(root, NOW + 60) == {"it-2": "none"} == saved(root, NOW + 120)


def test_an_approval_is_found_under_the_new_name_of_a_renamed_repository(root, forge):
    forge.repo("o/n", 11, "old/n").pull(reviews=[review()])
    lose(root, repo="old/n")
    assert tend(root) == {}


@pytest.mark.parametrize("extra", [
    {"repo": "fork/n"}, {"repo": "gone/n"}, {"repo": "old/n", "pr": 8},
    {"repo": "old/n", "forge": "forgejo"}])
@pytest.mark.parametrize("held", [queue_review, report])
def test_the_same_number_elsewhere_is_another_pull_request(root, forge, held, extra):
    forge.repo("o/n", 11, "old/n").repo("fork/n", 12).pull()
    lose(root)
    held(root, **extra)
    assert tend(root) == {"it-1": "none"}


def test_a_proved_rename_on_one_forge_says_nothing_about_the_other(root, forge):
    forge.repo("o/n", 11, "old/n").pull()
    lose(root)
    queue_review(root, "old/n")
    assert tend(root) == {}                              # proved, and saved, for this forge
    queue_review(root, "old/n", forge="forgejo")
    assert saved(root) == {"it-1": "none"}


def test_an_archived_verdict_under_the_old_name_counts_once_the_rename_is_proved(root, forge):
    from shantytown.ephemeral_archive import append_index, archive_dir
    forge.repo("o/n", 11, "old/n").pull()
    lose(root)
    rec = report(root, "old/n", at=NOW - 60 * HOUR)
    month = archive_dir(root) / "2026-09"
    month.mkdir(parents=True)
    append_index(root, rec, "2026-09")
    (eph.ledger_dir(root) / f"{rec['name']}.json").rename(month / f"{rec['name']}.json")
    assert tend(root) == {"it-1": "none"}
    assert saved(root) == {}


def test_a_review_carried_without_its_forge_gets_it_from_the_archive(root, forge):
    from shantytown.ephemeral_archive import append_index, archive_dir
    forge.pull(reviews=[review()])
    rec = report(root, "o/n", item="it-1", forge="github", reviewed_head=None, head=HEAD,
                 result={"verdict": "failed", "cause": "launch failed", "summary": "x", "at": NOW})
    ls.save_board(root, [{"id": "it-1", "status": "closed"}], now=NOW)
    ls.refresh(root, now=NOW)
    month = archive_dir(root) / "2026-09"
    month.mkdir(parents=True)
    append_index(root, rec, "2026-09")
    (eph.ledger_dir(root) / f"{rec['name']}.json").rename(month / f"{rec['name']}.json")
    path = ls.directory(root) / "latest.json"
    data = json.loads(path.read_text())
    (carried,) = data["carried"]
    del carried["forge"]
    path.write_text(json.dumps(data))
    assert tend(root) == {}


def test_an_older_pass_does_not_overwrite_what_a_newer_one_read(root, forge, monkeypatch):
    lose(root)
    forge.pull(reviews=[review()])
    real = ev._read
    def overtaken(*args):
        answers = real(*args)
        monkeypatch.setattr(ev, "_read", real)
        forge.pull(reviews=[review("DISMISSED")])
        assert tend(root, NOW + 60) == {"it-1": "none"}
        return answers
    monkeypatch.setattr(ev, "_read", overtaken)
    assert tend(root) == {"it-1": "none"}
