"""Finished ledger records leave the hot directory (aegis-wye3.2).

Every locked scan parsed all 4,146 ledger files, 4,143 of them finished. These
tests pin when a record may move, that each move is atomic and idempotent, and,
per caller class, that no reader loses a record it needs."""
from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from shantytown import ephemeral as eph
from shantytown import ephemeral_archive as arc
from shantytown import cli, config, grants, pr_events, pr_triage, sprint_boundary, workflow_recruitment

NOW = 1_800_000_000.0
DAY = 24 * 3600


@pytest.fixture
def root(tmp_path):
    (tmp_path / "ephemeral").mkdir()
    (tmp_path / "events").mkdir()
    return tmp_path


def _job(root, name, *, ended=NOW - 2 * DAY, delivered=True, state=eph.DONE, **extra):
    rec = dict(name=name, state=state, job="review", repo="o/r", pr=7, head="h1",
               forge="github", item="it-1", spawned_at=ended - 60, ended_at=ended,
               torn_down_at=ended, result={"verdict": "done", "cause": "report",
                                           "summary": "ok", "at": ended},
               report_evidence={"state": "posted", "item": "it-1.1"})
    rec.update(extra)
    eph.write(root, rec)
    key = hashlib.sha256(f"ephemeral:{name}:result".encode()).hexdigest()
    if delivered is not None:
        (root / "events" / f"ev-key-{key}.json").write_text(
            json.dumps({"to": "lead", "delivered": delivered}))
    return rec


def _hot(root):
    return {r["name"] for r in eph.records(root)}


# --- when a record may move -------------------------------------------------------

def test_a_delivered_day_old_finished_record_moves_and_stays_readable(root):
    _job(root, "eph-review-old")
    assert arc.archive_pass(root, NOW) == ["ledger archive: moved 1 finished records"]
    assert _hot(root) == set()
    month = time.strftime("%Y-%m", time.gmtime(NOW - 2 * DAY))
    assert (root / "ephemeral" / "archive" / month / "eph-review-old.json").is_file()
    assert eph.read(root, "eph-review-old")["name"] == "eph-review-old"
    assert [r["name"] for r in eph.records(root, include_archive=True)] == ["eph-review-old"]


@pytest.mark.parametrize("why, extra", [
    ("ended within the archive window", dict(ended=NOW - DAY + 60)),
    ("result not delivered", dict(delivered=False)),
    ("result not delivered", dict(delivered=None)),
    ("not done", dict(state=eph.LIVE)),
    ("controller hold pending", dict(end_publication={"hold": {"notice_pending": True}})),
    ("hold comment pending", dict(end_publication={"hold": {"pending": {"body": "unverified"}}})),
    ("mini not retired", dict(mini="m1", mini_outcome={"phase": "held-unbound"})),
])
def test_records_that_readers_may_still_need_stay_hot(root, why, extra):
    rec = _job(root, "eph-review-keep", **extra)
    assert arc.keep_reason(root, eph.read(root, rec["name"]), NOW) == why
    assert arc.archive_pass(root, NOW) == []
    assert _hot(root) == {"eph-review-keep"}


def test_a_record_whose_tree_is_still_on_disk_stays_hot(root, tmp_path_factory):
    tree = tmp_path_factory.mktemp("tree")
    _job(root, "eph-review-tree", workspace=str(tree))
    assert arc.archive_pass(root, NOW) == []
    tree.rmdir()
    assert arc.archive_pass(root, NOW) == ["ledger archive: moved 1 finished records"]


def test_settings_work_this_pass_defers_the_move(root):
    _job(root, "eph-review-settings")
    assert arc.archive_pass(root, NOW, skip={"eph-review-settings"}) == []
    assert _hot(root) == {"eph-review-settings"}


def test_the_move_is_idempotent_and_survives_a_crash_before_the_rename(root, monkeypatch):
    _job(root, "eph-review-crash")
    real = arc.os.rename
    monkeypatch.setattr(arc.os, "rename", lambda *a, **kw: (_ for _ in ()).throw(OSError("crash")))
    out = arc.archive_pass(root, NOW)
    assert "stopped at eph-review-crash" in out[0]
    # The row is written, the file is not moved: the record is still hot, once.
    assert "eph-review-crash" in arc.index_rows(root)
    assert [r["name"] for r in eph.records(root, include_archive=True)] == ["eph-review-crash"]
    assert eph.records(root, include_archive=True, where=lambda row: True)[0]["name"] == "eph-review-crash"
    monkeypatch.setattr(arc.os, "rename", real)
    assert arc.archive_pass(root, NOW) == ["ledger archive: moved 1 finished records"]
    assert arc.archive_pass(root, NOW) == []
    assert [r["name"] for r in eph.records(root, include_archive=True)] == ["eph-review-crash"]


def test_filtered_history_survives_a_torn_index_append(root):
    _job(root, "eph-review-retry")
    arc.archive_dir(root).mkdir()
    arc.index_path(root).write_text('{"name": "eph-review-')
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    history = eph.records(root, include_archive=True, where=lambda row: row.get("pr") == 7)
    assert [r["name"] for r in history] == ["eph-review-retry"]


def test_a_late_write_updates_the_archived_copy_not_a_second_hot_one(root):
    rec = _job(root, "eph-review-late")
    arc.archive_pass(root, NOW)
    eph.write(root, dict(rec, note="late"))
    assert _hot(root) == set()
    assert eph.read(root, "eph-review-late")["note"] == "late"


def test_the_pass_respects_its_batch_and_reports_the_rest(root):
    for n in range(3):
        _job(root, f"eph-review-b{n}")
    assert arc.archive_pass(root, NOW, batch=2) == [
        "ledger archive: moved 2 finished records, 1 left for the next pass"]
    assert arc.archive_pass(root, NOW, dry_run=True) == [
        "ledger archive: would move 1 finished records"]
    assert len(_hot(root)) == 1


# --- per caller class: nothing a reader needs is lost --------------------------------

def test_name_allocation_never_reuses_an_archived_name(root):
    _job(root, "eph-review-apato")
    arc.archive_pass(root, NOW)
    assert eph.new_name("review", root=root, names=("apato", "brachio")) == "eph-review-brachio"
    assert "eph-review-apato" in eph.ledger_names(root)


@pytest.mark.parametrize("url_only", [False, True])
def test_verdict_lookup_by_pr_finds_an_archived_job(root, monkeypatch, url_only):
    _job(root, "eph-review-pr", item="work-1", pr=None if url_only else 42,
         result={"summary": "https://github.com/o/r/pull/42" if url_only else "ok"})
    _job(root, "eph-review-unrelated", pr=420)
    if url_only:
        _job(root, "eph-review-older", pr=42, ended=NOW - 3 * DAY)
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    unrelated = arc.archived_path(root, "eph-review-unrelated")
    read_record = eph._read_record

    def checked_read(root, path, *args, **kwargs):
        assert path != unrelated
        return read_record(root, path, *args, **kwargs)

    monkeypatch.setattr(eph, "_read_record", checked_read)
    monkeypatch.setattr(cli, "_lifecycle_api", lambda ev: pytest.fail("unexpected forge lookup"))
    assert cli._drain_event_job_item(root, {"repo": "o/r", "pr": 42}) == "work-1"


def test_late_publication_updates_archived_pr_lookup(root):
    job = _job(root, "eph-task-publish", job="task", pr=None)
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    with eph.lock(root):
        eph.write(root, dict(job, result={"summary": "https://github.com/o/r/pull/42"}))
    assert cli._drain_event_job_item(root, {"repo": "o/r", "pr": 42}) == "it-1"


def test_per_head_triage_caps_count_archived_attempts(root, monkeypatch):
    for n in range(4):
        _job(root, f"eph-triage-t{n}", job="triage",
             result={"verdict": "failed", "cause": "timeout", "summary": "x", "at": NOW - 2 * DAY})
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    repair = dict(event_id="retry", repo="o/r", pr=7, head="h1", job="triage",
                  item="it-1", reason="pr-dirty")
    stream = root / "stream"
    stream.touch()
    monkeypatch.setattr(pr_triage, "discover", lambda *a, **kw: ([repair], []))
    monkeypatch.setattr(cli, "_gh_json", lambda *a, **kw: pytest.fail("unexpected forge lookup"))
    assert cli._drain_events(SimpleNamespace(root=root, drain_events=stream, dry_run=False)) == cli.OK
    settled = pr_events.settled(root)["retry"]
    assert (settled["outcome"], settled["detail"]) == ("capped", "retry cap reached")


def test_triage_plan_resumes_archived_repair(root):
    head = "a" * 40
    bundle = {"path": "saved.bundle"}
    _job(root, "eph-triage-old", job="triage", head=head, repair_bundle=bundle)
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    req = eph.Request(job="triage", item="it-1", repo="o/r", pr=7, head=head)
    planned = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10),
                       actor="boss", administrator="boss", host=None, now=NOW,
                       role_of=lambda name: "administrator")
    assert planned["resume_repair"] == bundle


def test_a_claimed_ticket_whose_job_was_archived_still_reads_as_launched(root):
    ticket = eph.ticket_for(eph.Request(job="review", item="it-1", repo="o/r", pr=7),
                            harness="claude", priority=1, requester="boss", now=NOW - 2 * DAY)
    _job(root, "eph-review-tkt", ticket=ticket["id"])
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    with eph.lock(root):
        eph.enqueue(root, dict(ticket, state=eph.CLAIMED, claimed_at=NOW - 2 * DAY))
        next_job, lines = eph.claim_next(root, cap=1, item_state=lambda item: "open",
                                         now=NOW, pid_alive=lambda pid: False)
    assert next_job is None
    assert not eph.tickets(root)
    # Expiry also removes an old ticket, but loses the proof of launch.
    assert any("already launched" in line for line in lines)


def test_grant_stats_include_archived_jobs(root):
    _job(root, "eph-review-gr", grant={"resolved_at": NOW - 2 * DAY, "rule_name": "r1",
                                       "commands": [], "digest": "d"})
    before = grants.stats(root)
    arc.archive_pass(root, NOW)
    assert _hot(root) == set()
    assert grants.stats(root) == before
    assert "r1" in json.dumps(before)


def test_sprint_digest_counts_archived_jobs_in_the_window(root):
    _job(root, "eph-review-sp", requester="dearing", item="aegis-s1")
    arc.archive_pass(root, NOW)
    out = sprint_boundary.ledger_digest(root, "dearing", NOW - 3 * DAY, NOW)
    assert "aegis-s1" in out


def test_a_finished_workflow_step_still_blocks_a_duplicate_after_archiving(root):
    _job(root, "eph-task-wfx", workflow_run="run-1", step="build")
    arc.archive_pass(root, NOW)
    binding = SimpleNamespace(workflow_run="run-1", step="build")
    with pytest.raises(eph.Refused, match="already held by eph-task-wfx"):
        workflow_recruitment.refuse_duplicate(root, binding)


def test_live_readers_see_only_the_hot_directory(root):
    _job(root, "eph-review-done")
    _job(root, "eph-review-live", state=eph.LIVE, ended=NOW)
    arc.archive_pass(root, NOW)
    assert [r["name"] for r in eph.live(root)] == ["eph-review-live"]
    assert _hot(root) == {"eph-review-live"}


# --- third sweep: readers that must know something happened > 24 h ago -------------

def test_a_done_task_still_holds_its_item_from_recruitment_after_archiving(root):
    from shantytown import recruit
    _job(root, "eph-task-boa", job="task", item="aegis-boa4",
         result={"verdict": "done", "cause": "report", "summary": "merged", "at": NOW - 2 * DAY})
    rows = [{"id": "aegis-boa4"}]
    before = recruit.snapshot(root, rows, pr_heads=lambda repo: {}, now=NOW).done
    arc.archive_pass(root, NOW)
    assert _hot(root) == set()
    assert recruit.snapshot(root, rows, pr_heads=lambda repo: {}, now=NOW).done == before == {"aegis-boa4"}


def test_ci_red_owner_resolves_an_archived_job_by_name(root):
    from shantytown import ci_red_notify
    _job(root, "eph-task-old", job="task", reports_to="dearing")
    arc.archive_pass(root, NOW)
    registry = SimpleNamespace(get=lambda name: SimpleNamespace(name=name))
    ev = {"repo": "o/r", "item": "it-1"}
    info = {"head": {"ref": "wt/eph-task-old/fix"}}
    args = dict(registry=registry, jobs=eph.records(root), assignee=lambda item: None,
                fallbacks={})
    assert ci_red_notify.recipient(ev, info, **args) is None                 # hot only
    assert ci_red_notify.recipient(ev, info, read=lambda n: eph.read(root, n), **args) == "dearing"


def test_an_archived_principal_stays_spent_for_protected_launch(root):
    from shantytown import recruit_handoff
    _job(root, "eph-task-spent", job="task")
    arc.archive_pass(root, NOW)
    assert "eph-task-spent" in recruit_handoff._used(root)


def test_history_retention_finds_an_archived_record(root):
    _job(root, "eph-task-cdx", job="task", harness="codex")
    hot = eph.record_path(root, "eph-task-cdx")
    arc.archive_pass(root, NOW)
    moved = eph.record_path(root, "eph-task-cdx")
    assert moved != hot and moved.is_file() and "archive" in moved.parts


def test_restore_refuses_without_the_ledger_lock(root):
    _job(root, "eph-review-rex")
    arc.archive_pass(root, NOW)
    with pytest.raises(RuntimeError, match="needs the ledger lock"):
        arc.restore(root, "eph-review-rex")
    assert {r["name"] for r in eph.records(root)} == set()
    with eph.lock(root):
        assert arc.restore(root, "eph-review-rex") is True
    assert {r["name"] for r in eph.records(root)} == {"eph-review-rex"}


def test_economics_keeps_archived_jobs_in_spawn_window(root):
    from shantytown.job_economics import read_ledger, summarize

    old = _job(root, "eph-review-old")
    _job(root, "eph-review-new", ended=NOW - 60)
    start = NOW - 3 * DAY
    before, errors, _ = read_ledger(root / "ephemeral", start=start, end=NOW)
    assert not errors and len(before) == 2
    arc.archive_pass(root, NOW)
    assert _hot(root) == {"eph-review-new"}
    after, errors, _ = read_ledger(root / "ephemeral", start=start, end=NOW)
    assert not errors and old in after
    # Archive moves can change directory iteration order.
    for rows in (before, after):
        rows.sort(key=lambda row: row["name"])
    assert summarize(after, start, NOW, now=NOW) == summarize(before, start, NOW, now=NOW)


def test_archived_ticket_update_is_searchable(root):
    rec = _job(root, "eph-review-ticket", ticket="old")
    arc.archive_pass(root, NOW)
    assert not _hot(root)
    with eph.lock(root):
        eph.write(root, dict(rec, ticket="new"))
    assert eph.records(root, include_archive=True, where=lambda row: row["ticket"] == "new")


def test_ledger_entries_skips_archive_months_before_since(root):
    _job(root, "eph-review-may", ended=NOW - 40 * DAY)
    _job(root, "eph-review-now", ended=NOW - 2 * DAY)
    arc.archive_pass(root, NOW)

    def names(**kw):
        return sorted(n for _, n in eph.ledger_entries(eph.ledger_dir(root), **kw)
                      if n and n.startswith("eph-"))
    assert names() == ["eph-review-may.json", "eph-review-now.json"]
    assert names(since=NOW - 3 * DAY) == ["eph-review-now.json"]


def test_archived_change_requests_count_towards_automatic_limit(root):
    from shantytown import pr_events
    target = ("o/r", 7)
    for i in range(3):
        _job(root, f"eph-review-old{i}", head=str(i) * 40,
             result={"verdict": "request-changes", "summary": f"finding {i}"})
    assert arc.archive_pass(root, NOW) == ["ledger archive: moved 3 finished records"]
    history = eph.review_history(root, {"it-1"}, {target})
    assert pr_events.change_rounds(history, "it-1") == 3
    assert pr_events.change_rounds(history, "other", target) == 3
    assert pr_events.change_rounds(history, "other", ("forgejo", "o/r", 7)) == 0


def test_legacy_archive_index_null_keeps_real_review_scope(root):
    for i in range(3):
        row = _job(root, f"eph-review-legacy{i}", head=str(i) * 40,
                   result={"verdict": "request-changes", "summary": "repair"})
        del row["forge"]
        eph.write(root, row)
    arc.archive_pass(root, NOW)
    assert len(arc.index_rows(root)) == 3
    assert all(row["forge"] is None for row in arc.index_rows(root).values())
    assert eph.review_history(root, {"other"}, {None}) == {}
    assert eph.review_records(root, set(), {("forgejo", "o/r", 7)}) == []
    target = ("o/r", 7)
    history = eph.review_history(root, {"other"}, {target})
    assert pr_events.change_rounds(history, "other", target) == 3
    assert pr_events.change_rounds(eph.review_history(root, {"it-1"}, set()), "it-1") == 3


@pytest.mark.parametrize("archived", [False, True])
def test_explicit_null_forge_is_not_a_legacy_review(root, archived):
    _job(root, "eph-review-invalid", forge=None,
         result={"verdict": "request-changes", "summary": "repair"})
    if archived:
        arc.archive_pass(root, NOW)
    assert eph.review_records(root, set(), {("o/r", 8)}) == []
    with pytest.raises(ValueError, match="unsupported forge"):
        eph.review_records(root, set(), {("o/r", 7)})


def test_archive_skips_unsafe_before_batch_and_repairs_only_on_move(root, capsys):
    _job(root, "eph-review-bad")
    _job(root, "eph-review-old")
    bad = eph.record_path(root, "eph-review-bad")
    (root / "alias").hardlink_to(bad)
    old = eph.record_path(root, "eph-review-old")
    old.chmod(0o666)
    arc.archive_pass(root, NOW, dry_run=True)
    assert old.stat().st_mode & 0o022
    arc.archive_pass(root, NOW, batch=1)
    assert bad.exists() and not old.exists()
    assert eph.record_path(root, "eph-review-old").stat().st_mode & 0o777 == 0o644
    assert bad.name in capsys.readouterr().err


def test_disabled_backlog_preserves_recent_listing_and_five_job_histories(root):
    for i in range(5):
        _job(root, f"eph-review-old{i}", ticket=f"ticket-{i}",
             terminal_reconciliation={"state": "pending"})
        _job(root, f"eph-review-new{i}", ended=NOW - i)

    def listing():
        return eph.render(eph.listing(root, eph.records(root)), NOW)

    def history():
        return {r["name"]: r for r in eph.records(root, include_archive=True)}

    before, shown = history(), listing()
    assert arc.archive_pass(root, NOW) == ["ledger archive: moved 5 finished records"]
    assert listing() == shown
    assert history() == before
