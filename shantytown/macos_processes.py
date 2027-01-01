"""Whether one of our processes uses a tree, read from libproc where there is no procfs.

macOS has no /proc, so `event_cleanup.in_use` answered "process state unknown"
for every tree and no ended job's worktree was ever removed on a Mac. This asks
the kernel the same question the Linux path asks procfs: the working directory
and open files of each process this user owns, with the same rule for doubt.
An unreadable owner blocks; an unreadable process blocks only when its
executable identifies a crew tool; a failed process listing blocks.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
from pathlib import Path

PROC_ALL_PIDS = 1
PROC_PIDLISTFDS = 1
PROC_PIDTBSDINFO = 3
PROC_PIDVNODEPATHINFO = 9
PROC_PIDT_SHORTBSDINFO = 13
PROC_PIDFDVNODEPATHINFO = 2
PROX_FDTYPE_VNODE = 1
SZOMB = 5
MAXPATHLEN = 1024
PROC_PIDPATHINFO_MAXSIZE = 4 * MAXPATHLEN

# Layouts from <sys/proc_info.h>. Each read checks that the kernel filled the
# whole structure, so a layout this file does not know reads as unreadable,
# never as an idle process.
SHORTBSDINFO_SIZE = 64          # struct proc_bsdshortinfo
SHORTBSDINFO_STATUS = 12        # pbsi_status
SHORTBSDINFO_UID = 36           # pbsi_uid, the effective uid
BSDINFO_SIZE = 136              # struct proc_bsdinfo
BSDINFO_PID = 12                # pbi_pid
BSDINFO_START = 120             # pbi_start_tvsec, then pbi_start_tvusec
VNODE_INFO_SIZE = 152           # struct vnode_info, before vip_path
VNODE_INFO_PATH_SIZE = VNODE_INFO_SIZE + MAXPATHLEN
VNODEPATHINFO_SIZE = 2 * VNODE_INFO_PATH_SIZE   # pvi_cdir, then pvi_rdir
FILEINFO_SIZE = 24              # struct proc_fileinfo, before the vnode path
FDVNODEPATH_SIZE = FILEINFO_SIZE + VNODE_INFO_PATH_SIZE
FDINFO_SIZE = 8                 # struct proc_fdinfo: proc_fd, proc_fdtype


class Gone(Exception):
    """The process or descriptor ended while it was being read."""


def _path(raw, offset):
    name = raw[offset:offset + MAXPATHLEN].split(b'\0', 1)[0]
    return Path(os.fsdecode(name)) if name else None


class Libproc:
    """Thin reads over libproc; every failure is an OSError carrying errno."""

    def __init__(self, lib=None):
        if lib is None:
            name = ctypes.util.find_library('proc')
            if name is None:
                raise OSError(errno.ENOENT, 'libproc not found')
            lib = ctypes.CDLL(name, use_errno=True)
        self.lib = lib

    def _fail(self, what):
        code = ctypes.get_errno()
        if code == errno.ESRCH:
            raise Gone(what)
        raise OSError(code or errno.EIO, what)

    def pids(self):
        need = self.lib.proc_listpids(PROC_ALL_PIDS, 0, None, 0)
        if need <= 0:
            self._fail('process list')
        for _ in range(4):
            count = need // 4 + 256
            buf = (ctypes.c_int * count)()
            got = self.lib.proc_listpids(PROC_ALL_PIDS, 0, buf, ctypes.sizeof(buf))
            if got <= 0:
                self._fail('process list')
            # A full buffer may have dropped processes started since sizing it.
            if got < ctypes.sizeof(buf):
                return [pid for pid in buf[:got // 4] if pid > 0]
            need = got * 2
        raise OSError(errno.EOVERFLOW, 'process list keeps growing')

    def _info(self, pid, flavor, size, what):
        buf = ctypes.create_string_buffer(size)
        got = self.lib.proc_pidinfo(pid, flavor, 0, buf, size)
        if got <= 0:
            self._fail(what)
        if got != size:
            raise OSError(errno.EIO, f'{what}: short read')
        return buf.raw

    def owner(self, pid):
        """(effective uid, zombie) of a process."""
        raw = self._info(pid, PROC_PIDT_SHORTBSDINFO, SHORTBSDINFO_SIZE, 'owner')
        status = int.from_bytes(raw[SHORTBSDINFO_STATUS:SHORTBSDINFO_STATUS + 4], 'little')
        uid = int.from_bytes(raw[SHORTBSDINFO_UID:SHORTBSDINFO_UID + 4], 'little')
        return uid, status == SZOMB

    def started(self, pid):
        """When the process started, in whole microseconds since 1970 (UTC)."""
        raw = self._info(pid, PROC_PIDTBSDINFO, BSDINFO_SIZE, 'start time')
        if int.from_bytes(raw[BSDINFO_PID:BSDINFO_PID + 4], 'little') != pid:
            raise OSError(errno.EIO, 'start time: another process answered')
        seconds, micros = (int.from_bytes(raw[at:at + 8], 'little')
                           for at in (BSDINFO_START, BSDINFO_START + 8))
        if not seconds or micros >= 1_000_000:
            raise OSError(errno.EIO, 'start time: malformed')
        return seconds * 1_000_000 + micros

    def executable(self, pid):
        buf = ctypes.create_string_buffer(PROC_PIDPATHINFO_MAXSIZE)
        if self.lib.proc_pidpath(pid, buf, PROC_PIDPATHINFO_MAXSIZE) <= 0:
            return None
        exe = Path(os.fsdecode(buf.value))
        return exe if exe.is_absolute() else None

    def cwd(self, pid):
        raw = self._info(pid, PROC_PIDVNODEPATHINFO, VNODEPATHINFO_SIZE, 'cwd')
        return _path(raw, VNODE_INFO_SIZE)

    def files(self, pid):
        """Paths of the open vnode descriptors; a descriptor closed meanwhile is skipped."""
        need = self.lib.proc_pidinfo(pid, PROC_PIDLISTFDS, 0, None, 0)
        if need <= 0:
            self._fail('descriptors')
        size = need + 64 * FDINFO_SIZE
        buf = ctypes.create_string_buffer(size)
        got = self.lib.proc_pidinfo(pid, PROC_PIDLISTFDS, 0, buf, size)
        if got <= 0:
            self._fail('descriptors')
        if got >= size:
            raise OSError(errno.EOVERFLOW, 'descriptors: table grew while read')
        raw = buf.raw
        for at in range(0, got - got % FDINFO_SIZE, FDINFO_SIZE):
            fd = int.from_bytes(raw[at:at + 4], 'little', signed=True)
            kind = int.from_bytes(raw[at + 4:at + 8], 'little')
            if kind != PROX_FDTYPE_VNODE:
                continue
            info = ctypes.create_string_buffer(FDVNODEPATH_SIZE)
            n = self.lib.proc_pidfdinfo(pid, fd, PROC_PIDFDVNODEPATHINFO, info, FDVNODEPATH_SIZE)
            if n <= 0:
                if ctypes.get_errno() == errno.EBADF:
                    continue
                self._fail('descriptor')
            if n != FDVNODEPATH_SIZE:
                raise OSError(errno.EIO, 'descriptor: short read')
            path = _path(info.raw, FILEINFO_SIZE + VNODE_INFO_SIZE)
            if path is not None:
                yield path


def in_use(path, procs=None):
    """True, False or None (unknown), with the rule `event_cleanup.in_use` keeps on Linux."""
    from .event_cleanup import crew_tool, inside, noncrew_identity
    roots = {Path(path).absolute()}
    try:
        # The kernel names files by their real path (/private/var, not /var).
        roots.add(Path(path).resolve())
    except OSError:
        pass
    try:
        procs = Libproc() if procs is None else procs
        pids = procs.pids()
    except (OSError, Gone):
        return None
    me = os.getuid()
    unknown = False
    for pid in pids:
        try:
            uid, zombie = procs.owner(pid)
        except Gone:
            continue
        except OSError:
            # Ownership unreadable: it may be ours, so its use is unknown.
            unknown = True
            continue
        # Zombies hold no files; foreign processes do not establish our use.
        if uid != me or zombie:
            continue
        exe = procs.executable(pid)
        if noncrew_identity(exe):
            continue
        unreadable = False
        try:
            # A known cwd counts before an unreadable descriptor table can.
            for read in (lambda: [procs.cwd(pid)], lambda: procs.files(pid)):
                try:
                    for target in read():
                        if target is not None and target.is_absolute() and any(
                                inside(target, root) for root in roots):
                            return True
                except OSError:
                    unreadable = True
        except Gone:
            continue
        if unreadable and crew_tool(exe):
            unknown = True
    return None if unknown else False
