"""ILM-60, review of 7bac1ef: the compile slot is a heavy neighbour of the image lane too, the lane heads are
granted by waiting time, and the quiet night, slice room and width drop with the lane on.

Fakes only (see test_image_slot.py)."""

import json
from dataclasses import replace

from test_compile_memory import stat_text
from test_heavy_width import daemon, sample, step
from test_image_slot import ImgRig
from test_quiet_nights import QUIET_CFG, env, ts  # noqa: F401

from loadgov.config import ImageConfig


def comp(r, pid, label="crate", **kw):
    """A compile-slot holder (loadctl run --kind compile): it takes the compile slot, not the heavy one."""
    r.alive.add(pid)
    r.clock_t += 0.1
    kw.setdefault("client_lock", True)
    return r.m.acquire("compile", "web-app", label, pid, True, kind="compile", any_seat=True, **kw)


# ---- (a) strict admission beside ANY running holder --------------------------------------------------


def test_an_image_job_beside_a_compile_gets_the_strict_admission_with_the_compile_reserved(tmp_path):
    r = ImgRig(tmp_path)
    assert comp(r, 101)["status"] == "granted"
    r.avail = 12287  # peak 8192 + floor 3072 + the compile's 1024 MB default peak, one short
    q = r.img(102)
    assert q["status"] == "queued" and q["admission"] == "host"
    assert q["reason"] == ("waiting for memory: needs ~11264 MB + 1024 MB reserved for running heavy jobs, "
                           "12287 MB free; a second heavy job starts only when it fits")  # fmt: skip
    r.tick(100000)  # no idle escape, no timeout
    assert r.holders() == []
    r.avail = 12288
    r.tick()
    assert r.holders() == [(102, 0)]


def test_an_image_job_beside_a_compile_fails_closed_and_a_legacy_compile_holder_counts(tmp_path):
    r = ImgRig(tmp_path)
    comp(r, 101)
    r.m.memory = lambda: None
    assert r.img(102)["reason"] == "waiting for the first memory sample"
    r.m.memory = lambda: (r.avail, r.total, 3072)
    r.m.release("compile", 101)
    r.m.slots["compile"].legacy = {"line": None, "pid": None, "since": None}  # a raw compile lock is held
    r.avail = 12287
    r.tick()
    assert r.holders() == []  # reserved at the compile default peak, 1024 MB
    r.avail = 12288
    r.tick()
    assert r.holders() == [(102, 0)]


def test_a_restored_compile_holder_is_reserved_for_the_image_job(tmp_path):
    r = ImgRig(tmp_path)
    comp(r, 101)
    saved = json.loads(json.dumps(r.m.to_state()))
    again = ImgRig(tmp_path)
    again.alive = set(r.alive)
    again.m.restore(saved)
    again.avail = 12287
    assert again.img(102)["status"] == "queued"
    again.avail = 12288
    again.tick()
    assert again.holders() == [(102, 0)]


def test_a_gate_beside_a_compile_is_as_ilm_58_has_it(tmp_path):
    r = ImgRig(tmp_path)
    comp(r, 101)
    r.avail = 100  # no admission for the first heavy job, and the back-off does not touch it
    r.bo = True
    assert r.gate(102)["status"] == "granted"


# ---- (b) and (c) the back-off against the compile slot --------------------------------------------------


def test_under_back_off_no_image_job_starts_beside_a_compile(tmp_path):
    r = ImgRig(tmp_path)
    comp(r, 101)
    r.bo = True
    q = r.img(102)
    assert q["status"] == "queued" and "reason" not in q  # memory is plenty: only the back-off holds it
    r.tick(100000)
    assert r.holders() == []
    r.bo = False
    r.tick()
    assert r.holders() == [(102, 0)]


def test_under_back_off_no_compile_starts_beside_a_running_image_job(tmp_path):
    r = ImgRig(tmp_path)
    r.img(101)
    r.bo = True
    assert comp(r, 102)["status"] == "queued"
    r.tick(5)
    assert not r.m.slots["compile"].holders
    r.bo = False
    r.tick()
    assert [h.pid for h in r.m.slots["compile"].holders] == [102]


def test_with_the_switch_off_the_compile_slot_and_the_image_job_ignore_each_other(tmp_path):
    r = ImgRig(tmp_path, lane=False)
    r.avail, r.bo = 100, True
    comp(r, 101)
    assert r.img(102)["status"] == "granted"  # no admission, no lane rule: today's behaviour
    r.m.release("compile", 101)
    assert comp(r, 103, "other")["status"] == "granted"  # a compile beside an image job in the heavy slot


# ---- fairness ---------------------------------------------------------------------------------------


def test_the_head_that_waited_longest_is_granted_first_not_always_the_heavy_lane(tmp_path):
    r = ImgRig(tmp_path)
    r.gate(101)
    r.bo = True
    assert r.img(102)["status"] == "queued"  # waits first
    assert r.gate(103, "newer")["status"] == "queued"
    r.m.release("heavy", 101)  # both heads fit now (1 seat under the back-off): the older one goes
    assert r.holders() == [(102, 0)]
    assert [w["pid"] for w in r.m.summary()["heavy"]["waiters"]] == [103]


# ---- quiet nights, slice room, a width drop -------------------------------------------------------------


def test_a_quiet_night_with_the_lane_on_runs_one_gate_plus_one_image_job(env):  # noqa: F811
    env["clock"].t = ts("2026-11-27 11:45:00")  # 12:45 Berlin
    d = daemon(env, quiet=replace(QUIET_CFG, window="12:30-13:30"), image=ImageConfig(separate_slot=True))
    step(d, sample())
    assert d.slots.width("heavy") == 1 and d.width_status("heavy")["quiet"] is True
    (env["tmp"] / "lock").mkdir(exist_ok=True)
    d.slots.stat_reader = lambda p: stat_text(p)
    d.slots.memory = lambda: (40000, 64000, 3072)
    gate = d.slots.acquire(
        "heavy", "web-app", "gate", 9001, True, kind="gate", client_lock=True, any_seat=True
    )
    img = d.slots.acquire(
        "heavy", "web-app", "img", 9002, True, kind="image", client_lock=True, any_seat=True
    )
    gate2 = d.slots.acquire(
        "heavy", "web-app", "g2", 9003, True, kind="gate", client_lock=True, any_seat=True
    )
    assert (gate["status"], img["status"], gate2["status"]) == ("granted", "granted", "queued")
    assert d.slots.summary()["heavy"]["image_lane"] is True and d.slots.width("heavy") == 1


def test_the_image_job_needs_room_in_its_projects_slice_beside_a_gate(tmp_path):
    r = ImgRig(tmp_path, cap=14336, used=1500)
    r.book.record("web-app", "a", 9000)
    r.book.record("web-app", "b", 5000)
    r.gate(101, "a")
    r.scope(101, 500)
    r.caps[0]["usage_mb"] = 2000  # 12336 MB free, but the gate may still add 8500
    q = r.img(102, "b")
    assert q["status"] == "queued" and q["admission"] == "slice"
    assert q["reason"].endswith("; a second heavy job starts only when it fits")
    r.caps[0]["cap_mb"] = 16384  # 16384 - 2000 - 8500 = 5884 >= 5000
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)]


def test_a_width_drop_with_three_holders_stops_nobody_and_the_lanes_refill_in_order(tmp_path):
    r = ImgRig(tmp_path)
    r.w = 2
    r.gate(101)
    r.gate(102, "second")
    r.img(103)
    assert sorted(r.holders()) == [(101, 0), (102, 1), (103, 2)]
    assert r.gate(104, "third")["status"] == "queued" and r.img(105, "next")["status"] == "queued"
    r.w = 1  # the day window ended
    r.tick()
    assert len(r.holders()) == 3 and not r.ops("slot_release")
    r.m.release("heavy", 101)
    assert sorted(r.holders()) == [(102, 1), (103, 2)]  # one gate still runs: the width is 1
    r.m.release("heavy", 102)
    assert sorted(r.holders()) == [(103, 2), (104, 0)]  # the gate lane refills beside the image job
    assert [w["pid"] for w in r.m.summary()["heavy"]["waiters"]] == [105]
