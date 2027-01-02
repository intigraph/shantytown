"""A checksum-only change is admitted only when its own tree proves the fixture bytes."""
from contextlib import nullcontext
import hashlib
import subprocess
import time

import pytest

from shantytown import job_commit, pr_preflight as p, publication_text as guard, workspace

MANIFEST = "tools/check.mjs"
FIXTURE = "tests/fixtures/example.json"
OLD, NEW = '{"value": 1}\n', '{"value": 2}\n'
FOREIGN = "ab" * 32
PLAIN = f"""// The reader isn't confused by 'quotes' here.
const cases = [
  {{
    label: 'example',
    file:'{FIXTURE}',
    sha256:'SUM',
  }},
];
"""


def digest(text):
    return hashlib.sha256(text if isinstance(text, bytes) else text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def policy(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("policy")
    (root / "shantytown.toml").write_text(
        "[publication]\n[publication.denylist]\n"
        "internal-host = '\\b[a-z0-9.-]+\\.example\\.test\\b'\n")
    monkeypatch.setattr("shantytown.cli._default_root", lambda: root)
    monkeypatch.setattr(guard, "item_checker", lambda: lambda _: False)
    return root


class Repo:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q")
        self.git("config", "user.name", "Author")
        self.git("config", "user.email", "author@example.org")
        self.git("commit", "--allow-empty", "-qm", "base")

    def git(self, *args):
        return p.git(self.root, *args)

    def write(self, path, content):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content if isinstance(content, bytes) else content.encode())
        return file

    def add(self, path, content):
        file = self.write(path, content)
        self.git("add", "--", path)
        return file

    def commit(self, message="change"):
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def pinned(self, template=PLAIN, *, path=MANIFEST, new=NEW, value=None, fixture=FIXTURE):
        """Commit the old pair, then stage a new fixture and only its checksum."""
        self.add(fixture, OLD)
        self.add(path, template.replace("SUM", digest(OLD)))
        self.commit("old pair")
        self.add(fixture, new)
        self.add(path, template.replace("SUM", value or digest(new)))

    def check(self, refused=None, *, read=None):
        """The index first, then the same content as a commit."""
        read = read or self.git

        def expected():
            return pytest.raises(guard.Refused, match=refused) if refused else nullcontext()

        base = self.git("rev-parse", "HEAD")
        with expected():
            guard.staged(read, "update", public=True)
        head = self.commit()
        with expected():
            guard.commits(read, base, head)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_checksum_only_change_is_proved_from_its_own_tree(repo):
    repo.pinned()
    added = [line for line in repo.git("diff", "--cached", "--unified=0", "--", MANIFEST).splitlines()
             if line.startswith("+") and not line.startswith("+++")]
    assert added == [f"+    sha256:'{digest(NEW)}',"]
    repo.check()


@pytest.mark.parametrize("path,template", [
    ("tools/a.ts", f"const a = {{ sha256: 'SUM'\n, n: 1,\n\n file: \"{FIXTURE}\" }};\n"),
    ("tools/a.js", f"#!/usr/bin/env node's\nf({{\n'file': '{FIXTURE}',\nx: [1, {{}}],\n'sha256':\n'SUM'\n}})\n"),
    ("tools/a.json", f'{{"cases": [{{"file": "{FIXTURE}",\n"size": 3,\n"sha256": "SUM"}}]}}\n'),
    # Text that could be misread before the object must not hide or move it.
    ("tools/a.cjs", "const q = /['\"`/*]/g, h = a / 2, t = `it's ${f({a: `}`})} {`;\n"
     f"x = (a) / 2;\n/* ' { '{' } */\nv = [{{\nfile: '{FIXTURE}',\nn: 1,\nsha256: 'SUM',\n}}];\n"),
])
def test_other_plain_forms_are_proved(repo, path, template):
    repo.pinned(template, path=path)
    repo.check()


def both_new(repo, path, text, **files):
    """Stage a source and files that the base does not have."""
    for name, content in files.items():
        repo.add(name, content)
    repo.add(path, text)


PAIR = f"export const pin = {{\n  file: 'data.json',\n  sha256: '{digest(NEW)}',\n}};\n"
LINE = f"export const pin = {{ file: 'data.json', sha256: '{digest(NEW)}' }};\n"
JSON_PAIR = f'{{\n  "file": "data.json",\n  "sha256": "{digest(NEW)}"\n}}\n'


@pytest.mark.parametrize("path,text", [
    *((f"vendor/lib/pin{suffix}", PAIR) for suffix in (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")),
    ("vendor/lib/pin.ts", LINE), ("vendor/lib/pin.json", JSON_PAIR),
])
def test_new_file_field_needs_the_proof(repo, path, text):
    """Any text in a new file field used to admit any value beside it."""
    both_new(repo, path, text.replace(digest(NEW), FOREIGN), **{"data.json": NEW, "vendor/lib/data.json": OLD})
    repo.check("digest at ")


def test_checksum_key_beside_a_file_has_no_proof(repo):
    """Only sha256 says which bytes to compare, so the right value refuses too."""
    both_new(repo, "vendor/lib/pin.ts", PAIR.replace("sha256", "checksum"), **{"data.json": NEW})
    repo.check("digest at 3:14")


@pytest.mark.parametrize("files", [
    {"data.json": NEW},
    {"vendor/lib/data.json": NEW},
    {"data.json": NEW, "vendor/lib/data.json": OLD},
    {"data.json": OLD, "vendor/lib/data.json": NEW},
], ids=["root", "folder", "root-of-both", "folder-of-both"])
@pytest.mark.parametrize("path,text", [
    ("vendor/lib/pin.ts", PAIR), ("vendor/lib/pin.mjs", LINE), ("vendor/lib/pin.json", JSON_PAIR)])
def test_root_and_source_folder_are_the_two_places(repo, files, path, text):
    both_new(repo, path, text, **files)
    repo.check()


@pytest.mark.parametrize("name,place", [
    ("data.json", "vendor/other/data.json"), ("data.json", "vendor/data.json"),
    ("data.json", "vendor/lib/deep/data.json"), ("../data.json", "vendor/data.json"),
    ("./data.json", "vendor/lib/data.json"), ("../lib/data.json", "vendor/lib/data.json"),
])
def test_no_third_place_is_read(repo, name, place):
    both_new(repo, "vendor/lib/pin.ts", PAIR.replace("data.json", name), **{place: NEW})
    repo.check("digest at 3:12")


def check_wrong_then_right(repo, path, text=PAIR):
    """A foreign value refuses, the right one passes, each newly added."""
    base = repo.git("rev-parse", "HEAD")
    for value, refused in ((FOREIGN, "digest at "), (digest(NEW), None)):
        repo.git("reset", "-q", "--hard", base)
        both_new(repo, path, text.replace(digest(NEW), value), **{"data.json": NEW})
        repo.check(refused)


@pytest.mark.parametrize("name", [
    "pin\u00e9.ts", 'p"in.ts', "p\\in.ts", 'p "\u00e9.ts', "pin\x0c.ts", "pin.TS", "pin.Mjs"])
def test_source_name_in_any_spelling_needs_the_proof(repo, name):
    """Git quotes some names, and a quoted or capital name kept the older rule."""
    check_wrong_then_right(repo, "vendor/lib/" + name)


def test_json_name_in_capitals_needs_the_proof(repo):
    check_wrong_then_right(repo, "vendor/lib/pin.JSON", JSON_PAIR)
    both_new(repo, "vendor/lib/not.JSON", PAIR, **{"data.json": NEW})
    repo.check("digest at 3:12")


SETTINGS = [("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"), ("diff.dstPrefix", "z/"),
            ("color.ui", "always"), ("color.diff", "always")]


@pytest.mark.parametrize("name", ["pin.ts", "pin\u00e9.ts"])
@pytest.mark.parametrize("key,value", SETTINGS)
def test_git_settings_do_not_hide_the_source(repo, key, value, name):
    repo.git("config", key, value)
    check_wrong_then_right(repo, "vendor/lib/" + name)


@pytest.mark.parametrize("key,value", SETTINGS)
def test_git_settings_do_not_hide_the_source_in_a_merge(repo, key, value):
    main = repo.git("branch", "--show-current")
    repo.git("switch", "-qc", "side")
    repo.add("side", "side\n")
    repo.commit("side")
    repo.git("switch", "-q", main)
    repo.add("main", "main\n")
    repo.commit("main")
    repo.git("config", key, value)
    repo.git("merge", "--no-commit", "--no-ff", "side")
    both_new(repo, "vendor/lib/pin.ts", PAIR.replace(digest(NEW), FOREIGN), **{"data.json": NEW})
    with pytest.raises(guard.Refused, match="digest at 3:12"):
        guard.staged(repo.git, "merge", public=True)
    repo.add("vendor/lib/pin.ts", PAIR)
    guard.staged(repo.git, "merge", public=True)


def test_unquoted_separator_does_not_cut_the_source_name(repo):
    """Half of this name has no source type, and the file would lose its rule."""
    repo.git("config", "core.quotePath", "false")
    check_wrong_then_right(repo, "vendor/lib/pin\u2028.ts")


def test_git_settings_do_not_join_separate_hunks(repo):
    """Lines with an unchanged line between them are not beside each other."""
    text = "pin = {{\n  {}: 'x',\n  'n': 1,\n  'sha256': '{}',\n}}\n"
    repo.add("pin.py", text.format("'old'", "none"))
    repo.commit("old")
    repo.git("config", "diff.interHunkContext", "5")
    repo.add("pin.py", text.format("'file'", FOREIGN))
    repo.check("digest at 1:14")


def test_git_settings_do_not_hide_files_outside_the_folder(repo):
    """diff.relative drops every path above the folder that the reader runs in."""
    repo.git("config", "diff.relative", "true")
    both_new(repo, "pin.ts", PAIR.replace(digest(NEW), FOREIGN), **{"vendor/lib/data.json": NEW})
    repo.check("digest at 3:12", read=lambda *args: p.git(repo.root / "vendor/lib", *args))


def test_git_settings_do_not_add_the_text_of_a_submodule(repo):
    """Only the commit name of a submodule is published here, not its files."""
    (repo.root / "sub").mkdir()
    sub = Repo(repo.root / "sub")
    repo.git("-c", "advice.addEmbeddedRepo=false", "add", "--", "sub")
    repo.commit("link")
    repo.git("config", "diff.submodule", "diff")
    sub.add("note.txt", FOREIGN + "\n")
    sub.commit("note")
    repo.git("add", "--", "sub")
    repo.check()


def test_git_settings_do_not_skip_a_root_commit(repo):
    """A branch whose first parent line starts anew adds a root to the range."""
    base = repo.git("rev-parse", "HEAD")
    repo.git("config", "log.showRoot", "false")
    repo.git("switch", "-q", "--orphan", "anew")
    repo.add("note.txt", FOREIGN + "\n")
    repo.commit("root")
    repo.git("merge", "-q", "--allow-unrelated-histories", "-m", "merge", base)
    with pytest.raises(guard.Refused, match="digest at 1:1"):
        guard.commits(repo.git, base, repo.git("rev-parse", "HEAD"))


@pytest.mark.parametrize("fields", [
    f"file: 'data.json', sha256: '{FOREIGN}'", f"tag: 'x', sha256: '{FOREIGN}'", f"tool_sha256: '{FOREIGN}'"])
@pytest.mark.parametrize("header", ["+++ vendor/lib/pin.ts", '+++ "b/vendor/lib/pin.ts', '+++ "b/vendor/\\9.ts"'])
def test_no_evidence_counts_for_an_unknown_path(repo, fields, header):
    """An unreadable header must not be the way to the widest rule."""
    def unknown(*args):
        out = repo.git(*args)
        return out.replace("+++ b/vendor/lib/pin.ts", header) if "--unified=0" in args else out

    repo.add("vendor/lib/pin.ts", "const plain = 1;\n")
    repo.check(read=unknown)
    repo.add("vendor/lib/pin.ts", f"const pin = {{ {fields} }};\n")
    repo.check("digest at ", read=unknown)


def test_quoted_name_keeps_the_exceptions_of_its_real_path(repo):
    repo.add("tests/vector\u00e9.txt", FOREIGN + "\n")
    repo.add("caf\u00e9/uv.lock", f'sdist = {{ hash = "sha256:{FOREIGN}" }}\n')
    repo.check()
    repo.add("caf\u00e9/other.lock", f'sdist = {{ hash = "sha256:{FOREIGN}" }}\n')
    repo.check("digest at ")


@pytest.mark.parametrize("header,path", [
    ("b/a b.ts\t", "a b.ts"), ('"b/\\303\\251\\t\\"\\\\.ts"', '\u00e9\t"\\.ts'),
    ('"b/\\351.ts"', "\udce9.ts"), ("/dev/null", ""), ("", ""), ('"', ""), ('"b/a', ""),
    ('"b/a\\"', ""), ('"b/\\400.ts"', ""), ('"b/a"b"', ""), ('"a/x.ts"', ""), ("x.ts", ""),
])
def test_patch_path_is_the_real_name_or_unknown(header, path):
    assert guard._patch_path(header) == path


@pytest.mark.parametrize("state", ["untracked", "unstaged", "link"])
def test_file_in_the_source_folder_must_be_in_the_tree(repo, state):
    both_new(repo, "vendor/lib/pin.ts", PAIR)
    if state == "unstaged":
        repo.add("vendor/lib/data.json", OLD)
    if state == "link":
        repo.add("vendor/real.json", NEW)
        (repo.root / "vendor/lib/data.json").symlink_to("../real.json")
        repo.git("add", "--", "vendor/lib/data.json")
    else:
        repo.write("vendor/lib/data.json", NEW)
    repo.check("digest at 3:12")


@pytest.mark.parametrize("refused,value", [(None, None), ("digest at 1:13", FOREIGN)])
def test_checksum_only_change_is_proved_from_the_source_folder(repo, refused, value):
    repo.pinned(PLAIN.replace(FIXTURE, "data.json"), path="vendor/lib/pin.ts",
                fixture="vendor/lib/data.json", value=value)
    repo.check(refused)


@pytest.mark.parametrize("path,fields", [
    *(("vendor/lib/pin.ts", f"{name}: 'x', sha256: '{FOREIGN}'")
      for name in ("url", "tag", "ref", "version", "artifact")),
    ("vendor/lib/pin.ts", f"file: 'x', url: 'y', sha256: '{FOREIGN}'"),
    *(("vendor/lib/pin.ts", f"{key}: '{FOREIGN}'") for key in ("tool_sha256", "tool_sha", "tool_digest")),
    ("vendor/lib/pin.ts", f"file: 'x', tool_sha256: '{FOREIGN}'"),
    # No proof reads these types, so their file field counts as before.
    *((f"vendor/lib/pin.{suffix}", f"file: 'x', sha256: '{FOREIGN}'") for suffix in ("py", "jsx", "yaml")),
])
def test_evidence_that_cannot_be_proved_here_still_counts(repo, path, fields):
    both_new(repo, path, f"pin = {{ {fields} }}\n")
    repo.check()


@pytest.mark.parametrize("place", ["data.json", "vendor/lib/data.json"])
def test_new_pair_in_a_range_is_judged_by_its_own_tree(repo, place):
    base = repo.git("rev-parse", "HEAD")
    both_new(repo, "vendor/lib/pin.ts", PAIR)
    early = repo.commit("pair first")
    repo.add(place, NEW)
    head = repo.commit("file second")
    with pytest.raises(guard.Refused, match="digest at 3:12"):
        guard.commits(repo.git, base, head)
    guard.commits(repo.git, early, head)
    repo.git("reset", "-q", "--hard", base)
    repo.add(place, NEW)
    repo.commit("file first")
    both_new(repo, "vendor/lib/pin.ts", PAIR)
    repo.commit("pair second")
    repo.add(place, OLD)
    guard.commits(repo.git, base, repo.commit("file again"))


def test_executable_fixture_is_a_regular_file(repo):
    repo.pinned()
    (repo.root / FIXTURE).chmod(0o755)
    repo.git("update-index", "--chmod=+x", FIXTURE)
    repo.check()


@pytest.mark.parametrize("value", [FOREIGN, digest(OLD + " "), digest(NEW).upper()])
def test_wrong_checksum_is_refused(repo, value):
    repo.pinned(value=value)
    repo.check("digest at 1:13")


@pytest.mark.parametrize("new", [
    b"\xff\xfe binary \x00", b"\xe0\xa0 cut", b"one\r\ntwo\r\n", b"x" * (guard._PROOF_LIMIT + 1)
    if hasattr(guard, "_PROOF_LIMIT") else b"\xff",
], ids=["binary", "invalid-utf8", "crlf", "oversized"])
def test_bytes_a_text_reader_cannot_prove_are_refused(repo, new):
    """The checksum is right here, but the decoded text is not the blob."""
    repo.pinned(new=new)

    def lossy(*args):
        result = subprocess.run(["git", "-C", str(repo.root), *args], check=True,
                                capture_output=True, text=True, errors="replace")
        return result.stdout if "-z" in args or args[0] in {"show", "log"} else result.stdout.strip()

    repo.check("digest at 1:13", read=lossy)


def test_index_is_read_instead_of_the_working_directory(repo):
    repo.pinned()
    repo.write(FIXTURE, "unstaged\n")
    repo.write(MANIFEST, "unstaged\n")
    repo.check()


def test_fixture_bytes_only_in_the_working_directory_are_refused(repo):
    repo.pinned()
    repo.add(FIXTURE, OLD)
    repo.write(FIXTURE, NEW)
    repo.check("digest at 1:13")


@pytest.mark.parametrize("state", ["untracked", "intent", "deleted", "link", "linked-folder", "submodule", "folder"])
def test_fixture_must_be_one_tracked_regular_file(repo, state):
    repo.pinned()
    file = repo.root / FIXTURE
    repo.git("rm", "-q", "--cached", "--", FIXTURE)
    if state == "intent":
        repo.git("add", "--intent-to-add", "--", FIXTURE)
    elif state == "deleted":
        file.unlink()
    elif state == "link":
        repo.add("tests/real.json", NEW)
        file.unlink()
        file.symlink_to("../real.json")
        repo.git("add", "--", FIXTURE)
    elif state == "linked-folder":
        repo.add("tests/real/example.json", NEW)
        file.unlink()
        file.parent.rmdir()
        file.parent.symlink_to("real")
        repo.git("add", "--", "tests/fixtures")
    elif state == "submodule":
        head = repo.git("rev-parse", "HEAD")
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{head},{FIXTURE}")
    elif state == "folder":
        file.unlink()
        repo.add(FIXTURE + "/inner", NEW)
    repo.check("digest at 1:13")


def test_link_text_cannot_stand_for_the_fixture(repo):
    """A link blob holds its target, so that text has a provable checksum too."""
    repo.pinned()
    file = repo.root / FIXTURE
    file.unlink()
    file.symlink_to("target")
    repo.git("add", "--", FIXTURE)
    repo.add(MANIFEST, PLAIN.replace("SUM", digest("target")))
    repo.check("digest at 1:13")


@pytest.mark.parametrize("name", [
    "../" + FIXTURE, "tests/../" + FIXTURE, "./" + FIXTURE, "/" + FIXTURE, "tests//fixtures/example.json",
    FIXTURE + "/", "", "tests\\\\fixtures\\\\example.json", "tests/fixtures/\\x65xample.json",
    "tests/fixtures/example.json\t", "tests/fixtures/*.json", ":(glob)tests/**/example.json",
    "fixtures/example.json", "https://example.org/" + FIXTURE,
])
def test_only_a_plain_path_from_the_root_is_proved(repo, name):
    repo.pinned(PLAIN.replace(FIXTURE, name))
    repo.check("digest at 1:13")


def test_absolute_path_to_the_real_file_is_refused(repo):
    repo.pinned(PLAIN.replace(FIXTURE, str(repo.root / FIXTURE)))
    repo.check("digest at 1:13")


FILE = f"file: '{FIXTURE}'"


@pytest.mark.parametrize("template", [
    # Another object, or more than one that could fit.
    f"a = [{{ {FILE} }},\n{{\nn: 1,\nsha256: 'SUM'\n}}];\n",
    f"a = {{ {FILE},\nmeta: {{\nn: 1,\nsha256: 'SUM'\n}} }};\n",
    f"a = {{ meta: {{ {FILE} }},\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ file: 'other',\ncases: [{{ {FILE},\nn: 1,\nsha256: 'SUM'\n}}] }};\n",
    f"a = {{ cases: [{{ {FILE},\nn: 1,\nsha256: 'SUM'\n}}],\nfile }};\n",
    f"a = {{ cases: [{{ {FILE},\nn: 1,\nsha256: 'SUM'\n}}],\n'sha256': b }};\n",
    # No field at all: text in comments, strings, templates and expressions.
    f"a = {{\n// {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{\n/* {FILE}, */\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{\nnote: \"{FILE}, \",\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{\nnote: `{FILE}, `,\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{\nnote: /, {FILE}, /,\nn: 1,\nsha256: 'SUM'\n}};\n".replace("tests/fixtures/", ""),
    f"a = `{{ {FILE},\nn: 1,\nsha256: 'SUM'\n}}`;\n",
    f"/* a = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}} */\n",
    f"a = `${{f({{ {FILE},\nn: 1,\nsha256: 'SUM'\n}})}}`;\n",
    "a = {\nn: 1,\nsha256: 'SUM'\n};\n",
    # Two fields, in any spelling, and keys that can replace one.
    f"a = {{ {FILE},\nfile: 'other',\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\n'file': '{FIXTURE}',\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\nFile: 'other',\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM',\nn: 1,\nsha256: b\n}};\n",
    f"a = {{ {FILE},\nfile,\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\n...other,\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\n[name]: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\nget file() {{ return b; }},\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\n'\\x66ile': 'other',\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\nf\\u0069le: 'other',\nsha256: 'SUM'\n}};\n",
    # Values that are not one literal.
    f"a = {{ file: `{FIXTURE}`,\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ file: 'tests/' + 'fixtures/example.json',\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ file: '{FIXTURE}' + tail,\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"const name = '{FIXTURE}';\na = {{ file: name,\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ file: f('{FIXTURE}'),\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM' + tail\n}};\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'sha256-SUM'\n}};\n",
    f"a = {{ {FILE},\nn: 1,\nother: 'SUM'\n}};\n",
    f"a = {{ path: '{FIXTURE}',\nn: 1,\nsha256: 'SUM'\n}};\n",
    # Truncated or ambiguous source.
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n);\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n/* open\n",
    f"a = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\nb = 'open\n",
    f"if (a) /'/.test(b), /'/.test(c);\na ={{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"b = <p>x</p>;\na = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"// a\u2028\na = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n",
    f"// a\x0c\na = {{ {FILE},\nn: 1,\nsha256: 'SUM'\n}};\n",
])
def test_anything_but_one_literal_pair_is_refused(repo, template):
    repo.pinned(template)
    repo.check("digest")


@pytest.mark.parametrize("path,template", [
    ("tools/a.txt", PLAIN), ("tools/a.py", PLAIN.replace("//", "#")), ("tools/a.jsx", PLAIN),
    ("tools/a.json", PLAIN), ("tools/a.json", f'{{"file": "{FIXTURE}",\n"n": 1, // note\n"sha256": "SUM"}}\n'),
])
def test_unsupported_source_is_refused(repo, path, template):
    repo.pinned(template, path=path)
    repo.check("digest")


@pytest.mark.parametrize("before,after,refused", [
    ("sha256:'SUM',", f"sha256:'SUM', note:'{FOREIGN}',", "^[^;]*digest at 1:86$"),
    ("sha256:'SUM',", f"sha256:'SUM', // {FOREIGN}", "^[^;]*digest at 1:83$"),
    ("sha256:'SUM',", f"sha256:'SUM',\n    note:'{FOREIGN}',", "^[^;]*digest at 2:11$"),
    ("];\n", f"];\n\nconst note = '{FOREIGN}';\n", "^[^;]*digest at 2:15$"),
    ("sha256:'SUM',", "sha256:'SUM', token:'" + "a1" * 10 + "',", "^[^;]*token at 1:80$"),
    ("sha256:'SUM',", "sha256:'SUM', // node.example.test", "^[^;]*configured-internal-host at 1:83$"),
])
def test_every_other_finding_still_refuses(repo, before, after, refused):
    repo.pinned()
    repo.add(MANIFEST, PLAIN.replace(before, after).replace("SUM", digest(NEW)))
    repo.check(refused)


def test_configured_digest_class_still_refuses(repo, policy):
    config = policy / "shantytown.toml"
    config.write_text(config.read_text() + "digest = '[a-f0-9]{64}'\n")
    repo.pinned()
    repo.check("^[^;]*configured-digest at 1:13$")


def test_checksum_in_the_message_still_refuses(repo):
    repo.pinned()
    with pytest.raises(guard.Refused, match="commit message: digest"):
        guard.staged(repo.git, digest(NEW), public=True)


def test_second_pin_is_judged_alone(repo):
    other = "tests/fixtures/other.json"
    template = PLAIN + PLAIN.replace("cases", "more").replace(FIXTURE, other).replace("SUM", "TWO")
    repo.add(other, OLD)
    repo.pinned(template.replace("TWO", digest(OLD)))
    repo.add(MANIFEST, template.replace("SUM", digest(NEW)).replace("TWO", digest(NEW)))
    repo.check("^[^;]*digest at 1:13$")
    repo.git("reset", "-q", "--hard", "HEAD~1")
    repo.add(FIXTURE, NEW)
    repo.add(other, NEW)
    repo.add(MANIFEST, template.replace("SUM", digest(NEW)).replace("TWO", digest(NEW)))
    repo.check()


@pytest.mark.parametrize("broken", ["write-tree", "ls-tree", "show"])
def test_unreadable_tree_is_refused(repo, broken):
    repo.pinned()

    def read(*args):
        if args[0] == broken:
            raise OSError("unavailable")
        return repo.git(*args)

    with pytest.raises(guard.Refused, match="digest at 1:13"):
        guard.staged(read, "update", public=True)
    if broken != "write-tree":
        base = repo.git("rev-parse", "HEAD")
        with pytest.raises(guard.Refused, match="digest at 1:13"):
            guard.commits(read, base, repo.commit())


def test_replaced_object_is_refused(repo):
    """A local replacement changes what Git shows, not what it publishes."""
    repo.pinned(value=digest("local\n"))
    repo.write("local", "local\n")
    local = repo.git("hash-object", "-w", "local")
    repo.git("replace", repo.git("rev-parse", ":" + FIXTURE), local)
    assert repo.git("show", ":" + FIXTURE) == "local\n"
    repo.check("digest at 1:13")


def test_patch_line_must_be_the_post_image_line(repo):
    repo.pinned()

    def moved(*args):
        out = repo.git(*args)
        return out.replace("+6 @@", "+5 @@") if args[0] == "diff" else out

    with pytest.raises(guard.Refused, match="digest at 1:13"):
        guard.staged(moved, "update", public=True)


@pytest.mark.timeout(60)
def test_deeply_nested_source_is_read_in_one_pass():
    """Keeping every ancestor of every object needed gigabytes for this text."""
    assert guard._fixture_pins("{a:" * 100_000 + "1" + "}" * 100_000) == {}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("claim,refused", [("", None), ("  file: 1,\n", "digest at 1:13")])
def test_many_field_words_in_one_object_are_read_in_one_pass(repo, claim, refused):
    """Copying the rest of the entry for each word took quadratic time."""
    words = "const all = {\n  n: " + "file + " * 40_000 + "file,\n" + claim + "  cases: "
    repo.pinned(PLAIN.replace("const cases = ", words).replace("];\n", "]};\n"))
    started = time.process_time()
    with pytest.raises(guard.Refused, match=refused) if refused else nullcontext():
        guard.staged(repo.git, "update", public=True)
    assert time.process_time() - started < 2
    repo.check(refused)


def test_foreign_digest_cannot_borrow_a_proved_position(repo):
    """The patch and the tree can disagree if the index moves between reads."""
    repo.pinned()

    def raced(*args):
        out = repo.git(*args)
        return out.replace("+    sha256:'" + digest(NEW), "+    sha256:'" + FOREIGN) if args[0] == "diff" else out

    with pytest.raises(guard.Refused, match="digest at 1:13"):
        guard.staged(raced, "update", public=True)


def test_each_commit_is_judged_by_its_own_tree(repo):
    """A later commit cannot prove what an earlier one published."""
    repo.pinned()
    base = repo.git("rev-parse", "HEAD")
    repo.git("reset", "-q", "--", FIXTURE)
    early = repo.commit("checksum first")
    repo.git("add", "--", FIXTURE)
    head = repo.commit("fixture second")
    with pytest.raises(guard.Refused, match="digest at 1:13"):
        guard.commits(repo.git, base, head)
    guard.commits(repo.git, early, head)

    # The other order publishes the bytes before the checksum.
    repo.add(FIXTURE, "third\n")
    repo.commit("fixture first")
    repo.add(MANIFEST, PLAIN.replace("SUM", digest("third\n")))
    pair = repo.commit("checksum second")
    guard.commits(repo.git, head, pair)
    # A later fixture change does not undo the proof of the earlier commit.
    repo.add(FIXTURE, "fourth\n")
    guard.commits(repo.git, head, repo.commit("fixture again"))


def test_renamed_fixture_needs_the_new_path(repo):
    repo.pinned()
    repo.git("mv", "-f", FIXTURE, "tests/fixtures/renamed.json")
    repo.check("digest at 1:13")


def test_renamed_manifest_is_proved_at_its_new_path(repo):
    template = PLAIN.replace("    sha256", "    size: 1,\n    sha256")
    repo.pinned(template)
    repo.git("mv", MANIFEST, "tools/renamed.mjs")
    repo.check()


@pytest.mark.parametrize("proved", [True, False])
def test_merge_is_judged_by_the_merged_index(repo, proved):
    repo.add(FIXTURE, OLD)
    repo.add(MANIFEST, PLAIN.replace("SUM", digest(OLD)))
    base = repo.commit("old pair")
    main = repo.git("branch", "--show-current")
    repo.git("switch", "-qc", "side")
    repo.add("side", "side\n")
    repo.commit("side")
    repo.git("switch", "-q", main)
    repo.add("main", "main\n")
    repo.commit("main")
    repo.git("merge", "--no-commit", "--no-ff", "side")
    repo.add(MANIFEST, PLAIN.replace("SUM", digest(NEW)))
    if proved:
        repo.add(FIXTURE, NEW)
        guard.staged(repo.git, "merge", public=True)
    else:
        with pytest.raises(guard.Refused, match="digest at 1:13"):
            guard.staged(repo.git, "merge", public=True)
    # A recorded merge has no patch of its own; the commits after it do.
    repo.commit("merge")
    repo.add(FIXTURE, "third\n")
    repo.add(MANIFEST, PLAIN.replace("SUM", digest("third\n")))
    guard.commits(repo.git, base, repo.commit("after"))


def test_private_target_reads_no_proof(repo):
    repo.pinned(value=FOREIGN)
    reads = []

    def read(*args):
        reads.append(args[0])
        return repo.git(*args)

    guard.staged(read, "update", public=False)
    assert "ls-tree" not in reads


@pytest.mark.parametrize("proved", [True, False])
def test_commit_hook_and_push_use_the_same_proof(repo, tmp_path_factory, policy, monkeypatch, proved):
    """Both real entry points, each with its own Git reader."""
    monkeypatch.setenv("SHANTY_ROOT", str(policy))
    repo.add(FIXTURE, OLD)
    repo.add(MANIFEST, PLAIN.replace("SUM", digest(OLD)))
    base = repo.commit("old pair")
    job = tmp_path_factory.mktemp("jobs") / "job"
    repo.git("worktree", "add", "-qb", "job", str(job))
    assert job_commit.install(job, public=True) == "installed"
    (job / FIXTURE).write_text(NEW)
    (job / MANIFEST).write_text(PLAIN.replace("SUM", digest(NEW) if proved else FOREIGN))

    def commit(*options):
        return subprocess.run(["git", "-C", str(job), "commit", *options, "-am", "fix: update"],
                              capture_output=True, text=True)

    result = commit()
    assert (result.returncode == 0) is proved, result.stderr
    if not proved:
        assert "digest at 1:13" in result.stderr and FOREIGN not in result.stderr
        assert commit("--no-verify").returncode == 0

    repo.git("remote", "add", "origin", "https://github.com/owner/example.git")
    monkeypatch.setattr(p, "github", lambda url: {"visibility": "public"}
                        if url == "repos/owner/example" else {"sha": base})
    run = workspace.run_with_group_timeout

    def local_fetch(command, *args, **kwargs):
        if command[3] == "fetch":
            command = [*command[:-2], str(repo.root), base]
        return run(command, *args, **kwargs)

    monkeypatch.setattr(workspace, "run_with_group_timeout", local_fetch)
    pushes = []

    def push(*args):
        pushes.append(args)
        return 0, "", ""

    outcome, = workspace.push_every_remote(job, "HEAD", "topic", push_run=push)
    assert outcome.ok is proved, outcome.reason
    assert len(pushes) == proved
