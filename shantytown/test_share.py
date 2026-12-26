"""A job's share of the host for test runs: workers, and where pytest's temp goes.

Measured on a 10-core host with four job slots: two jobs each ran the whole suite with
`pytest -n auto`, xdist started one worker per core in each (20 workers, 34 pytest
processes), and the load average reached 129. ssh to the host stopped answering in time
and message delivery to agents there failed. Nothing in st set `-n auto`: agents typed it,
as CONTRIBUTING.md and CI do, and st's validation step ran their command unchanged.

xdist resolves `-n auto` through PYTEST_XDIST_AUTO_NUM_WORKERS, so st sets that to
max(1, cores // job slots) in every job's environment. A host with one job slot gets
nothing: the whole host is that job's share. `[ephemeral] test_workers`, when set, is a
lower cap from the deployment and wins over a larger share.

The same runs left 4.4 GiB under the user's temp root in `pytest-of-<user>`, outside every
worktree, so no job's teardown removed it. A job's pytest temp root goes in its own
private temp dir instead (PYTEST_DEBUG_TEMPROOT, see temp_root_env), and each validation
run gets a folder of its own there that the run removes.
"""
from __future__ import annotations

import os
from pathlib import Path

#: The xdist variable `-n auto` and `-n logical` read before counting cores.
WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"
#: pytest's own temp root override. Chosen over --basetemp: pytest empties a --basetemp
#: directory at the start of every run, so two runs in one job would delete each other's
#: files, while under a temp root each run still gets its own numbered `pytest-N`.
TEMPROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
#: Inside the job's private temp dir, which every job's teardown removes.
JOB_TEMP_LEAF = "pytest"


def cores() -> int:
    count = getattr(os, "process_cpu_count", os.cpu_count)()
    return max(1, count or 1)


def share(cores: int, slots: int, deployment: int = 0) -> int | None:
    """Workers one job may run: None means st sets nothing (one slot, no deployment cap)."""
    value = max(1, cores // slots) if slots > 1 else None
    if deployment > 0:
        value = deployment if value is None else min(value, deployment)
    return value


def for_policy(policy, slots: int | None = None) -> int | None:
    """The share under an [ephemeral] policy, `slots` being the effective pool size."""
    slots = getattr(policy, "max_agents", 0) if slots is None else slots
    return share(cores(), slots, getattr(policy, "test_workers", 0))


def _positive(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def lowest(*values) -> int | None:
    """The smallest positive cap among the values; None when none is one."""
    caps = [v for v in map(_positive, values) if v is not None]
    return min(caps) if caps else None


def workers_env(rec: dict) -> dict:
    workers = _positive(rec.get("test_workers"))
    return {WORKERS_ENV: str(workers)} if workers else {}


def job_temp_root(rec: dict) -> Path | None:
    from .ephemeral import job_tmpdir
    short = job_tmpdir(rec)
    return None if short is None else short / JOB_TEMP_LEAF


def temp_root_env(rec: dict) -> dict:
    """PYTEST_DEBUG_TEMPROOT in the job's private temp dir, created owner-only.

    Without it pytest writes to `<user temp>/pytest-of-<user>`, which outlives the job.
    The job's temp dir (ephemeral.job_tmpdir) is removed at every job's teardown.
    Not under the worktree: there a test's tmp_path has the job's own .git and
    pyproject.toml above it, so a nested pytest took the worktree as its rootdir and
    a git command in an uninitialised tmp_path would reach the job's repository.
    A temp dir st cannot vouch for gives {} rather than refusing the launch.
    """
    path = job_temp_root(rec)
    if path is None:
        return {}
    from .ephemeral import Refused, _private_dir_at, make_job_tmpdir
    try:
        make_job_tmpdir(rec)
        parent = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.close(_private_dir_at(parent, path.name))
        finally:
            os.close(parent)
    except (Refused, OSError):
        return {}
    return {TEMPROOT_ENV: str(path)}


def job_environment(rec: dict) -> dict:
    return {**workers_env(rec), **temp_root_env(rec)}


def in_job(environ=None) -> bool:
    environ = os.environ if environ is None else environ
    from .ephemeral import is_ephemeral_name
    return bool(environ.get("SHANTY_ROOT")) and is_ephemeral_name(environ.get("SHANTY_AGENT"))


def own_record(environ=None) -> dict | None:
    """This job's ledger record, read from inside the job; None outside one or unreadable."""
    environ = os.environ if environ is None else environ
    if not in_job(environ):
        return None
    try:
        from . import ephemeral
        return ephemeral.read(environ["SHANTY_ROOT"], environ["SHANTY_AGENT"])
    except Exception:
        return None


def validation_workers(environ=None, rec=None) -> int | None:
    """The cap for a validation run inside a job; None outside one.

    The record's share holds even when the job's environment drops or raises
    PYTEST_XDIST_AUTO_NUM_WORKERS; a smaller value there lowers it. Outside a job
    nothing is capped, so a run on an operator's own shell is unchanged. "Inside"
    is read from SHANTY_ROOT and SHANTY_AGENT, so a job that unsets either is not
    capped: this guards the default and the habit, it is not a sandbox.
    """
    environ = os.environ if environ is None else environ
    if not in_job(environ):
        return None
    rec = own_record(environ) if rec is None else rec
    return lowest((rec or {}).get("test_workers"), environ.get(WORKERS_ENV))
