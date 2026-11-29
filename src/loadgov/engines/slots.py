"""Heavy and compile slot arbiter, interoperable with the legacy flock protocol.

Two slots, each a lock file plus a holder file under `HostFS.lock_root`. The daemon arbitrates among
its own clients with a FIFO queue. A legacy holder (a bash process with the lock on an fd) is never
broken: the slot then counts as held (`source: legacy`) and acquisition waits.

With `enforce` off the daemon never opens the real lock files for locking and never writes holder
files; it only logs `WOULD flock ...` events. With `enforce` on, the lock of a client holder lives with
the client, like the legacy protocol (the gate shell holds fd 9): the daemon only probes that the real
lock is free before granting, and `loadctl slot acquire --fd N` takes `flock` on the inherited
descriptor and writes the legacy holder line. The daemon keeps no flock for client holders, so a daemon
crash never frees a lock whose gate is still running. Only daemon-owned holds (owner hold, drain)
are flocked by the daemon itself and end with it.

A loadgov holder is bound to a holder ref: a pid (plus start time) until `loadctl run` registers its job,
then the job scope (`bind_scope`): the slot stays held while the scope's `cgroup.procs` is non-empty, even
after `loadctl run` itself died, and is released on explicit release or on the first tick after the ref is
gone. A dropped client connection never releases it (ADR-0001).

A slot may be wider than 1 (`width`: the compile slot's day width, ILM-55, and the heavy slot's, ILM-58): it
then has up to `width` holders, each on a seat. Seat 0 is the slot's own lock file (the one legacy scripts
take); seat n > 0 has a lock file of its own (`<stem>-<n+1>.lock` and `.holder`), which only `loadctl run`
opens (`any_seat`). A width that drops never stops a holder: no new one is granted until the slot has fewer
holders than its width.

The image lane (ILM-60, `[image] separate_slot`): image jobs (`kind` image) have a queue of their own and at
most 1 image holder, but no lock files of their own: they take seats of the heavy slot, so seat 0 (the legacy
heavy lock) is theirs when they run alone and a raw-lock user still sees them. The slot then has room for its
width plus one image job (`_cap`); the back-off, which makes the width 1, leaves no room beside a running job
in either direction. Both lanes have a head that waits on its own, and anything beside another job is a
second seat that passes the strict memory admission.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from loadgov.config import CompileConfig, HeavyConfig
from loadgov.engines.eta import finish_estimate, queue_starts
from loadgov.host.procfs import HostFS
from loadgov.keys import key_url
from loadgov.sample import (
    _holder_has_lock_open,
    _kernel_lockers,
    _lock_identity,
    _since_epoch,
    parse_holder,
)

log = logging.getLogger("loadgovd")

DEFAULT_COMPILE_LOCK = "host-compile-slot.lock"
SLOT_FILES = {
    "heavy": ("host-heavy-slot.lock", "host-heavy-slot.holder"),
    "compile": (DEFAULT_COMPILE_LOCK, "host-compile-slot.holder"),
}


def set_compile_lock(name: str | None = None) -> None:
    """The compile slot's lock file: `name`, else $LOADGOV_COMPILE_LOCK, else the generic default. The
    holder file is the same name with `.holder` for `.lock`."""
    name = name or os.environ.get("LOADGOV_COMPILE_LOCK") or DEFAULT_COMPILE_LOCK
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.lock", name):
        raise ValueError(f"LOADGOV_COMPILE_LOCK: {name!r} is not a plain *.lock file name")
    SLOT_FILES["compile"] = (name, name[: -len(".lock")] + ".holder")


STUCK_S = 45 * 60  # held longer than this ...
STUCK_IDLE_S = 10 * 60  # ... and without CPU progress for this long is stuck
PROGRESS_SAMPLE_S = 60  # CPU time of the holder is read this often
PROGRESS_MIN_CORES = 0.01  # less than 1 % of one core between two samples is no progress
QUEUE_STALE_S = 60  # a waiter that has not polled for this long is gone
HOLD_PROJECT, HOLD_LABEL = "home-assistant", "hold"
OWNER_ORIGIN, PROFILE_ORIGIN = "owner", "profile"
IMAGE_LANE = "image"  # the lane of image jobs in the heavy slot (ILM-60)


def read_stat(pid: int) -> str | None:
    """/proc/<pid>/stat from the real /proc (holder pids are real host pids), None when gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read()
    except OSError:
        return None


def parse_stat(text: str | None) -> tuple[str, int] | None:
    """(state, start time in ticks = field 22) of a stat line."""
    try:
        rest = (text or "").rpartition(")")[2].split()
        return rest[0], int(rest[19])
    except (IndexError, ValueError):
        return None


def parse_ppid(text: str | None) -> int | None:
    """Parent pid (field 4) of a stat line."""
    try:
        return int((text or "").rpartition(")")[2].split()[1])
    except (IndexError, ValueError):
        return None


MAX_DEPTH = 64  # ancestor levels walked for a nested request


def pid_alive(pid: int, reader=read_stat) -> bool:
    """Alive and not a zombie."""
    st = parse_stat(reader(pid))
    return st is not None and st[0] not in ("Z", "X")


@dataclass(frozen=True)
class HolderRef:
    """What a holder is bound to: a pid plus its start time (a reused pid is a different process), or,
    with `cgroup`, a job scope that lives while its `cgroup.procs` is non-empty. `procs` reads that file
    (None = the cgroup is gone or unknown); then the pid and start time decide. A scope whose
    `cgroup.procs` cannot be read counts as alive (fail safe: the slot stays held) and is read again on
    the next tick."""

    pid: int
    start: int | None = None
    cgroup: str | None = None

    def alive(self, reader=read_stat, procs=None) -> bool:
        if self.cgroup and procs is not None:
            try:
                text = procs(self.cgroup)
            except OSError:
                return True
            if text is not None:
                return bool(text.strip())
        st = parse_stat(reader(self.pid))
        if st is None or st[0] in ("Z", "X"):
            return False
        return self.start is None or st[1] == self.start


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


@dataclass
class Holder:
    project: str
    label: str
    pid: int
    since: float
    kind: str = "job"  # "job" or "hold"
    start: int | None = None  # process start time (stat field 22) when granted: guards against pid reuse
    scope: str | None = None  # job scope unit once `loadctl run` registered its job (bind_scope)
    cgroup: str | None = None
    job_pid: int | None = None
    job_start: int | None = None
    client_lock: bool = False  # the client takes the real flock itself (loadctl run, --fd)
    orphan: bool = False  # the client (`pid`) is gone but the scope lives: the event is raised once
    job_kind: str | None = None  # kind of the job (impl, gate, ...) when the client said so
    key: str | None = None  # issue key the client passed; never derived
    job_since: float | None = None  # registration time of the bound job (jobs[].since); None until bound
    seat: int = 0  # 0 = the slot's own lock file; seat n > 0 = `<lock stem>-<n+1>.lock` (a wider slot)
    peak_mb: float | None = (
        None  # the expected peak the holder was admitted with (memory admission), else None
    )

    @property
    def ref(self) -> HolderRef:
        if self.scope and self.cgroup and self.job_pid:
            return HolderRef(self.job_pid, self.job_start, self.cgroup)
        return HolderRef(self.pid, self.start)

    def line(self) -> str:
        return f"{self.project} {self.label} pid={self.pid} since={_stamp(self.since)}"


@dataclass
class Waiter:
    project: str
    label: str
    pid: int
    seen: float
    deadline: float | None = None
    client_lock: bool = False
    since: float = 0.0  # first request time (`seen` is the last poll)
    kind: str | None = None
    key: str | None = None
    mem_noted: bool = False  # the memory wait is audited once per blocked period (reset when it fits)
    slice_noted: bool = False  # the same for the slice-headroom wait
    mem_since: float | None = None  # when the current memory wait (host or slice) began
    any_seat: bool = False  # the client opens the granted lock path itself (loadctl run): any seat will do
    peak_mb: float | None = None  # the expected peak of the last admission check (kept on the holder)
    admitted: tuple[str, str] | None = None  # (audit op, reason) when idle escape or timeout admitted it


@dataclass
class Progress:
    """CPU progress of the current holder: a few numbers, no history. `key` names what is watched, so a new
    holder starts a new observation; `progress_t` starts at the first reading."""

    key: tuple
    at: float  # last attempt to read
    cpu_t: float | None = None  # time of the last good reading
    cpu: float | None = None  # CPU seconds then
    progress_t: float | None = None  # last time at least PROGRESS_MIN_CORES were used between two readings
    known: bool = False  # the last attempt could read the data


@dataclass
class Nested:
    """A re-entrant grant: bookkeeping only, no flock and no holder line. Not saved across a restart."""

    project: str
    label: str
    pid: int
    start: int | None
    since: float
    seat: int = 0  # the seat of the holder it is nested under


@dataclass
class Slot:
    name: str
    lock: str
    holder_file: str
    holders: list[Holder] = field(default_factory=list)  # in grant order; more than one only when wider
    fd: int | None = None  # the daemon's own flock, for daemon-owned holds only
    queue: list[Waiter] = field(default_factory=list)
    nested: list[Nested] = field(default_factory=list)  # grants to descendants of the current holders
    progress: dict[int, Progress] = field(default_factory=dict)  # seat -> CPU progress of its holder
    hold: dict | None = None  # {reason, since, origin}
    legacy: dict | None = None  # {line, pid, since} when someone loadgov did not grant holds the lock
    mem_block: dict | None = None  # the head waiter held back for memory (memory admission), else None
    image_block: dict | None = None  # the same for the head of the image lane (ILM-60)

    @property
    def holder(self) -> Holder | None:
        """The first (oldest) holder; the only one of a 1-wide slot."""
        return self.holders[0] if self.holders else None

    def holder_of(self, pid: int) -> Holder | None:
        """The job holder granted to `pid`."""
        return next((h for h in self.holders if h.kind == "job" and h.pid == pid), None)

    def seat_files(self, seat: int) -> tuple[str, str]:
        """(lock, holder file) of a seat: seat 0 is the slot's own pair, seat n `<stem>-<n+1>.lock` and
        `.holder`."""
        if seat == 0:
            return self.lock, self.holder_file
        stem = self.lock.removesuffix(".lock")
        return f"{stem}-{seat + 1}.lock", f"{stem}-{seat + 1}.holder"


class SlotManager:
    def __init__(self, fs: HostFS, clock=time.time, enforce: bool = False, self_pid: int | None = None,
                 stat_reader=read_stat, scope_reader=None):  # fmt: skip
        self.fs, self.clock, self.enforce, self.stat_reader = fs, clock, enforce, stat_reader
        self.scope_reader = scope_reader or fs.scope_procs
        self.self_pid = os.getpid() if self_pid is None else self_pid
        self.slots = {n: Slot(n, *files) for n, files in SLOT_FILES.items()}
        self.events: list[dict] = []
        # watched-holder key -> Docker CPU seconds attributed to its jobs (UsageMeter); set by the daemon
        self.docker_cpu: Callable[[tuple], float] | None = None
        # (project, kind) -> median duration of finished jobs in seconds, None when unknown; set by the daemon
        self.expected_s: Callable[[str, str], float | None] = lambda project, kind: None
        self.url_template = ""  # [keys] url
        # memory admission (docs/protocol.md "Compile memory admission", "Heavy slot width"); daemon-wired
        self.compile_cfg = CompileConfig()
        self.heavy_cfg = HeavyConfig()
        # (project, label, history, percentile) -> the learned peak in MB, None when unknown; per slot
        self.expected_peak: Callable[[str, str, int, int], float | None] = lambda p, label, h, q: None
        self.heavy_peak: Callable[[str, str, int, int], float | None] = lambda p, label, h, q: None
        self.memory: Callable[[], tuple[int, int, int] | None] = lambda: None  # (avail, total, low floor) MB
        # does build work run that is not the waiter's own ancestry (its gate or impl job)? arg: waiter pid
        self.work_running: Callable[[int], bool] = lambda pid: False
        # the project's slice caps for the slice-headroom check: [{unit, cap_mb, usage_mb}] of its slice and
        # every capped dash-prefix parent, [] when no cap applies; wired by the daemon (backstop)
        self.slice_caps: Callable[[str], list[dict]] = lambda project: []
        # how many holders a slot may have now ([compile] / [heavy] day_width in its window, the back-off
        # cap); daemon-wired
        self.width: Callable[[str], int] = lambda name: 1
        # ILM-60: `[image] separate_slot` is on / the slot back-off is active; daemon-wired
        self.image_lane: Callable[[], bool] = lambda: False
        self.backoff: Callable[[], bool] = lambda: False

    # ---- events ----------------------------------------------------------------------------------

    def _ev(self, op, result, reason, s, principal="system", project=None, pid=None, before=None, after=None,
            **request) -> None:  # fmt: skip
        req = {k: v for k, v in request.items() if v is not None}  # an absent key stays out of the audit line
        self.events.append(
            {"op": op, "principal": principal, "result": result, "reason": reason, "project": project,
             "pid": pid, "before": before, "after": after, "request": {"slot": s.name, **req}}
        )  # fmt: skip

    def drain_events(self) -> list[dict]:
        ev, self.events = self.events, []
        return ev

    # ---- the real lock ---------------------------------------------------------------------------

    def _detect_legacy(self, s: Slot) -> dict | None:
        """Read-only: a live kernel locker, or the holder line's pid alive with the lock file open."""
        ident = _lock_identity(self.fs, s.lock)
        if ident is None:
            return None
        lockers = [p for p in _kernel_lockers(self.fs, ident) if p != self.self_pid]
        line = (self.fs.read_lock_file(s.holder_file) or "").strip()
        parsed = parse_holder(line) if line else None
        named = bool(
            parsed
            and parsed["pid"] != self.self_pid
            and (parsed["pid"] in lockers or _holder_has_lock_open(self.fs, parsed["pid"], ident))
        )
        if not lockers and not named:
            return None
        return {
            "line": line if named else None,
            "pid": parsed["pid"] if named else None,
            "since": _since_epoch(parsed["since"]) if named else None,
        }

    def _open_lock(self, lock: str) -> int:
        return os.open(self.fs.lock_path(lock), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)

    def _probe(self, lock: str) -> bool:
        """True when nobody holds the real lock file `lock` right now (taken and dropped at once)."""
        fd = self._open_lock(lock)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(fd)  # closing the descriptor drops the flock
        return True

    def _lock(self, s: Slot) -> bool:
        """Daemon-owned hold: take the real lock and keep it. False when somebody else holds it."""
        fd = self._open_lock(s.lock)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:
            os.close(fd)
            raise
        s.fd = fd
        return True

    def _unlock(self, s: Slot) -> None:
        if s.fd is not None:
            os.close(s.fd)
            s.fd = None

    def _take(self, s: Slot, h: Holder) -> bool:
        """Grant holder `h` (or log what would happen). False: not grantable now.

        A job holder's real lock is taken by its client; here the daemon only checks it is free. A hold
        is the daemon's own: it flocks the lock file and writes the holder line itself."""
        lock, holder_file = s.seat_files(h.seat)
        path = self.fs.lock_path(lock)
        # `enforce` governs what the daemon does itself (holds). A client that takes the real flock itself
        # replaces a legacy lock user, so it always does, in either mode.
        real = self.enforce if h.kind == "hold" else (self.enforce or h.client_lock)
        if not real:
            hpath = self.fs.lock_path(holder_file)
            self._ev(
                "slot_lock", "would", f"WOULD flock {path}; WOULD write {hpath}: {h.line()}",
                s, project=h.project, pid=h.pid,
            )  # fmt: skip
            log.info("WOULD flock %s for %s", path, h.line())
            return True
        try:
            if h.kind == "hold":
                if not self._lock(s):
                    s.legacy = {"line": None, "pid": None, "since": None}  # held, holder unknown
                    return False
                with open(self.fs.lock_path(s.holder_file), "w") as f:
                    f.write(h.line() + "\n")
            elif not self._probe(lock):
                if h.seat == 0:  # a seat > 0 lock is loadgov's own: busy there is no legacy holder
                    s.legacy = {"line": None, "pid": None, "since": None}
                return False
        except OSError as e:
            self._unlock(s)
            log.error("slot %s: cannot lock %s: %s", s.name, path, e)
            self._ev("slot_lock", "error", f"cannot lock {path}: {e}", s, project=h.project, pid=h.pid)
            return False
        return True

    # ---- state machine ---------------------------------------------------------------------------

    def _advance(self, s: Slot) -> None:
        """Hand out what is free: a pending hold takes the slot once it has no holder, else the head of the
        queue takes a free seat while the slot has fewer holders than its width (one grant per call). Never
        preempts: when the width drops, every holder finishes normally and the next grant waits for room.
        With the image lane on, the head of each lane is looked at on its own (the heavy lane first, one
        grant per call): a head held back for memory does not hold back the other lane."""
        s.mem_block = s.image_block = None
        if any(h.kind == "hold" for h in s.holders):
            return
        if not any(h.seat == 0 for h in s.holders):  # the slot's own lock is not ours: a legacy holder?
            s.legacy = self._detect_legacy(s)
            if s.legacy is not None:
                return
        now = self.clock()
        if s.hold is not None:
            if s.holders:
                return  # the hold takes the slot once every job holder has ended
            h = Holder(HOLD_PROJECT, HOLD_LABEL, self.self_pid, now, "hold", self._start(self.self_pid))
            if self._take(s, h):
                s.holders.append(h)
                self._ev(
                    "hold", "granted", f"slot held: {s.hold['reason']}", s, self._who(s.hold), after=h.line()
                )
            return
        if s.name == "compile" and self.image_lane() and self.backoff() and self._image_running():
            return  # ILM-60: under back-off no compile starts beside a running image-lane job
        width = max(1, self.width(s.name))
        granted = False
        heads = {}
        for lane in self._lanes(s):
            q = [w for w in s.queue if self._lane(s, w) == lane]
            if q:
                heads[lane] = q[0]
        # the head that has waited longer is looked at first (a stream of gates cannot starve the image
        # head); equal: the slot's own lane
        for lane in sorted(heads, key=lambda ln: heads[ln].since):
            if granted:
                continue
            w = heads[lane]
            if not self._room(s, lane, width):
                continue
            used = {h.seat for h in s.holders}
            seats = [i for i in range(self._cap(s, width)) if i not in used]
            if not w.any_seat and (self.enforce or w.client_lock):
                seats = [i for i in seats if i == 0]  # a `--fd` client can only lock the slot's own file
            if not seats:
                continue  # FIFO: the head waits for its seat and so does everyone behind it in its lane
            block = self._memory_block(s, w)
            if block:
                if lane == IMAGE_LANE:
                    s.image_block = block
                else:
                    s.mem_block = block
                continue  # FIFO: the head waits for memory and so does everyone behind it in its lane
            h = Holder(
                w.project, w.label, w.pid, now, "job", self._start(w.pid), client_lock=w.client_lock,
                job_kind=w.kind, key=w.key, seat=seats[0], peak_mb=w.peak_mb,
            )  # fmt: skip
            if not self._take(s, h):
                continue
            s.queue.remove(w)
            s.holders.append(h)
            granted = True
            self._ev(
                "slot_acquire", "granted", "slot granted", s, "agent", w.project, w.pid, after=h.line(),
                key=w.key,
            )  # fmt: skip
            if w.admitted:
                self._ev(
                    w.admitted[0], "granted", w.admitted[1], s, "agent", w.project, w.pid,
                    after=h.line(), key=w.key,
                )  # fmt: skip

    # ---- the image lane (ILM-60) -------------------------------------------------------------------

    def _image_running(self) -> bool:
        return any(h.kind == "job" and h.job_kind == "image" for h in self.slots["heavy"].holders)

    def _lane_on(self, s: Slot) -> bool:
        return s.name == "heavy" and bool(self.image_lane())

    def _lane(self, s: Slot, w: Waiter) -> str:
        """The lane of a waiter: image jobs have their own queue while `[image] separate_slot` is on."""
        return IMAGE_LANE if self._lane_on(s) and w.kind == "image" else s.name

    def _lanes(self, s: Slot) -> list[str]:
        return [s.name, IMAGE_LANE] if self._lane_on(s) else [s.name]

    def _is_image(self, s: Slot, h: Holder) -> bool:
        return self._lane_on(s) and h.kind == "job" and h.job_kind == "image"

    def _cap(self, s: Slot, width: int) -> int:
        """How many holders the slot may have in all: its width, plus the image lane's one while no slot
        back-off is active (the back-off leaves no room beside a running job, whichever lane starts)."""
        return width + (1 if self._lane_on(s) and not self.backoff() else 0)

    def _room(self, s: Slot, lane: str, width: int) -> bool:
        """Does a waiter of `lane` fit now: its lane has a seat (the image lane 1, the other the width) and
        the slot has fewer holders than its cap."""
        if lane == IMAGE_LANE and self.backoff() and self._compile_jobs():
            return False  # under back-off no image job starts beside a running job of the compile slot
        images = sum(1 for h in s.holders if self._is_image(s, h))
        mine = images if lane == IMAGE_LANE else len(s.holders) - images
        limit = 1 if lane == IMAGE_LANE else width
        return mine < limit and len(s.holders) < self._cap(s, width)

    def _cfg(self, s: Slot) -> CompileConfig:
        return self.heavy_cfg if s.name == "heavy" else self.compile_cfg

    def _expected(self, s: Slot, project: str, label: str) -> float:
        """The expected peak of (project, label) in this slot: learned, else the slot's `default_peak_mb`."""
        cfg = self._cfg(s)
        learned = self.heavy_peak if s.name == "heavy" else self.expected_peak
        peak = learned(project, label, cfg.history, cfg.percentile)
        return float(cfg.default_peak_mb if peak is None else peak)

    def _growth(self, s: Slot, h: Holder) -> float:
        """What a running holder may still add: its admitted peak less its scope's `memory.current` (the
        whole peak before `loadctl run` bound a scope, or when it cannot be read), never below 0. A holder
        without a recorded peak (restored from a state file written before ILM-55 / ILM-58, or granted while
        the admission was off) gets its expected peak now (`default_peak_mb` without history), never 0."""
        if h.peak_mb is None:
            h.peak_mb = self._expected(s, h.project, h.label)
        text = self.fs.cgroup(h.cgroup, "memory.current") if h.cgroup else None
        try:
            used = int(text.strip()) / 2**20 if text else 0.0
        except ValueError:
            used = 0.0
        return max(0.0, h.peak_mb - used)

    def _running(self, s: Slot, w: Waiter | None = None) -> list[tuple[Slot, Holder]]:
        """The (slot, holder) pairs whose remaining growth is reserved for a waiter: every job holder of the
        slot. An image job (image lane on) is a second seat beside a job of the compile slot too, so for it
        the job holders of both slots count (ILM-60)."""
        out = [(s, h) for h in s.holders if h.kind == "job"]
        if w is not None and self._lane(s, w) == IMAGE_LANE:
            c = self.slots["compile"]
            out += [(c, h) for h in c.holders if h.kind == "job"]
        return out

    def _legacy_compile(self, s: Slot, w: Waiter | None) -> bool:
        """An image waiter beside a legacy holder of the compile lock (a holder the daemon knows of, not
        its job): no growth to read, so it is reserved at the compile slot's `default_peak_mb`."""
        if w is None or self._lane(s, w) != IMAGE_LANE:
            return False
        c = self.slots["compile"]
        return bool(c.legacy) and not any(h.seat == 0 for h in c.holders)

    def _compile_jobs(self) -> bool:
        """Does a job (or a legacy holder) run in the compile slot."""
        c = self.slots["compile"]
        return any(h.kind == "job" for h in c.holders) or bool(c.legacy)

    def _slice_short(self, s: Slot, project: str, peak: float, running: list) -> dict | None:
        """The slice-headroom check: None when the project's slice (and every capped dash-prefix parent) has
        room for `peak` beside what the running holders of the slot in that slice may still add, or no cap
        applies; else the tightest slice. `never`: the peak exceeds a cap itself."""
        caps = self.slice_caps(project)
        if not caps:
            return None
        units = {}  # unit -> the reserved growth of running holders inside it (same project or nested)
        for sl, h in running:
            g = self._growth(sl, h)
            for c in self.slice_caps(h.project):
                units[c["unit"]] = units.get(c["unit"], 0.0) + g
        rows = [(c["cap_mb"] - c["usage_mb"] - units.get(c["unit"], 0.0), c) for c in caps]
        free, c = min(rows, key=lambda r: r[0])
        if free >= peak:
            return None
        low_cap = min(caps, key=lambda c: c["cap_mb"])
        never = peak > low_cap["cap_mb"]
        if never:  # name the cap that can never hold it
            c = low_cap
        return {"unit": c["unit"], "cap": c["cap_mb"], "used": c["usage_mb"],
                "room": max(0, c["cap_mb"] - c["usage_mb"]), "reserved": round(units.get(c["unit"], 0.0)),
                "never": never}  # fmt: skip

    @staticmethod
    def _plus(s: Slot, reserved: float) -> str:
        what = "heavy jobs" if s.name == "heavy" else "compiles"
        return f" + {reserved:.0f} MB reserved for running {what}" if reserved >= 1 else ""

    def _memory_block(self, s: Slot, w: Waiter) -> dict | None:
        """Memory admission: why the head waiter `w` may not start now (None = admit). It needs both
        MemAvailable >= its expected peak + the memory guard's low floor (host) and room for its expected peak
        under its project's slice cap (slice: cap - memory.current, the tightest of its slice and capped
        dash-prefix parents). Both also reserve what each running holder may still add (its admitted peak
        less its scope's memory.current; for the slice only holders inside that slice). A need that can
        never be met (more than MemTotal, a peak above the cap) is admitted when no other build work runs
        (`<slot>_admitted_idle`); any wait ends after `max_memory_wait_s` (`<slot>_admitted_timeout`).

        Compile: a waiter of kind `compile` with `[compile] memory_admission` on. Heavy (ILM-58): every waiter
        with `[heavy] memory_admission` on, and, whatever the flag, every waiter that would start beside a
        running heavy job (a second seat). That one has neither the idle escape nor the timeout: it never
        has to start beside the other, it starts on its own once the running one has ended."""
        cfg, running = self._cfg(s), self._running(s, w)
        legacy = self._legacy_compile(s, w)
        if s.name == "heavy":
            strict = bool(running) or legacy
            on = cfg.memory_admission or strict
        else:
            on, strict = cfg.memory_admission and w.kind == "compile", False
        if not on:
            w.peak_mb = None
            return None
        peak = w.peak_mb = self._expected(s, w.project, w.label)
        host = None
        if (mem := self.memory()) is None and strict:  # fail closed: no second heavy job without a sample
            empty = dict.fromkeys(("needs_mb", "free_mb", "reserved_mb", "slice_cap_mb", "slice_used_mb"))
            return {"pid": w.pid, "project": w.project, "label": w.label, "peak_mb": round(peak), **empty,
                    "reason": "waiting for the first memory sample", "admission": "host"}  # fmt: skip
        if mem is not None:  # no sample yet: nothing to compare with
            avail, total, low = mem
            reserved = sum(self._growth(sl, h) for sl, h in running)
            if legacy:
                reserved += self.compile_cfg.default_peak_mb
            if avail < peak + low + reserved:
                host = {"need": peak + low, "reserved": reserved, "avail": avail, "total": total,
                        "never": peak + low > total}  # fmt: skip
        sl = self._slice_short(s, w.project, peak, running)
        if host is None and sl is None:
            w.admitted, w.mem_since, w.mem_noted, w.slice_noted = None, None, False, False
            return None
        now = self.clock()
        if w.mem_since is None and not strict:  # the timeout clock counts only a wait it can end
            w.mem_since = now
        waited = 0.0 if w.mem_since is None else now - w.mem_since
        if (
            not strict and (host is None or host["never"]) and (sl is None or sl["never"])
            and not self.work_running(w.pid)
        ):  # fmt: skip
            whys = (
                [f"needs ~{host['need']:.0f} MB, more than the {host['total']} MB of the host"]
                if host
                else []
            )
            if sl:
                whys.append(f"needs ~{peak:.0f} MB, more than the {sl['cap']} MB cap of {sl['unit']}")
            w.admitted = (f"{s.name}_admitted_idle", f"{'; '.join(whys)}; admitted, no other build work runs")
            return None
        hneed = f"needs ~{host['need']:.0f} MB{self._plus(s, host['reserved'])}" if host else ""
        sneed = f"needs ~{peak:.0f} MB{self._plus(s, sl['reserved'])}" if sl else ""
        if not strict and waited >= cfg.max_memory_wait_s:
            short = (
                f"{hneed}, {host['avail']} MB free" if host
                else f"{sneed}, {sl['room']} MB free in {sl['unit']} (cap {sl['cap']} MB)"
            )  # fmt: skip
            w.admitted = (
                f"{s.name}_admitted_timeout",
                f"{short} after {int(waited)} s (max_memory_wait_s {cfg.max_memory_wait_s}): admitted anyway",
            )
            return None
        w.admitted = None
        mins = max(1, -(-int(cfg.max_memory_wait_s - waited) // 60))
        tail = (
            "; a second heavy job starts only when it fits" if strict else f", admitted anyway in {mins} min"
        )
        block = {"pid": w.pid, "project": w.project, "label": w.label, "peak_mb": round(peak)}
        if host:
            reason = f"waiting for memory: {hneed}, {host['avail']} MB free{tail}"
            if not w.mem_noted:
                w.mem_noted = True
                self._ev(
                    f"{s.name}_wait_memory", "waiting", reason, s, "agent", w.project, w.pid, key=w.key,
                    reserved_mb=round(host["reserved"]) or None,
                )  # fmt: skip
            return {**block, "reason": reason, "admission": "host",
                    "needs_mb": round(host["need"] + host["reserved"]), "free_mb": host["avail"],
                    "reserved_mb": round(host["reserved"]), "slice_cap_mb": None,
                    "slice_used_mb": None}  # fmt: skip
        if sl["never"] and not strict:
            reason = (f"waiting for slice memory: needs ~{peak:.0f} MB, more than the {sl['cap']} MB cap of "
                      f"{sl['unit']} ({sl['used']} MB used): admitted when no other build work runs, "
                      f"else in {mins} min")  # fmt: skip
        else:
            reason = (f"waiting for slice memory: {sneed}, {sl['room']} MB free in "
                      f"{sl['unit']} (cap {sl['cap']} MB, {sl['used']} MB used){tail}")  # fmt: skip
        if not w.slice_noted:
            w.slice_noted = True
            self._ev(
                f"{s.name}_wait_slice", "waiting", reason, s, "agent", w.project, w.pid, key=w.key,
                unit=sl["unit"], cap_mb=sl["cap"], usage_mb=sl["used"], need_mb=round(peak),
                reserved_mb=sl["reserved"],
            )  # fmt: skip
        return {**block, "reason": reason, "admission": "slice", "needs_mb": round(peak) + sl["reserved"],
                "free_mb": sl["room"], "reserved_mb": sl["reserved"], "slice_cap_mb": sl["cap"],
                "slice_used_mb": sl["used"]}  # fmt: skip

    def _block_reason(self, s: Slot, pid: int, project: str, label: str) -> dict:
        for b in (s.mem_block, s.image_block):
            if b and (b["pid"], b["project"], b["label"]) == (pid, project, label):
                return {"reason": b["reason"], "admission": b["admission"]}
        return {}

    def _start(self, pid: int) -> int | None:
        st = parse_stat(self.stat_reader(pid))
        return st[1] if st else None

    def _alive(self, pid: int) -> bool:
        return pid_alive(pid, self.stat_reader)

    # ---- CPU progress (stuck) --------------------------------------------------------------------

    def _tree_cpu(self, root: int) -> float | None:
        """CPU seconds (utime + stime, plus reaped children) of `root` and its descendants from /proc."""
        procs: dict[int, tuple[int, int]] = {}
        try:
            pids = list(self.fs.pids())
        except OSError:
            return None
        for pid in pids:
            try:
                rest = self.fs.proc(f"{pid}/stat").rpartition(")")[2].split()
                procs[pid] = (int(rest[1]), sum(int(x) for x in rest[11:15]))
            except (OSError, ValueError, IndexError):
                continue  # gone between the listing and the read
        if root not in procs:
            return None
        kids: dict[int, list[int]] = {}
        for pid, (ppid, _) in procs.items():
            kids.setdefault(ppid, []).append(pid)
        total, todo, seen = 0, [root], set()
        while todo:
            pid = todo.pop()
            if pid not in seen:
                seen.add(pid)
                total += procs[pid][1]
                todo.extend(kids.get(pid, ()))
        return total / self.fs.clk_tck

    def _scope_cpu(self, cgroup: str) -> float | None:
        text = self.fs.cgroup(cgroup, "cpu.stat")
        for line in (text or "").splitlines():
            if line.startswith("usage_usec "):
                try:
                    return int(line.split()[1]) / 1e6
                except (IndexError, ValueError):
                    return None
        return None

    @staticmethod
    def _watch_keys(s: Slot) -> dict[int, tuple]:
        """What is watched for CPU progress, per seat: a job holder's scope when it has one, else its pid's
        process tree; seat 0 without a holder of ours watches a legacy holder named by its holder line. An
        owner hold is not watched."""
        out = {}
        for h in s.holders:
            if h.kind == "job":
                out[h.seat] = (
                    ("scope", h.cgroup, h.scope) if h.scope and h.cgroup else ("pid", h.pid, h.start)
                )
        if not s.holders and s.legacy and s.legacy.get("pid"):
            out[0] = ("legacy", s.legacy["pid"], s.legacy.get("since"))
        return out

    def _watch_key(self, s: Slot) -> tuple | None:
        """The watch key of the first holder (or the legacy holder)."""
        keys = self._watch_keys(s)
        h = s.holder
        return keys.get(h.seat if h else 0)

    def _read_cpu(self, key: tuple) -> float | None:
        base = self._scope_cpu(key[1]) if key[0] == "scope" else self._tree_cpu(key[1])
        if base is None:
            return None
        return base + (self.docker_cpu(key) if self.docker_cpu else 0.0)  # Docker CPU the jobs caused

    def _sample_progress(self, s: Slot, now: float) -> None:
        keys = self._watch_keys(s)
        s.progress = {seat: p for seat, p in s.progress.items() if seat in keys}
        for seat, key in keys.items():
            p = s.progress.get(seat)
            if p is not None and p.key != key:
                p = None  # another holder: a new observation
            if p is not None and now - p.at < PROGRESS_SAMPLE_S:
                continue
            cpu = self._read_cpu(key)
            if p is None:
                p = s.progress[seat] = Progress(key, now)
            p.at, p.known = now, cpu is not None
            if cpu is None:
                continue  # unreadable: unknown, never stuck; the last good reading stays the baseline
            if p.cpu is None:
                p.progress_t = now  # the observation starts here
            elif cpu < p.cpu or (cpu - p.cpu) / max(now - p.cpu_t, 1e-9) >= PROGRESS_MIN_CORES:
                p.progress_t = now  # a falling total means processes came and went: that is activity
            p.cpu, p.cpu_t = cpu, now

    def _nested_alive(self, n: Nested) -> bool:
        st = parse_stat(self.stat_reader(n.pid))
        return st is not None and st[0] not in ("Z", "X") and (n.start is None or st[1] == n.start)

    def _in_scope(self, pid: int, cgroup: str) -> bool:
        try:
            for line in self.fs.proc(f"{pid}/cgroup").splitlines():
                if line.startswith("0::"):
                    path = line[3:]
                    return path == cgroup or path.startswith(cgroup.rstrip("/") + "/")
        except OSError:
            pass
        return False

    def ancestry(self, pid: int) -> list[int]:
        """`pid` and its parents upwards (64 levels at most, stopping at init or a gone process)."""
        out, cur = [], pid
        for _ in range(MAX_DEPTH):
            if cur <= 1 or cur in out:
                break
            text = self.stat_reader(cur)
            if parse_stat(text) is None:
                break
            out.append(cur)
            nxt = parse_ppid(text)
            if nxt is None:
                break
            cur = nxt
        return out

    def _ancestor_holder(self, h: Holder, pids: list[int | None]) -> str | None:
        """How a request from `pids` (the claimed pid and the socket peer) descends from the holder `h`,
        else None. Each ancestor counts as the holder only with the same start time (a reused pid is a
        different process); a scope holder also counts every process inside its cgroup."""
        known = [(h.pid, h.start, "holder pid")]
        if h.job_pid:
            known.append((h.job_pid, h.job_start, "job pid"))
        for cur in dict.fromkeys(p for p in pids if p):
            for _ in range(MAX_DEPTH):
                if cur <= 1:
                    break
                text = self.stat_reader(cur)
                st = parse_stat(text)
                if st is None:
                    break
                for pid, start, what in known:
                    if cur == pid and start is not None and st[1] == start:
                        return f"{what} {pid}"
                if h.scope and h.cgroup and self._in_scope(cur, h.cgroup):
                    return f"pid {cur} in scope {h.scope}"
                nxt = parse_ppid(text)
                if nxt is None:
                    break
                cur = nxt
        return None

    @staticmethod
    def _who(hold: dict) -> str:
        return OWNER_ORIGIN if hold["origin"] == OWNER_ORIGIN else "system"

    def _release(self, s: Slot, h: Holder, reason: str, principal: str = "system") -> None:
        s.holders.remove(h)
        s.nested = [n for n in s.nested if n.seat != h.seat]  # the ended holder's bookkeeping only
        if h.kind == "hold":
            self._unlock(s)  # the holder file stays: legacy scripts never delete it either
        self._ev("slot_release", "released", reason, s, principal, h.project, h.pid, before=h.line())

    def set_enforce(self, enforce: bool) -> None:
        """Change `enforce` live. A daemon-owned hold is brought to the state a restart would give: the
        old one is dropped (its real flock closed when there was one) and the pending hold is taken again
        in the new mode, or stays pending when a legacy holder has the lock. Job holders are untouched."""
        if enforce == self.enforce:
            return
        self.enforce = enforce
        for s in self.slots.values():
            for h in [h for h in s.holders if h.kind == "hold"]:
                self._release(s, h, f"released: enforce {'on' if enforce else 'off'} (reload)")
            if s.hold:
                self._advance(s)

    def tick(self) -> bool:
        """Release holders whose ref is gone, drop dead waiters, hand out free seats."""
        now, n = self.clock(), len(self.events)
        for s in self.slots.values():
            for h in list(s.holders):
                if not h.ref.alive(self.stat_reader, self.scope_reader):
                    self._release(s, h, "released: holder exited")
                elif h.scope and not h.orphan and not self._alive(h.pid):
                    h.orphan = True  # the client died but its scope runs, so the slot stays held
                    self._ev(
                        "slot_holder_orphaned", "orphaned",
                        f"client pid {h.pid} is gone, scope {h.scope} still runs: slot stays held",
                        s, project=h.project, pid=h.pid, before=h.line(),
                    )  # fmt: skip
            s.nested = [n for n in s.nested if self._nested_alive(n)]
            for w in [w for w in s.queue if not self._alive(w.pid) or self._stale(w, now)]:
                s.queue.remove(w)
                self._ev(
                    "slot_acquire", "dropped", "waiter gone or timed out", s, "agent", w.project, w.pid,
                    key=w.key,
                )  # fmt: skip
            self._advance(s)
            self._sample_progress(s, now)
        return len(self.events) > n

    @staticmethod
    def _stale(w: Waiter, now: float) -> bool:
        return now - w.seen > QUEUE_STALE_S or (w.deadline is not None and now > w.deadline)

    # ---- operations ------------------------------------------------------------------------------

    def _granted(self, s: Slot, h: Holder, reply: dict) -> dict:
        """For a client that holds the real lock: which lock to take and which holder line to write (its
        seat's files)."""
        out = {**reply, "status": "granted", "holder": h.line()}
        if self.enforce or h.client_lock:
            lock, holder_file = s.seat_files(h.seat)
            out |= {
                "lock_path": self.fs.lock_path(lock),
                "holder_path": self.fs.lock_path(holder_file),
                "holder_line": h.line(),
            }
        return out

    def _describe(self, s: Slot) -> str:
        if s.holders:
            return ", ".join(h.line() for h in s.holders)
        if s.legacy and s.legacy["line"]:
            return s.legacy["line"]
        return "unknown"

    def _mine(self, s: Slot, pid: int, project: str, label: str) -> Holder | None:
        return next(
            (
                h
                for h in s.holders
                if h.kind == "job" and (h.pid, h.project, h.label) == (pid, project, label)
            ),
            None,
        )

    def acquire(self, name: str, project: str, label: str, pid: int, wait: bool, timeout_s=None,
                client_lock: bool = False, peer_pid: int | None = None, kind: str | None = None,
                key: str | None = None, any_seat: bool = False) -> dict:  # fmt: skip
        s, now = self.slots[name], self.clock()
        reply = {"ok": True, "slot": name, "who": f"{project} {label}"}
        if h := self._mine(s, pid, project, label):
            return self._granted(s, h, reply)
        for h in [h for h in s.holders if h.kind == "job"]:  # from below a holder: never waits (re-entrant)
            nested = {"status": "granted", "nested": True, "holder": h.line()}
            if any((n.pid, n.project, n.label, n.seat) == (pid, project, label, h.seat) for n in s.nested):
                return {**reply, **nested}
            via = self._ancestor_holder(h, [pid, peer_pid])
            if via:
                s.queue = [w for w in s.queue if (w.pid, w.project, w.label) != (pid, project, label)]
                s.nested.append(Nested(project, label, pid, self._start(pid), now, h.seat))
                self._ev(
                    "slot_acquire", "nested", f"nested under holder {h.line()} (ancestor: {via})", s,
                    "agent", project, pid, after=h.line(), key=key,
                )  # fmt: skip
                return {**reply, **nested}
        w = next((w for w in s.queue if (w.pid, w.project, w.label) == (pid, project, label)), None)
        fresh = w is None
        if w is None:
            w = Waiter(project, label, pid, now, client_lock=client_lock, since=now)
            s.queue.append(w)
            if timeout_s is not None:
                w.deadline = now + timeout_s
        w.seen = now
        w.client_lock, w.any_seat = client_lock, any_seat
        w.kind, w.key = kind or w.kind, key or w.key
        if w.deadline is not None and now > w.deadline:
            s.queue.remove(w)
            return {**reply, "status": "timeout", "holder": self._describe(s)}
        self._advance(s)
        if h := self._mine(s, pid, project, label):
            return self._granted(s, h, reply)
        if not wait:
            if fresh:
                s.queue.remove(w)
            return {**reply, "status": "busy", "holder": self._describe(s), "queue": len(s.queue),
                    **self._block_reason(s, pid, project, label)}  # fmt: skip
        if fresh:
            self._ev(
                "slot_acquire", "queued", f"queued behind {self._describe(s)}", s, "agent", project, pid,
                key=key,
            )  # fmt: skip
        return {**reply, "status": "queued", "position": self._position(s, w), "holder": self._describe(s),
                **self._block_reason(s, pid, project, label)}  # fmt: skip

    def release(self, name: str, pid: int) -> dict:
        """Release the slot a job holds for `pid` (a hold ends with `hold_off`) and leave the queue."""
        s = self.slots[name]
        released = False
        mine = [i for i, n in enumerate(s.nested) if n.pid == pid]
        if mine:  # nested grants first, the most recent one (LIFO): the real slot stays bound
            del s.nested[mine[-1]]
            return {"ok": True, "slot": name, "released": True, "nested": True}
        if h := s.holder_of(pid):
            self._release(s, h, "released: explicit release", "agent")
            released = True
        s.queue = [w for w in s.queue if w.pid != pid]
        self._advance(s)
        return {"ok": True, "slot": name, "released": released}

    def bind_scope(self, name: str, owner_pid: int, scope: str, cgroup: str, job_pid: int,
                   kind: str | None = None, key: str | None = None,
                   since: float | None = None) -> bool:  # fmt: skip
        """`loadctl run` (pid `owner_pid`) holds the slot: bind it to the job scope from now on."""
        h = self.slots[name].holder_of(owner_pid)
        if h is None:
            return False
        h.scope, h.cgroup, h.job_pid, h.job_start = scope, cgroup, job_pid, self._start(job_pid)
        h.job_kind, h.key = kind or h.job_kind, key or h.key
        h.job_since = since
        return True

    def is_nested(self, name: str, pid: int) -> bool:
        return any(n.pid == pid for n in self.slots[name].nested)

    def hold_on(self, names: list[str], reason: str, origin: str = OWNER_ORIGIN) -> None:
        for n in names:
            s = self.slots[n]
            if s.hold and s.hold["origin"] == OWNER_ORIGIN and origin != OWNER_ORIGIN:
                continue
            s.hold = {"reason": reason, "since": self.clock(), "origin": origin}
            self._ev("hold", "accepted", reason, s, self._who(s.hold))
            self._advance(s)

    def hold_off(self, names: list[str], origin: str = OWNER_ORIGIN) -> list[str]:
        """Clear the holds of this origin; a hold of the other origin stays."""
        cleared = []
        for n in names:
            s = self.slots[n]
            if s.hold is None or s.hold["origin"] != origin:
                continue
            hold, s.hold = s.hold, None
            for h in [h for h in s.holders if h.kind == "hold"]:
                self._release(s, h, "released: hold off", self._who(hold))
            self._ev("hold", "cleared", hold["reason"], s, self._who(hold))
            cleared.append(n)
            self._advance(s)
        return cleared

    def set_profile_hold(self, desired: bool) -> None:
        """The drain profile's `hold_heavy_slot`: hold the heavy slot while that profile is in force."""
        if desired and self.slots["heavy"].hold is None:
            self.hold_on(["heavy"], "profile with hold_heavy_slot (drain)", PROFILE_ORIGIN)
        elif not desired:
            self.hold_off(["heavy"], PROFILE_ORIGIN)

    def owner_hold_reason(self) -> str | None:
        reasons = [
            s.hold["reason"] for s in self.slots.values() if s.hold and s.hold["origin"] == OWNER_ORIGIN
        ]
        return reasons[0] if reasons else None

    # ---- reading and persistence -----------------------------------------------------------------

    def _idle_s(self, s: Slot, seat: int, now: float) -> int | None:
        p = s.progress.get(seat)
        return int(now - p.progress_t) if p and p.known and p.progress_t is not None else None

    @staticmethod
    def _is_stuck(held_s: int | None, idle_s: int | None) -> bool:
        return held_s is not None and held_s > STUCK_S and idle_s is not None and idle_s >= STUCK_IDLE_S

    def summary(self) -> dict:
        now, out = self.clock(), {}
        for n, s in self.slots.items():
            h, lg = s.holder, s.legacy
            if h:
                state = "held-by-hold" if h.kind == "hold" else "held"
                holder, source, since = h.line(), "loadgov", h.since
            elif lg:
                state, holder, source, since = "held", lg["line"], "legacy", lg["since"]
            else:
                state, holder, source, since = "free", None, None, None
            held_s = int(now - since) if since is not None else None
            idle_s = self._idle_s(s, h.seat if h else 0, now)
            seats = [
                {"seat": x.seat, "holder": x.line(), "key": x.key if x.kind == "job" else None,
                 "url": key_url(self.url_template, x.key) if x.kind == "job" else None,
                 "held_since": _stamp(x.since), "held_s": int(now - x.since),
                 "idle_s": self._idle_s(s, x.seat, now)}
                for x in s.holders
            ]  # fmt: skip
            out[n] = {
                "key": h.key if h and h.kind == "job" else None,
                "url": key_url(self.url_template, h.key) if h and h.kind == "job" else None,
                "waiters": self._waiters(s, now),
                "state": state,
                "holder": holder,
                "source": source,
                "queue": len(s.queue),
                "nested": len(s.nested),
                "held_since": _stamp(since) if since is not None else None,
                "held_s": held_s,
                "idle_s": idle_s,
                "stuck": self._is_stuck(held_s, idle_s)
                or any(self._is_stuck(x["held_s"], x["idle_s"]) for x in seats),
                "hold": s.hold["reason"] if s.hold else None,
                "hold_origin": s.hold["origin"] if s.hold else None,
                "memory_admission": self._cfg(s).memory_admission,
                "width": max(1, self.width(n)),
                "image_lane": self._lane_on(s),
                "holders": seats,
            }
        return out

    def _position(self, s: Slot, w: Waiter) -> int:
        """1-based place in its own lane (the whole queue while the image lane is off)."""
        lane = self._lane(s, w)
        return [x for x in s.queue if self._lane(s, x) == lane].index(w) + 1

    def _free_at(self, s: Slot, now: float, lane: str | None = None) -> float | None:
        """When a seat is expected free: now when one is, else the earliest expected finish of a holder job
        while it is not overdue, else unknown (overdue, no statistics, any hold or a legacy holder). The
        start is the bound job's registration time (the same instant as its `jobs[].eta`), the grant time
        before it is bound."""
        if s.hold:
            return None  # pending or taken: the hold gets the slot before any waiter
        if s.legacy and not any(h.seat == 0 for h in s.holders):
            return None
        width = max(1, self.width(s.name))
        mine = s.holders
        if lane is None or not self._lane_on(s):
            if len(s.holders) < width:
                return now
        else:  # a lane of the heavy slot: its own seat, and room in the slot as a whole
            mine = [h for h in s.holders if self._is_image(s, h) == (lane == IMAGE_LANE)]
            if len(mine) < (1 if lane == IMAGE_LANE else width):
                if len(s.holders) < self._cap(s, width):
                    return now
                mine = s.holders  # the slot is full: whichever ends first frees the room
        ends = []
        for h in mine:
            if h.kind != "job" or h.job_kind is None:
                return None
            eta, overdue = finish_estimate(
                h.job_since or h.since, self.expected_s(h.project, h.job_kind), now
            )
            if overdue or eta is None:
                return None
            ends.append(eta)
        return min(ends) if ends else None

    def _waiters(self, s: Slot, now: float) -> list[dict]:
        expected = [self.expected_s(w.project, w.kind) if w.kind else None for w in s.queue]
        lanes = [self._lane(s, w) for w in s.queue]
        starts: list[float | None] = [None] * len(s.queue)
        place = [0] * len(s.queue)  # 1-based place in the lane
        for lane in dict.fromkeys(lanes):
            idx = [i for i, ln in enumerate(lanes) if ln == lane]
            for n, (i, t) in enumerate(
                zip(idx, queue_starts(self._free_at(s, now, lane), [expected[i] for i in idx]), strict=True),
                1,
            ):
                starts[i], place[i] = t, n
        return [
            {
                "position": place[i],
                "lane": lanes[i],
                "project": w.project,
                "label": w.label,
                "kind": w.kind,
                "key": w.key,
                "url": key_url(self.url_template, w.key),
                "pid": w.pid,
                "queued_since": _stamp(w.since),
                "wait_s": max(0, int(now - w.since)),
                "expected_s": e,
                "eta": None if t is None else _stamp(t),
                **self._mem_fields([s.mem_block, s.image_block], w),
            }
            for i, (w, e, t) in enumerate(zip(s.queue, expected, starts, strict=True))
        ]

    @staticmethod
    def _mem_fields(blocks: list[dict | None], w: Waiter) -> dict:
        b = next(
            (x for x in blocks if x and (x["pid"], x["project"], x["label"]) == (w.pid, w.project, w.label)),
            None,
        )
        mine = b is not None
        keys = (
            "reason",
            "admission",
            "needs_mb",
            "free_mb",
            "peak_mb",
            "reserved_mb",
            "slice_cap_mb",
            "slice_used_mb",
        )
        return {k: (b[k] if mine else None) for k in keys}

    def queues(self) -> dict:
        return {
            n: [{"project": w.project, "label": w.label, "pid": w.pid} for w in s.queue]
            for n, s in self.slots.items()
        }

    def to_state(self) -> dict:
        """Job holders (`holder`: the first, as before ILM-55; `holders`: all of them) and the hold."""
        out = {}
        for n, s in self.slots.items():
            jobs = [asdict(h) for h in s.holders if h.kind == "job"]
            out[n] = {"holder": jobs[0] if jobs else None, "holders": jobs, "hold": s.hold}
        return out

    def restore(self, raw: dict) -> None:
        """Re-adopt saved holders whose ref is alive (same pid and start time); restore holds."""
        for n, saved in (raw or {}).items():
            s = self.slots.get(n)
            if s is None or not isinstance(saved, dict):
                continue
            try:
                if saved.get("hold"):
                    hd = saved["hold"]
                    s.hold = {
                        "reason": str(hd["reason"]),
                        "since": float(hd["since"]),
                        "origin": str(hd["origin"]),
                    }
                rows = saved.get("holders")
                if not isinstance(rows, list):  # a state file from before ILM-55
                    rows = [saved["holder"]] if saved.get("holder") else []
                holders = [Holder(**r) for r in rows]
            except (KeyError, TypeError, ValueError):
                log.warning("ignoring unreadable saved slot %s", n)
                continue
            for h in holders:
                if any(x.seat == h.seat for x in s.holders):
                    continue  # one holder per seat
                if not h.ref.alive(self.stat_reader, self.scope_reader):
                    self._ev(
                        "slot_release", "released", "released: holder exited (daemon was down)", s,
                        project=h.project, pid=h.pid, before=h.line(),
                    )  # fmt: skip
                    continue
                s.holders.append(h)  # the client's lock is untouched; only the bookkeeping is re-attached
                self._ev(
                    "slot_acquire", "adopted", "holder re-adopted after restart", s,
                    project=h.project, pid=h.pid, after=h.line(),
                )  # fmt: skip
        for s in self.slots.values():
            if s.hold:
                self._advance(s)  # a saved hold takes its free slot now
