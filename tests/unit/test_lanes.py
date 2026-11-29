"""Review and light lane scenarios that are identical per kind (admission, limits, drain, floor)."""

import pytest
from test_headroom import GB, hr, make_daemon
from test_light_lane import BUSY, add_jobs

from loadgov.cli import loadctl
from loadgov.protocol import VERSION

# kind, limit key, silent cap, value for `set`, status-line text, drain reason
LANES = [
    pytest.param(
        "review", "max_reviewers", 1, 2, "reviewers 2", "review lane: 0 of 0 reviewers running", id="review"
    ),
    pytest.param("light", "max_light", 2, 3, "light 3", "light lane: 0 of 0 running", id="light"),
]
ARGS = ("kind", "key", "silent_cap", "val", "line", "drain")


@pytest.mark.parametrize(ARGS, LANES)
def test_agent_raise_refused_under_a_human_restriction_lower_is_free(
    fake_host, tmp_path, kind, key, silent_cap, val, line, drain
):
    d = make_daemon(fake_host("calm"), tmp_path)
    assert d.limits.set("agent", {key: 2}, "less")["accepted"]
    d.limits.reset("r", all_=True)
    d.limits.ceiling_set("silent", "owner at home")
    r = d.limits.set("agent", {key: 3}, "more")
    assert r["refused"] is True and r["restrictedBy"] == "owner"
    assert d.limits.effective()[key] == silent_cap


@pytest.mark.parametrize(ARGS, LANES)
def test_set_op_carries_the_cap_and_the_status_line(
    fake_host, tmp_path, kind, key, silent_cap, val, line, drain
):
    d = make_daemon(fake_host("calm"), tmp_path)
    r = d.dispatch({"v": VERSION, "op": "set", "args": {key: val, "reason": "t"}})
    assert r["ok"] and r["effective"][key] == val
    assert d.dispatch({"v": VERSION, "op": "set", "args": {key: 9, "reason": "t"}})["ok"] is False
    assert line in loadctl._lim(d.limits.effective())


@pytest.mark.parametrize(ARGS, LANES)
def test_drain_blocks_and_silent_allows_its_cap(fake_host, tmp_path, kind, key, silent_cap, val, line, drain):
    d = make_daemon(fake_host("calm"), tmp_path)
    d.limits.set("owner", {}, "t", profile="drain")
    r = hr(d, kind, "web-app")["decision"]
    assert r["pass"] is False and r["reasons"] == [drain]
    d.limits.set("owner", {}, "t", profile="silent")
    for i in range(silent_cap):
        assert hr(d, kind, f"p{i}")["decision"]["pass"] is True
        add_jobs(d, 1, project=f"p{i}", kind=kind)
    assert hr(d, kind, "px")["decision"]["pass"] is False


@pytest.mark.parametrize("kind", ["review", "light"])
def test_memory_floor_blocks_below_and_passes_at_the_floor(fake_host, tmp_path, kind):
    low = make_daemon(fake_host("calm", avail_mb=3 * GB - 1), tmp_path)
    r = hr(low, kind, "web-app")["decision"]
    assert r["pass"] is False and r["reasons"][0].startswith("mem available 3.0 GB < 3 GB")
    assert hr(make_daemon(fake_host("calm", avail_mb=3 * GB), tmp_path), kind, "web-app")["decision"]["pass"]


@pytest.mark.parametrize("lane", ["review", "light"])
def test_other_kinds_are_unchanged_by_the_lane(fake_host, tmp_path, lane):
    d = make_daemon(fake_host("busy", **BUSY), tmp_path)
    assert hr(d, lane, "other")["decision"]["pass"] is True
    for kind in ("impl", "gate", "compile"):
        r = hr(d, kind, "other")["decision"]
        assert r["pass"] is False and r["reason"] == "" and any(x.startswith("load1") for x in r["reasons"])


@pytest.mark.parametrize("kind", ["review", "light"])
def test_owner_hold_does_not_stop_the_lane(fake_host, tmp_path, kind):
    d = make_daemon(fake_host("calm"), tmp_path)
    d.limits.set_flag("hold", "gate running")
    assert hr(d, kind, "other")["decision"]["pass"] is True
    assert hr(d, "gate", "other")["decision"]["pass"] is False
