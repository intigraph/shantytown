"""The entities-used block of a job's end report: parsed, stored on the job
record, warned about when missing, never refused."""
import pytest

from shantytown import entities_used as eu
from shantytown import ephemeral as eph

from test_ephemeral import NOW, _rec, store  # noqa: F401 - the store fixture


def _report(*lines, fence="```entities-used"):
    return "\n".join(["Did the work. PR #12 head abc.", "", fence, *lines, "```", "tail"])


def test_present_block_is_parsed_with_iri_and_local_name():
    got = eu.parse(_report("http://example.org/ontology/RulingA decided-by",
                           "<https://example.org/x#B> constrained-by",
                           "  aegis-qtrj.1   reused  "))
    assert got["state"] == "listed" and got["problems"] == []
    assert got["entities"] == [
        {"entity": "http://example.org/ontology/RulingA", "form": "iri", "role": "decided-by"},
        {"entity": "https://example.org/x#B", "form": "iri", "role": "constrained-by"},
        {"entity": "aegis-qtrj.1", "form": "name", "role": "reused"}]
    assert eu.warning(got) == ""


def test_explicit_none_is_an_empty_list_not_a_missing_block():
    got = eu.parse(_report("none"))
    assert got == {"state": "none", "entities": [], "problems": []}
    assert eu.warning(got) == ""


def test_missing_block_is_recorded_and_warned():
    got = eu.parse("Did the work, no block.\n```\ncode\n```")
    assert got["state"] == "missing" and got["entities"] == []
    assert "no ```entities-used block" in eu.warning(got)


@pytest.mark.parametrize("line, problem", [
    ("RulingA", "not '<entity> <role>'"),
    ("RulingA used", "is not one of"),
    ("the ruling decided-by extra", "not '<entity> <role>'"),
    ("ftp://example.org/x reused", "not an IRI or exact local name"),
    ("-bad reused", "not an IRI or exact local name"),
])
def test_malformed_lines_are_dropped_and_named(line, problem):
    got = eu.parse(_report("GoodOne corrected", line))
    assert got["state"] == "listed"
    assert got["entities"] == [{"entity": "GoodOne", "form": "name", "role": "corrected"}]
    assert any(problem in p for p in got["problems"])
    assert problem in eu.warning(got)


def test_a_block_with_only_malformed_lines_is_invalid():
    got = eu.parse(_report("just prose here"))
    assert got["state"] == "invalid" and got["entities"] == []
    assert "recorded as invalid" in eu.warning(got)


def test_none_mixed_with_entries_is_a_problem():
    got = eu.parse(_report("none", "GoodOne reused"))
    assert got["state"] == "listed" and "`none` must be the only line" in got["problems"]


def test_more_than_ten_keeps_the_first_ten():
    got = eu.parse(_report(*(f"Entity{i} reused" for i in range(13))))
    assert [e["entity"] for e in got["entities"]] == [f"Entity{i}" for i in range(10)]
    assert "13 entries; kept the first 10" in got["problems"]


def test_unclosed_and_repeated_blocks_are_named():
    unclosed = eu.parse("x\n```entities-used\nGoodOne reused\n")
    assert unclosed["entities"] and "not closed" in unclosed["problems"][0]
    twice = eu.parse(_report("A reused") + "\n" + _report("B reused"))
    assert [e["entity"] for e in twice["entities"]] == ["A"]
    assert "2 entities-used blocks" in twice["problems"][0]


def test_report_ending_stores_the_parsed_block_on_the_job_record(tmp_path):
    rec = _rec(tmp_path)
    eph.record_result(tmp_path, rec["name"], "done",
                      _report("http://example.org/R decided-by"), "report", NOW)
    stored = eph.read(tmp_path, rec["name"])["result"]["entities_used"]
    assert stored["state"] == "listed"
    assert stored["entities"][0]["entity"] == "http://example.org/R"


def test_report_without_block_is_stored_as_missing_not_refused(tmp_path):
    rec = _rec(tmp_path)
    eph.record_result(tmp_path, rec["name"], "done", "no block", "report", NOW)
    result = eph.read(tmp_path, rec["name"])["result"]
    assert result["verdict"] == "done" and result["entities_used"]["state"] == "missing"


def test_non_report_endings_store_no_block(tmp_path):
    rec = _rec(tmp_path)
    eph.record_result(tmp_path, rec["name"], "failed", "", "timeout", NOW)
    assert "entities_used" not in eph.read(tmp_path, rec["name"])["result"]


@pytest.mark.parametrize("job, briefed", [("task", True), ("review", True),
                                          ("triage", False), ("merge", False)])
def test_task_and_review_briefings_ask_for_the_block(tmp_path, job, briefed):
    extra = {"repo": "o/r", "pr": 7} if job in ("review", "merge", "triage") else {}
    rec = _rec(tmp_path, job=job, **extra)
    assert eu.briefed(rec) is briefed
    text = eph.prompt(rec)
    assert ("```entities-used" in text) is briefed
    if briefed:
        assert "decided-by | constrained-by | reused | corrected" in text
        assert "`none`" in text


def test_slim_task_briefing_asks_for_the_block_and_still_ends_with_the_report_line():
    from test_ephemeral_slim_task import REC
    text = eph.prompt(REC)
    assert "```entities-used" in text
    assert text.rstrip().endswith("say what is missing.")


@pytest.mark.parametrize("summary, warned, state", [
    ("ok, nothing more", True, "missing"),
    ("ok\n```entities-used\nnone\n```", False, "none"),
    ("ok\n```entities-used\nRulingA decided-by\nprose line here\n```", True, "listed"),
])
def test_cli_report_warns_but_accepts_and_stores(store, monkeypatch, capsys, summary, warned, state):
    from shantytown import cli
    from test_ephemeral import _st
    root, panes, _launched = store
    assert _st(root, "--ephemeral", "--job", "task", "--repo", "o/n", "--item", "it-1") == cli.OK
    (rec,) = eph.records(root)
    monkeypatch.setenv("SHANTY_AGENT", rec["name"])
    panes.verified_actor = rec["name"]
    monkeypatch.chdir(rec["workspace"])
    monkeypatch.setattr(eph, "detached_teardown", lambda root_, name: None)
    capsys.readouterr()
    assert _st(root, "--report", "--verdict", "done", "--summary", summary) in (cli.OK, cli.CANNOT_TELL)
    err = capsys.readouterr().err
    assert ("entities-used" in err and "warning:" in err) is warned
    result = eph.read(root, rec["name"])["result"]
    assert result["verdict"] == "done" and result["entities_used"]["state"] == state


@pytest.mark.parametrize("verdict, block, state", [
    ("approve", ["none"], "none"),
    ("request-changes", ["http://example.org/RulingA constrained-by"], "listed"),
])
def test_scoped_review_report_with_the_block_is_accepted_and_stored(store, monkeypatch, verdict, block, state):
    """A review_scope review read the briefed block as a malformed follow-up
    and refused the verdict; the block is now outside the scope format."""
    from shantytown import cli, review_scope
    from test_ephemeral import _attended_review, _st
    root, rec = _attended_review(store, monkeypatch)
    rec = eph.read(root, rec["name"])
    rec["review_scope"] = "Save data"
    eph.write(root, rec)
    monkeypatch.setattr(cli, "_spawn_post_review_comment", lambda *a, **k: ("", "posted"))
    monkeypatch.setattr(cli, "_spawn_request_changes", lambda *a, **k: ([], ""))
    heading = "APPROVE" if verdict == "approve" else "REQUEST CHANGES"
    inside = [] if verdict == "approve" else ["1. Data overwritten | lost work"]
    followup = "2. Rename the button | unrelated to saving"
    notes = ["CI unknown", followup, "Tier unknown"] if verdict == "approve" else [
        followup, "SKIPPED: deployment check", "CI unknown"]
    summary = "\n".join([heading, review_scope.IN, *inside, review_scope.OUT, *notes,
                         "```entities-used", *block, "```"])
    assert _st(root, "--report", "--verdict", verdict, "--head", "a" * 40,
               "--summary", summary) in (cli.OK, cli.CANNOT_TELL)
    result = eph.read(root, rec["name"])["result"]
    assert result["verdict"] == verdict and result["entities_used"]["state"] == state
    assert result["summary"].startswith(summary)
    assert review_scope.groups(summary) == (inside, [followup])


def test_strip_removes_only_the_block():
    text = "APPROVE\n```entities-used\nnone\n```\n```sh\nls\n```\ntail"
    assert eu.strip(text) == "APPROVE\n```sh\nls\n```\ntail"
    assert eu.strip("a\n```entities-used\nX reused") == "a"


def _briefed_summary(prose_len, block):
    return "x" * prose_len + "\n" + "\n".join(["```" + eu.FENCE, *block, "```"])


def test_brief_counts_the_block_within_the_mailbox_limit():
    """A protected job account's mailbox refuses a summary over 1500 chars,
    so a briefing that counted the block apart would cost the job its ending."""
    assert "does not count" not in eu.BRIEF
    assert "1500" in eu.BRIEF and "block included" in eu.BRIEF


def test_a_briefed_summary_with_a_full_block_passes_the_mailbox_and_a_longer_one_is_refused():
    from shantytown import job_mailbox
    from shantytown.actor_identity import IdentityError
    # Ten exact local names, as the briefing asks for, with prose filling the rest.
    block = [f"SomeRulingName{i:02d}20261224 {eu.ROLES[i % 4]}" for i in range(eu.LIMIT)]
    fixed = len(_briefed_summary(0, block))
    fits = _briefed_summary(1500 - fixed, block)
    assert len(fits) == 1500
    value = {"kind": "report", "verdict": "done", "summary": fits}
    assert job_mailbox.payload(value) is value
    assert eu.parse(fits)["state"] == "listed" and len(eu.parse(fits)["entities"]) == eu.LIMIT
    # Ten full IRIs leave the prose about 700 characters, still within the limit.
    iris = [f"http://example.org/ontology/mem/directive/crew/r{i}/20261225T001946Z reused"
            for i in range(eu.LIMIT)]
    assert len(_briefed_summary(0, iris)) < 1500
    too_long = _briefed_summary(1501 - fixed, block)
    with pytest.raises(IdentityError):
        job_mailbox.payload({"kind": "report", "verdict": "done", "summary": too_long})


@pytest.mark.parametrize("verdict, heading", [("approve", "APPROVE"),
                                              ("request-changes", "REQUEST CHANGES")])
def test_scoped_review_accepts_the_block_placed_first(verdict, heading):
    from shantytown import review_scope
    inside = [] if verdict == "approve" else ["1. Data overwritten | lost work"]
    summary = "\n".join(["```entities-used", "none", "```", heading, review_scope.IN,
                         *inside, review_scope.OUT])
    review_scope.validate(verdict, summary)
    # The heading is still checked: the other verdict disagrees with it.
    with pytest.raises(ValueError, match="heading disagrees"):
        review_scope.validate("request-changes" if verdict == "approve" else "approve", summary)


@pytest.mark.parametrize("job, summary, warned", [
    ("task", "own result", True),
    ("review", "own result\n```entities-used\nRulingA decided-by\nprose line here\n```", True),
    ("task", "own result\n```entities-used\nnone\n```", False),
    ("triage", "own result", False),
])
def test_protected_mailbox_report_prints_the_same_warning(tmp_path, monkeypatch, capsys,
                                                          job, summary, warned):
    """A protected job account's report returned after the mailbox submit and
    never printed the warning the unbound report path prints."""
    from types import SimpleNamespace
    from shantytown import cli, job_launch
    spec = {"principal": "eph-task-123abc", "root": str(tmp_path), "request": {"job": job}}
    monkeypatch.setattr(job_launch, "local_job", lambda: (spec, "a" * 64))
    calls = []
    monkeypatch.setattr(job_launch, "mailbox_call", lambda *a: calls.append(a))
    args = SimpleNamespace(report=True, root=tmp_path, verdict="done", dry_run=False,
                           summary=summary, summary_file=None)
    assert cli._cmd_spawn(args) == cli.OK
    assert calls and calls[0][3]["summary"] == summary
    err = capsys.readouterr().err
    assert ("warning:" in err and "entities-used" in err) is warned
    if warned:
        assert err.strip() == eu.warning(eu.parse(summary))


def _close(tmp_path, reason, dry_run=False):
    from argparse import Namespace
    from shantytown import work_item
    from shantytown.files import FilesTracker
    tracker = FilesTracker(tmp_path / "items")
    item = tracker.create("controlled fixture")
    body = tmp_path / "reason.txt"
    body.write_text(reason)
    result = work_item.command(Namespace(item=item.id, item_action="close", dry_run=dry_run,
                                         reason_file=body), tracker)
    return tracker.get(item.id), result


@pytest.mark.parametrize("reason, warned", [
    ("Measured 1 -> 0", "has no ```entities-used block"),
    ("Measured 1 -> 0\n```entities-used\njust prose here\n```", "recorded as invalid"),
    ("Measured 1 -> 0\n```entities-used\nRulingA reused\n```", ""),
    ("Measured 1 -> 0\n```entities-used\nnone\n```", ""),
])
def test_close_reason_is_parsed_and_warned_never_refused(tmp_path, capsys, reason, warned):
    item, result = _close(tmp_path, reason)
    assert result["result"] == "verified" and item.status == "closed"
    assert item.close_reason == reason
    err = capsys.readouterr().err
    if warned:
        assert "warning:" in err and "close reason" in err and warned in err
    else:
        assert "entities-used" not in err


def test_dry_run_close_does_not_warn(tmp_path, capsys):
    item, _ = _close(tmp_path, "no block", dry_run=True)
    assert item.status == "open"
    assert "entities-used" not in capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "Was publication recorded correctly?",
    "Long description\r\n" * 4000 + "Was publication recorded correctly?  \r\n",
    "```text\r\npublication recorded\r\n```\r\n",
    "publication recorded; details",
    "Publication recorded",
    "publication recorded\nMore text",
    "````\n```sample```\n```entities-used\nInternal reused\n```\n````",
    "~~~ `example`\n```sample```\n```entities-used\nInternal reused\n```\n~~~",
])
def test_public_text_preserves_authored_lines(text):
    assert eu.public_text(text) == text


def test_public_text_removes_block_after_inline_code():
    text = "```sample```\n```entities-used\nInternal reused\n```"
    assert eu.public_text(text) == "```sample```"


@pytest.mark.parametrize("closing", ["", "\n```"])
def test_public_text_removes_real_block_after_example(closing):
    example = "~~~\n```entities-used\n~~~"
    text = example + "\n```entities-used\nInternal reused" + closing
    assert eu.public_text(text) == example
    assert eu.strip(text) == "~~~"


@pytest.mark.parametrize("docs_only", [True, False])
def test_public_text_removes_generated_receipt(docs_only):
    from shantytown.publication_receipt import _delta_note
    delta = dict(tested_head="a" * 40, published_head="b" * 40, delta_commits=2,
                 docs_only=docs_only, delta_files=["example.md"])
    text = "Was publication recorded correctly?\r\npublication recorded" + _delta_note(delta)
    assert eu.public_text(text) == "Was publication recorded correctly?"
