"""Gates in the light lane (ILM-59): the daemon's routing decision and the owner's clear (docs/protocol.md,
The light lane, Routing small gates).

`route`: `loadctl run --kind gate` asks before it takes the heavy slot. The answer is `routed: true` only when
`[light] route_gates` is on, the kind is `gate`, no quiet night is active, the label is not on the never-route
list and has no recent `light_overrun`, its learned history is small (engines/routing.py) and the light lane
has room right now. Every decision while routing is on is audited as `route_light` with the stats it used.
`route_clear`: the owner takes a label (or all labels of a project) off the never-route list.
"""

from __future__ import annotations

from loadgov.daemon.principal import caller_info, owner_denial
from loadgov.daemon.slot_ops import _err, _text
from loadgov.engines.limits import iso
from loadgov.engines.routing import RECENT_OVERRUN_S


def status(d) -> dict:
    c, r = d.config.light, d.jobs.routes
    return {
        "enabled": c.route_gates,
        "max_mb": c.route_max_mb,
        "max_s": c.route_max_s,
        "min_samples": c.route_min_samples,
        "running": sum(1 for j in d.jobs.jobs.values() if j.routed),
        "routed": r.counts["routed"],
        "kept": r.counts["kept"],
        "retried": r.counts["retried"],
        "never": list(c.route_never),
        "blocked": [{**b, "since": iso(b["since"])} for b in r.blocked_rows()],
    }


def _recent_overrun(d, project: str, label: str) -> bool:
    cut = d.clock() - RECENT_OVERRUN_S
    return any(
        e["kind"] == "light" and e["cause"] == "light_overrun" and e["project"] == project
        and e["label"] == label and e["ended_at"] >= cut
        for e in d.jobs.endings.ring
    )  # fmt: skip


def _decide(d, kind: str, project: str, label: str) -> tuple[bool, str, dict]:
    c, routes = d.config.light, d.jobs.routes
    if kind != "gate":
        return False, f"kind {kind} is never routed", {}
    if d.quiet.cap(d.quiet_cfg(), d.clock()) is not None:
        return False, "quiet night: gates keep the heavy slot", {}
    if f"{project}:{label}" in c.route_never:
        return False, "label is on the config never-route list ([light] route_never)", {}
    if label in routes.blocked.get(project, {}):
        why = routes.blocked[project][label]["reason"]
        return False, f"label is on the never-route list ({why})", {}
    if _recent_overrun(d, project, label):
        return False, "light_overrun of this label in the last 7 days", {}
    small, why, stats = routes.decide(project, label, c, c.cpu_quota_pct)
    if not small:
        return False, why, stats
    room = d._headroom({"kind": "light", "project": project})
    if not room.get("ok") or not room["decision"]["pass"]:
        return (
            False,
            "light lane has no room now: "
            + (room.get("message") or "; ".join(room["decision"]["reasons"]) or room["decision"]["reason"]),
            stats,
        )
    return True, why, stats


def handle(d, op: str, args: dict, peer_pid: int | None) -> dict:
    ctx = {**caller_info(d.fs, peer_pid), "op": op}
    kind, bad = _text(args, "kind") if op == "route" else (None, None)
    if bad:
        return bad
    project, bad = _text(args, "project")
    if bad:
        return bad
    label, bad = _text(args, "label", required=op != "route_clear")
    if bad:
        return bad
    if op in ("route_clear", "route_block"):
        return _owner_op(d, ctx, op, args, project, label, peer_pid)
    if not d.config.light.route_gates:
        return {"ok": True, "routed": False, "reason": "route_gates is off", "stats": {}}
    routed, why, stats = _decide(d, kind, project, label)
    d.jobs.routes.counts["routed" if routed else "kept"] += 1
    d.audit.append({"ts": iso(d.clock()), **ctx, "op": "route_light", "principal": "agent",
                    "result": "routed" if routed else "kept",
                    "reason": why, "project": project,
                    "request": {"kind": kind, "label": label, "stats": stats}})  # fmt: skip
    d._after_change({**ctx, "project": project})
    return {"ok": True, "routed": routed, "reason": why, "stats": stats}


def _owner_op(
    d, ctx: dict, op: str, args: dict, project: str, label: str | None, peer_pid: int | None
) -> dict:
    why = owner_denial(d.fs, peer_pid, d.config.principal)
    if why or args.get("owner") is not True:
        why = why or "owner: true is required for this operation"
        d.audit.append({"ts": iso(d.clock()), **ctx, "principal": "agent", "result": "refused",
                        "reason": why, "project": project, "request": args})  # fmt: skip
        return _err("owner_denied", why)
    reason, bad = _text(args, "reason")
    if bad:
        return bad
    if op == "route_block":
        new = d.jobs.routes.block(project, label, d.clock(), f"owner: {reason}", retried=False)
        d.audit.append({"ts": iso(d.clock()), **ctx, "principal": "owner", "result": "blocked",
                        "reason": reason, "project": project, "request": {"label": label},
                        "after": {"new": new}})  # fmt: skip
        d._after_change(ctx)
        return {"ok": True, "blocked": label, "new": new}
    cleared = d.jobs.routes.clear(project, label)
    d.audit.append({"ts": iso(d.clock()), **ctx, "principal": "owner",
                    "result": "cleared" if cleared else "none",
                    "reason": reason, "project": project, "request": {"label": label},
                    "after": {"cleared": cleared}})  # fmt: skip
    d._after_change(ctx)
    return {"ok": True, "cleared": cleared}
