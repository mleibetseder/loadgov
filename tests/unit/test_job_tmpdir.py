"""The private TMPDIR of a `loadctl run` job (ILM-63): creation, exact removal, nested runs, the daemon's
cleanup when the client died, the settings. Fake proc and cgroup trees and tmp_path only: the real
/tmp is never a base (tests/conftest.py gives every test a private system temp dir)."""

import dataclasses
import json
import os
import re
import stat
import subprocess

import pytest
from conftest import parity_config
from test_run import CG, T0, UNIT, Host, call, go, set_procs, stamp, start, wire

from loadgov.config import ConfigError, JobsConfig, parse_config
from loadgov.daemon.main import Daemon
from loadgov.engines import jobtmp


def as_root_lstat(path, uid=0, mode=None):
    """lstat that reports the owner (and optionally the mode) we want: tests may not be root."""
    return _as(os.lstat(path), uid, mode)


def as_root_fstat(fd):
    return _as(os.fstat(fd), 0, None)


def _as(st, uid, mode):
    return os.stat_result((st.st_mode if mode is None else mode, st.st_ino, st.st_dev, st.st_nlink, uid,
                           st.st_gid, st.st_size, int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))  # fmt: skip


def mk(base, name, **kw):
    """jobtmp.create as root, whoever runs the tests."""
    return jobtmp.create(base, name, **{"euid": 0, "lstat": as_root_lstat, "fstat": as_root_fstat, **kw})


class RHost(Host):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.deps.mktmp = mk


@pytest.fixture(autouse=True)
def _not_nested(monkeypatch):
    """The suite itself may run inside a governed job (the gate): that must not make every test nested."""
    monkeypatch.delenv("LOADGOV_JOB", raising=False)


@pytest.fixture
def procs():
    started = []

    def spawn():
        p = subprocess.Popen(["sleep", "60"])
        started.append(p)
        return p

    yield spawn
    for p in started:
        if p.poll() is None:
            p.kill()
        p.wait()


def set_mountinfo(host, *mountpoints):
    """The mount table the daemon reads through its injected proc root (the fake host's)."""
    mi = os.path.join(host.fs.proc_root, "self", "mountinfo")
    os.makedirs(os.path.dirname(mi), exist_ok=True)
    lines = ["1 0 8:1 / / rw - ext4 /dev/sda1 rw"] + [
        f"{40 + i} 1 8:1 /s {m} rw - ext4 /d rw" for i, m in enumerate(mountpoints)
    ]
    with open(mi, "w") as f:
        f.write("\n".join(lines) + "\n")


def daemon_with(host, tmp_path, jobs=None, **cfg):
    d = Daemon(
        host.fs, clock=lambda: d.t, state_dir=str(tmp_path / "state"), log_dir=str(tmp_path / "log"),
        env_file=None, config=dataclasses.replace(parity_config(), jobs=jobs or JobsConfig(), **cfg),
    )  # fmt: skip
    d.t = T0
    set_mountinfo(host)
    from loadgov.sample import Sampler

    s = Sampler(host.fs)
    s.prime(host.prev_stat)
    d.status = s.sample(now=d.t)
    return d


def audit(d):
    return [json.loads(x) for x in open(d.audit.path)]


def run_once(monkeypatch, d, h, project="demo", *extra):
    return go(
        monkeypatch, d, h.deps, "--kind", "impl", "--project", project, "--label", "x", *extra, "--", "true"
    )


# ---- jobtmp: create and exact removal ---------------------------------------------------------------


def test_create_is_private_and_unique(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "loadgov-impl-x-1")
    st = os.lstat(t["path"])
    assert stat.S_IMODE(st.st_mode) == 0o700 and (st.st_dev, st.st_ino) == (t["dev"], t["ino"])
    assert stat.S_IMODE(os.lstat(base).st_mode) == 0o1777
    with pytest.raises(FileExistsError):
        mk(base, "loadgov-impl-x-1")  # a name is never reused
    with pytest.raises(OSError):
        mk(base, "../escape")


def test_remove_deletes_the_tree_and_counts_it(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "u1")
    os.makedirs(os.path.join(t["path"], "a", "b"))
    with open(os.path.join(t["path"], "a", "b", "f"), "wb") as f:
        f.write(b"x" * 3 * 2**20)
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])
    assert left is None and mb >= 3.0
    assert not os.path.exists(t["path"]) and os.path.isdir(base)
    assert jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"]) == (0.0, None)  # already gone


def test_a_symlink_inside_is_unlinked_and_its_target_survives(tmp_path):
    base = str(tmp_path / "base")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    t = mk(base, "u1")
    os.symlink(outside, os.path.join(t["path"], "dirlink"))
    os.symlink(outside / "keep", os.path.join(t["path"], "filelink"))
    sub = os.path.join(t["path"], "sub")
    os.mkdir(sub)
    os.symlink(outside, os.path.join(sub, "deep"))
    assert jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])[1] is None
    assert not os.path.exists(t["path"])
    assert (outside / "keep").read_text() == "keep"


def test_a_top_directory_replaced_by_a_symlink_is_refused(tmp_path):
    base = str(tmp_path / "base")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "precious").write_text("p")
    t = mk(base, "u1")
    os.rmdir(t["path"])
    os.symlink(victim, t["path"])
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])
    assert mb is None and "symlink" in left
    assert (victim / "precious").read_text() == "p" and os.path.islink(t["path"])


def test_a_top_directory_with_another_inode_is_refused(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "u1")
    other = mk(base, "u2")  # exists while u1 does, so its inode differs
    (tmp_path / "base" / "u2" / "theirs").write_text("t")
    os.rmdir(t["path"])
    os.rename(other["path"], t["path"])
    mb, left = jobtmp.remove_mb(base, t["path"], t["dev"], t["ino"])
    assert mb is None and "device/inode" in left
    assert (tmp_path / "base" / "u1" / "theirs").read_text() == "t"


def test_only_a_direct_child_of_the_base_is_ever_removed(tmp_path):
    base = str(tmp_path / "base")
    t = mk(base, "u1")
    nested = os.path.join(t["path"], "inner")
    os.mkdir(nested)
    st = os.lstat(nested)
    assert jobtmp.remove_mb(base, nested, st.st_dev, st.st_ino)[1] == "path is not directly under the base"
    assert jobtmp.remove_mb(base, base, os.lstat(base).st_dev, os.lstat(base).st_ino)[1] is not None
    assert jobtmp.remove_mb("relative", t["path"], t["dev"], t["ino"])[1] is not None
    assert os.path.isdir(nested)


# ---- loadctl run ------------------------------------------------------------------------------------


def test_run_creates_sets_the_env_and_removes_the_directory(fake_host, tmp_path, monkeypatch, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    h = RHost(host, procs().pid)
    seen = {}

    def during(_p):
        t = d.jobs.jobs[next(iter(d.jobs.jobs))].tmpdir
        seen.update(tmp=t, mode=stat.S_IMODE(os.lstat(t["path"]).st_mode))
        with open(os.path.join(t["path"], "leak"), "wb") as f:
            f.write(b"x" * 2**20)

    h.proc_kw["on_wait"] = during
    assert run_once(monkeypatch, d, h) == 0
    env = h.launched[0][1]
    path = seen["tmp"]["path"]
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == path
    assert os.path.basename(os.path.dirname(path)) == "loadgov-jobs" and seen["mode"] == 0o700
    assert re.fullmatch(r"j[0-9a-f]{12}", os.path.basename(path))  # ILM-65: short name
    assert not os.path.exists(path)
    ends = [r for r in audit(d) if r.get("op") == "job_end" and r.get("result") == "ended"]
    assert ends[0]["request"]["tmpdir_removed_mb"] >= 1.0 and "tmpdir_left" not in ends[0]["request"]
    assert d.jobs.tmp_pending == {}


def test_run_keeps_the_callers_environment_when_the_dir_cannot_be_made(
    fake_host, tmp_path, monkeypatch, procs, capsys
):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    h = RHost(host, procs().pid)
    (tmp_path / "blocker").write_text("x")
    h.deps.mktmp = lambda base, name: mk(str(tmp_path / "blocker" / "b"), name)
    assert run_once(monkeypatch, d, h) == 0
    assert h.launched[0][1].get("TMPDIR") == os.environ.get("TMPDIR")
    assert "no private TMPDIR" in capsys.readouterr().err


def test_a_nested_run_keeps_the_parents_tmpdir_and_makes_none(fake_host, tmp_path, monkeypatch, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    monkeypatch.setenv("LOADGOV_JOB", "loadgov-impl-outer-1.scope")
    monkeypatch.setenv("TMPDIR", "/parent/tmp")
    h = RHost(host, procs().pid)
    started = []
    h.proc_kw["on_wait"] = lambda _p: started.extend(j.tmpdir for j in d.jobs.jobs.values())
    assert run_once(monkeypatch, d, h) == 0
    assert h.launched[0][1]["TMPDIR"] == "/parent/tmp" and started == [None]
    assert not os.path.exists(os.path.join(d.jobs.tmpdir_base))  # not even the base was made
    assert all("tmpdir_removed_mb" not in (r["request"] or {}) for r in audit(d))


def test_a_project_opt_out_and_the_switch_off_behave_as_before(fake_host, tmp_path, monkeypatch, procs):
    host = fake_host("calm")
    off = parse_config("[jobs]\ntmpdir = true\n[projects.demo]\njob_tmpdir = false\n").jobs
    assert off.tmpdir_off == ("demo",)
    for i, jobs in enumerate((off, JobsConfig(tmpdir=False))):
        d = daemon_with(host, tmp_path / f"d{i}", jobs)
        sent = []

        def req(_s, op, args=None, d=d, sent=sent, **_k):
            sent.append((op, dict(args or {})))
            d.t += 1
            d.status["at"] = stamp(d.t)
            d.status["at_ms"] = int(d.t * 1000)
            return d.dispatch({"v": 1, "op": op, "args": args or {}}, os.getpid())

        monkeypatch.setattr("loadgov.cli.loadctl.request", req)
        for var in ("TMPDIR", "TMP", "TEMP"):  # a governed gate run sets all three for the suite itself
            monkeypatch.delenv(var, raising=False)
        h = RHost(host, procs().pid)
        assert run_once(monkeypatch, d, h) == 0
        env = h.launched[0][1]
        assert "TMPDIR" not in env and "TMP" not in env and "TEMP" not in env
        start_args = next(a for op, a in sent if op == "job_start")
        end_args = next(a for op, a in sent if op == "job_end")
        assert "tmpdir" not in start_args and set(end_args) == {"unit", "exit_code"}
        assert not os.path.exists(d.jobs.tmpdir_base)
    other = daemon_with(host, tmp_path / "other", off)  # a project that did not opt out still gets one
    assert other.job_tmpdir_status() == {
        "enabled": True,
        "base": other.jobs.tmpdir_base,
        "off_projects": ["demo"],
    }


def test_a_failed_removal_is_audited_as_tmpdir_left(fake_host, tmp_path, monkeypatch, procs, capsys):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    h = RHost(host, procs().pid)
    h.deps.rmtmp = lambda base, path, dev, ino: (None, "removal failed: Device or resource busy")
    assert run_once(monkeypatch, d, h) == 0
    end = next(r for r in audit(d) if r.get("op") == "job_end" and r.get("result") == "ended")
    assert (
        end["request"]["tmpdir_left"] == "removal failed: Device or resource busy"
        and "tmpdir_removed_mb" not in end["request"]
    )
    assert "TMPDIR_LEFT" in capsys.readouterr().err
    assert d.jobs.tmp_pending == {}  # the client reported: the daemon does not try again


# ---- the daemon removes it when the client died ----------------------------------------------------


def register(d, host, procs, name=UNIT, **over):
    """A job with a private directory, started by a `client` process we can kill."""
    client, job = procs(), procs()
    t = mk(d.jobs.tmpdir_base, jobtmp.job_dir_name(name))
    with open(os.path.join(t["path"], "leak"), "wb") as f:
        f.write(b"x" * 2**20)
    r = start(d, job.pid, client.pid, slot=None, unit=name, cgroup=CG.replace(UNIT, name),
              tmpdir={**t, **over}, kind="impl")  # fmt: skip
    assert r["ok"] and r["tmpdir"] is True
    set_procs(host, CG.replace(UNIT, name), [job.pid])
    return client, job, t


def test_the_daemon_removes_the_directory_when_the_client_died(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    client.kill()
    client.wait()
    job.kill()
    job.wait()
    set_procs(host, CG, [])
    d.fast_tick()
    assert not os.path.exists(t["path"]) and d.jobs.tmp_pending == {}
    row = next(r for r in audit(d) if r.get("op") == "job_tmpdir_cleanup")
    assert row["result"] == "removed" and row["request"]["tmpdir_removed_mb"] >= 1.0
    assert row["request"]["path"] == t["path"] and row["principal"] == "system"


def test_the_daemon_waits_for_a_client_that_is_still_alive(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    job.kill()
    job.wait()
    set_procs(host, CG, [])
    d.fast_tick()  # the scope emptied before the client's job_end: the client may still remove it itself
    assert os.path.isdir(t["path"]) and UNIT in d.jobs.tmp_pending
    r = call(d, "job_end", unit=UNIT, exit_code=0, tmpdir_removed_mb=1.0)  # its late report
    assert r["ok"] and UNIT not in d.jobs.tmp_pending
    assert os.path.isdir(t["path"])  # reported: the daemon does not touch it
    row = next(x for x in audit(d) if x.get("op") == "job_tmpdir_cleanup")
    assert row["reason"] == "reported by the client" and row["request"]["tmpdir_removed_mb"] == 1.0
    client.kill()
    client.wait()


def test_the_daemon_removes_after_a_job_end_without_a_report_once_the_client_is_gone(
    fake_host, tmp_path, procs
):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    assert call(d, "job_end", unit=UNIT, exit_code=0)["ended"] is True
    assert UNIT in d.jobs.tmp_pending and os.path.isdir(t["path"])  # the client is alive
    d.fast_tick()
    assert os.path.isdir(t["path"])
    client.kill()
    client.wait()
    d.fast_tick()
    assert not os.path.exists(t["path"])
    job.kill()
    job.wait()


def test_the_daemon_refuses_a_replaced_directory_and_a_foreign_path(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    client.kill()
    client.wait()
    os.rename(t["path"], t["path"] + ".moved")  # replaced by another directory with another inode
    os.mkdir(t["path"])
    keep = os.path.join(t["path"], "theirs")
    open(keep, "w").close()
    job.kill()
    job.wait()
    set_procs(host, CG, [])
    d.fast_tick()
    assert os.path.exists(keep)
    row = next(r for r in audit(d) if r.get("op") == "job_tmpdir_cleanup")
    assert row["result"] == "left" and "device/inode" in row["request"]["tmpdir_left"]
    # a path outside the base, or not named after the unit, is not taken over at all
    other = mk(str(tmp_path / "elsewhere"), "loadgov-impl-y-2")
    j2, c2 = procs(), procs()
    unit = "loadgov-impl-y-2.scope"
    r = start(
        d, j2.pid, c2.pid, slot=None, unit=unit, cgroup=CG.replace(UNIT, unit), tmpdir=other, kind="impl"
    )
    assert r["ok"] and r["tmpdir"] is False and d.jobs.jobs[unit].tmpdir is None
    r = start(d, j2.pid, c2.pid, slot=None, unit="loadgov-impl-z-3.scope", cgroup=CG.replace(UNIT, "loadgov-impl-z-3.scope"),
              tmpdir={"path": "nope", "dev": "x", "ino": 1}, kind="impl")  # fmt: skip
    assert r["ok"] is False and r["error"] == "invalid_args"
    c2.kill()
    c2.wait()
    j2.kill()
    j2.wait()


def test_pending_directories_survive_a_restart(fake_host, tmp_path, procs):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    client, job, t = register(d, host, procs)
    call(d, "job_end", unit=UNIT, exit_code=0)
    d._save_state()
    d2 = daemon_with(host, tmp_path)
    assert list(d2.jobs.tmp_pending) == [UNIT]
    client.kill()
    client.wait()
    job.kill()
    job.wait()
    d2.fast_tick()
    assert not os.path.exists(t["path"])


# ---- settings ---------------------------------------------------------------------------------------


def test_settings_are_validated():
    c = parse_config('[jobs]\ntmpdir_base = "/var/tmp/x"\n[projects.a]\njob_tmpdir = false\n[projects.b]\n')
    assert c.jobs == JobsConfig(True, "/var/tmp/x", ("a",))
    assert parse_config("").jobs == JobsConfig(True, "", ())
    for bad in ('tmpdir = "yes"', 'tmpdir_base = "rel/x"', 'tmpdir_base = "/a/../b"', 'tmpdir_base = "/"',
                'tmpdir_base = "/a/"', "tmpdir_base = 3", "extra = 1"):  # fmt: skip
        with pytest.raises(ConfigError, match="jobs"):
            parse_config(f"[jobs]\n{bad}\n")
    with pytest.raises(ConfigError, match=r"projects\.a\.job_tmpdir"):
        parse_config('[projects.a]\njob_tmpdir = "no"\n')
