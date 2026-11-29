"""Quiet nights (ILM-52): a window in which all build work, BuildKit builders included, shares max_cores."""

import calendar
import json
import os
import threading
import time

import pytest
from conftest import parity_config

from loadgov.cli import loadctl
from loadgov.config import ConfigError, QuietConfig, _parse_quiet, parse_config
from loadgov.daemon import quiet_ops
from loadgov.daemon.main import Daemon
from loadgov.engines.quiet import QuietNights
from loadgov.host.docker import run_docker
from loadgov.host.procfs import HostFS
from loadgov.protocol import VERSION, validate_status

QUIET_CFG = QuietConfig(enabled=True, window="23:00-07:00", timezone="Europe/Berlin", max_cores=2.0)
OWNER, AGENT = 501, 610
B1 = "buildx_buildkit_builder-a0"
B2 = "buildx_buildkit_builder-b0"
ID1, ID2 = "a" * 64, "b" * 64


def ts(text: str) -> float:
    """'2026-11-27 22:00' UTC as epoch seconds."""
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S")))


NIGHT = ts("2026-11-27 23:30:00")  # 00:30 in Berlin (CET, UTC+1)
DAY = ts("2026-11-27 12:00:00")


# ---- the window ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "utc, active, change",
    [
        ("2026-11-27 21:59:59", False, "2026-11-27T22:00:00Z"),  # 22:59:59 local: one second before
        ("2026-11-27 22:00:00", True, "2026-11-28T06:00:00Z"),  # 23:00 local: the night starts
        ("2026-11-28 05:59:59", True, "2026-11-28T06:00:00Z"),  # across midnight, still active
        ("2026-11-28 06:00:00", False, "2026-11-28T22:00:00Z"),  # 07:00 local: over at once
        # DST starts (2026-03-29 02:00 CET -> 03:00 CEST): a 7 h night, the clock times stay
        ("2026-03-28 22:00:00", True, "2026-03-29T05:00:00Z"),
        ("2026-03-29 04:59:59", True, "2026-03-29T05:00:00Z"),
        ("2026-03-29 05:00:00", False, "2026-03-29T21:00:00Z"),
        # DST ends (2026-10-25 03:00 CEST -> 02:00 CET): a 9 h night
        ("2026-10-24 20:59:59", False, "2026-10-24T21:00:00Z"),
        ("2026-10-24 21:00:00", True, "2026-10-25T06:00:00Z"),
        ("2026-10-25 05:59:59", True, "2026-10-25T06:00:00Z"),
    ],
)
def test_window_entry_and_exit_at_the_boundaries_across_midnight_and_dst(utc, active, change):
    q = QuietNights(6)
    st = q.status(QUIET_CFG, ts(utc))
    assert (st["active"], st["next_change"]) == (active, change)
    assert q.cap(QUIET_CFG, ts(utc)) == (2.0 if active else None)


def test_disabled_is_never_active_and_the_cap_never_exceeds_the_cpu_count():
    q = QuietNights(2)
    assert q.status(QuietConfig(), NIGHT)["active"] is False and q.cap(QuietConfig(), NIGHT) is None
    assert q.status(QuietConfig(), NIGHT)["next_change"] is None
    assert q.cap(QuietConfig(enabled=True, timezone="Europe/Berlin", max_cores=6.0), NIGHT) == 2.0


def test_config_defaults_and_validation():
    assert parse_config("").quiet == QuietConfig(False, "23:00-07:00", "UTC", 2.0, True)
    c = parse_config('[quiet]\nenabled = true\nwindow = "22:30-06:00"\ntimezone = "Europe/Berlin"\n'
                     "max_cores = 1.5\ndocker = false\n").quiet  # fmt: skip
    assert c == QuietConfig(True, "22:30-06:00", "Europe/Berlin", 1.5, False)
    assert _parse_quiet({"max_cores": 6}, cpu_count=6).max_cores == 6.0
    for raw, msg in [
        ({"max_cores": 0.4}, "max_cores"), ({"max_cores": 7}, "max_cores"), ({"max_cores": True}, "max_cores"),
        ({"window": "23:00-23:00"}, "window"), ({"window": "11pm"}, "window"),
        ({"timezone": "Mars/Base"}, "timezone"), ({"enabled": "yes"}, "enabled"), ({"cores": 2}, "allowed"),
    ]:  # fmt: skip
        with pytest.raises(ConfigError, match=msg):
            _parse_quiet(raw, cpu_count=6)


# ---- the daemon ---------------------------------------------------------------------------------


class Clock:
    t = NIGHT

    def __call__(self):
        return self.t


class FakeDocker:
    """Records argv; `docker inspect` answers from `info`, `docker ps -a` lists `exists`."""

    def __init__(self, info=None, rc=0):
        self.calls, self.rc = [], rc
        self.info = info if info is not None else {B1: (ID1, 0), B2: (ID2, 0)}
        self.exists = set(self.info)

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[1] == "inspect":
            name = argv[-1]
            return (0, f"{self.info[name][0]} {self.info[name][1]}\n") if name in self.info else (1, "")
        if argv[1] == "ps":
            cid = argv[4].removeprefix("id=")
            return 0, cid + "\n" if any(self.info[n][0] == cid for n in self.exists if n in self.info) else ""
        return self.rc, ""

    def updates(self):
        return [a for a in self.calls if a[1] == "update"]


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
    fs = HostFS(proc_root=str(proc), cgroup_root=str(cg), lock_root=str(tmp_path / "lock"), cpu_count=6)
    return {"fs": fs, "tmp": tmp_path, "cg": cg, "clock": Clock(), "docker": FakeDocker(), "names": [B1]}


def daemon(env, quiet=QUIET_CFG, enforce=True, present=True, spawn=lambda fn: fn()):
    e = env
    return Daemon(
        e["fs"], state_dir=str(e["tmp"] / "state"), log_dir=str(e["tmp"] / "log"), env_file=None,
        run_dir=str(e["tmp"] / "run"), compat_link=None, config=parity_config(quiet=quiet, governor_enforce=enforce), clock=e["clock"],
        quiet_options={"runner": e["docker"], "names": lambda: list(e["names"]), "present": lambda: present, "spawn": spawn},
    )  # fmt: skip


def call(d, op, pid=AGENT, **args):
    return d.dispatch({"v": VERSION, "op": op, "args": args}, pid)


def setq(d, pid=OWNER, **kw):
    kw.setdefault("owner", True)
    kw.setdefault("reason", "quiet nights")
    return call(d, "set", pid, **kw)


def audit(env, op=None):
    lines = [json.loads(x) for x in open(env["tmp"] / "log" / "audit.jsonl")]
    return [x for x in lines if op is None or x["op"] == op]


def max_cores(d):
    return d.limits.effective()["max_cores"]


def test_an_agent_raise_is_refused_by_the_system_and_a_tightening_still_works(env):
    d = daemon(env)
    d.quiet_step()
    assert max_cores(d) == 2.0
    r = call(d, "set", max_cores=4.0, reason="need speed")
    assert r["ok"] is False and r["refused"] and r["restrictedBy"] == "system"
    assert "quiet hours 23:00-07:00 Europe/Berlin" in r["reason"] and "until 07:00" in r["reason"]
    assert loadctl.format_reply("set", r).startswith("refused: system restriction (quiet hours")
    assert call(d, "set", profile="boost", reason="need speed")["restrictedBy"] == "system"
    assert call(d, "set", max_cores=1.5, reason="be nice")["accepted"] and max_cores(d) == 1.5
    env["clock"].t = ts("2026-11-28 06:00:00")  # 07:00 local: back to normal at once
    d.quiet_step()
    assert max_cores(d) == 1.5  # the agent's own tightening runs on until its TTL
    assert call(d, "set", max_cores=4.0, reason="day")["accepted"] and max_cores(d) == 4.0


def test_a_looser_override_from_before_the_night_is_held_down_not_cancelled(env):
    env["clock"].t = DAY
    d = daemon(env)
    d.quiet_step()
    assert call(d, "set", max_cores=4.0, reason="day work")["accepted"]
    assert setq(d, max_cores=4.5)["accepted"]  # an owner override exists too
    env["clock"].t = NIGHT
    d.quiet_step()
    assert max_cores(d) == 2.0 and [o.value for o in d.limits.state.overrides] == [4.0, 4.5]
    env["clock"].t = ts("2026-11-28 06:00:00")
    d.quiet_step()
    assert max_cores(d) == 4.0  # the agent override applies again


def test_the_owner_changes_the_quiet_setting_not_the_limit(env):
    d = daemon(env)
    d.quiet_step()
    assert setq(d, max_cores=6.0)["accepted"] and max_cores(d) == 2.0  # the owner's limit is capped too
    r = setq(d, quiet_max_cores=3.0)
    assert r["ok"] and r["after"]["max_cores"] == 3.0 and r["after"]["source"] == "override"
    assert max_cores(d) == 3.0
    assert setq(d, quiet_enabled=False)["after"]["enabled"] is False and max_cores(d) == 6.0
    assert loadctl.format_reply("set", r).startswith(
        "quiet set: on, window 23:00-07:00 Europe/Berlin, 3 cores"
    )


def test_owner_set_clear_persistence_and_audit(env):
    d = daemon(env, quiet=QuietConfig())
    d.quiet_step()
    normal = max_cores(d)
    assert d.quiet_status()["active"] is False and normal > 2.0
    r = setq(d, quiet_enabled=True, quiet_window="23:30-06:30", quiet_timezone="Europe/Berlin",
             quiet_max_cores=2, reason="owner rule")  # fmt: skip
    assert r["ok"] and r["before"]["source"] == "config" and r["after"] == {
        "enabled": True, "window": "23:30-06:30", "timezone": "Europe/Berlin", "max_cores": 2.0,
        "source": "override"}  # fmt: skip
    assert max_cores(d) == 2.0  # 00:30 local: the night is active at once
    saved = json.load(open(env["tmp"] / "state" / "state.json"))["quiet"]["override"]
    assert saved == {"enabled": True, "window": "23:30-06:30", "timezone": "Europe/Berlin", "max_cores": 2.0}
    line = audit(env, "quiet_settings")[-1]
    assert (line["principal"], line["result"], line["reason"]) == ("owner", "accepted", "owner rule")
    assert line["before"]["enabled"] is False and line["after"]["window"] == "23:30-06:30"
    assert line["pid"] == OWNER and "reason" not in line["request"]
    again = daemon(env, quiet=QuietConfig())  # a restart keeps the override
    again.quiet_step()
    assert again.quiet_status()["source"] == "override" and max_cores(again) == 2.0
    r = setq(again, quiet_clear=True)
    assert r["cleared"] and r["after"]["source"] == "config" and max_cores(again) == normal
    assert audit(env, "quiet_settings")[-1]["result"] == "cleared"


def test_agents_cannot_change_the_setting_and_bad_requests_change_nothing(env):
    d = daemon(env)
    for kw in ({"pid": AGENT}, {"owner": False}):
        assert setq(d, quiet_enabled=False, **kw)["error"] == "owner_denied"
    assert [x["result"] for x in audit(env, "quiet_settings")] == ["refused", "refused"]
    assert setq(d, quiet_window="22:00-04:00", max_cores=2.0)["error"] == "invalid_args"
    assert setq(d, quiet_window="22:00-04:00", image_window="22:00-04:00")["error"] == "invalid_args"
    assert setq(d, quiet_clear=True, quiet_max_cores=2)["error"] == "invalid_args"
    for kw, err in [({"quiet_window": "7-8"}, "invalid_args"), ({"quiet_timezone": "Mars/Base"}, "invalid_args"),
                    ({"quiet_max_cores": 0.25}, "invalid_args"), ({"quiet_max_cores": 7}, "invalid_args"),
                    ({"quiet_max_cores": "2"}, "bad_request"), ({"quiet_enabled": "true"}, "bad_request"),
                    ({"quiet_window": "22:00-04:00", "reason": " "}, "invalid_args")]:  # fmt: skip
        assert setq(d, **kw)["error"] == err, kw
    assert d.quiet.override == {}


def test_rest_set_takes_the_quiet_fields(env):
    d = daemon(env)
    r = d.rest_call("set", {"quiet_max_cores": 1.5, "reason": "from the phone"}, "192.0.2.9")
    assert r["ok"] and r["after"]["max_cores"] == 1.5
    from loadgov.daemon.rest import POST_KEYS

    assert {"quiet_enabled", "quiet_window", "quiet_timezone", "quiet_max_cores", "quiet_clear"} <= POST_KEYS[
        "/v1/set"
    ]


# ---- docker ---------------------------------------------------------------------------------------


def usage(env, cid, usec):
    p = env["cg"] / "system.slice" / f"docker-{cid}.scope"
    p.mkdir(parents=True, exist_ok=True)
    (p / "cpu.stat").write_text(f"usage_usec {usec}\nuser_usec 0\n")


def test_builder_caps_are_applied_split_and_undone_at_the_end(env):
    d = daemon(env)
    d.quiet_step()
    dk = env["docker"]
    assert ["docker", "inspect", "-f", "{{.Id}} {{.HostConfig.NanoCpus}}", B1] in dk.calls
    assert dk.updates() == [["docker", "update", "--cpus", "1", ID1]]  # half of 2 cores
    marker = json.load(open(env["tmp"] / "state" / "quiet-docker.json"))
    assert marker == {"capped": {B1: {"id": ID1, "prev": 0.0, "cpus": 1.0}}}
    d.quiet_step()
    assert len(dk.updates()) == 1  # nothing again while it holds
    env["names"].append(B2)
    d.quiet_step()
    assert dk.updates()[1:] == [
        ["docker", "update", "--cpus", "0.5", ID1],
        ["docker", "update", "--cpus", "0.5", ID2],
    ]
    assert d.quiet_status()["docker"]["builders"] == [
        {"name": B1, "cpus": 0.5, "applied": True}, {"name": B2, "cpus": 0.5, "applied": True}]  # fmt: skip
    env["clock"].t = ts("2026-11-28 06:00:00")
    d.quiet_step()  # no limit before: the CPU count, which never throttles (docker cannot unset --cpus)
    assert dk.updates()[3:] == [
        ["docker", "update", "--cpus", "6", ID1],
        ["docker", "update", "--cpus", "6", ID2],
    ]
    assert not os.path.exists(env["tmp"] / "state" / "quiet-docker.json")
    assert [x["result"] for x in audit(env, "quiet_docker")] == ["applied"] * 3 + ["rollback"] * 2
    assert [x["result"] for x in audit(env, "quiet")] == ["start", "end"]


def test_an_earlier_builder_limit_is_restored_and_a_tighter_one_kept(env):
    env["docker"].info = {B1: (ID1, 3 * 10**9), B2: (ID2, 2 * 10**8)}  # 3 cores, 0.2 cores
    env["names"].append(B2)
    d = daemon(env)
    d.quiet_step()
    assert env["docker"].updates() == [["docker", "update", "--cpus", "0.5", ID1]]  # B2 is already tighter
    env["clock"].t = DAY
    d.quiet_step()
    assert env["docker"].updates()[-1] == ["docker", "update", "--cpus", "3", ID1]


def test_a_busy_builder_takes_its_share_from_build_work(env):
    d = daemon(env)
    usage(env, ID1, 0)
    d.quiet_step()
    assert max_cores(d) == 2.0 and d.quiet_status()["build_work_cores"] == 2.0
    env["clock"].t += 5
    usage(env, ID1, 4_000_000)  # 0.8 cores over 5 s
    d.quiet_step()
    assert max_cores(d) == 1.0 and d.quiet_status()["docker"]["busy"] is True
    assert "1 of them go to a busy BuildKit builder" in call(d, "set", max_cores=1.5, reason="x")["reason"]
    env["clock"].t += quiet_ops.BUSY_HOLD_S + 1  # idle since: build work gets the whole night cap back
    d.quiet_step()
    assert max_cores(d) == 2.0


def test_never_with_enforce_off_but_the_undo_always_runs(env):
    d = daemon(env, enforce=False)
    d.quiet_step()
    assert env["docker"].updates() == [] and max_cores(d) == 2.0  # the build-work cap is the governor's own
    assert d.quiet_status()["docker"]["builders"] == [{"name": B1, "cpus": 1.0, "applied": False}]
    (env["tmp"] / "state").mkdir(exist_ok=True)
    (env["tmp"] / "state" / "quiet-docker.json").write_text(
        json.dumps({"capped": {B1: {"id": ID1, "prev": 0.0, "cpus": 1.0}}})
    )  # an earlier enforce run
    again = daemon(env, enforce=False)
    again.quiet_step()
    assert env["docker"].updates() == [["docker", "update", "--cpus", "6", ID1]]
    env["docker"].calls.clear()
    again.quiet_step()
    assert env["docker"].updates() == []


def test_a_marker_entry_with_a_malformed_id_is_ignored(env):
    (env["tmp"] / "state").mkdir(exist_ok=True)
    (env["tmp"] / "state" / "quiet-docker.json").write_text(
        json.dumps({"capped": {B1: {"id": "--privileged", "prev": 0.0, "cpus": 1.0}}})
    )  # a corrupt marker: the id must never reach the docker argv
    d = daemon(env, enforce=False)
    assert d.quiet_docker._load() == {}  # rejected on load, not only later by the inspect
    d.quiet_step()
    assert all("--privileged" not in c for c in env["docker"].calls)


def test_queued_worker_lines_are_written_at_daemon_stop(env):
    d = daemon(env)
    with d.quiet_docker._lock:  # _say runs with the lock held, as in the worker
        d.quiet_docker._say("applied", B1, "test line")
    d.quiet_docker.drain()  # what `run()` calls after the loop ends
    assert [x["reason"] for x in audit(env, "quiet_docker")][-1] == "test line"


def test_docker_off_absent_or_failing_degrades_to_a_warning(env):
    no_docker = QuietConfig(**{**QUIET_CFG.__dict__, "docker": False})
    d = daemon(env, quiet=no_docker)
    d.quiet_step()
    assert env["docker"].calls == [] and max_cores(d) == 2.0 and d.quiet_status()["docker"]["uncapped"] == []
    d = daemon(env, present=False)
    d.quiet_step()
    st = d.quiet_status()["docker"]
    assert env["docker"].calls == [] and st["warning"] == "docker not found: docker builds are not capped"
    env["docker"].rc = 1  # docker update fails: kept in the marker, the undo restores the earlier value
    d = daemon(env)
    d.quiet_step()
    assert "exit 1" in d.quiet_status()["docker"]["note"]
    assert B1 in json.load(open(env["tmp"] / "state" / "quiet-docker.json"))["capped"]


def test_the_real_docker_runner_is_refused_on_an_injected_cgroup_root(env):
    assert quiet_ops.trusted_docker(env["fs"], run_docker) is None
    fake = env["docker"]
    assert quiet_ops.trusted_docker(env["fs"], fake) is fake
    dk = quiet_ops.QuietDocker(env["fs"], env["clock"], str(env["tmp"] / "s"), lambda _: None, lambda: [B1],
                               present=lambda: True, spawn=lambda fn: fn())  # fmt: skip
    assert dk.step(1.0, True) is False and "no docker runner" in dk.warning


# ---- status -------------------------------------------------------------------------------------


def test_status_object_and_the_status_line(fake_host, env):
    host = fake_host("calm")
    env["fs"] = host.fs
    d = daemon(env, present=False)
    os.makedirs(d.run_dir)
    d.sampler.prime(host.prev_stat)
    s = d.tick()
    assert validate_status(s) == []
    q = s["quiet"]
    assert {k: q[k] for k in ("enabled", "active", "window", "timezone", "max_cores", "source", "next_change")} == {
        "enabled": True, "active": True, "window": "23:00-07:00", "timezone": "Europe/Berlin",
        "max_cores": 2.0, "source": "config", "next_change": "2026-11-28T06:00:00Z"}  # fmt: skip
    assert s["limits"]["effective"]["max_cores"] == 2.0
    text = loadctl.format_status(s)
    assert "  quiet 23:00-07:00 Europe/Berlin, 2 cores, active (until 07:00)" in text.splitlines()
    assert "  warn  quiet: docker not found: docker builds are not capped" in text.splitlines()
    assert loadctl.format_quiet_line({**q, "active": False, "next_change_local": "23:00", "source": "override"}) == (
        "quiet 23:00-07:00 Europe/Berlin, 2 cores, inactive (from 23:00) (override)")  # fmt: skip
    assert loadctl.format_quiet_line({**q, "enabled": False}) is None


def test_loadctl_set_sends_the_quiet_fields(monkeypatch):
    sent = {}

    def req(_sock, op, args=None, **_k):
        sent.update(op=op, args=args)
        return {"ok": True, "cleared": False, "before": QUIET_S, "after": QUIET_S}

    monkeypatch.setattr(loadctl, "request", req)
    rc = loadctl.main(["set", "--quiet-enabled", "true", "--quiet-window", "23:00-07:00", "--quiet-timezone",
                       "Europe/Berlin", "--quiet-max-cores", "2", "--owner", "--reason", "owner rule"])  # fmt: skip
    assert rc == 0 and sent["op"] == "set"
    a = sent["args"]
    assert (a["quiet_enabled"], a["quiet_window"], a["quiet_timezone"], a["quiet_max_cores"], a["owner"]) == (
        True, "23:00-07:00", "Europe/Berlin", 2.0, True)  # fmt: skip
    loadctl.main(["set", "--quiet-clear", "--owner", "--reason", "back"])
    assert sent["args"]["quiet_clear"] is True and "quiet_window" not in sent["args"]


QUIET_S = {"enabled": True, "window": "23:00-07:00", "timezone": "Europe/Berlin", "max_cores": 2.0,
           "source": "override"}  # fmt: skip


# ---- docker gaps (ILM-53) -----------------------------------------------------------------------


def test_a_failed_update_is_not_applied_is_retried_after_a_backoff_and_then_succeeds(env):
    dk = env["docker"]
    dk.rc = 1
    d = daemon(env)
    d.quiet_step()
    st = d.quiet_status()["docker"]
    assert st["builders"] == [{"name": B1, "cpus": 1.0, "applied": False}]
    assert B1 in st["warning"] and "retrying" in st["warning"]
    d.quiet_step()
    env["clock"].t += quiet_ops.BACKOFF_S - 1
    d.quiet_step()
    assert len(dk.updates()) == 1  # not on every tick
    dk.rc = 0
    env["clock"].t += 2
    d.quiet_step()
    assert len(dk.updates()) == 2
    st = d.quiet_status()["docker"]
    assert st["builders"] == [{"name": B1, "cpus": 1.0, "applied": True}] and st["warning"] is None
    assert [x["result"] for x in audit(env, "quiet_docker")] == ["failed", "applied"]  # one line per episode


def test_a_failing_update_audits_once_per_episode(env):
    env["docker"].rc = 1
    d = daemon(env)
    for _ in range(3):
        d.quiet_step()
        env["clock"].t += quiet_ops.BACKOFF_S + 1
    assert len(env["docker"].updates()) == 3
    assert [x["result"] for x in audit(env, "quiet_docker")] == ["failed"]


def test_a_recreated_builder_is_capped_as_a_new_one_and_the_old_id_is_dropped_without_undo(env):
    d = daemon(env)
    d.quiet_step()
    env["docker"].info[B1] = (ID2, 0)  # deleted and created again under the same name
    d.quiet_step()
    ups = env["docker"].updates()  # no undo to 6 in between
    assert ups == [["docker", "update", "--cpus", "1", i] for i in (ID1, ID2)]
    assert json.load(open(env["tmp"] / "state" / "quiet-docker.json")) == {
        "capped": {B1: {"id": ID2, "prev": 0.0, "cpus": 1.0}}}  # fmt: skip
    assert [x["result"] for x in audit(env, "quiet_docker")] == ["applied", "dropped", "applied"]
    env["clock"].t = DAY
    d.quiet_step()
    assert env["docker"].updates()[-1] == ["docker", "update", "--cpus", "6", ID2]


def test_a_marker_of_a_recreated_builder_is_dropped_after_a_restart(env):
    (env["tmp"] / "state").mkdir()
    (env["tmp"] / "state" / "quiet-docker.json").write_text(
        json.dumps({"capped": {B1: {"id": ID1, "prev": 2.0, "cpus": 1.0}}})
    )
    env["docker"].info = {B1: (ID2, 0)}
    d = daemon(env)
    env["clock"].t = DAY  # the night is over: the undo must not touch the new container
    d.quiet_step()
    assert env["docker"].updates() == []
    assert [x["result"] for x in audit(env, "quiet_docker")] == ["dropped"]
    assert not os.path.exists(env["tmp"] / "state" / "quiet-docker.json")


def test_a_hung_docker_does_not_block_the_tick_and_is_not_started_twice(env):
    release, calls = threading.Event(), []
    fake = env["docker"]

    def slow(argv):
        calls.append(argv)
        release.wait(10)
        return fake(argv)

    env["docker"] = slow
    started = []

    def spawn(fn):
        t = threading.Thread(target=fn, daemon=True)
        started.append(t)
        t.start()

    d = daemon(env, spawn=spawn)
    t0 = time.monotonic()
    for _ in range(3):
        d.quiet_step()
        d.quiet_status()
    assert time.monotonic() - t0 < 1.0  # three ticks and status reads while docker hangs
    assert len(started) == 1 and len(calls) <= 1  # one worker, one hung command
    release.set()
    started[0].join(5)
    assert not started[0].is_alive()
    assert d.quiet_status()["docker"]["builders"] == [{"name": B1, "cpus": 1.0, "applied": True}]


def test_split_and_share_arithmetic_at_the_edges():
    assert quiet_ops.split(2.0) == (1.0, 1.0)
    assert quiet_ops.split(1.0) == (0.5, 0.5)
    assert quiet_ops.split(0.7) == (0.5, 0.2)
    assert quiet_ops.split(0.5) == (0.5, 0.0)  # build work keeps its floor, the builders get the rest: 0
    for cap in (0.5, 0.6, 1.0, 1.5, 2.0, 6.0):
        assert sum(quiet_ops.split(cap)) == pytest.approx(cap)
    assert quiet_ops.share(1.0, 1) == 1.0 and quiet_ops.share(1.0, 2) == 0.5
    assert quiet_ops.share(0.5, 2) == 0.25 and quiet_ops.share(0.0, 2) == 0.01
    assert quiet_ops.share(0.2, 3) == 0.06  # rounded down to docker's 0.01 step


def test_a_half_core_night_keeps_the_build_floor_and_leaves_the_builders_the_minimum(env):
    half = QuietConfig(**{**QUIET_CFG.__dict__, "max_cores": 0.5})
    env["docker"].info = {B1: (ID1, 0), B2: (ID2, 0)}
    env["names"].append(B2)
    d = daemon(env, quiet=half)
    usage(env, ID1, 0)
    d.quiet_step()
    assert env["docker"].updates() == [["docker", "update", "--cpus", "0.01", i] for i in (ID1, ID2)]
    env["clock"].t += 5
    usage(env, ID1, 4_000_000)
    d.quiet_step()
    assert d.quiet_status()["docker"]["busy"] is True and max_cores(d) == 0.5  # never below the floor


def test_a_one_core_night_with_two_builders_splits_the_half_core(env):
    one = QuietConfig(**{**QUIET_CFG.__dict__, "max_cores": 1.0})
    env["docker"].info = {B1: (ID1, 0), B2: (ID2, 0)}
    env["names"].append(B2)
    d = daemon(env, quiet=one)
    usage(env, ID1, 0)
    d.quiet_step()
    assert env["docker"].updates() == [["docker", "update", "--cpus", "0.25", i] for i in (ID1, ID2)]
    env["clock"].t += 5
    usage(env, ID1, 4_000_000)
    d.quiet_step()
    assert max_cores(d) == 0.5


def test_the_worker_never_writes_the_audit_log_the_loop_does_without_a_rest_client(env):
    queued = []
    d = daemon(env, spawn=queued.append)  # the worker runs only when the test says so
    d.quiet_step()
    d.audit.client = "web-client"  # a rest_call is active on the loop
    worker = threading.Thread(target=queued.pop())
    worker.start()
    worker.join(5)
    assert not worker.is_alive()
    assert os.path.exists(env["tmp"] / "log" / "audit.jsonl") is False or audit(env, "quiet_docker") == []
    d.audit.client = None  # the request is over; the next tick drains the queue on the loop
    d.quiet_step()
    lines = audit(env, "quiet_docker")
    assert [x["result"] for x in lines] == ["applied"]
    assert lines[0].get("client") is None


def test_a_night_that_ends_while_the_worker_runs_issues_no_new_cap(env):
    d = daemon(env)
    inner = env["docker"]

    def runner(argv):
        if argv[1] == "inspect":
            d.quiet_docker.step(None, True)  # the night ends meanwhile (only records it: a worker runs)
        return inner(argv)

    d.quiet_docker.runner = runner
    d.quiet_step()
    assert inner.updates() == []
    assert not os.path.exists(env["tmp"] / "state" / "quiet-docker.json")


def test_the_busy_reason_names_the_floor_when_the_builders_get_nothing(env):
    half = QuietConfig(**{**QUIET_CFG.__dict__, "max_cores": 0.5})
    d = daemon(env, quiet=half)
    usage(env, ID1, 0)
    d.quiet_step()
    env["clock"].t += 5
    usage(env, ID1, 4_000_000)
    d.quiet_step()
    why = call(d, "set", max_cores=1.0, reason="x")["reason"]
    assert "0 of them" not in why and "build work keeps its minimum of 0.5" in why
