"""The usage recount: ledger records and stats tokens rows of the earlier
counting (a Claude message once per content block) recounted from their
transcripts. Dry run by default; --apply keeps the first totals apart."""
import io
import json
import os
import sqlite3

import pytest

from shantytown import ephemeral as eph, job_usage, stats
from shantytown.harness import USAGE_COUNTING_VERSION
from shantytown.stats import _claude_project_dir


def _claude_transcript(home, ws, sid):
    """msg_a has two content blocks, so the line sum counted it twice."""
    d = home / ".claude" / "projects" / _claude_project_dir(str(ws))
    d.mkdir(parents=True, exist_ok=True)
    line = lambda mid, i, o: {"type": "assistant", "requestId": "req_" + mid, "message": {
        "id": mid, "model": "claude-test", "usage": {"input_tokens": i, "output_tokens": o}}}
    (d / f"{sid}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
        line("msg_a", 100, 10), line("msg_a", 100, 10), line("msg_b", 50, 5))))
    return d / f"{sid}.jsonl"


def _usage(total, sid, *, version=None, harness="claude"):
    totals = dict.fromkeys(job_usage._FIELDS, 0)
    totals["total_tokens"] = total
    usage = {"captured_at": 5.0, "harness": harness, "state": "known", "truncated": False,
             "sessions": [{"id": sid, "model": "m", "usage": dict(totals)}], "totals": totals}
    if version is not None:
        usage["counting_version"] = version
    return usage


def _cohort(tmp_path):
    """A mixed cohort: v1 Claude with and without its transcript, a v2 Claude
    record and an unversioned Codex record (never a line sum)."""
    root, home = tmp_path / "root", tmp_path / "home"
    jobs = {
        "eph-task-aaaaaa": ("claude", _usage(275, "s-old"), True),
        "eph-task-bbbbbb": ("claude", _usage(165, "s-new", version=USAGE_COUNTING_VERSION), True),
        "eph-task-cccccc": ("claude", _usage(999, "s-gone"), False),
        "eph-task-dddddd": ("codex", _usage(150, "s-codex", harness="codex"), False),
    }
    for name, (harness, usage, transcript) in jobs.items():
        ws = tmp_path / "ws" / name
        if transcript:
            _claude_transcript(home, ws, usage["sessions"][0]["id"])
        eph.write(root, {"name": name, "harness": harness, "workspace": str(ws),
                         "state": eph.DONE, "usage": usage, "result": {"verdict": "done"}})
    return root, home


def _ledger_bytes(root):
    return {p.name: p.read_bytes() for p in sorted(eph.ledger_dir(root).glob("eph-*.json"))}


def test_dry_run_reports_old_and_new_and_writes_nothing(tmp_path):
    root, home = _cohort(tmp_path)
    before = _ledger_bytes(root)
    got = job_usage.recount(root, home=home, state_base=tmp_path / "state", now=9.0)
    assert _ledger_bytes(root) == before
    assert got["applied"] is False
    assert got["counts"] == {"current": 2, "no_totals": 0, "no_transcript": 1,
                             "transcripts_changed": 0, "recounted": 1, "raced": 0}
    rows = {r["name"]: r for r in got["records"]}
    assert rows["eph-task-aaaaaa"] == {"name": "eph-task-aaaaaa", "status": "recounted",
                                       "old_total": 275, "new_total": 165}
    assert rows["eph-task-cccccc"]["status"] == "no_transcript"
    assert rows["eph-task-cccccc"]["new_total"] is None
    assert (got["recounted_old_total"], got["recounted_new_total"]) == (275, 165)


def test_apply_recounts_keeps_old_totals_and_a_second_apply_changes_nothing(tmp_path):
    root, home = _cohort(tmp_path)
    untouched = {k: v for k, v in _ledger_bytes(root).items() if "aaaaaa" not in k}
    got = job_usage.recount(root, apply=True, home=home, state_base=tmp_path / "state", now=9.0)
    assert got["counts"]["recounted"] == 1 and got["counts"]["no_transcript"] == 1
    rec = eph.read(root, "eph-task-aaaaaa")
    usage = rec["usage"]
    assert usage["counting_version"] == USAGE_COUNTING_VERSION
    assert usage["totals"]["total_tokens"] == 165
    assert usage["earlier_counting"] == {"counting_version": 1, "captured_at": 5.0,
                                         "totals": _usage(275, "s-old")["totals"]}
    assert usage["captured_at"] == 5.0 and usage["recounted_at"] == 9.0
    assert job_usage.comparable_totals(rec)
    # Skipped and current records are left byte for byte.
    assert {k: v for k, v in _ledger_bytes(root).items() if "aaaaaa" not in k} == untouched

    after_first = _ledger_bytes(root)
    again = job_usage.recount(root, apply=True, home=home, state_base=tmp_path / "state", now=10.0)
    assert _ledger_bytes(root) == after_first
    assert again["counts"]["recounted"] == 0 and again["counts"]["current"] == 3


def test_a_job_that_lost_one_of_its_transcripts_is_not_recounted(tmp_path):
    """A deleted older session would recount lower and look like the fix."""
    root, home = tmp_path / "root", tmp_path / "home"
    ws = tmp_path / "ws" / "eph-task-eeeeee"
    _claude_transcript(home, ws, "s-kept")
    usage = _usage(400, "s-kept")
    usage["sessions"].append({"id": "s-deleted", "model": "m", "usage": None})
    eph.write(root, {"name": "eph-task-eeeeee", "harness": "claude", "workspace": str(ws),
                     "state": eph.DONE, "usage": usage, "result": {"verdict": "done"}})
    before = _ledger_bytes(root)
    got = job_usage.recount(root, apply=True, home=home, state_base=tmp_path / "state")
    assert got["counts"]["transcripts_changed"] == 1 and got["counts"]["recounted"] == 0
    assert _ledger_bytes(root) == before


def _tokens_store(root, home):
    root.mkdir(parents=True, exist_ok=True)
    conn = stats._db(root)
    conn.executemany(
        "INSERT INTO tokens(session, agent, input_toks, output_toks, updated, counting_version)"
        " VALUES (?,?,?,?,?,?)",
        [("s-old", "kelly", 250, 25, 1.0, None), ("s-gone", "kelly", 7, 7, 1.0, None),
         ("s-new", "kelly", 150, 15, 1.0, USAGE_COUNTING_VERSION)])
    conn.commit()
    conn.close()
    _claude_transcript(home, root / "ws", "s-old")
    _claude_transcript(home, root / "ws2", "s-new")


def _token_rows(root):
    with sqlite3.connect(root / "stats.sqlite") as conn:
        return conn.execute(
            "SELECT session, input_toks, output_toks, counting_version, earlier_input_toks,"
            " earlier_output_toks, updated FROM tokens ORDER BY session").fetchall()


def test_tokens_dry_run_writes_nothing_and_apply_is_idempotent(tmp_path):
    root, home = tmp_path / "root", tmp_path / "home"
    _tokens_store(root, home)
    before = _token_rows(root)
    dry = stats.recount_tokens(root, home=home)
    assert _token_rows(root) == before
    assert dry["counts"] == {"recounted": 1, "no_transcript": 1, "raced": 0}
    assert {r["session"]: r["new"] for r in dry["rows"]} == {"s-old": [150, 15], "s-gone": None}

    stats.recount_tokens(root, apply=True, home=home)
    v = USAGE_COUNTING_VERSION
    assert _token_rows(root) == [("s-gone", 7, 7, None, None, None, 1.0),
                                 ("s-new", 150, 15, v, None, None, 1.0),
                                 ("s-old", 150, 15, v, 250, 25, 1.0)]
    after = _token_rows(root)
    again = stats.recount_tokens(root, apply=True, home=home)
    assert _token_rows(root) == after
    assert again["counts"] == {"recounted": 0, "no_transcript": 1, "raced": 0}


def test_stats_reader_leaves_earlier_counting_rows_out_and_says_so(tmp_path):
    import time
    root = tmp_path
    conn = stats._db(root)
    now = time.time()
    conn.execute("INSERT INTO events(ts, agent, kind, session) VALUES (?,?,?,?)",
                 (now - 60, "kelly", "tool", "s1"))
    conn.execute("INSERT INTO events(ts, agent, kind, session) VALUES (?,?,?,?)",
                 (now - 60, "tim", "tool", "s3"))
    conn.executemany(
        "INSERT INTO tokens(session, agent, input_toks, output_toks, updated, counting_version)"
        " VALUES (?,?,?,?,?,?)",
        [("s1", "kelly", 10, 1, now - 60, USAGE_COUNTING_VERSION),
         ("s2", "kelly", 9000, 900, now - 60, None),
         ("s3", "tim", 9000, 900, now - 60, None)])
    conn.commit()
    conn.close()
    buf = io.StringIO()
    stats.stats_report(root, out=buf)
    out = buf.getvalue()
    assert "tokens_in=10 tokens_out=1 (+1 earlier-counting rows not summed)" in out, out
    assert "tokens=? (+1 earlier-counting rows not summed)" in out, out
    assert "9010" not in out and "NO TOKENS CAPTURED" not in out, out
    assert "2 token rows of the earlier counting" in out, out


def test_command_defaults_to_dry_run(tmp_path, capsys, monkeypatch):
    root, home = _cohort(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    before = _ledger_bytes(root)
    assert job_usage.main(["recount", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "eph-task-aaaaaa: recounted total 275 -> 165" in out, out
    assert _ledger_bytes(root) == before


# --- the dry run opens the stats store read-only -----------------------------

def _legacy_store(root, *, wal):
    """A store as an older st wrote it: no counting columns on tokens."""
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "stats.sqlite")
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE tokens (session TEXT PRIMARY KEY, agent TEXT NOT NULL,"
                 " input_toks INTEGER NOT NULL DEFAULT 0, output_toks INTEGER NOT NULL DEFAULT 0,"
                 " updated REAL NOT NULL)")
    conn.executemany("INSERT INTO tokens VALUES (?,?,?,?,?)",
                     [("s-old", "kelly", 250, 25, 1.0), ("s-gone", "kelly", 7, 7, 1.0)])
    conn.commit()
    conn.close()


def _sidecars(root):
    return sorted(p.name for p in root.iterdir() if p.name != "stats.sqlite")



@pytest.mark.parametrize("wal", [False, True])
def test_dry_run_on_a_read_only_store_without_the_columns_counts_and_leaves_it(tmp_path, wal):
    root, home = tmp_path / "root", tmp_path / "home"
    _legacy_store(root, wal=wal)
    _claude_transcript(home, root / "ws", "s-old")
    db = root / "stats.sqlite"
    db.chmod(0o444)
    before, sidecars = db.read_bytes(), _sidecars(root)
    got = stats.recount_tokens(root, home=home)
    assert db.read_bytes() == before
    assert got["missing_columns"] == ["counting_version", "earlier_input_toks",
                                      "earlier_output_toks"]
    assert got["counts"] == {"recounted": 1, "no_transcript": 1, "raced": 0}
    assert {r["session"]: r["new"] for r in got["rows"]} == {"s-old": [150, 15], "s-gone": None}
    if not wal:
        assert _sidecars(root) == sidecars
    with sqlite3.connect(db) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(tokens)")}
    assert "counting_version" not in columns


def test_dry_run_on_a_read_only_current_store_leaves_it_byte_identical(tmp_path):
    root, home = tmp_path / "root", tmp_path / "home"
    _tokens_store(root, home)
    with sqlite3.connect(root / "stats.sqlite") as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db = root / "stats.sqlite"
    db.chmod(0o444)
    before = db.read_bytes()
    got = stats.recount_tokens(root, home=home)
    assert db.read_bytes() == before
    assert got["missing_columns"] == []
    assert got["counts"] == {"recounted": 1, "no_transcript": 1, "raced": 0}


def test_dry_run_cannot_write_even_if_the_code_tried(tmp_path, monkeypatch):
    """The read-only open must say no, not merely be left unused."""
    root = tmp_path / "root"
    _legacy_store(root, wal=False)
    conn = stats._db_read_only(root)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("ALTER TABLE tokens ADD COLUMN counting_version INTEGER")
    finally:
        conn.close()


def test_apply_still_migrates_and_writes(tmp_path):
    root, home = tmp_path / "root", tmp_path / "home"
    _legacy_store(root, wal=False)
    _claude_transcript(home, root / "ws", "s-old")
    got = stats.recount_tokens(root, apply=True, home=home)
    assert got["counts"]["recounted"] == 1 and got["missing_columns"] == []
    assert _token_rows(root) == [("s-gone", 7, 7, None, None, None, 1.0),
                                 ("s-old", 150, 15, USAGE_COUNTING_VERSION, 250, 25, 1.0)]


def test_command_dry_run_names_missing_columns(tmp_path, capsys, monkeypatch):
    root, home = tmp_path / "root", tmp_path / "home"
    _legacy_store(root, wal=False)
    (root / "stats.sqlite").chmod(0o444)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert job_usage.main(["recount", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "columns missing: would add counting_version, earlier_input_toks" in out, out


# --- transcripts in more than one folder -------------------------------------

def _hold_link(home, hold, src):
    """A hard link of a transcript in a second, projects-shaped folder."""
    dest = hold / src.parent.name / src.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.hardlink_to(src)
    return dest


def _move_to_hold(hold, src):
    dest = hold / src.parent.name / src.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dest)
    return dest


def test_roots_default_to_the_projects_folder_and_read_the_setting(tmp_path, monkeypatch):
    home = tmp_path / "home"
    assert stats.claude_transcript_roots(home) == [home / ".claude" / "projects"]
    monkeypatch.setenv(stats.TRANSCRIPT_ROOTS_ENV, f"{tmp_path / 'a'}{os.pathsep}"
                                                     f"{tmp_path / 'b'}")
    assert stats.claude_transcript_roots(home) == [tmp_path / "a", tmp_path / "b"]
    assert stats.claude_transcript_roots(home, [tmp_path / "c"]) == [tmp_path / "c"]


def _two_root_cohort(tmp_path):
    """One job whose transcript is in both folders (a hard link), one whose
    transcript is only in the hold folder, one whose copy (not a link) is in both."""
    root, home, hold = tmp_path / "root", tmp_path / "home", tmp_path / "hold"
    projects = home / ".claude" / "projects"
    for name, sid in (("eph-task-111111", "s-both"), ("eph-task-222222", "s-held"),
                      ("eph-task-333333", "s-copy")):
        ws = tmp_path / "ws" / name
        path = _claude_transcript(home, ws, sid)
        if sid == "s-both":
            _hold_link(home, hold, path)
        elif sid == "s-held":
            _move_to_hold(hold, path)
        else:
            dest = hold / path.parent.name / path.name
            dest.parent.mkdir(parents=True)
            dest.write_bytes(path.read_bytes())
        eph.write(root, {"name": name, "harness": "claude", "workspace": str(ws),
                         "state": eph.DONE, "usage": _usage(275, sid),
                         "result": {"verdict": "done"}})
    return root, home, [projects, hold]


def test_ledger_counts_a_session_in_both_folders_once_and_finds_one_only_held(tmp_path):
    root, home, roots = _two_root_cohort(tmp_path)
    before = _ledger_bytes(root)
    got = job_usage.recount(root, home=home, state_base=tmp_path / "state", now=9.0,
                            transcript_roots=roots)
    assert _ledger_bytes(root) == before
    assert got["counts"]["recounted"] == 3 and got["counts"]["no_transcript"] == 0, got
    assert {r["name"]: r["new_total"] for r in got["records"]} == {
        "eph-task-111111": 165, "eph-task-222222": 165, "eph-task-333333": 165}
    # Without the hold folder the held job's transcript is gone.
    only = job_usage.recount(root, home=home, state_base=tmp_path / "state", now=9.0)
    assert {r["name"]: r["status"] for r in only["records"]}["eph-task-222222"] == "no_transcript"


def test_ledger_session_list_names_a_linked_session_once(tmp_path):
    root, home, roots = _two_root_cohort(tmp_path)
    rec = eph.read(root, "eph-task-111111")
    usage = job_usage.collect(rec, home=home, state_base=tmp_path / "state",
                              transcript_roots=roots)
    assert [s["id"] for s in usage["sessions"]] == ["s-both"]
    assert usage["totals"]["total_tokens"] == 165


def test_tokens_count_a_session_in_both_folders_once_and_find_one_only_held(tmp_path):
    root, home, hold = tmp_path / "root", tmp_path / "home", tmp_path / "hold"
    root.mkdir()
    conn = stats._db(root)
    conn.executemany(
        "INSERT INTO tokens(session, agent, input_toks, output_toks, updated) VALUES (?,?,?,?,?)",
        [("s-both", "kelly", 250, 25, 1.0), ("s-held", "kelly", 250, 25, 1.0)])
    conn.commit()
    conn.close()
    _hold_link(home, hold, _claude_transcript(home, root / "ws", "s-both"))
    _move_to_hold(hold, _claude_transcript(home, root / "ws2", "s-held"))
    roots = [home / ".claude" / "projects", hold]
    got = stats.recount_tokens(root, home=home, transcript_roots=roots)
    assert got["counts"] == {"recounted": 2, "no_transcript": 0, "raced": 0}
    assert {r["session"]: r["new"] for r in got["rows"]} == {"s-both": [150, 15],
                                                            "s-held": [150, 15]}
    alone = stats.recount_tokens(root, home=home)
    assert {r["session"]: r["status"] for r in alone["rows"]}["s-held"] == "no_transcript"


def test_command_reads_transcript_roots_from_the_flag(tmp_path, capsys, monkeypatch):
    root, home, roots = _two_root_cohort(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    argv = ["recount", "--root", str(root)]
    for r in roots:
        argv += ["--transcript-root", str(r)]
    assert job_usage.main(argv) == 0
    out = capsys.readouterr().out
    assert "eph-task-222222: recounted total 275 -> 165" in out, out
