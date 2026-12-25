"""The usage recount: ledger records and stats tokens rows of the earlier
counting (a Claude message once per content block) recounted from their
transcripts. Dry run by default; --apply keeps the first totals apart."""
import io
import json
import sqlite3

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
