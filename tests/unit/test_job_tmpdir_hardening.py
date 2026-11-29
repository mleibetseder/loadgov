# ruff: noqa: F811
"""ILM-63 review blockers: mount points, the base directory, deep trees and failing removals, compat shims.
Everything under tmp_path; mountinfo and ownership are faked."""

import os
import stat
import sys
import types

import pytest
from test_job_tmpdir import (  # noqa: F401 - fixtures are imported on purpose
    RHost,
    _not_nested,
    as_root_lstat,
    audit,
    daemon_with,
    mk,
    procs,
    register,
    run_once,
    set_mountinfo,
)
from test_run import UNIT, call, go, stamp, wire

from loadgov.config import JobsConfig
from loadgov.engines import jobtmp

# ---- blocker 1: mount points, also bind mounts of the same filesystem --------------------------------


def fake_proc(tmp_path, *mountpoints):
    """A /proc whose mountinfo lists the root and the given mount points (all on one device)."""
    d = tmp_path / "fakeproc" / "self"
    d.mkdir(parents=True, exist_ok=True)
    lines = ["1 0 8:1 / / rw - ext4 /dev/sda1 rw"]
    lines += [f"{40 + i} 1 8:1 /src {m} rw - ext4 /dev/sda1 rw" for i, m in enumerate(mountpoints)]
    (d / "mountinfo").write_text("\n".join(lines) + "\n")
    return str(tmp_path / "fakeproc")


def tree(base, name="u1"):
    t = mk(base, name)
    for sub in ("sub", "other"):
        os.makedirs(os.path.join(t["path"], sub))
        with open(os.path.join(t["path"], sub, "f"), "w") as f:
            f.write("x")
    return t


def test_a_mount_point_below_the_job_dir_refuses_everything(tmp_path):
    base = str(tmp_path / "base")
    t = tree(base)
    proc = fake_proc(tmp_path, t["path"] + "/sub")  # a bind mount: same st_dev as the rest
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"], proc)
    assert mb is None and left.startswith("mount inside")
    assert os.path.exists(t["path"] + "/sub/f") and os.path.exists(t["path"] + "/other/f")


def test_a_mount_at_the_job_dir_or_with_an_escaped_name_refuses(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "u1")
    os.mkdir(t["path"] + "/with space")
    open(t["path"] + "/with space/f", "w").close()
    for mp in (t["path"], t["path"] + "/with\\040space"):
        left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"], fake_proc(tmp_path, mp))[1]
        assert left.startswith("mount inside")
    assert os.path.exists(t["path"] + "/with space/f")


def test_an_unrelated_mount_does_not_block_and_an_unreadable_table_does(tmp_path):
    base = str(tmp_path / "base")
    t = tree(base)
    proc = fake_proc(tmp_path, base + "/u10", "/mnt/elsewhere")  # a name prefix is not a path prefix
    assert jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"], proc)[1] is None
    t2 = tree(base, "u2")
    mb, left = jobtmp.remove_mb(base, t2["path"], t2["dev"], t2["ino"], str(tmp_path / "no-proc"))
    assert mb is None and "mount table" in left and os.path.exists(t2["path"] + "/sub/f")


def test_the_walk_refuses_a_subdirectory_on_another_device(tmp_path, monkeypatch):
    base = str(tmp_path / "base")
    t = tree(base)
    real_stat = os.stat

    def other_dev(p, *a, dir_fd=None, follow_symlinks=True):
        st = real_stat(p, *a, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if p == "sub":
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_ino=st.st_ino, st_dev=st.st_dev + 1, st_blocks=0
            )
        return st

    monkeypatch.setattr(os, "stat", other_dev)
    left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"], fake_proc(tmp_path))[1]
    assert left.startswith("mount inside")
    assert os.path.exists(t["path"] + "/sub/f")


# ---- blocker 2: the base -----------------------------------------------------------------------------


def test_a_missing_base_is_made_by_root_as_1777_and_never_by_another_user(tmp_path):
    base = str(tmp_path / "b1")
    mk(base, "u1")
    assert stat.S_IMODE(os.lstat(base).st_mode) == 0o1777
    with pytest.raises(OSError, match="only root creates"):
        mk(str(tmp_path / "b2"), "u1", euid=1000)
    assert not os.path.exists(tmp_path / "b2")


def test_a_symlinked_base_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    real.chmod(0o1777)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(OSError, match="symlink"):
        mk(str(tmp_path / "link"), "u1")
    assert os.listdir(real) == []


def test_a_base_owned_by_another_user_is_refused(tmp_path):
    base = tmp_path / "b"
    base.mkdir()
    base.chmod(0o1777)
    with pytest.raises(OSError, match="owned by uid 1234"):
        mk(str(base), "u1", lstat=lambda p: as_root_lstat(p, uid=1234))
    assert os.listdir(base) == []


@pytest.mark.parametrize("mode", [0o755, 0o777, 0o775, 0o770, 0o1755])
def test_a_base_without_the_sticky_bit_or_not_1777_is_refused(tmp_path, mode):
    base = tmp_path / "b"
    base.mkdir()
    base.chmod(mode)
    with pytest.raises(OSError, match="not 1777"):
        mk(str(base), "u1")
    assert os.listdir(base) == []


def test_the_job_dir_must_belong_to_the_caller_with_mode_0700(tmp_path):
    base = str(tmp_path / "b")
    mk(base, "ok")
    with pytest.raises(OSError, match="not owned by the caller"):
        mk(base, "u2", lstat=lambda p: as_root_lstat(p, uid=0 if p == base else 77))


def test_an_unusable_base_means_no_private_tmpdir_and_a_stderr_line(
    fake_host, tmp_path, monkeypatch, procs, capsys
):
    host = fake_host("calm")
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    d = daemon_with(host, tmp_path / "d", JobsConfig(tmpdir_base=str(tmp_path / "link")))
    wire(monkeypatch, d)
    monkeypatch.delenv("TMPDIR", raising=False)
    h = RHost(host, procs().pid)
    assert run_once(monkeypatch, d, h) == 0
    err = capsys.readouterr().err
    assert "TMPDIR" not in h.launched[0][1] and os.listdir(real) == []
    assert "no private TMPDIR" in err and "symlink" in err


# ---- blocker 3: depth, and a failing removal never crashes the caller --------------------------------


def test_a_tree_deeper_than_the_recursion_limit_is_removed_without_leaking_descriptors(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "deep")
    fd = os.open(t["path"], os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(sys.getrecursionlimit() + 30):
            os.mkdir("d", dir_fd=fd)
            nxt = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)
    before = len(os.listdir("/proc/self/fd"))
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])
    assert left is None and not os.path.exists(t["path"])
    assert len(os.listdir("/proc/self/fd")) <= before  # the walk left no descriptor open


def test_an_unexpected_error_is_a_tmpdir_left_reason_not_a_crash(tmp_path, monkeypatch):
    base = str(tmp_path / "base")
    t = tree(base)

    def boom(*_a, **_k):
        raise RuntimeError("surprise")

    monkeypatch.setattr(jobtmp, "_walk_remove", boom)
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])
    assert mb is None and "RuntimeError: surprise" in left


def test_a_removal_that_raises_still_sends_job_end_and_the_jobs_exit_code(
    fake_host, tmp_path, monkeypatch, procs, capsys
):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    h = RHost(host, procs().pid, code=7)

    def boom(*_a):
        raise RecursionError("deep")

    h.deps.rmtmp = boom
    assert run_once(monkeypatch, d, h) == 7
    end = next(r for r in audit(d) if r.get("op") == "job_end" and r.get("result") == "ended")
    assert "RecursionError" in end["request"]["tmpdir_left"]
    assert "TMPDIR_LEFT" in capsys.readouterr().err


def test_the_daemon_keeps_an_entry_whose_removal_raised_retries_then_audits(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    client.kill()
    client.wait()
    seen = []

    def boom(*a):
        seen.append(a)
        raise RuntimeError("boom")

    d.jobs.tmp_remove = boom
    call(d, "job_end", unit=UNIT, exit_code=0)
    d.fast_tick()
    assert UNIT in d.jobs.tmp_pending and os.path.isdir(t["path"])  # kept for the next tick
    d.fast_tick()
    d.fast_tick()
    assert UNIT not in d.jobs.tmp_pending and len(seen) == 3  # given up after the retry limit
    rows = [r for r in audit(d) if r.get("op") == "job_tmpdir_cleanup"]
    assert [r["result"] for r in rows] == ["retry", "retry", "left"]
    assert "RuntimeError: boom" in rows[-1]["request"]["tmpdir_left"]
    job.kill()
    job.wait()


# ---- blocker 4: compat shims --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["compile", "impl"])
def test_no_tmpdir_keeps_exactly_the_old_environment_and_job_start(
    fake_host, tmp_path, monkeypatch, procs, kind
):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    sent = []

    def req(_s, op, args=None, **_k):
        sent.append((op, dict(args or {})))
        d.t += 1
        d.status["at"] = stamp(d.t)
        d.status["at_ms"] = int(d.t * 1000)
        return d.dispatch({"v": 1, "op": op, "args": args or {}}, os.getpid())

    monkeypatch.setattr("loadgov.cli.loadctl.request", req)
    monkeypatch.setenv("TMPDIR", "/callers/tmp")
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.delenv("TEMP", raising=False)
    h = RHost(host, procs().pid)
    argv = ["--kind", kind, "--no-tmpdir", "--project", "demo", "--label", "x", "--", "true"]
    assert go(monkeypatch, d, h.deps, *argv) == 0
    env = h.launched[0][1]
    assert env["TMPDIR"] == "/callers/tmp" and "TMP" not in env and "TEMP" not in env
    assert "tmpdir" not in next(a for op, a in sent if op == "job_start")
    assert set(next(a for op, a in sent if op == "job_end")) == {"unit", "exit_code"}
    assert not os.path.exists(d.jobs.tmpdir_base)


# ---- review round: base creation race, daemon proc root -----------------------------------------------


def test_a_symlink_planted_at_the_base_while_it_is_made_is_refused_and_not_chmodded(tmp_path):
    target = tmp_path / "victim"
    target.mkdir()
    target.chmod(0o755)
    base = str(tmp_path / "base")

    def swap():  # another user wins the race between mkdir and open
        os.rmdir(base)
        os.symlink(target, base)

    with pytest.raises(OSError):
        mk(base, "u1", _race=swap)
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o755 and os.listdir(target) == []


def test_the_daemon_reads_the_mount_table_through_its_injected_proc_root(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    os.makedirs(t["path"] + "/bind")
    set_mountinfo(host, t["path"] + "/bind")  # a bind mount in the FAKE table; the real /proc has none
    client.kill()
    client.wait()
    call(d, "job_end", unit=UNIT, exit_code=0)
    d.fast_tick()
    row = next(r for r in audit(d) if r.get("op") == "job_tmpdir_cleanup")
    assert row["result"] == "left" and row["request"]["tmpdir_left"].startswith("mount inside")
    assert os.path.exists(t["path"] + "/leak")
    job.kill()
    job.wait()
