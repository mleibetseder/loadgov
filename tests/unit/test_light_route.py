"""Gates in the light lane (ILM-59): the routing rule, the audit, the overrun retry as a real gate, the owner
clear. Fake host and fake launcher only."""

import dataclasses
import json
import os
import subprocess

import pytest
from test_light_lane import clock_stepping
from test_run import Host, make_daemon, wire

from loadgov.cli import loadctl, run
from loadgov.config import ConfigError, LightConfig, QuietConfig, parse_config
from loadgov.daemon import route_ops
from loadgov.engines.jobs import Job
from loadgov.engines.routing import RouteBook
from loadgov.protocol import VERSION

ON = LightConfig(route_gates=True)


@pytest.fixture(autouse=True)
def not_nested(monkeypatch):
    monkeypatch.delenv("LOADGOV_JOB", raising=False)  # set when the suite itself runs under `loadctl run`


PROJ, LABEL = "web-app", "suite"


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


def teach(d, n=5, label=LABEL, peak=300.0, dur=120.0, cpu=100.0, cause="ok", project=PROJ, docker=0.0):
    for _ in range(n):
        d.jobs.routes.record(
            project,
            label,
            cause,
            {"duration_s": dur, "mem_peak_mb": peak, "cpu_s": cpu, "docker_cpu_s": docker},
        )


def setup(fake_host, tmp_path, monkeypatch, light=ON, quiet=None, **proc_kw):
    host = fake_host("calm")
    d = make_daemon(host, tmp_path)
    d.config = dataclasses.replace(d.config, light=light, **({"quiet": quiet} if quiet else {}))
    ops = []
    wire(monkeypatch, d, ops)
    return host, d, ops


def ask(d, kind="gate", project=PROJ, label=LABEL):
    return d.dispatch(
        {"v": VERSION, "op": "route", "args": {"kind": kind, "project": project, "label": label}}
    )


def audit(d, op="route_light"):
    return [e for e in d.audit.tail(200) if e["op"] == op]


def gate(h, *extra, label=LABEL, kind="gate"):
    a = loadctl._parser().parse_args(
        ["run", "--kind", kind, "--project", PROJ, "--label", label, *extra, "--", "make", "check"]
    )
    return run.run_command(a, h.deps)


# ---- config ---------------------------------------------------------------------------------------------


def test_route_config_defaults_are_off_and_validated():
    c = parse_config("").light
    assert (c.route_gates, c.route_max_mb, c.route_max_s, c.route_min_samples) == (False, 700, 360, 5)
    ok = parse_config(
        "[light]\nroute_gates = true\nroute_max_mb = 512\nroute_max_s = 120\nroute_min_samples = 8\n"
    )
    assert (ok.light.route_gates, ok.light.route_max_mb, ok.light.route_min_samples) == (True, 512, 8)
    tight = parse_config("[light]\nmemory_max_mb = 512\n").light  # routing off: the route limits are unused
    assert tight.memory_max_mb == 512 and not tight.route_gates
    for bad in (
        'route_gates = "yes"',
        "route_max_mb = 63",
        "route_min_samples = 2",
        "route_max_s = 9",
        "route_max_mb = 2000",
        "route_max_s = 700",
    ):  # the last two exceed the hard limits
        with pytest.raises(ConfigError, match="light"):
            parse_config(f"[light]\n{'' if 'gates' in bad else 'route_gates = true' + chr(10)}{bad}\n")


# ---- the decision ---------------------------------------------------------------------------------------


def test_enough_small_samples_route_the_gate_and_the_decision_is_audited(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    r = ask(d)
    assert r["routed"] is True and r["stats"]["samples"] == 5 and r["stats"]["p90_mb"] == 300
    line = audit(d)[-1]
    assert (line["result"], line["project"]) == ("routed", PROJ)
    assert (
        line["request"] == {"kind": "gate", "label": LABEL, "stats": r["stats"]}
        and "5 complete endings" in line["reason"]
    )
    assert d.jobs.routes.counts["routed"] == 1


@pytest.mark.parametrize(
    "kw, why",
    [
        ({"n": 4}, "4 of 5 complete endings"),
        ({"peak": 701.0}, "route_max_mb"),
        ({"dur": 361.0, "cpu": 10.0}, "route_max_s"),
        ({"dur": 100.0, "cpu": 400.0}, "route_max_s"),  # 4 core-minutes need 400 s at the 1 core quota
    ],
)
def test_no_routing_without_samples_or_with_a_large_p90(fake_host, tmp_path, monkeypatch, kw, why):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, **kw)
    r = ask(d)
    assert r["routed"] is False and why in r["reason"]
    assert audit(d)[-1]["result"] == "kept" and d.jobs.routes.counts["kept"] == 1


def test_one_large_outlier_does_not_decide_but_a_slow_tail_does(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 19)
    teach(d, 1, peak=2000.0)  # p90 of 20 ignores the single largest one
    assert ask(d)["routed"] is True
    teach(d, 3, peak=2000.0)  # now three of the last 20
    assert ask(d)["routed"] is False


def test_incomplete_endings_are_ignored(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 3)
    for cause in (
        "oom_killed",
        "killed_by_memguard",
        "timeout",
        "cancelled",
        "light_overrun",
        "scope_empty_unknown",
    ):  # a job stopped early: its peak and runtime are lower bounds
        teach(d, 1, cause=cause, peak=10.0)
    assert d.jobs.routes.stats(PROJ, LABEL, 100)["samples"] == 3
    assert ask(d)["routed"] is False
    teach(d, 2, cause="failed")  # a gate that failed by itself is a complete ending
    assert ask(d)["routed"] is True


def test_history_comes_from_real_job_endings(fake_host, tmp_path, monkeypatch, procs):
    host, d, _ = setup(fake_host, tmp_path, monkeypatch)
    d.config = dataclasses.replace(d.config, light=ON)
    for i in range(5):
        unit = f"loadgov-gate-suite-{i}.scope"
        d.jobs.jobs[unit] = Job(
            "gate", PROJ, LABEL, unit, f"/x/{unit}", 1000 + i, 1, 1000 + i, None, d.clock()
        )
        d.jobs.meter.finish = lambda j, now: {
            "duration_s": 90.0,
            "mem_peak_mb": 250.0,
            "cpu_s": 60.0,
            "docker_cpu_s": 0.0,
        }
        d.jobs.end(unit, "job_end", {"exit_code": 0})
    assert ask(d)["routed"] is True


def test_setting_off_never_routes_and_writes_no_audit(fake_host, tmp_path, monkeypatch, procs):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch, light=LightConfig())
    teach(d, 10)
    r = ask(d)
    assert r == {"ok": True, "routed": False, "reason": "route_gates is off", "stats": {}}
    assert not audit(d)
    h = Host(host, procs().pid, code=4)
    assert gate(h) == 4
    assert "route" not in ops and "slot_acquire" in ops  # asked nobody, took the heavy slot
    assert "CPUQuota" not in " ".join(h.launched[0][0])


@pytest.mark.parametrize("kind", ["compile", "image", "impl", "review", "light"])
def test_other_kinds_are_never_routed(fake_host, tmp_path, monkeypatch, procs, kind):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 10)
    r = ask(d, kind=kind)
    assert r["routed"] is False and "never routed" in r["reason"]
    h = Host(host, procs().pid)
    if kind not in ("image", "light"):
        gate(h, kind=kind, label=LABEL)
        assert "route" not in ops  # loadctl does not even ask


def test_gates_that_the_lane_cannot_honour_are_not_routed(fake_host, tmp_path, monkeypatch, procs):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 10)
    h = Host(host, procs().pid)
    assert gate(h, "--headroom", "none") == 0
    assert gate(h, "--floor-mb", "100") == 0
    monkeypatch.setenv("LOADGOV_JOB", "loadgov-gate-outer.scope")  # nested in another governed job
    assert gate(h) == 0
    assert "route" not in ops and not audit(d)


def test_a_quiet_night_keeps_the_gate_in_the_heavy_queue(fake_host, tmp_path, monkeypatch):
    night = QuietConfig(enabled=True, window="00:00-23:59", docker=False)
    _, d, _ = setup(fake_host, tmp_path, monkeypatch, quiet=night)
    teach(d, 10)
    assert d.quiet.cap(d.quiet_cfg(), d.clock()) is not None
    r = ask(d)
    assert r["routed"] is False and "quiet night" in r["reason"]


def test_a_full_lane_keeps_the_gate_in_the_heavy_queue(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 10)
    for i in range(d.limits.effective()["max_light"]):
        unit = f"loadgov-light-x-{i}.scope"
        d.jobs.jobs[unit] = Job(
            "light", "other", "l", unit, f"/x/{unit}", 900 + i, 1, 900 + i, None, d.clock()
        )
    r = ask(d)
    assert r["routed"] is False and "light lane has no room" in r["reason"]


def test_a_recent_light_overrun_of_the_label_keeps_it_out(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 10)
    d.jobs.endings.add({"project": PROJ, "kind": "light", "label": LABEL, "unit": "u", "ended_at": d.clock() - 3600,
                        "cause": "light_overrun"})  # fmt: skip
    assert "light_overrun" in ask(d)["reason"]
    d.jobs.endings.ring[-1]["ended_at"] -= 8 * 86400  # a week old: not recent any more
    assert ask(d)["routed"] is True


# ---- running it ------------------------------------------------------------------------------------------


def test_a_routed_gate_runs_as_a_light_job_and_is_shown_as_such(
    fake_host, tmp_path, monkeypatch, procs, capsys
):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    seen = {}

    def peek(_p):
        seen["jobs"] = d.jobs.summary()
        seen["status"] = d.dispatch({"v": VERSION, "op": "status"})["status"]

    h = Host(host, procs().pid, code=3, on_wait=peek)
    h.deps.oom_kills = lambda cg: None
    assert gate(h) == 3  # the job's own code
    argv = h.launched[0][0]
    assert (
        "CPUQuota=100%" in argv and "MemorySwapMax=0" in argv and "--slice=build-work-web-app.slice" in argv
    )
    assert ops[:2] == ["status", "route"] and "slot_acquire" not in ops
    err = capsys.readouterr().err
    assert f"ROUTED_LIGHT {LABEL}" in err and "ROUTED_GATE_RETRY" not in err
    (job,) = seen["jobs"]
    assert (job["kind"], job["routed"], job["slot"]) == ("light", True, None)
    assert loadctl.format_jobs([job]).startswith("web-app light (routed gate) suite")
    assert seen["status"]["light"]["route"]["running"] == 1
    assert any(
        "gate routing on" in x and "1 running" in x
        for x in loadctl.format_light_route(seen["status"]["light"]["route"])
    )
    assert d.jobs.routes.counts == {"routed": 1, "kept": 0, "retried": 0}
    assert d.jobs.routes.stats(PROJ, LABEL, 100)["samples"] == 5  # a failed-to-measure run adds nothing


def test_an_overrun_retries_once_as_a_real_gate_then_never_routes_again(
    fake_host, tmp_path, monkeypatch, procs, capsys
):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    holder = {}
    h = Host(
        host,
        procs().pid,
        code=9,
        timeouts=5,
        on_wait=lambda p: holder.setdefault("slots", []).append(d.slots.slots["heavy"].holder is not None),
    )
    h.deps.now = clock_stepping(400)
    h.deps.oom_kills = lambda cg: None
    assert gate(h) == 9  # the REAL gate's exit code, not 76
    light, real = h.launched
    assert "CPUQuota=100%" in light[0] and "CPUQuota=100%" not in real[0]
    assert real[0][5].startswith("--unit=loadgov-gate-")
    err = capsys.readouterr().err
    assert "LIGHT_OVERRUN suite: runtime 600 s exceeded" in err
    assert f"ROUTED_GATE_RETRY {LABEL}" in err and "not routed again" in err
    assert holder["slots"][-1] is True  # the retry held the heavy slot
    assert ops.count("route") == 1 and "slot_acquire" in ops  # the retry did not even ask
    lines = audit(d)
    assert [x["result"] for x in lines] == ["routed", "blocked"]
    assert d.jobs.routes.blocked[PROJ][LABEL]["reason"].startswith("light_overrun")
    assert d.jobs.routes.counts["retried"] == 1
    assert len(audit(d, "light_overrun")) == 1  # booked like any light overrun
    # never again, even with perfect history; the status lists it
    teach(d, 10)
    r = ask(d)
    assert r["routed"] is False and "never-route" in r["reason"]
    st = d.dispatch({"v": VERSION, "op": "status"})["status"]
    assert [(b["project"], b["label"]) for b in st["light"]["route"]["blocked"]] == [(PROJ, LABEL)]
    assert any(f"never routed: {PROJ} {LABEL}" in x for x in loadctl.format_light_route(st["light"]["route"]))
    # a later gate run goes straight to the heavy queue
    h2 = Host(host, procs().pid, code=0)
    assert gate(h2) == 0 and "CPUQuota=100%" not in " ".join(h2.launched[0][0])


def test_a_memory_overrun_of_a_routed_gate_retries_too(fake_host, tmp_path, monkeypatch, procs, capsys):
    host, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    h = Host(host, procs().pid, code=0)
    ooms = iter([1, 1, 1, 1, 1, 1, 0, 0, 0, 0])  # the light scope shows an OOM kill, the gate's does not
    h.deps.oom_kills = lambda cg: next(ooms, 0)
    assert gate(h) == 0
    assert len(h.launched) == 2 and "memory limit 1024 MB hit" in capsys.readouterr().err
    assert LABEL in d.jobs.routes.blocked[PROJ]


def test_the_block_survives_a_restart(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    d.jobs.routes.block(PROJ, LABEL, d.clock(), "light_overrun: runtime 600 s exceeded")
    assert d._save_state()
    fresh = RouteBook()
    fresh.restore(json.load(open(os.path.join(d.store.path)))["light_route"])
    assert fresh.blocked[PROJ][LABEL]["reason"].startswith("light_overrun")
    assert fresh.stats(PROJ, LABEL, 100)["samples"] == 5 and fresh.counts == d.jobs.routes.counts
    fresh.restore({"samples": "x", "blocked": {"p": 3}, "counts": {"routed": -1}})  # junk is skipped


# ---- the owner clear -------------------------------------------------------------------------------------


def clear(d, **args):
    return d.dispatch({"v": VERSION, "op": "route_clear", "args": args}, os.getpid())


def test_only_the_owner_clears_a_label_and_it_routes_again(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    d.jobs.routes.block(PROJ, LABEL, d.clock(), "light_overrun: memory limit 1024 MB hit")
    d.jobs.routes.block(PROJ, "other", d.clock(), "x")
    args = {"project": PROJ, "label": LABEL, "reason": "gate was split"}
    assert clear(d, **args, owner=True)["error"] == "owner_denied"  # an agent (this test process) is refused
    monkeypatch.setattr(route_ops, "owner_denial", lambda *_a, **_k: "caller is inside a governed cgroup")
    assert clear(d, **args, owner=True)["error"] == "owner_denied"
    assert audit(d, "route_clear")[-1]["result"] == "refused"
    monkeypatch.setattr(route_ops, "owner_denial", lambda *_a, **_k: None)
    assert clear(d, **args)["error"] == "owner_denied"  # owner: true is required
    assert clear(d, project=PROJ, label=LABEL, owner=True)["error"] == "invalid_args"  # a reason is required
    assert ask(d)["routed"] is False
    r = clear(d, **args, owner=True)
    assert r == {"ok": True, "cleared": [LABEL]}
    line = audit(d, "route_clear")[-1]
    assert (line["principal"], line["result"], line["reason"]) == ("owner", "cleared", "gate was split")
    assert ask(d)["routed"] is True
    assert list(d.jobs.routes.blocked[PROJ]) == ["other"]
    assert clear(d, project=PROJ, reason="all", owner=True)["cleared"] == ["other"]  # no label: the project
    assert d.jobs.routes.blocked == {}


def test_loadctl_route_clear_sends_the_owner_request(monkeypatch, capsys):
    sent = {}
    monkeypatch.setattr(
        loadctl,
        "request",
        lambda _s, op, args=None, **_k: sent.update(op=op, args=args) or {"ok": True, "cleared": ["suite"]},
    )
    assert (
        loadctl.main(["route", "clear", "--project", PROJ, "--label", LABEL, "--owner", "--reason", "split"])
        == 0
    )
    assert sent == {
        "op": "route_clear",
        "args": {"project": PROJ, "label": LABEL, "owner": True, "reason": "split"},
    }
    assert "routing cleared for: suite" in capsys.readouterr().out


def test_job_start_routed_is_only_for_light_jobs(fake_host, tmp_path, monkeypatch, procs):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    unit = "loadgov-gate-suite-1.scope"
    args = {"kind": "gate", "project": PROJ, "label": LABEL, "unit": unit, "cgroup": f"/x/{unit}",
            "pid": procs().pid, "owner_pid": os.getpid(), "routed": True}  # fmt: skip
    r = d.dispatch({"v": VERSION, "op": "job_start", "args": args}, os.getpid())
    assert r["error"] == "invalid_args" and "routed" in r["message"]


# ---- containers, the owner block and the config list ------------------------------------------------------


def test_a_gate_that_uses_containers_stays_in_the_heavy_queue(fake_host, tmp_path, monkeypatch, procs):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 10, docker=0.0)
    teach(d, 1, docker=45.0)  # one run attributed container CPU: its containers run outside the scope limits
    r = ask(d)
    assert r["routed"] is False and r["reason"] == "uses containers"
    assert audit(d)[-1]["result"] == "kept" and audit(d)[-1]["reason"] == "uses containers"
    h = Host(host, procs().pid, code=2)
    assert gate(h) == 2
    assert "slot_acquire" in ops and "CPUQuota=100%" not in " ".join(h.launched[0][0])
    assert len(h.launched) == 1


def test_history_without_the_container_figure_is_unknown_and_does_not_count(fake_host, tmp_path, monkeypatch):
    _, d, _ = setup(fake_host, tmp_path, monkeypatch)
    old = {"samples": {PROJ: {LABEL: [[120.0, 300.0, 100.0]] * 10}}}  # saved by an earlier version
    d.jobs.routes.restore(old)
    r = ask(d)
    assert r["routed"] is False and r["stats"]["samples"] == 0 and "0 of 5" in r["reason"]
    teach(d, 5)  # five endings that carry the figure
    assert ask(d)["routed"] is True


def test_the_config_never_route_list(fake_host, tmp_path, monkeypatch):
    c = parse_config('[light]\nroute_gates = true\nroute_never = ["web-app:suite"]\n').light
    assert c.route_never == ("web-app:suite",)
    for bad in ('"x"', "[1]", '["nocolon"]', '[":l"]'):
        with pytest.raises(ConfigError, match="route_never"):
            parse_config(f"[light]\nroute_never = {bad}\n")
    _, d, _ = setup(
        fake_host, tmp_path, monkeypatch, light=dataclasses.replace(ON, route_never=(f"{PROJ}:{LABEL}",))
    )
    teach(d, 10)
    r = ask(d)
    assert r["routed"] is False and "route_never" in r["reason"]
    assert ask(d, label="other")["reason"].startswith("0 of 5")


def block(d, **args):
    return d.dispatch({"v": VERSION, "op": "route_block", "args": args}, os.getpid())


def test_only_the_owner_blocks_a_label_and_clear_lifts_it(fake_host, tmp_path, monkeypatch, procs):
    host, d, ops = setup(fake_host, tmp_path, monkeypatch)
    teach(d, 5)
    args = {"project": PROJ, "label": LABEL, "reason": "not safe to run twice"}
    assert block(d, **args, owner=True)["error"] == "owner_denied"  # an agent (this test process) is refused
    assert audit(d, "route_block")[-1]["result"] == "refused" and not d.jobs.routes.blocked
    monkeypatch.setattr(route_ops, "owner_denial", lambda *_a, **_k: None)
    assert block(d, **args)["error"] == "owner_denied"  # owner: true is required
    assert block(d, project=PROJ, label=LABEL, owner=True)["error"] == "invalid_args"  # reason
    assert block(d, project=PROJ, reason="x", owner=True)["error"] == "invalid_args"  # label
    assert block(d, **args, owner=True) == {"ok": True, "blocked": LABEL, "new": True}
    line = audit(d, "route_block")[-1]
    assert (line["principal"], line["result"], line["reason"]) == (
        "owner",
        "blocked",
        "not safe to run twice",
    )
    assert d.jobs.routes.counts["retried"] == 0  # an owner block is not an overrun retry
    r = ask(d)
    assert r["routed"] is False and "owner: not safe to run twice" in r["reason"]
    h = Host(host, procs().pid, code=0)
    assert gate(h) == 0 and "CPUQuota=100%" not in " ".join(h.launched[0][0])  # stays in the heavy queue
    assert clear(d, project=PROJ, label=LABEL, reason="fixed", owner=True)["cleared"] == [LABEL]
    assert ask(d)["routed"] is True


def test_loadctl_route_block_sends_the_owner_request(monkeypatch, capsys):
    sent = {}
    monkeypatch.setattr(
        loadctl,
        "request",
        lambda _s, op, args=None, **_k: (
            sent.update(op=op, args=args) or {"ok": True, "blocked": "suite", "new": True}
        ),
    )
    assert (
        loadctl.main(["route", "block", "--project", PROJ, "--label", LABEL, "--owner", "--reason", "r"]) == 0
    )
    assert sent == {
        "op": "route_block",
        "args": {"project": PROJ, "label": LABEL, "owner": True, "reason": "r"},
    }
    assert "never routed into the light lane" in capsys.readouterr().out
