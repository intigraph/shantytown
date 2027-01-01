"""A Claude job's uv cache lives in its own worktree, so it leaves with the job.

uv keys an editable install's environment by the project's path; every job's
worktree is a new path, so a shared cache grew by one environment per job.
"""
import os
import subprocess
import sys

import pytest

from shantytown import ephemeral
from shantytown.harness import get
from shantytown.protocols import Agent

JOB = "eph-task-0a1b2c"


@pytest.fixture
def launch(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    result = tmp_path / "seen"
    claude = bindir / "claude"
    claude.write_text(f"#!{sys.executable}\nimport os, pathlib\n"
                      "if os.environ.get('WRITE_CACHE'):\n"
                      "    cache = pathlib.Path(os.environ['UV_CACHE_DIR'])\n"
                      "    cache.mkdir(parents=True, exist_ok=True)\n"
                      "    (cache / 'marker').touch()\n"
                      f"pathlib.Path({str(result)!r}).write_text(os.environ.get('UV_CACHE_DIR', '<unset>'))\n")
    claude.chmod(0o700)
    rec = {"name": JOB, "workspace": str(workspace)}

    def run(name=JOB, job=rec, ambient=None, write_cache=False):
        monkeypatch.setattr(ephemeral, "read", lambda r, n: job if n == JOB else None)
        line = get("claude").launch(Agent(name, harness="claude", workspace=str(workspace)),
                                    str(tmp_path / "settings.json"), root)
        env = {"HOME": str(tmp_path), "PATH": str(bindir) + os.pathsep + os.defpath}
        if ambient:
            env["UV_CACHE_DIR"] = ambient
        if write_cache:
            env["WRITE_CACHE"] = "1"
        subprocess.run(["/bin/sh", "-c", line], check=True, env=env)
        return result.read_text()
    run.root, run.workspace = root, workspace
    return run


def test_a_job_runs_with_its_own_uv_cache_in_its_worktree(launch):
    expected = launch.workspace.absolute() / ".work" / "job-env" / "uv-cache"
    assert launch(ambient="/shared/uv") == str(expected)
    # Nothing is made at launch: a job that never runs uv leaves nothing behind.
    assert not (launch.workspace / ".work").exists()


def test_a_crew_agent_launch_is_unchanged(launch):
    assert launch(name="writer") == "<unset>"
    assert launch(name="writer", ambient="/shared/uv") == "/shared/uv"


def test_a_job_without_a_worktree_still_runs(launch):
    assert launch(job={"name": JOB}) == "<unset>"


def test_the_deployments_declared_uv_cache_wins(launch):
    (launch.root / "shantytown.toml").write_text('[env]\nUV_CACHE_DIR = "/operator/uv"\n')
    assert launch() == "/operator/uv"


@pytest.mark.parametrize("component", [".work", ".work/job-env", ".work/job-env/uv-cache"])
def test_launch_refuses_linked_uv_cache_component(launch, tmp_path, component):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = launch.workspace / component
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ephemeral.Refused, match="UV_CACHE_DIR.*symlink"):
        launch(write_cache=True)
    assert not list(outside.iterdir())
