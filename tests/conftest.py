"""Suite-wide guard: a test may not reach a REAL store.

WHY THIS EXISTS, measured 2026-07-20. `st mail -d` was changed to default to the
beads backend (dearing, qdal.2). tests/test_full_cycle.py drives the real CLI, so
it took the new default and wrote FOUR beads into a live store —
"mail: HANDOFF the epic", assigned to maldoon, indistinguishable from real work
from a crew member he has every reason to trust. They sat OPEN in his queue.

The fix to that test (pass `--backend files`) removes the instance. This removes
the CLASS, because the next storeward default will not announce itself.

WHAT WE ASSUMED AND DID NOT CHECK. The other nine `mail -d` tests looked
contained, and the reasoning was "they pass `--root <tmp>`". That reasoning is
WRONG, and it is worth stating plainly because it is what made the write
possible: **`--root` does not scope the beads backend at all.** BeadsTracker is
scoped only by `--repo` (bd's -C), defaulting to the CWD — the string "root"
does not appear in shantytown/beads.py even once. Those nine tests are contained
because they monkeypatch `cli._tracker`, which is INCIDENTAL, not designed. Any
new test that forgets to is a write to production.

"No beads appeared" and "the backend is sandboxed" are not the same finding.
This fixture is the difference: it makes the containment structural and LOUD,
so the answer stops depending on whoever writes the next test remembering.

OPT IN deliberately when a test really means to shell out to `bd`:

    @pytest.mark.real_store
    def test_the_beads_adapter_itself(...): ...

The guard sits on the SUBPROCESS, not on the constructor. Building a
BeadsTracker is harmless — two tests do it to assert `--backend beads` wires to
the right class, and they never touch a store. Running `bd` is the harm, so that
is where the line goes. A guard placed at construction would have forced those
two honest tests to claim an exemption they do not need, and an exemption that
is handed out for a non-reason is one nobody reads later.
"""
from __future__ import annotations

import itertools

import pytest
from pathlib import Path

from shantytown import beads as beads_mod


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_store: this test may shell out to `bd` against a real store.",
    )
    config.addinivalue_line(
        "markers",
        "linux_only(facility): skipped off Linux; name the Linux facility it needs.",
    )


def linux_only_skip(item, platform=None):
    """The skip reason for a linux_only test on this platform, else None.

    A Mac run had 270 red tests, most of them product code refusing a facility
    the Mac lacks (/proc, SO_PEERCRED, setpriv). A regression hid among them.
    The reason must name the facility, so a skip is never a bare "not Linux".
    """
    import sys
    marker = item.get_closest_marker("linux_only")
    if marker is None:
        return None
    facility = marker.args[0] if marker.args else marker.kwargs.get("facility")
    if not isinstance(facility, str) or not facility.strip():
        raise pytest.UsageError(f"{item.nodeid}: linux_only needs the facility it lacks")
    if (platform or sys.platform).startswith("linux"):
        return None
    return "Linux-only: " + facility


def pytest_runtest_setup(item):
    reason = linux_only_skip(item)
    if reason:
        pytest.skip(reason)


class FleetGuard:
    """Says when a test reaches the fleet of the host that runs the suite.

    A scratch test once called the real reaper: its state root was temporary, but
    the worktree folders were the host's own, and a branch was pushed. Fixtures
    point both at temporary folders. This is the check that they still do.
    """

    #: The audit events that read a folder or change a file, and which of their
    #: arguments are paths. The target of a symlink is only text.
    PATHS = {"open": (0,), "os.listdir": (0,), "os.scandir": (0,), "os.mkdir": (0,),
             "os.remove": (0,), "os.rmdir": (0,), "os.rename": (0, 1), "os.link": (0, 1),
             "os.symlink": (1,), "os.truncate": (0,), "os.chmod": (0,), "shutil.rmtree": (0,),
             "shutil.move": (0, 1)}
    #: Their last argument is the folder a relative path starts from, or -1.
    #: shutil.rmtree walks that way, so ".shanty" may name one in a temporary tree.
    AT = {"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.link", "os.symlink", "os.chmod",
          "shutil.rmtree"}

    def __init__(self, states, storage, parents, allowed):
        self.states = {str(p) for p in states}      # state roots
        self.storage = {str(p) for p in storage}    # folders that hold only worktrees
        self.parents = {str(p) for p in parents}    # folders that hold <repo>-wt containers
        self.allowed = {str(p) for p in allowed}    # the checkout under test
        self.fake_ssh = None
        self.armed = False
        self.touched = []

    @staticmethod
    def _under(path, roots):
        return any(path == root or path.startswith(root + "/") for root in roots)

    def real(self, path) -> bool:
        import os
        try:
            path = os.fsdecode(path)
            return self._protected(os.path.abspath(path)) or self._protected(os.path.realpath(path))
        except (TypeError, ValueError):
            return False                            # a descriptor, or no path at all

    def _protected(self, path):
        if self._under(path, self.states):
            return True
        if self._under(path, self.allowed):
            return False
        return self._under(path, self.storage) or any(
            path.startswith(root + "/") and path[len(root) + 1:].split("/")[0].endswith("-wt")
            for root in self.parents)

    def problem(self, event, args) -> str:
        import os
        if event in self.PATHS:
            paths = [args[i] for i in self.PATHS[event]]
            # os.open has no mode, and does not say which folder it starts from.
            if event in self.AT and args[-1] not in (None, -1) or event == "open" and args[1] is None:
                paths = [p for p in paths if isinstance(p, (str, bytes, os.PathLike)) and os.path.isabs(p)]
            hit = next((p for p in paths if self.real(p)), None)
            return f"{event} {os.fsdecode(hit)}" if hit is not None else ""
        if event != "subprocess.Popen":
            return ""
        _executable, argv, cwd, env = args
        argv = [argv] if isinstance(argv, (str, bytes)) else list(argv)
        words = [os.fsdecode(w) for w in argv if isinstance(w, (str, bytes, os.PathLike))]
        cwd = os.getcwd() if cwd is None else os.fsdecode(cwd)
        env = os.environ if env is None else env
        hit = next((w for w in (cwd, *words) if w.startswith("/") and self.real(w)), None)
        if hit is not None:
            return f"a command that names {hit}"
        if (words and os.path.basename(words[0]) == "git" and "push" in words
                and env.get("GIT_ALLOW_PROTOCOL") != "file"):
            if (self.fake_ssh and env.get("GIT_ALLOW_PROTOCOL") == "file:ssh"
                    and env.get("GIT_SSH_COMMAND") == self.fake_ssh):
                return ""
            return "git push without GIT_ALLOW_PROTOCOL=file, so it could reach a real remote"
        # A child st walks up from its working directory to find a state root.
        if (any("shantytown" in w or os.path.basename(w) == "st" for w in words[:3])
                and "--root" not in words and not env.get("SHANTY_ROOT")
                and any(self.real(d + "/.shanty") and os.path.isdir(d + "/.shanty")
                        for d in (cwd, *map(str, Path(cwd).parents)))):
            return "an st command that would find the host's own state root"
        return ""

    def __call__(self, event, args):
        if self.armed and (event in self.PATHS or event == "subprocess.Popen"):
            self.armed = False                      # looking must not report itself
            try:
                why = self.problem(event, args)
            finally:
                self.armed = True
            if why:
                # Recorded as well as raised: product code catches broad errors.
                self.touched.append(why)
                raise AssertionError("this test reached the host's real fleet: " + why)


def _host_fleet() -> FleetGuard:
    """Read where this host keeps its fleet, before any fixture hides it."""
    import os
    from shantytown import deployment, workspace, worktree_storage
    repo = Path(__file__).resolve().parent.parent

    def read(call, default):
        try:
            return call()
        except Exception:  # noqa: BLE001 - a broken deployment is still not ours to touch
            return default
    states = {p for p in (os.environ.get("SHANTY_ROOT"), read(deployment.read_pointer, None)) if p}
    states |= {d / ".shanty" for d in (repo, *repo.parents) if (d / ".shanty").is_dir()}
    states |= {Path(p).resolve() for p in states}
    storage = {p for p in (read(worktree_storage.configured_root, None),
                           os.environ.get("SHANTY_WORKTREE_ROOT")) if p}
    parents = {Path(os.environ.get("GT_ROOT", Path.home() / "gt")),
               Path(os.environ.get("WORKSPACE_ROOT", Path.home() / "workspace")),
               *read(workspace.checkout_roots, ())}
    return FleetGuard(states, storage, parents, {repo})


_FLEET = _host_fleet()


def pytest_sessionstart(session):
    import sys
    sys.addaudithook(_FLEET)


@pytest.fixture(autouse=True)
def _no_real_fleet(_guard_directories, _no_ambient_operator_env, monkeypatch):
    """The worktree folders are temporary, git reaches no network, and a test
    that still gets to the host's fleet fails, even when the code under test
    swallowed the error. `git` children inherit the protocol limit."""
    monkeypatch.setenv("GT_ROOT", str(_guard_directories["gt"]))
    monkeypatch.setenv("WORKSPACE_ROOT", str(_guard_directories["workspace"]))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    _FLEET.touched.clear()
    _FLEET.armed = True
    yield _FLEET
    _FLEET.armed = False
    touched, _FLEET.touched = _FLEET.touched, []
    if touched:
        pytest.fail("this test reached the host's real fleet: " + "; ".join(touched))


@pytest.fixture(autouse=True)
def _local_ssh_gate(request, monkeypatch, _no_real_fleet):
    """Git must reach the gate to test it. Only the gate backed by the local
    recorder may carry a push, even if another test enables the ssh protocol."""
    if (request.node.path.name != "test_job_ssh_gate.py" or request.node.originalname not in (
            "test_each_git_form_reaches_the_forge", "test_a_real_git_push_reaches_the_forge_through_the_gate")):
        return
    import shlex
    from shantytown import ephemeral, job_ssh
    box = request.getfixturevalue("box")
    assert job_ssh.real_ssh() == str(request.getfixturevalue("tmp_path") / "real-ssh")
    gate = ephemeral.write_claude_job_ssh(box.rec) / "ssh"
    monkeypatch.setattr(_no_real_fleet, "fake_ssh", shlex.quote(str(gate)))
    monkeypatch.setenv("GIT_SSH_COMMAND", _no_real_fleet.fake_ssh)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:ssh")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def dead_forge_transport(_no_real_fleet, monkeypatch):
    """For a test whose git remote names a forge. git refuses a forbidden protocol
    even for a fetch it can answer from local objects, so the protocols are
    allowed here and what carries them is dead. A push still fails the test."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file:https:ssh")
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.proxy")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "http://127.0.0.1:1")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session", autouse=True)
def _no_wait_for_the_disk():
    """A test's files need not survive a power cut, and no test can see whether they
    would. Each job record write syncs a file and its folder, so the serial suite
    spent minutes waiting for the runner's disk, and how many depended on the disk.
    A bad descriptor is still refused. Child processes keep the real call, and a
    test of the call itself patches it or watches a child."""
    import os
    patch = pytest.MonkeyPatch()
    patch.setattr(os, "fsync", lambda fd: os.fstat(fd) and None)
    yield
    patch.undo()


@pytest.fixture(scope="session", autouse=True)
def _no_wait_for_a_fixture_server():
    """`shutdown()` returns when the serving thread next looks, by default twice a
    second. Every test with a local server waited for that look, about half a second
    each on any runner. A caller that names its own interval keeps it."""
    import socketserver
    real = socketserver.BaseServer.serve_forever
    patch = pytest.MonkeyPatch()
    patch.setattr(socketserver.BaseServer, "serve_forever",
                  lambda self, poll_interval=0.01: real(self, poll_interval))
    yield
    patch.undo()


@pytest.fixture(scope="session", autouse=True)
def _no_translation_lookup():
    """The commands have no translations, but argparse looked for a file of them for
    every option of every parser a test built: tens of thousands of path lookups a
    minute. C ends that search at once, and keeps the messages of git in English."""
    patch = pytest.MonkeyPatch()
    patch.setenv("LANGUAGE", "C")
    yield
    patch.undo()


@pytest.fixture(scope="session", autouse=True)
def _nested_pytest_keeps_its_own_temp_root(tmp_path_factory):
    """A pytest that a test starts must not clean up after other runs.

    On exit pytest deletes all but the last three runs of its user. In the second of
    two suite runs, a small nested pytest was the fourth run, so the test that started
    it waited while it deleted the files of the whole first run. On a slow disk that
    took longer than the limit of one test, which ends the xdist worker with no more
    than "node down". Below this run's own folder there are no other runs to find."""
    patch = pytest.MonkeyPatch()
    # mktemp first: it settles this run's own folder before the variable changes.
    patch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path_factory.mktemp("nested-pytest")))
    yield
    patch.undo()


@pytest.fixture(scope="session", autouse=True)
def _interpreter_asked_once():
    """Rendering one settings file starts this interpreter about eight times to ask
    whether it can import the package. The answer is the same for the whole run, so
    it is asked once, here, before any test can patch what the question uses. Any
    other interpreter is still asked each time. Yields the real check, for its tests."""
    import sys
    from shantytown import runtime
    real, this = runtime._usable, sys.executable
    answer = real(this)
    patch = pytest.MonkeyPatch()
    patch.setattr(runtime, "_usable", lambda py: answer if py == this else real(py))
    yield real
    patch.undo()


@pytest.fixture(scope="session")
def one_commit_checkout(tmp_path_factory):
    """The checkout of `o/n` that the spawn fixtures copy: one empty commit, one
    remote. Building it takes three git processes, and two thousand tests need one.
    Copy it, never change it."""
    import subprocess
    src = tmp_path_factory.mktemp("one-commit") / "checkout"
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(src), "remote", "add", "origin",
                    "https://github.com/o/n.git"], check=True)
    for sample in (src / ".git" / "hooks").glob("*.sample"):
        sample.unlink()
    return src


@pytest.fixture(autouse=True)
def _not_inside_a_job(monkeypatch):
    """Jobs run this suite too, and there every cleanup test would be refused.
    The suite is contained by `_no_real_fleet` instead. Returns the real check."""
    from shantytown import job_caller
    real = job_caller.current
    monkeypatch.setattr(job_caller, "current", lambda **_kw: None)
    # What the runner's own parents look like must not add a line to a test's output.
    monkeypatch.setattr(job_caller, "unread_parent", lambda **_kw: "")
    return real


@pytest.fixture(autouse=True)
def _no_detached_self_cycle_waiter(monkeypatch):
    """`st agent cycle --self` starts a detached waiter (aegis-oj2z7m). A test
    must never leave a real background process polling its tmp root; a test of
    the waiter re-enables it and stubs the spawn."""
    monkeypatch.setenv("SHANTY_SELF_CYCLE_SERVE", "0")


@pytest.fixture(autouse=True)
def _no_detached_queue_waiter(monkeypatch):
    """A held queue leaves a detached waiter behind. A test must not start one
    against its tmp root; tests of the waiter call it directly or stub this."""
    from shantytown import queue_wake
    monkeypatch.setattr(queue_wake, "start", lambda root: None)


@pytest.fixture(autouse=True)
def _no_detached_queue_drain(monkeypatch):
    """A spawn that queues behind other tickets starts `st agent spawn --drain`
    as its own process. That process has none of the test's patches: it asked the
    empty tracker of a tmp root about the queued items, read "missing" and dropped
    the tickets, so a later assertion failed whenever it won the race. A test that
    stubs Popen still runs the real kick_drain; no other test starts a process."""
    import subprocess
    from shantytown import ephemeral
    popen, kick = subprocess.Popen, ephemeral.kick_drain
    monkeypatch.setattr(ephemeral, "kick_drain", lambda root, **kw: (
        subprocess.Popen is not popen and kick(root, **kw)))


@pytest.fixture(autouse=True)
def _no_host_verdict_signers(monkeypatch, tmp_path):
    """A real /etc pin file must not turn pool unit tests into live registry reads.
    Tests of signer custody install their own explicit fixture after this."""
    from shantytown import gate_verdict
    monkeypatch.setattr(gate_verdict, "TRUSTED_SIGNERS_PATH", tmp_path / "no-host-signers.json")
    # The verify single-flight lock is host-wide by design; a test must not
    # queue behind (or write metrics into) the operator's real state dir.
    monkeypatch.setattr(gate_verdict, "verify_state_dir", lambda: tmp_path / "verify-state")


@pytest.fixture(autouse=True)
def _no_sudo_probe(monkeypatch):
    """A job launch runs `sudo -n true` once per host. The suite
    must never run sudo on the machine that runs it; tests of the probe pass
    their own probe or restore this one."""
    from shantytown import ephemeral
    monkeypatch.setattr(ephemeral, "_probe_sudo", lambda: "unknown")


@pytest.fixture(autouse=True)
def _no_merge_queue_failures(monkeypatch):
    """Every arm now reads the PR's merge-queue removals first. The forge fakes
    across the suite answer any GraphQL call with the PR node alone, so the read
    would refuse every arm they model. Here the queue has failed nothing; tests
    of the count restore the real reader (tests/test_merge_queue_failure.py)."""
    from shantytown import pr_auto_merge
    monkeypatch.setattr(pr_auto_merge, "queue_failures", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _no_live_review_evidence(monkeypatch):
    """A reap pass reads the pull request of a lost review. A test that leaves one in its
    ledger must not ask the real forge or verdict store about it; tests of the evidence
    install a recorded forge of their own."""
    from shantytown import lost_review_evidence
    def refuse(*_args):
        raise RuntimeError("no forge in the test suite")
    monkeypatch.setattr(lost_review_evidence, "_api_for", refuse)
    monkeypatch.setattr(lost_review_evidence, "_signed_for", lambda _root: refuse)


@pytest.fixture(autouse=True)
def _fresh_metrics_prefix_notice(monkeypatch):
    """The prefix fallback is said once per process. Without a reset, whether a
    test's stderr carries the line would depend on which test ran first."""
    from shantytown import deployment_values, pr_title_fixed
    monkeypatch.setattr(deployment_values, "_prefix_notice_given", False)
    monkeypatch.setattr(deployment_values, "_deprecated_noticed", set())
    monkeypatch.setattr(pr_title_fixed, "_notice_given", False)


@pytest.fixture(autouse=True)
def _no_latched_push_refusal():
    """seeds_push_read latches a reader refusal for the process. One test's
    latch must not send a later test's reads straight to direct /query."""
    from shantytown import seeds_push_read
    seeds_push_read.reset()
    yield
    seeds_push_read.reset()


@pytest.fixture(autouse=True)
def _no_inbox_count_cache(monkeypatch, tmp_path):
    """`st inbox --count` caches per agent under the user cache dir (aegis-dnw).
    A test must never read a count another test, or the operator, left there;
    tests of the cache re-enable it against their own tmp dir."""
    monkeypatch.setenv("ST_INBOX_COUNT_TTL", "0")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))


@pytest.fixture(autouse=True)
def _no_ambient_operator_env(monkeypatch):
    """CI and an operator shell must start each test with the same defaults.

    Clearing a few known fields missed new fleet plumbing: an inherited graph
    endpoint made fifteen init tests consult a service outside their fixtures.
    Tests that exercise configuration set their own values after this fixture.
    Repeating the boundary per test also contains environment left by a prior
    test, rather than relying on file order or a clean process at suite start.
    """
    import os
    for name in tuple(os.environ):
        if name.startswith(("SHANTY_", "ST_")) or name in (
            "QUIPU_SERVER", "QUIPU_AGENT_CLASS", "QUIPU_HOOK_GROUP",
            "DESIRE_PATH_METRICS_PUSHGATEWAY", "DESIRE_PATH_METRICS_PASSWORD_FILE",
        ):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def _guard_directories(tmp_path_factory):
    """Keep fresh guard paths without scanning all earlier tests' directories.

    Numbered mktemp calls scan the session root on every allocation. Four
    autouse allocations per test made the serial suite's setup grow quadratically.
    mkdtemp reserves a unique private root without enumerating its siblings.
    """
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="guards-", dir=tmp_path_factory.getbasetemp()))
    paths = {}
    for name in ("no-camayoc", "xdg-isolated", "plate-outcomes", "steam-isolated", "gt", "workspace"):
        paths[name] = root / name
        paths[name].mkdir(mode=0o700)
    return paths


@pytest.fixture(autouse=True)
def _no_live_entity_linker(_no_ambient_operator_env, monkeypatch, _guard_directories):
    """No test may call the real entity linker (aegis-4hhqoe.12). It exists on
    the fleet host, so without this every `go` test would make a live Jev call
    and, with a token in reach, WRITE an inferred link to the production graph.
    The strip above removes SHANTY_*, which leaves the linker at its default
    (write), so it is switched off here and pointed at nothing. Tests of the
    linker opt back in with an injected runner."""
    monkeypatch.setenv("SHANTY_ENTITY_LINK", "off")
    # Ephemeral jobs start a Shuttle run (aegis-za4f.19.1) and the real CLI
    # appends to the operator's ~/.local/state/shuttle log. Off for the suite;
    # tests of the run itself pass a signer explicitly.
    monkeypatch.setenv("SHANTY_JOB_RUNS", "none")
    monkeypatch.setenv("CAMAYOC_SOURCE", str(_guard_directories["no-camayoc"]))


@pytest.fixture(autouse=True)
def _quiet_aliases(monkeypatch, _no_ambient_operator_env):
    """The suite drives many commands by their OLD top-level spelling (`main(
    ["cycle", ...])`), which is the aliased path and prints one notice line to
    stderr. Silence it here — a test asserting on stderr should see what the
    command wrote, not the deprecation. The alias tests in test_command_count.py
    delenv this to check the notice itself. os.environ, so subprocesses inherit."""
    monkeypatch.setenv("ST_QUIET_ALIASES", "1")


@pytest.fixture(autouse=True)
def _no_real_store(request, monkeypatch):
    """Make a `bd` invocation fail loudly inside the suite.

    Deliberately RAISES rather than returning a plausible-looking result: a stub
    that answered would let a test pass while asserting against a fake store it
    never meant to use — the same green-and-wrong shape the original failure
    had. The point is to be told, not to be smoothed over.
    """
    if "real_store" in request.keywords:
        return

    def _refuse(self, *args, **kw):
        tool = getattr(self, "_tool", "bd")
        raise AssertionError(
            f"a test shelled out to `{tool} {' '.join(map(str, args))[:60]}` — that "
            f"runs against whatever store the CWD resolves to, NOT the test's "
            f"--root (--root does not scope the beads backend; only --repo "
            f"does). This is how four phantom 'mail: HANDOFF the epic' beads "
            f"landed in a live queue. Fix: pass `--backend files` explicitly, "
            f"or monkeypatch cli._tracker. If you genuinely mean to reach bd, "
            f"mark the test @pytest.mark.real_store."
        )

    monkeypatch.setattr(beads_mod.BeadsTracker, "_bd", _refuse)
    # BrTracker overrides the legacy transport, so the bd guard cannot reach it.
    # The fake crew cycle closed nine real startup-inbox pointers through that
    # second door. Guard every transport; explicit scratch CLI integration tests
    # use the same real_store marker as the legacy adapter.
    from shantytown.br import BrTracker
    from shantytown.sd import SdTracker
    monkeypatch.setattr(BrTracker, "_bd", _refuse)
    monkeypatch.setattr(BrTracker, "_bd_in", _refuse)
    monkeypatch.setattr(SdTracker, "_bd_in", _refuse)
    monkeypatch.setattr(SdTracker, "prove_store", _refuse)



@pytest.fixture(autouse=True)
def _no_real_pointer(_guard_directories, monkeypatch):
    """No test may see the DEVELOPER'S deployment pointer.

    Same class as the guard above — a test reaching real state outside its
    tmp_path — and it was latent until somebody's box actually had one. The root
    resolver's last-but-one leg reads ~/.config/shantytown/root (honouring
    $XDG_CONFIG_HOME), so on a box with a pointer, every assertion about the
    cwd fallback answers with that operator's real store instead. Measured the
    moment one was written: test_default_root_falls_back_to_the_cwd went red on a
    change that had nothing to do with it.

    That is the worse direction of this bug, not the better one: the test asserts
    an absent-store path, so a pointer makes it PASS THROUGH a real deployment. It
    failed here only because the expected value is a tmp_path.

    Pointing $XDG_CONFIG_HOME at an empty tmp dir gives every test the same
    answer — "this box has no pointer" — whatever the developer's box is like. A
    test that means to exercise the pointer writes one under this same variable
    (test_socket_and_root.py does).
    """
    monkeypatch.setenv("XDG_CONFIG_HOME",
                       str(_guard_directories["xdg-isolated"]))


@pytest.fixture(autouse=True)
def _no_real_plate_outcomes(_guard_directories, monkeypatch):
    """Plate admission outcome lines (aegis-jve) never land in the developer's state dir."""
    from shantytown import plate_outcomes
    target = _guard_directories["plate-outcomes"] / plate_outcomes.FILENAME
    # The variable reaches child `st` processes; the patch covers this process.
    monkeypatch.setenv("SHANTYTOWN_PLATE_OUTCOMES", str(target))
    monkeypatch.setattr(plate_outcomes, "path", lambda: target)


@pytest.fixture(autouse=True)
def _no_real_steam_appinfo(_guard_directories, monkeypatch):
    """No gaming test may classify an AppId from the DEVELOPER'S Steam cache.

    The gaming probe reads ~/.steam/steam/appcache/appinfo.vdf to drop Steam
    tools (aegis-syw2fv). On a box with Steam installed, a fixture AppId that
    happens to be a real tool there would silently stop holding. A missing file
    answers "unknown" for every AppId, which is the pre-syw2fv behaviour; tests
    that exercise classification pass their own recorded file.
    """
    monkeypatch.setattr("shantytown.steam_appinfo.DEFAULT_PATH",
                        str(_guard_directories["steam-isolated"] / "appinfo.vdf"))


def _private_job_root():
    """Make a private parent for this run's job temp directories; return it held open.

    Between mkdir and open the name could be swapped, so what we opened must be
    ours, private and EMPTY. Anything else is refused and left exactly as it is.
    """
    import os, stat, tempfile
    path = tempfile.mkdtemp(prefix="stt-", dir="/tmp")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(fd):
        os.close(fd)
        raise RuntimeError(f"{path} is not the empty private directory just made; left alone")
    return Path(path), fd


def _remove_private_job_root(path, fd):
    """Empty the directory open at fd, then remove path if it is still that directory.

    Contents go through the descriptor, so a directory that replaced ours keeps
    its files. Nothing happens once path names anything else.
    """
    import os, shutil, stat
    try:
        if not os.path.samestat(os.fstat(fd), os.lstat(path)):
            return
        for name in os.listdir(fd):
            if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                shutil.rmtree(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        if os.path.samestat(os.fstat(fd), os.lstat(path)):
            os.rmdir(path)  # never removes a directory that holds anything
    except OSError:
        pass  # gone, or no longer ours to remove
    finally:
        os.close(fd)


@pytest.fixture(scope="session", autouse=True)
def _private_job_tmpdirs():
    """No test may use the real /tmp/stj-<hash> names.

    They are fixed under /tmp to keep sockets short, so tmp_path does not
    contain them. Tests that launched a job without tearing it down left 59,000
    on one host, next to the directories of live jobs. The suite gets its own
    short parent instead, so it never creates or removes a name a job could own.
    Yields the production values; `real_job_tmp` puts them back for one test.
    """
    import re
    from shantytown import ephemeral
    production = (ephemeral.JOB_TMP_PARENT, ephemeral._SANDBOX_ARG)
    root, fd = _private_job_root()
    patch = pytest.MonkeyPatch()
    patch.setattr(ephemeral, "JOB_TMP_PARENT", root)
    patch.setattr(ephemeral, "_SANDBOX_ARG", re.compile(
        production[1].pattern.replace('"/tmp/stj-', '"' + re.escape(str(root)) + "/stj-")))
    try:
        yield production
    finally:
        patch.undo()
        _remove_private_job_root(root, fd)


@pytest.fixture
def real_job_tmp(_private_job_tmpdirs, monkeypatch):
    """The production path and allowlist. For checks on names only: create nothing."""
    from shantytown import ephemeral
    parent, allowlist = _private_job_tmpdirs
    monkeypatch.setattr(ephemeral, "JOB_TMP_PARENT", parent)
    monkeypatch.setattr(ephemeral, "_SANDBOX_ARG", allowlist)


@pytest.fixture(autouse=True)
def _no_ambient_store_root(monkeypatch):
    """No test may see the operator's $SHANTY_ROOT — the OTHER leg of the same
    resolver, and the one that was still open.

    `_no_real_pointer` above closes the resolver's last-but-one leg. `resolve_root`
    has four, and the ENV leg sits second, ahead of both the walk-up and the
    pointer:

        --root  ->  $SHANTY_ROOT  ->  walk up for .shanty  ->  pointer  ->  cwd

    So isolating the pointer while leaving $SHANTY_ROOT alone guards the leg that
    is usually empty and leaves the leg that is usually SET. Every crew agent in
    this deployment runs with SHANTY_ROOT exported at the live store, which means
    every agent's local `pytest` had a real deployment one env var away.

    MEASURED, and it is why this exists rather than being a tidy-up (aegis-k7j6u).
    Two tests in test_inbox.py drove the CLI in a SUBPROCESS with no `--root`,
    copying os.environ. They passed for every developer and failed on every CI run
    from the day CI was created — ~20 consecutive red runs on main — because CI has
    no SHANTY_ROOT and no store, so the CLI refused on stderr while the helper read
    stdout, and the assertion compared against ''.

    The first diagnosis of that blamed the pointer file. It was wrong, and it was
    wrong in the way this fixture is about: the repro cleared HOME *and*
    SHANTY_ROOT in one command and credited HOME. Varying one at a time:

        ambient env             -> pass
        SHANTY_ROOT cleared     -> FAIL     <- the cause
        HOME cleared            -> pass     <- the pointer was never it

    Deleting rather than repointing: a test that means to exercise the env leg sets
    it itself (test_socket_and_root.py does, via monkeypatch, which runs after this
    fixture and therefore wins). An absent variable gives every box the same answer
    — "nothing in the environment names a store" — which is CI's answer, and the
    whole point is that a local green should mean what a CI green means.
    """
    monkeypatch.delenv("SHANTY_ROOT", raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_agent(monkeypatch):
    """No test may inherit the RUNNER'S identity. Third instance of the class
    above, and it had already bitten (aegis-5vxmz).

    `st inbox` began signing messages with `$SHANTY_AGENT` (eb26be0). The
    launcher exports that variable into every crew agent's session, so from that
    commit five tests asserted on a message body whose content depended on WHO
    RAN THE SUITE:

        assert sent == [("%1", "go read st-1")]        # what CI sees
        assert sent == [("%1", "[from tim] go read st-1")]   # what a crew agent sees

    Measured 2026-08-04 on origin/main: green in CI and on a developer laptop,
    five red for every one of ~10 crew agents on this host. That is the worst
    orientation for a failure — the people most likely to be editing this code
    are the only ones who see it, and they see it as damage they just caused. It
    cost one investigation to establish it was neither.

    Deleting rather than pinning to a fixed name: absent is the state that makes
    an attribution test's CONTROL meaningful ("an unattributable send stays
    bare"), and a test that wants a sender says so — monkeypatch.setenv in the
    test body runs after this fixture and wins.
    """
    monkeypatch.delenv("SHANTY_AGENT", raising=False)
    # The pane marker is part of the same inherited launch environment.  Leaving
    # it ambient makes an otherwise isolated test claim it is running in the
    # developer's real pane, and identity verification then reaches real tmux.
    monkeypatch.delenv("TMUX_PANE", raising=False)


def _runtime_parent(value):
    """Refuse an absent, shared or foreign native runtime directory."""
    import os, stat
    if not value:
        raise RuntimeError("XDG_RUNTIME_DIR is required for isolated socket fixtures")
    parent = Path(value)
    if (not parent.is_absolute() or parent.is_symlink() or not parent.is_dir()
            or parent.resolve() != parent
            or parent.stat().st_uid != os.getuid()
            or stat.S_IMODE(parent.stat().st_mode) != 0o700):
        raise RuntimeError("socket fixture runtime parent must be owned and mode 0700")
    return parent


def _private_runtime_parent(value, short_root="/tmp"):
    """Return (parent, owned) for the session's socket fixtures.

    A set XDG_RUNTIME_DIR must still pass `_runtime_parent`: a shared or foreign
    directory is refused, not worked around. An UNSET one is the normal state on
    macOS, which has no per-user runtime directory, and there every test in the
    suite errored in this fixture before running. In its place the suite makes a
    private 0700 directory of its own under a short root and removes it at the
    end (`owned` is True). The root is /tmp, not TMPDIR: macOS's
    /var/folders/.../T/ is long enough that the socket paths below it pass the
    104-byte sun_path limit.
    """
    import os, tempfile
    if value:
        return _runtime_parent(value), False
    root = os.path.realpath(short_root)
    return _runtime_parent(tempfile.mkdtemp(prefix="stx", dir=root)), True


@pytest.fixture(scope="session")
def _xdg_runtime_base():
    """Use an empty private child of the validated native runtime directory.

    Socket fixtures need a short path while remaining separate from live cards.
    Without a native runtime directory the parent is a private one this session
    makes and removes; no production temporary root is shared.
    """
    import os, shutil, tempfile
    parent, owned = _private_runtime_parent(os.environ.get("XDG_RUNTIME_DIR"))
    if owned:
        # The parent is already private to this session, so a second random
        # level only costs bytes: with it, codex control sockets under
        # /private/tmp reached 105-107 bytes and the harness refused them.
        base = parent / "s"
        base.mkdir(mode=0o700)
    else:
        base = Path(tempfile.mkdtemp(prefix="stx", dir=parent))
    try:
        yield base
    finally:
        shutil.rmtree(parent if owned else base)


_XDG_SEQ = itertools.count()


@pytest.fixture(autouse=True)
def _no_ambient_runtime_dir(_xdg_runtime_base, monkeypatch):
    """No test may see the RUNNER'S LIVE CODEX CARDS. Fifth instance of the class
    this file already guards four times, and the one that actually took the suite
    down.

    Per-card codex state lives under `$XDG_RUNTIME_DIR/shantytown/codex/<agent>`,
    and `codex_daemon.inspect()` reads it. tend/governor/auth_dead fixtures use
    REAL crew names — `ellie`, `ian` — so on a host where those agents are down
    with a stale `app-server-startup.lock`, the inspector answers
    `codex-daemon-wedged` about a card the test never created, and the verdict
    under assertion changes.

    MEASURED 2026-09-11 (aegis-hx9oos), and the arms are the whole diagnosis:

        real $XDG_RUNTIME_DIR    18 failed, 202 passed
        empty $XDG_RUNTIME_DIR  220 passed, 0 failed

    Same commit, same tree, same command. Nothing about the code under test
    differs between those two runs.

    It is not flakiness and it is not a regression: it is DETERMINISTIC given host
    state, which is why it crept. Earlier the same evening only two tests failed;
    the count reached eighteen as more codex agents went down and accumulated
    locks — six of six cards by the time it was diagnosed. A suite whose red count
    tracks how many agents are currently down is not a gate, and bisecting it
    finds nothing, because no commit introduced it.

    Pointing at an empty tmp dir rather than deleting the variable: absent makes
    the code fall back to `~/.cache`, which is also the runner's and reintroduces
    the leak by a different road. A test that means to exercise a real card writes
    one under this same variable — monkeypatch.setenv in the test body runs after
    this fixture and wins, which is how test_codex_harness.py already works.
    """
    import tempfile
    parent = _runtime_parent(str(_xdg_runtime_base.parent))
    d = _xdg_runtime_base / f"r{next(_XDG_SEQ)}"
    d.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(d))
    # These launch fixtures previously nested a second long directory below
    # TMPDIR. Keep their empty contexts short, private and automatically removed.
    original = tempfile.TemporaryDirectory
    def private_runtime(*args, **kwargs):
        if (not args and kwargs.get("dir") is None
                and kwargs.get("prefix") in {"st-rc-", "group-env-", "model-env-"}):
            kwargs = dict(kwargs, prefix="r", dir=_runtime_parent(str(parent)))
        return original(*args, **kwargs)
    monkeypatch.setattr(tempfile, "TemporaryDirectory", private_runtime)


@pytest.fixture(autouse=True)
def _no_ambient_checkout(monkeypatch):
    """No test's Stop-hook shape may depend on WHICH FILES EXIST in a sibling
    checkout. Fourth instance of the class above, caught before it bit.

    The transcript archiver (aegis-xfmon3) is emitted only when
    `selfcheck.canonical_source()` resolves AND the capture script is present
    there. That is right for production — a hook with a guessed path is worse
    than no hook — but it makes the emitted Stop list a function of the
    filesystem. Measured while writing it: seven tests asserting exact stop-hook
    counts were GREEN on the branch and RED the moment the same code was run with
    the canonical source pointing somewhere the script existed. Nothing about the
    code under test differs between those two runs.

    That is the worst shape a suite can have — it would have passed review,
    passed CI, and then gone red for everyone at once on the deploy that
    installed the script, looking like the deploy broke something. The failure
    would arrive detached from its cause by however long the merge took.

    Pinning to None rather than deleting $SHANTY_CANONICAL_SOURCE: deleting the
    variable is not enough, because canonical_source() falls back to `git
    worktree list` on the running package's own checkout and would resolve
    anyway. Absent is also the state that makes the archiver tests' CONTROL
    meaningful ("no checkout -> no hook, and the role's own machinery is
    untouched"); a test that wants the archiver emitted says so by patching
    runtime.canonical_source itself, which runs after this fixture and wins.
    """
    from shantytown import runtime
    monkeypatch.delenv("SHANTY_CANONICAL_SOURCE", raising=False)
    monkeypatch.setattr(runtime, "canonical_source", lambda *a, **k: None)


@pytest.fixture
def beadsless_tmp(tmp_path):
    """A directory with NO `.beads` in ANY ancestor.

    Two tests assert that store resolution walking upward finds nothing and
    returns None rather than guessing. Both resolvers deliberately walk past the
    git boundary all the way up (feed_check.bd_cwd says why: the rig root lives
    ABOVE the admin's clone). So "nothing above it" is a property of the
    FILESYSTEM, and `tmp_path` does not provide it.

    MEASURED 2026-09-02: on this host pytest's basetemp sits under $HOME, and
    $HOME has a `.beads`. Both tests therefore failed for every crew agent while
    passing in CI — and they failed as a confident assertion about the resolver
    (it printed the resolved HOME path where None was expected) rather than as
    "your TMPDIR has a store above it". `TMPDIR=/tmp` made them pass, which is
    the whole diagnosis.

    This is the same class conftest already guards three times over: a test whose
    verdict depends on the runner's ambient environment. It is the nastiest
    variant, because the ambient thing is the TEMP DIRECTORY that pytest itself
    chose, so nothing in the test looks environmental.

    Rather than pin TMPDIR globally — which would change every other test's
    environment to fix two — this hands back a base that is verified clean, and
    SKIPS with the reason if the host can offer none. A skip that names the cause
    beats a red that misattributes it to the code under test.
    """
    import tempfile

    def _clean(p):
        p = Path(p).resolve()
        return not any((anc / ".beads").exists() for anc in (p, *p.parents))

    if _clean(tmp_path):
        return tmp_path
    for base in ("/tmp", "/var/tmp"):
        if not Path(base).is_dir():
            continue
        cand = Path(tempfile.mkdtemp(prefix="shantytown-beadsless-", dir=base))
        if _clean(cand):
            return cand
    pytest.skip(
        "no writable base without a .beads ancestor on this host — this test "
        "asserts upward store resolution finds NOTHING, which the filesystem "
        "must actually provide (aegis-rig9vu)")


@pytest.fixture
def codex_process_namespace(tmp_path, monkeypatch):
    """Inspect only test-owned processes; CI has unreadable same-UID daemons.

    Keep real /proc data for our own process so open-file custody still runs.
    Tests may add their children without depending on unrelated runner processes.
    """
    import functools
    import os
    from shantytown import ephemeral_codex_retention as retention

    proc = tmp_path / 'proc'
    proc.mkdir()
    (proc / str(os.getpid())).symlink_to(Path('/proc') / str(os.getpid()))
    monkeypatch.setattr(retention, 'readers', functools.partial(retention.readers, proc))
    return proc


@pytest.fixture(autouse=True)
def _no_host_job_worktree_inventory(monkeypatch):
    """A temporary job ledger must never sweep the operator's real job trees.

    Inventory tests explicitly restore the scanner against fixture roots.
    """
    from shantytown import ephemeral_worktrees
    scanner = ephemeral_worktrees.inventory
    monkeypatch.setattr(ephemeral_worktrees, 'inventory', lambda: iter(()))
    return scanner


@pytest.fixture
def full_gaming_hold():
    """Exercise the opt-in launch refusal without changing other detector defaults."""
    from shantytown import gaming

    def hold(root):
        root.mkdir(parents=True, exist_ok=True)
        with (root / 'shantytown.toml').open('a') as stream:
            stream.write('\n[[quiet_time.detector]]\nname="gaming"\nkind="steam"\neffect="full"\n')
        gaming.manual(root)

    return hold


@pytest.fixture(autouse=True)
def _neutral_operator_policy(monkeypatch):
    """Tests see the neutral [operator] defaults, never this host's deployment
    config. A test that needs another policy sets its own."""
    from shantytown import config, operator_policy
    monkeypatch.setattr(operator_policy, '_load', lambda root=None: (config.OperatorPolicy(), None))


@pytest.fixture
def harness_home(tmp_path, monkeypatch):
    """Keep settings emission away from operator logins and real CLIs."""
    import shutil
    home = tmp_path / "home"
    binaries = home / "bin"
    binaries.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for name in ("CODEX_HOME", "OPENAI_API_KEY", "CODEX_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (binaries / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(binaries))
    for name in ("claude", "codex", "opencode", "agy"):
        path = binaries / name
        path.write_text("#!/bin/sh\nexit 99\n")
        path.chmod(0o700)
    return binaries


@pytest.fixture
def profile_state(tmp_path, monkeypatch):
    """Keep synthetic credentials in an isolated, non-checkout state tree."""
    from pathlib import Path

    # Some sandboxes mount empty .git directories above pytest's temp root.
    # Keep every marker inside the fixture visible to the real profile policy.
    ancestors = {parent / ".git" for parent in tmp_path.resolve().parents}
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: path not in ancestors and exists(path))
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return state
