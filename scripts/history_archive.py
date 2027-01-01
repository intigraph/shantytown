"""Atomic archive publication that preserves private relocated citations."""
import os
import hashlib
import re
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import fcntl
from contextlib import contextmanager


def _private_digest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o077 or before.st_nlink != 1):
            raise ValueError("refused non-private archive version")
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("archive version changed during read")
        return digest


def _origin(target):
    key = hashlib.sha256(target.name.encode()).hexdigest()
    return target.parent / ('.history-origin-' + key)


def _recaptured(path, target):
    match = re.fullmatch(re.escape(path.name) + r'\.recaptured-([0-9a-f]{12,64})', target.name)
    return match.group(1) if match else None


def _sync_directory(path):
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _preserve(target, saved, expected):
    """Keep exact predecessor bytes, exclusively, before changing a citation."""
    try:
        if _private_digest(saved) != expected:
            raise ValueError("archive predecessor differs; retain it")
        return
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(prefix='.history-save-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as outgoing:
            incoming_fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(incoming_fd, 'rb') as incoming:
                shutil.copyfileobj(incoming, outgoing)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        if _private_digest(temporary) != expected:
            raise ValueError("archive predecessor changed; no publication")
        try:
            os.link(temporary, saved, follow_symlinks=False)
        except FileExistsError:
            if _private_digest(saved) != expected:
                raise ValueError("archive predecessor raced; retain it")
        Path(temporary).unlink()
        _sync_directory(target.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _faults(path, target, metadata, parent):
    """Name what is wrong, split by whether the owner can repair it in place.

    One undifferentiated refusal hid the cause for thousands of runs: a wrong
    target and a target directory left at the umask default read the same.
    """
    layout, modes = [], []
    if target.name != path.name and _recaptured(path, target) is None:
        layout.append('target file name differs')
    if target.parent.name != path.parent.name:
        layout.append('target directory name differs')
    if not stat.S_ISREG(metadata.st_mode):
        layout.append('target is not a regular file')
    if metadata.st_uid != os.getuid() or parent.st_uid != os.getuid():
        layout.append('target has another owner')
    if metadata.st_nlink != 1:
        layout.append(f'target has {metadata.st_nlink} hard links')
    if parent.st_mode & 0o077:
        modes.append(f'target directory mode is {stat.S_IMODE(parent.st_mode):04o}, need 0700')
    if metadata.st_mode & 0o077:
        modes.append(f'target file mode is {stat.S_IMODE(metadata.st_mode):04o}, need 0600')
    return layout, modes


def _refusal(path, faults):
    return ValueError(f"refused non-private or mismatched archive relocation: {path} "
                      f"({'; '.join(faults)})")


def destination(path):
    """Pin a relocated leaf; never follow an arbitrary writable symlink."""
    path = Path(path)
    if not path.is_symlink():
        return path, None
    link = os.readlink(path)
    target = path.resolve(strict=True)
    layout, modes = _faults(path, target, target.stat(), target.parent.stat())
    if layout or modes:
        raise _refusal(path, layout + modes)
    suffix = _recaptured(path, target)
    if suffix:
        # The suffix identifies the ORIGINAL bytes. Later natural scrubs must
        # keep the same citation, so retain that origin and every predecessor.
        origin = _origin(target)
        try:
            digest = _private_digest(origin)
        except FileNotFoundError:
            digest = _private_digest(target)
        if not digest.startswith(suffix):
            raise ValueError("recaptured archive digest does not match suffix")
    return target, link


def make_private(path):
    """Remove group/other access from a correctly laid out relocation.

    Explicit repair only; publication never calls this. The owner-only check is
    met, not relaxed: bits are only removed, every other fault still refuses
    before anything changes, and destination() must accept the result.
    """
    path = Path(path)
    if not path.is_symlink():
        return False
    target = path.resolve(strict=True)
    metadata, parent = target.stat(), target.parent.stat()
    layout, modes = _faults(path, target, metadata, parent)
    if layout:
        raise _refusal(path, layout + modes)
    if not modes:
        return False
    # Hold both inodes, so a swapped path cannot redirect a chmod.
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        leaf = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(leaf, 'rb') as stream:
            held = os.fstat(stream.fileno()), os.fstat(directory)
            if [(i.st_dev, i.st_ino) for i in held] != [
                    (i.st_dev, i.st_ino) for i in (metadata, parent)]:
                raise ValueError(f"archive relocation changed during repair: {path}")
            suffix = _recaptured(path, target)
            if suffix:
                try:
                    digest = _private_digest(_origin(target))
                except FileNotFoundError:
                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                if not digest.startswith(suffix):
                    raise ValueError("recaptured archive digest does not match suffix")
            os.fchmod(directory, stat.S_IMODE(parent.st_mode) & ~0o077)
            os.fchmod(stream.fileno(), stat.S_IMODE(metadata.st_mode) & ~0o077)
    finally:
        os.close(directory)
    destination(path)
    return True


@contextmanager
def _publication_lock(target):
    # Persistent per-leaf lock: never unlink it, which could give a second
    # publisher a different inode while the first still holds the old lock.
    key = hashlib.sha256(target.name.encode()).hexdigest()
    lock = target.parent / ('.history-publish-' + key + '.lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError('refused unsafe archive publication lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('archive publication already in progress') from error
        yield
    finally:
        os.close(fd)


def _publish_locked(path, writer, target, link, durable=False):
    if link is not None and _recaptured(path, target):
        digest = _private_digest(target)
        origin = _origin(target)
        if not origin.exists():
            _preserve(target, origin, digest)
        _preserve(target, target.parent / ('.history-preserved-' + digest), digest)
    fd, temporary = tempfile.mkstemp(prefix='.history-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            writer(stream)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        # A retargeted citation must not redirect a publication already staged.
        current, current_link = destination(path)
        if current != target or current_link != link:
            raise ValueError(f"archive citation changed during publication: {path}")
        os.replace(temporary, target)
        if durable:
            _sync_directory(target.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def publish(path, writer, durable=False):
    """Replace a private leaf. `durable` returns only when it is on the disk.

    A caller that then writes a record about this leaf needs that: a relocated
    leaf can be on another filesystem, so after a crash the record could be
    there without the bytes it describes.
    """
    path = Path(path)
    target, link = destination(path)
    with _publication_lock(target):
        # The citation may have changed while selecting/acquiring its lock.
        if destination(path) != (target, link):
            raise ValueError(f'archive citation changed before publication: {path}')
        _publish_locked(path, writer, target, link, durable)


def atomic_write(path, data, durable=False):
    publish(path, lambda stream: stream.write(data), durable)


def read_prefix(stream, size, digest):
    """Hash the next `size` bytes; False when the stream is shorter."""
    while size:
        chunk = stream.read(min(size, 1 << 20))
        if not chunk:
            return False
        digest.update(chunk)
        size -= len(chunk)
    return True


def extend(path, keep, expected, data):
    """Keep the first `keep` bytes of a private leaf and put `data` after them.

    Returns the running sha256 of the kept bytes, or None when they are not the
    `expected` ones; then nothing was written. Rewriting a whole derivative for a
    few new records cost more than cleaning them. An interrupted append leaves
    the kept prefix intact, so a later call can prove it and continue.

    The data is on the disk when this returns. The caller's record of the append
    is a small new file that reached the disk first: after a crash it called the
    old, shorter derivative current, and the last records stayed missing.
    """
    path = Path(path)
    target, link = destination(path)
    with _publication_lock(target):
        if destination(path) != (target, link):
            raise ValueError(f'archive citation changed before publication: {path}')
        with open(os.open(target, os.O_RDWR | os.O_NOFOLLOW), 'r+b') as stream:
            digest = hashlib.sha256()
            if not read_prefix(stream, keep, digest) or digest.hexdigest() != expected:
                return None
            info = os.fstat(stream.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and info.st_nlink == 1 and not info.st_mode & 0o077
                    and not (link is not None and _recaptured(path, target))):
                stream.truncate(keep)
                stream.seek(keep)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                return digest

            # Changing these bytes in place would change a second hard link, keep
            # a public mode or lose a predecessor that has to be retained.
            def write(outgoing):
                stream.seek(0)
                left = keep
                while left:
                    chunk = stream.read(min(left, 1 << 20))
                    if not chunk:
                        raise ValueError(f'archive changed during publication: {path}')
                    outgoing.write(chunk)
                    left -= len(chunk)
                outgoing.write(data)
            _publish_locked(path, write, target, link, durable=True)
            return digest


def copy_archive(source, path):
    target, _ = destination(path)
    if target.resolve() == Path(source).resolve():
        raise ValueError(f"refused capture destination pointing to source: {path}")
    def write(stream):
        with open(source, 'rb') as incoming:
            metadata = os.fstat(incoming.fileno())
            shutil.copyfileobj(incoming, stream)
            stream.flush()
            os.utime(stream.fileno(), ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    publish(path, write)


if __name__ == '__main__':
    try:
        copy_archive(sys.argv[1], sys.argv[2])
    except (OSError, ValueError) as error:
        print(f'FAILED archive publication: {error}', file=sys.stderr)
        sys.exit(1)
