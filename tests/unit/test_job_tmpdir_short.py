"""ILM-65: the job directory has a short name (`j` + 12 hex of sha256(unit)), so socket paths fit."""

import os
import re
import socket

from test_job_tmpdir import RHost, _not_nested, audit, daemon_with, mk, procs, run_once  # noqa: F401
from test_run import CG, UNIT, call, start, wire  # noqa: F401

from loadgov.engines import jobtmp

DEFAULT_BASE = "/tmp/loadgov-jobs"
LONG_UNIT = "loadgov-light-ilm63-sockcheck-20261129050726-3049211"


def test_name_is_j_and_12_hex_of_the_unit_hash_and_the_default_path_is_short():
    name = jobtmp.job_dir_name(LONG_UNIT)
    assert name == jobtmp.job_dir_name(LONG_UNIT + ".scope")  # the suffix does not matter
    assert re.fullmatch(r"j[0-9a-f]{12}", name)
    assert name != jobtmp.job_dir_name(LONG_UNIT + "1")
    assert len(os.path.join(DEFAULT_BASE, name)) == 31 <= 40


def test_a_unix_socket_under_a_pytest_basetemp_in_a_job_tmpdir_fits(tmp_path):
    test_dir = "test_a_rather_long_test_name_for_a_rest_server_0"[:30] + "0"
    tail = os.path.join("pytest-of-root", "pytest-12", test_dir, "rest.sock")
    new = os.path.join(DEFAULT_BASE, jobtmp.job_dir_name(LONG_UNIT), tail)
    old = os.path.join(DEFAULT_BASE, LONG_UNIT, tail)
    assert len(new) < 107 <= len(old)  # the ILM-63 name broke it
    with socket.socket(socket.AF_UNIX) as s:  # a real bind below this test's tmp_path (under any TMPDIR)
        s.bind(str(tmp_path / "s.sock"))


def test_the_daemon_takes_over_only_the_derived_short_name(fake_host, tmp_path, procs):  # noqa: F811
    d = daemon_with(fake_host("calm"), tmp_path)
    client, job = procs(), procs()
    try:
        for name in (UNIT.removesuffix(".scope"), jobtmp.job_dir_name("some-other-unit")):
            t = mk(d.jobs.tmpdir_base, name)  # the ILM-63 name; another unit's short name
            r = start(d, job.pid, client.pid, slot=None, unit=UNIT, cgroup=CG, tmpdir=t, kind="impl")
            assert r["ok"] and r["tmpdir"] is False and d.jobs.jobs[UNIT].tmpdir is None
            call(d, "job_end", unit=UNIT, exit_code=0)
        t = mk(d.jobs.tmpdir_base, jobtmp.job_dir_name(UNIT))
        r = start(d, job.pid, client.pid, slot=None, unit=UNIT, cgroup=CG, tmpdir=t, kind="impl")
        assert r["ok"] and r["tmpdir"] is True and d.jobs.jobs[UNIT].tmpdir["path"] == t["path"]
    finally:
        for p in (client, job):
            p.kill()
            p.wait()


def test_a_restored_old_name_entry_is_cleaned_and_other_names_are_not_restored(fake_host, tmp_path, procs):  # noqa: F811
    d = daemon_with(fake_host("calm"), tmp_path)
    t = mk(d.jobs.tmpdir_base, UNIT.removesuffix(".scope"))  # what a 0.8.0 daemon saved
    client = procs()
    client.kill()
    client.wait()
    rec = {**t, "owner_pid": client.pid, "project": "demo", "label": "x", "unit": UNIT}
    d.jobs.tmp_restore({UNIT: {**rec, "path": os.path.join(d.jobs.tmpdir_base, "whatever")}})
    assert d.jobs.tmp_pending == {}
    d.jobs.tmp_restore({UNIT: rec})
    assert UNIT in d.jobs.tmp_pending
    d.fast_tick()
    assert not os.path.exists(t["path"]) and d.jobs.tmp_pending == {}
    row = next(r for r in audit(d) if r.get("op") == "job_tmpdir_cleanup")
    assert row["result"] == "removed"


def test_a_name_collision_gives_no_private_tmpdir_and_a_warning(
    fake_host,
    tmp_path,
    monkeypatch,
    procs,  # noqa: F811
    capsys,  # noqa: F811
):
    host = fake_host("calm")
    d = daemon_with(host, tmp_path)
    wire(monkeypatch, d)
    h = RHost(host, procs().pid)
    seen = []

    def clash(base, name):
        os.makedirs(base, exist_ok=True)
        os.chmod(base, 0o1777)
        os.mkdir(os.path.join(base, name), 0o700)  # somebody holds the name already
        seen.append(os.path.join(base, name))
        return mk(base, name)  # FileExistsError: never reused

    h.deps.mktmp = clash
    assert run_once(monkeypatch, d, h) == 0
    assert "TMPDIR" not in h.launched[0][1] or h.launched[0][1]["TMPDIR"] != seen[0]
    assert "no private TMPDIR" in capsys.readouterr().err
    assert os.path.isdir(seen[0]) and d.jobs.tmp_pending == {}
