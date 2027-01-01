"""The PR classifier's answer counts only from a current execution copy."""
import os
import runpy
import subprocess
import sys
import time

import pytest

from shantytown import classifier_currency as currency, ephemeral as eph
from shantytown.forge_lifecycle import _helper


def git(cwd, *argv):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *argv],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def publish(source, path, text):
    (source / path).parent.mkdir(parents=True, exist_ok=True)
    (source / path).write_text(text)
    git(source, "add", "-A")
    git(source, "commit", "-qm", f"change {path}")


@pytest.fixture
def copies(tmp_path, monkeypatch):
    """A classifier repository and this host's execution copy of it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-qb", "main")
    publish(source, "scripts/pr-risk.py", "import json\nx = Path(__file__).with_name('scorer.py')\n"
            "def skips():\n    from head_skips import source_head_skips\n")
    publish(source, "scripts/scorer.py", "y = Path(__file__).with_name(\"bridge.py\")\n")
    publish(source, "scripts/bridge.py", "")
    publish(source, "scripts/head_skips.py", "import os, base_skips as base\n")
    publish(source, "scripts/base_skips.py", "z = Path(__file__).with_name('budget.py')\n")
    publish(source, "scripts/budget.py", "")
    publish(source, "scripts/lib/helper.py", "")
    root = _helper().parents[1]
    root.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(source), str(root))
    git(root, "fetch", "-q", "origin", "main")
    return source, root


def test_a_matching_copy_is_current(copies):
    source, root = copies
    revision, line = currency.read(_helper())
    assert revision == git(source, "rev-parse", "HEAD") and line.startswith("current: ")


def test_commits_that_do_not_touch_the_classifier_leave_it_current(copies):
    source, root = copies
    publish(source, "scripts/unrelated.sh", "true\n")
    git(root, "fetch", "-q", "origin", "main")
    assert currency.read(_helper())[0] == git(root, "rev-parse", "HEAD")


# with_name: scorer, and bridge behind it. from-import: head_skips. import:
# base_skips, a sibling of a sibling, and budget behind that one.
SIBLINGS = [f"scripts/{name}.py" for name in ("scorer", "bridge", "head_skips", "base_skips", "budget")]


def test_only_files_beside_the_script_are_followed(copies):
    source, root = copies
    paths = currency._closure(_helper(), root, {root / name for name in currency._DATA})[0]
    assert set(SIBLINGS) <= set(paths)
    # `json` and `os` have no file here. Their names are compared, nothing more.
    assert [p for p in paths if p.endswith(".py") and not (root / p).exists()] == [
        "scripts/json.py", "scripts/os.py"]


@pytest.mark.parametrize("path", ["scripts/pr-risk.py", *SIBLINGS,
                                  "scripts/lib/helper.py", "config/pr-risk/policy.json"])
def test_a_copy_behind_the_classifier_is_unknown(copies, path):
    source, root = copies
    publish(source, path, "changed = 1\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and "behind main" in line


@pytest.mark.parametrize("case,why", [("modified", "local changes"), ("old-fetch", "last fetched"),
                                      ("never-fetched", "FileNotFoundError"), ("no-main", "rev-parse"),
                                      ("missing", "FileNotFoundError")])
def test_an_unproved_copy_is_unknown(copies, case, why):
    source, root = copies
    if case == "modified":
        (root / "scripts/lib/helper.py").write_text("edited = 1\n")
    elif case == "old-fetch":
        then = time.time() - currency.MAX_FETCH_AGE - 60
        os.utime(root / ".git/FETCH_HEAD", (then, then))
    elif case == "never-fetched":
        (root / ".git/FETCH_HEAD").unlink()
    elif case == "no-main":
        git(root, "update-ref", "-d", "refs/remotes/origin/main")
    elif case == "missing":
        (root / "scripts/pr-risk.py").unlink()
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line


@pytest.mark.parametrize("path", SIBLINGS)
def test_an_edited_sibling_is_unknown(copies, path):
    source, root = copies
    (root / path).write_text("edited = 1\n")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and "local changes" in line


@pytest.mark.parametrize("path", SIBLINGS)
@pytest.mark.parametrize("how", ["deleted", "directory", "dangling-link", "not-text", "not-python"])
def test_a_sibling_that_cannot_be_read_is_unknown(copies, path, how):
    source, root = copies
    script = root / path
    script.unlink()
    if how == "directory":
        script.mkdir()
    elif how == "dangling-link":
        script.symlink_to("nowhere.py")
    elif how == "not-text":
        script.write_bytes(b"\xff\xfe\x00")
    elif how == "not-python":
        script.write_text("def (:\n")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN")


@pytest.mark.parametrize("how,why", [("dangling-link", "is a link"), ("not-python", "SyntaxError")])
def test_an_unreadable_sibling_that_matches_main_is_still_unknown(copies, how, why):
    """git sees no difference here, so only the read itself can say no."""
    source, root = copies
    script = source / "scripts/head_skips.py"
    script.unlink()
    if how == "dangling-link":
        script.symlink_to("nowhere.py")
    else:
        script.write_text("def (:\n")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "unreadable sibling")
    git(root, "pull", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line


def test_a_sibling_that_exists_only_on_main_is_unknown(copies):
    source, root = copies
    publish(source, "scripts/json.py", "shadow = 1\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line


def pull(root):
    git(root, "pull", "-q", "origin", "main")


@pytest.mark.parametrize("path", ["scripts/head_skips/__init__.py", "scripts/head_skips/rules/deep.py",
                                  "scripts/head_skips/rules.json"])
def test_a_stale_package_beside_the_script_is_unknown(copies, path):
    """A folder wins over a module of the same name, so it is what runs."""
    source, root = copies
    publish(source, "scripts/head_skips/__init__.py", "")
    pull(root)
    assert currency.read(_helper())[0]
    publish(source, path, "[1]\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line


def test_a_package_that_exists_only_in_the_copy_is_unknown(copies):
    source, root = copies
    (root / "scripts/base_skips").mkdir()
    (root / "scripts/base_skips/__init__.py").write_text("")
    revision, line = currency.read(_helper())
    assert revision is None and "local changes" in line


@pytest.mark.parametrize("load", [
    "from . import fresh\n", "from .fresh import rule\n", "from .fresh.rules import rule\n",
    "import importlib\nimportlib.import_module('fresh')\n", "__import__('fresh')\n",
    "def late():\n    from importlib import import_module\n    import_module('fresh.rules')\n",
    "spec_from_file_location('f', Path(__file__).with_name('fresh.py'))\n",
    "spec_from_file_location('f', Path(__file__).resolve().parent / 'fresh.py')\n",
    "spec_from_file_location('f', str(Path(__file__).parents[1] / 'scripts/fresh.py'))\n",
    "runpy.run_path(str(Path(__file__).absolute().with_name('fresh.py')))\n"])
def test_a_stale_file_behind_any_resolved_load_is_unknown(copies, load):
    source, root = copies
    publish(source, "scripts/fresh.py", "rule = 1\n")
    publish(source, "scripts/fresh/rules.py", "rule = 1\n")
    publish(source, "scripts/scorer.py", load)
    pull(root)
    assert currency.read(_helper())[0], currency.read(_helper())[1]
    publish(source, "scripts/fresh.py", "rule = 2\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line


@pytest.mark.parametrize("path", ["scripts/scorer.py", "scripts/lib/helper.py"])
@pytest.mark.parametrize("load", [
    "import_module(name)\n", "import_module('.fresh', package)\n", "import_module(name + '.fresh')\n",
    "__import__(name)\n", "runpy.run_path(target)\n", "runpy.run_module(name)\n",
    "spec_from_file_location('f', target)\n", "spec_from_file_location('f', location=target)\n",
    "spec_from_file_location('f', Path(__file__).with_name(name))\n",
    "spec_from_file_location('f', Path(os.environ['X']).expanduser())\n",
    "SourceFileLoader('f', target)\n", "Path(__file__).with_name(name)\n",
    "Path(__file__).with_name(f'{name}.py')\n", "Path(__file__).with_name(name + '.py')\n",
    "from .absent import rule\n", "from ... import fresh\n", "exec(text)\n",
    "from importlib import import_module as load\n", "load = importlib.import_module\n"])
def test_a_load_that_cannot_be_resolved_is_unknown(copies, path, load):
    """Git sees no difference here. The file that would run was never compared."""
    source, root = copies
    publish(source, "scripts/scorer.py", "from lib import helper\n")
    publish(source, path, load)
    pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and "cannot be resolved" in line


def test_a_computed_data_file_name_is_not_a_load(copies):
    source, root = copies
    publish(source, "scripts/scorer.py", "a = record.with_name(key + '.json')\n"
            "b = record.with_name(f'{key}.json')\nre.compile(text)\nmodel.eval()\n")
    pull(root)
    assert currency.read(_helper())[0]


def test_code_outside_the_compared_checkout_is_unknown(copies):
    source, root = copies
    publish(source, "scripts/scorer.py", "runpy.run_path(Path(__file__).parents[2] / 'other.py')\n")
    pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and "outside the compared checkout" in line


@pytest.mark.parametrize("path", ["scripts/scorer.py", "scripts/head_skips.py", "scripts/lib/helper.py",
                                  "scripts/lib/deep", "scripts/pr-risk.py", "config/pr-risk"])
def test_a_link_is_refused_because_its_target_can_change(copies, path):
    source, root = copies
    target = source.parent / "target"
    link = source / path
    if link.is_file():
        target.write_text(link.read_text())
        link.unlink()
    else:
        target.mkdir()
        (target / "policy.json").write_text("{}")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    git(source, "add", "-A")
    git(source, "commit", "-qm", "link")
    pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and "is a link" in line
    # The changed target: git still reads both sides as equal.
    (target / "policy.json" if target.is_dir() else target).write_text("changed = 1\n")
    assert not git(root, "status", "--porcelain")
    assert git(root, "rev-parse", "HEAD") == git(root, "rev-parse", "origin/main")
    revision, line = currency.read(_helper())
    assert revision is None and "is a link" in line


OPERATIONS = """import importlib, sys, types
from pathlib import Path
def operations(**kwargs):
    name = '_private_operations'
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [str(Path(__file__).resolve().parent)]
        sys.modules[name] = package
    return importlib.import_module(name + '.operations').Operations(**kwargs)
"""


@pytest.fixture
def private_package(copies):
    """A script loaded by path that imports a sibling through a package it makes."""
    source, root = copies
    publish(source, "scripts/lib/operations.py", "from .helper import rule\n")
    publish(source, "scripts/lib/helper.py", OPERATIONS)
    publish(source, "scripts/scorer.py", "from lib import helper\n")
    pull(root)
    revision, line = currency.read(_helper())
    assert revision, line
    return source, root


def test_the_private_package_form_runs_the_file_that_is_compared(private_package):
    """The form is resolved from its text, so the text must do what is claimed."""
    source, root = private_package
    publish(source, "scripts/lib/operations.py", "class Operations:\n    where = __file__\n")
    pull(root)
    try:
        made = runpy.run_path(str(root / "scripts/lib/helper.py"))["operations"]()
    finally:
        for name in ("_private_operations", "_private_operations.operations"):
            sys.modules.pop(name, None)
    assert made.where == str(root / "scripts/lib/operations.py")
    files = currency._closure(_helper(), root, {root / name for name in currency._DATA})[1]
    assert "scripts/lib/operations.py" in files


@pytest.mark.parametrize("case,why", [
    ("stale", "behind main"), ("changed", "local changes"), ("linked", "is a link"),
    ("missing", "cannot be resolved"), ("old-fetch", "last fetched"), ("ignored", "does not track"),
    ("loads-more", "cannot be resolved")])
def test_an_unproved_module_of_a_private_package_is_unknown(private_package, case, why):
    source, root = private_package
    module = root / "scripts/lib/operations.py"
    if case == "stale":
        publish(source, "scripts/lib/operations.py", "rule = 2\n")
        git(root, "fetch", "-q", "origin", "main")
    elif case == "changed":
        module.write_text("rule = 2\n")
    elif case == "linked":
        module.rename(root.parent / "operations.py")
        module.symlink_to(root.parent / "operations.py")
    elif case == "missing":
        module.unlink()
    elif case == "old-fetch":
        then = time.time() - currency.MAX_FETCH_AGE - 60
        os.utime(root / ".git/FETCH_HEAD", (then, then))
    elif case == "ignored":  # deleted on main, kept here, and hidden from git status
        publish(source, ".gitignore", "operations.py\n")
        git(source, "rm", "-q", "scripts/lib/operations.py")
        git(source, "commit", "-qm", "gone")
        pull(root)
        module.write_text("rule = 2\n")
        assert not git(root, "status", "--porcelain")
    elif case == "loads-more":
        publish(source, "scripts/lib/operations.py", "import_module(name)\n")
        pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line


@pytest.mark.parametrize("old,new", [
    ("name = '_private_operations'", "name = kwargs['name']"),
    ("name = '_private_operations'", "name = 'lib.private'"),
    ("    if name not", "    name = other()\n    if name not"),
    ("    if name not", "    name += other\n    if name not"),
    ("    if name not", "    for name in other: pass\n    if name not"),
    ("operations(**kwargs)", "operations(name, **kwargs)"),
    ("name = '_private_operations'", "global name\n    name = '_private_operations'"),
    ("    name = '_private_operations'\n", "    def late():\n        name = '_private_operations'\n"),
    ("str(Path(__file__).resolve().parent)", "kwargs['folder']"),
    ("str(Path(__file__).resolve().parent)", "str(Path(__file__).resolve().parent), kwargs['folder']"),
    ("str(Path(__file__).resolve().parent)", "str(Path(__file__).resolve().parents[1])"),
    ("str(Path(__file__).resolve().parent)", "str(Path(__file__).resolve().parent / '../../other')"),
    ("        sys.modules[name] = package", "        package.__path__.append(other)\n        sys.modules[name] = package"),
    ("        sys.modules[name] = package", "        pass"),
    ("types.ModuleType(name)", "types.ModuleType(other)"),
    ("name + '.operations'", "name + kwargs['module']"), ("name + '.operations'", "name + '.absent'"),
    ("name + '.operations'", "name")])
def test_any_other_computed_module_name_is_unknown(private_package, old, new):
    source, root = private_package
    assert OPERATIONS.count(old) == 1
    for folder in ("scripts", "other"):  # a wrong answer would find a file here
        publish(source, f"{folder}/operations.py", "")
    publish(source, "scripts/lib/helper.py", OPERATIONS.replace(old, new))
    pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and "cannot be resolved" in line


INSTALLED = """def score(state):
    source = Path(
        os.environ.get("SCORER_MODULE", "~/.local/share/model-src/model/scripts/model_mcp.py")
    ).expanduser()
    spec = importlib.util.spec_from_file_location("installed_model", source)
"""


@pytest.fixture
def scorer(copies, tmp_path, monkeypatch):
    """A classifier that loads its scorer from a second checkout on this host."""
    monkeypatch.delenv("SCORER_MODULE", raising=False)
    source, root = copies
    publish(source, "scripts/scorer.py", INSTALLED)
    pull(root)
    model = tmp_path / "model-source"
    model.mkdir()
    git(model, "init", "-qb", "main")
    publish(model, ".gitignore", "local_*.py\n")
    publish(model, "scripts/model_mcp.py", "import sys\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\nimport client\n")
    publish(model, "scripts/client.py", "def ask():\n    import rules\n")
    publish(model, "scripts/rules.py", "")
    second = tmp_path / "home/.local/share/model-src/model"
    second.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(model), str(second))
    git(second, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision == git(root, "rev-parse", "HEAD"), line
    assert line.endswith(f"{second}/scripts/model_mcp.py at {git(second, 'rev-parse', 'HEAD')}")
    return model, second


# The loaded file, its import, and the import behind that one.
MODEL = [f"scripts/{name}.py" for name in ("model_mcp", "client", "rules")]


@pytest.mark.parametrize("path", MODEL)
@pytest.mark.parametrize("case,why", [("stale", "behind main"), ("changed", "local changes"),
                                      ("linked", "is a link"), ("missing", "")])
def test_an_unproved_file_of_the_second_checkout_is_unknown(scorer, path, case, why):
    model, second = scorer
    script = second / path
    if case == "stale":
        publish(model, path, "changed = 1\n")
        git(second, "fetch", "-q", "origin", "main")
    elif case == "changed":
        script.write_text("changed = 1\n")
    elif case == "linked":
        script.rename(second.parent / script.name)
        script.symlink_to(second.parent / script.name)
    elif case == "missing":
        script.unlink()
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line
    assert "second checkout" in line


@pytest.mark.parametrize("case,why", [
    ("old-fetch", "last fetched"), ("never-fetched", "FileNotFoundError"), ("no-main", "rev-parse"),
    ("no-git", "rev-parse"), ("absent", "rev-parse"), ("linked-folder", "is a link"),
    ("linked-checkout", "is a link"), ("linked-in-main", "is a link"), ("unresolved", "cannot be resolved"),
    ("third", "third checkout"), ("outside", "outside the compared"), ("ignored", "does not track"),
    ("not-python", "SyntaxError"), ("too-deep", "")])
def test_an_unproved_second_checkout_is_unknown(scorer, case, why):
    model, second = scorer
    then = time.time() - currency.MAX_FETCH_AGE - 60
    text = {"unresolved": "import_module(name)\n", "third": INSTALLED.replace("model_mcp", "third"),
            "outside": "run_path(Path(__file__).parents[2] / 'x.py')\n", "not-python": "def (:\n",
            "too-deep": "x = " + "-" * 100000 + "1\n", "ignored": "import local_rules\n"}.get(case)
    if text:
        publish(model, "scripts/client.py", text)
        pull(second)
    if case == "old-fetch":
        os.utime(second / ".git/FETCH_HEAD", (then, then))
    elif case == "never-fetched":
        (second / ".git/FETCH_HEAD").unlink()
    elif case == "no-main":
        git(second, "update-ref", "-d", "refs/remotes/origin/main")
    elif case == "no-git":
        (second / ".git").rename(second / "git")
    elif case == "absent":
        second.rename(second.parent / "moved")
    elif case == "linked-folder":
        (second / "scripts").rename(second.parent / "scripts")
        (second / "scripts").symlink_to(second.parent / "scripts")
    elif case == "linked-checkout":
        second.rename(second.parent / "moved")
        second.symlink_to(second.parent / "moved")
    elif case == "linked-in-main":  # git sees no difference on either side
        (model / "scripts/rules.py").unlink()
        (model / "scripts/rules.py").symlink_to("client.py")
        git(model, "add", "-A")
        git(model, "commit", "-qm", "link")
        pull(second)
    elif case == "ignored":
        assert currency.read(_helper())[0]  # no such file: an import of something installed
        (second / "scripts/local_rules.py").write_text("")
        assert not git(second, "status", "--porcelain")
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line
    assert "second checkout" in line


def test_the_second_checkout_is_compared_with_its_own_main(scorer, copies):
    """A fresh classifier says nothing about the scorer, and the other way round."""
    model, second = scorer
    source, root = copies
    publish(source, "scripts/scorer.py", INSTALLED + "changed = 1\n")
    git(root, "fetch", "-q", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line and "second checkout" not in line


def test_a_change_outside_the_scorer_folder_leaves_it_current(scorer):
    model, second = scorer
    publish(model, "docs/page.md", "text\n")
    git(second, "fetch", "-q", "origin", "main")
    assert currency.read(_helper())[0]


@pytest.fixture(params=["classifier", "scorer"])
def checkout(request, scorer, copies):
    """Either checkout on this host, with the file of it that a change touches."""
    source, root = scorer if request.param == "scorer" else copies
    return source, root, "scripts/rules.py" if request.param == "scorer" else "scripts/head_skips.py"


def age_last_fetch(root, hours=9):
    then = time.time() - hours * 3600
    os.utime(root / ".git/FETCH_HEAD", (then, then))


def failed_fetch(root, *argv):
    result = subprocess.run(["git", "fetch", "-q", *argv], cwd=root, capture_output=True)
    assert result.returncode


@pytest.mark.parametrize("case,why", [
    ("unreachable", "last fetch failed"), ("no-such-branch", "last fetch failed"),
    ("other-branch", "did not fetch main"), ("tag-named-main", "did not fetch main"),
    ("branch-ending-in-main", "did not fetch main"), ("remote-head", "last fetch failed"),
    ("fork", "not from origin"), ("append-branch", "mixed"), ("append-tag", "mixed"),
    ("append-after-all", "mixed"), ("cut-short", "last fetch failed"), ("garbled", "last fetch failed"),
    ("not-text", "UnicodeDecodeError"), ("origin-moved", "not from origin"), ("no-origin", "not from origin")])
def test_only_a_fetch_of_main_makes_main_fresh(checkout, case, why):
    """main has changed, and the last thing that wrote FETCH_HEAD did not see it."""
    source, root, path = checkout
    git(source, "branch", "other")
    git(source, "branch", "not/main")
    git(source, "tag", "v1")
    if case == "append-after-all":
        git(root, "fetch", "-q", "origin")
    age_last_fetch(root)
    publish(source, path, "changed = 1\n")
    record = root / ".git/FETCH_HEAD"
    if case == "unreachable":
        source.rename(source.parent / "moved")
        failed_fetch(root, "origin", "main")
    elif case == "no-such-branch":
        failed_fetch(root, "origin", "absent")
    elif case == "other-branch":
        git(root, "fetch", "-q", "origin", "other")
    elif case == "branch-ending-in-main":
        git(root, "fetch", "-q", "origin", "not/main")
    elif case == "tag-named-main":
        git(source, "tag", "main", "other")
        git(root, "fetch", "-q", "origin", "refs/tags/main")
    elif case == "remote-head":
        git(root, "fetch", "-q", "origin", "HEAD")
    elif case == "fork":
        fork = source.parent / "fork"
        git(source.parent, "clone", "-q", str(source), str(fork))
        git(fork, "reset", "-q", "--hard", "HEAD~1")
        git(root, "fetch", "-q", str(fork), "main")
    elif case == "append-branch":
        git(root, "fetch", "-q", "--append", "origin", "other")
    elif case == "append-tag":
        git(root, "fetch", "-q", "--append", "origin", "refs/tags/v1")
    elif case == "append-after-all":
        git(root, "fetch", "-q", "--append", "origin", "other:refs/private/other")
    elif case == "cut-short":
        record.write_text(record.read_text().rstrip("\n"))
    elif case == "garbled":
        record.write_text("main\n" + record.read_text())
    elif case == "not-text":
        record.write_bytes(b"\xff\xfe\n")
    elif case == "origin-moved":
        os.utime(record)
        git(root, "remote", "set-url", "origin", str(source.parent / "elsewhere"))
    elif case == "no-origin":
        os.utime(record)
        git(root, "config", "--unset", "remote.origin.url")
    assert time.time() - record.stat().st_mtime < 60  # fresh by its time alone
    revision, line = currency.read(_helper())
    assert revision is None and line.startswith("UNKNOWN") and why in line
    if case == "unreachable":
        (source.parent / "moved").rename(source)
    git(root, "config", "remote.origin.url", str(source))
    git(root, "fetch", "-q", "origin", "refs/heads/main")
    assert "behind main" in currency.read(_helper())[1]


def test_main_fetched_to_a_private_ref_is_the_main_that_counts(checkout):
    """origin/main stays where it was, before and after the copy is updated."""
    source, root, path = checkout
    before = git(root, "rev-parse", "origin/main")
    publish(source, path, "changed = 1\n")
    git(root, "fetch", "-q", "--refmap=", "origin", "+refs/heads/main:refs/private/main")
    assert git(root, "rev-parse", "origin/main") == before
    revision, line = currency.read(_helper())
    assert revision is None and "behind main" in line
    git(root, "merge", "-q", "--ff-only", "refs/private/main")
    assert git(root, "rev-parse", "origin/main") == before
    assert currency.read(_helper())[0], currency.read(_helper())[1]


def test_a_newer_origin_main_than_the_last_proved_fetch_is_unknown(checkout):
    source, root, path = checkout
    publish(source, path, "changed = 1\n")
    git(root, "fetch", "-q", "--no-write-fetch-head", "origin", "main")
    revision, line = currency.read(_helper())
    assert revision is None and "not part of the last fetched main" in line


@pytest.mark.parametrize("fetch", [
    ["origin"], ["--all"], ["--tags", "origin", "main"], ["origin", "main:refs/private/main"]])
@pytest.mark.parametrize("branch", ["main", "detached"])
def test_an_ordinary_fetch_that_includes_main_is_proof(checkout, fetch, branch):
    source, root, path = checkout
    git(source, "branch", "another")
    git(source, "tag", "v1")
    if branch == "detached":
        git(root, "checkout", "-q", "--detach")
    age_last_fetch(root)
    git(root, "fetch", "-q", *fetch)
    assert currency.read(_helper())[0], currency.read(_helper())[1]


@pytest.mark.parametrize("url,written", [
    ("git@forge.example:o/n.git", "forge.example:o/n"), ("ssh://git@forge.example/o/n.git", "ssh://forge.example/o/n"),
    ("https://user:secret@forge.example/o/n.git/", "https://forge.example/o/n"),
    ("/srv/a@b/n/.git", "/srv/a@b/n/"), ("../n", "../n")])
def test_an_address_matches_what_git_writes_for_it(url, written):
    assert currency._address(url) == currency._address(written)
    assert currency._address(url) != currency._address(written.replace("n", "m"))


@pytest.mark.parametrize("value,current", [
    ("~/.local/share/model-src/model/scripts/model_mcp.py", True), ("", False),
    ("~/.local/share/model-src/model/scripts/client.py", False), ("/elsewhere/model_mcp.py", False)])
def test_a_variable_may_only_name_the_installed_scorer(scorer, monkeypatch, value, current):
    monkeypatch.setenv("SCORER_MODULE", value)
    revision, line = currency.read(_helper())
    assert bool(revision) is current
    assert current or "SCORER_MODULE names another file" in line


@pytest.mark.parametrize("old,new", [
    ('"~/.local', '"/opt'), ('"~/.local', '"~/../other'), ('"~/.local', 'PREFIX + "~/.local'),
    ("os.environ.get(", "settings.get("), (").expanduser()", ") / name"),
    ("    spec =", "    source = other(source)\n    spec ="), ("score(state)", "score(state, source=None)"),
    ("    spec =", "    if state:\n        source = other\n    spec =")])
def test_any_other_installed_path_is_unknown(scorer, copies, old, new):
    source, root = copies
    assert INSTALLED.count(old) == 1
    publish(source, "scripts/scorer.py", INSTALLED.replace(old, new))
    pull(root)
    revision, line = currency.read(_helper())
    assert revision is None and "cannot be resolved" in line


@pytest.mark.parametrize("where,path", [("model", "scripts/head_skips.py"), ("model", "scripts/lib/new.py"),
                                        ("source", "scripts/client.py")])
def test_a_name_in_both_checkouts_is_unknown(scorer, copies, where, path):
    """Both folders are on sys.path. Which file an import runs depends on the order."""
    (model, second), (source, root) = scorer, copies
    publish(model if where == "model" else source, path, "")
    pull(second if where == "model" else root)
    revision, line = currency.read(_helper())
    assert revision is None and "is in both checkouts" in line


def test_the_landing_pause_stays_until_the_load_can_be_resolved(copies, tmp_path):
    from shantytown import forge_lifecycle as lifecycle
    source, root = copies
    records = tmp_path / "records"
    records.mkdir()
    marker = records / "classifier-paused-since"
    marker.write_text("123")
    publish(source, "scripts/scorer.py", "import_module(name)\n")
    pull(root)
    lifecycle.refresh_pause(records)
    with pytest.raises(lifecycle.MergeHeld, match="classifier-currency: .*cannot be resolved"):
        lifecycle._check_currency(records)
    assert marker.read_text() == "123"
    publish(source, "scripts/scorer.py", "import bridge\n")
    pull(root)
    lifecycle.refresh_pause(records)
    assert not marker.exists()


def test_the_command_a_job_runs_exits_2_unless_current(copies):
    source, root = copies
    def check():
        return subprocess.run([sys.executable, "-m", "shantytown.classifier_currency"],
                              capture_output=True, text=True)
    assert check().returncode == 0
    (root / ".git/FETCH_HEAD").unlink()
    result = check()
    assert result.returncode == 2 and result.stdout.startswith("UNKNOWN")


@pytest.mark.parametrize("job", ["task", "review", "triage"])
def test_a_job_is_told_what_to_do_with_an_approved_unarmed_pull_request(tmp_path, job):
    from test_ephemeral import _rec
    assert "not yours to arm" not in eph.prompt(_rec(tmp_path, job="task"))  # no repository, no PR
    text = " ".join(eph.prompt(_rec(tmp_path, job=job, repo="o/n", pr=7)).split())
    assert "not yours to arm" in text and "`gh pr merge` is denied to jobs on purpose" in text
    assert "-m shantytown.classifier_currency`" in text and "the tier is UNKNOWN" in text
