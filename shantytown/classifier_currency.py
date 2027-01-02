"""Whether this host's execution copy of the PR classifier is current.

Two copies of `pr-risk.py` on one host, both weeks old, once gave opposite
answers for the same pull request, and a job reported one of them as the
verdict. The execution copy is the only one that counts, and only while it is
proved to match its own main branch. The scorer it loads from a second checkout
feeds the tier too, so that checkout is proved against its own main in the same
way. Everything else is UNKNOWN.

`python -m shantytown.classifier_currency` prints the answer: exit 0 when
current, exit 2 when UNKNOWN. It reads local git state and changes nothing.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# The refresh job fetches twice an hour, also while it holds an update back.
# Past this age "matches main" is a statement about an old main.
MAX_FETCH_AGE = 2 * 3600
_SHA = re.compile(r"[0-9a-f]{40}")
# One line of FETCH_HEAD: commit, merge mark, ref, and the address it came from.
_FETCHED = re.compile(r"([0-9a-f]{40})\t(not-for-merge)?\t((?:[a-z-]+ )*'\S+') of (.+)")
# What the classifier loads besides its sibling scripts.
_DATA = ("scripts/lib", "config/pr-risk", "config/stack-repositories.json")
# Calls that run a file named by path: the position of that path.
_PATH_LOADERS = {"spec_from_file_location": 1, "SourceFileLoader": 1, "SourcelessFileLoader": 1,
                 "ExtensionFileLoader": 1, "run_path": 0}
_NAME_LOADERS = {"import_module", "__import__", "run_module"}
_LOADERS = {*_PATH_LOADERS, *_NAME_LOADERS}


def _constant(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _path(node, script: Path) -> Path | None:
    """The path an expression built from `__file__` and literals names, else None."""
    if isinstance(node, ast.Name) and node.id == "__file__":
        return script
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base, name = _path(node.left, script), _constant(node.right)
        return base / name if base and name else None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _path(node.value, script)
        return base.parent if base else None
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents" and isinstance(node.slice, ast.Constant)):
        base, depth = _path(node.value.value, script), node.slice.value
        return base.parents[depth] if base and type(depth) is int and 0 <= depth < len(base.parents) else None
    if isinstance(node, ast.Call) and not node.keywords:
        if isinstance(node.func, ast.Name) and node.func.id in {"Path", "str"} and len(node.args) == 1:
            return _path(node.args[0], script)
        if isinstance(node.func, ast.Attribute):
            base = _path(node.func.value, script)
            if base and node.func.attr in {"resolve", "absolute"} and not node.args:
                return base
            if base and node.func.attr == "with_name" and len(node.args) == 1:
                name = _constant(node.args[0])
                return base.parent / name if name else None
    return None


def _owners(tree) -> dict:
    """The function or class whose names each node sees, by node id."""
    owner = {}
    for scope in ast.walk(tree):  # from the outside in, so the innermost stays
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for statement in scope.body:
                owner.update((id(node), scope) for node in ast.walk(statement))
    return owner


def _local(node, scope, owner):
    """What a local name stands for, when one plain assignment is all that binds it."""
    if scope is None or not isinstance(node, ast.Name):
        return None
    def binds(other):
        if isinstance(other, (ast.Constant, ast.Attribute, ast.keyword)):
            return False  # the same word, but not a name in this scope
        if isinstance(other, ast.Name) and isinstance(other.ctx, ast.Load):
            return False
        fields = [value if isinstance(value, list) else [value] for _, value in ast.iter_fields(other)]
        return any(value == node.id for values in fields for value in values)
    bound = [other for other in ast.walk(scope) if binds(other)]
    values = [other.value for other in ast.walk(scope)
              if isinstance(other, ast.Assign) and other.targets == bound and owner.get(id(other)) is scope]
    return values[0] if len(bound) == len(values) == 1 else None


def _installed(node) -> Path | None:
    """The file `Path(os.environ.get(NAME, "~/...")).expanduser()` names, else None.

    Only the default is a place this check knows. A variable that names another
    one could point at any copy, so it is refused and not followed."""
    match node:
        case ast.Call(func=ast.Attribute(attr="expanduser", value=ast.Call(
                func=ast.Name(id="Path"), keywords=[], args=[ast.Call(
                    func=ast.Attribute(attr="get", value=ast.Attribute(
                        attr="environ", value=ast.Name(id="os"))),
                    args=[ast.Constant(value=str(variable)), ast.Constant(value=str(default))],
                    keywords=[])])), args=[], keywords=[]):
            if not default.startswith("~/") or ".." in Path(default).parts:
                return None
            path = Path(default).expanduser()
            if Path(os.environ.get(variable, default)).expanduser() != path:
                raise ValueError(f"{variable} names another file than the installed one")
            return path
    return None


def _private_module(node, scope, owner, script: Path) -> tuple[Path, str] | None:
    """(folder, module) for `import_module(name + ".module")`, else None.

    A script loaded by absolute path has no package, so it makes one: a module
    under a constant name whose `__path__` is a single folder. The import then
    searches that folder only. Every step must be readable, in one function."""
    match node:
        case ast.BinOp(left=ast.Name() as name, op=ast.Add(), right=ast.Constant(value=str(tail))):
            pass
        case _:
            return None
    package = _constant(_local(name, scope, owner))
    if not package or not package.isidentifier() or tail[:1] != "." or not tail[1:].isidentifier():
        return None
    own = [other for other in ast.walk(scope) if isinstance(other, ast.Assign) and owner.get(id(other)) is scope]
    paths = [other for other in ast.walk(scope) if isinstance(other, ast.Attribute)
             and other.attr == "__path__"]
    for made in own:
        match made:
            case ast.Assign(targets=[ast.Attribute(value=ast.Name() as module, attr="__path__")],
                            value=ast.List(elts=[folder])) if paths == made.targets:
                break
    else:
        return None
    match _local(module, scope, owner):
        case ast.Call(func=ast.Attribute(value=ast.Name(id="types"), attr="ModuleType"),
                      args=[ast.Name(id=made_as)], keywords=[]) if made_as == name.id:
            pass
        case _:
            return None
    wanted = ast.unparse(ast.parse(f"sys.modules[{name.id}] = {module.id}"))
    if [ast.unparse(other) for other in own].count(wanted) != 1:
        return None
    found = _path(folder, script)
    return (found, tail[1:]) if found and ".." not in found.parts else None


def _not_python(node) -> bool:
    """Whether a computed file name surely ends in something other than .py."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        node = node.right
    elif isinstance(node, ast.JoinedStr) and node.values:
        node = node.values[-1]
    tail = _constant(node)
    return tail is not None and "." in tail and not tail.endswith(".py")


def _module(base: Path, dotted: str, names=()) -> tuple[set[Path], set[Path]]:
    """(compare, follow) for one import below `base`.

    The file and the folder of the first name are both compared: a package wins
    over a module of the same name, so a stale folder beside a current file is
    what runs. `names` may be modules of a package or plain attributes."""
    parts = dotted.split(".") if dotted else []
    compare = {base / f"{part}{end}" for part in (parts[:1] or names) for end in (".py", "")}
    follow = set(compare)
    if not parts:
        follow.add(base / "__init__.py")
    for depth in range(1, len(parts) + 1):
        here = base.joinpath(*parts[:depth])
        follow |= {here.with_name(here.name + ".py"), here / "__init__.py"}
    follow |= {base.joinpath(*parts, name + ".py") for name in names}
    follow |= {base.joinpath(*parts, name, "__init__.py") for name in names}
    return compare, {path for path in follow if path.suffix == ".py"}


def _loads(text: str, script: Path, scripts: Path, folders) -> tuple[set[Path], set[Path], set[Path]]:
    """(compare, follow, installed): the paths one script loads, by path and by
    import, and the files it loads from another checkout. `folders` are compared
    as a whole.

    The syntax tree, not a pattern: the classifier imports inside functions too,
    and a pattern that misses one import calls a stale rule current. A load whose
    target cannot be read from the source raises, because the file it would run
    was never compared. Code that hides a loader, for example behind getattr, or
    that imports from a folder it adds to sys.path, is not seen."""
    compare, follow, installed, called = set(), set(), set(), set()
    tree = ast.parse(text)
    owner = _owners(tree)

    def unresolved(node):
        raise ValueError(f"{script.name}:{node.lineno} loads code from a path that cannot be resolved")

    def module(base, dotted, names=()):
        found = _module(base, dotted, names)
        compare.update(found[0])
        follow.update(found[1])
        return found[1]

    # ast.walk goes from the outside in, so a call is seen before its own name.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module(scripts, alias.name)
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            if any(alias.asname and alias.name in _LOADERS for alias in node.names):
                unresolved(node)  # called under a name this check does not know
            base = scripts
            if node.level:
                base = script.parents[node.level - 1] if node.level <= len(script.parents) else None
                if base is None or not base.is_relative_to(scripts):
                    unresolved(node)
            if "*" in names and (base / (node.module or "").replace(".", "/")).is_dir():
                unresolved(node)
            found = module(base, node.module or "", names)
            # Without a file, an absolute import is the standard library. A
            # relative one is a file that is not where this check looked.
            if node.level and not any(path.exists() for path in found):
                unresolved(node)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            called.add(id(node.func))
            if name in _PATH_LOADERS:
                at = _PATH_LOADERS[name]
                named = node.args[at] if len(node.args) > at else None
                named = _local(named, owner.get(id(node)), owner) or named
                other = _installed(named)
                if other:
                    installed.add(other)
                    continue
                target = _path(named, script)
                if target is None:
                    unresolved(node)
                compare.add(target)
                follow.add(target)
            elif name in _NAME_LOADERS:
                only = node.args[0] if len(node.args) == 1 and not node.keywords else None
                private = name == "import_module" and _private_module(only, owner.get(id(node)), owner, script)
                if private:
                    folder, dotted = private
                    if not any(folder.is_relative_to(whole) for whole in folders):
                        unresolved(node)
                    if not any(path.is_file() for path in module(folder, dotted)):
                        unresolved(node)
                    continue
                dotted = _constant(only)
                if not dotted or dotted.startswith("."):
                    unresolved(node)
                module(scripts, dotted)
            elif name == "with_name":
                target = _constant(node.args[0]) if len(node.args) == 1 else None
                if target is None and not (node.args and _not_python(node.args[0])):
                    unresolved(node)
                if target and target.endswith(".py"):
                    compare.add(script.parent / target)
                    follow.add(script.parent / target)
            elif isinstance(node.func, ast.Name) and name in {"exec", "eval"}:
                unresolved(node)
        elif isinstance(node, (ast.Name, ast.Attribute)) and id(node) not in called:
            if getattr(node, "attr", getattr(node, "id", None)) in _LOADERS:
                unresolved(node)  # passed on or renamed: its calls are not visible here
    return compare, follow, installed


def _refuse_links(root: Path, path: Path) -> None:
    """Git compares a link as the text of its target, never what the target holds."""
    def fail(error):
        raise error

    inside = [root.joinpath(*path.parts[:n]) for n in range(1, len(path.parts) + 1)]
    if (root / path).is_dir() and not any(p.is_symlink() for p in inside):
        for folder, folders, files in os.walk(root / path, onerror=fail):
            inside += [Path(folder, name) for name in (*folders, *files)]
    for found in inside:
        if found.is_symlink():
            raise ValueError(f"{found.relative_to(root)} is a link, and its target is not compared")


def _closure(entry: Path, root: Path, folders) -> tuple[list[str], list[str], set[Path]]:
    """(compared, run, installed): the entry script and the sibling code it loads,
    by path or by import, and what it loads from another checkout.

    The checkout moves only after its own CI, so it is almost always some
    commits behind main. Comparing all of it would make every answer UNKNOWN.

    An import with no file beside the script is the standard library or a
    package, so it is not followed. Its name is still compared: git then shows a
    sibling that was deleted here, or that exists only on main."""
    seen, pending, compared, run, installed = set(), {entry}, {entry, *folders}, [], set()
    while pending:
        script = min(pending)  # in order, so the same cause gives the same line
        pending.remove(script)
        seen.add(script)
        if not script.is_relative_to(root):
            raise ValueError(f"{script.name} is loaded from outside the compared checkout")
        _refuse_links(root, script.relative_to(root))
        try:
            text = script.read_text()
        except (FileNotFoundError, NotADirectoryError):
            if script == entry:
                raise
            continue
        run.append(script.relative_to(root).as_posix())
        compare, follow, elsewhere = _loads(text, script, entry.parent, folders)
        compared |= compare
        installed |= elsewhere
        pending |= follow - seen
    paths = sorted(path.relative_to(root) for path in compared)
    for path in paths:
        _refuse_links(root, path)
    return [path.as_posix() for path in paths], run, installed


def _unknown(why) -> str:
    return f"UNKNOWN: classifier currency unproved ({why}); take no tier or verdict from any copy"


# RuntimeError: no home folder, or a source nested too deeply to walk. The parser
# itself reports such a source as MemoryError.
_UNPROVED = (OSError, SyntaxError, ValueError, RuntimeError, MemoryError, subprocess.SubprocessError)


def _why(error) -> str:
    return str(error) if type(error) is ValueError else type(error).__name__


def _address(url: str) -> str:
    """A remote address the way FETCH_HEAD writes it: no user, no `.git` ending."""
    url = re.sub(r"^([a-z+]+://)?[^/@]*@", r"\1", url.strip())
    return url.rstrip("/").removesuffix(".git").rstrip("/")


def _fetched_main(root: Path, git, now) -> str:
    """The commit that a recent, successful fetch of origin's main brought here.

    The time of FETCH_HEAD alone proves nothing: a fetch that fails empties the
    file, and a fetch of any other branch rewrites it, so both once made an old
    origin/main look fresh. Its text names what was fetched. origin/main is no
    substitute for it either, because a fetch into a private ref leaves it behind.

    `git fetch --append` keeps old lines under a new time. One plain fetch names
    each ref once, all from one address, and puts the ref to merge first; any
    other text is refused. An append under a narrowed configured refspec can
    still look like one fetch, and is not seen."""
    where = Path(git(root, "rev-parse", "--absolute-git-dir").stdout.strip()) / "FETCH_HEAD"
    origin = _address(git(root, "remote", "get-url", "origin").stdout)
    with where.open(encoding="utf-8") as file:
        # The time first: a fetch that lands in between then only looks older.
        written = os.fstat(file.fileno()).st_mtime
        text = file.read()
    age = (time.time() if now is None else now) - written
    if not -60 <= age <= MAX_FETCH_AGE:
        raise ValueError(f"main was last fetched {age / 3600:.1f} h ago")
    rows = [_FETCHED.fullmatch(line) for line in text.splitlines()]
    if not rows or not text.endswith("\n") or not all(rows):
        raise ValueError("the last fetch failed or is unreadable, so the age of main is unproved")
    refs = [row[3] for row in rows]
    if (len(set(refs)) != len(refs) or any(row[2] is None for row in rows[1:])
            or any(_address(row[4]) != origin for row in rows)):
        raise ValueError("the last fetches are mixed or not from origin, so the age of main is unproved")
    if "branch 'main'" not in refs:
        raise ValueError("the last fetch did not fetch main, so the age of main is unproved")
    return rows[refs.index("branch 'main'")][1]


def _prove(entry: Path, root: Path, folders, git, now) -> tuple[str, list[str], set[Path]]:
    """(revision, compared, installed) when what `entry` runs matches main; else raises."""
    paths, files, installed = _closure(entry, root, folders)
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    known = git(root, "rev-parse", "refs/remotes/origin/main").stdout.strip()
    if not _SHA.fullmatch(head) or not _SHA.fullmatch(known):
        raise ValueError("revision unreadable")
    main = _fetched_main(root, git, now)
    # A fetch that writes no FETCH_HEAD, or a push, can move origin/main past it.
    if git(root, "merge-base", "--is-ancestor", known, main, ok=(0, 1)).returncode:
        raise ValueError(f"origin/main {known[:12]} is not part of the last fetched main {main[:12]}")
    if git(root, "status", "--porcelain", "--", *paths).stdout.strip():
        raise ValueError("the execution copy has local changes")
    # status says nothing about an ignored file, and Python runs it all the same.
    if git(root, "ls-files", "--error-unmatch", "--", *files, ok=(0, 1)).returncode:
        raise ValueError("the execution copy runs a file that git does not track")
    if git(root, "diff", "--quiet", head, main, "--", *paths, ok=(0, 1)).returncode:
        raise ValueError(f"the execution copy at {head[:12]} is behind main {main[:12]}")
    return head, paths, installed


def _prove_installed(script: Path, git, now) -> tuple[str, list[str]]:
    """(revision, names beside the script) for a file loaded from a second checkout.

    It puts its own folder on sys.path, so that whole folder is compared."""
    home = Path("~").expanduser()
    _refuse_links(home, script.relative_to(home))
    root = Path(git(script.parent, "rev-parse", "--show-toplevel").stdout.strip())
    script = script.resolve()  # git names the real folder, also when the home is a link
    head, paths, installed = _prove(script, root, {script.parent}, git, now)
    if installed:
        raise ValueError("it loads code from a third checkout")
    return head, _names(paths, script.parent, root)


def _names(paths, folder: Path, root: Path) -> list[str]:
    return [Path(path).name for path in paths if (root / path).parent == folder]


def read(path: Path, *, run=subprocess.run, now=None) -> tuple[str | None, str]:
    """(revision, line): the revision when the classifier is current, else None."""
    root = path.parents[1]

    def git(where, *argv, ok=(0,)):
        result = run(["git", "-C", str(where), *argv], capture_output=True, text=True, timeout=30)
        if result.returncode not in ok:
            raise ValueError(f"git {argv[0]} failed")
        return result

    try:
        head, paths, installed = _prove(path, root, {root / name for name in _DATA}, git, now)
        line = f"current: {path} at {head}"
        for script in sorted(installed):
            try:
                revision, names = _prove_installed(script, git, now)
            except _UNPROVED as error:
                raise ValueError(f"{script.name} from a second checkout: {_why(error)}") from error
            # Both folders are on sys.path, so a name in both can run either file.
            both = [name for name in _names(paths, path.parent, root) if (script.parent / name).exists()]
            both += [name for name in names if (path.parent / name).exists()]
            if both:
                raise ValueError(f"{both[0]} is in both checkouts, and either one could be loaded")
            line += f"; {script} at {revision}"
    except _UNPROVED as error:
        return None, _unknown(_why(error))
    return head, line


def main() -> int:
    from .ephemeral import Refused
    from .forge_lifecycle import _helper
    try:
        revision, line = read(_helper())
    except Refused as error:
        revision, line = None, _unknown(error)
    print(line)
    return 0 if revision else 2


if __name__ == "__main__":
    sys.exit(main())
