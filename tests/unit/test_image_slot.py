"""ILM-60: image jobs queue in a lane of their own, 1 wide, and run beside a heavy job when the strict memory
admission lets them and no slot back-off is active; the legacy heavy lock stays theirs when they run alone.

Fakes only: a SlotManager with a fake stat reader, injected memory and learned peaks, lock files in a tmp
dir. No host access."""

import fcntl
import json
import os
from pathlib import Path

import pytest
from test_heavy_width import Rig

from loadgov.config import ConfigError, ImageConfig, parse_config
from loadgov.engines.image import ImageTrain

EXAMPLE = Path(__file__).resolve().parents[2] / "packaging" / "config" / "loadgov.toml.example"


class ImgRig(Rig):
    """The heavy-slot rig at width 1 with the image lane on and a switchable back-off."""

    def __init__(self, tmp_path, lane=True, **kw):
        super().__init__(tmp_path, **kw)
        self.w, self.lane, self.bo = 1, lane, False
        self.m.image_lane = lambda: self.lane
        self.m.backoff = lambda: self.bo

    def img(self, pid, label="img", **kw):
        kw.setdefault("client_lock", True)  # loadctl run opens the granted lock itself
        return self.acq(pid, label, kind="image", **kw)

    def gate(self, pid, label="gate", **kw):
        kw.setdefault("client_lock", True)
        return self.acq(pid, label, kind="gate", **kw)


# ---- config -----------------------------------------------------------------------------------------


def test_the_switch_defaults_to_off_and_is_validated():
    assert parse_config("").image.separate_slot is False
    assert parse_config("[image]\nseparate_slot = true\n").image.separate_slot is True
    for bad in ("separate_slot = 1", 'separate_slot = "yes"'):
        with pytest.raises(ConfigError, match="image.separate_slot"):
            parse_config(f"[image]\n{bad}\n")


def test_the_example_block_is_the_defaults_when_uncommented():
    block = EXAMPLE.read_text().split("# [image]\n", 1)[1].split("\n\n", 1)[0]
    lines = [ln[2:].split("#")[0] for ln in block.splitlines() if ln.startswith("# ") and "=" in ln]
    assert any(ln.startswith("separate_slot") for ln in lines)
    assert parse_config("[image]\n" + "\n".join(lines) + "\n").image == ImageConfig()


# ---- an image job beside a gate ----------------------------------------------------------------------


def test_an_image_job_no_longer_waits_for_a_gate_when_memory_admits_it(tmp_path):
    r = ImgRig(tmp_path)
    assert r.gate(101)["lock_path"].endswith("/host-heavy-slot.lock")
    img = r.img(102)
    assert img["status"] == "granted" and img["lock_path"].endswith("/host-heavy-slot-2.lock")
    assert r.holders() == [(101, 0), (102, 1)]
    s = r.m.summary()["heavy"]
    assert s["image_lane"] is True and s["width"] == 1


def test_an_image_job_alone_takes_the_legacy_heavy_lock_and_a_gate_starts_beside_it(tmp_path):
    r = ImgRig(tmp_path)
    img = r.img(101)
    assert img["status"] == "granted" and img["lock_path"].endswith(
        "/host-heavy-slot.lock"
    )  # raw lock sees it
    gate = r.gate(102)  # the gate is not blocked by the image build: seat 1, strict admission passed
    assert gate["status"] == "granted" and gate["lock_path"].endswith("/host-heavy-slot-2.lock")


def test_the_image_job_waits_when_memory_does_not_admit_it_and_never_times_out(tmp_path):
    r = ImgRig(tmp_path)
    r.avail = 14000  # a gate may still add 8192 MB; the image needs 8192 + 3072 more
    r.gate(101)
    q = r.img(102)
    assert q["status"] == "queued" and q["admission"] == "host" and q["position"] == 1
    assert q["reason"].endswith("; a second heavy job starts only when it fits")
    w = r.head()
    assert (w["lane"], w["position"], w["reserved_mb"]) == ("image", 1, 8192)
    r.tick(100000)  # past max_memory_wait_s: no idle escape, no timeout while a gate runs
    assert r.holders() == [(101, 0)]
    r.avail = 40000
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)]


def test_the_image_job_fails_closed_before_the_first_memory_sample(tmp_path):
    r = ImgRig(tmp_path)
    r.gate(101)
    r.m.memory = lambda: None
    assert r.img(102)["reason"] == "waiting for the first memory sample"


def test_the_image_queue_is_separate_a_blocked_image_does_not_hold_back_a_gate(tmp_path):
    r = ImgRig(tmp_path)
    r.avail = 14000
    r.gate(101)
    assert r.gate(103)["status"] == "queued"  # the heavy lane is full (width 1)
    assert r.img(102)["status"] == "queued"
    r.m.release("heavy", 101)
    assert r.holders() == [(103, 0)]  # the next gate starts; the image still waits for memory
    assert [w["lane"] for w in r.m.summary()["heavy"]["waiters"]] == ["image"]


def test_the_image_lane_is_1_wide_whatever_the_heavy_width(tmp_path):
    r = ImgRig(tmp_path)
    r.w = 2
    r.gate(101)
    r.img(102)
    assert r.img(103, "second")["status"] == "queued"
    assert r.gate(104)["status"] == "granted"  # the heavy lane has its second seat; the image keeps seat 1
    assert sorted(r.holders()) == [(101, 0), (102, 1), (104, 2)]


# ---- the back-off, both ways --------------------------------------------------------------------------


def test_under_back_off_no_image_job_starts_beside_a_gate_and_a_running_one_is_never_stopped(tmp_path):
    r = ImgRig(tmp_path)
    r.gate(101)
    r.bo = True
    q = r.img(102)
    assert q["status"] == "queued" and "reason" not in q  # memory is plenty: the back-off holds it
    r.tick(100000)
    assert r.holders() == [(101, 0)]
    r.bo = False
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)]
    r.bo = True  # an episode starts with both running: nobody is stopped
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)] and not r.ops("slot_release")


def test_under_back_off_a_heavy_job_does_not_start_beside_a_running_image_job(tmp_path):
    r = ImgRig(tmp_path)
    r.img(101)
    r.bo = True
    assert r.gate(102)["status"] == "queued"
    r.tick()
    assert r.holders() == [(101, 0)]
    r.bo = False
    r.tick()
    assert r.holders() == [(101, 0), (102, 1)]


def test_a_heavy_job_waits_for_memory_beside_a_running_image_job(tmp_path):
    r = ImgRig(tmp_path)
    r.avail = 14000
    r.img(101)
    q = r.gate(102)
    assert q["status"] == "queued" and q["reason"].endswith("; a second heavy job starts only when it fits")
    r.tick(100000)
    assert r.holders() == [(101, 0)]


def test_under_back_off_an_image_job_still_starts_when_nothing_else_runs(tmp_path):
    r = ImgRig(tmp_path)
    r.bo = True
    assert r.img(101)["status"] == "granted"  # today's behaviour: the back-off only stops a second seat


# ---- the switch off: today's behaviour ----------------------------------------------------------------


def test_with_the_switch_off_an_image_job_queues_in_the_heavy_queue_behind_a_gate(tmp_path):
    r = ImgRig(tmp_path, lane=False)
    r.gate(101)
    q = r.img(102)
    assert q["status"] == "queued" and "reason" not in q and q["position"] == 1  # no admission, no seat
    assert r.gate(103)["status"] == "queued"
    waiters = r.m.summary()["heavy"]["waiters"]
    assert [(w["lane"], w["position"]) for w in waiters] == [("heavy", 1), ("heavy", 2)]
    assert r.m.summary()["heavy"]["image_lane"] is False
    r.tick(100000)
    assert r.holders() == [(101, 0)]
    r.m.release("heavy", 101)
    assert r.holders() == [(102, 0)]  # FIFO: the image job first, alone on the legacy lock


# ---- restored state -----------------------------------------------------------------------------------


def test_restored_gate_and_image_holders_count_in_their_lanes(tmp_path):
    r = ImgRig(tmp_path)
    r.gate(101)
    r.img(102)
    saved = json.loads(json.dumps(r.m.to_state()))
    again = ImgRig(tmp_path)
    again.alive = set(r.alive)
    again.m.restore(saved)
    assert again.holders() == [(101, 0), (102, 1)]
    assert again.img(103, "next")["status"] == "queued"  # the image lane is 1 wide
    assert again.gate(104, "next")["status"] == "queued"  # and so is the heavy lane
    again.m.release("heavy", 102)
    again.tick()
    assert again.holders() == [(101, 0), (103, 1)]  # the image seat is free again: the image head takes it
    assert [w["pid"] for w in again.m.summary()["heavy"]["waiters"]] == [104]


# ---- the legacy lock ----------------------------------------------------------------------------------


def test_a_raw_lock_holder_keeps_an_image_job_out_and_alone_it_takes_the_legacy_lock(tmp_path):
    r = ImgRig(tmp_path)
    r.m.enforce = True
    raw = os.open(tmp_path / "host-heavy-slot.lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(raw, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a CI plugin takes the raw legacy lock
    try:
        assert r.img(101)["status"] == "queued"  # seat 1 is free, but the image never starts beside it
        r.tick()
        assert r.holders() == []
    finally:
        os.close(raw)
    r.tick()
    assert r.holders() == [(101, 0)]  # alone: the legacy lock itself, exactly as before
    assert r.img(101)["lock_path"].endswith("/host-heavy-slot.lock")


def test_a_fd_client_beside_an_image_job_only_gets_the_legacy_seat(tmp_path):
    r = ImgRig(tmp_path)
    r.gate(101)
    r.img(102)  # the image job sits on seat 1
    r.m.release("heavy", 101)  # seat 0 is free again
    shim = r.acq(103, "shim", kind="gate", client_lock=True, any_seat=False)  # heavy-slot.sh: --fd
    assert shim["status"] == "granted" and shim["lock_path"].endswith("/host-heavy-slot.lock")


# ---- window and beta rules are the train's, whatever the switch ---------------------------------------


@pytest.mark.parametrize("separate", [False, True])
def test_window_and_beta_rules_do_not_depend_on_the_switch(separate):
    cfg = ImageConfig(window="00:00-06:00", timezone="UTC", separate_slot=separate)
    day = 1_700_006_400.0  # 2023-11-15 00:00 UTC
    t = ImageTrain(lambda: day)

    def job(label, channel):
        return {"project": "web-app", "label": label, "channel": channel, "key": None, "argv": ["x"],
                "cwd": "/w", "env": {}, "submitter": {}}  # fmt: skip

    a, _ = t.submit(cfg, day, job("a", "beta"))
    assert t.claim(cfg, day + 12 * 3600, False, 1) == (None, None)  # outside the window
    got, start_by = t.claim(cfg, day + 60, False, 1)
    assert got is a and start_by == day + 6 * 3600  # inside it: starts, the window end is the deadline
    t.finish(a, True)
    _, err = t.submit(cfg, day + 120, job("b", "beta"))
    assert err and err[0] == "refused" and "interval is 48 h" in err[1]
