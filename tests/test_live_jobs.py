"""The chaski.live-jobs/v1 snapshot: everything the pool holds, or `complete: false`."""
import json
import os
import stat
import threading

import pytest

from shantytown import cli, ephemeral as eph, live_jobs as lj, publication_providers as providers
from test_ephemeral import _rec, _st, store  # noqa: F401

NOW = 1_800_000_000.0
STAMP, EXPIRY = "2027-01-15T08:00:00Z", "2027-01-15T08:05:00Z"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "ephemeral").mkdir(mode=0o700)
    return tmp_path


def ticket(root, item="it-q", state=eph.QUEUED, **fields):
    req = eph.Request(job=fields.pop("job", "task"), item=item, repo=fields.pop("repo", None),
                      pr=fields.pop("pr", None), forge=fields.pop("forge", "github"),
                      bound_members=fields.pop("bound_members", ()))
    row = eph.ticket_for(req, harness="claude", priority=1, requester="boss", now=NOW) | {"state": state} | fields
    eph.enqueue(root, row)
    return row


def read(root, aliases=(), clock=lambda: NOW):
    with eph.lock(root):
        return lj.snapshot(root, aliases, clock)


def test_every_holder_on_every_forge_is_listed(root):
    for n, state in enumerate((eph.LAUNCHING, eph.LIVE, eph.ENDING), 1):
        _rec(root, item=f"it-{n}", repo="o/n", pr=n, state=state, job=("task", "review", "triage")[n - 1])
    _rec(root, item="it-fj", repo="o/n", pr=1, forge="forgejo")
    _rec(root, item="it-nopr", repo="o/n")
    _rec(root, item="it-done", repo="o/n", pr=9, state=eph.DONE)
    ticket(root, repo="O/N", pr=8)
    ticket(root, "it-claimed", eph.CLAIMED)
    doc, why = read(root)
    assert why is None
    assert {k: v for k, v in doc.items() if k != "jobs"} == {
        "schema": "chaski.live-jobs/v1", "complete": True, "observed_at": STAMP, "expires_at": EXPIRY}
    row = lambda pr, item, forge="github", repo="o/n", state="live": dict(
        state=state, forge=forge, repo=repo, pr=pr, item=item)
    want = [row(1, "it-1"), row(2, "it-2"), row(3, "it-3"), row(1, "it-fj", "forgejo"),
            dict(state="live", item="it-nopr"), row(8, "it-q", repo="O/N", state="queued"),
            dict(state="queued", item="it-claimed")]
    key = lambda r: json.dumps(r, sort_keys=True)
    assert sorted(doc["jobs"], key=key) == sorted(want, key=key)


def test_a_haul_holds_its_members_and_a_running_job_the_pr_it_published(root):
    _rec(root, item="haul-1", repo="o/n", bound_members=["it-a", "it-b"],
         publication=dict(pr=12, branch="b", head="a" * 40, verified=True))
    ticket(root, "haul-2", bound_members=("it-c",))
    jobs = read(root)[0]["jobs"]
    assert {r["item"] for r in jobs} == {"haul-1", "it-a", "it-b", "haul-2", "it-c"}
    assert [r["pr"] for r in jobs if "pr" in r] == [12]


def test_a_retained_job_still_holds_after_its_slot_is_released(root, monkeypatch):
    from shantytown import terminal_release
    monkeypatch.setattr(terminal_release, "released", lambda rec: True)
    _rec(root, repo="o/n", pr=7, state=eph.ENDING)
    assert eph.slot_holders(eph.live(root)) == []
    assert [r["pr"] for r in read(root)[0]["jobs"]] == [7]


@pytest.mark.parametrize("launched", ["old/n", "Old/N", "mid/n", "new/n"])
def test_a_renamed_github_repository_is_held_under_every_name(root, launched):
    aliases = (("old/n", "mid/n"), ("mid/n", "new/n"), ("x/y", "x/z"))
    _rec(root, repo=launched, pr=7)
    _rec(root, repo="old/n", pr=7, forge="forgejo", item="it-2")
    jobs = read(root, aliases)[0]["jobs"]
    assert sorted((r["forge"], r["repo"].lower()) for r in jobs) == [
        ("forgejo", "old/n"), ("github", "mid/n"), ("github", "new/n"), ("github", "old/n")]


def test_the_provider_decides_which_renames_apply(root, monkeypatch):
    pairs = (("old/n", "new/n"),)
    assert providers.provider_for("github").repository_aliases(pairs) == pairs
    assert providers.provider_for("forgejo").repository_aliases(pairs) == ()
    monkeypatch.setattr(providers.Forgejo, "repository_aliases", lambda self, configured: configured)
    _rec(root, repo="NEW/n", pr=7, forge="forgejo")
    assert [r["repo"] for r in read(root, pairs)[0]["jobs"]] == ["NEW/n", "old/n"]


def test_an_idle_pool_is_a_complete_empty_answer(root):
    _rec(root, state=eph.DONE)
    assert read(root) == ({"schema": lj.SCHEMA, "complete": True, "observed_at": STAMP,
                           "expires_at": EXPIRY, "jobs": []}, None)


@pytest.mark.parametrize("fields", [
    dict(state="resting"), dict(state=None), dict(item=None), dict(item=""), dict(item="two words"), dict(item=3),
    dict(repo="n", pr=7), dict(repo=3), dict(repo=None, pr=7), dict(repo="o/n", pr="7"), dict(repo="o/n", pr=0),
    dict(repo="o/n", pr=True), dict(repo="o/n", pr=7, forge=None), dict(repo="o/n", forge="gitlab"),
    dict(bound_members="it-a"), dict(bound_members=[""]), dict(item=None, bound_members=["it-a"], repo="o/n", pr=7),
    dict(publication="done"), dict(repo="o/n", publication=dict(pr="7")),
])
@pytest.mark.parametrize("queued", [False, True])
def test_one_ambiguous_holder_makes_the_snapshot_incomplete(root, fields, queued):
    _rec(root, item="it-ok", repo="o/n", pr=1)
    if queued:
        row = ticket(root)
        eph.enqueue(root, row | fields)
    else:
        rec = _rec(root)
        eph._path(root, rec["name"]).write_text(json.dumps(rec | fields))
    doc, why = read(root)
    assert (doc["complete"], doc["jobs"]) == (False, []) and why


INVALID = [[], {}, "7", 7.0, True, False, 0, -7]


@pytest.mark.parametrize("fields, reason", [
    *[(dict(repo="o/n", pr=bad), "PR") for bad in INVALID],
    *[(dict(repo="o/n", pr=None, publication=dict(pr=bad)), "PR") for bad in INVALID],
    # True == 1, so a set would keep one of the two and hide the other.
    (dict(repo="o/n", pr=1, publication=dict(pr=True)), "PR"),
    (dict(repo="o/n", pr=True, publication=dict(pr=1)), "PR"),
    *[(dict(repo=repo, pr=pr, forge=bad), "forge") for bad in ([], {}, 1, True, "", "gitlab")
      for repo, pr in (("o/n", 7), (None, None))],
    *[(dict(repo=bad), "repository") for bad in ([], {}, True, "")],
    *[(dict(item=bad), "item") for bad in ([], {}, True)],
    *[(dict(bound_members=bad), "haul") for bad in ({}, None, True)],
    *[(dict(bound_members=[bad]), "item") for bad in ([], {}, None)],
    *[(dict(publication=bad), "publication") for bad in ([], "", False)],
    *[(dict(state=bad), "state") for bad in ([], {}, True)],
])
@pytest.mark.parametrize("queued", [False, True])
def test_a_field_of_the_wrong_type_is_named_and_incomplete(root, fields, reason, queued):
    if queued:
        eph.enqueue(root, ticket(root) | fields)
    else:
        rec = _rec(root)
        eph._path(root, rec["name"]).write_text(json.dumps(rec | fields))
    doc, why = read(root)
    assert (doc["complete"], doc["jobs"]) == (False, []) and reason in why and "unreadable" in why


def duplicate(path, extra):
    """Append raw JSON fields, which may repeat a key, to a stored object."""
    path.write_text(path.read_text().rstrip().removesuffix("}") + f", {extra}}}")


@pytest.mark.parametrize("extra", [
    '"state": "done"', '"state": "live"', '"pr": 8', '"item": "it-2"', '"repo": "o/other"', '"forge": "forgejo"',
    '"new": {"pr": 7, "pr": 8}', '"new": [{"deep": {"a": 1, "a": 1}}]',
])
@pytest.mark.parametrize("held", ["job", "queued", "ended"])
def test_a_repeated_field_never_hides_a_holder(root, extra, held):
    if held == "queued":
        path = eph._ticket_path(root, ticket(root, repo="o/n", pr=7)["id"])
    else:
        path = eph._path(root, _rec(root, repo="o/n", pr=7, state=eph.DONE if held == "ended" else eph.LIVE)["name"])
    assert read(root)[1] is None
    duplicate(path, extra)
    doc, why = read(root)
    assert (doc["complete"], doc["jobs"]) == (False, []) and "repeated field" in why


def test_an_unforeseen_record_error_is_incomplete_not_a_crash(root, monkeypatch):
    _rec(root)
    monkeypatch.setattr(lj, "_rows", lambda *a: (_ for _ in ()).throw(TypeError("shape")))
    doc, why = read(root)
    assert doc["complete"] is False and "TypeError" in why


@pytest.mark.parametrize("where", ["eph-task-abcdef", "queue/q-0123456789ab"])
@pytest.mark.parametrize("content", ["{", "[]", '{"state": "live", "name": "eph-task-000000"}', None])
def test_an_unreadable_record_makes_the_snapshot_incomplete(root, where, content):
    path = root / "ephemeral" / f"{where}.json"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if content is None:
        path.symlink_to(root / "elsewhere")
    else:
        path.write_text(content)
    doc, why = read(root)
    assert doc["complete"] is False and path.name in why


@pytest.mark.parametrize("queued", [False, True])
def test_a_record_filed_under_another_name_is_ambiguous(root, queued):
    path = eph._ticket_path(root, ticket(root)["id"]) if queued else eph._path(root, _rec(root)["name"])
    assert read(root)[1] is None
    path.rename(path.with_name("q-0123456789ab.json" if queued else "eph-task-abcdef.json"))
    assert read(root)[0]["complete"] is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_an_unlistable_queue_is_not_an_empty_one(root):
    ticket(root)
    eph.queue_dir(root).chmod(0)
    try:
        assert read(root)[0]["complete"] is False
    finally:
        eph.queue_dir(root).chmod(0o700)


@pytest.mark.parametrize("later", [NOW + lj.VALID_S, NOW - 1])
def test_a_read_that_outlasts_its_validity_is_incomplete(root, later):
    assert read(root, clock=iter([NOW, later]).__next__)[0]["complete"] is False


def test_observation_starts_once_the_pool_can_no_longer_change(root, tmp_path):
    held = []
    lj.publish(root, tmp_path / "out.json", lambda: held.append(eph.lock_held(root)) or NOW)
    assert held and all(held)


def test_a_job_never_disappears_while_it_moves_from_the_queue_to_the_ledger(root, tmp_path):
    out, stop, errors = tmp_path / "out.json", threading.Event(), []
    rec = _rec(root, item="it-move", repo="o/n", pr=7)
    path = eph._path(root, rec["name"])
    row = ticket(root, "it-move", repo="o/n", pr=7)
    path.unlink()

    def churn():
        try:
            while not stop.is_set():
                with eph.lock(root):
                    eph._ticket_path(root, row["id"]).unlink()
                    eph.write(root, rec)
                with eph.lock(root):
                    path.unlink()
                    eph.enqueue(root, row)
        except Exception as error:  # noqa: BLE001 - reported by the test
            errors.append(error)

    worker = threading.Thread(target=churn)
    worker.start()
    try:
        for _ in range(40):
            assert lj.publish(root, out)[1] is None
            job, = json.loads(out.read_text())["jobs"]
            assert (job["item"], job["pr"]) == ("it-move", 7)
    finally:
        stop.set()
        worker.join()
    assert not errors


# ---------------------------------------------------------------- command

def test_command_replaces_the_file_privately_and_changes_nothing_else(store, tmp_path, capsys):
    root, _panes, _launched = store
    _rec(root, repo="o/n", pr=7)
    out = tmp_path / "run" / "live.json"
    before = {p: p.read_bytes() for p in (root / "ephemeral").glob("*.json")}
    assert _st(root, "--live-jobs", str(out)) == cli.OK
    first = json.loads(out.read_text())
    assert first["complete"] is True and [r["pr"] for r in first["jobs"]] == [7]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and [p.name for p in out.parent.iterdir()] == ["live.json"]
    assert {p: p.read_bytes() for p in (root / "ephemeral").glob("*.json")} == before
    capsys.readouterr()
    assert _st(root, "--live-jobs", str(tmp_path / "no.json"), "--dry-run") == cli.OK
    assert json.loads(capsys.readouterr().out)["jobs"] == first["jobs"]
    assert not (tmp_path / "no.json").exists()


@pytest.mark.parametrize("broken", ["record", "config", "ledger", "repeated", "pr"])
def test_command_replaces_an_earlier_success_with_incomplete(store, tmp_path, broken):
    root, _panes, _launched = store
    rec = _rec(root, repo="o/n", pr=7, state=eph.LIVE)
    path = eph._path(root, rec["name"])
    out = tmp_path / "live.json"
    assert _st(root, "--live-jobs", str(out)) == cli.OK
    if broken == "repeated":
        duplicate(path, '"state": "done"')
    elif broken == "pr":
        path.write_text(json.dumps(rec | dict(pr=[])))
    elif broken == "record":
        (root / "ephemeral" / "eph-task-abcdef.json").write_text("{")
    elif broken == "ledger":
        (root / "ephemeral").rename(root / "moved")
    if broken == "config":
        (root / "shantytown.toml").write_text('[operator]\nrepository_aliases = "x"\n')
        assert lj.publish(root, out)[1]
    else:
        assert _st(root, "--live-jobs", str(out)) == cli.CANNOT_TELL
    doc = json.loads(out.read_text())
    assert (doc["complete"], doc["jobs"]) == (False, [])
    assert broken != "ledger" or not (root / "ephemeral").exists()


@pytest.mark.parametrize("seam", ["write", "lock"])
def test_command_removes_an_earlier_success_it_cannot_replace(store, tmp_path, monkeypatch, seam):
    root, _panes, _launched = store
    _rec(root)
    out = tmp_path / "live.json"
    assert _st(root, "--live-jobs", str(out)) == cli.OK

    def fail(*args):
        raise OSError("no space")
    monkeypatch.setattr(*((lj, "write_atomic", fail) if seam == "write" else (eph, "lock", fail)))
    assert _st(root, "--live-jobs", str(out)) == cli.CANNOT_TELL
    assert not out.exists()
