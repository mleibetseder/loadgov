"""The day width of the compile slot (ILM-55) and of the heavy slot (ILM-58): the owner's runtime settings
(`set` with `compile_*` or `heavy_*`).

`[compile] day_width` / `[heavy] day_width` holders may run at once inside `day_window` (local time of
`timezone`), 1 otherwise and in a quiet night (engines/compile_width.py), and 1 while the slots are backed off
(engines/backoff.py). The owner overrides the three values of a slot at runtime, like the image train (ILM-32)
and quiet nights (ILM-52): owner only, audited as `compile_settings` / `heavy_settings` with before and after,
kept in state.json (`compile_day` / `heavy_day`), cleared with `compile_day_clear` / `heavy_day_clear`.
"""

from __future__ import annotations

from loadgov.daemon.principal import caller_info, owner_denial
from loadgov.daemon.slot_ops import _err, _text
from loadgov.engines.compile_width import check_override
from loadgov.engines.limits import iso

SLOTS = ("compile", "heavy")
# slot -> socket / REST argument -> override key
ARGS = {
    n: {f"{n}_day_width": "day_width", f"{n}_day_window": "day_window", f"{n}_timezone": "timezone"}
    for n in SLOTS
}
KEYS = {n: (*ARGS[n], f"{n}_day_clear") for n in SLOTS}
SET_KEYS = (*KEYS["compile"], *KEYS["heavy"])


def set_settings(d, args: dict, peer_pid: int | None, rest_peer: str | None = None) -> dict:
    """`set` with `<slot>_day_width` / `<slot>_day_window` / `<slot>_timezone`, or `<slot>_day_clear`."""
    named = [n for n in SLOTS if any(k in args for k in KEYS[n])]
    slot = named[0]
    op = f"{slot}_settings"
    ctx = {**caller_info(d.fs, peer_pid), "op": "set"}
    if rest_peer is not None:
        ctx.update(source="rest", peer=rest_peer)
    else:
        why = owner_denial(d.fs, peer_pid, d.config.principal)
        if why or args.get("owner") is not True:
            why = why or "owner: true is required for this operation"
            d.audit.append({"ts": iso(d.clock()), **ctx, "op": op, "principal": "agent",
                            "result": "refused", "reason": why, "request": args})  # fmt: skip
            return _err("owner_denied", why)
    if len(named) > 1:
        return _err("invalid_args", "compile and heavy settings cannot be combined")
    reason, bad = _text(args, "reason")
    if bad:
        return bad
    clear_arg = f"{slot}_day_clear"
    clear = args.get(clear_arg)
    if clear is not None and not isinstance(clear, bool):
        return _err("bad_request", f"{clear_arg} must be a boolean")
    given = {key: args[arg] for arg, key in ARGS[slot].items() if args.get(arg) is not None}
    for arg in (f"{slot}_day_window", f"{slot}_timezone"):
        if args.get(arg) is not None and not isinstance(args[arg], str):
            return _err("bad_request", f"{arg} must be a string")
    n = args.get(f"{slot}_day_width")
    if n is not None and (isinstance(n, bool) or not isinstance(n, int)):
        return _err("bad_request", f"{slot}_day_width must be an integer")
    if clear and given:
        return _err("invalid_args", f"{clear_arg} cannot be combined with {slot} settings")
    if not clear and not given:
        return _err("invalid_args", "nothing to set")
    engine = d.width_engine(slot)
    try:
        new = {} if clear else {**engine.override, **check_override(given)}
    except ValueError as e:
        return _err("invalid_args", f"{slot} {e}")
    before = engine.settings(d.slot_cfg(slot))
    engine.override = new
    after = engine.settings(d.slot_cfg(slot))
    d.audit.append({"ts": iso(d.clock()), **ctx, "op": op, "principal": "owner",
                    "result": "cleared" if clear else "accepted", "reason": reason,
                    "before": before, "after": after,
                    "request": {k: v for k, v in args.items() if k != "reason"}})  # fmt: skip
    d.width_step()  # a wider slot grants its waiters at once
    d._after_change({"source": slot})
    if rest_peer is None:
        d.notify_owner_change({**ctx, "reason": reason}, f"{slot} settings")
    return {"ok": True, "slot": slot, "cleared": bool(clear), "before": before, "after": after}
