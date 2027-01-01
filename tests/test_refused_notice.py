"""A lead was told DONE and had to open the report to learn that a step was refused
and left for them. Each test reads the notice as it is stored or sent."""
import json
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, refused_steps
from shantytown.events import FilesEvents
from test_ephemeral import NOW, _Card, _rec, _route, _st, _two_slots
from test_ephemeral import store  # noqa: F401 - fixture
from test_notice_bundle import world  # noqa: F401 - fixture
from test_read_only_task_jobs import TASK, live  # noqa: F401 - fixture

SECTION = "## REFUSED\n- git push origin main, by the permission check\n- sd update it-1"
LINE = "REFUSED: 2 entries, first: git push origin main, by the permission check"
UNREADABLE = "REFUSED: section cannot be read, see the result"
LONG = "All tests pass. " * 50


def _finish(root, summary, *, evidence=None, cause="report", verdict="done", up=(), wake=None, **fields):
    """The ending every report takes, and the detail of the one event it stores."""
    rec = _rec(root, **fields)
    events, comments = FilesEvents(root / "events"), []
    card_of, is_up = _route({"ellie": _Card("ellie", "lead")}, set(up))
    _, problems = eph.finish(
        root, rec["name"], verdict, summary, cause, persist_event=events.persist,
        comment=lambda item, body: comments.append(body), card_of=card_of, is_up=is_up, wake=wake,
        create_evidence=evidence and (lambda record, body: evidence), schedule_teardown=lambda name: None, now=NOW)
    assert problems == []
    details = [json.loads(path.read_text())["detail"] for path in (root / "events").glob("ev-*.json")]
    return SimpleNamespace(detail=details[0] if details else None, comments=comments)


@pytest.mark.parametrize("before", ["Fixed it.", LONG], ids=["short", "cut"])
def test_the_notice_ends_with_the_refused_steps(tmp_path, before):
    detail = _finish(tmp_path, f"{before}\n\n{SECTION}").detail
    assert detail.endswith("\n" + LINE) and len(detail) <= 600
    assert "DONE" in detail and before[:9] in detail


@pytest.mark.parametrize("evidence", ["it-1.1", "it-" + "9" * 380], ids=["usual", "longest-id"])
def test_the_short_form_has_the_line_and_keeps_its_evidence(tmp_path, evidence):
    got = _finish(tmp_path, f"{LONG}\n{SECTION}", evidence=evidence, repo="o/" + "n" * 90, pr=7,
                  publication={"repo": "o/" + "n" * 90, "pr": 7, "head": "a" * 40})
    assert got.detail.endswith(f" Evidence: {evidence}.\n{LINE}") and len(got.detail) <= 600
    # Other readers match the receipt on the item exactly: it stays as it was.
    [receipt] = got.comments
    assert receipt.endswith(f" Evidence: {evidence}.") and "REFUSED" not in receipt


@pytest.mark.parametrize("evidence", [None, "it-1.1"])
@pytest.mark.parametrize("summary", ["Fixed it.", "Fixed it.\nREFUSED: none", "Fixed it.\n## REFUSED\n\nnone",
                                     "Fixed it.\n## REFUSED\n## Tests\n95 passed"])
def test_none_adds_nothing(tmp_path, summary, evidence):
    detail = _finish(tmp_path, summary, evidence=evidence).detail
    assert "entr" not in detail and "cannot be read" not in detail
    if evidence:
        assert "REFUSED" not in detail


@pytest.mark.parametrize("evidence", [None, "it-1.1"])
def test_an_unreadable_section_is_said(tmp_path, evidence):
    detail = _finish(tmp_path, LONG + "\n## REFUSED\n```\ngit push\n```", evidence=evidence).detail
    assert detail.endswith("\n" + UNREADABLE) and len(detail) <= 600


def test_a_reader_that_breaks_is_unreadable_and_never_none(tmp_path, monkeypatch):
    def broken(summary):
        raise RuntimeError("no")
    monkeypatch.setattr(refused_steps, "_parse", broken)
    assert _finish(tmp_path, "Fixed it.").detail.endswith("\n" + UNREADABLE)


def test_lines_st_adds_to_the_report_are_no_steps(tmp_path, monkeypatch):
    from shantytown import publication_receipt
    monkeypatch.setattr(publication_receipt, "merge", lambda root, name: "publication recorded")
    assert _finish(tmp_path, "Done.\nREFUSED\ngit push").detail.endswith("\nREFUSED: 1 entry, first: git push")


def test_only_the_jobs_own_report_is_read(tmp_path):
    detail = _finish(tmp_path, "Refused: no free account", cause="launch refused", verdict="failed").detail
    assert "entry" not in detail


def test_a_cut_keeps_the_authorship_warning_the_evidence_and_the_line(tmp_path):
    from shantytown.job_evidence import AUTHOR_WARNING
    detail = _finish(tmp_path, SECTION, evidence="it-1.1", repo="o/" + "n" * 400, pr=7,
                     publication={"repo": "o/" + "n" * 400, "pr": 7, "head": "a" * 40,
                                  "authorship": "NOT recorded: no key"}).detail
    assert AUTHOR_WARNING in detail and detail.endswith(f" Evidence: it-1.1.\n{LINE}") and len(detail) <= 600


def test_a_lifecycle_result_that_falls_back_to_a_notice_has_it_too(tmp_path):
    rec = _rec(tmp_path, job="review", repo="o/n", pr=4)
    eph.record_result(tmp_path, rec["name"], "approve", f"{LONG}\n{SECTION}", "report", NOW)
    sent = []

    def broken(item, body):
        raise RuntimeError("tracker down")
    eph.notify(eph.read(tmp_path, rec["name"]), persist_event=lambda **kw: sent.append(kw["detail"]), comment=broken)
    assert len(sent) == 1 and sent[0].endswith("\n" + LINE) and len(sent[0]) <= 600


@pytest.mark.parametrize("evidence", [None, "it-1.1"])
def test_the_signed_wake_gives_the_number_and_no_word_of_the_job(tmp_path, evidence):
    woke = []
    _finish(tmp_path, f"Fixed it.\n{SECTION}", evidence=evidence, up={"ellie"}, spawned_by="ellie",
            wake=lambda name, text: woke.append(text) or True)
    assert len(woke) == 1 and woke[0].endswith(" REFUSED: 2 entries.") and "git push" not in woke[0]


@pytest.mark.parametrize("summary, line", [(SECTION, "(REFUSED: 2 entries)"), ("REFUSED: none", None),
                                           ("REFUSED by a hook", f"({UNREADABLE})")])
def test_the_notice_bundle_gives_the_number(world, monkeypatch, summary, line):  # noqa: F811
    from shantytown import notice_bundle
    lines = []
    monkeypatch.setattr(notice_bundle, "submit", lambda *args, **kw: lines.append(args[7]))
    rec = dict(name="job", job="task", item="task", repo="o/n", pr=4,
               result=dict(verdict="done", summary=summary, cause="report"))
    notice_bundle.result(world[0], None, world[1], "boss", rec, True)
    assert len(lines) == 1 and "git push" not in lines[0]
    assert lines[0].endswith(line) if line else "REFUSED" not in lines[0]


def test_an_unproven_alert_notice_gives_no_word_of_the_report(tmp_path, monkeypatch):
    from shantytown import job_evidence
    monkeypatch.setattr(job_evidence, "requires_alert_evidence", lambda rec: True)
    rec = _rec(tmp_path)
    eph.record_result(tmp_path, rec["name"], "done", SECTION, "report", NOW)
    sent = []
    eph.notify(eph.read(tmp_path, rec["name"]), persist_event=lambda **kw: sent.append(kw["detail"]),
               comment=lambda *a: None)
    assert sent == ["Result evidence UNKNOWN. Inspect the job ledger.\nREFUSED: 2 entries"]


@pytest.mark.parametrize("report, count, first", [
    ("REFUSED: git push, not retried.\nTests: 95 pass", 1, "git push, not retried."),
    ("Tests pass. REFUSED: git push", 1, "git push"),
    ("**REFUSED:** git push", 1, "git push"),
    ("REFUSED, not bypassed: git tag", 1, "git tag"),
    ("REFUSED (2):\n1. git push\n2. git tag\n\nTESTS: pass", 2, "git push"),
    ("### Refused steps\n* git push\n  by a hook\n* git tag\nTests:\n* 95 pass", 2, "git push"),
    ("REFUSED\n- git push\n\n- git tag\n\n## Next\n- merge", 2, "git push"),
    ("REFUSED: two steps:\n- git push\n- git tag", 2, "git push"),
    ("- REFUSED: git push\n- Tests: 95 pass", 1, "git push"),
    ("- REFUSED\n  - git push\n  - git tag\n- Tests", 2, "git push"),
    ("REFUSED: git push\n## More\nREFUSED: git tag", 2, "git push"),
    ("REFUSED with 400 by the proxy.\nREFUSED: git push", 1, "git push"),
    ("REFUSED\n**git push** was refused", 1, "**git push** was refused"),
    ("## REFUSED\n- none\n- git push", 1, "git push"),
    ("REFUSED: git \x1b[31mpush\u202e x", 1, "git [31mpush x"),
    ("REFUSED: " + "x" * 300, 1, "x" * 97 + "..."),
])
def test_the_heading_as_jobs_write_it(report, count, first):
    assert refused_steps.parse(report) == {"state": "listed", "count": count, "first": first}


@pytest.mark.parametrize("report", [
    "REFUSED: none.", "REFUSED: none. Tests pass.", "**REFUSED:** None", "REFUSED none", "REFUSED\n- none",
    "REFUSED: no steps were refused", "Fixed. REFUSED: none | Tests pass", "", "## REFUSED",
    # words in a report that are no heading
    "Publication REFUSED: no such remote.", "REFUSED=1 is the exit code.", "It emits X_REFUSED.",
    "REFUSED_X is the code.", "REFUSED/NOT_SENT is the answer.", "Refused commands are logged.",
    "The tool printed:\n```\nREFUSED: git push\n```\nas it should.",
])
def test_nothing_refused_and_mere_mentions(report):
    assert refused_steps.parse(report) is None


@pytest.mark.parametrize("report", [
    "REFUSED git push", "## REFUSED\n- \n-", "REFUSED: ...", "## REFUSED\n```\ngit push\n```",
    "Log:\n```\nsome output\n## REFUSED\n- git push", None, 7,
])
def test_an_unclear_section_is_unreadable(report):
    assert refused_steps.parse(report) == {"state": "unreadable"}


@pytest.mark.parametrize("unit", ["#", "- ", "REFUSED ", "REFUSED: a\n", "REFUSED\n- a\n", ". REFUSED", "**", "_", "1."])
def test_a_long_report_is_read_in_bounded_time(unit):
    start = time.process_time()
    refused_steps.parse(unit * (20000 // len(unit)))
    assert time.process_time() - start < 10


# --- the advice of a refused retry ----------------------------------------------

ORDER = "Run git merge origin/main."


def test_a_retry_of_a_read_only_job_is_told_what_a_retry_can_do(live, capsys):  # noqa: F811
    root, _panes, _typed = live
    _two_slots(root)
    assert _st(root, *TASK, "it-1", "--no-pr", "--read-only", "--summary", "Assess it.") == cli.OK
    (rec,) = eph.live(root)
    with eph.lock(root):        # a brief from before the check
        eph.write(root, dict(eph.read(root, rec["name"]), task_brief=ORDER))
    capsys.readouterr()
    assert _st(root, "--retry", rec["name"]) == cli.REFUSED
    err = capsys.readouterr().err
    assert "`git merge`" in err and "Spawn a fresh job" in err
    # Each of these is refused on a retry of this job.
    assert "--no-read-only" not in err and "Take the step out of the brief" not in err
    assert "without --read-only" not in err


def test_a_retry_made_read_only_may_drop_the_flag(live, capsys):  # noqa: F811
    root, _panes, _typed = live
    _two_slots(root)
    assert _st(root, *TASK, "it-1", "--no-pr", "--summary", ORDER) == cli.OK
    (rec,) = eph.live(root)
    assert _st(root, "--retry", rec["name"], "--read-only") == cli.REFUSED
    err = capsys.readouterr().err
    assert "retry without --read-only" in err and "--no-read-only" not in err
    eph.record_result(root, rec["name"], "failed", "", "timeout", time.time())
    eph.teardown(root, rec["name"], kill_session=lambda session: None)
    assert _st(root, "--retry", rec["name"]) == cli.OK      # the advice works
