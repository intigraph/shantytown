"""`st ops provision` over a host where jobs start and end during the walk.

The cards are listed once and then walked, about three seconds a card. A job
torn down in that window lost its folder before its turn, and the whole run
refused: every caller that needs a clean registration (memory apply) failed by
chance. An ended job is now skipped and named; a crew card, a live job and an
empty registration still refuse.
"""
import json
import shutil

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown.files import FilesRegistry
from shantytown.protocols import Agent
from test_cli_provision import rig, run  # noqa: F401

JOB = "eph-task-abcdef"


@pytest.fixture
def host(rig, tmp_path):  # noqa: F811
    """One crew member and one live job, each with its own folder."""
    root, ws, data = rig
    job_ws = tmp_path / "job-worktree"
    job_ws.mkdir()
    registry = FilesRegistry(root / "crew")
    registry.set(Agent(name="ada", workspace=str(ws), harness="claude"))
    registry.set(Agent(name=JOB, workspace=str(job_ws), harness="claude"))
    eph.write(root, {"name": JOB, "job": "task", "state": eph.LIVE, "harness": "claude",
                     "workspace": str(job_ws), "spawned_at": 1.0})
    return root, ws, job_ws


def tear_down(root, job_ws, *, state=eph.DONE):
    """What ephemeral.teardown leaves: no card, no folder, an ended record."""
    (root / "crew" / f"{JOB}.json").unlink(missing_ok=True)
    shutil.rmtree(job_ws)
    rec = eph.read(root, JOB)
    rec["state"] = state
    if state == eph.DONE:
        rec["torn_down_at"] = 2.0
    eph.write(root, rec)


def during_walk(monkeypatch, before, action):
    """Run `action` just before the card named `before` is provisioned."""
    real = cli.provision_ws

    def provision(card, *args, **kwargs):
        if card.name == before:
            action()
        return real(card, *args, **kwargs)
    monkeypatch.setattr(cli, "provision_ws", provision)


def during_listing(monkeypatch, action):
    """Run `action` after the cards are listed, before any folder is checked."""
    real = cli._default_settings

    def settings(*args, **kwargs):
        action()
        return real(*args, **kwargs)
    monkeypatch.setattr(cli, "_default_settings", settings)


@pytest.mark.parametrize("state", [eph.ENDING, eph.DONE])
def test_job_torn_down_during_the_walk_is_skipped_and_named(host, monkeypatch, capsys, state):
    root, ws, job_ws = host
    during_walk(monkeypatch, "ada", lambda: tear_down(root, job_ws, state=state))
    assert run(root) == 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert receipt["version"] == 1 and receipt["owner"] == "shantytown"
    assert [agent["name"] for agent in receipt["agents"]] == ["ada"]
    assert [skip["name"] for skip in receipt["skipped"]] == [JOB]
    assert "ended" in receipt["skipped"][0]["reason"]
    assert f"registration skipped for {JOB}" in output.err
    assert (ws / ".mcp.json").exists()
    assert not job_ws.exists()


def test_job_torn_down_before_the_folder_check_is_skipped_and_named(host, monkeypatch, capsys):
    root, ws, job_ws = host
    during_listing(monkeypatch, lambda: tear_down(root, job_ws))
    assert run(root) == 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert [agent["name"] for agent in receipt["agents"]] == ["ada"]
    assert [skip["name"] for skip in receipt["skipped"]] == [JOB]
    assert f"registration skipped for {JOB}" in output.err
    assert (ws / ".mcp.json").exists()


def test_job_whose_teardown_has_begun_is_not_written(host, monkeypatch, capsys):
    """Teardown marks the job ENDING before it removes the folder: nothing may
    write into a folder that is being removed."""
    root, ws, job_ws = host

    def ending():
        rec = eph.read(root, JOB)
        rec["state"] = eph.ENDING
        eph.write(root, rec)
    during_walk(monkeypatch, "ada", ending)
    assert run(root) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert [skip["name"] for skip in receipt["skipped"]] == [JOB]
    assert job_ws.is_dir() and not list(job_ws.iterdir())


def test_job_whose_teardown_begins_during_its_own_turn_is_skipped(host, monkeypatch, capsys):
    """The measured refusal: the record turned ENDING, folder still present,
    while provision was writing that job's kit; the job consent check then
    refused the whole run ("job consent does not match the launching job")."""
    root, ws, job_ws = host

    def ending():
        rec = eph.read(root, JOB)
        rec["state"] = eph.ENDING
        eph.write(root, rec)
    during_walk(monkeypatch, JOB, ending)
    assert run(root) == 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert [agent["name"] for agent in receipt["agents"]] == ["ada"]
    assert [skip["name"] for skip in receipt["skipped"]] == [JOB]
    assert f"registration skipped for {JOB}" in output.err
    assert job_ws.is_dir()


def test_refusal_reaches_stdout_json(host, monkeypatch, capsys):
    """Callers that keep only stdout still learn who refused and why."""
    root, ws, job_ws = host
    during_walk(monkeypatch, "ada", lambda: shutil.rmtree(job_ws))
    assert run(root) != 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert receipt["version"] == 1 and receipt["owner"] == "shantytown"
    assert "agents" not in receipt
    assert receipt["refused"]["name"] == JOB
    assert receipt["refused"]["reason"] in output.err


@pytest.mark.parametrize("state", [eph.LAUNCHING, eph.LIVE])
@pytest.mark.parametrize("when", ["listing", "walk"])
def test_running_job_without_its_folder_still_refuses(host, monkeypatch, capsys, state, when):
    root, ws, job_ws = host
    rec = eph.read(root, JOB)
    rec["state"] = state
    eph.write(root, rec)
    if when == "listing":
        during_listing(monkeypatch, lambda: shutil.rmtree(job_ws))
    else:
        during_walk(monkeypatch, "ada", lambda: shutil.rmtree(job_ws))
    assert run(root) != 0
    output = capsys.readouterr()
    assert "agents" not in json.loads(output.out)
    assert JOB in output.err and "registration refused" in output.err
    assert "workspace" in output.err and "skipped" not in output.err


def test_job_card_without_a_matching_record_still_refuses(host, monkeypatch, capsys):
    """An ended record for some other folder proves nothing about this card."""
    root, ws, job_ws = host
    rec = eph.read(root, JOB)
    rec.update(state=eph.DONE, workspace=str(job_ws.parent / "elsewhere"))
    eph.write(root, rec)
    during_walk(monkeypatch, "ada", lambda: shutil.rmtree(job_ws))
    assert run(root) != 0
    assert f"registration refused for {JOB}" in capsys.readouterr().err


@pytest.mark.parametrize("when", ["listing", "walk"])
def test_crew_card_without_its_folder_still_refuses(host, monkeypatch, capsys, when):
    root, ws, job_ws = host
    registry = FilesRegistry(root / "crew")
    crew_ws = job_ws.parent / "zed-workspace"
    crew_ws.mkdir()
    registry.set(Agent(name="zed", workspace=str(crew_ws), harness="claude"))
    if when == "listing":
        during_listing(monkeypatch, lambda: shutil.rmtree(crew_ws))
    else:
        during_walk(monkeypatch, "ada", lambda: shutil.rmtree(crew_ws))
    assert run(root) != 0
    output = capsys.readouterr()
    assert "agents" not in json.loads(output.out)
    assert "zed" in output.err and "registration refused" in output.err
    assert "workspace" in output.err and "skipped" not in output.err


@pytest.mark.parametrize("when", ["listing", "walk"])
def test_every_job_gone_and_no_crew_is_a_refusal(host, monkeypatch, capsys, when):
    root, ws, job_ws = host
    (root / "crew" / "ada.json").unlink()
    if when == "listing":
        during_listing(monkeypatch, lambda: tear_down(root, job_ws))
    else:
        real = cli.provision_ws

        def provision(card, *args, **kwargs):
            tear_down(root, job_ws)
            return real(card, *args, **kwargs)
        monkeypatch.setattr(cli, "provision_ws", provision)
    assert run(root) != 0
    output = capsys.readouterr()
    assert "agents" not in json.loads(output.out)
    assert f"registration skipped for {JOB}" in output.err
    assert "registration refused" in output.err


def test_a_job_named_alone_and_gone_is_a_refusal(host, monkeypatch, capsys):
    root, ws, job_ws = host
    during_listing(monkeypatch, lambda: tear_down(root, job_ws))
    assert run(root, JOB) != 0
    assert "registration refused" in capsys.readouterr().err


def test_instruction_report_names_a_job_skipped_at_the_folder_check(host, monkeypatch, capsys):
    """The report receipt is the only output some callers keep; a skip that
    reached stderr alone was silent to them."""
    root, ws, job_ws = host
    during_listing(monkeypatch, lambda: tear_down(root, job_ws))
    assert run(root, "--instruction-report") == 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert [agent["name"] for agent in receipt["agents"]] == ["ada"]
    assert [skip["name"] for skip in receipt["skipped"]] == [JOB]
    assert "ended" in receipt["skipped"][0]["reason"]
    assert f"registration skipped for {JOB}" in output.err


@pytest.mark.parametrize("crew", [True, False])
def test_refusal_at_the_folder_check_names_the_card(host, monkeypatch, capsys, crew):
    """refused.name carries the card, not only the prose reason."""
    root, ws, job_ws = host
    if crew:
        name, folder = "ada", ws
    else:
        name, folder = JOB, job_ws
    during_listing(monkeypatch, lambda: shutil.rmtree(folder))
    assert run(root) != 0
    output = capsys.readouterr()
    receipt = json.loads(output.out)
    assert "agents" not in receipt
    assert receipt["refused"]["name"] == name
    assert name in receipt["refused"]["reason"]
    assert f"registration refused for {name}" in output.err
