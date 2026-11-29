"""Daytime limits (ILM-56): inside `[day] window` the default profile runs on `[day] max_cores` and
`target_cpu_pct` instead of its own values.

Pure bookkeeping (injectable clock, no I/O): the owner's runtime override over the `[day]` config and the
window math of the image train (`engines/image.py`). The values go to the limits engine as the default
profile's values in the owner baseline (`Limits.set_day`), never as an override, so agents may tighten below
them and are refused above them under a human restriction exactly as for a profile. Window times are
wall-clock times of `timezone`, so DST changes the length of a day, not its clock times.
"""

from __future__ import annotations

from dataclasses import replace

from loadgov.config import DayConfig, check_day_cpu_pct, check_quiet_cores
from loadgov.engines import image
from loadgov.engines.limits import iso
from loadgov.engines.quiet import local_hm

OVERRIDE_KEYS = ("enabled", "window", "timezone", "max_cores", "target_cpu_pct")  # the owner's settings


def check_override(raw: dict, cpu_count: int) -> dict:
    """The validated subset of OVERRIDE_KEYS; ValueError names the first bad value. Window and time zone
    follow the image train's rules, max_cores those of `[quiet]`, target_cpu_pct the profiles' range."""
    out = image.check_override({k: raw[k] for k in ("window", "timezone") if k in raw})
    if (e := raw.get("enabled")) is not None:
        if not isinstance(e, bool):
            raise ValueError("enabled: expected true or false")
        out["enabled"] = e
    if (n := raw.get("max_cores")) is not None:
        out["max_cores"] = check_quiet_cores(n, cpu_count)
    if (p := raw.get("target_cpu_pct")) is not None:
        out["target_cpu_pct"] = check_day_cpu_pct(p)
    return {k: out[k] for k in OVERRIDE_KEYS if k in out}


class DayLimits:
    def __init__(self, cpu_count: int):
        self.cpu_count = cpu_count
        self.override: dict = {}  # OVERRIDE_KEYS subset over the [day] config

    def effective(self, cfg: DayConfig) -> DayConfig:
        """The config the day runs on: the override on top of `[day]` (also after a reload)."""
        return replace(cfg, **self.override) if self.override else cfg

    def window(self, cfg: DayConfig, now: float) -> tuple[bool, float | None]:
        """(active now, next change: the end of the current day or the next start; None when disabled)."""
        if not cfg.enabled:
            return False, None
        active, _, end, nxt = image.window_state(cfg, now)
        return active, end if active else nxt

    def values(self, cfg: DayConfig, now: float) -> dict:
        """The default profile's day values while the window is active (max_cores never above the CPU
        count), else {}."""
        if not self.window(cfg, now)[0]:
            return {}
        return {"max_cores": min(cfg.max_cores, float(self.cpu_count)), "target_cpu_pct": cfg.target_cpu_pct}

    def settings(self, cfg: DayConfig) -> dict:
        """The owner-visible values of `cfg` (the effective config) and where they come from."""
        return {"enabled": cfg.enabled, "window": cfg.window, "timezone": cfg.timezone,
                "max_cores": cfg.max_cores, "target_cpu_pct": cfg.target_cpu_pct,
                "source": "override" if self.override else "config"}  # fmt: skip

    def status(self, cfg: DayConfig, now: float, applies: bool) -> dict:
        """`applies`: the day values are in the owner baseline now (active, and the default profile)."""
        active, nxt = self.window(cfg, now)
        return {**self.settings(cfg), "active": active, "applies": active and applies,
                "next_change": iso(nxt), "next_change_local": local_hm(nxt, cfg.timezone)}  # fmt: skip

    def reason(self, cfg: DayConfig, now: float) -> str:
        active, nxt = self.window(cfg, now)
        if not active:
            return f"day limits {cfg.window} {cfg.timezone} over"
        return (f"day limits {cfg.window} {cfg.timezone}: the default profile gets {cfg.max_cores:g} cores "
                f"and {cfg.target_cpu_pct:g} % until {local_hm(nxt, cfg.timezone)}")  # fmt: skip

    # ---- persistence -----------------------------------------------------------------------------

    def to_state(self) -> dict:
        return {"override": self.override}

    def restore(self, raw) -> None:
        try:  # an unreadable override is dropped: the config values apply
            self.override = check_override((raw or {}).get("override") or {}, self.cpu_count)
        except (ValueError, AttributeError, TypeError):
            self.override = {}
