"""Daytime limits (ILM-56): inside `[day] window` the default profile runs on the day's max_cores and
target_cpu_pct, as the owner baseline (never an agent override)."""

import calendar
import json
import os
import time

import pytest
from conftest import parity_config

from loadgov.cli import loadctl
from loadgov.config import BUILTIN_PROFILES, ConfigError, DayConfig, QuietConfig, _parse_day, parse_config
from loadgov.daemon.main import Daemon
from loadgov.engines.day import DayLimits
from loadgov.engines.limits import Limits, LimitState
from loadgov.host.procfs import HostFS
from loadgov.protocol import VERSION, validate_status

DAY_CFG = DayConfig(
    enabled=True, window="07:00-23:00", timezone="Europe/Berlin", max_cores=6.0, target_cpu_pct=85.0
)
DAY_VALUES = {"max_cores": 6.0, "target_cpu_pct": 85.0}
OWNER, AGENT = 501, 610


def ts(text: str) -> float:
    """'2026-11-27 12:00:00' UTC as epoch seconds."""
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S")))


DAY = ts("2026-11-27 12:00:00")  # 13:00 in Berlin (CET, UTC+1)
NIGHT = ts("2026-11-27 23:30:00")  # 00:30 in Berlin


# ---- the window ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utc, active, change",
    [
        ("2026-11-27 05:59:59", False, "2026-11-27T06:00:00Z"),  # 06:59:59 local: one second before
        ("2026-11-27 06:00:00", True, "2026-11-27T22:00:00Z"),  # 07:00 local: the day starts
        ("2026-11-27 21:59:59", True, "2026-11-27T22:00:00Z"),
        ("2026-11-27 22:00:00", False, "2026-11-28T06:00:00Z"),  # 23:00 local: over at once, across midnight
        # DST starts (2026-03-29 02:00 CET -> 03:00 CEST): the clock times stay
        ("2026-03-29 04:59:59", False, "2026-03-29T05:00:00Z"),
        ("2026-03-29 05:00:00", True, "2026-03-29T21:00:00Z"),
        # DST ends (2026-10-25 03:00 CEST -> 02:00 CET)
        ("2026-10-24 20:59:59", True, "2026-10-24T21:00:00Z"),
        ("2026-10-25 05:59:59", False, "2026-10-25T06:00:00Z"),
        ("2026-10-25 06:00:00", True, "2026-10-25T22:00:00Z"),
    ],
)
def test_window_entry_and_exit_at_the_boundaries_and_across_dst(utc, active, change):
    d = DayLimits(6)
    st = d.status(DAY_CFG, ts(utc), True)
    assert (st["active"], st["next_change"]) == (active, change)
    assert d.values(DAY_CFG, ts(utc)) == (DAY_VALUES if active else {})


def test_a_window_across_midnight_and_the_disabled_block():
    cfg = DayConfig(enabled=True, window="20:00-02:00", timezone="Europe/Berlin", max_cores=5.0)
    d = DayLimits(6)
    assert d.values(cfg, ts("2026-11-27 23:30:00"))["max_cores"] == 5.0  # 00:30 local
    assert d.values(cfg, ts("2026-11-28 01:00:00")) == {}  # 02:00 local
    assert d.values(DayConfig(), DAY) == {} and d.status(DayConfig(), DAY, True)["next_change"] is None
    assert DayLimits(4).values(DAY_CFG, DAY)["max_cores"] == 4.0  # never above the CPU count


def test_config_defaults_and_validation(monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 2)  # parse_config checks max_cores against the host's count
    assert parse_config("").day == DayConfig(False, "07:00-23:00", "UTC", 3.5, 65.0)
    c = parse_config('[day]\nenabled = true\nwindow = "07:00-23:00"\ntimezone = "Europe/Berlin"\n'
                     "max_cores = 1.5\ntarget_cpu_pct = 85\n").day  # fmt: skip
    assert c == DayConfig(True, "07:00-23:00", "Europe/Berlin", 1.5, 85.0)
    assert _parse_day({"max_cores": 6, "target_cpu_pct": 85}, cpu_count=6) == DayConfig(
        max_cores=6.0, target_cpu_pct=85.0
    )
    for raw, msg in [
        ({"max_cores": 0.4}, "max_cores"), ({"max_cores": 7}, "max_cores"), ({"max_cores": True}, "max_cores"),
        ({"target_cpu_pct": 95}, "target_cpu_pct"), ({"target_cpu_pct": 87}, "target_cpu_pct"),
        ({"window": "07:00-07:00"}, "window"), ({"timezone": "Mars/Base"}, "timezone"),
        ({"enabled": "yes"}, "enabled"), ({"cores": 2}, "allowed"),
    ]:  # fmt: skip
        with pytest.raises(ConfigError, match=f"day.*{msg}"):
            _parse_day(raw, cpu_count=6)


# ---- the limits engine --------------------------------------------------------------------------


def limits(profile="balanced"):
    return Limits(dict(BUILTIN_PROFILES), LimitState(profile), lambda: DAY)


def test_the_day_values_replace_the_default_profile_in_the_owner_baseline():
    lim = limits()
    assert lim.set_day(DAY_VALUES)
    base, eff = lim.baseline(), lim.effective()
    assert (
        (base["max_cores"], base["target_cpu_pct"])
        == (6.0, 85.0)
        == (eff["max_cores"], eff["target_cpu_pct"])
    )
    other = BUILTIN_PROFILES["balanced"]
    assert (eff["load_max"], eff["max_implementers"], eff["max_reviewers"], eff["max_light"], eff["ram_floor_gb"]) == (
        other.load_max, other.max_implementers, other.max_reviewers, other.max_light, other.ram_floor_gb)  # fmt: skip
    assert lim.state.overrides == [] and lim.restriction() is None  # no override, no restriction
    assert lim.set_day({}) and lim.effective()["max_cores"] == 3.5  # outside the window at once


def test_an_agent_tightens_below_the_day_values_and_a_raise_follows_the_profile_rule():
    lim = limits()
    lim.set_day(DAY_VALUES)
    assert lim.set("agent", {"max_cores": 5.0}, "be nice")["accepted"] and lim.effective()["max_cores"] == 5.0
    lim.set_flag("hold", "owner hold")  # a human restriction: a raise above the baseline is refused
    r = lim.set("agent", {"target_cpu_pct": 90}, "faster")
    assert (r["ok"], r["restrictedBy"]) == (False, "owner") and lim.effective()["target_cpu_pct"] == 85.0
    assert lim.set("agent", {"target_cpu_pct": 80}, "be nice")["accepted"]  # tightening still works
    lim.set_flag("hold", None)  # no restriction: a raise is an expiring agent loosening, as above a profile
    r = lim.set("agent", {"target_cpu_pct": 90}, "faster")
    assert r["accepted"] and r["ttl_s"] == 7200


def test_the_window_end_cancels_agent_overrides_looser_than_the_night_baseline():
    lim = limits()
    lim.set_day(DAY_VALUES)
    lim.set("agent", {"max_cores": 5.5}, "day work")
    lim.set("agent", {"target_cpu_pct": 60}, "be nice")  # a tightening below both baselines
    lim.drain_events()
    lim.set_day({})
    assert [(o.param, o.value) for o in lim.state.overrides] == [("target_cpu_pct", 60)]
    assert lim.effective()["max_cores"] == 3.5
    assert [e["result"] for e in lim.drain_events()] == ["cancelled"]
    lim.set("agent", {"max_cores": 3.0}, "be nice")
    lim.set_day(DAY_VALUES)  # entering the window keeps a tightening
    assert lim.effective()["max_cores"] == 3.0


def test_owner_overrides_and_the_ceiling_take_precedence():
    lim = limits()
    lim.set_day(DAY_VALUES)
    lim.set("owner", {"max_cores": 5.0}, "owner limit")
    assert lim.effective()["max_cores"] == 5.0 and lim.restriction()["kind"] == "override"
    lim.reset("back", ["max_cores"])
    lim.ceiling_set("balanced", "not more than normal")  # a ceiling caps with the profile's own values
    assert (lim.effective()["max_cores"], lim.effective()["target_cpu_pct"]) == (3.5, 65.0)


@pytest.mark.parametrize("profile", ["silent", "drain", "boost"])
def test_another_profile_chosen_by_the_owner_is_never_changed_by_the_day(profile):
    lim = limits()
    lim.set("owner", {}, "owner choice", profile=profile)
    lim.set_day(DAY_VALUES)
    p = BUILTIN_PROFILES[profile]
    assert (lim.effective()["max_cores"], lim.effective()["target_cpu_pct"]) == (
        p.max_cores,
        p.target_cpu_pct,
    )
    lim.set("owner", {}, "back to normal", profile="balanced")  # the default profile gets the day values
    assert lim.effective()["max_cores"] == 6.0


def test_quiet_nights_win_when_the_windows_overlap():
    lim = limits()
    lim.set_day(DAY_VALUES)
    lim.system_caps["max_cores"] = (2.0, "quiet hours")
    assert lim.effective()["max_cores"] == 2.0 and lim.baseline()["max_cores"] == 6.0
    r = lim.set("agent", {"max_cores": 4.0}, "faster")
    assert r["restrictedBy"] == "system"


# ---- the daemon ---------------------------------------------------------------------------------


class Clock:
    t = DAY

    def __call__(self):
        return self.t


def add_proc(root, pid, cgroup, cmdline):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cgroup").write_text(f"0::{cgroup}\n")
    (d / "status").write_text("Name:\tx\nPPid:\t1\n")
    (d / "cmdline").write_bytes(cmdline.replace(" ", "\0").encode() + b"\0")


@pytest.fixture
def env(tmp_path):
    proc = tmp_path / "proc"
    add_proc(proc, 1, "/init.scope", "init")
    add_proc(proc, OWNER, "/user.slice/session-1.scope", "loadctl set")
    add_proc(proc, AGENT, "/build.slice/build-work.slice/build-work-web-app.slice/x.scope", "claude")
    cg = tmp_path / "cg"
    work = cg / "build.slice" / "build-work.slice"
    work.mkdir(parents=True)
    (work / "cpu.max").write_text("max 100000\n")
    fs = HostFS(proc_root=str(proc), cgroup_root=str(cg), lock_root=str(tmp_path / "lock"), cpu_count=6)
    return {"fs": fs, "tmp": tmp_path, "work": work, "clock": Clock()}


NO_QUIET = QuietConfig()


def daemon(env, day=DAY_CFG, quiet=NO_QUIET):
    e = env
    return Daemon(
        e["fs"], state_dir=str(e["tmp"] / "state"), log_dir=str(e["tmp"] / "log"), env_file=None,
        run_dir=str(e["tmp"] / "run"), compat_link=None, clock=e["clock"],
        config=parity_config(day=day, quiet=quiet, governor_enforce=True),
        quiet_options={"runner": None, "names": lambda: [], "present": lambda: False},
    )  # fmt: skip


def call(d, op, pid=AGENT, **args):
    return d.dispatch({"v": VERSION, "op": op, "args": args}, pid)


def setd(d, pid=OWNER, **kw):
    kw.setdefault("owner", True)
    kw.setdefault("reason", "daytime limits")
    return call(d, "set", pid, **kw)


def audit(env, op=None):
    lines = [json.loads(x) for x in open(env["tmp"] / "log" / "audit.jsonl")]
    return [x for x in lines if op is None or x["op"] == op]


def eff(d):
    e = d.limits.effective()
    return e["max_cores"], e["target_cpu_pct"]


def test_six_cores_on_a_six_cpu_host_reach_the_governor_and_the_night_clamps_at_once(env):
    d = daemon(env)
    d.day_step()
    d._governor_step(None)
    assert eff(d) == (6.0, 85.0) and d.governor.max_cores == 6.0 and d.governor.cap == 6.0
    assert (env["work"] / "cpu.max").read_text() == "600000 100000\n"
    env["clock"].t = ts("2026-11-27 22:00:00")  # 23:00 local
    d.day_step()
    d._governor_step(None)
    assert eff(d) == (3.5, 65.0) and (env["work"] / "cpu.max").read_text() == "350000 100000\n"
    assert [x["result"] for x in audit(env, "day")] == ["start", "end"]
    assert "6 cores and 85 % until 23:00" in audit(env, "day")[0]["reason"]


LATE = ts("2026-11-27 21:00:00")  # 22:00 local: a 2 h agent override runs past 23:00


def test_an_agent_override_from_the_day_does_not_survive_into_the_night(env):
    env["clock"].t = LATE
    d = daemon(env)
    d.day_step()
    assert call(d, "set", max_cores=5.5, reason="day work")["accepted"]
    env["clock"].t = ts("2026-11-27 22:00:01")
    assert call(d, "set", load_max=2.0, reason="be nice")["accepted"]  # a request sees the edge at once
    assert [o.param for o in d.limits.state.overrides] == ["load_max"] and eff(d)[0] == 3.5
    assert any(x["result"] == "cancelled" and x["source"] == "day" for x in audit(env, "set"))


def test_a_restart_after_the_window_end_cancels_a_day_override(env):
    env["clock"].t = LATE
    d = daemon(env)
    d.day_step()
    assert call(d, "set", max_cores=5.5, reason="day work")["accepted"]
    env["clock"].t = ts("2026-11-27 22:30:00")  # 23:30 local, before the override's TTL
    again = daemon(env)  # down across 23:00
    assert again.limits.effective()["max_cores"] == 5.5
    again.day_step()
    assert again.limits.state.overrides == [] and eff(again) == (3.5, 65.0)


def test_a_restart_inside_the_window_starts_on_the_day_values_and_keeps_a_tightening_under_a_hold(env):
    d = daemon(env)
    d.day_step()
    d.limits.set_flag("hold", "owner hold")
    assert call(d, "set", max_cores=5.0, reason="be nice")["accepted"]  # a tightening below 6, above 3.5
    d._save_state()
    again = daemon(env)  # a deploy in the day
    assert again.limits.baseline()["max_cores"] == 6.0  # before any step: the load-time rule used 6
    assert [(o.param, o.value) for o in again.limits.state.overrides] == [("max_cores", 5.0)]
    again.day_step()
    again._governor_step(None)
    assert eff(again)[0] == 5.0 and again.limits.state.overrides[0].value == 5.0
    assert again.governor.max_cores == 5.0
    fresh = daemon(env, day=DAY_CFG)
    fresh.limits.state.overrides.clear()
    fresh._governor_step(None)  # the first governor call sees 6, not the night value
    assert fresh.governor.max_cores == 6.0


def test_a_day_value_error_at_start_does_not_stop_the_daemon(env, monkeypatch):
    from loadgov.engines import day as day_engine

    def boom(self, cfg, now):
        raise ValueError("no time zone data")

    monkeypatch.setattr(day_engine.DayLimits, "values", boom)
    d = daemon(env)  # must not raise: it starts on the profile values and logs the error
    assert d.limits.baseline()["max_cores"] == 3.5


def test_owner_set_clear_persistence_and_audit(env):
    d = daemon(env, day=DayConfig())
    d.day_step()
    assert eff(d) == (3.5, 65.0) and d.day_status()["active"] is False
    r = setd(d, day_enabled=True, day_window="07:00-23:00", day_timezone="Europe/Berlin", day_max_cores=6,
             day_cpu_pct=85, reason="owner rule")  # fmt: skip
    assert r["ok"] and r["before"]["source"] == "config" and r["after"] == {
        "enabled": True, "window": "07:00-23:00", "timezone": "Europe/Berlin", "max_cores": 6.0,
        "target_cpu_pct": 85.0, "source": "override"}  # fmt: skip
    assert eff(d) == (6.0, 85.0)  # in the same request
    saved = json.load(open(env["tmp"] / "state" / "state.json"))["day"]["override"]
    assert saved == {"enabled": True, "window": "07:00-23:00", "timezone": "Europe/Berlin", "max_cores": 6.0,
                     "target_cpu_pct": 85.0}  # fmt: skip
    line = audit(env, "day_settings")[-1]
    assert (line["principal"], line["result"], line["reason"]) == ("owner", "accepted", "owner rule")
    assert line["pid"] == OWNER and "reason" not in line["request"]
    assert loadctl.format_reply("set", r).startswith(
        "day set: on, window 07:00-23:00 Europe/Berlin, 6 cores 85 %"
    )
    again = daemon(env, day=DayConfig())  # a restart keeps the override
    again.day_step()
    assert again.day_status()["source"] == "override" and eff(again) == (6.0, 85.0)
    assert setd(again, day_cpu_pct=80)["after"]["target_cpu_pct"] == 80.0 and eff(again) == (6.0, 80.0)
    r = setd(again, day_clear=True)
    assert r["cleared"] and r["after"]["source"] == "config" and eff(again) == (3.5, 65.0)
    assert audit(env, "day_settings")[-1]["result"] == "cleared"


def test_agents_cannot_change_the_setting_and_bad_requests_change_nothing(env):
    d = daemon(env)
    for kw in ({"pid": AGENT}, {"owner": False}):
        assert setd(d, day_max_cores=6, **kw)["error"] == "owner_denied"
    assert [x["result"] for x in audit(env, "day_settings")] == ["refused", "refused"]
    assert setd(d, day_max_cores=6, max_cores=2.0)["error"] == "invalid_args"
    assert setd(d, day_max_cores=6, quiet_max_cores=2.0)["error"] == "invalid_args"
    assert setd(d, day_max_cores=6, compile_day_width=2)["error"] == "invalid_args"
    assert setd(d, day_clear=True, day_max_cores=6)["error"] == "invalid_args"
    for kw, err in [({"day_window": "7-8"}, "invalid_args"), ({"day_timezone": "Mars/Base"}, "invalid_args"),
                    ({"day_max_cores": 0.25}, "invalid_args"), ({"day_max_cores": 7}, "invalid_args"),
                    ({"day_cpu_pct": 95}, "invalid_args"), ({"day_cpu_pct": 87}, "invalid_args"),
                    ({"day_max_cores": "6"}, "bad_request"), ({"day_enabled": "true"}, "bad_request"),
                    ({"day_max_cores": 6, "reason": " "}, "invalid_args")]:  # fmt: skip
        assert setd(d, **kw)["error"] == err, kw
    assert d.day.override == {}


def test_rest_set_takes_the_day_fields(env):
    d = daemon(env)
    r = d.rest_call("set", {"day_max_cores": 5, "reason": "from the phone"}, "192.0.2.9")
    assert r["ok"] and r["after"]["max_cores"] == 5.0
    from loadgov.daemon.rest import POST_KEYS

    keys = {"day_enabled", "day_window", "day_timezone", "day_max_cores", "day_cpu_pct", "day_clear"}
    assert keys <= POST_KEYS["/v1/set"]


def test_status_object_and_the_status_line(fake_host, env):
    host = fake_host("calm")
    env["fs"] = host.fs
    d = daemon(env)
    os.makedirs(d.run_dir)
    d.sampler.prime(host.prev_stat)
    s = d.tick()
    assert validate_status(s) == []
    assert {k: s["day"][k] for k in ("enabled", "active", "applies", "window", "timezone", "max_cores",
                                     "target_cpu_pct", "source", "next_change")} == {
        "enabled": True, "active": True, "applies": True, "window": "07:00-23:00", "timezone": "Europe/Berlin",
        "max_cores": 6.0, "target_cpu_pct": 85.0, "source": "config",
        "next_change": "2026-11-27T22:00:00Z"}  # fmt: skip
    assert (s["limits"]["effective"]["max_cores"], s["limits"]["effective"]["target_cpu_pct"]) == (6.0, 85.0)
    lines = loadctl.format_status(s).splitlines()
    assert "  day 07:00-23:00 Europe/Berlin, 6 cores 85 %, active (until 23:00)" in lines
    assert loadctl.format_day_line({**s["day"], "applies": False}) == (
        "day 07:00-23:00 Europe/Berlin, 6 cores 85 %, active (until 23:00), not applied (not the default profile)"
    )
    assert loadctl.format_day_line({**s["day"], "active": False, "next_change_local": "07:00",
                                    "source": "override"}) == (
        "day 07:00-23:00 Europe/Berlin, 6 cores 85 %, inactive (from 07:00) (override)")  # fmt: skip
    assert loadctl.format_day_line({**s["day"], "enabled": False}) is None


def test_loadctl_set_sends_the_day_fields(monkeypatch):
    sent = {}
    s = {
        **DAY_VALUES,
        "enabled": True,
        "window": "07:00-23:00",
        "timezone": "Europe/Berlin",
        "source": "override",
    }

    def req(_sock, op, args=None, **_k):
        sent.update(op=op, args=args)
        return {"ok": True, "cleared": False, "before": s, "after": s}

    monkeypatch.setattr(loadctl, "request", req)
    rc = loadctl.main(["set", "--day-enabled", "true", "--day-window", "07:00-23:00", "--day-timezone",
                       "Europe/Berlin", "--day-max-cores", "6", "--day-cpu-pct", "85", "--owner", "--reason",
                       "owner rule"])  # fmt: skip
    assert rc == 0 and sent["op"] == "set"
    a = sent["args"]
    assert (a["day_enabled"], a["day_window"], a["day_timezone"], a["day_max_cores"], a["day_cpu_pct"]) == (
        True, "07:00-23:00", "Europe/Berlin", 6.0, 85.0)  # fmt: skip
    loadctl.main(["set", "--day-clear", "--owner", "--reason", "back"])
    assert sent["args"]["day_clear"] is True and "day_window" not in sent["args"]
