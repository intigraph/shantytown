"""Current governed author/review routing through the normal admission path."""
from types import SimpleNamespace as NS

import pytest

from shantytown import cli, governor as gov, work_class
from shantytown.protocols import Agent
from test_work_class import world, put


@pytest.mark.parametrize("labels", [
    ["work:design"], ["work:important-quipu-code"], [], ["work:review"],
])
@pytest.mark.parametrize("target", ["coder", "writer"])
def test_current_rule_all_authors_and_codex_reviews(tmp_path, monkeypatch, labels, target):
    _, tracker, panes = world(tmp_path, monkeypatch)
    put(tracker, labels)
    before = tracker._path("job").read_bytes()
    result = cli.main(["--root", str(tmp_path), "--backend", "files",
                       "go", "job", target, "--dry-run"])
    assert (result == 0) is (target == "coder" or "work:review" not in labels)
    assert tracker._path("job").read_bytes() == before
    assert not panes.sent


@pytest.mark.parametrize("role", ["lead", "keeper", "worker", "administrator"])
def test_current_rule_all_roles_author_but_only_administrator_has_exemption(role):
    policy = gov.Policy(admit_class=True, class_exempt=("chief",))
    card = Agent("chief", role=role, harness="claude")
    verdict = work_class.for_card(gov.Verdict(reading=gov.Reading(source="none")), policy, card)
    refusal = verdict.admits(NS(id="job", priority=1, labels=["work:design"]), "chief")
    assert not refusal
    assert verdict.class_exempt == (("chief",) if role == "administrator" else ())
    if role == "administrator":
        from dataclasses import replace
        assert replace(verdict, frozen=True).admits(NS(id="job", priority=0), "chief")


@pytest.mark.parametrize("guard", ["plate", "hold"])
@pytest.mark.parametrize("target", ["writer", "coder"])
def test_author_admission_warns_on_capacity_but_keeps_operator_hold(tmp_path, monkeypatch, capsys, guard, target):
    _, tracker, panes = world(tmp_path, monkeypatch)
    put(tracker, ["work:important-quipu-code"])
    if guard == "plate":
        for index in range(10):
            tracker.create(f"Retained {index}", assignee=target)
    else:
        from shantytown import agent_hold
        agent_hold.hold(tmp_path, target, "operator", "private control")
    before = tracker._path("job").read_bytes()
    result = cli.main(["--root", str(tmp_path), "--backend", "files",
                       "go", "job", target, "--dry-run"])
    assert result == (0 if guard == "plate" else cli.REFUSED)
    if guard == "plate":
        warning = capsys.readouterr().err
        assert "plate full (10/10)" in warning
        assert "assignment continues" in warning
    assert tracker._path("job").read_bytes() == before
    assert not panes.sent
