"""Quiet nights (ILM-52): inside `[quiet] window` all build work shares `[quiet] max_cores` in total.

Pure bookkeeping (injectable clock, no I/O): the owner's runtime override over the `[quiet]` config, the
window math (the image train's, `engines/image.py`), and the cap the daemon hands the limits engine as a
system cap. Window times are wall-clock times of `timezone`, so DST changes the length of a night, not its
clock times. The docker part (BuildKit builder containers) is in `daemon/quiet_ops.py`.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from zoneinfo import ZoneInfo

from loadgov.config import QuietConfig, check_quiet_cores
from loadgov.engines import image
from loadgov.engines.limits import iso

OVERRIDE_KEYS = ("enabled", "window", "timezone", "max_cores")  # the owner's runtime settings


def check_override(raw: dict, cpu_count: int) -> dict:
    """The validated subset of enabled / window / timezone / max_cores; ValueError names the first bad value.
    The window and time zone rules are the image train's (and the config's)."""
    out = image.check_override({k: raw[k] for k in ("window", "timezone") if k in raw})
    if (e := raw.get("enabled")) is not None:
        if not isinstance(e, bool):
            raise ValueError("enabled: expected true or false")
        out["enabled"] = e
    if (n := raw.get("max_cores")) is not None:
        out["max_cores"] = check_quiet_cores(n, cpu_count)
    return {k: out[k] for k in OVERRIDE_KEYS if k in out}


def local_hm(ts: float | None, tz: str) -> str | None:
    return None if ts is None else dt.datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%H:%M")


class QuietNights:
    def __init__(self, cpu_count: int):
        self.cpu_count = cpu_count
        self.override: dict = {}  # OVERRIDE_KEYS subset over the [quiet] config

    def effective(self, cfg: QuietConfig) -> QuietConfig:
        """The config quiet nights run on: the override on top of `[quiet]` (also after a reload)."""
        return replace(cfg, **self.override) if self.override else cfg

    def window(self, cfg: QuietConfig, now: float) -> tuple[bool, float | None]:
        """(active now, next change: the end of the current night or the next start; None when disabled)."""
        if not cfg.enabled:
            return False, None
        active, _, end, nxt = image.window_state(cfg, now)
        return active, end if active else nxt

    def cap(self, cfg: QuietConfig, now: float) -> float | None:
        """`max_cores` while a night is active (never above the CPU count), else None."""
        return min(cfg.max_cores, float(self.cpu_count)) if self.window(cfg, now)[0] else None

    def settings(self, cfg: QuietConfig) -> dict:
        """The owner-visible values of `cfg` (the effective config) and where they come from."""
        return {"enabled": cfg.enabled, "window": cfg.window, "timezone": cfg.timezone,
                "max_cores": cfg.max_cores, "source": "override" if self.override else "config"}  # fmt: skip

    def status(self, cfg: QuietConfig, now: float) -> dict:
        active, nxt = self.window(cfg, now)
        return {**self.settings(cfg), "active": active, "next_change": iso(nxt),
                "next_change_local": local_hm(nxt, cfg.timezone)}  # fmt: skip

    def reason(self, cfg: QuietConfig, now: float) -> str:
        """The refusal reason an agent gets while a night is active."""
        _, end = self.window(cfg, now)
        return (f"quiet hours {cfg.window} {cfg.timezone}: build work is capped at {cfg.max_cores:g} cores "
                f"in total until {local_hm(end, cfg.timezone)}")  # fmt: skip

    # ---- persistence -----------------------------------------------------------------------------

    def to_state(self) -> dict:
        return {"override": self.override}

    def restore(self, raw) -> None:
        try:  # an unreadable override is dropped: the config values apply
            self.override = check_override((raw or {}).get("override") or {}, self.cpu_count)
        except (ValueError, AttributeError, TypeError):
            self.override = {}
