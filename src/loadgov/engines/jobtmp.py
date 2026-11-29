"""The private TMPDIR of a `loadctl run` job (ILM-63): create it, and remove exactly that directory.

This deletes only a directory loadgov created itself: the client records the device and inode at
creation; removal needs the exact path directly under the configured base, a real directory (never a
symlink) with that identity, and no mount point at or below it (read from the mount table, bind mounts
of the same filesystem included). The tree is removed iteratively through directory descriptors with
`O_NOFOLLOW`, so a symlink inside it is unlinked, never followed. The base must be a real directory owned
by root with mode 1777; otherwise no private TMPDIR is made. Used by `loadctl run` (at job end) and by
the daemon (when the client died, see engines/jobs.py).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import tempfile

DIR_MODE = 0o700
BASE_MODE = 0o1777  # shared base: every user may create its own job dirs, nobody may remove another's
_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Refused(Exception):
    """The directory is not removed; the message is the reason (goes to the audit line)."""


def default_base() -> str:
    return os.path.join(tempfile.gettempdir(), "loadgov-jobs")


def job_dir_name(unit: str) -> str:
    """The name of a job's directory (ILM-65): `j` plus the first 12 hex characters of sha256 of the
    unit name (without `.scope`). Short on purpose: pytest and `tempfile` put Unix sockets below TMPDIR,
    and a socket path over 107 bytes fails with `AF_UNIX path too long` (the ILM-63 name was ~72 characters
    long with the default base). The client and the daemon both derive it, so the daemon can check it."""
    return "j" + hashlib.sha256(unit.removesuffix(".scope").encode()).hexdigest()[:12]


def legacy_dir_name(unit: str) -> str:
    """The ILM-63 (0.8.0) name, the unit name: accepted only for pending entries restored from state."""
    return unit.removesuffix(".scope")


def check_base(base: str) -> str | None:
    """Why `base` is not usable as the base directory, else None."""
    if not isinstance(base, str) or not base or "\0" in base or len(base) > 200:
        return "expected a non-empty path of at most 200 characters"
    if not os.path.isabs(base) or os.path.normpath(base) != base or base == "/":
        return "expected a normalised absolute path other than /"
    return None


def check_base_dir(st) -> str | None:
    """Why an existing base (its lstat) may not be used, else None: not a real root-owned 1777 directory."""
    if stat.S_ISLNK(st.st_mode):
        return "base is a symlink"
    if not stat.S_ISDIR(st.st_mode):
        return "base is not a directory"
    if st.st_uid != 0:
        return f"base is owned by uid {st.st_uid}, not root"
    if stat.S_IMODE(st.st_mode) != BASE_MODE:
        return f"base has mode {stat.S_IMODE(st.st_mode):04o}, not 1777"
    return None


def _make_base(base: str, lstat, fstat, hook=None) -> None:
    """Make the base as root without ever touching a path another user could have swapped: a plain
    `mkdir`, then open it with O_NOFOLLOW, check that what was opened is the root-owned directory at
    that path, and only then `fchmod` the descriptor. No chmod or chown by path."""
    try:
        os.mkdir(base, 0o700)
    except FileExistsError:
        return  # somebody made it first: the caller's checks decide whether it is usable
    if hook is not None:
        hook()  # test seam: the race window between mkdir and open
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st, ls = fstat(fd), lstat(base)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or (st.st_dev, st.st_ino) != (ls.st_dev, ls.st_ino):
            raise OSError("base changed while it was made")
        os.fchmod(fd, BASE_MODE)  # umask must not narrow it
    finally:
        os.close(fd)


def create(base: str, name: str, euid: int | None = None, lstat=os.lstat, fstat=os.fstat, _race=None) -> dict:
    """Make `base/name` (mode 0700) and return {"path", "dev", "ino"}. Raises OSError when it cannot:
    the name exists (never reused), the base is not a root-owned 1777 directory, or the base is missing
    and the caller is not root (only root creates it). `euid`, `lstat`, `fstat` and `_race` are test seams."""
    if os.sep in name or name in ("", ".", ".."):
        raise OSError(f"bad job directory name {name!r}")
    euid = os.geteuid() if euid is None else euid
    try:
        st = lstat(base)
    except FileNotFoundError:
        if euid != 0:
            raise OSError("base does not exist and only root creates it") from None
        _make_base(base, lstat, fstat, _race)
        st = lstat(base)
    if (why := check_base_dir(st)) is not None:
        raise OSError(why)
    path = os.path.join(base, name)
    os.mkdir(path, DIR_MODE)  # never follows a symlink at `path`: EEXIST
    st = lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"{path} is not a directory")
    if st.st_uid != euid or stat.S_IMODE(st.st_mode) != DIR_MODE:
        raise OSError(f"{path} is not owned by the caller with mode 0700")
    return {"path": path, "dev": st.st_dev, "ino": st.st_ino}


def mount_points(proc_root: str = "/proc") -> set[str]:
    """Every mount point of this process's mount namespace (`<proc_root>/self/mountinfo`). Unreadable:
    OSError, so the caller refuses to delete."""
    out = set()
    with open(os.path.join(proc_root, "self", "mountinfo")) as f:
        for line in f:
            parts = line.split(" ")
            if len(parts) > 4:
                out.add(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[4]))
    return out


def _inside(mounts: set[str], tops: tuple[str, ...]) -> str | None:
    for m in mounts:
        for t in tops:
            if m == t or m.startswith(t.rstrip("/") + "/"):
                return m
    return None


def _walk_remove(top_fd: int, top: str, dev: int, mounts: set[str]) -> int:
    """Remove everything below the directory `top_fd` (path `top`); returns the bytes freed. Iterative:
    an explicit stack of descriptors, so no tree depth can exhaust the interpreter, and every descriptor
    opened here is closed on every path. A subdirectory that is a known mount point or lies on another
    device is refused, not entered."""
    freed = 0
    opened: list[int] = []
    # frame: [fd, path, names still to do, name in the parent]
    frames: list[list] = []

    def names(fd: int) -> list[str]:
        with os.scandir(fd) as it:
            return [e.name for e in it]

    frames.append([top_fd, top, names(top_fd), ""])
    try:
        while frames:
            fd, path, todo, name = frames[-1]
            if not todo:
                frames.pop()
                if frames:
                    os.close(fd)
                    opened.remove(fd)
                    os.rmdir(name, dir_fd=frames[-1][0])
                continue
            entry = todo.pop()
            st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
            freed += st.st_blocks * 512
            if not stat.S_ISDIR(st.st_mode):  # files and symlinks (a symlink is unlinked, never followed)
                os.unlink(entry, dir_fd=fd)
                continue
            sub_path = os.path.join(path, entry)
            if sub_path in mounts or st.st_dev != dev:
                raise Refused(f"mount inside: {sub_path}")
            sub = os.open(entry, _OPEN, dir_fd=fd)
            opened.append(sub)
            sst = os.fstat(sub)
            if (sst.st_dev, sst.st_ino) != (st.st_dev, st.st_ino) or sst.st_dev != dev:
                raise Refused(f"mount inside: {sub_path}")
            frames.append([sub, sub_path, names(sub), entry])
    finally:
        for fd in opened:
            with contextlib.suppress(OSError):
                os.close(fd)
    return freed


def remove(base: str, path: str, dev: int, ino: int, proc_root: str = "/proc") -> int | None:
    """Remove the job directory `path`; returns the bytes freed, or None when it is already gone.
    Raises Refused (nothing removed) when it is not exactly the directory loadgov created, or a mount
    point lies at or below it."""
    if check_base(base) is not None:
        raise Refused(f"base {base!r} is unusable")
    if (
        not isinstance(path, str)
        or os.path.dirname(path) != base
        or os.path.basename(path) in ("", ".", "..")
    ):
        raise Refused("path is not directly under the base")
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refused(f"cannot stat: {e.strerror or e}") from None
    if stat.S_ISLNK(top.st_mode):
        raise Refused("top directory is a symlink")
    if not stat.S_ISDIR(top.st_mode):
        raise Refused("top is not a directory")
    if (top.st_dev, top.st_ino) != (dev, ino):
        raise Refused("device/inode differ from the one recorded at creation")
    try:
        mounts = mount_points(proc_root)
    except OSError as e:
        raise Refused(f"cannot read the mount table: {e.strerror or e}") from None
    real = os.path.realpath(path)
    if (m := _inside(mounts, (path, real))) is not None:
        raise Refused(f"mount inside: {m}")
    try:
        fd = os.open(path, _OPEN)
    except OSError as e:
        raise Refused(f"cannot open: {e.strerror or e}") from None
    try:
        st = os.fstat(fd)  # the descriptor, not the name: what we hold is what we checked
        if (st.st_dev, st.st_ino) != (dev, ino):
            raise Refused("device/inode differ from the one recorded at creation")
        freed = _walk_remove(fd, real, st.st_dev, mounts)
    except Refused:
        raise
    except OSError as e:
        raise Refused(f"removal failed: {e.strerror or e}") from None
    finally:
        os.close(fd)
    try:
        os.rmdir(path)
    except OSError as e:
        raise Refused(f"removal failed: {e.strerror or e}") from None
    return freed


def remove_mb(
    base: str, path: str, dev: int, ino: int, proc_root: str = "/proc"
) -> tuple[float | None, str | None]:
    """`remove` as the two audit values: (tmpdir_removed_mb, None) or (None, tmpdir_left reason).
    An already missing directory counts as removed with 0 MB. Never raises: any unexpected error is a
    `tmpdir_left` reason."""
    try:
        freed = remove(base, path, dev, ino, proc_root)
    except Refused as e:
        return None, str(e)[:200]
    except Exception as e:  # noqa: BLE001 - the delete path must always end in an audited answer
        return None, f"removal failed: {type(e).__name__}: {e}"[:200]
    return round((freed or 0) / 2**20, 1), None
