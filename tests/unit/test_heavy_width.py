"""ILM-58: the heavy slot is 2 wide by day with the compile admission on its second seat, and the heavy and
compile widths back off to 1 under memory, swap or CPU pressure.

Fakes only: a SlotManager with a fake stat reader, injected memory, learned peaks and slice caps, a fake
cgroup tree, and the quiet-night daemon env (fake /proc, fake clock, fake docker). No host access."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import parity_config
from test_compile_memory import LOW, stat_text
from test_compile_memory import job as add_job
from test_quiet_nights import AGENT, DAY, OWNER, QUIET_CFG, audit, call, env, ts  # noqa: F401
from test_slots import mk_daemon

from loadgov.cli import loadctl
from loadgov.config import BackoffConfig, ConfigError, HeavyConfig, QuietConfig, parse_config
from loadgov.daemon.main import Daemon
from loadgov.daemon.rest import POST_KEYS
from loadgov.engines.backoff import Backoff
from loadgov.engines.compile_width import SlotWidth
from loadgov.engines.jobstats import PeakBook
from loadgov.engines.slots import Holder, SlotManager
from loadgov.host.procfs import HostFS
from loadgov.protocol import validate_status

UNIT = "build-work-web-app.slice"
DAYCFG = HeavyConfig(day_width=2, day_window="07:00-23:00", timezone="Europe/Berlin")
EXAMPLE = Path(__file__).resolve().parents[2] / "packaging" / "config" / "loadgov.toml.example"


class Rig:
    """A SlotManager whose heavy width, host memory, learned heavy peaks and slice cap the test sets."""

    def __init__(self, tmp_path, cap=0, used=1000, **cfg):
        self.clock_t, self.alive = 1000.0, set()
        fs = HostFS(proc_root=str(tmp_path), lock_root=str(tmp_path))
        self.m = SlotManager(
            fs, clock=lambda: self.clock_t, stat_reader=lambda p: stat_text(p) if p in self.alive else None
        )
        self.book, self.avail, self.total, self.busy, self.w = PeakBook(), 40000, 64000, False, 2
        self.m.heavy_cfg = HeavyConfig(**cfg)
        self.m.heavy_peak = lambda p, label, h, q: self.book.expected(p, label, h, q / 100)
        self.m.memory = lambda: (self.avail, self.total, LOW)
        self.m.work_running = lambda pid: self.busy
        self.caps = [{"unit": UNIT, "cap_mb": cap, "usage_mb": used}] if cap else []
        self.m.slice_caps = lambda p: [dict(c) for c in self.caps]
        self.m.width = lambda name: self.w if name == "heavy" else 1
        self.cg = tmp_path / "cg"
        self.m.fs.cgroup_root = str(self.cg)

    def acq(self, pid, label, project="web-app", kind="gate", **kw):
        self.alive.add(pid)
        self.clock_t += 0.1
        kw.setdefault("any_seat", True)  # loadctl run
        return self.m.acquire("heavy", project, label, pid, True, kind=kind, **kw)

    def tick(self, dt=1.0):
        self.clock_t += dt
        for w in self.m.slots["heavy"].queue:  # a polling client stays fresh
            w.seen = self.clock_t
        self.m.tick()

    def scope(self, pid, mb):
        """Bind holder `pid` to a job scope and set that scope's memory.current."""
        d = self.cg / f"job-{pid}.scope"
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.current").write_text(f"{mb * 2**20}\n")
        (d / "cgroup.procs").write_text(f"{pid}\n")
        if not self.m.slots["heavy"].holder_of(pid).scope:
            assert self.m.bind_scope("heavy", pid, f"job-{pid}.scope", f"/job-{pid}.scope", pid)

    def head(self):
        return self.m.summary()["heavy"]["waiters"][0]

    def holders(self):
        return [(h.pid, h.seat) for h in self.m.slots["heavy"].holders]

    def ops(self, prefix):
        return [e for e in self.m.drain_events() if e["op"].startswith(prefix)]


# ---- config -----------------------------------------------------------------------------------------


def test_heavy_and_backoff_defaults_and_validation():
    c = parse_config("")
    assert (c.heavy.day_width, c.heavy.day_window, c.heavy.timezone) == (1, "07:00-23:00", "UTC")
    assert (c.heavy.memory_admission, c.heavy.default_peak_mb) == (False, 8192)
    assert c.backoff == BackoffConfig(512, 300, 40.0, 60)
    h = parse_config('[heavy]\nday_width = 2\nday_window = "06:30-22:00"\ntimezone = "Europe/Berlin"\n').heavy
    assert (h.day_width, h.day_window, h.timezone) == (2, "06:30-22:00", "Europe/Berlin")
    for bad, msg in [("[heavy]\nday_width = 5", "heavy.day_width"), ("[heavy]\nday_width = true", "heavy.day"),
                     ('[heavy]\nday_window = "7-23"', "heavy.day_window"), ("[heavy]\nwidth = 2", "heavy:"),
                     ('[heavy]\ntimezone = "Mars/Base"', "heavy.timezone"),
                     ("[backoff]\ncalm_samples = 0", "backoff.calm_samples"),
                     ("[backoff]\ncpu_psi_pct = 0", "backoff.cpu_psi_pct"),
                     ("[backoff]\ncpu_psi_pct = true", "backoff.cpu_psi_pct"),
                     ("[backoff]\nswap_window_s = 5", "backoff.swap_window_s"),
                     ("[backoff]\nother = 1", "backoff:")]:  # fmt: skip
        with pytest.raises(ConfigError, match=msg):
            parse_config(bad + "\n")


@pytest.mark.parametrize("section", ["heavy", "backoff"])
def test_the_example_blocks_are_the_defaults_when_uncommented(section):
    block = EXAMPLE.read_text().split(f"# [{section}]\n", 1)[1].split("\n\n", 1)[0]
    lines = [ln[2:].split("#")[0] for ln in block.splitlines() if ln.startswith("# ") and "=" in ln]
    got = getattr(parse_config(f"[{section}]\n" + "\n".join(lines) + "\n"), section)
    assert got == getattr(parse_config(""), section)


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
        ("2026-10-25 05:59:59", "07:00-23:00", 1),  # DST ends: 07:00 CET is 06:00 UTC
        ("2026-10-25 06:00:00", "07:00-23:00", 2),
    ],
)
def test_the_heavy_width_follows_the_local_window_and_a_quiet_night_forces_1(utc, window, width):
    cfg = replace(DAYCFG, day_window=window)
    assert SlotWidth().width(cfg, ts(utc), quiet=False) == width
    assert SlotWidth().width(cfg, ts(utc), quiet=True) == 1


# ---- the first heavy job: today's behaviour -------------------------------------------------------------


def test_the_first_heavy_job_with_the_flag_off_never_reads_memory_or_the_slice(tmp_path):
    r = Rig(tmp_path)
    r.w = 1
    r.m.memory = lambda: pytest.fail("read memory for the first heavy job")
    r.m.slice_caps = lambda p: pytest.fail("read the slice for the first heavy job")
    assert r.acq(101, "gate")["status"] == "granted"
    assert r.m.slots["heavy"].holder.peak_mb is None and not r.ops("heavy_")
    r.w = 2  # also on a 2-wide slot: the first one is never held back
    r.m.release("heavy", 101)
    assert r.acq(102, "gate")["status"] == "granted"


def test_the_first_heavy_job_with_the_flag_on_takes_the_compile_admission_with_its_escapes(tmp_path):
    r = Rig(tmp_path, memory_admission=True, max_memory_wait_s=60)
    r.w, r.avail = 1, 5000
    q = r.acq(101, "gate")  # default peak 8192 + 3072 > 5000
    assert q["status"] == "queued" and q["reason"] == (
        "waiting for memory: needs ~11264 MB, 5000 MB free, admitted anyway in 1 min"
    )
    assert [e["op"] for e in r.ops("heavy_")] == ["heavy_wait_memory"]
    r.tick(61)
    assert r.holders() == [(101, 0)]
    assert [e["op"] for e in r.ops("heavy_")] == ["heavy_admitted_timeout"]


# ---- the second seat: host and slice, with the reservation ---------------------------------------------


def test_the_second_heavy_job_waits_for_host_memory_with_the_reservation_and_never_times_out(tmp_path):
    r = Rig(tmp_path)
    r.avail = 14000
    r.book.record("web-app", "a", 9000)
    r.book.record("alpha", "b", 5000)
    assert r.acq(101, "a")["status"] == "granted"  # the first: no admission (flag off)
    r.scope(101, 500)  # early in its build: it may still add 8500 MB
    q = r.acq(102, "b", project="alpha", client_lock=True)  # loadctl run: it opens the granted lock itself
    assert q["status"] == "queued" and q["admission"] == "host"
    assert q["reason"] == ("waiting for memory: needs ~8072 MB + 8500 MB reserved for running heavy jobs, "
                           "14000 MB free; a second heavy job starts only when it fits")  # fmt: skip
    w = r.head()
    assert (w["peak_mb"], w["reserved_mb"], w["needs_mb"], w["free_mb"]) == (5000, 8500, 16572, 14000)
    ev = r.ops("heavy_")
    assert [e["op"] for e in ev] == ["heavy_wait_memory"] and ev[0]["request"]["reserved_mb"] == 8500
    r.busy = False
    r.tick(100000)  # far past max_memory_wait_s, nothing else runs: still no second job
    assert r.holders() == [(101, 0)] and not r.ops("heavy_admitted")
    r.scope(101, 8500)  # A is at its peak: its usage left the reservation and entered MemAvailable
    r.avail = 8571  # one short of 5000 + 3072 + 500
    r.tick()
    assert r.holders() == [(101, 0)]
    r.avail = 8572
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)]
    h = r.m.slots["heavy"].holder_of(102)
    assert h.peak_mb == 5000
    granted = r.acq(102, "b", project="alpha", client_lock=True)
    assert granted["lock_path"].endswith("/host-heavy-slot-2.lock")
    assert granted["holder_path"].endswith("/host-heavy-slot-2.holder")


def test_the_second_heavy_job_needs_slice_room_and_starts_alone_once_the_first_ended(tmp_path):
    """The early phase: A is granted at low usage; B must not start beside it in the same capped slice."""
    r = Rig(tmp_path, cap=14336, used=1500)
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    assert r.acq(101, "a")["status"] == "granted"
    r.scope(101, 500)
    r.caps[0]["usage_mb"] = 2000
    q = r.acq(102, "b")  # 14336 - 2000 = 12336 MB looks free, but A may still add 8500 MB
    assert q["status"] == "queued" and q["admission"] == "slice"
    assert q["reason"] == (
        f"waiting for slice memory: needs ~5000 MB + 8500 MB reserved for running heavy jobs, 12336 MB free in "
        f"{UNIT} (cap 14336 MB, 2000 MB used); a second heavy job starts only when it fits")  # fmt: skip
    assert [e["op"] for e in r.ops("heavy_")] == ["heavy_wait_slice"]
    r.m.release("heavy", 101)  # A ends: B is the first heavy job again and starts on seat 0
    r.tick()
    assert r.holders() == [(102, 0)]


def test_b_starts_beside_a_when_both_peaks_fit(tmp_path):
    r = Rig(tmp_path, cap=16384, used=1500)
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    r.acq(101, "a")
    r.scope(101, 500)
    r.caps[0]["usage_mb"] = 2000
    assert r.acq(102, "b")["status"] == "granted"  # 16384 - 2000 - 8500 = 5884 >= 5000; host 40000 fits
    assert r.holders() == [(101, 0), (102, 1)]


def test_a_second_heavy_job_fails_closed_without_a_memory_sample(tmp_path):
    r = Rig(tmp_path)
    r.acq(101, "a")
    r.m.memory = lambda: None
    q = r.acq(102, "b")
    assert q["status"] == "queued" and q["reason"] == "waiting for the first memory sample"


def test_a_restored_holder_without_seat_or_peak_reserves_its_expected_peak_never_0(tmp_path):
    """A state.json written before ILM-58: the heavy holder has neither `seat` nor `peak_mb`."""
    r = Rig(tmp_path)
    r.alive.add(101)
    old = {"project": "web-app", "label": "gate", "pid": 101, "since": r.clock_t, "kind": "job", "start": 1,
           "scope": None, "cgroup": None, "job_pid": None, "job_start": None, "client_lock": True,
           "orphan": False, "job_kind": "gate", "key": None, "job_since": None}  # fmt: skip
    r.m.restore({"heavy": {"holder": old, "hold": None}})
    a = r.m.slots["heavy"].holder
    assert (a.pid, a.seat, a.peak_mb) == (101, 0, None)
    r.avail = 12000
    q = r.acq(102, "b")  # neither has history: [heavy] default_peak_mb for both
    assert "needs ~11264 MB + 8192 MB reserved for running heavy jobs" in q["reason"] and a.peak_mb == 8192
    (tmp_path / "learned").mkdir()
    learned = Rig(tmp_path / "learned")
    learned.book.record("web-app", "gate", 6000)
    learned.alive.add(101)
    learned.m.restore({"heavy": {"holder": old, "hold": None}})
    learned.avail = 12000
    assert "+ 6000 MB reserved" in learned.acq(102, "b")["reason"]


# ---- seats: the legacy --fd client, FIFO, a width drop ---------------------------------------------------


def test_a_fd_client_only_gets_seat_0_and_is_admitted_by_memory_beside_a_running_job(tmp_path):
    r = Rig(tmp_path)
    assert r.acq(101, "a", client_lock=True)["lock_path"].endswith("/host-heavy-slot.lock")
    fd = r.acq(102, "fd", client_lock=True, any_seat=False)  # its shell opened the legacy lock (--fd)
    assert fd["status"] == "queued"  # seat 1 is free and memory fits, but it can only lock seat 0
    run = r.acq(103, "run", client_lock=True)
    assert run["status"] == "queued"  # FIFO: behind the fd client
    r.m.release("heavy", 101)
    fd = r.acq(102, "fd", client_lock=True, any_seat=False)
    assert fd["status"] == "granted" and fd["lock_path"].endswith("/host-heavy-slot.lock")
    run = r.acq(103, "run", client_lock=True)
    assert run["status"] == "granted" and run["lock_path"].endswith("/host-heavy-slot-2.lock")
    r.m.release("heavy", 102)  # seat 0 is free, but 103 runs on seat 1: a fd client is a second job
    r.avail = 1000
    q = r.acq(104, "fd2", client_lock=True, any_seat=False)
    assert q["status"] == "queued" and q["reason"].startswith("waiting for memory: needs ~11264 MB")


def test_a_narrower_heavy_slot_stops_nobody(tmp_path):
    r = Rig(tmp_path)
    r.acq(101, "a")
    r.acq(102, "b")
    assert r.acq(103, "c")["status"] == "queued"
    r.w = 1  # the day window ended, a quiet night started or the slots backed off
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)] and not r.ops("slot_release")
    r.m.release("heavy", 101)
    assert r.holders() == [(102, 1)]  # one holder at width 1: nobody new
    r.m.release("heavy", 102)
    assert r.holders() == [(103, 0)]


def test_two_heavy_holders_survive_a_restart(tmp_path):
    r = Rig(tmp_path)
    r.acq(101, "a")
    r.acq(102, "b")
    saved = json.loads(json.dumps(r.m.to_state()))
    again = Rig(tmp_path)
    again.alive = set(r.alive)
    again.m.restore(saved)
    assert again.holders() == [(101, 0), (102, 1)]
    s = again.m.summary()["heavy"]
    assert s["width"] == 2 and [x["seat"] for x in s["holders"]] == [0, 1]


# ---- learning the heavy peaks -------------------------------------------------------------------------


def test_heavy_jobs_teach_their_peak_with_the_incomplete_rule_and_it_is_saved(fake_host, tmp_path):
    d, _ = mk_daemon(fake_host, tmp_path)
    for unit, kind, label, slot, peak, cause in (
        ("u1", "gate", "gate", "heavy", 7000, {"exit_code": 0}),
        ("u2", "gate", "gate", "heavy", 5000, {"timeout": True}),  # stopped early and lower: not learned
        ("u3", "gate", "gate", "heavy", 9000, {"cancelled": True}),  # stopped and higher: learned
        ("u4", "image", "beta", "heavy", 3000, {"exit_code": 0}),
        ("u5", "compile", "app_core", "compile", 4000, {"exit_code": 0}),
        ("u6", "impl", "impl", None, 6000, {"exit_code": 0}),
    ):
        j = add_job(d, unit, kind, label, peak=peak)
        j.slot = slot
        d.jobs.end(unit, report=cause)
    assert d.jobs.heavy_peaks.to_state() == {"web-app": {"gate": [7000.0, 9000.0], "beta": [3000.0]}}
    assert d.jobs.peaks.to_state() == {"web-app": {"app_core": [4000.0]}}
    assert d.jobs.expected_heavy_peak_mb("web-app", "gate", 20, 100) == 9000
    # a label without history: the project's gate p100 from job_stats, which counts every ending
    assert d.jobs.expected_heavy_peak_mb("web-app", "never_ran", 20, 100) == 9000
    assert d.jobs.expected_heavy_peak_mb("other", "never_ran", 20, 100) is None
    d._save_state()
    assert json.load(open(d.store.path))["heavy_peaks"]["web-app"]["gate"] == [7000.0, 9000.0]
    d2, _ = mk_daemon(fake_host, tmp_path)
    assert d2.jobs.heavy_peaks.to_state() == d.jobs.heavy_peaks.to_state()


# ---- the back-off engine ----------------------------------------------------------------------------------

CFG = BackoffConfig(swap_growth_mb=512, swap_window_s=300, cpu_psi_pct=40.0, calm_samples=3)
HIGH = 6144


def sample(avail=20000, swap_used=100, swap_total=8192, psi=0.0):
    return {"memory": {"avail_mb": avail}, "swap": {"total_mb": swap_total, "used_mb": swap_used},
            "cpu": {"psi_effective": psi}}  # fmt: skip


def trig(b, s, t=0.0, guard=None, paused=0, swap_min=1024, cfg=CFG):
    return b.triggers(cfg, t, s, HIGH, guard, paused, swap_min)


@pytest.mark.parametrize(
    "kw, expect",
    [
        ({"s": sample(avail=6143)}, "memory pressure: avail 6143 MB below the guard's resume level 6144 MB"),
        (
            {"s": sample(), "guard": "avail 9000 MB falling 3000 MB per sample"},
            "memory pressure: avail 9000 MB falling 3000 MB per sample",
        ),
        ({"s": sample(), "paused": 1}, "memory pressure: 1 paused by the memory guard"),
        ({"s": sample(swap_used=7500)}, "swap growth: swap free 692 MB below 1024 MB"),
        ({"s": sample(psi=40.5)}, "CPU pressure: cpu PSI avg60 40.5 % above 40 %"),
    ],
)
def test_each_trigger_is_named(kw, expect):
    assert trig(Backoff(), **kw) == [expect]


def test_a_calm_sample_and_the_edges_of_each_threshold_are_no_trigger():
    b = Backoff()
    assert trig(b, sample(avail=HIGH, swap_used=8192 - 1024, psi=40.0)) == []
    assert trig(Backoff(), sample(swap_used=8000, swap_total=0)) == []  # no swap configured: no headroom rule
    assert trig(Backoff(), sample(swap_used=7500), swap_min=0) == []  # the guard's headroom rule off


def test_swap_growth_counts_within_the_window_from_its_lowest_point():
    b = Backoff()
    assert trig(b, sample(swap_used=1000), t=0) == []
    assert trig(b, sample(swap_used=800), t=100) == []
    assert trig(b, sample(swap_used=1312), t=200) == []  # 512 over the lowest: not more than the limit
    assert trig(b, sample(swap_used=1313), t=250) == [
        "swap growth: swap grew 513 MB within 300 s (limit 512 MB)"]  # fmt: skip
    b = Backoff()
    trig(b, sample(swap_used=1000), t=0)
    assert trig(b, sample(swap_used=1600), t=301) == []  # the low point left the window


def test_hysteresis_starts_at_once_and_ends_after_calm_samples():
    b = Backoff()
    assert b.step(CFG, 10.0, ["CPU pressure: x"]) == "start"
    assert b.status() == {"active": True, "reason": "CPU pressure: x", "since": "1970-01-01T00:00:10Z"}
    assert b.step(CFG, 15.0, []) is None and b.step(CFG, 20.0, []) is None
    assert b.step(CFG, 25.0, ["swap growth: y"]) is None  # a trigger again: the calm count starts over
    assert b.active and b.reason == "swap growth: y" and b.since == 10.0  # the same episode
    assert [b.step(CFG, 30.0 + i, []) for i in range(3)] == [None, None, "end"]
    assert b.status() == {"active": False, "reason": None, "since": None}


# ---- the daemon: back-off caps both widths, audit, alert, status ------------------------------------------

QUIET_OFF = QuietConfig()


def daemon(env, quiet=QUIET_OFF, **cfg):  # noqa: F811
    e = env
    cfg.setdefault("heavy", DAYCFG)
    cfg.setdefault("compile", replace(parity_config().compile, day_width=2, day_window="07:00-23:00",
                                      timezone="Europe/Berlin"))  # fmt: skip
    cfg.setdefault("backoff", replace(BackoffConfig(), calm_samples=3))
    return Daemon(
        e["fs"], state_dir=str(e["tmp"] / "state"), log_dir=str(e["tmp"] / "log"), env_file=None,
        run_dir=str(e["tmp"] / "run"), compat_link=None,
        config=parity_config(quiet=quiet, **cfg), clock=e["clock"],
        quiet_options={"runner": e["docker"], "names": lambda: [], "present": lambda: False},
    )  # fmt: skip


def own_holder(d, seat):
    """A heavy holder bound to this test process (alive, and never signalled by anything here)."""
    h = Holder("web-app", f"gate-{seat}", os.getpid(), d.clock(), seat=seat)
    d.slots.slots["heavy"].holders.append(h)
    return h


def step(d, s):
    d._backoff_step(s)
    d.width_step()


@pytest.mark.parametrize(
    "s, why",
    [
        (sample(avail=5000), "memory pressure"),
        (sample(swap_used=7500), "swap growth"),
        (sample(psi=75.0), "CPU pressure"),
    ],
)
def test_a_trigger_backs_off_heavy_and_compile_to_1_and_never_stops_a_running_job(env, s, why):  # noqa: F811
    env["clock"].t = DAY
    d = daemon(env)
    step(d, sample())
    assert (d.slots.width("heavy"), d.slots.width("compile")) == (2, 2)
    a, b = own_holder(d, 0), own_holder(d, 1)
    env["clock"].t += 5
    step(d, s)
    assert (d.slots.width("heavy"), d.slots.width("compile")) == (1, 1)
    assert d.slots.slots["heavy"].holders == [a, b]  # both run on
    start = audit(env, "slot_backoff")
    assert [(x["result"], x["principal"]) for x in start] == [("start", "system")]
    assert start[0]["reason"].startswith(why)
    widths = audit(env, "heavy_width") + audit(env, "compile_width")
    assert [(x["before"], x["after"]) for x in widths] == [(2, 1), (2, 1)]
    assert all(f"backed off: {why}" in x["reason"] for x in widths)
    alerts = [e for e in d.watch.summary()["events"] if e["key"] == "slot_backoff"]
    assert [(e["type"], e["level"]) for e in alerts] == [("alert", "warning")]
    for _ in range(2):  # calm, but not long enough yet
        env["clock"].t += 5
        step(d, sample())
    assert d.slots.width("heavy") == 1 and len(audit(env, "slot_backoff")) == 1
    env["clock"].t += 5
    step(d, s)  # pressure again inside the episode: no second alert, no second start
    for _ in range(3):
        env["clock"].t += 5
        step(d, sample())
    assert (d.slots.width("heavy"), d.slots.width("compile")) == (2, 2)
    assert [x["result"] for x in audit(env, "slot_backoff")] == ["start", "end"]
    alerts = [e for e in d.watch.summary()["events"] if e["key"] == "slot_backoff"]
    assert [e["type"] for e in alerts] == ["alert", "resolved"]
    assert d.slots.slots["heavy"].holders == [a, b] and not audit(env, "slot_release")


def test_a_guard_pause_backs_off_and_the_guard_trend_rule_is_reused(env):  # noqa: F811
    env["clock"].t = DAY
    d = daemon(env)
    d.memguard.engine.pressure_now = lambda: "avail 9000 MB falling 3000 MB per sample, ..."
    step(d, sample())
    assert (
        d.backoff.reason.startswith("memory pressure: avail 9000 MB falling") and d.slots.width("heavy") == 1
    )


def test_a_failing_check_fails_closed(env):  # noqa: F811
    env["clock"].t = DAY
    d = daemon(env)
    step(d, {"memory": {}})  # unreadable sample
    assert d.backoff.active and d.slots.width("heavy") == 1
    start = audit(env, "slot_backoff")
    assert [(x["result"], x["reason"]) for x in start] == [("start", "back-off check failed (see the log)")]
    alerts = [e for e in d.watch.summary()["events"] if e["key"] == "slot_backoff"]
    assert [(e["type"], e["level"]) for e in alerts] == [("alert", "warning")]
    step(d, {"memory": {}})  # still failing: the same episode, no second start
    assert len(audit(env, "slot_backoff")) == 1
    for _ in range(3):  # calm_samples = 3
        env["clock"].t += 5
        step(d, sample())
    assert [x["result"] for x in audit(env, "slot_backoff")] == ["start", "end"]
    alerts = [e for e in d.watch.summary()["events"] if e["key"] == "slot_backoff"]
    assert [e["type"] for e in alerts] == ["alert", "resolved"] and d.slots.width("heavy") == 2


def test_a_missing_cpu_psi_is_a_trigger():
    s = sample()
    del s["cpu"]["psi_effective"]
    assert trig(Backoff(), s) == ["CPU pressure: cpu PSI unreadable"]
    s["cpu"]["psi_effective"] = None
    assert trig(Backoff(), s) == ["CPU pressure: cpu PSI unreadable"]


def test_a_quiet_night_keeps_1_heavy_job(env):  # noqa: F811
    env["clock"].t = ts("2026-11-27 11:00:00")  # 12:00 Berlin: the day window is open
    d = daemon(env, quiet=replace(QUIET_CFG, window="12:30-13:30"))
    step(d, sample())
    assert d.slots.width("heavy") == 2
    env["clock"].t = ts("2026-11-27 11:45:00")  # quiet
    step(d, sample())
    assert d.slots.width("heavy") == 1 and d.width_status("heavy")["quiet"] is True
    line = audit(env, "heavy_width")[-1]
    assert (line["before"], line["after"]) == (2, 1) and "quiet hours: 1 heavy job at a time" in line[
        "reason"
    ]


# ---- owner settings ---------------------------------------------------------------------------------------


def seth(d, pid=OWNER, **kw):
    kw.setdefault("owner", True)
    kw.setdefault("reason", "two gates by day")
    return call(d, "set", pid, **kw)


def test_owner_set_clear_persistence_and_audit(env):  # noqa: F811
    env["clock"].t = DAY
    d = daemon(env, heavy=HeavyConfig())
    assert d.slots.width("heavy") == 1
    r = seth(d, heavy_day_width=2, heavy_day_window="07:00-23:00", heavy_timezone="Europe/Berlin")
    assert r["ok"] and r["slot"] == "heavy" and r["after"] == {
        "width": 2, "window": "07:00-23:00", "timezone": "Europe/Berlin", "source": "override"}  # fmt: skip
    assert d.slots.width("heavy") == 2 and d.slots.width("compile") == 2  # compile has its own config
    saved = json.load(open(env["tmp"] / "state" / "state.json"))["heavy_day"]["override"]
    assert saved == {"day_width": 2, "day_window": "07:00-23:00", "timezone": "Europe/Berlin"}
    line = audit(env, "heavy_settings")[-1]
    assert (line["principal"], line["result"], line["before"]["width"], line["after"]["width"]) == (
        "owner", "accepted", 1, 2)  # fmt: skip
    assert loadctl.format_reply("set", r) == (
        "heavy day set: 2 heavy job(s) 07:00-23:00 Europe/Berlin (override); was 1 heavy job(s) 07:00-23:00 UTC "
        "(config)")  # fmt: skip
    again = daemon(env, heavy=HeavyConfig())  # a restart keeps the override
    assert again.width_status("heavy")["day"]["source"] == "override" and again.slots.width("heavy") == 2
    r = seth(again, heavy_day_clear=True)
    assert r["cleared"] and r["after"]["source"] == "config" and again.slots.width("heavy") == 1
    assert audit(env, "heavy_settings")[-1]["result"] == "cleared"
    r = again.rest_call("set", {"heavy_day_width": 2, "reason": "from the phone"}, "192.0.2.9")
    assert r["ok"] and r["after"]["width"] == 2
    assert {"heavy_day_width", "heavy_day_window", "heavy_timezone", "heavy_day_clear"} <= POST_KEYS[
        "/v1/set"
    ]


def test_an_agent_is_refused_and_bad_requests_change_nothing(env):  # noqa: F811
    d = daemon(env)
    for kw in ({"pid": AGENT}, {"owner": False}):
        assert seth(d, heavy_day_width=1, **kw)["error"] == "owner_denied"
    assert [x["result"] for x in audit(env, "heavy_settings")] == ["refused", "refused"]
    for kw, err in [({"heavy_day_width": 5}, "invalid_args"), ({"heavy_day_width": "2"}, "bad_request"),
                    ({"heavy_day_window": "7-23"}, "invalid_args"), ({"heavy_timezone": "Mars/Base"}, "invalid_args"),
                    ({"heavy_day_clear": True, "heavy_day_width": 2}, "invalid_args"),
                    ({"heavy_day_width": 2, "compile_day_width": 2}, "invalid_args"),
                    ({"heavy_day_width": 2, "max_cores": 2.0}, "invalid_args"),
                    ({"heavy_day_width": 2, "day_max_cores": 2.0}, "invalid_args"),
                    ({"heavy_day_width": 2, "reason": " "}, "invalid_args")]:  # fmt: skip
        assert seth(d, **kw)["error"] == err, kw
    assert d.heavy_width.override == {} and d.compile_width.override == {}


def test_loadctl_set_sends_the_heavy_fields(monkeypatch):
    sent = {}

    def req(_sock, op, args=None, **_k):
        sent.update(op=op, args=args)
        S = {"width": 2, "window": "07:00-23:00", "timezone": "Europe/Berlin", "source": "override"}
        return {"ok": True, "slot": "heavy", "cleared": False, "before": S, "after": S}

    monkeypatch.setattr(loadctl, "request", req)
    rc = loadctl.main(["set", "--heavy-day-width", "2", "--heavy-day-window", "07:00-23:00",
                       "--heavy-timezone", "Europe/Berlin", "--owner", "--reason", "day"])  # fmt: skip
    a = sent["args"]
    assert rc == 0 and (a["heavy_day_width"], a["heavy_day_window"], a["heavy_timezone"]) == (
        2, "07:00-23:00", "Europe/Berlin")  # fmt: skip
    assert "compile_day_width" not in a
    loadctl.main(["set", "--heavy-day-clear", "--owner", "--reason", "back"])
    assert sent["args"]["heavy_day_clear"] is True and "heavy_day_width" not in sent["args"]


# ---- status -------------------------------------------------------------------------------------------------


def test_status_object_and_the_status_lines(fake_host, env):  # noqa: F811
    host = fake_host("calm")
    env["fs"] = host.fs
    env["clock"].t = DAY
    d = daemon(env)
    os.makedirs(d.run_dir)
    d.sampler.prime(host.prev_stat)
    s = d.tick()
    assert validate_status(s) == []
    calm = {"active": False, "reason": None, "since": None}
    assert s["heavy"] == {"width": 2, "quiet": False, "backoff": calm, "day": {
        "width": 2, "window": "07:00-23:00", "timezone": "Europe/Berlin", "source": "config", "active": True}}  # fmt: skip
    assert s["compile"]["backoff"] == calm
    sl = s["slots"]["heavy"]
    assert (sl["width"], sl["holders"], sl["memory_admission"]) == (2, [], False)
    text = loadctl.format_status(s).splitlines()
    assert "  heavy width 2: day 07:00-23:00 Europe/Berlin, 2 heavy jobs" in text
    assert "  slot  heavy: free (0 of 2)" in text
    assert not [ln for ln in text if "backoff" in ln]
    d._backoff_step({**s, "swap": {**s["swap"], "used_mb": s["swap"]["total_mb"]}})  # swap is full
    d.width_step()
    st = d.dispatch({"v": 1, "op": "status"})["status"]
    assert validate_status(st) == []
    assert st["heavy"]["width"] == 1 and st["heavy"]["backoff"]["active"] is True
    assert st["slots"]["heavy"]["width"] == 1 and st["compile"]["width"] == 1
    text = loadctl.format_status(st).splitlines()
    assert any(ln.startswith("  heavy width 1 (backed off: swap growth: swap free") for ln in text)
    assert any(ln.startswith("  compile width 1 (backed off: swap growth") for ln in text)
    assert any(ln.startswith("  warn  backoff since ") for ln in text)
