"""Daytime limits (ILM-56): the owner's runtime settings (`set` with `day_*`).

Inside `[day] window` the default profile's `max_cores` and `target_cpu_pct` are the `[day]` values
(engines/day.py, engines/limits.py `set_day`). The owner overrides them at runtime like quiet nights
(ILM-52) and the compile day width (ILM-55): owner only, audited as `day_settings` with before and after,
kept in state.json (`day`), cleared with `day_clear`.
"""

from __future__ import annotations

from loadgov.daemon.principal import caller_info, owner_denial
from loadgov.daemon.slot_ops import _err, _text
from loadgov.engines.day import OVERRIDE_KEYS, check_override
from loadgov.engines.limits import iso

SET_KEYS = ("day_enabled", "day_window", "day_timezone", "day_max_cores", "day_cpu_pct", "day_clear")
ARGS = {"day_enabled": "enabled", "day_window": "window", "day_timezone": "timezone",
        "day_max_cores": "max_cores", "day_cpu_pct": "target_cpu_pct"}  # fmt: skip


def set_settings(d, args: dict, peer_pid: int | None, rest_peer: str | None = None) -> dict:
    """`set` with `day_enabled` / `day_window` / `day_timezone` / `day_max_cores` / `day_cpu_pct`, or
    `day_clear`: the owner's runtime override of `[day]`."""
    ctx = {**caller_info(d.fs, peer_pid), "op": "set"}
    if rest_peer is not None:
        ctx.update(source="rest", peer=rest_peer)
    else:
        why = owner_denial(d.fs, peer_pid, d.config.principal)
        if why or args.get("owner") is not True:
            why = why or "owner: true is required for this operation"
            d.audit.append({"ts": iso(d.clock()), **ctx, "op": "day_settings", "principal": "agent",
                            "result": "refused", "reason": why, "request": args})  # fmt: skip
            return _err("owner_denied", why)
    reason, bad = _text(args, "reason")
    if bad:
        return bad
    clear = args.get("day_clear")
    if clear is not None and not isinstance(clear, bool):
        return _err("bad_request", "day_clear must be a boolean")
    given = {key: args[arg] for arg, key in ARGS.items() if args.get(arg) is not None}
    for arg in ("day_window", "day_timezone"):
        if args.get(arg) is not None and not isinstance(args[arg], str):
            return _err("bad_request", f"{arg} must be a string")
    if args.get("day_enabled") is not None and not isinstance(args["day_enabled"], bool):
        return _err("bad_request", "day_enabled must be a boolean")
    for arg in ("day_max_cores", "day_cpu_pct"):
        n = args.get(arg)
        if n is not None and (isinstance(n, bool) or not isinstance(n, int | float)):
            return _err("bad_request", f"{arg} must be a number")
    if clear and given:
        return _err("invalid_args", "day_clear cannot be combined with day settings")
    if not clear and not given:
        return _err("invalid_args", "nothing to set")
    try:
        new = {} if clear else {**d.day.override, **check_override(given, d.fs.cpu_count)}
    except ValueError as e:
        return _err("invalid_args", f"day {e}")
    before = d.day.settings(d.day_cfg())
    d.day.override = {k: new[k] for k in OVERRIDE_KEYS if k in new}
    after = d.day.settings(d.day_cfg())
    d.audit.append({"ts": iso(d.clock()), **ctx, "op": "day_settings", "principal": "owner",
                    "result": "cleared" if clear else "accepted", "reason": reason,
                    "before": before, "after": after,
                    "request": {k: v for k, v in args.items() if k != "reason"}})  # fmt: skip
    d.day_step()  # the baseline follows in the same request
    d._after_change({"source": "day"})
    if rest_peer is None:
        d.notify_owner_change({**ctx, "reason": reason}, "day settings")
    return {"ok": True, "cleared": bool(clear), "before": before, "after": after}
