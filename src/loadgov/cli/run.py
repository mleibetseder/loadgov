"""loadctl run: one job in its own systemd scope under build-work-<project>.slice.

    loadctl run --kind impl|review|gate|compile|light --project P --label L
                [--floor-mb N --on-floor kill]
                [--no-wait] -- cmd...

loadctl stays the parent of the job: the exit code passes through, SIGINT and SIGTERM are forwarded to
the scope. Order: `gate` takes the heavy slot and `compile` the compile slot first, then both wait
for headroom while holding it; `impl`, `review` and `light` only wait for headroom. A `light` job also
gets hard limits on its scope (CPUQuota, MemoryMax, MemorySwapMax=0, RuntimeMaxSec as a backstop) and
loadctl kills it after `max_runtime_s`; the values come from the daemon's `light` status.
An `image` job takes the heavy slot like a gate (`loadctl image runner` starts it in the night window).
Under `[slots] enforce` loadctl opens the lock file itself and the job inherits the descriptor, so the
flock lives as long as loadctl run or the job does and never only in the daemon. The daemon binds the
slot to the job's scope (`job_start`), so it is released when the scope empties, even if loadctl died.

Every job gets a private TMPDIR (mode 0700, TMPDIR, TMP and TEMP) that loadctl removes at the job's end,
exactly that directory and only after checking its identity (engines/jobtmp.py, ILM-63). A run nested in a
governed job (`LOADGOV_JOB` set) makes none and keeps the parent's. If loadctl dies, the daemon removes it.

Exit codes: the job's (128+n when killed by signal n), 137 after `--on-floor kill`, 3 daemon not
reachable (the job did not start), 5 daemon error, 2 usage, 1 headroom wait timed out, 75 `--no-wait` and
the host has no room or the slot is busy, 76 a light job overran its runtime or memory limit, 77 `--start-by`
passed before the job started.

A `gate` the daemon routes into the light lane (`[light] route_gates`, small history, ILM-59) runs as a
light job. When that run overruns (76) loadctl says so on stderr (`ROUTED_GATE_RETRY`) and runs the command
once more as a real gate in the heavy queue; the label is then never routed again. The exit code is the real
gate's. Routing is skipped for `--headroom level|none`, `--floor-mb`, `--start-by` and a run inside another
governed job.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from loadgov.cli import loadctl
from loadgov.cli.client import DaemonUnavailable
from loadgov.config import KINDS, LightConfig
from loadgov.engines import jobtmp

KIND_SLOT = {"gate": "heavy", "compile": "compile", "image": "heavy"}  # an image build queues like a gate
GATE_CONFIRM_S = 30.0  # a gate that already holds the slot confirms after 30 s, others use the config (60)
FLOOR_POLL_S = 2.0
LEVEL_POLL_S = 15.0  # legacy guarded polled hwmon about every 15 s
HEADROOM_MODES = ("full", "level", "none")
EXIT_FLOOR, EXIT_BUSY, EXIT_UNSTARTABLE = 137, 75, 127
EXIT_LIGHT_OVERRUN = 76
EXIT_START_BY = 77  # --start-by passed before the job could start (image runner): nothing was started
TRUSTED = (
    "systemd-run",
    "systemctl",
    "pgrep",
    "pkill",
)  # run from the system's bin, never from the job's PATH


def trusted(argv: list[str]) -> list[str]:
    """Host tools loadctl itself runs are resolved in /usr/bin and /bin, not through $PATH: under the
    image runner the environment is the submitter's allowlisted one, which must not pick the binary."""
    if argv and argv[0] in TRUSTED:
        for d in ("/usr/bin", "/bin"):
            if os.path.exists(f"{d}/{argv[0]}"):
                return [f"{d}/{argv[0]}", *argv[1:]]
    return argv


def _missed(a) -> int:
    """`--start-by` passed: nothing was launched. Reported in-process (`a.outcome`), never through an
    exit code the job could also produce."""
    if isinstance(getattr(a, "outcome", None), dict):
        a.outcome["start_by_missed"] = True
    return EXIT_START_BY


LIGHT_POLL_S = 1.0  # a light job is polled for its runtime limit and OOM kills this often
RUNTIME_BACKSTOP_GRACE_S = 30  # RuntimeMaxSec is this much later than loadctl's own kill, so loadctl wins
JVM_PATTERN = r"^[^ ]*/java .*(GradleDaemon|KotlinCompileDaemon)"  # same as legacy guarded
GATE_JOBS_BYTES_MB = 8192  # CARGO_BUILD_JOBS=3 needs GATE_JOBS=3 and at least 8 GB available


# ---- pure helpers ---------------------------------------------------------------------------------


def sanitize(text: str, limit: int = 40) -> str:
    """A fragment of a unit name: letters, digits, '_' and '.' kept, anything else becomes '-'."""
    return re.sub(r"[^A-Za-z0-9_.]+", "-", text).strip("-.")[:limit].strip("-.")


def slice_name(project: str) -> str:
    return f"build-work-{sanitize(project, 60) or 'default'}.slice"


def unit_name(kind: str, label: str, ts: str) -> str:
    return f"loadgov-{kind}-{sanitize(label) or 'job'}-{ts}"


def slice_cgroup(slice_: str) -> str:
    """The cgroup path systemd gives a slice unit: `a-b-c.slice` nests under `a.slice` and `a-b.slice`."""
    parts = slice_.removesuffix(".slice").split("-")
    return "/".join("-".join(parts[: i + 1]) + ".slice" for i in range(len(parts)))


def scope_cgroup(slice_: str, unit: str) -> str:
    """The cgroup path systemd gives a scope below its slice (see `slice_cgroup`)."""
    return f"/{slice_cgroup(slice_)}/{unit}.scope"


def light_limits(status: dict) -> dict:
    """The light lane's hard limits from the daemon's status (`light`), else the built-in defaults."""
    keys = ("cpu_quota_pct", "memory_max_mb", "max_runtime_s")
    given = status.get("light") or {}
    return {k: given.get(k, v) for k, v in asdict(LightConfig()).items() if k in keys}


def light_properties(light: dict) -> list[str]:
    """`-p` arguments of a light scope. MemorySwapMax is always 0; RuntimeMaxSec (supported on scopes since
    systemd 244) is only the backstop for loadctl's own kill at `max_runtime_s`."""
    props = (
        f"CPUQuota={light['cpu_quota_pct']}%",
        f"MemoryMax={light['memory_max_mb']}M",
        "MemorySwapMax=0",
        f"RuntimeMaxSec={light['max_runtime_s'] + RUNTIME_BACKSTOP_GRACE_S}",
    )
    return [x for p in props for x in ("-p", p)]


def systemd_run_argv(
    unit: str, slice_: str, kind: str, cmd: list[str], rustc_running: bool = False, light: dict | None = None
) -> list[str]:
    """The launcher command. Like the legacy gate wrapper: gates and compiles go to the idle io class while a
    rustc runs, everything else uses best-effort class 2 priority 7. All jobs run at nice 10. A `light` job
    adds the hard limits in `light` (see `light_limits`) as scope properties and is not started with
    `--collect`: systemd would otherwise drop the emptied scope (and its OOM record) before loadctl reads it;
    loadctl stops and resets that one unit itself (`_collect_light`). No other kind gets either."""
    io = ["ionice", "-c", "3"] if kind in KIND_SLOT and rustc_running else ["ionice", "-c", "2", "-n", "7"]
    props = light_properties(light or light_limits({})) if kind == "light" else []
    # a light scope stays until loadctl has read its result
    collect = [] if kind == "light" else ["--collect"]
    return [
        "systemd-run", "--scope", "--quiet", *collect, f"--slice={slice_}", f"--unit={unit}", *props, "--",
        "nice", "-n", "10", *io, *cmd,
    ]  # fmt: skip


def job_env(base: dict, effective: dict, kind: str, avail_mb: int, scope_unit: str) -> dict:
    """The profile env for the job, from the effective limits (the caller's own values do not win)."""
    jobs = effective["cargo_build_jobs"]
    if kind == "gate" and base.get("GATE_JOBS") == "3" and avail_mb >= GATE_JOBS_BYTES_MB and jobs >= 2:
        jobs = 3  # never above a restricted profile's 1
    return {
        **base,
        "CARGO_BUILD_JOBS": str(jobs),
        "VITEST_MAX_WORKERS": str(effective["vitest_max_workers"]),
        "GATE_SHARD_BUDGET": str(effective["gate_shard_budget"]),
        "GATE_SHARD_THREADS": base.get("GATE_SHARD_THREADS") or "2",
        "LOADGOV_JOB": scope_unit,
    }


# ---- host seams -----------------------------------------------------------------------------------


def _meminfo_avail_mb(proc_root: str = "/proc") -> int:
    with open(os.path.join(proc_root, "meminfo")) as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    raise OSError("no MemAvailable in meminfo")


def _find_cgroup(pid: int, scope_unit: str, slice_: str, proc_root: str = "/proc", sleep=time.sleep) -> str:
    """The job cgroup from /proc/<pid>/cgroup once systemd moved it into the scope, else the computed one."""
    for _ in range(30):
        try:
            with open(os.path.join(proc_root, str(pid), "cgroup")) as f:
                for line in f:
                    path = line.strip().partition("::")[2]
                    if line.startswith("0::") and path.endswith("/" + scope_unit):
                        return path
        except OSError:
            break
        sleep(0.1)
    return scope_cgroup(slice_, scope_unit.removesuffix(".scope"))


def _read_oom_kills(cgroup: str | None, root: str = "/sys/fs/cgroup") -> int | None:
    """`oom_kill` of the scope's memory.events; None when the scope is gone or unreadable."""
    if not cgroup:
        return None
    try:
        with open(os.path.join(root, cgroup.lstrip("/"), "memory.events")) as f:
            for line in f:
                key, _, val = line.partition(" ")
                if key == "oom_kill":
                    return int(val)
    except (OSError, ValueError):
        pass
    return None


def _unit_result(unit: str) -> str | None:
    """systemd's `Result` of a (stopped) scope, e.g. `oom-kill`; None when it cannot be read."""
    try:
        p = subprocess.run(
            trusted(["systemctl", "show", "--property=Result", "--value", unit]),
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    return p.stdout.strip() or None if p.returncode == 0 else None


def _rustc_running() -> bool:
    return subprocess.run(trusted(["pgrep", "-x", "rustc"]), capture_output=True).returncode == 0


def _run_quiet(argv: list[str]) -> int:
    try:
        return subprocess.run(trusted(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except OSError:
        return 127


def _spawn(argv: list[str], env: dict):
    """Start the launcher. The job inherits the caller's descriptors like the legacy `exec` did (cargo's
    jobserver pipes, the lock fd of a gate), so close_fds is off; loadctl's own descriptors (daemon
    sockets, files) are close-on-exec, and only the lock fd was made inheritable on purpose.

    The job gets its own session (like legacy guarded's setsid): a terminal Ctrl-C reaches only loadctl,
    which forwards one signal through the scope, so the job is never interrupted twice."""
    return subprocess.Popen(trusted(argv), env=env, close_fds=False, start_new_session=True)


@dataclass
class Deps:
    """Everything with a side effect on the host; tests replace these."""

    popen: Callable = None  # set below: _spawn
    run: Callable = _run_quiet  # argv -> exit code: systemctl kill, pkill
    sleep: Callable = time.sleep
    now: Callable = time.time
    avail_mb: Callable = _meminfo_avail_mb
    rustc_running: Callable = _rustc_running
    find_cgroup: Callable = _find_cgroup
    oom_kills: Callable = _read_oom_kills  # cgroup -> oom_kill count or None
    unit_result: Callable = _unit_result  # scope unit -> systemd Result ("oom-kill", "success", ...) or None
    mktmp: Callable = jobtmp.create  # (base, name) -> {"path", "dev", "ino"}; the job's private TMPDIR
    rmtmp: Callable = jobtmp.remove_mb  # (base, path, dev, ino) -> (removed_mb, None) | (None, why left)
    pid: int = field(default_factory=os.getpid)

    def __post_init__(self):
        self.popen = self.popen or _spawn


# ---- the command ----------------------------------------------------------------------------------


def add_run_parser(sub) -> None:
    r = sub.add_parser("run", help="run a job in its own systemd scope after the slot and headroom wait")
    r.add_argument("--kind", required=True, choices=KINDS)
    r.add_argument("--project", required=True)
    r.add_argument("--label", required=True)
    r.add_argument("--key", help="issue key of this work, e.g. PROJ-42 (default: $LOADGOV_KEY)")
    r.add_argument("--floor-mb", type=int, help="kill the job when MemAvailable falls below this (MB)")
    r.add_argument("--on-floor", choices=["kill"], default="kill")
    r.add_argument(
        "--headroom", choices=HEADROOM_MODES, default="full",
        help="full: 2-sample headroom wait; level: hwmon level OK on 2 samples (legacy guarded); "
        "none: slot only (legacy rustc-slot.sh)",
    )  # fmt: skip
    r.add_argument("--no-wait", action="store_true", help="exit 75 instead of waiting for slot or headroom")
    r.add_argument(
        "--start-by", type=float, help=argparse.SUPPRESS
    )  # epoch seconds: image runner, window end
    r.add_argument(
        "--no-tmpdir", action="store_true",
        help="no private TMPDIR for this job (the compat shims pass it: their environment stays as it was)",
    )  # fmt: skip
    r.add_argument("--slice", help=argparse.SUPPRESS)  # tests: a private slice instead of build-work-*
    r.add_argument("job_cmd", nargs=argparse.REMAINDER, metavar="cmd", help="-- command and arguments")


def _remaining(a, d: Deps) -> float | None:
    """Seconds left until `--start-by` (at least 1), None without it."""
    start_by = getattr(a, "start_by", None)
    return None if start_by is None else max(1.0, start_by - d.now())


def _wants_route(a, st: dict) -> bool:
    """A gate the light lane can honour as asked: the full headroom wait, no memory floor kill, no start
    deadline, and not nested in another governed job (which may hold the heavy slot for it)."""
    return (
        a.kind == "gate"
        and not getattr(a, "no_route", False)
        and a.headroom == "full"
        and a.floor_mb is None
        and not getattr(a, "start_by", None)
        and not os.environ.get("LOADGOV_JOB")
        and bool(((st.get("light") or {}).get("route") or {}).get("enabled"))
    )


def _run_routed(a, d: Deps) -> int | None:
    """Ask the daemon; when it routes the gate run it as a light job. None: not routed, run as a gate.
    A routed run that overruns is run again as a real gate (once: the daemon never routes the label again,
    and `no_route` keeps this retry out of the lane whatever it answers)."""
    r = loadctl.request(a.socket, "route", {"kind": "gate", "project": a.project, "label": a.label})
    if not r.get("ok") or not r.get("routed"):
        return None
    why = r.get("reason")
    print(f"loadctl: ROUTED_LIGHT {a.label}: gate runs in the light lane ({why})", file=sys.stderr)
    light = argparse.Namespace(**vars(a))
    light.kind, light.routed, light.light_overrun = "light", True, None
    code = run_command(light, d)
    if code != EXIT_LIGHT_OVERRUN or not light.light_overrun:
        return code
    print(
        f"loadctl: ROUTED_GATE_RETRY {a.label}: the routed run hit the light limit ({light.light_overrun}); "
        "running it again as a real gate, this label is not routed again",
        file=sys.stderr,
    )
    gate = argparse.Namespace(**vars(a))
    gate.no_route = True
    return run_command(gate, d)  # the real gate's exit code is the final one


def _release(a, slot: str | None, pid: int) -> None:
    if slot:  # when the daemon is down it releases once our pid is gone
        with contextlib.suppress(DaemonUnavailable):
            loadctl.request(a.socket, "slot_release", {"slot": slot, "pid": pid})


def _error(r: dict) -> int:
    print(f"loadctl: {r.get('error')}: {r.get('message')}", file=sys.stderr)
    return loadctl.EXIT_ERROR


def _headroom(a, d: Deps, slot: str | None) -> int:
    if a.headroom == "none":
        return 0
    if a.headroom == "level":  # legacy guarded: wait (forever) for hwmon level OK
        if a.no_wait:
            r = loadctl.request(a.socket, "status")
            if not r.get("ok"):
                return _error(r)
            if r["status"]["level"] == "OK":
                return 0
            print(f"hwmon level {r['status']['level']}: no room, not waiting", file=sys.stderr)
            return EXIT_BUSY
        ns = argparse.Namespace(socket=a.socket, max_s=float("inf"), poll=LEVEL_POLL_S, require="OK")
        return loadctl.level_wait(ns, d.sleep, out=sys.stderr)
    if a.no_wait:
        r = loadctl.request(a.socket, "headroom", {"kind": a.kind, "project": a.project})
        if not r.get("ok"):
            return _error(r)
        if r["decision"]["pass"]:
            return 0
        print(f"HEADROOM_WAIT {a.label} {loadctl.headroom_state(r)}: no room, not waiting", file=sys.stderr)
        return EXIT_BUSY
    ns = argparse.Namespace(
        socket=a.socket, kind=a.kind, project=a.project, label=a.label, poll=None,
        confirm=GATE_CONFIRM_S if a.kind in ("gate", "image") and slot else None,
        timeout=_remaining(a, d),
    )  # fmt: skip
    return loadctl.wait_headroom(ns, d.sleep, out=sys.stderr)


def _floor_avail(a, d: Deps) -> int:
    """MemAvailable from the daemon's status, straight from /proc/meminfo when the daemon is down."""
    try:
        r = loadctl.request(a.socket, "status")
        if r.get("ok"):
            return r["status"]["memory"]["avail_mb"]
    except DaemonUnavailable:
        pass
    return d.avail_mb()


def _wait_job(
    proc,
    a,
    d: Deps,
    scope_unit: str,
    light: dict | None = None,
    cgroup: str | None = None,
    outcome: dict | None = None,
) -> int:
    """Wait for the job. A light job is also polled: past `max_runtime_s` loadctl kills its scope
    (`outcome["overrun"] = "runtime"`), and `outcome["oom"]` keeps the scope's OOM kills seen so far."""
    outcome = outcome if outcome is not None else {}
    if a.floor_mb is None and light is None:
        return proc.wait()
    deadline = d.now() + light["max_runtime_s"] if light else None
    while True:
        try:
            return proc.wait(timeout=LIGHT_POLL_S if light else FLOOR_POLL_S)
        except subprocess.TimeoutExpired:
            pass
        if light:
            outcome["oom"] = max(outcome.get("oom", 0), d.oom_kills(cgroup) or 0)
            if d.now() >= deadline:
                outcome["overrun"] = "runtime"
                d.run(["systemctl", "kill", "--signal=SIGKILL", scope_unit])
                proc.wait()
                return EXIT_LIGHT_OVERRUN
        if a.floor_mb is None:
            continue
        avail = _floor_avail(a, d)
        if avail < a.floor_mb:
            print(
                f"loadctl: only {avail} MB available (floor {a.floor_mb} MB): killing {scope_unit}",
                file=sys.stderr,
            )
            # Only the job's own scope, plus the Gradle/Kotlin daemons that live outside it.
            d.run(["systemctl", "kill", "--signal=SIGKILL", scope_unit])
            d.run(["pkill", "-f", JVM_PATTERN])
            proc.wait()
            return EXIT_FLOOR


def run_command(a, deps: Deps | None = None) -> int:
    d = deps or Deps()
    cmd = a.job_cmd[1:] if a.job_cmd[:1] == ["--"] else list(a.job_cmd)
    if not cmd:
        print(
            "loadctl run: no command (use: loadctl run --kind K --project P --label L -- cmd...)",
            file=sys.stderr,
        )
        return 2
    if a.floor_mb is not None and a.floor_mb <= 0:
        print("loadctl run: --floor-mb must be > 0", file=sys.stderr)
        return 2
    key, why = loadctl.resolve_key(a)
    if why:
        print(f"loadctl run: {why}", file=sys.stderr)
        return 2
    slot = KIND_SLOT.get(a.kind)
    try:
        r = loadctl.request(a.socket, "status")
        if not r.get("ok"):
            return _error(r)
        if _wants_route(a, r["status"]) and (code := _run_routed(a, d)) is not None:
            return code
        held = False
        if slot:  # slot first, then the headroom wait while holding it
            ns = argparse.Namespace(
                socket=a.socket, slot=slot, project=a.project, label=a.label, pid=d.pid,
                wait=not a.no_wait, fd=None, open_lock=True, timeout_s=_remaining(a, d),
                kind=a.kind, key=key,
            )  # fmt: skip
            rc = loadctl.slot_acquire(ns, out=sys.stderr, sleep=d.sleep)
            if rc:
                if rc == 1 and getattr(a, "start_by", None):
                    return _missed(a)
                return EXIT_BUSY if rc == 1 else rc
            held = True
        lock_fd = ns.lock_fd if slot else None
        bound = {}
        try:
            return _run_held(a, d, cmd, slot, lock_fd, bound, key)
        finally:
            if held and not bound.get("slot"):  # a bound slot is released when the scope empties
                _release(a, slot, d.pid)
            if lock_fd is not None:
                os.close(lock_fd)
    except DaemonUnavailable as e:
        print(f"loadctl: {e}", file=sys.stderr)
        return loadctl.EXIT_UNAVAILABLE
    except KeyboardInterrupt:
        return 130


def _job_tmpdir(a, d: Deps, st: dict, unit: str, env: dict) -> dict | None:
    """The job's private TMPDIR (ILM-63): made here, announced with `job_start`, removed at the end.
    None (and `env` untouched) when the daemon has it off or does not know it (an old daemon), the
    project opted out, or this run is nested in a governed job, which keeps its parent's TMPDIR."""
    cfg = st.get("job_tmpdir") or {}
    if (
        getattr(a, "no_tmpdir", False)
        or not cfg.get("enabled")
        or a.project in cfg.get("off_projects", [])
        or os.environ.get("LOADGOV_JOB")
    ):
        return None
    try:
        tmp = d.mktmp(cfg["base"], jobtmp.job_dir_name(unit))
    except (OSError, KeyError) as e:
        print(f"loadctl: no private TMPDIR for {a.label} ({e}); the job keeps the caller's", file=sys.stderr)
        return None
    env.update(TMPDIR=tmp["path"], TMP=tmp["path"], TEMP=tmp["path"])
    tmp["base"] = cfg["base"]
    return tmp


def _remove_tmpdir(tmp: dict | None, d: Deps) -> dict:
    """Remove exactly the directory `_job_tmpdir` made; the `job_end` keys that say what happened."""
    if not tmp:
        return {}
    try:
        mb, left = d.rmtmp(tmp["base"], tmp["path"], tmp["dev"], tmp["ino"])
    except Exception as e:  # noqa: BLE001 - loadctl must still send job_end and return the job's code
        mb, left = None, f"removal failed: {type(e).__name__}: {e}"
    if left:
        print(f"loadctl: TMPDIR_LEFT {tmp['path']}: {left}", file=sys.stderr)
        return {"tmpdir_left": left[:200]}
    return {"tmpdir_removed_mb": mb}


def _run_held(
    a, d: Deps, cmd: list[str], slot: str | None, lock_fd: int | None, bound: dict, key: str | None = None
) -> int:
    rc = _headroom(a, d, slot)
    if rc:
        return _missed(a) if rc == 1 and getattr(a, "start_by", None) else rc
    if (
        getattr(a, "start_by", None) and d.now() > a.start_by
    ):  # the wait ran past the window end: do not start now
        print(f"loadctl: --start-by passed while waiting: {a.label} not started", file=sys.stderr)
        return _missed(a)
    r = loadctl.request(a.socket, "status")  # fresh limits and memory after a possibly long wait
    if not r.get("ok"):
        return _error(r)
    st = r["status"]
    if (
        a.kind == "gate"
    ):  # idle JVM build daemons hold gigabytes: reap them when memory is short (enforce only)
        with contextlib.suppress(DaemonUnavailable):
            loadctl.request(a.socket, "reap", {"pre_gate": True, "reason": f"pre-gate {a.label}"})
    ts = time.strftime("%Y%m%d%H%M%S", time.gmtime(d.now())) + f"-{d.pid}"
    unit = unit_name(a.kind, a.label, ts)
    scope_unit = unit + ".scope"
    slice_ = a.slice or slice_name(a.project)
    light = light_limits(st) if a.kind == "light" else None
    argv = systemd_run_argv(unit, slice_, a.kind, cmd, d.rustc_running() if slot else False, light)
    env = job_env(os.environ, st["limits"]["effective"], a.kind, st["memory"]["avail_mb"], scope_unit)
    tmp = _job_tmpdir(a, d, st, unit, env)
    caught: list[int] = []

    def kill_scope(signum: int) -> None:
        d.run(["systemctl", "kill", f"--signal={signal.Signals(signum).name}", scope_unit])

    def forward(signum, _frame):  # the scope, not just systemd-run's pid, gets the signal
        caught.append(signum)
        kill_scope(signum)

    # Handlers go in before the launcher starts (exec resets them in the child), so there is no window in
    # which a signal kills loadctl and leaves an unregistered job behind.
    old = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            old[sig] = signal.signal(sig, forward)
        except ValueError:  # not the main thread (tests): no forwarding
            break
    registered = False
    outcome: dict = {}
    cgroup = None
    job_code = None
    try:
        try:
            proc = d.popen(argv, env=env)
        except OSError as e:
            print(f"loadctl: cannot start {argv[0]}: {e}", file=sys.stderr)
            return EXIT_UNSTARTABLE
        try:
            cgroup = d.find_cgroup(proc.pid, scope_unit, slice_)
            for signum in dict.fromkeys(caught):  # one that came before the scope existed
                kill_scope(signum)
            job = {"kind": a.kind, "project": a.project, "label": a.label, "unit": scope_unit,
                   "cgroup": cgroup, "pid": proc.pid, "owner_pid": d.pid}  # fmt: skip
            if slot:
                job["slot"] = slot
            if key:
                job["key"] = key
            if getattr(a, "routed", False):
                job["routed"] = True
            if tmp:
                job["tmpdir"] = {k: tmp[k] for k in ("path", "dev", "ino")}
            reply = loadctl.request(a.socket, "job_start", job)
            registered = bool(reply.get("ok"))
            if registered and slot:
                bound["slot"] = bool(reply.get("bound"))
            if not registered:
                print(f"loadctl: job not registered: {reply.get('message')}", file=sys.stderr)
        except DaemonUnavailable:
            print("loadctl: daemon went away; the job runs unregistered", file=sys.stderr)
        code = _wait_job(proc, a, d, scope_unit, light, cgroup, outcome)
        job_code = code  # what the job itself returned (negative: the signal that killed it)
        if light is None:  # light jobs read this below; the others only to name an OOM kill
            outcome["oom"] = (
                d.oom_kills(cgroup) or 0
            )  # (the scope is usually gone: the daemon also tracks it)
        if light is not None:
            outcome["oom"] = max(outcome.get("oom", 0), d.oom_kills(cgroup) or 0)
            if d.unit_result(scope_unit) == "oom-kill":  # the scope is kept, so this holds even when the
                outcome["oom"] = max(outcome["oom"], 1)  # cgroup (and its memory.events) is already gone
            # Only our own unit. SIGKILL first so a leftover child cannot hold `stop` for TimeoutStopSec.
            d.run(["systemctl", "kill", "--signal=SIGKILL", scope_unit])
            d.run(["systemctl", "stop", scope_unit])
            d.run(["systemctl", "reset-failed", scope_unit])
            if outcome["oom"] and "overrun" not in outcome:
                outcome["overrun"] = "memory"
            if outcome.get("overrun") == "runtime":
                why = f"runtime {light['max_runtime_s']} s exceeded"
                print(f"LIGHT_OVERRUN {a.label}: {why}", file=sys.stderr)
            elif outcome.get("overrun") == "memory":
                why = f"memory limit {light['memory_max_mb']} MB hit"
                print(f"LIGHT_OVERRUN {a.label}: {why}", file=sys.stderr)
            if "overrun" in outcome:
                code = EXIT_LIGHT_OVERRUN
                a.light_overrun = why  # a routed gate's caller reads this (_run_routed)
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
        tmp_end = _remove_tmpdir(tmp, d)  # before job_end, so the audit line can say what happened
        if registered or "overrun" in outcome:  # an overrun is reported even when job_start failed
            end = {"unit": scope_unit, **tmp_end}
            if job_code is not None:  # how the job ended, so the daemon can name the cause
                end["exit_code"] = 128 - job_code if job_code < 0 else job_code
                if job_code < 0:
                    end["signal"] = -job_code
            if caught:
                end["cancelled"] = True
            if outcome.get("oom"):
                end["oom_kill"] = True
            if "overrun" in outcome:  # kind/project/label serve a daemon that no longer knows the unit
                end.update(overrun=outcome["overrun"], kind=a.kind, project=a.project, label=a.label)
                if getattr(a, "routed", False):
                    end["routed"] = True
            with contextlib.suppress(DaemonUnavailable, OSError, ValueError, KeyError, TypeError):
                loadctl.request(a.socket, "job_end", end)  # a failed report never changes the exit code
    return 128 - code if code < 0 else code
