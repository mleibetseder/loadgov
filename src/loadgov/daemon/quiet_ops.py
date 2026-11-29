"""Quiet nights (ILM-52): the owner's runtime settings (`set` with `quiet_*`) and the docker part.

Inside the night the daemon caps the effective `max_cores` of build work (build-work.slice, through the
governor) as a system restriction (engines/quiet.py, engines/limits.py `system_caps`). Docker builds run
outside build-work.slice, so with `[quiet] docker = true` the BuildKit builder containers of the
docker-container driver (`buildx_buildkit_*`; their build steps run in cgroups below the container's
scope) share half of `max_cores` (`docker update --cpus`, split evenly between the builders), and while one
of them is busy build-work.slice gets only the other half (never less than BUILD_FLOOR, see `split`): the
total stays within `max_cores`. The docker commands run in a worker thread, never on the tick.

Enforce flag (AGENTS.md rule 2): `[governor] enforce` (the CPU caps). With it off nothing is changed
(status `would`). Undoing is always allowed: at the night's end, with `[quiet] docker = false`, quiet nights
disabled, or after a restart outside the night, every builder this daemon capped gets its earlier value
back (`docker update --cpus <earlier>`; docker cannot unset `--cpus`, and `--cpus 0` changes nothing, so a
builder that had no limit gets the CPU count, which never throttles). What was capped is kept in
`quiet-docker.json` in the state directory, written before the update, so a restart still undoes it.

The docker runner is fail closed like the backstop's systemctl runner: the real one is refused on an
injected cgroup root (every unit test), so no test reaches the host's docker.

Builds of the default `docker` driver run inside dockerd (BuildKit embedded in the daemon, below
system.slice and outside build-work.slice and every builder container) and are not capped; the status
says so (`quiet.docker.uncapped`).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable

from loadgov.daemon.backstop_ops import HOST_CGROUP_ROOT
from loadgov.daemon.principal import caller_info, owner_denial
from loadgov.daemon.slot_ops import _err, _text
from loadgov.daemon.state import atomic_write_text
from loadgov.engines.limits import iso
from loadgov.engines.quiet import OVERRIDE_KEYS, check_override
from loadgov.host.docker import NAME, run_docker
from loadgov.host.procfs import HostFS

log = logging.getLogger("loadgovd")

SET_KEYS = ("quiet_enabled", "quiet_window", "quiet_timezone", "quiet_max_cores", "quiet_clear")
BUILDER_PREFIX = "buildx_buildkit_"  # the containers the docker-container driver of buildx creates
BUILD_FLOOR = 0.5  # cores: while a builder is busy build work gets half of max_cores, never less than this
BUSY_CORES = 0.2  # a builder using more than this (average over a tick) is busy
BUSY_HOLD_S = 60.0  # and stays busy this long after its last busy tick (no flapping between ticks)
RETRY_S = 60.0  # a failed undo is tried again after this
BACKOFF_S = 60.0  # a failed docker inspect or update is tried again after this, not on every tick
WORK_BUDGET_S = 30.0  # one worker run starts no new docker command after this
UNCAPPED = ["builds of the default docker driver (BuildKit inside dockerd)"]
_ID = re.compile(r"^[0-9a-f]{64}$")


# ---- the owner's runtime settings ----------------------------------------------------------------


def set_settings(d, args: dict, peer_pid: int | None, rest_peer: str | None = None) -> dict:
    """`set` with `quiet_enabled` / `quiet_window` / `quiet_timezone` / `quiet_max_cores`, or `quiet_clear`:
    the owner's runtime override of `[quiet]`. Owner only; audited as `quiet_settings` with before and after.
    The image train's ILM-32 rules (image_ops.set_settings)."""
    ctx = {**caller_info(d.fs, peer_pid), "op": "set"}
    if rest_peer is not None:
        ctx.update(source="rest", peer=rest_peer)
    else:
        why = owner_denial(d.fs, peer_pid, d.config.principal)
        if why or args.get("owner") is not True:
            why = why or "owner: true is required for this operation"
            d.audit.append({"ts": iso(d.clock()), **ctx, "op": "quiet_settings", "principal": "agent",
                            "result": "refused", "reason": why, "request": args})  # fmt: skip
            return _err("owner_denied", why)
    reason, bad = _text(args, "reason")
    if bad:
        return bad
    clear = args.get("quiet_clear")
    if clear is not None and not isinstance(clear, bool):
        return _err("bad_request", "quiet_clear must be a boolean")
    given = {k: args.get("quiet_" + k) for k in OVERRIDE_KEYS}
    given = {k: v for k, v in given.items() if v is not None}
    for k in ("window", "timezone"):
        if k in given and not isinstance(given[k], str):
            return _err("bad_request", f"quiet_{k} must be a string")
    if "enabled" in given and not isinstance(given["enabled"], bool):
        return _err("bad_request", "quiet_enabled must be a boolean")
    n = given.get("max_cores")
    if "max_cores" in given and (isinstance(n, bool) or not isinstance(n, int | float)):
        return _err("bad_request", "quiet_max_cores must be a number")
    if clear and given:
        return _err("invalid_args", "quiet_clear cannot be combined with quiet settings")
    if not clear and not given:
        return _err("invalid_args", "nothing to set")
    try:
        new = {} if clear else {**d.quiet.override, **check_override(given, d.fs.cpu_count)}
    except ValueError as e:
        return _err("invalid_args", f"quiet {e}")
    before = d.quiet.settings(d.quiet_cfg())
    d.quiet.override = new
    after = d.quiet.settings(d.quiet_cfg())
    d.audit.append({"ts": iso(d.clock()), **ctx, "op": "quiet_settings", "principal": "owner",
                    "result": "cleared" if clear else "accepted", "reason": reason,
                    "before": before, "after": after,
                    "request": {k: v for k, v in args.items() if k != "reason"}})  # fmt: skip
    d.quiet_step(docker=False)  # the build-work cap follows at once; the builders on the next tick
    d._after_change({"source": "quiet"})
    if rest_peer is None:
        d.notify_owner_change({**ctx, "reason": reason}, "quiet settings")
    return {"ok": True, "cleared": bool(clear), "before": before, "after": after}


# ---- the BuildKit builder containers ---------------------------------------------------------------


def trusted_docker(
    fs: HostFS, runner: Callable[[list[str]], tuple[int, str]] | None
) -> Callable[[list[str]], tuple[int, str]] | None:
    """The docker runner, fail closed: the real `run_docker` only on the host's own cgroup tree."""
    if runner is run_docker and os.path.realpath(fs.cgroup_root) != HOST_CGROUP_ROOT:
        return None
    return runner


def split(cap: float) -> tuple[float, float]:
    """(build work's cores while a builder is busy, the builders' cores) of a night's `max_cores`.
    Half each, but build work never gets less than BUILD_FLOOR (below 1 core the builders get the rest,
    possibly 0); the two always add up to `cap`."""
    build = min(cap, max(cap * 0.5, BUILD_FLOOR))
    return build, round(cap - build, 6)


def share(budget: float, n: int) -> float:
    """Each of `n` builders' `--cpus`: an even split of `budget`, rounded down to 0.01 (docker's step)
    and never below 0.01 (a budget of 0 still leaves each builder that much)."""
    return max(int(budget / n * 100 + 1e-6) / 100, 0.01)


def _spawn_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="quiet-docker", daemon=True).start()


class QuietDocker:
    """The docker part runs in a worker thread (`spawn`): `step` only starts it, so neither the event loop
    nor the memory guard's tick ever waits for docker. The worker holds `_lock` except while a docker
    command runs, so `status` and `step` are never blocked for long."""

    def __init__(
        self,
        fs: HostFS,
        clock: Callable[[], float],
        state_dir: str,
        audit: Callable[[dict], None],
        names: Callable[[], list[str]],  # running container names, never blocking (memguard's cached list)
        runner: Callable[[list[str]], tuple[int, str]] | None = run_docker,
        present: Callable[[], bool] = lambda: shutil.which("docker") is not None,
        spawn: Callable[[Callable[[], None]], None] = _spawn_thread,
    ):
        self.fs, self.clock, self.audit, self.names, self.present = fs, clock, audit, names, present
        self.runner, self.spawn = trusted_docker(fs, runner), spawn
        self.marker = os.path.join(state_dir, "quiet-docker.json")
        self.capped: dict[str, dict] = self._load()  # name -> {id, prev, cpus}: to be undone
        self.ids: dict[str, tuple[str, float]] = {}  # name -> (container id, --cpus before us), this night
        self.would: dict[str, float] = {}  # enforce off: name -> the --cpus it would get
        self._would_next: dict[str, float] = {}
        self._usage: dict[str, tuple[int, float]] = {}  # id -> (usage_usec, at)
        self._busy_at: float | None = None
        self._undo_at: float | None = None
        self._bad_update: dict[str, float] = {}  # name -> retry at: `docker update` failed (not applied)
        self._bad_inspect: dict[str, float] = {}  # name -> retry at: `docker inspect` failed
        self._lock = threading.Lock()
        self._running = False
        self._deadline = 0.0  # time.monotonic()
        self._enforce = False
        self._pending: list[dict] = []  # audit lines of the worker, written by `step` (under _lock)
        self.budget: float | None = None
        self.warning: str | None = None
        self.note: str | None = None

    # ---- driving ---------------------------------------------------------------------------------

    def step(self, budget: float | None, enforce: bool) -> bool:
        """`budget`: the cores the builders share now (a night is active and `[quiet] docker` is on), or
        None (undo). Starts the worker unless one still runs (a slow docker); never waits for docker.
        True while a builder is busy (build-work.slice then keeps max_cores - budget)."""
        with self._lock:
            self.budget, self._enforce = budget, enforce  # the worker re-reads these before each command
            start, self._running = not self._running, True
        if start:
            try:
                self.spawn(lambda: self._work(budget, enforce))  # outside the lock: inline takes it again
            except Exception as e:  # noqa: BLE001 - e.g. "can't start new thread" under memory thrash
                log.warning("quiet docker worker not started: %s", e)
                with self._lock:
                    self._running = False
        with self._lock:
            busy = self._is_busy()
        self.drain()
        return busy

    def drain(self) -> None:
        """Write the worker's queued audit lines. Only ever called on the loop (from `step` and at daemon
        stop), so the audit log keeps one writer and no line picks up a REST client."""
        with self._lock:
            lines, self._pending = self._pending, []
        for line in lines:
            self.audit(line)

    def status(self, enabled: bool) -> dict:
        with self._lock:
            failing = sorted({*self._bad_update, *self._bad_inspect})
            warning = self.warning or (
                f"docker could not cap {', '.join(failing)}: not capped, retrying every {BACKOFF_S:g} s"
                if failing
                else None
            )
            return {
                "enabled": enabled,
                "warning": warning,
                "budget_cores": self.budget,
                "busy": self._is_busy(),
                "builders": [
                    {"name": n, "cpus": c["cpus"], "applied": n not in self._bad_update}
                    for n, c in sorted(self.capped.items())
                ]
                + [{"name": n, "cpus": c, "applied": False} for n, c in sorted(self.would.items())],
                "note": self.note,
                "uncapped": UNCAPPED if enabled else [],
            }

    # ---- the worker ------------------------------------------------------------------------------

    def _work(self, budget: float | None, enforce: bool) -> None:
        with self._lock:
            try:
                self._deadline = time.monotonic() + WORK_BUDGET_S
                self._would_next = {}
                self._work_locked(budget, enforce)
            except Exception:  # noqa: BLE001 - the worker never dies with the flag set
                log.exception("quiet docker step failed")
            finally:
                self.would, self._running = self._would_next, False

    def _work_locked(self, budget: float | None, enforce: bool) -> None:
        now = self.clock()
        if budget is None:
            self.warning, self._busy_at, self.ids, self._usage = None, None, {}, {}
            self._bad_inspect = {}
            if self.capped:
                self._undo()
            if not self.capped:
                self._bad_update = {}
            return
        if not self.present():
            self.warning = "docker not found: docker builds are not capped"
            return
        if self.runner is None:
            self.warning = "no docker runner (injected cgroup root): docker builds are not capped"
            return
        self.warning = None
        if not enforce and self.capped:  # the flag went off during a night: undo (always allowed)
            self._undo()
        builders = sorted(n for n in self.names() if n.startswith(BUILDER_PREFIX) and NAME.match(n))
        self._resolve(builders, now)
        known = [n for n in builders if n in self.ids]
        for name in known:
            if self.budget != budget:
                break  # a newer step changed the budget: the next run decides again
            self._cap(name, share(budget, len(known)), self._enforce, now)
        self._busy(known)

    def _is_busy(self) -> bool:
        return self._busy_at is not None and self.clock() - self._busy_at < BUSY_HOLD_S

    # ---- internals -------------------------------------------------------------------------------

    def _run(self, argv: list[str]) -> tuple[int, str]:
        """One docker command with `_lock` released meanwhile; none is started after the worker's budget."""
        if time.monotonic() > self._deadline:
            return 124, ""
        self._lock.release()
        try:
            return self.runner(argv)
        except Exception:  # an injected runner must never stop the tick
            log.exception("quiet: %s failed", " ".join(argv[:3]))
            return 127, ""
        finally:
            self._lock.acquire()

    def _inspect(self, name: str) -> tuple[str, float] | None:
        rc, out = self._run(["docker", "inspect", "-f", "{{.Id}} {{.HostConfig.NanoCpus}}", name])
        parts = out.split() if rc == 0 else []
        if len(parts) != 2 or not _ID.match(parts[0]) or not parts[1].isdigit():
            self.note = f"docker inspect {name}: exit {rc}"
            return None
        return parts[0], int(parts[1]) / 1e9

    def _resolve(self, builders: list[str], now: float) -> None:
        """Name to id, every step: a builder deleted and recreated under its name is a new builder."""
        for name in builders:
            if now < self._bad_inspect.get(name, 0.0):
                continue  # backing off: the id we know stays
            info = self._inspect(name)
            if info is None:
                if name not in self._bad_inspect:  # one audit line per failure episode
                    self._say("failed", name, self.note or f"docker inspect {name} failed")
                self._bad_inspect[name] = now + BACKOFF_S
                continue
            self._bad_inspect.pop(name, None)
            if name in self.ids and self.ids[name][0] != info[0]:
                self._usage.pop(self.ids.pop(name)[0], None)
                self._bad_update.pop(name, None)
            self._forget_stale(name, info[0])
            self.ids.setdefault(name, info)

    def _forget_stale(self, name: str, cid: str) -> None:
        """Drop the marker entry of an old container of this name: nothing to undo on one that is gone."""
        held = self.capped.get(name)
        if held is None or held["id"] == cid:
            return
        self.capped.pop(name)
        self._bad_update.pop(name, None)
        if err := self._persist():
            self.note = f"cannot persist {self.marker}: {err}"
        self._say("dropped", name, f"{name} was recreated: the old container's cap is dropped, no undo")

    def _cap(self, name: str, cpus: float, enforce: bool, now: float) -> None:
        cid, before = self.ids[name]
        held = self.capped.get(name)
        retry = self._bad_update.get(name)
        if held and held["cpus"] == cpus and retry is None:
            return
        prev = held["prev"] if held else before
        if not held and 0 < prev <= cpus:
            return  # someone else's tighter limit stays as it is
        if not enforce:
            self._would_next[name] = cpus
            return
        if retry is not None and now < retry:
            return  # a failed update is tried again after the backoff, not on every tick
        if self.budget is None or not self._enforce:
            return  # the night ended or enforce went off since this run began: no new cap
        if not (held and held["cpus"] == cpus):  # a retry needs no new marker
            self.capped[name] = {"id": cid, "prev": prev, "cpus": cpus}
            if err := self._persist():  # the marker first: a restart must find what to undo
                if held:
                    self.capped[name] = held
                else:
                    self.capped.pop(name)
                self.note = f"refused: cannot persist {self.marker}: {err}"
                self._say("refused", name, self.note)
                return
        rc, _ = self._run(["docker", "update", "--cpus", f"{cpus:g}", cid])  # by id, not by name
        if rc != 0:
            self.note = f"docker update --cpus {cpus:g} {name}: exit {rc}"
            self._bad_update[name] = now + BACKOFF_S  # not applied; the marker stays: the undo restores
            if retry is None:  # one audit line per failure episode
                self._say("failed", name, self.note)
            return
        self._bad_update.pop(name, None)
        self.note = None
        self._say("applied", name, f"quiet hours: {name} capped at {cpus:g} cores (was {self._cpus(prev)})")

    def _undo(self) -> None:
        now = self.clock()
        if self._undo_at is not None and now - self._undo_at < RETRY_S:
            return
        failed = []
        for name, held in sorted(self.capped.items()):
            if (info := self._inspect(name)) and info[0] != held["id"]:
                self.capped.pop(name)  # recreated since: the container we capped is gone
                self._bad_update.pop(name, None)
                self._say(
                    "dropped", name, f"{name} was recreated: the old container's cap is dropped, no undo"
                )
                continue
            value = f"{held['prev']:g}" if held["prev"] > 0 else str(self.fs.cpu_count)
            rc, out = self._run(["docker", "update", "--cpus", value, held["id"]])  # by id, never by name
            if rc == 0 or self._gone(held["id"]):
                self.capped.pop(name)
                self._bad_update.pop(name, None)
                self._say("rollback", name, f"quiet hours over: {name} back to {self._cpus(held['prev'])}")
            else:
                failed.append(f"docker update --cpus {value} {name}: exit {rc}")
        self._undo_at = now if failed else None
        self.note = "undo incomplete: " + "; ".join(failed) if failed else None
        if err := self._persist():
            self.note = f"undo done but {self.marker} stays: {err}"

    def _gone(self, cid: str) -> bool:
        """Docker answers and lists no container of that id (also stopped ones): nothing is left to undo."""
        rc, out = self._run(["docker", "ps", "-a", "--filter", f"id={cid}", "--format", "{{.ID}}"])
        return rc == 0 and not out.split()

    def _busy(self, builders: list[str]) -> None:
        now = self.clock()
        for name in builders:
            cid = self.ids[name][0]
            usec = self._usage_usec(cid)
            if usec is None:
                continue
            last = self._usage.get(cid)
            self._usage[cid] = (usec, now)
            if last and now > last[1] and (usec - last[0]) / 1e6 / (now - last[1]) > BUSY_CORES:
                self._busy_at = now

    def _usage_usec(self, cid: str) -> int | None:
        for path in (f"system.slice/docker-{cid}.scope", f"docker/{cid}"):  # systemd or cgroupfs driver
            text = self.fs.cgroup(path, "cpu.stat")
            for line in (text or "").splitlines():
                key, _, value = line.partition(" ")
                if key == "usage_usec" and value.strip().isdigit():
                    return int(value)
        return None

    @staticmethod
    def _cpus(v: float) -> str:
        return f"{v:g} cores" if v > 0 else "no limit"

    def _say(self, result: str, name: str, reason: str) -> None:
        log.info("quiet: %s", reason)
        line = {"ts": iso(self.clock()), "op": "quiet_docker", "principal": "system", "source": "quiet"}
        self._pending.append({**line, "result": result, "reason": reason, "container": name})

    def _load(self) -> dict[str, dict]:
        try:
            with open(self.marker) as f:
                raw = json.load(f).get("capped")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError) as e:
            log.warning("quiet: ignoring unreadable %s: %s", self.marker, e)
            return {}
        out = {}
        for name, c in raw.items() if isinstance(raw, dict) else ():
            try:
                cid = str(c["id"])
                if NAME.match(name) and name.startswith(BUILDER_PREFIX) and _ID.match(cid):
                    out[name] = {"id": cid, "prev": float(c["prev"]), "cpus": float(c["cpus"])}
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _persist(self) -> str | None:
        try:
            if self.capped:
                os.makedirs(os.path.dirname(self.marker), exist_ok=True)
                atomic_write_text(self.marker, json.dumps({"capped": self.capped}))
            elif os.path.exists(self.marker):
                os.unlink(self.marker)
        except OSError as e:
            return e.strerror or str(e)
        return None
