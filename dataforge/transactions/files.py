"""Filesystem primitives shared by DataForge transaction apply/revert paths."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class SourceLockError(RuntimeError):
    """Raised when a source file lock cannot be acquired."""


def private_file_opener(path: str, flags: int) -> int:
    """Create snapshots and audit records with owner-only access from the first byte."""
    return os.open(path, flags, 0o600)


def fsync_parent_directory(path: Path) -> None:
    """Best-effort fsync of a path's parent directory after atomic replacement."""
    parent = path.resolve().parent
    try:
        fd = os.open(parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _linux_access_attributes(path: Path | int) -> dict[str, bytes]:
    return {
        name: os.getxattr(path, name)
        for name in os.listxattr(path)
        if name.startswith(("system.", "security."))
    }


def _preserve_access(source: Path, fd: int) -> None:
    acl = "system.posix_acl_access"
    try:
        original = source.stat()
    except FileNotFoundError:
        # A default directory ACL can give new files dormant named entries
        # even when their creation mode limits effective access to the owner.
        if sys.platform == "linux" and acl in os.listxattr(fd):
            os.removexattr(fd, acl)
        return

    if not stat.S_ISREG(original.st_mode):
        raise OSError("Atomic data replacement requires a regular file.")

    mode = stat.S_IMODE(original.st_mode)
    if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise PermissionError("Cannot replace a data file with special permission bits.")
    temporary = os.fstat(fd)
    if (temporary.st_uid, temporary.st_gid) != (original.st_uid, original.st_gid):
        os.fchown(fd, original.st_uid, original.st_gid)
    expected: dict[str, bytes] | None = None
    if sys.platform == "linux":
        expected = _linux_access_attributes(source)
        inherited = _linux_access_attributes(fd)
        if inherited.get(acl) != expected.get(acl):
            if acl in expected:
                os.setxattr(fd, acl, expected[acl])
            else:
                os.removexattr(fd, acl)
    os.fchmod(fd, mode)
    actual = os.fstat(fd)
    if (actual.st_uid, actual.st_gid, stat.S_IMODE(actual.st_mode)) != (
        original.st_uid,
        original.st_gid,
        mode,
    ):
        raise PermissionError("Cannot preserve the file's owner, group or mode.")
    if expected is not None and _linux_access_attributes(fd) != expected:
        raise PermissionError("Cannot preserve the file's access-control attributes.")


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Write bytes to ``path`` through an atomic same-directory replacement."""
    resolved = path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=resolved.parent, prefix=f".{resolved.name}.", suffix=".tmp"
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            if os.name == "posix":
                _preserve_access(resolved, fd)
            os.fsync(fd)
        os.replace(temp_path, resolved)
        fsync_parent_directory(resolved)
    finally:
        temp_path.unlink(missing_ok=True)


def lock_path_for(source_path: Path) -> Path:
    """Return the stable guard file for a source path."""
    digest = hashlib.sha256(str(source_path.resolve()).encode("utf-8")).hexdigest()[:24]
    return source_path.resolve().parent / ".dataforge" / "locks" / f"{digest}.v2"


def _acquire_file_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def source_path_lock(
    source_path: Path,
    *,
    timeout_seconds: float = 5.0,
) -> Iterator[None]:
    """Hold the OS lock until its descriptor closes, including on process exit."""
    lock_path = lock_path_for(source_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                _acquire_file_lock(fd)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourceLockError(
                        f"Timed out waiting for DataForge source lock: {source_path.resolve()}"
                    ) from exc
                time.sleep(min(0.05, remaining))
        legacy = lock_path.with_suffix(".lock")
        if legacy.exists():
            raise SourceLockError(
                f"An older DataForge lock exists at {legacy}. Stop older writers and verify "
                "that no process holds this target before an operator clears its legacy lock."
            )
        yield
    finally:
        # Keep the same inode for waiting and future processes.
        os.close(fd)
