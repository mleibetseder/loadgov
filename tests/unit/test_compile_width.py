"""ILM-55: compile admission also needs room in the project's slice, and the compile slot is 2 wide by day.

Fakes only: the compile-memory Rig (fake stat reader, injected memory and slice caps), the backstop Rig (a
fake cgroup tree) and the quiet-night daemon env (fake /proc and clock). No host access."""

import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import parity_config
from test_backstop_projects import caps, project
from test_backstop_runtime import ON
from test_backstop_runtime import Rig as BackstopRig
from test_compile_memory import Rig
from test_quiet_nights import AGENT, DAY, OWNER, QUIET_CFG, audit, call, env, ts  # noqa: F401

from loadgov.cli import loadctl
from loadgov.config import CompileConfig, ConfigError, QuietConfig, parse_config
from loadgov.daemon.main import Daemon
from loadgov.daemon.rest import POST_KEYS
from loadgov.engines.compile_width import SlotWidth
from loadgov.protocol import validate_status

UNIT = "build-work-web-app.slice"
DAYCFG = CompileConfig(day_width=2, day_window="07:00-23:00", timezone="Europe/Berlin")


class SliceRig(Rig):
    """The compile-memory Rig plus a slice cap list and a width the test sets."""

    def __init__(self, tmp_path, cap=8192, used=1000, **cfg):
        super().__init__(tmp_path, **cfg)
        self.caps = [{"unit": UNIT, "cap_mb": cap, "usage_mb": used}] if cap else []
        self.m.slice_caps = lambda p: [dict(c) for c in self.caps]
        self.w = 1
        self.m.width = lambda name: self.w if name == "compile" else 1
        self.cg = tmp_path / "cg"
        self.m.fs.cgroup_root = str(self.cg)  # holder scopes live in a fake cgroup tree

    def used(self, mb):
        self.caps[0]["usage_mb"] = mb

    def scope(self, pid, mb):
        """Bind holder `pid` to a job scope and set that scope's memory.current."""
        d = self.cg / f"job-{pid}.scope"
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.current").write_text(f"{mb * 2**20}\n")
        (d / "cgroup.procs").write_text(f"{pid}\n")
        if not self.m.slots["compile"].holder_of(pid).scope:
            assert self.m.bind_scope("compile", pid, f"job-{pid}.scope", f"/job-{pid}.scope", pid)

    def ops(self, op):
        return [e for e in self.m.drain_events() if e["op"] == op]


# ---- slice headroom --------------------------------------------------------------------------------


def test_a_full_slice_holds_the_compile_back_until_it_has_room(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=5000)
    r.book.record("web-app", "app_core", 4000)  # the host has room: 20000 >= 4000 + 3072
    q = r.acq(101, "app_core")
    assert q["status"] == "queued" and q["admission"] == "slice"
    assert q["reason"] == (f"waiting for slice memory: needs ~4000 MB, 3192 MB free in {UNIT} "
                           "(cap 8192 MB, 5000 MB used), admitted anyway in 15 min")  # fmt: skip
    w = r.head()
    assert (w["admission"], w["needs_mb"], w["free_mb"], w["peak_mb"], w["slice_cap_mb"], w["slice_used_mb"]) == (
        "slice", 4000, 3192, 4000, 8192, 5000)  # fmt: skip
    r.tick()
    assert r.m.summary()["compile"]["state"] == "free"
    ev = r.ops("compile_wait_slice")
    assert len(ev) == 1 and ev[0]["project"] == "web-app" and ev[0]["result"] == "waiting"  # once per period
    assert {k: ev[0]["request"][k] for k in ("unit", "cap_mb", "usage_mb", "need_mb")} == {
        "unit": UNIT, "cap_mb": 8192, "usage_mb": 5000, "need_mb": 4000}  # fmt: skip
    r.used(4192)  # exactly enough room
    r.tick()
    assert r.m.slots["compile"].holder.label == "app_core" and not r.m.slots["compile"].queue


def test_the_host_check_comes_first_and_names_its_admission(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=7000)
    r.book.record("web-app", "app_core", 4000)
    r.avail = 5000  # both fail: the host is reported
    q = r.acq(101, "app_core")
    assert q["admission"] == "host" and q["reason"].startswith(
        "waiting for memory: needs ~7072 MB, 5000 MB free"
    )
    assert r.head()["slice_cap_mb"] is None
    r.avail = 20000  # the host has room now, the slice not
    r.tick()
    assert r.head()["admission"] == "slice"
    ops = [e["op"] for e in r.m.drain_events()]
    assert ops.count("compile_wait_memory") == ops.count("compile_wait_slice") == 1  # each once, its own op


def test_no_cap_means_only_the_host_check_applies(tmp_path):
    r = SliceRig(tmp_path, cap=0)
    r.book.record("web-app", "app_core", 30000)
    r.total = 64000
    r.avail = 40000  # the host fits it; no slice cap to fit under
    assert r.acq(101, "app_core")["status"] == "granted"
    assert not r.ops("compile_wait_slice")


def test_off_never_reads_the_slice(tmp_path):
    r = SliceRig(tmp_path, cap=1024, used=1024, memory_admission=False)
    r.m.slice_caps = lambda p: pytest.fail("read the slice with the admission off")
    assert r.acq(101, "big")["status"] == "granted"


# ---- timeout and idle escape with the slice check -------------------------------------------------------


def test_a_slice_wait_is_bounded_by_max_memory_wait_s(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=6000, max_memory_wait_s=60)
    r.book.record("web-app", "app_core", 4000)
    assert r.acq(101, "app_core")["admission"] == "slice"
    r.clock_t += 61
    r.tick()
    assert r.m.slots["compile"].holder.label == "app_core"
    ev = r.ops("compile_admitted_timeout")
    assert len(ev) == 1 and f"2192 MB free in {UNIT} (cap 8192 MB)" in ev[0]["reason"]
    assert "max_memory_wait_s 60" in ev[0]["reason"]


def test_a_compile_that_fits_its_cap_does_not_take_the_idle_escape_into_a_full_slice(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=6000)
    r.book.record("web-app", "app_core", 4000)
    r.busy = False  # nothing else runs, yet the slice is full (e.g. its own parent gate)
    assert r.acq(101, "app_core")["status"] == "queued"
    for _ in range(3):
        r.tick()
    assert r.m.slots["compile"].holder is None and not r.ops("compile_admitted_idle")


def test_a_peak_above_the_cap_can_never_fit_and_takes_the_idle_escape(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=500)
    r.book.record("web-app", "huge", 9000)  # fits the host, never its slice
    r.busy = True
    q = r.acq(101, "huge")
    assert q["admission"] == "slice"
    assert q["reason"] == (f"waiting for slice memory: needs ~9000 MB, more than the 8192 MB cap of {UNIT} "
                           "(500 MB used): admitted when no other build work runs, else in 15 min")  # fmt: skip
    r.tick()
    assert r.m.slots["compile"].holder is None
    r.busy = False
    r.tick()
    assert r.m.slots["compile"].holder.label == "huge"
    ev = r.ops("compile_admitted_idle")
    assert len(ev) == 1 and ev[0]["reason"] == (
        f"needs ~9000 MB, more than the 8192 MB cap of {UNIT}; admitted, no other build work runs"
    )


def test_the_idle_escape_needs_every_failing_check_to_be_impossible(tmp_path):
    r = SliceRig(tmp_path, cap=20000, used=10000)  # a cap it fits under: the slice wait can end
    r.total, r.avail = 16000, 15000
    r.book.record("web-app", "huge", 14000)  # needs 17072 MB: more than the host has
    r.busy = False
    r.acq(101, "huge")
    r.tick()
    assert r.m.slots["compile"].holder is None  # the slice may still free up: no escape
    r.used(1000)
    r.tick()
    assert r.m.slots["compile"].holder.label == "huge"  # now only the impossible host check fails
    assert len(r.ops("compile_admitted_idle")) == 1


# ---- the tightest nested cap (backstop) -----------------------------------------------------------------


def test_slice_caps_lists_the_slice_and_every_capped_dash_prefix_parent(tmp_path):
    r = BackstopRig(tmp_path, caps(4096, beta=6144))
    project(r, "build-work-beta.slice", usage_mb=5000)
    project(r, "build-work-beta-web.slice", usage_mb=1000)
    got = r.rt.slice_caps("beta-web")
    assert got == [{"unit": "build-work-beta.slice", "cap_mb": 6144, "usage_mb": 5000},
                   {"unit": "build-work-beta-web.slice", "cap_mb": 4096, "usage_mb": 1000}]  # fmt: skip
    r.rt._proj["build-work-beta-web.slice"] = {"capped": 4600}  # a cap held above the target is in force
    assert r.rt.slice_caps("beta-web")[1]["cap_mb"] == 4600
    assert r.rt.slice_caps("gamma") == [{"unit": "build-work-gamma.slice", "cap_mb": 4096, "usage_mb": 0}]


def test_the_tightest_room_decides_even_when_it_is_the_parent(tmp_path):
    (tmp_path / "b").mkdir()
    b = BackstopRig(tmp_path / "b", caps(4096, beta=6144))
    project(b, "build-work-beta.slice", usage_mb=5000)  # 1144 MB room in the parent
    project(b, "build-work-beta-web.slice", usage_mb=1000)  # 3096 MB room in its own slice
    r = SliceRig(tmp_path)
    r.m.slice_caps = b.rt.slice_caps
    r.book.record("beta-web", "app_core", 2000)
    q = r.acq(101, "app_core", project="beta-web")
    assert "1144 MB free in build-work-beta.slice (cap 6144 MB, 5000 MB used)" in q["reason"]


def test_no_cap_is_in_force_without_a_project_cap_or_with_the_backstop_off(tmp_path):
    r = BackstopRig(tmp_path, caps(0))
    assert r.rt.slice_caps("web-app") == []
    r.rt.configure(replace(caps(4096), enabled=False))
    assert r.rt.slice_caps("web-app") == []
    r.rt.configure(caps(0, web_app=2048))
    assert r.rt.slice_caps("web-app")[-1] == {"unit": UNIT, "cap_mb": 2048, "usage_mb": 0}
    (tmp_path / "x").mkdir()
    assert BackstopRig(tmp_path / "x", ON).rt.slice_caps("web-app") == []


# ---- the width: window edges, midnight, DST, quiet nights -------------------------------------------------


@pytest.mark.parametrize(
    "utc, window, width",
    [
        ("2026-11-27 05:59:59", "07:00-23:00", 1),  # 06:59:59 CET
        ("2026-11-27 06:00:00", "07:00-23:00", 2),  # 07:00: the day starts
        ("2026-11-27 21:59:59", "07:00-23:00", 2),
        ("2026-11-27 22:00:00", "07:00-23:00", 1),  # 23:00: over at once
        ("2026-11-27 23:30:00", "20:00-02:00", 2),  # 00:30 local, a window across midnight
        ("2026-11-28 01:00:00", "20:00-02:00", 1),  # 02:00 local
        ("2026-03-29 04:59:59", "07:00-23:00", 1),  # DST starts: 07:00 CEST is 05:00 UTC
        ("2026-03-29 05:00:00", "07:00-23:00", 2),
        ("2026-03-29 21:00:00", "07:00-23:00", 1),  # 23:00 CEST
        ("2026-10-25 05:59:59", "07:00-23:00", 1),  # DST ends: 07:00 CET is 06:00 UTC
        ("2026-10-25 06:00:00", "07:00-23:00", 2),
    ],
)
def test_the_width_follows_the_local_window(utc, window, width):
    c = SlotWidth()
    cfg = replace(DAYCFG, day_window=window)
    assert c.width(cfg, ts(utc), quiet=False) == width
    assert c.width(cfg, ts(utc), quiet=True) == 1  # a quiet night always means 1
    assert c.status(cfg, ts(utc), False)["day"]["active"] is (width == 2)


def test_the_public_default_is_width_1_and_the_config_is_validated():
    c = parse_config("").compile
    assert (c.day_width, c.day_window, c.timezone) == (1, "07:00-23:00", "UTC")
    assert SlotWidth().width(c, DAY, False) == 1
    c = parse_config(
        '[compile]\nday_width = 2\nday_window = "06:30-22:00"\ntimezone = "Europe/Berlin"\n'
    ).compile
    assert (c.day_width, c.day_window, c.timezone) == (2, "06:30-22:00", "Europe/Berlin")
    for bad, msg in [("day_width = 0", "day_width"), ("day_width = 5", "day_width"),
                     ("day_width = true", "day_width"), ('day_window = "7-23"', "day_window"),
                     ('day_window = "07:00-07:00"', "day_window"), ('timezone = "Mars/Base"', "timezone")]:  # fmt: skip
        with pytest.raises(ConfigError, match=msg):
            parse_config(f"[compile]\n{bad}\n")


# ---- two holders, each with its own admission; the width dropping ---------------------------------------


def test_two_compiles_each_pass_their_own_admission(tmp_path):
    """The early phase: A is granted at low usage; B must not start beside it when both peaks do not fit."""
    r = SliceRig(tmp_path, cap=14336, used=1500)
    r.w, r.total, r.avail = 2, 64000, 40000
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    assert r.acq(101, "a")["status"] == "granted"
    assert r.m.slots["compile"].holder.peak_mb == 9000  # the peak it was admitted with
    r.scope(101, 500)  # A has just started
    r.used(2000)
    q = r.acq(102, "b")  # 14336 - 2000 = 12336 MB looks free, but A may still add 8500 MB
    assert q["status"] == "queued" and q["admission"] == "slice"
    assert q["reason"] == (
        f"waiting for slice memory: needs ~5000 MB + 8500 MB reserved for running compiles, "
        f"12336 MB free in {UNIT} (cap 14336 MB, 2000 MB used), admitted anyway in 15 min"
    )
    w = r.head()
    assert (w["reserved_mb"], w["needs_mb"], w["free_mb"]) == (8500, 13500, 12336)
    ev = r.ops("compile_wait_slice")
    assert ev[0]["request"]["reserved_mb"] == 8500 and ev[0]["request"]["need_mb"] == 5000
    r.scope(101, 8000)  # A grows: its usage moves from the reservation into memory.current
    r.used(9500)
    r.tick()
    assert r.head()["reserved_mb"] == 1000 and r.m.slots["compile"].holder_of(102) is None
    r.m.release("compile", 101)  # A ends and its slice empties
    r.used(1500)
    r.tick()
    h = r.m.slots["compile"].holder_of(102)
    assert h is not None and h.peak_mb == 5000
    s = r.m.summary()["compile"]
    assert s["width"] == 2 and [x["seat"] for x in s["holders"]] == [0]  # the freed seat 0
    assert s["holders"][0]["idle_s"] is None


def test_b_starts_beside_a_when_both_peaks_fit(tmp_path):
    r = SliceRig(tmp_path, cap=16384, used=1500)
    r.w, r.total, r.avail = 2, 64000, 40000
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    assert r.acq(101, "a")["status"] == "granted"
    r.scope(101, 500)
    r.used(2000)
    assert r.acq(102, "b")["status"] == "granted"  # 16384 - 2000 - 8500 = 5884 >= 5000


def test_the_host_check_reserves_every_running_compile(tmp_path):
    r = SliceRig(tmp_path, cap=0)
    r.w, r.total, r.avail = 2, 64000, 14000
    r.book.record("web-app", "a", 9000)
    r.book.record("alpha", "b", 5000)
    assert r.acq(101, "a")["status"] == "granted"
    r.scope(101, 500)
    r.avail = 13500
    q = r.acq(102, "b", project="alpha")  # another project: the host is shared all the same
    assert q["admission"] == "host" and q["reason"] == (
        "waiting for memory: needs ~8072 MB + 8500 MB reserved for running compiles, 13500 MB free, "
        "admitted anyway in 15 min")  # fmt: skip
    w = r.head()
    assert (w["reserved_mb"], w["needs_mb"]) == (8500, 16572)
    unbound = SliceRig(tmp_path / "u", cap=0)
    unbound.w, unbound.total, unbound.avail = 2, 64000, 20000
    unbound.book.record("web-app", "a", 9000)
    unbound.acq(101, "a")  # granted, its scope not bound yet: the whole peak is reserved
    unbound.book.record("web-app", "b", 9000)
    assert "+ 9000 MB reserved" in unbound.acq(102, "b")["reason"]


def test_the_slice_check_reserves_only_compiles_inside_that_slice(tmp_path):
    r = SliceRig(tmp_path, cap=8192, used=1000)
    other = [{"unit": "build-work-alpha.slice", "cap_mb": 8192, "usage_mb": 500}]
    r.m.slice_caps = lambda p: [dict(c) for c in (other if p == "alpha" else r.caps)]
    r.w, r.total, r.avail = 2, 64000, 60000
    r.book.record("alpha", "a", 6000)
    r.book.record("web-app", "b", 6000)
    assert r.acq(101, "a", project="alpha")["status"] == "granted"
    r.scope(101, 500)
    assert r.acq(102, "b")["status"] == "granted"  # alpha's growth is not in web-app's slice


def test_a_narrower_slot_stops_nobody_and_grants_again_only_with_room(tmp_path):
    r = SliceRig(tmp_path, cap=0)
    r.w = 2
    assert r.acq(101, "a")["status"] == "granted" and r.acq(102, "b")["status"] == "granted"
    assert r.acq(103, "c")["status"] == "queued"
    r.w = 1  # the day window ended
    r.tick()
    assert [h.pid for h in r.m.slots["compile"].holders] == [101, 102]  # both run on
    assert not r.ops("slot_release")
    r.m.release("compile", 101)
    assert [h.pid for h in r.m.slots["compile"].holders] == [102]  # 1 holder, width 1: no grant
    s = r.m.summary()["compile"]
    assert s["width"] == 1 and s["waiters"][0]["label"] == "c"
    r.m.release("compile", 102)
    h = r.m.slots["compile"].holder
    assert (h.pid, h.seat) == (103, 0)


def test_the_second_seat_has_its_own_lock_and_a_fd_client_only_takes_the_first(tmp_path):
    r = SliceRig(tmp_path, cap=0)
    r.w = 2
    s = r.m.slots["compile"]
    lock0, (lock1, holder1) = s.lock, s.seat_files(1)
    assert lock1 == lock0.removesuffix(".lock") + "-2.lock" and holder1.endswith("-2.holder")
    r.alive |= {101, 102, 103}
    a = r.m.acquire("compile", "web-app", "a", 101, True, client_lock=True, any_seat=True)
    fd = r.m.acquire(
        "compile", "web-app", "fd", 102, True, client_lock=True
    )  # its shell opened seat 0's file
    assert a["lock_path"].endswith("/" + lock0) and fd["status"] == "queued"
    run = r.m.acquire("compile", "web-app", "run", 103, True, client_lock=True, any_seat=True)
    assert run["status"] == "queued"  # FIFO: behind the fd client that waits for seat 0
    r.m.release("compile", 101)
    fd = r.m.acquire("compile", "web-app", "fd", 102, True, client_lock=True)
    assert fd["status"] == "granted" and fd["lock_path"].endswith("/" + lock0)
    run = r.m.acquire("compile", "web-app", "run", 103, True, client_lock=True, any_seat=True)
    assert run["status"] == "granted"
    assert run["lock_path"].endswith("/" + lock1) and run["holder_path"].endswith("/" + holder1)


def test_a_holder_restored_without_a_peak_is_reserved_at_its_expected_peak(tmp_path):
    """The live state.json has no `peak_mb`: after the restart, A must still be reserved, not count as 0."""
    r = SliceRig(tmp_path, cap=14336, used=2000)
    r.w, r.total, r.avail = 2, 64000, 40000
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    r.alive.add(101)
    live = {"project": "web-app", "label": "a", "pid": 101, "since": r.clock_t, "kind": "job", "start": 1,
            "scope": "job-101.scope", "cgroup": "/job-101.scope", "job_pid": 101, "job_start": 1,
            "client_lock": True, "orphan": False, "job_kind": "compile", "key": None,
            "job_since": r.clock_t}  # fmt: skip
    (r.cg / "job-101.scope").mkdir(parents=True)
    (r.cg / "job-101.scope" / "cgroup.procs").write_text("101\n")
    (r.cg / "job-101.scope" / "memory.current").write_text(f"{500 * 2**20}\n")  # early in its build
    r.m.restore({"compile": {"holder": live, "hold": None}})  # exactly what the daemon writes today
    a = r.m.slots["compile"].holder
    assert a.pid == 101 and a.peak_mb is None
    q = r.acq(102, "b")
    assert q["status"] == "queued" and "needs ~5000 MB + 8500 MB reserved for running compiles" in q["reason"]
    assert r.head()["reserved_mb"] == 8500 and a.peak_mb == 9000
    (tmp_path / "d").mkdir()
    b = SliceRig(tmp_path / "d", cap=0, default_peak_mb=2048)  # a crate without history: default_peak_mb
    b.w, b.total, b.avail = 2, 64000, 2048 + 3072 + 2047
    b.alive.add(101)
    b.m.restore(
        {"compile": {"holder": {**live, "scope": None, "cgroup": None, "job_pid": None}, "hold": None}}
    )
    assert "+ 2048 MB reserved" in b.acq(102, "new")["reason"]


def test_both_holders_survive_a_restart(tmp_path):
    r = SliceRig(tmp_path, cap=0)
    r.w = 2
    r.acq(101, "a")
    r.acq(102, "b")
    saved = json.loads(json.dumps(r.m.to_state()))
    assert saved["compile"]["holder"]["pid"] == 101 and len(saved["compile"]["holders"]) == 2
    again = SliceRig(tmp_path, cap=0)
    again.alive = set(r.alive)
    again.m.restore(saved)
    assert [(h.pid, h.seat) for h in again.m.slots["compile"].holders] == [(101, 0), (102, 1)]
    old = {"compile": {"holder": saved["compile"]["holder"], "hold": None}}  # a state file before ILM-55
    third = SliceRig(tmp_path, cap=0)
    third.alive = set(r.alive)
    third.m.restore(old)
    assert [h.pid for h in third.m.slots["compile"].holders] == [101]


# ---- the daemon: quiet nights, owner settings, status ------------------------------------------------------


QUIET_OFF = QuietConfig()


def daemon(env, compile_cfg=DAYCFG, quiet=QUIET_OFF):  # noqa: F811
    e = env
    return Daemon(
        e["fs"], state_dir=str(e["tmp"] / "state"), log_dir=str(e["tmp"] / "log"), env_file=None,
        run_dir=str(e["tmp"] / "run"), compat_link=None,
        config=parity_config(quiet=quiet, compile=compile_cfg), clock=e["clock"],
        quiet_options={"runner": e["docker"], "names": lambda: [], "present": lambda: False},
    )  # fmt: skip


def setc(d, pid=OWNER, **kw):
    kw.setdefault("owner", True)
    kw.setdefault("reason", "two compiles by day")
    return call(d, "set", pid, **kw)


def test_a_quiet_night_forces_width_1_and_each_change_is_audited(env):  # noqa: F811
    env["clock"].t = ts("2026-11-27 11:00:00")  # 12:00 Berlin: the day window is open
    lunch = replace(QUIET_CFG, window="12:30-13:30")  # a quiet "night" inside the day window
    d = daemon(env, quiet=lunch)
    d.width_step()
    assert d.slots.width("compile") == 2 and d.width_status("compile")["day"]["active"] is True
    env["clock"].t = ts("2026-11-27 11:45:00")  # 12:45: quiet
    d.width_step()
    st = d.width_status("compile")
    assert d.slots.width("compile") == 1 and st["quiet"] is True and st["day"]["active"] is False
    env["clock"].t = ts("2026-11-27 12:30:00")  # 13:30: over
    d.width_step()
    assert d.slots.width("compile") == 2
    lines = audit(env, "compile_width")
    assert [(x["before"], x["after"]) for x in lines] == [(2, 1), (1, 2)]
    assert "quiet hours" in lines[0]["reason"] and lines[0]["principal"] == "system"


def test_owner_set_clear_persistence_and_audit(env):  # noqa: F811
    env["clock"].t = DAY
    d = daemon(env, compile_cfg=CompileConfig())
    assert d.slots.width("compile") == 1
    r = setc(d, compile_day_width=2, compile_day_window="07:00-23:00", compile_timezone="Europe/Berlin")
    assert r["ok"] and r["before"]["source"] == "config" and r["after"] == {
        "width": 2, "window": "07:00-23:00", "timezone": "Europe/Berlin", "source": "override"}  # fmt: skip
    assert d.slots.width("compile") == 2
    saved = json.load(open(env["tmp"] / "state" / "state.json"))["compile_day"]["override"]
    assert saved == {"day_width": 2, "day_window": "07:00-23:00", "timezone": "Europe/Berlin"}
    line = audit(env, "compile_settings")[-1]
    assert (line["principal"], line["result"], line["reason"]) == ("owner", "accepted", "two compiles by day")
    assert line["before"]["width"] == 1 and line["after"]["width"] == 2 and "reason" not in line["request"]
    assert loadctl.format_reply("set", r) == (
        "compile day set: 2 compile(s) 07:00-23:00 Europe/Berlin (override); was 1 compile(s) 07:00-23:00 UTC "
        "(config)")  # fmt: skip
    again = daemon(env, compile_cfg=CompileConfig())  # a restart keeps the override
    assert again.width_status("compile")["day"]["source"] == "override" and again.slots.width("compile") == 2
    r = setc(again, compile_day_clear=True)
    assert r["cleared"] and r["after"]["source"] == "config" and again.slots.width("compile") == 1
    assert audit(env, "compile_settings")[-1]["result"] == "cleared"
    r = again.rest_call("set", {"compile_day_width": 2, "reason": "from the phone"}, "192.0.2.9")
    assert r["ok"] and r["after"]["width"] == 2
    assert {"compile_day_width", "compile_day_window", "compile_timezone", "compile_day_clear"} <= POST_KEYS[
        "/v1/set"]  # fmt: skip


def test_an_agent_is_refused_and_bad_requests_change_nothing(env):  # noqa: F811
    d = daemon(env)
    for kw in ({"pid": AGENT}, {"owner": False}):
        assert setc(d, compile_day_width=1, **kw)["error"] == "owner_denied"
    assert [x["result"] for x in audit(env, "compile_settings")] == ["refused", "refused"]
    for kw, err in [({"compile_day_width": 5}, "invalid_args"), ({"compile_day_width": 0}, "invalid_args"),
                    ({"compile_day_width": "2"}, "bad_request"), ({"compile_day_width": 1.5}, "bad_request"),
                    ({"compile_day_window": "7-23"}, "invalid_args"),
                    ({"compile_timezone": "Mars/Base"}, "invalid_args"),
                    ({"compile_day_clear": True, "compile_day_width": 2}, "invalid_args"),
                    ({"compile_day_width": 2, "max_cores": 2.0}, "invalid_args"),
                    ({"compile_day_width": 2, "quiet_max_cores": 2.0}, "invalid_args"),
                    ({"compile_day_width": 2, "reason": " "}, "invalid_args")]:  # fmt: skip
        assert setc(d, **kw)["error"] == err, kw
    assert d.compile_width.override == {}


def test_status_object_and_the_status_lines(fake_host, env):  # noqa: F811
    host = fake_host("calm")
    env["fs"] = host.fs
    env["clock"].t = DAY
    d = daemon(env)
    os.makedirs(d.run_dir)
    d.sampler.prime(host.prev_stat)
    s = d.tick()
    assert validate_status(s) == []
    assert s["compile"] == {"width": 2, "quiet": False, "day": {"width": 2, "window": "07:00-23:00",
                            "timezone": "Europe/Berlin", "source": "config", "active": True},
                            "backoff": {"active": False, "reason": None, "since": None}}  # fmt: skip
    assert s["slots"]["compile"]["width"] == 2 and s["slots"]["compile"]["holders"] == []
    text = loadctl.format_status(s).splitlines()
    assert "  compile width 2: day 07:00-23:00 Europe/Berlin, 2 compiles" in text
    assert "  slot  compile: free (0 of 2)" in text
    off = {**s["compile"], "width": 1, "day": {**s["compile"]["day"], "active": False}}
    assert loadctl.format_compile_line(off).startswith("compile width 1 (outside the day window)")
    assert loadctl.format_compile_line({**off, "quiet": True}).startswith("compile width 1 (quiet hours)")
    assert loadctl.format_compile_line({**off, "day": {**off["day"], "width": 1}}) is None
    two = {**s["slots"]["compile"], "state": "held", "source": "loadgov", "held_since": "2026-11-27T12:00:00Z",
           "holder": "web-app a pid=1 since=x", "holders": [{"holder": "web-app a pid=1 since=x", "key": "ALPHA-9"},
                                                         {"holder": "alpha b pid=2 since=y", "key": None}]}  # fmt: skip
    assert loadctl.format_slot("compile", two) == (
        "compile: held 2 of 2 by web-app a pid=1 since=x, alpha b pid=2 since=y [loadgov] "
        "since 2026-11-27T12:00:00Z key ALPHA-9")  # fmt: skip


def test_loadctl_set_sends_the_compile_fields(monkeypatch):
    sent = {}
    S = {"width": 2, "window": "07:00-23:00", "timezone": "Europe/Berlin", "source": "override"}

    def req(_sock, op, args=None, **_k):
        sent.update(op=op, args=args)
        return {"ok": True, "cleared": False, "before": S, "after": S}

    monkeypatch.setattr(loadctl, "request", req)
    rc = loadctl.main(["set", "--compile-day-width", "2", "--compile-day-window", "07:00-23:00",
                       "--compile-timezone", "Europe/Berlin", "--owner", "--reason", "day"])  # fmt: skip
    a = sent["args"]
    assert rc == 0 and (a["compile_day_width"], a["compile_day_window"], a["compile_timezone"], a["owner"]) == (
        2, "07:00-23:00", "Europe/Berlin", True)  # fmt: skip
    loadctl.main(["set", "--compile-day-clear", "--owner", "--reason", "back"])
    assert sent["args"]["compile_day_clear"] is True and "compile_day_width" not in sent["args"]


def test_loadctl_run_asks_for_any_seat_and_a_fd_client_does_not(monkeypatch):
    sent = []

    def req(_sock, op, args=None, **_k):
        sent.append(args)
        return {"ok": True, "status": "granted", "holder": "x"}

    monkeypatch.setattr(loadctl, "request", req)
    monkeypatch.delenv("LOADGOV_KEY", raising=False)
    base = dict(slot="compile", project="web-app", label="a", pid=101, wait=False, timeout_s=None, key=None,
                kind="compile", no_lock=False, socket="/nonexistent.sock")  # fmt: skip
    loadctl.slot_acquire(SimpleNamespace(**base, fd=None, open_lock=True))
    loadctl.slot_acquire(SimpleNamespace(**base, fd=9, open_lock=False))
    assert sent[0]["any_seat"] is True and "any_seat" not in sent[1]
