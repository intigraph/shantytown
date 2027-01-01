"""The launch card can already name the replacement while Claude still owns the pane."""
import json

import pytest

from shantytown import cli, claude_shells, codex_shells
from shantytown.runtime import ClaudeRuntime
from test_background_footer import pane, QUIET, SHELL
from test_cycle_codex_placeholder import Panes, screen
from test_cycle_fetch_timeout import world
from test_harness_running import CLAUDE_LINE


@pytest.mark.parametrize("line,footer,result,diagnostic", [
    (CLAUDE_LINE, QUIET, cli.OK, ""),
    (CLAUDE_LINE, SHELL, cli.REFUSED, "1 background shell running"),
    (CLAUDE_LINE, QUIET + "…", cli.CANNOT_TELL, "truncated footer"),
    (None, QUIET, cli.CANNOT_TELL, "unreadable"),
    (CLAUDE_LINE, "late", cli.REFUSED, "1 background shell(s) still running"),
], ids=["zero", "one", "unknown-count", "unknown-process", "late-shell"])
def test_waiter_during_switch(tmp_path, monkeypatch, capsys, line, footer, result, diagnostic):
    args, _, _, path, requests, actions = world(tmp_path, monkeypatch)
    path.write_text(json.dumps(dict(json.loads(path.read_text()), harness="codex")))
    requests.request("worker", "replace", no_in_place=True)
    panes = Panes(pane(QUIET if footer == "late" else footer))
    if footer == "late":
        def checkpoint(*args):
            panes.painted = pane(SHELL)
        monkeypatch.setattr(cli, "_write_resume_brief", checkpoint)
    panes.cmdline = lambda session: line
    monkeypatch.setattr(cli, "_panes", lambda a: panes)
    monkeypatch.setattr(cli, "_runtime", lambda *a: ClaudeRuntime(panes, lambda *a: None))
    monkeypatch.setattr(cli, "_foreign_session_refusal", lambda *a: "")
    monkeypatch.setattr(cli, "_capture_history_before_kill", lambda *a: None)
    monkeypatch.setattr(cli, "_launch", lambda a, card, *args, **kw:
                        actions.append(card.harness) or cli.OK)
    monkeypatch.setattr(codex_shells, "count", lambda *a: None)
    monkeypatch.setattr(claude_shells, "counter", lambda *a: lambda: None)
    ticks = iter([0, 0, cli.SELF_SERVE_TIMEOUT_S])
    rc = cli._serve_own_request(args, "worker", clock=lambda: next(ticks), sleep=lambda _: None)
    stderr = capsys.readouterr().err
    assert rc == result, stderr
    assert diagnostic in stderr
    assert actions == (["codex", "dispatch"] if result == cli.OK else [])
    assert ("worker" in requests.pending()) == (result != cli.OK)


@pytest.mark.parametrize("count,diagnostic", [(1, "1 background terminal"), (None, "zero is not visible")])
def test_running_codex_still_requires_native_zero(tmp_path, monkeypatch, count, diagnostic):
    from shantytown.protocols import Agent

    card = Agent(name="worker", role="worker", pane="p-worker", harness="claude")
    panes = Panes(screen())
    monkeypatch.setattr(codex_shells, "count", lambda *a: count)
    refusal = cli._automatic_cycle_refusal(
        card, card.pane, panes, ClaudeRuntime(panes, lambda *a: None), tmp_path,
        allow_shell_grace=True, advance_shell_grace=True)
    assert diagnostic in refusal
