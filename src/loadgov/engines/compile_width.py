"""A slot's day width: `[compile] day_width` (ILM-55) or `[heavy] day_width` (ILM-58) inside `day_window`, 1
otherwise and always 1 in a quiet night (ILM-52). One `SlotWidth` per slot.

Pure bookkeeping (no I/O): the owner's runtime override over the slot's day settings and the window math of
the image train (`engines/image.py`). Window times are wall-clock times of `timezone`, so DST changes the
length of a day, not its clock times. A width that drops never stops a running holder: the slot only grants
a new holder while it has fewer holders than the width (engines/slots.py). The back-off (engines/backoff.py)
caps the result at 1 in the daemon, on top of this.
"""

from __future__ import annotations

from dataclasses import replace
from typing import NamedTuple

from loadgov.config import COMPILE_MAX_WIDTH, CompileConfig
from loadgov.engines import image

OVERRIDE_KEYS = ("day_width", "day_window", "timezone")  # the owner's runtime settings


class _Window(NamedTuple):  # what image.window_state reads
    window: str
    timezone: str


def check_override(raw: dict) -> dict:
    """The validated subset of day_width / day_window / timezone; ValueError names the first bad value. The
    window and time zone rules are the image train's (and the config's)."""
    win = {
        k: v
        for k, v in (("window", raw.get("day_window")), ("timezone", raw.get("timezone")))
        if v is not None
    }
    try:
        checked = image.check_override(win)
    except ValueError as e:
        raise ValueError(str(e).replace("window:", "day_window:", 1)) from None
    out = {}
    if (n := raw.get("day_width")) is not None:
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= COMPILE_MAX_WIDTH:
            raise ValueError(f"day_width: expected an integer from 1 to {COMPILE_MAX_WIDTH}")
        out["day_width"] = n
    if "window" in checked:
        out["day_window"] = checked["window"]
    if "timezone" in checked:
        out["timezone"] = checked["timezone"]
    return {k: out[k] for k in OVERRIDE_KEYS if k in out}


class SlotWidth:
    def __init__(self):
        self.override: dict = {}  # OVERRIDE_KEYS subset over the [compile] / [heavy] config

    def effective(self, cfg: CompileConfig) -> CompileConfig:
        """The config the width runs on: the override on top of the slot's config (also after a reload)."""
        return replace(cfg, **self.override) if self.override else cfg

    @staticmethod
    def in_window(cfg: CompileConfig, now: float) -> bool:
        return image.window_state(_Window(cfg.day_window, cfg.timezone), now)[0]

    def width(self, cfg: CompileConfig, now: float, quiet: bool) -> int:
        """`day_width` inside the day window and outside a quiet night, else 1."""
        return 1 if quiet or not self.in_window(cfg, now) else cfg.day_width

    def settings(self, cfg: CompileConfig) -> dict:
        """The owner-visible values of `cfg` (the effective config) and where they come from."""
        return {"width": cfg.day_width, "window": cfg.day_window, "timezone": cfg.timezone,
                "source": "override" if self.override else "config"}  # fmt: skip

    def status(self, cfg: CompileConfig, now: float, quiet: bool) -> dict:
        """`width` now; `day.active`: the day width applies now (inside the window, no quiet night)."""
        inside = self.in_window(cfg, now)
        return {"width": self.width(cfg, now, quiet),
                "day": {**self.settings(cfg), "active": inside and not quiet}, "quiet": quiet}  # fmt: skip

    # ---- persistence -----------------------------------------------------------------------------

    def to_state(self) -> dict:
        return {"override": self.override}

    def restore(self, raw) -> None:
        try:  # an unreadable override is dropped: the config values apply
            self.override = check_override((raw or {}).get("override") or {})
        except (ValueError, AttributeError, TypeError):
            self.override = {}
