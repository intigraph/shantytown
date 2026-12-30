import hashlib
import os

import pytest

from shantytown.skill_snapshot import SkillPin, verified_snapshot


NAME = "sprint-pages"
DOC = b"---\nname: sprint-pages\ndescription: Synthetic sprint notes\n---\n# Sprint one\n"
FILES = {"SKILL.md": DOC, "refs/example.txt": b"example\r\n"}
PIN = SkillPin(NAME, "v1", tuple((key, hashlib.sha256(value).hexdigest())
                                for key, value in FILES.items()))


@pytest.fixture
def source(tmp_path):
    skill = tmp_path / "v1" / NAME
    for path, data in FILES.items():
        target = skill / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return skill


@pytest.mark.parametrize("path", FILES)
def test_same_path_change_cannot_replace_verified_bytes(tmp_path, source, path):
    prior = verified_snapshot(tmp_path, NAME, "v1", (PIN,))
    assert prior.pin == PIN
    changed = DOC.replace(b"Sprint one", b"Sprint two")
    (source / path).write_bytes(changed)
    with pytest.raises(ValueError, match="content mismatch"):
        verified_snapshot(tmp_path, NAME, "v1", (PIN,))
    assert dict(prior.files) == FILES
    assert (source / path).read_bytes() == changed


@pytest.mark.parametrize("entry", ["extra", "empty", "missing", "fifo", "hardlink"])
def test_exact_inventory(tmp_path, source, entry):
    ref = source / "refs/example.txt"
    if entry == "extra":
        (source / "extra").write_bytes(b"")
    elif entry == "empty":
        (source / "empty").mkdir()
    elif entry == "hardlink":
        (tmp_path / "alias").hardlink_to(ref)
    else:
        ref.unlink()
        if entry == "fifo":
            os.mkfifo(ref)
    with pytest.raises(ValueError):
        verified_snapshot(tmp_path, NAME, "v1", (PIN,))


@pytest.mark.parametrize("path", [".", "v1", "v1/sprint-pages", "v1/sprint-pages/refs",
                                  "v1/sprint-pages/SKILL.md"])
def test_symlink_even_to_identical_contents(tmp_path, source, path):
    root = tmp_path / "fixture"
    root.mkdir()
    (tmp_path / "v1").rename(root / "v1")
    target = root / path
    moved = target.rename(tmp_path / "moved")
    target.symlink_to(moved)
    with pytest.raises(OSError):
        verified_snapshot(root, NAME, "v1", (PIN,))


@pytest.mark.parametrize("bad", ["", ".", "..", "/outside", "../other", "a//b", "a/./b",
                                 "a\\b", "a\x00b", ".hidden", "trail.", "a:b"])
def test_unsafe_names(tmp_path, bad):
    with pytest.raises(ValueError, match="unsafe"):
        verified_snapshot(tmp_path, bad, "v1", ())
    with pytest.raises(ValueError, match="unsafe"):
        verified_snapshot(tmp_path, NAME, bad, ())
    pin = PIN._replace(files=PIN.files + ((bad, PIN.files[0][1]),))
    with pytest.raises(ValueError, match="unsafe"):
        verified_snapshot(tmp_path, NAME, "v1", (pin,))


@pytest.mark.parametrize("approved", [(), (PIN, PIN), (PIN, PIN._replace(name=NAME.upper())),
                                      (PIN._replace(version="v2"),)])
def test_requires_unique_approval(tmp_path, source, approved):
    with pytest.raises(ValueError, match="one exact"):
        verified_snapshot(tmp_path, NAME, "v1", approved)


@pytest.mark.parametrize("files", [PIN.files[1:], PIN.files * 2, (("SKILL.md", "bad"),),
                                   PIN.files + (("Refs/other", PIN.files[0][1]),)])
def test_invalid_inventory(tmp_path, files):
    with pytest.raises(ValueError):
        verified_snapshot(tmp_path, NAME, "v1", (PIN._replace(files=files),))
