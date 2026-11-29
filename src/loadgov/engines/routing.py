"""Automatic routing of small gates into the light lane (ILM-59): what a (project, label) used, and the rule.

Pure bookkeeping (no I/O, injectable clock): the last `KEEP` complete endings (cause `ok` or `failed`; a
stopped job's peak is only a lower bound) per label with duration, memory peak and CPU seconds, the labels
that must never be routed again (a routed run hit the light limits), and the counters. The daemon decides
with `decide` (daemon/route_ops.py) and saves `to_state` under `light_route` in state.json.
"""

from __future__ import annotations

from collections import OrderedDict, deque

from loadgov.engines.jobstats import pct

KEEP = 20  # complete endings kept per label
MAX_LABELS = 256  # labels kept per project; the least recently finished is evicted beyond that
MAX_PROJECTS = 64
DOCKER_EPS_S = 1.0  # Docker CPU seconds attributed to a job above this: it uses containers, never routed
COMPLETE = frozenset({"ok", "failed"})  # the process ended by itself: its peak and runtime are real
RECENT_OVERRUN_S = 7 * 86400  # a light_overrun of the label (any run) this recent keeps it out of the lane


class RouteBook:
    def __init__(self):
        self.samples: OrderedDict[str, OrderedDict[str, deque]] = OrderedDict()
        self.blocked: dict[str, dict[str, dict]] = {}  # project -> label -> {"at": epoch, "reason": str}
        self.counts = {"routed": 0, "kept": 0, "retried": 0}

    def record(self, project: str, label: str, cause: str | None, rec: dict) -> None:
        """A finished gate (or routed light job). Incomplete endings and endings without a duration or
        memory peak teach nothing."""
        dur, peak = rec.get("duration_s"), rec.get("mem_peak_mb")
        if cause not in COMPLETE or dur is None or peak is None:
            return
        labels = self.samples.pop(project, None) or OrderedDict()
        self.samples[project] = labels
        while len(self.samples) > MAX_PROJECTS:
            self.samples.popitem(last=False)
        q = labels.pop(label, None) or deque(maxlen=KEEP)
        labels[label] = q
        while len(labels) > MAX_LABELS:
            labels.popitem(last=False)
        cpu, dock = rec.get("cpu_s"), rec.get("docker_cpu_s")
        q.append([float(dur), float(peak), None if cpu is None else float(cpu),
                  None if dock is None else float(dock)])  # fmt: skip

    def stats(self, project: str, label: str, quota_pct: int) -> dict:
        """n, p90 peak and p90 runtime. Runtime is the larger of the wall time and the CPU seconds divided
        by the light lane's CPU quota: a gate that used 3 cores for 4 minutes needs 12 minutes at one core."""
        allrows = list(self.samples.get(project, {}).get(label, ()))
        # An entry saved before the container figure existed (None) is unknown: it does not count.
        rows = [r for r in allrows if len(r) > 3 and r[3] is not None]
        frac = max(quota_pct, 1) / 100
        wall = [max(r[0], r[2] / frac) if r[2] is not None else r[0] for r in rows]
        return {
            "samples": len(rows),
            "p90_mb": pct([r[1] for r in rows], 0.9),
            "p90_s": pct(wall, 0.9),
            "docker_cpu_s": max((r[3] for r in allrows if len(r) > 3 and r[3] is not None), default=None),
        }

    def decide(self, project: str, label: str, cfg, quota_pct: int) -> tuple[bool, str, dict]:
        """(small, reason, stats) from the history alone; `cfg` is `[light]`."""
        st = self.stats(project, label, quota_pct)
        if st["docker_cpu_s"] is not None and st["docker_cpu_s"] > DOCKER_EPS_S:
            return False, "uses containers", st
        if st["samples"] < cfg.route_min_samples:
            return False, f"{st['samples']} of {cfg.route_min_samples} complete endings", st
        if st["p90_mb"] > cfg.route_max_mb:
            return False, f"p90 peak {st['p90_mb']:.0f} MB above route_max_mb {cfg.route_max_mb}", st
        if st["p90_s"] > cfg.route_max_s:
            return False, f"p90 runtime {st['p90_s']:.0f} s above route_max_s {cfg.route_max_s}", st
        why = (
            f"{st['samples']} complete endings, p90 peak {st['p90_mb']:.0f} MB, "
            f"p90 runtime {st['p90_s']:.0f} s"
        )
        return True, why, st

    def block(self, project: str, label: str, now: float, reason: str, retried: bool = True) -> bool:
        """Never route this label again; True when it was not blocked before. `retried`: an overrun did it
        (counted), not the owner."""
        labels = self.blocked.setdefault(project, {})
        new = label not in labels
        if new:
            labels[label] = {"at": now, "reason": reason}
            if retried:
                self.counts["retried"] += 1
        return new

    def clear(self, project: str, label: str | None) -> list[str]:
        """The owner's clear: one label, or every label of the project. The labels cleared."""
        labels = self.blocked.get(project, {})
        gone = list(labels) if label is None else [label] if label in labels else []
        for lb in gone:
            del labels[lb]
        if not labels:
            self.blocked.pop(project, None)
        return gone

    def blocked_rows(self) -> list[dict]:
        return [
            {"project": p, "label": lb, "since": v["at"], "reason": v["reason"]}
            for p, labels in sorted(self.blocked.items())
            for lb, v in sorted(labels.items())
        ]

    def to_state(self) -> dict:
        return {
            "samples": {p: {lb: list(q) for lb, q in labels.items()} for p, labels in self.samples.items()},
            "blocked": self.blocked,
            "counts": self.counts,
        }

    def restore(self, raw) -> None:
        raw = raw if isinstance(raw, dict) else {}
        samples = raw.get("samples")
        for p, labels in samples.items() if isinstance(samples, dict) else ():
            for lb, rows in labels.items() if isinstance(labels, dict) else ():
                for r in rows if isinstance(rows, list) else ():
                    try:
                        rec = {
                            "duration_s": r[0],
                            "mem_peak_mb": r[1],
                            "cpu_s": r[2],
                            "docker_cpu_s": r[3] if len(r) > 3 else None,
                        }
                        self.record(str(p), str(lb), "ok", rec)
                    except (IndexError, TypeError, ValueError):
                        continue
        blocked = raw.get("blocked")
        for p, labels in blocked.items() if isinstance(blocked, dict) else ():
            for lb, v in labels.items() if isinstance(labels, dict) else ():
                try:
                    entry = {"at": float(v["at"]), "reason": str(v["reason"])}
                    self.blocked.setdefault(str(p), {})[str(lb)] = entry
                except (KeyError, TypeError, ValueError):
                    continue
        counts = raw.get("counts")
        if isinstance(counts, dict):
            for k in self.counts:
                v = counts.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    self.counts[k] = v
