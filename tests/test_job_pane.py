"""Job messages use local job identity and never fall through to crew mail."""
import pytest

from shantytown import cli, ephemeral as eph, session_process, tmux
from tests.test_ephemeral import _rec, store  # noqa: F401
from tests.test_ephemeral_spawn_roles import worker, _allow  # noqa: F401


PROCESS = {"pid": 4242, "start": 99, "boot": "0b7c1f3e-5a62-4d0e-9c1b-2f6f0a4d9e11"}
QUESTIONS = ["Do you want to proceed?", "Enter to select · ↑/↓ to navigate", "Choose\n❯ 1. Yes\n  2. No"]
RULE = "─" * 60


def claude_box(draft="", above="working"):
    """A Claude Code screen: output, then the framed input line and its footer."""
    return f"{above}\n{RULE}\n\x1b[39m❯\x1b[0m {draft}\n{RULE}\n  60% left"


def run(root, *args):
    return cli.main(["--root", str(root), *args])


def live(root, panes, screen=claude_box(), **kw):
    """A live job whose pane runs the process its record names."""
    name = _rec(root, state=eph.LIVE, **{session_process.FIELD: PROCESS}, **kw)["name"]
    panes.new_session("st-" + name)
    panes.processes["st-" + name] = PROCESS
    panes.screen = screen
    return name


@pytest.mark.parametrize("flags", [[], ["-d"]])
def test_live_job_once_and_log_without_card(store, capsys, flags):
    root, panes, _ = store
    name = live(root, panes, claude_box(above="working on tests"), name="rex-123abc")
    assert run(root, "inbox", *flags, name, "pause") == cli.OK
    assert "delivered to" in capsys.readouterr().out
    assert panes.sent == [("st-" + name, "[from boss] pause")]
    assert run(root, "agent", "log", name) == cli.OK
    assert panes.screen in capsys.readouterr().out


def test_ended_job_uses_only_ledger_even_if_pane_remains(store, capsys):
    root, panes, _ = store
    name = _rec(root, state=eph.DONE, ended_at=60,
                result={"verdict": "failed", "summary": "build failed"},
                exit_diagnostics={"last_lines": ["timed out"]})["name"]
    panes.new_session("st-" + name)
    panes.screen = "stale"
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "ended at 1970-01-01T00:01:00Z, result on it-1" in capsys.readouterr().err
    assert run(root, "agent", "log", name) == cli.OK
    out = capsys.readouterr().out
    assert "build failed" in out and "timed out" in out and "stale" not in out
    assert not panes.sent


def test_lifecycle_refusals(store, capsys):
    root, panes, _ = store
    name = "eph-task-abcdef"
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "unknown job" in capsys.readouterr().err
    assert run(root, "agent", "log", name) == cli.REFUSED
    rec = _rec(root, name=name, state=eph.LAUNCHING)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "launching" in capsys.readouterr().err
    eph.write(root, dict(rec, state=eph.LIVE))
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert "pane not found" in capsys.readouterr().err
    assert not panes.sent


def test_queue_authority_including_kind_and_enclosing_job(worker, monkeypatch):
    name = live(worker.root, worker.panes)
    args = worker.root, "inbox", name, "pause"
    _allow(worker.root, 'apply = ["worker"]\n')
    assert run(*args) == cli.REFUSED
    with (worker.root / "shantytown.toml").open("a") as stream:
        stream.write('jobs = ["worker"]\n')
    assert run(*args) == cli.OK
    monkeypatch.setattr(cli, "_spawn_inside", lambda *a, **kw: name)
    assert run(*args) == cli.REFUSED
    assert worker.panes.sent == [("st-" + name, "[from wkr] pause")]


@pytest.mark.parametrize("screen", [*QUESTIONS, "Ready to submit your answers?", ""])
def test_no_typing_on_unsafe_screen(store, screen):
    root, panes, _ = store
    name = live(root, panes, screen)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert not panes.sent


@pytest.mark.parametrize("body", ["a\nb", "a\rb", "\x1b", "[from another] pause"])
def test_no_multiline_controls_or_forged_sender(store, body):
    root, panes, _ = store
    name = live(root, panes)
    assert run(root, "inbox", name, body) == cli.REFUSED
    assert not panes.sent


def test_a_line_that_can_fold_into_a_label_is_refused_before_typing(store, capsys):
    root, panes, _ = store
    name = live(root, panes)
    room = tmux.JOB_LINE_MAX - len("[from boss] ")
    assert run(root, "inbox", name, "x" * (room + 1)) == cli.REFUSED
    assert "the limit is 1000" in capsys.readouterr().err
    assert not panes.sent
    assert run(root, "inbox", name, "x" * room) == cli.OK


def test_job_parent_cannot_borrow_an_administrator_identity(store, monkeypatch):
    from shantytown import job_caller
    root, panes, _ = store
    name = live(root, panes)
    monkeypatch.setattr(job_caller, "current", lambda **kw: name)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert not panes.sent


def no_proof(body):
    return None


def other_pane(body):
    import hashlib
    return tmux.SubmissionObserved("st-other", hashlib.sha256(body.encode()).hexdigest())


def other_text(body):
    import hashlib
    return tmux.SubmissionObserved("st-rex-123abc", hashlib.sha256(b"[from boss] other").hexdigest())


def unsigned_text(body):
    import hashlib
    return tmux.SubmissionObserved("st-rex-123abc", hashlib.sha256(b"pause").hexdigest())


@pytest.mark.parametrize("answer", [no_proof, other_pane, other_text, unsigned_text])
def test_without_proof_for_this_pane_and_line_it_is_unconfirmed(store, monkeypatch, capsys, answer):
    root, panes, _ = store
    name = live(root, panes, name="rex-123abc")
    monkeypatch.setattr(panes, "send", lambda pane, body, **kw: answer(body))
    assert run(root, "inbox", name, "pause") == cli.CANNOT_TELL
    got = capsys.readouterr()
    assert "UNCONFIRMED" in got.err and "delivered to" not in got.out


@pytest.mark.parametrize("args", [("inbox", "pause"), ("agent", "log")])
@pytest.mark.parametrize("recorded, running", [
    (PROCESS, dict(PROCESS, start=100)), (PROCESS, dict(PROCESS, pid=4243)),
    (PROCESS, None), (None, PROCESS), (None, None)])
def test_only_the_recorded_session_is_read_or_typed_into(store, capsys, args, recorded, running):
    root, panes, _ = store
    name = live(root, panes, "unrelated output")
    eph.write(root, dict(eph.read(root, name), **{session_process.FIELD: recorded}))
    panes.processes["st-" + name] = running
    argv = ("inbox", name, "pause") if args[0] == "inbox" else ("agent", "log", name)
    assert run(root, *argv) == cli.REFUSED
    got = capsys.readouterr()
    assert "recorded session" in got.err and "unrelated" not in got.out + got.err
    assert not panes.sent


def test_a_session_replaced_during_the_capture_is_not_shown(store, monkeypatch, capsys):
    root, panes, _ = store
    name = live(root, panes)

    def capture(pane, **kw):
        panes.processes[pane] = dict(PROCESS, start=100)
        return "unrelated output"
    monkeypatch.setattr(panes, "capture", capture)
    assert run(root, "agent", "log", name) == cli.REFUSED
    assert "unrelated" not in capsys.readouterr().out


def test_a_launching_job_has_no_log_yet(store, capsys):
    root, panes, _ = store
    name = live(root, panes, "unrelated output")
    eph.write(root, dict(eph.read(root, name), state=eph.LAUNCHING))
    assert run(root, "agent", "log", name) == cli.REFUSED
    got = capsys.readouterr()
    assert "is launching" in got.err and "unrelated" not in got.out


SECRET = "ghp_" + "a1B2" * 9


def test_the_log_masks_secrets(store, capsys):
    root, panes, _ = store
    name = live(root, panes, f"step one\nexport GH={SECRET}\nAuthorization: Bearer {SECRET}")
    assert run(root, "agent", "log", name) == cli.OK
    out = capsys.readouterr().out
    assert "step one" in out and "REDACTED" in out and SECRET not in out
    eph.write(root, dict(eph.read(root, name), state=eph.DONE, ended_at=60,
                         result={"verdict": "failed", "summary": "used " + SECRET},
                         exit_diagnostics={"last_lines": ["token " + SECRET]}))
    assert run(root, "agent", "log", name) == cli.OK
    out = capsys.readouterr().out
    assert "failed" in out and out.count("REDACTED") == 2 and SECRET not in out


# --- the real transport, its tmux calls recorded ------------------------------

def rail(monkeypatch, tmp_path, frames=None):
    """An idle or busy Codex job. Returns its panes, the tmux calls and the state
    a test changes to model what happens between two keys."""
    from test_delivery_custody import local, BUSY, OWNED, QUEUED
    # The input line is read twice before typing: at the start and before the first key.
    panes, calls = local(monkeypatch, tmp_path, frames or [BUSY] * 2 + [
        "Working (1s • esc to interrupt)\n" + OWNED])
    now = {"runs": True, "runtime": "fixture-runtime", "question": None}
    frame = panes.capture

    def capture(pane, **kw):
        # Codex takes the body out of the composer at the first key.
        taken = QUEUED if not frames and "Tab" in typed(calls) else None
        return now["question"] or taken or frame(pane, **kw)
    monkeypatch.setattr(panes, "capture", capture)
    monkeypatch.setattr(panes, "runs_process", lambda pane, process: now["runs"] and process == PROCESS)
    monkeypatch.setattr(panes, "runtime_identity", lambda pane: now["runtime"])
    return panes, calls, now


def typed(calls):
    """What reached the pane: the body (inside one framed command) and submit keys."""
    out = []
    for call in calls:
        if "send-keys" in call:
            out.append(call[call.index("-l") + 2] if "-l" in call else call[-1])
    return out


def states(root):
    from test_delivery_custody import records
    return [r["state"] for r in records(root)]


JOB_PANE = "st-rex-123abc"


@pytest.mark.parametrize("observed", [True, False])
def test_busy_job_attempts_one_verified_submission(monkeypatch, tmp_path, observed):
    import hashlib
    from test_codex_submission import BODY
    panes, calls, _ = rail(monkeypatch, tmp_path)
    if observed:
        proof = tmux.SubmissionObserved(JOB_PANE, hashlib.sha256(BODY.encode()).hexdigest())
        monkeypatch.setattr(panes, "_native_submission", lambda *a: proof)
        assert panes.send(JOB_PANE, BODY, job_line=PROCESS).matches(JOB_PANE, BODY)
        assert states(tmp_path) == ["delivered"]
    else:
        with pytest.raises(tmux.PaneSubmissionUnverified):
            panes.send(JOB_PANE, BODY, job_line=PROCESS)
        # Terminal: no later pass may type or submit a line reported as unconfirmed.
        assert states(tmp_path) == ["dequeued"]
    assert typed(calls) == [BODY, "Tab"]


CHANGES = [("question", q, "a question is open") for q in QUESTIONS] + [
    ("runs", False, "recorded job"), ("runtime", "other", "recorded job"), ("runtime", None, "recorded job")]


@pytest.mark.parametrize("what, value, why", CHANGES)
def test_a_change_during_the_runtime_checks_gets_no_key(monkeypatch, tmp_path, what, value, why):
    from test_codex_submission import BODY
    panes, calls, now = rail(monkeypatch, tmp_path)
    confirmed = panes._confirmed_codex

    def confirm(*a):
        now[what] = value           # after the first screen read, before the first key
        return confirmed(*a)
    monkeypatch.setattr(panes, "_confirmed_codex", confirm)
    with pytest.raises(tmux.PaneNotAgent, match=why) as caught:
        panes.send(JOB_PANE, BODY, job_line=PROCESS)
    assert not isinstance(caught.value, tmux.PaneSubmissionUnverified)
    assert typed(calls) == []


@pytest.mark.parametrize("what, value, why", CHANGES)
def test_a_change_after_typing_gets_no_submit_key(monkeypatch, tmp_path, what, value, why):
    from test_codex_submission import BODY
    panes, calls, now = rail(monkeypatch, tmp_path)
    look = tmux._JobLine.check_submit

    def changed(guard, text):       # the last step before the submit key
        now.update({what: value})
        return look(guard, text)
    monkeypatch.setattr(tmux._JobLine, "check_submit", changed)
    with pytest.raises(tmux.PaneNotAgent, match=why + ".*typed but not submitted") as caught:
        panes.send(JOB_PANE, BODY, job_line=PROCESS)
    assert not isinstance(caught.value, tmux.PaneSubmissionUnverified)
    assert typed(calls) == [BODY]
    assert states(tmp_path) == ["dequeued"]


@pytest.mark.parametrize("what, value, why", CHANGES)
def test_a_change_after_the_submit_key_gets_no_second_one(monkeypatch, tmp_path, what, value, why):
    """The first key may have landed, so this is unconfirmed and not a refusal."""
    from test_codex_submission import BODY, OWNED, READY
    panes, calls, now = rail(monkeypatch, tmp_path, [READY] * 2 + [OWNED] * 80)
    refuse = panes._refuse_in_mode

    def mode(pane, sent=0):
        if sent and "Enter" in typed(calls):
            now[what] = value
        return refuse(pane, sent=sent)
    monkeypatch.setattr(panes, "_refuse_in_mode", mode)
    with pytest.raises(tmux.PaneSubmissionUnverified, match=why):
        panes.send(JOB_PANE, BODY, job_line=PROCESS)
    assert typed(calls) == [BODY, "Enter"]


def test_activity_of_a_replacement_session_is_no_proof(monkeypatch, tmp_path):
    from test_codex_submission import BODY
    panes, calls, now = rail(monkeypatch, tmp_path)
    monkeypatch.setattr(panes, "_verify_codex_submission", lambda *a, **kw: now.update(runs=False))
    with pytest.raises(tmux.PaneSubmissionUnverified, match="changed"):
        panes.send(JOB_PANE, BODY, job_line=PROCESS)


@pytest.mark.parametrize("question", QUESTIONS)
@pytest.mark.parametrize("after, keys", [(0, 0), (1, 1), (2, 2)])
def test_claude_job_gets_no_key_once_a_question_opens(monkeypatch, question, after, keys):
    """A long line is typed in two writes; the question opens before any key."""
    from test_codex_submission import transport
    panes, calls = transport(monkeypatch, ["❯ "], foreground="claude")
    monkeypatch.setattr(panes, "capture", lambda *a, **kw:
                        question if len(typed(calls)) >= after and history else claude_box())
    history = []
    monkeypatch.setattr(panes, "_claude_history", lambda _: history.append(1) or "❯ ")
    monkeypatch.setattr(panes, "session_created", lambda _: 17.0)
    monkeypatch.setattr(panes, "runs_process", lambda *a: True)
    monkeypatch.setattr(panes, "runtime_identity", lambda _: "runtime")
    with pytest.raises(tmux.PaneNotAgent, match="a question is open"):
        panes.send(JOB_PANE, "x" * (tmux._SEND_CHUNK + 1), job_line=PROCESS)
    assert len(typed(calls)) == keys and "Enter" not in typed(calls)


def drawn(text, width=56):
    """Text as both harnesses draw it: wrapped at spaces and hyphens, long words
    cut, and every row after the first indented by two."""
    import textwrap
    rows = [row for line in text.split("\n") for row in textwrap.wrap(line, width) or [""]]
    return "\n  ".join(rows)


KINDS = ["claude", "codex", "codex with borders"]
SESSION, TURN = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-22222222222"


class Job:
    """An agent's input line in memory. Keys edit it, as they do in a real one, and
    every message it takes goes into a transcript that the real readers check."""

    def __init__(self, monkeypatch, root, kind):
        from types import SimpleNamespace
        self.kind, self.draft, self.question, self.turns, self.keys = kind, "", None, [], []
        self.opens = None           # a question that opens once the next line is typed
        self.person = None          # what a person does to the draft once the line is in
        self.late = None            # the same, between the last look and the submit key
        self.record = self.consumed
        self.panes = panes = tmux.Tmux()
        panes.delivery_root = root
        program = kind.split()[0]
        cmdline = self.transcript_files(monkeypatch, root, program)

        def key(argv, **kw):
            if "send-keys" in argv:
                self.press(argv)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        for name, value in {
                "capture": lambda *a, **kw: self.screen(), "foreground": lambda _: program,
                "_claude_history": lambda _: self.screen(), "session_created": lambda _: 17.0,
                "runs_process": lambda *a: True, "runtime_identity": lambda _: "runtime",
                "cmdline": lambda _: cmdline, "_refuse_in_mode": lambda *a, **kw: None}.items():
            monkeypatch.setattr(panes, name, value)
        monkeypatch.setattr(tmux, "_journal_send", lambda *_: None)
        monkeypatch.setattr(tmux.time, "sleep", lambda _: None)
        monkeypatch.setattr(tmux.subprocess, "run", key)

    def transcript_files(self, monkeypatch, root, program):
        import json
        from shantytown import stats
        name, workspace = JOB_PANE.removeprefix("st-"), str(root / "workspace")
        home = root / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr("shantytown.session_budget.current_session", lambda *a: SESSION)
        if program == "claude":
            self.transcript = home / ".claude/projects" / stats._claude_project_dir(workspace) / (SESSION + ".jsonl")
            header = {"type": "summary"}
        else:
            self.transcript = home / f"agent-{name}/sessions/2027/01/02/rollout-2027-01-02T00-00-00-{SESSION}.jsonl"
            header = {"type": "session_meta", "payload": {"id": SESSION, "cwd": workspace}}
        for path, value in {
                root / "crew" / (name + ".json"): {"pane": JOB_PANE, "workspace": workspace, "harness": program},
                root / "context_budget" / (name + ".json"): {
                    "payload": {"session_id": SESSION, "transcript_path": str(self.transcript)}},
                self.transcript: header}.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value) + "\n")
        return f"CODEX_HOME={home}/agent-{name} codex" if program == "codex" else "claude"

    def consumed(self, text):
        """The rows that the harness writes once the agent got this message."""
        turn = TURN + str(len(self.turns))
        if self.kind == "claude":
            return [dict(type="user", uuid=turn, message={"role": "user", "content": text})]
        return [dict(type="event_msg", payload=dict(type="task_started", turn_id=turn)),
                dict(type="event_msg", payload=dict(
                    type="item_completed", thread_id=SESSION, turn_id=turn,
                    item=dict(type="UserMessage", content=[dict(type="text", text=text)])))]

    def write(self, rows):
        import json
        from datetime import datetime, timezone
        with self.transcript.open("a") as stream:
            for row in rows:
                row = dict(dict(sessionId=SESSION, timestamp=datetime.now(timezone.utc).isoformat()), **row)
                stream.write(json.dumps(row) + "\n")

    def press(self, argv):
        assert not self.question, "a key reached an open question"
        self.keys.append(argv[-1])
        if "-l" in argv:            # also inside one framed command
            self.draft += "".join(argv[at + 2] for at, part in enumerate(argv) if part == "-l")
            self.question, self.opens = self.opens, None
            self.draft = self.person(self.draft) if self.person else self.draft
        elif argv[-1] == "C-u":
            self.draft = ""
        elif argv[-1] in ("Enter", "Tab"):
            self.draft = self.late(self.draft) if self.late else self.draft
            self.turns.append(self.draft)
            self.write(self.record(self.draft))
            self.draft = ""

    def screen(self):
        from test_codex_submission import FOOTER
        if self.question:
            return self.question
        if self.kind == "claude":
            # As tall as a real pane: a box that fills the screen could be scrolled.
            return claude_box(drawn(self.draft), above="\n" * 80 + "\n".join("❯ " + drawn(turn) for turn in self.turns))
        busy = "x" * 60 + "\n" + ("Working (1s • esc to interrupt)\n" if self.turns else "")
        sent = "".join(f"\x1b[1;2m›\x1b[0m {drawn(turn)}\n\n" for turn in self.turns)
        top, end = (RULE + "\n", "\n" + RULE) if "borders" in self.kind else ("", "\n")
        return f"{sent}{busy}{top}\x1b[1m›\x1b[0m {drawn(self.draft)}{end}\n{FOOTER}\n  ? for shortcuts"


LINE_A, LINE_B = "[from boss] pause", "[from boss] continue"


def refused_after_typing(monkeypatch, root, kind):
    """Line A is in the input line, refused; the question that stopped it is gone."""
    job = Job(monkeypatch, root, kind)
    job.opens = QUESTIONS[0]
    with pytest.raises(tmux.PaneNotAgent, match="typed but not submitted|before initial submission"):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert (job.draft, job.turns) == (LINE_A, [])
    job.question = None
    job.keys.clear()
    return job


@pytest.mark.parametrize("kind, line", [("claude", LINE_A)] + [(kind, LINE_B) for kind in KINDS])
def test_a_refused_line_is_not_submitted_with_the_next_one(monkeypatch, tmp_path, kind, line):
    job = refused_after_typing(monkeypatch, tmp_path, kind)
    with pytest.raises(tmux.PaneNotAgent, match="not delivered: the input line is not empty") as caught:
        job.panes.send(JOB_PANE, line, job_line=PROCESS)
    assert not isinstance(caught.value, tmux.PaneSubmissionUnverified)
    assert (job.keys, job.draft, job.turns) == ([], LINE_A, [])
    job.draft = ""                  # its owner cleared it: the next line arrives alone
    assert job.panes.send(JOB_PANE, line, job_line=PROCESS).matches(JOB_PANE, line)
    assert job.turns == [line]


@pytest.mark.parametrize("kind", KINDS[1:])
def test_a_codex_job_submits_the_same_refused_line_without_typing_it_again(monkeypatch, tmp_path, kind):
    job = refused_after_typing(monkeypatch, tmp_path, kind)
    assert job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS).matches(JOB_PANE, LINE_A)
    assert job.turns == [LINE_A] and job.keys == ["Enter"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("late", [False, True], ids=["before", "during the runtime checks"])
def test_a_draft_of_somebody_else_is_refused_and_kept(monkeypatch, tmp_path, kind, late):
    job = Job(monkeypatch, tmp_path, kind)
    job.draft = "" if late else "my draft"
    check = f"_confirmed_{kind.split()[0]}"
    confirmed = getattr(job.panes, check)

    def confirm(*a):
        job.draft = "my draft"
        return confirmed(*a)
    monkeypatch.setattr(job.panes, check, confirm)
    with pytest.raises(tmux.PaneNotAgent, match="not delivered: the input line is not empty") as caught:
        job.panes.send(JOB_PANE, LINE_B, job_line=PROCESS)
    assert not isinstance(caught.value, tmux.PaneSubmissionUnverified)
    assert (job.keys, job.draft, job.turns) == ([], "my draft", [])


# What a person can do to the box while the line goes in.
MIXED = {
    "draft before the line": lambda line: "my draft " + line,
    "draft after the line": lambda line: line + " my draft",
    "rows before the line": lambda line: "my draft\n" + line,
    "rows after the line": lambda line: line + "\nmy draft",
    "an empty first row": lambda line: "\n" + line,
    "a prompt glyph on a later row": lambda line: f"my draft\n❯ {line}",
    "the Codex glyph on a later row": lambda line: f"my draft\n› {line}",
    "one more letter": lambda line: line + "x",
    "one more space inside": lambda line: line.replace("] ", "]  "),
    "the line twice": lambda line: line + line,
    "a line break inside": lambda line: line.replace("] ", "]\n"),
    "a line break in a word": lambda line: line[:8] + "\n" + line[8:],
    "a row of lines after it": lambda line: line + "\n────",
    "a draft below a row of lines": lambda line: line + "\n────\nmy draft",
    "a draft below a long row of lines": lambda line: line + "\n" + "─" * 40 + "\nmy draft",
    "a part deleted": lambda line: line[:-1],
    "everything deleted": lambda line: "",
    "a paste label": lambda line: "[Pasted text #1 +3 lines]",
    "a paste label after it": lambda line: line + "[Pasted Content 1200 chars]",
}
LONG = ("[from boss] stop pushing to the repository until the queue is empty, then read "
        "/a/very/long/path/that/no/row/can/hold/because/it/is/much/wider/than/the/box/itself.txt "
        "and continue with the well-known follow-up work")


@pytest.mark.parametrize("line", [LINE_A, LONG], ids=["one row", "wrapped"])
@pytest.mark.parametrize("how", MIXED)
@pytest.mark.parametrize("kind", KINDS)
def test_a_box_that_holds_anything_else_is_not_submitted(monkeypatch, tmp_path, kind, how, line):
    """The reported case: a draft joined the line and st called both delivered."""
    job = Job(monkeypatch, tmp_path, kind)
    job.person = MIXED[how]
    with pytest.raises(tmux.PaneNotAgent) as caught:
        job.panes.send(JOB_PANE, line, job_line=PROCESS)
    assert "not submitted" in str(caught.value) or "before initial submission" in str(caught.value)
    assert job.turns == [] and not {"Enter", "Tab", "C-u", "C-e"} & set(job.keys)
    assert job.draft == MIXED[how](line)


# Rows that could be read as the end of the box, as the end of a message, or as chrome.
ROWS = ["", "  ", "─", "────", "─" * 40, "  " + "─" * 40, "━" * 40, "─" * 200, "❯", "❯ x", "› x", "> x", "!", "●  done",
        "gpt-6 high · /workspace", "GPT-6.1 Sol default · ~/x\n? for shortcuts", "? for shortcuts",
        "tab to queue message", "⚠ 1 warning · f2 to view", "60% left", "Working (1s • esc to interrupt)",
        "✶ Roosting… (1s)", "↳ x", "Messages to be submitted after next tool call\n  ↳ x", "[Pasted text #1 +3 lines]"]
DRAFTS = [draft for row in ROWS for draft in (
    "{}\n" + row, "{}\n" + row + "\nmy draft", "{}\n\n" + row + "\n\nmy draft", row + "\n{}",
    "my draft\n" + row + "\n{}", "my draft\n" + row + "\n{}\n" + row)]


@pytest.mark.parametrize("line", [LINE_A, LONG], ids=["one row", "wrapped"])
@pytest.mark.parametrize("moment", ["before typing", "after typing", "at the submit key"])
@pytest.mark.parametrize("kind", KINDS)
def test_no_draft_is_ever_sent_by_choice_or_called_delivered(monkeypatch, tmp_path, kind, moment, line):
    """For every draft: exactly the line, or not submitted, or UNCONFIRMED."""
    # This screen never changes by itself, so a few looks see all there is.
    for polls, few in (("_JOB_PROOF_LOOKS", 2), ("_CODEX_OBSERVE_POLLS", 2), ("_CODEX_TYPED_POLLS", 8)):
        monkeypatch.setattr(tmux, polls, few)
    for n, draft in enumerate(DRAFTS):
        job, mixed = Job(monkeypatch, tmp_path / str(n), kind), lambda text: draft.format(text)  # noqa: B023
        if moment == "before typing":
            job.draft = before = draft.format("")
        elif moment == "after typing":
            job.person = mixed
        else:
            job.late = mixed
        with pytest.raises(tmux.PaneNotAgent) as caught:
            job.panes.send(JOB_PANE, line, job_line=PROCESS)
        if moment == "at the submit key":
            assert isinstance(caught.value, tmux.PaneSubmissionUnverified), draft
            assert job.turns == [mixed(line)], draft
        elif moment == "after typing":
            # Older Codex pads the space below the text: empty rows cannot be seen there.
            unseen = kind == "codex" and not mixed("").strip()
            assert job.turns == [] or unseen and [turn.strip() for turn in job.turns] == [line], draft
        elif before.strip():
            assert (job.keys, job.draft, job.turns) == ([], before, []), draft
        else:
            assert job.turns == [], draft


@pytest.mark.parametrize("line", [LINE_A, LONG, LONG + " " + LONG[12:] * 2], ids=["one row", "wrapped", "two writes"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_line_alone_is_submitted_once_and_proven(monkeypatch, tmp_path, kind, line):
    job = Job(monkeypatch, tmp_path, kind)
    assert job.panes.send(JOB_PANE, line, job_line=PROCESS).matches(JOB_PANE, line)
    assert job.turns == [line]


def queued(text, reason="absorbed_mid_turn"):
    """What a busy Claude job writes for a message: queued, then taken or given back."""
    ids = dict(commandUuid=TURN + "8", deliveryId=TURN + "9")
    rows = [dict(type="queue-operation", operation="enqueue", content=text),
            dict(type="queue-operation", operation="remove", content=text, reason=reason, **ids)]
    return rows + [dict(type="attachment", renderedRole="system", attachment=dict(
        type="queued_command", prompt=text, commandMode="prompt", humanTurn=True, origin={"kind": "human"},
        source_uuid=ids["commandUuid"], delivery_id=ids["deliveryId"]))]


def test_a_busy_claude_job_proves_the_line_when_it_takes_it(monkeypatch, tmp_path):
    job = Job(monkeypatch, tmp_path, "claude")
    job.record = queued
    assert job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS).matches(JOB_PANE, LINE_A)


@pytest.mark.parametrize("kind, record", [
    *((kind, lambda text: []) for kind in KINDS),                           # taken, but nothing recorded
    ("claude", lambda text: queued(text)[:1]), ("claude", lambda text: queued(text, "popped")),
    ("claude", lambda text: [dict(type="user", uuid=TURN + "1", isSidechain=True,
                                  message={"role": "user", "content": text})])])
def test_a_line_that_only_the_screen_shows_is_unconfirmed(monkeypatch, tmp_path, kind, record):
    job = Job(monkeypatch, tmp_path, kind)
    job.record = record
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert job.turns == [LINE_A]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("damage", ["missing", "link", "another session", "garbage"])
def test_without_a_readable_transcript_it_is_unconfirmed(monkeypatch, tmp_path, kind, damage):
    job = Job(monkeypatch, tmp_path, kind)
    enter = job.record

    def record(text):
        rows = enter(text)
        if damage == "missing":
            job.transcript.unlink()
            job.transcript = tmp_path / "elsewhere"
        elif damage == "link":
            job.transcript.rename(tmp_path / "kept")
            job.transcript.symlink_to(tmp_path / "kept")
        elif damage == "another session":
            monkeypatch.setattr("shantytown.session_budget.current_session", lambda *a: TURN + "0")
        else:
            return [{"type": None}]
        return rows
    job.record = record
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert job.turns == [LINE_A]


@pytest.mark.parametrize("kind", KINDS)
def test_an_earlier_unconfirmed_copy_cannot_prove_the_next_one(monkeypatch, tmp_path, kind):
    """The first copy left the queue late, while a draft joined the second."""
    job, enter = Job(monkeypatch, tmp_path, kind), None
    enter, job.record = job.record, lambda text: []
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    job.late, job.record = MIXED["draft after the line"], lambda text: enter(LINE_A)
    with pytest.raises(tmux.PaneSubmissionUnverified, match="earlier copy"):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    job.late, job.record = None, enter
    assert job.panes.send(JOB_PANE, LINE_B, job_line=PROCESS).matches(JOB_PANE, LINE_B)


@pytest.mark.parametrize("kind", KINDS)
def test_a_message_from_before_this_send_is_no_proof(monkeypatch, tmp_path, kind):
    job = Job(monkeypatch, tmp_path, kind)
    job.write(job.consumed(LINE_A))
    job.record = lambda text: []
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)


def test_a_job_line_never_clears_text_that_st_typed_before(monkeypatch, tmp_path):
    """A person can type into the box between the look and the key that clears it."""
    from shantytown.delivery import Custody
    job = Job(monkeypatch, tmp_path, "codex")
    with Custody(tmp_path, JOB_PANE) as custody:
        custody.begin(LINE_A, 17.0, runtime="runtime")
        custody.finish("unknown")
    job.draft = LINE_A
    with pytest.raises(tmux.PaneNotAgent, match="the input line is not empty"):
        job.panes.send(JOB_PANE, LINE_B, job_line=PROCESS)
    assert (job.keys, job.draft) == ([], LINE_A)


def test_an_unreadable_pane_names_its_reason(store, monkeypatch, capsys):
    root, panes, _ = store
    name = live(root, panes)

    def unreadable(pane):
        raise OSError("no server running")
    monkeypatch.setattr(panes, "exists", unreadable)
    assert run(root, "inbox", name, "pause") == cli.CANNOT_TELL
    assert "no server running" in capsys.readouterr().err


def test_a_busy_pane_names_its_reason_and_gets_no_key(monkeypatch, tmp_path):
    from shantytown.delivery import Custody
    job = Job(monkeypatch, tmp_path, "claude")
    with Custody(tmp_path, JOB_PANE), pytest.raises(tmux.PaneNotAgent, match="another delivery owns this pane"):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert job.keys == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_box_drawn_late_is_waited_for(monkeypatch, tmp_path, kind):
    job = Job(monkeypatch, tmp_path, kind)
    now, looks = job.screen, []

    def screen():
        if not job.draft or job.turns:
            return now()
        looks.append(1)
        line = job.draft
        job.draft = line[:4 * len(looks)]       # the redraw is still arriving
        try:
            return now()
        finally:
            job.draft = line
    job.screen = screen
    assert job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS).matches(JOB_PANE, LINE_A)
    assert job.turns == [LINE_A] and len(looks) > 3


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("draft", ["\n", "\nmy draft", "my draft\n", "\n────\nmy draft"])
def test_a_draft_of_several_rows_gets_no_key(monkeypatch, tmp_path, kind, draft):
    if kind == "codex" and draft == "\n":
        pytest.skip("Codex pads the space above its footer: an empty row cannot be seen")
    job = Job(monkeypatch, tmp_path, kind)
    job.draft = draft
    with pytest.raises(tmux.PaneNotAgent, match="not delivered: the input line is not"):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert (job.keys, job.draft) == ([], draft)


def test_the_retry_key_needs_the_exact_line_too(monkeypatch, tmp_path):
    """Codex lost the first Enter; a draft joined before the second."""
    job = Job(monkeypatch, tmp_path, "codex")
    press = job.press

    def lost(argv):
        if argv[-1] == "Enter":
            job.keys.append("Enter")
            job.draft += " my draft"
        else:
            press(argv)
    job.press = lost
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert job.keys.count("Enter") == 1 and job.draft == LINE_A + " my draft"


def test_a_draft_that_joins_right_before_the_retry_key_gets_no_key(monkeypatch, tmp_path):
    job = Job(monkeypatch, tmp_path, "codex")
    press = job.press
    job.press = lambda argv: job.keys.append("Enter") if argv[-1] == "Enter" else press(argv)
    monkeypatch.setattr(job.panes, "_refuse_in_mode", lambda pane, sent=0: (
        "Enter" in job.keys and setattr(job, "draft", "my draft " + LINE_A)))
    with pytest.raises(tmux.PaneSubmissionUnverified):
        job.panes.send(JOB_PANE, LINE_A, job_line=PROCESS)
    assert job.keys.count("Enter") == 1 and job.draft == "my draft " + LINE_A


@pytest.mark.parametrize("screen", [
    f"● done\n\x1b[39m❯\x1b[0m {LINE_A}\n{RULE}\n  a panel covers the input line",
    claude_box(LINE_A) + f"\n{RULE}\n  more",                       # two possible ends
    claude_box(LINE_A).replace(f"\n{RULE}\n  60%", "\n  60%"),      # none
    claude_box(LINE_A).replace(f"{RULE}\n  60%", f"{RULE[:-9]}\n  60%"),
    claude_box(LINE_A).replace(f"{RULE}\n  60%", f"  {RULE[2:]}\n  60%"),
    claude_box(LINE_A + "\nnot indented"),
    claude_box("\n  ".join([LINE_A] + ["x"] * 30), above="\n" * 80),  # could be scrolled
])
def test_a_box_without_one_certain_end_is_not_readable(screen):
    assert tmux._job_box(screen, codex=False) is None
    assert not tmux._holds_exactly(screen, LINE_A, codex=False)


CODEX_LINE = f"\x1b[1m›\x1b[0m {LINE_A}"
CODEX_FOOT = "  gpt-6 high · /workspace"


@pytest.mark.parametrize("screen", [
    f"{CODEX_LINE}\n{CODEX_FOOT}\n  {CODEX_FOOT} · ? for shortcuts",  # one of the two was typed
    f"{CODEX_LINE}\n{CODEX_FOOT}\n  a footer that st does not know\n  ? for shortcuts",
    f"{CODEX_LINE}\n  a footer that st does not know\n  ? for shortcuts",
    f"{CODEX_LINE}\nnot indented\n{CODEX_FOOT}",
    f"{CODEX_LINE}\n{RULE}\n{CODEX_FOOT}",                           # no upper border
    f"{RULE}\n{CODEX_LINE}\n{CODEX_FOOT}",                           # no lower border
    f"{RULE}\n{CODEX_LINE}\n{RULE}\n  my draft\n{RULE}\n{CODEX_FOOT}",
])
def test_a_codex_box_without_one_certain_end_is_not_readable(screen):
    assert tmux._job_box(screen, codex=True) is None
    assert not tmux._holds_exactly(screen, LINE_A, codex=True)


def test_a_titled_upper_border_is_still_one_box():
    titled = claude_box(LINE_A).replace(RULE, "─── a title " + "─" * 48, 1)
    assert tmux._holds_exactly(titled, LINE_A, codex=False)


def test_codex_rows_recorded_from_a_real_box():
    from pathlib import Path
    screen = (Path(__file__).parent / "fixtures/codex_input/codex-0177-held-notice-warning-row.ansi").read_text()
    rows = tmux._job_box(screen, codex=True)[1]
    line = "\n".join(rows).replace("item-\n1", "item-1")
    assert line.startswith("[from st fleet tend] Cycle REFUSED")
    assert tmux._holds_exactly(screen, line, codex=True)
    for other in (line + " x", line[1:], line.replace("Landed", "landed"), line.replace("  Local", " Local")):
        assert not tmux._holds_exactly(screen, other, codex=True)
    # Codex marks a box that it scrolled; the hidden rows are not proof.
    clipped = (Path(__file__).parent / "fixtures/codex_input/codex-0177.3-held-startup.ansi").read_text()
    shown = "\n".join(tmux._job_box(clipped, codex=True)[1]).replace("↑", "")
    assert not tmux._holds_exactly(clipped, shown, codex=True)


GHOST = '\x1b[2mTry "fix the tests"\x1b[0m'


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_a_suggestion_or_an_unstyled_capture_is_not_the_line(kind):
    from test_codex_submission import FOOTER
    def box(draft):
        return claude_box(draft) if kind == "claude" else f"\x1b[1m›\x1b[0m {draft}\n\n{FOOTER}"
    holds = lambda screen: tmux._holds_exactly(screen, LINE_A, codex=kind == "codex")  # noqa: E731
    assert holds(box(LINE_A))
    assert not holds(box(f"\x1b[2m{LINE_A}\x1b[0m"))
    assert not holds(box(LINE_A + GHOST))
    assert not holds(box(LINE_A).replace("\x1b[39m", "").replace("\x1b[1m", "").replace("\x1b[0m", ""))
    assert not holds("")


@pytest.mark.parametrize("screen, why", [
    (claude_box("draft"), "empty"),
    (claude_box("\n  second row of a draft", above="\n" * 20), "empty"),
    (claude_box("[Pasted text #1 +3 lines]"), "empty"),
    (claude_box("typed " + GHOST), "empty"),
    ("working", "readable"),                                    # no input line at all
    ("working\n\x1b[39m❯\x1b[0m ", "readable"),                 # its frame is cut off
    (f"working\n{RULE}\n❯ text without attributes\n{RULE}", "readable"),
    (claude_box() + "\n  task" * 12, "readable"),               # too far up to prove the result
])
def test_an_input_line_not_proven_empty_gets_no_key(store, capsys, screen, why):
    root, panes, _ = store
    name = live(root, panes, screen)
    assert run(root, "inbox", name, "pause") == cli.REFUSED
    assert f"not delivered: the input line is not {why}" in capsys.readouterr().err
    assert not panes.sent


@pytest.mark.parametrize("screen", [claude_box(), claude_box(GHOST), claude_box(above="❯ earlier message")])
def test_an_empty_input_line_takes_the_line(store, screen):
    root, panes, _ = store
    name = live(root, panes, screen)
    assert run(root, "inbox", name, "pause") == cli.OK
    assert panes.sent == [("st-" + name, "[from boss] pause")]


def test_unrecognized_runtime_receives_no_keys(monkeypatch):
    from test_codex_submission import transport, READY
    panes, calls = transport(monkeypatch, [READY], foreground=None)
    monkeypatch.setattr(panes, "runtime_identity", lambda _: "runtime")
    monkeypatch.setattr(panes, "session_created", lambda _: 17.0)
    with pytest.raises(tmux.PaneNotAgent, match="cannot verify"):
        panes.send(JOB_PANE, "pause", job_line=PROCESS)
    assert not typed(calls)


@pytest.fixture
def server(tmp_path):
    import os
    import shutil
    import subprocess
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    # One socket per test: a server that is still exiting refuses the next session.
    socket = f"st-test-job-line-{os.getpid()}-{tmp_path.name}"
    yield tmux.Tmux(socket=socket)
    subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True)


def test_a_real_session_of_the_same_name_is_another_process(server):
    import subprocess
    session = "job-line"
    start = ["new-session", "-d", "-s", session, "sleep 60"]
    subprocess.run(server._cmd(*start), check=True)
    recorded = session_process.read(server.pane_pid(session))
    assert server.runs_process(session, recorded)
    assert not server.runs_process(session, None)
    assert not server.runs_process(session, {})
    # A second pane takes the keys and the captures: it is not the job.
    subprocess.run(server._cmd("split-window", "-t", session, "sleep 60"), check=True)
    assert not server.runs_process(session, recorded)
    subprocess.run(server._cmd("kill-session", "-t", session), check=True)
    assert not server.runs_process(session, recorded)
    subprocess.run(server._cmd(*start), check=True)
    assert not server.runs_process(session, recorded)


def test_real_tmux_types_the_framed_line_in_one_command(server, monkeypatch):
    """`;` separates tmux commands, also where it ends the body."""
    import subprocess
    import time
    session, body = "job-line", "-pause; then wait;"
    subprocess.run(server._cmd("new-session", "-d", "-s", session, "stty -echo; exec cat -v"), check=True)
    time.sleep(0.3)
    monkeypatch.setattr(server, "foreground", lambda _: "codex")
    monkeypatch.setattr(server, "runs_process", lambda *a: True)
    monkeypatch.setattr(server, "runtime_identity", lambda _: "runtime")
    from test_codex_submission import READY
    monkeypatch.setattr(server, "capture", lambda *a, **kw: READY)
    monkeypatch.setattr(tmux, "_codex_framed_body", lambda *a: True)
    monkeypatch.setattr(tmux, "_CODEX_TYPED_POLLS", 1)
    with pytest.raises(tmux.PaneSubmissionUnverified, match="typed Codex input not observed"):
        server.send(session, body, job_line=PROCESS)
    subprocess.run(server._cmd("send-keys", "-t", session, "Enter"), check=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        shown = subprocess.run(server._cmd("capture-pane", "-p", "-t", session),
                               capture_output=True, text=True).stdout
        if body in shown:
            break
        time.sleep(0.05)
    assert f"^[[200~{body}^[[201~" in shown
