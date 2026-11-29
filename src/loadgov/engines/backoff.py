"""Slot back-off (ILM-58): while the host is under pressure the heavy and the compile slot are 1 wide,
whatever their day width says.

Pure bookkeeping (no I/O): the daemon hands in every sample (5 s tick) with the memory guard's view of it.
A trigger in any sample starts an episode at once; it ends only after `calm_samples` samples in a row without
one (hysteresis). The back-off only stops granting a second seat: nobody running is ever stopped.

Triggers:
- memory pressure: MemAvailable below the memory guard's HIGH (resume) level, or the guard's global rule
  reports pressure (its trend, swap surge and swap headroom rules), or a guard pause is active;
- swap growth: free swap below the guard's `swap_free_min_mb`, or swap grew more than `swap_growth_mb`
  within `swap_window_s`;
- CPU pressure: CPU PSI some avg60 (busy-gated, `cpu.psi_effective`) above `cpu_psi_pct`.
"""

from __future__ import annotations

from collections import deque

from loadgov.config import BackoffConfig
from loadgov.engines.limits import iso


class Backoff:
    def __init__(self):
        self.active = False
        self.reason: str | None = None  # the triggers of the current (or last) episode
        self.since: float | None = None
        self.calm = 0  # samples in a row without a trigger while active
        self._swap: deque[tuple[float, int]] = deque()  # (time, swap used MB) within the window

    def triggers(self, cfg: BackoffConfig, now: float, s: dict, high_mb: int, guard_why: str | None,
                 guard_paused: int, swap_free_min_mb: int) -> list[str]:  # fmt: skip
        """What says "pressure" in sample `s` (empty: calm). Also feeds the swap window."""
        out = []
        avail = s["memory"]["avail_mb"]
        if avail < high_mb:
            out.append(f"memory pressure: avail {avail} MB below the guard's resume level {high_mb} MB")
        elif guard_why:
            out.append(f"memory pressure: {guard_why}")
        if guard_paused:
            out.append(f"memory pressure: {guard_paused} paused by the memory guard")
        total, used = s["swap"].get("total_mb") or 0, s["swap"]["used_mb"]
        w = self._swap
        w.append((now, used))
        while w and now - w[0][0] > cfg.swap_window_s:
            w.popleft()
        grew = used - min(u for _, u in w)
        if total and swap_free_min_mb and total - used < swap_free_min_mb:
            out.append(f"swap growth: swap free {total - used} MB below {swap_free_min_mb} MB")
        elif grew > cfg.swap_growth_mb:
            out.append(
                f"swap growth: swap grew {grew} MB within {cfg.swap_window_s} s "
                f"(limit {cfg.swap_growth_mb} MB)"
            )
        psi = s["cpu"].get("psi_effective")
        if isinstance(psi, bool) or not isinstance(psi, int | float):  # unreadable counts as pressure
            out.append("CPU pressure: cpu PSI unreadable")
        elif psi > cfg.cpu_psi_pct:
            out.append(f"CPU pressure: cpu PSI avg60 {psi:g} % above {cfg.cpu_psi_pct:g} %")
        return out

    def step(self, cfg: BackoffConfig, now: float, whys: list[str]) -> str | None:
        """One sample's triggers in; "start" / "end" when an episode starts or ends, else None."""
        if whys:
            self.calm, self.reason = 0, "; ".join(whys)
            if not self.active:
                self.active, self.since = True, now
                return "start"
            return None
        if not self.active:
            return None
        self.calm += 1
        if self.calm < cfg.calm_samples:
            return None
        self.active, self.calm = False, 0
        return "end"

    def status(self) -> dict:
        """`reason` and `since` of the episode while it is active, else null."""
        return {"active": self.active, "reason": self.reason if self.active else None,
                "since": iso(self.since) if self.active else None}  # fmt: skip
