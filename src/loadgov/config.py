"""Static configuration: the four profiles, read from an optional TOML file (stdlib `tomllib`)."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass, replace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loadgov.engines import jobtmp

DEFAULT_CONFIG = "/etc/loadgov/loadgov.toml"

# The five tunable parameters: (min, max, step).
RANGES: dict[str, tuple[float, float, float]] = {
    "max_cores": (1.0, 6.0, 0.5),
    "target_cpu_pct": (35, 90, 5),
    "load_max": (1.0, 6.0, 0.5),
    "max_implementers": (0, 4, 1),
    "max_reviewers": (0, 8, 1),
    "max_light": (0, 8, 1),
    "ram_floor_gb": (2.0, 6.0, 0.5),
}
PARAMS = tuple(RANGES)
# The restrictive (safer/quieter) direction per limit: -1 = lower is restrictive, +1 = higher is.
# A higher RAM floor makes the memory guard act earlier. load_hold is not a ceiling-capped limit.
RESTRICTIVE: dict[str, int] = {
    "max_cores": -1,
    "target_cpu_pct": -1,
    "load_max": -1,
    "max_implementers": -1,
    "max_reviewers": -1,
    "max_light": -1,
    "cargo_build_jobs": -1,
    "vitest_max_workers": -1,
    "gate_shard_budget": -1,
    "ram_floor_gb": +1,
}
INT_PARAMS = ("max_implementers", "max_reviewers", "max_light")


class ConfigError(ValueError):
    pass


def tighter(param: str, new: float, old: float) -> bool:
    """`new` is more restrictive than `old` for this limit."""
    return (new - old) * RESTRICTIVE[param] > 0


def loosens(param: str, new: float, old: float) -> bool:
    """`new` is less restrictive than `old` for this limit."""
    return tighter(param, old, new)


def tighten(param: str, a: float, b: float) -> float:
    """The more restrictive of two values."""
    return a if tighter(param, a, b) else b


def check_param(name: str, value) -> float | int:
    """Validate one tunable against RANGES; return it as int (max_implementers, max_reviewers) or float."""
    if name not in RANGES:
        raise ConfigError(f"unknown parameter {name!r}")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{name}: expected a number, got {value!r}")
    lo, hi, step = RANGES[name]
    steps = (value - lo) / step
    if not lo <= value <= hi or abs(steps - round(steps)) > 1e-9:
        raise ConfigError(f"{name}: {value} is not in {lo}..{hi} step {step}")
    return int(value) if name in INT_PARAMS else float(value)


@dataclass(frozen=True)
class Profile:
    max_cores: float = 3.5
    target_cpu_pct: float = 65.0
    load_max: float = 3.0
    max_implementers: int = 2
    cargo_build_jobs: int = 2
    ram_floor_gb: float = 3.0
    load_hold: float = 5.0  # its own key, never derived from load_max
    impl_max_quiet: int | None = None  # None = max_implementers
    vitest_max_workers: int = 2
    gate_shard_budget: int = 2
    hold_heavy_slot: bool = False  # drain holds the heavy slot (SlotManager.set_profile_hold)
    max_reviewers: int = 3  # parallel review jobs (the review lane, see engines/headroom.decide_review)
    max_light: int = 4  # parallel light jobs, host-wide (the light lane, see engines/headroom.decide_light)

    def __post_init__(self):
        if self.impl_max_quiet is None:
            object.__setattr__(self, "impl_max_quiet", self.max_implementers)


BUILTIN_PROFILES: dict[str, Profile] = {
    "silent": Profile(2.0, 50.0, 2.0, 1, 1, max_reviewers=1, max_light=2),
    "balanced": Profile(),
    "boost": Profile(5.5, 85.0, 5.0, 3, 3, max_reviewers=4, max_light=6),
    "drain": Profile(2.0, 50.0, 2.0, 0, 1, hold_heavy_slot=True, max_reviewers=0, max_light=0),
}


KINDS = ("impl", "review", "gate", "compile", "light", "image")
# Headroom thresholds (the stricter values for every kind; per-project values come from [projects.*]).
# Load limits may be "nproc" expressions, resolved against the host's core count when a decision is made.
HEADROOM_DEFAULTS: dict = {
    "load1_max": "nproc-2",
    "load5_max": "nproc-1.5",  # false disables the check
    "psi_max": 20,
    "mem_min_gb": 4,
    "swap_max_mb": 1024,
    "swap_in_max": 50,  # pages/s (about 200 KB/s at 4 KiB pages)
    "mem_psi_max": 5,
    "confirm_s": 60,
    "poll_s": 30,
    "max_wait_s": 7200,
}
# Reviews (an agent reading code) use the review lane: only the memory floor and the parallel cap apply,
# so their default floor is lower; load and PSI keys of a review kind table are accepted but ignored.
REVIEW_DEFAULTS: dict = {"mem_min_gb": 2}
# The light lane (small checks: lint, shellcheck, formatters in check mode) has the same default floor.
LIGHT_DEFAULTS: dict = {"mem_min_gb": 2}
DEFAULT_PROJECT = "default"
_NPROC_RE = re.compile(r"^nproc(?:\s*([-+*/])\s*(\d+(?:\.\d+)?))?$")


@dataclass(frozen=True)
class Thresholds:
    load1_max: float
    load5_max: float | None
    psi_max: float
    mem_min_gb: float
    swap_max_mb: float
    swap_in_max: float
    mem_psi_max: float
    confirm_s: float
    poll_s: float
    max_wait_s: float


@dataclass(frozen=True)
class HeadroomConfig:
    io_psi_gate: bool = False  # io PSI is only recorded (would_block_io) until flipped with trial data
    io_psi_max: float = 25.0
    psi_busy_gate_pct: float = 80.0  # cpu PSI counts only while busy % >= this; 0 = always
    kinds: dict = field(default_factory=dict)  # kind -> raw overrides, every project
    projects: dict = field(default_factory=dict)  # project -> kind -> raw overrides, config only


@dataclass(frozen=True)
class RestConfig:
    enabled: bool = False
    bind: str | None = None  # required when enabled: one specific, non-loopback address
    port: int = 7420
    allow: tuple[str, ...] = ()  # source IPs or CIDRs; empty = the bearer token is the only check
    rate_per_s: float = 5.0
    max_connections: int = 16  # concurrent connections; the rest are closed unread
    allow_private_bridge: bool = False  # accept a bind in 172.16.0.0/12 (docker bridges live there)


PRIVATE_BRIDGE_NET = ipaddress.ip_network("172.16.0.0/12")


def check_rest_bind(bind, allow_private_bridge: bool = False) -> str:
    """The bind address must be one specific, non-loopback address, and not on a container network:
    docker bridges, br-* and veth* interfaces draw their addresses from 172.16.0.0/12, so that range is
    refused unless `allow_private_bridge = true` says the LAN really uses it."""
    try:
        ip = ipaddress.ip_address(bind)
    except ValueError:
        raise ConfigError(f"rest.bind: {bind!r} is not an IP address") from None
    if ip.is_unspecified or ip.is_loopback:
        raise ConfigError(
            f"rest.bind: {bind} is refused (use the LAN address, never 0.0.0.0, :: or loopback)"
        )
    if not allow_private_bridge and ip.version == 4 and ip in PRIVATE_BRIDGE_NET:
        raise ConfigError(
            f"rest.bind: {bind} is in 172.16.0.0/12 (docker bridge range); "
            "set allow_private_bridge = true if this is your LAN address"
        )
    return str(ip)


def _parse_rest(raw) -> RestConfig:
    if not isinstance(raw, dict):
        raise ConfigError("rest: expected a table")
    for key in raw:
        if key not in (
            "enabled",
            "bind",
            "port",
            "allow",
            "rate_per_s",
            "max_connections",
            "allow_private_bridge",
        ):
            raise ConfigError(f"rest: unknown key {key!r}")
    d = RestConfig()
    enabled = raw.get("enabled", d.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("rest.enabled: expected a boolean")
    bridge = raw.get("allow_private_bridge", d.allow_private_bridge)
    if not isinstance(bridge, bool):
        raise ConfigError("rest.allow_private_bridge: expected a boolean")
    bind = raw.get("bind")
    if bind is None and enabled:
        raise ConfigError("rest.bind: required when rest.enabled = true (the host's own LAN address)")
    if bind is not None:
        bind = check_rest_bind(bind, bridge)
    port = raw.get("port", d.port)
    if not _is_int(port) or not 1 <= port <= 65535:
        raise ConfigError("rest.port: expected an integer 1..65535")
    allow = raw.get("allow", [])
    if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
        raise ConfigError("rest.allow: expected a list of IP addresses or CIDRs")
    for a in allow:
        try:
            ipaddress.ip_network(a, strict=False)
        except ValueError:
            raise ConfigError(f"rest.allow: {a!r} is not an IP address or CIDR") from None
    rate = raw.get("rate_per_s", d.rate_per_s)
    if isinstance(rate, bool) or not isinstance(rate, int | float) or rate <= 0:
        raise ConfigError("rest.rate_per_s: expected a number > 0")
    maxc = raw.get("max_connections", d.max_connections)
    if not _is_int(maxc) or not 1 <= maxc <= 64:
        raise ConfigError("rest.max_connections: expected an integer 1..64")
    return RestConfig(enabled, bind, port, tuple(allow), float(rate), maxc, bridge)


@dataclass(frozen=True)
class UiConfig:
    """The per-host web UI: a separate listener that serves the built app and read-only JSON."""

    enabled: bool = False
    bind: str | None = None  # required when enabled: the host's own LAN address
    port: int = 7421
    allow: tuple[str, ...] = ()  # source IPs or CIDRs (the sign-in proxy); required when enabled
    dir: str = "/opt/loadgov/ui"  # the built app (index.html at the top)
    tempo_url: str | None = None  # the "Fleet view: in tempo" link; hidden when unset
    runs_dir: str | None = None  # workflow run records; None = the client default (see workflows)
    rate_per_s: float = 20.0
    max_connections: int = 16
    allow_private_bridge: bool = False


def _parse_ui(raw) -> UiConfig:
    if not isinstance(raw, dict):
        raise ConfigError("ui: expected a table")
    for key in raw:
        if key not in (
            "enabled", "bind", "port", "allow", "dir", "tempo_url", "runs_dir", "rate_per_s",
            "max_connections", "allow_private_bridge",
        ):  # fmt: skip
            raise ConfigError(f"ui: unknown key {key!r}")
    d = UiConfig()
    enabled = raw.get("enabled", d.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("ui.enabled: expected a boolean")
    bridge = raw.get("allow_private_bridge", d.allow_private_bridge)
    if not isinstance(bridge, bool):
        raise ConfigError("ui.allow_private_bridge: expected a boolean")
    bind = raw.get("bind")
    if bind is None and enabled:
        raise ConfigError("ui.bind: required when ui.enabled = true (the host's own LAN address)")
    if bind is not None:
        try:
            bind = check_rest_bind(bind, bridge)
        except ConfigError as e:
            raise ConfigError(str(e).replace("rest.bind", "ui.bind", 1)) from None
    port = raw.get("port", d.port)
    if not _is_int(port) or not 1 <= port <= 65535:
        raise ConfigError("ui.port: expected an integer 1..65535")
    allow = raw.get("allow", [])
    if not isinstance(allow, list) or not all(isinstance(a, str) for a in allow):
        raise ConfigError("ui.allow: expected a list of IP addresses or CIDRs")
    for a in allow:
        try:
            net = ipaddress.ip_network(a, strict=False)
        except ValueError:
            raise ConfigError(f"ui.allow: {a!r} is not an IP address or CIDR") from None
        if net.prefixlen == 0:
            raise ConfigError(f"ui.allow: {a!r} matches every address; list the proxy")
    if enabled and not allow:
        raise ConfigError("ui.allow: required when ui.enabled = true (the sign-in proxy's address)")
    path = {}
    for k in ("dir", "runs_dir"):
        v = raw.get(k)
        if v is not None and (not isinstance(v, str) or not os.path.isabs(v) or "\0" in v):
            raise ConfigError(f"ui.{k}: expected an absolute path")
        path[k] = v
    tempo = raw.get("tempo_url")
    if tempo is not None and (
        not isinstance(tempo, str) or not re.fullmatch(r"https?://[^\s\"'<>]+", tempo) or len(tempo) > 256
    ):
        raise ConfigError("ui.tempo_url: expected an http:// or https:// URL without spaces (256 chars max)")
    rate = raw.get("rate_per_s", d.rate_per_s)
    if isinstance(rate, bool) or not isinstance(rate, int | float) or rate <= 0:
        raise ConfigError("ui.rate_per_s: expected a number > 0")
    maxc = raw.get("max_connections", d.max_connections)
    if not _is_int(maxc) or not 1 <= maxc <= 64:
        raise ConfigError("ui.max_connections: expected an integer 1..64")
    return UiConfig(
        enabled, bind, port, tuple(allow), path["dir"] or d.dir, tempo, path["runs_dir"],
        float(rate), maxc, bridge,
    )  # fmt: skip


@dataclass(frozen=True)
class HaConfig:
    enabled: bool = False  # push alerts to a Home Assistant webhook (the id lives in tokens.env)
    url: str = "http://homeassistant.local:8123"


@dataclass(frozen=True)
class KeysConfig:
    url: str = ""  # link template for an issue key, with "{key}"; empty = no links


def _parse_keys(raw) -> KeysConfig:
    if not isinstance(raw, dict) or set(raw) - {"url"}:
        raise ConfigError("keys: expected a table with only the key 'url'")
    url = raw.get("url", "")
    if not isinstance(url, str):
        raise ConfigError("keys.url: expected a string")
    if url and (
        not url.startswith(("http://", "https://"))
        or "{key}" not in url
        or re.search(r"[\s\x00-\x1f\x7f]", url)
    ):
        raise ConfigError("keys.url: expected an http(s) URL template without spaces that contains {key}")
    return KeysConfig(url)


@dataclass(frozen=True)
class DiskThreshold:
    """One disk level: `value` GB free (pct False, lower is worse) or `value` percent used (pct True)."""

    value: float
    pct: bool = False

    def __str__(self) -> str:
        return f"{self.value:g} %" if self.pct else f"{self.value:g} GB"


@dataclass(frozen=True)
class LevelsConfig:
    # They drive the `disk` alert and `levels.disk_alert` only, never the overall level or any start.
    disk_busy: DiskThreshold = DiskThreshold(25.0)  # the `disk` warning: 25 GB free
    disk_limit: DiskThreshold = DiskThreshold(10.0)  # the `disk` critical: 10 GB free


_PCT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%\s*$")


def _parse_disk_threshold(where: str, v) -> DiskThreshold:
    if isinstance(v, str):
        m = _PCT_RE.match(v)
        if m and 0 < float(m.group(1)) < 100:
            return DiskThreshold(float(m.group(1)), True)
    elif not isinstance(v, bool) and isinstance(v, int | float) and v > 0:
        return DiskThreshold(float(v))
    raise ConfigError(
        f'{where}: expected a number > 0 (GB free) or a string like "80%" (used, above 0 and below 100)'
    )


def _parse_levels(raw) -> LevelsConfig:
    keys = ("disk_busy", "disk_limit")
    if not isinstance(raw, dict) or set(raw) - set(keys):
        raise ConfigError(f"levels: allowed keys are {', '.join(keys)}")
    d = LevelsConfig()
    busy = _parse_disk_threshold("levels.disk_busy", raw["disk_busy"]) if "disk_busy" in raw else d.disk_busy
    limit = d.disk_limit
    if "disk_limit" in raw:
        limit = _parse_disk_threshold("levels.disk_limit", raw["disk_limit"])
    if busy.pct == limit.pct and (busy.value >= limit.value if busy.pct else busy.value <= limit.value):
        raise ConfigError(
            f"levels: disk_busy ({busy}) must warn earlier than disk_limit ({limit}) "
            "(more free space for GB, a lower percent for %)"
        )
    return LevelsConfig(busy, limit)


@dataclass(frozen=True)
class CompatConfig:
    alert_log_paths: tuple[str, ...] = ()  # files that get the legacy watcher ALERT lines
    mirror_cgroups: tuple[str, ...] = ()  # cgroups (below the cgroup root) that follow the governor's cap
    governor_log_path: str | None = None  # file that gets the legacy governor log lines


def check_ha_url(url) -> str:
    """http(s) with a host and nothing that could smuggle credentials or a second target."""
    if not isinstance(url, str):
        raise ConfigError("ha.url: expected a string")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ConfigError("ha.url: expected an http:// or https:// URL with a host")
    if u.username or u.password or u.query or u.fragment:
        raise ConfigError("ha.url: no credentials, query or fragment allowed")
    try:
        u.port  # noqa: B018  (raises ValueError for a bad port)
    except ValueError:
        raise ConfigError("ha.url: bad port") from None
    return url.rstrip("/")


def _parse_ha(raw) -> HaConfig:
    if not isinstance(raw, dict) or set(raw) - {"enabled", "url"}:
        raise ConfigError("ha: expected a table with the keys enabled and url")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("ha.enabled: expected a boolean")
    return HaConfig(enabled, check_ha_url(raw.get("url", HaConfig.url)))


def _cgroup_name_ok(m) -> bool:
    return (
        isinstance(m, str)
        and bool(m)
        and not m.startswith("/")
        and ".." not in m.split("/")
        and "\0" not in m
    )


def _parse_compat(raw) -> CompatConfig:
    allowed = {"alert_log_paths", "mirror_cgroups", "governor_log_path"}
    if isinstance(raw, dict) and any(k.startswith("sync_") for k in raw):
        raise ConfigError(
            "compat: the old single-cgroup sync option was removed; "
            "[compat] mirror_cgroups = [<cgroup>, ...] replaces it (docs/protocol.md, Mirror)"
        )
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ConfigError("compat: allowed keys are alert_log_paths, mirror_cgroups, governor_log_path")
    paths = raw.get("alert_log_paths", [])
    if not isinstance(paths, list) or not all(isinstance(p, str) and os.path.isabs(p) for p in paths):
        raise ConfigError("compat.alert_log_paths: expected a list of absolute file paths")
    if any("\0" in p for p in paths):
        raise ConfigError("compat.alert_log_paths: NUL in path")
    mirrors = raw.get("mirror_cgroups", [])
    if not isinstance(mirrors, list) or not all(_cgroup_name_ok(m) for m in mirrors):
        raise ConfigError("compat.mirror_cgroups: expected a list of cgroup paths below the cgroup root")
    log_path = raw.get("governor_log_path")
    if log_path is not None and (
        not isinstance(log_path, str) or not os.path.isabs(log_path) or "\0" in log_path
    ):
        raise ConfigError("compat.governor_log_path: expected an absolute file path")
    return CompatConfig(tuple(paths), tuple(mirrors), log_path)


@dataclass(frozen=True)
class GuardProject:
    """Per-project memory guard rule (replaces the global rule for that project's work)."""

    low_mb: int
    high_mb: int
    swap_mb: int | None = None  # also pause when swap used exceeds this while avail < high_mb
    resume_samples: int = 3  # daemon ticks (5 s) at or above high_mb before the LIFO resume
    containers: str | None = None  # regex of container names this project allows to be docker-paused
    # `claude -p` sessions with their cwd at or below one of these paths belong to it; a single string is
    # accepted and normalized to a 1-tuple
    agent_cwd: str | tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.agent_cwd, str):
            object.__setattr__(self, "agent_cwd", (self.agent_cwd,))
        elif isinstance(self.agent_cwd, list):
            object.__setattr__(self, "agent_cwd", tuple(self.agent_cwd))


@dataclass(frozen=True)
class LegacySnapshot:
    """Detects implementer trees of a legacy dispatcher: a `bash <prefix>*` whose snapshot file has a
    line starting with `marker`; the trees are reported under `project`."""

    prefix: str
    marker: str
    project: str


@dataclass(frozen=True)
class PauseMarker:
    """A host-wide pause file under the lock directory, written while `project` has work paused."""

    file: str
    project: str


DENY_CONTAINERS = ("*-test-db*", "*-review-*")  # default globs that are never docker-paused


@dataclass(frozen=True)
class MemguardConfig:
    enforce: bool = False  # [memguard] enforce: freeze/stop/pause/terminate; off = WOULD events only
    pre_gate_reap_gb: float = 8.0  # `loadctl run --kind gate` reaps JVM daemons below this (enforce only)
    log_path: str | None = None  # file that gets the legacy memory-guard log style lines
    projects: dict[str, GuardProject] = field(default_factory=dict)  # config only, no built-ins
    deny_containers: tuple[str, ...] = DENY_CONTAINERS  # fnmatch globs, never paused whatever a regex says
    legacy_snapshot: LegacySnapshot | None = None
    pause_marker: PauseMarker | None = None
    # global rule: pressure when free swap is below this while avail < HIGH (0 = off; no rule without swap)
    swap_free_min_mb: int = 1024
    # global rule: pressure when avail - (fall since the last sample) * this < LOW (0 = off)
    horizon_samples: int = 2


@dataclass(frozen=True)
class PrincipalConfig:
    """Extra owner-claim denials on top of the built-in `build-work*` cgroups (docs/protocol.md)."""

    ancestor_deny: tuple[str, ...] = ()  # regexes matched against every ancestor's command line
    deny_cgroups: tuple[str, ...] = ()  # cgroup path prefixes, e.g. "/legacy-loop"


@dataclass(frozen=True)
class ReaperConfig:
    enforce: bool = False  # [reaper] enforce: terminate trees whose agent session is gone


@dataclass(frozen=True)
class StraysConfig:
    """Stray-process guard: orphaned CPU hogs outside every governed scope (docs/protocol.md)."""

    enabled: bool = True  # detection only, read-only
    enforce: bool = False  # [strays] enforce: the owner kill may send signals; off = WOULD KILL audit only
    check_s: int = 300
    min_age_s: int = 1800  # hot continuously for this long before a process counts as a stray
    min_cpu_pct: float = 50  # CPU % of one core over the last interval that makes a process "hot"
    exclude_cgroups: tuple[str, ...] = ()  # fnmatch globs on the cgroup path


STRAYS_MIN_CHECK_S = 60
BACKSTOP_MIN_MB = 4096  # memory.max below 4 GB is refused: it would kill ordinary builds


@dataclass(frozen=True)
class BackstopConfig:
    """Hard memory limit on build-work.slice. No built-in values: the owner sets them."""

    enabled: bool = False  # the enforce flag: off = nothing is written to any cgroup file
    memory_max_mb: int | None = None
    memory_swap_max_mb: int | None = None
    # usage at or above memory_max_mb: memory.max is held at usage + this, lowered each tick to the target
    cap_margin_mb: int = 512
    # per-project caps on build-work-<project>.slice: the default cap (0 = off) and MemoryHigh as % of a cap
    project_memory_max_mb: int = 0
    project_memory_high_pct: int = 90
    # (project, [projects.<name>] memory_max_mb or None = the default) for every configured project
    projects: tuple[tuple[str, int | None], ...] = ()
    # leaked-memory alert: shmem (only; page cache is reclaimable) above this with no process in the
    # slice's subtree for this long
    leak_alert_mb: int = 1024
    leak_alert_min: int = 5
    # tmpfs directories at least this big are named, with the jobs whose run window matches their times
    leftover_report_mb: int = 1024


# [light]: hard limits of the light lane, applied by `loadctl run --kind light` to the scope it creates.
# (name, default, min, max); a site may tighten, the ranges cap how loose it can be.
LIGHT_KEYS = (
    ("cpu_quota_pct", 100, 10, 200),
    ("memory_max_mb", 1024, 128, 4096),
    ("max_runtime_s", 600, 30, 1800),
    ("max_light_per_project", 2, 1, 8),
    # automatic routing of small gates into the lane (ILM-59); the two limits stay under the hard limits
    ("route_max_mb", 700, 64, 4096),
    ("route_max_s", 360, 10, 1800),
    ("route_min_samples", 5, 3, 50),
)


@dataclass(frozen=True)
class LightConfig:
    cpu_quota_pct: int = 100  # CPUQuota of the scope, percent of one core
    memory_max_mb: int = 1024  # MemoryMax of the scope (MemorySwapMax is always 0)
    max_runtime_s: int = 600  # loadctl kills the scope after this long (LIGHT_OVERRUN)
    max_light_per_project: int = 2  # registered light jobs of one project
    route_gates: bool = False  # run a gate whose learned history is small in the light lane (ILM-59)
    route_max_mb: int = 700  # p90 memory peak at or below this
    route_max_s: int = 360  # p90 runtime (under the CPU quota) at or below this
    route_min_samples: int = 5  # complete endings (ok or failed) needed before a label is routed
    route_never: tuple[str, ...] = ()  # "project:label" entries that are never routed (not safe to run twice)


def _parse_light(raw) -> LightConfig:
    names = [k[0] for k in LIGHT_KEYS] + ["route_gates", "route_never"]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"light: allowed keys are {', '.join(names)}")
    out = {}
    for name, default, lo, hi in LIGHT_KEYS:
        v = raw.get(name, default)
        if not _is_int(v) or not lo <= v <= hi:
            raise ConfigError(f"light.{name}: expected an integer from {lo} to {hi}")
        out[name] = v
    route = raw.get("route_gates", False)
    if not isinstance(route, bool):
        raise ConfigError("light.route_gates: expected true or false")
    never = raw.get("route_never", [])
    if not isinstance(never, list) or not all(
        isinstance(x, str) and x.count(":") >= 1 and all(p.strip() for p in x.split(":", 1)) for x in never
    ):
        raise ConfigError('light.route_never: expected a list of "project:label" strings')
    if route and (out["route_max_mb"] > out["memory_max_mb"] or out["route_max_s"] > out["max_runtime_s"]):
        raise ConfigError("light: route_max_mb and route_max_s cannot exceed memory_max_mb and max_runtime_s")
    return LightConfig(route_gates=route, route_never=tuple(never), **out)


# [jobs]: the private TMPDIR of every `loadctl run` job (ILM-63, docs/protocol.md "Job TMPDIR").
@dataclass(frozen=True)
class JobsConfig:
    tmpdir: bool = True  # each job gets its own TMPDIR, removed at its end
    tmpdir_base: str = ""  # "" = <system temp dir>/loadgov-jobs
    tmpdir_off: tuple[str, ...] = ()  # projects with [projects.<name>] job_tmpdir = false


def _parse_jobs(raw, projects) -> JobsConfig:
    if not isinstance(raw, dict) or set(raw) - {"tmpdir", "tmpdir_base"}:
        raise ConfigError("jobs: allowed keys are tmpdir, tmpdir_base")
    on = raw.get("tmpdir", True)
    if not isinstance(on, bool):
        raise ConfigError("jobs.tmpdir: expected true or false")
    base = raw.get("tmpdir_base", "")
    if base != "" and (why := jobtmp.check_base(base)):
        raise ConfigError(f"jobs.tmpdir_base: {why}")
    off = []
    for name, body in (projects or {}).items():
        if isinstance(body, dict) and "job_tmpdir" in body:
            if not isinstance(body["job_tmpdir"], bool):
                raise ConfigError(f"projects.{name}.job_tmpdir: expected true or false")
            if not body["job_tmpdir"]:
                off.append(name)
    return JobsConfig(on, base, tuple(sorted(off)))


# [compile]: memory admission of the compile slot (docs/protocol.md "Compile memory admission").
@dataclass(frozen=True)
class CompileConfig:
    memory_admission: bool = (
        False  # a compile starts only when MemAvailable >= its expected peak + the guard floor
    )
    default_peak_mb: int = 1024  # expected peak of a crate without history and without project statistics
    history: int = 20  # last N finished peaks per (project, crate) the percentile is taken over (1..50)
    percentile: int = 90  # of those peaks; 100 = the maximum
    max_memory_wait_s: int = 900  # a compile held back for memory this long is admitted anyway
    # the compile slot's width: `day_width` inside `day_window` (local time of `timezone`), 1 otherwise and
    # in a quiet night (docs/protocol.md "Compile slot width")
    day_width: int = 1
    day_window: str = "07:00-23:00"
    timezone: str = "UTC"


COMPILE_MAX_WIDTH = 4  # the compile slot's day width is 1 to this


def check_window(window, tz, where: str) -> None:
    """A `HH:MM-HH:MM` window (may cross midnight, start and end differ) and an IANA time zone name."""
    m = _WINDOW_RE.match(window) if isinstance(window, str) else None
    if not m or m.group(1, 2) == m.group(3, 4):
        raise ConfigError(
            f"{where}.window: expected HH:MM-HH:MM with different start and end, e.g. 07:00-23:00"
        )
    if not isinstance(tz, str) or not tz:
        raise ConfigError(f"{where}.timezone: expected an IANA time zone name")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"{where}.timezone: unknown time zone {tz!r}") from None


# [heavy]: the heavy slot's day width and memory admission (ILM-58, docs/protocol.md "Heavy slot width").
@dataclass(frozen=True)
class HeavyConfig(CompileConfig):
    """The keys of `[compile]` for the heavy slot. `memory_admission` holds back the first heavy job too; a
    second one beside a running heavy job always passes the memory admission (host and slice), flag or not.
    `default_peak_mb`: what a gate needs at three build jobs (`GATE_JOBS_BYTES_MB` in cli/run.py)."""

    default_peak_mb: int = 8192


def _parse_compile(raw, section: str = "compile", cls: type = CompileConfig):
    """`[compile]`, or `[heavy]` (the same keys, `cls` HeavyConfig): the slot's admission and day width."""
    d = cls()
    names = [f.name for f in fields(cls)]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"{section}: allowed keys are {', '.join(names)}")
    adm = raw.get("memory_admission", d.memory_admission)
    if not isinstance(adm, bool):
        raise ConfigError(f"{section}.memory_admission: expected a boolean")
    out = {}
    for name, lo, hi in (
        ("default_peak_mb", 64, 262144),
        ("history", 1, 50),
        ("percentile", 50, 100),
        ("max_memory_wait_s", 10, 86400),
    ):
        v = raw.get(name, getattr(d, name))
        if not _is_int(v) or not lo <= v <= hi:
            raise ConfigError(f"{section}.{name}: expected an integer from {lo} to {hi}")
        out[name] = v
    w = raw.get("day_width", d.day_width)
    if not _is_int(w) or not 1 <= w <= COMPILE_MAX_WIDTH:
        raise ConfigError(f"{section}.day_width: expected an integer from 1 to {COMPILE_MAX_WIDTH}")
    window, tz = raw.get("day_window", d.day_window), raw.get("timezone", d.timezone)
    try:
        check_window(window, tz, section)
    except ConfigError as e:
        raise ConfigError(str(e).replace(f"{section}.window", f"{section}.day_window")) from None
    return cls(adm, **out, day_width=w, day_window=window, timezone=tz)


# [backoff]: the system cap on the heavy and compile width under pressure (ILM-58, docs/protocol.md "Slot
# back-off"). Memory pressure uses the memory guard's own levels and sample; these are the other triggers.
@dataclass(frozen=True)
class BackoffConfig:
    swap_growth_mb: int = 512  # swap grew more than this within swap_window_s
    swap_window_s: int = 300
    cpu_psi_pct: float = 40.0  # CPU PSI some avg60 (busy-gated, `cpu.psi_effective`) above this
    calm_samples: int = 60  # samples (5 s ticks) without a trigger before the day width comes back


def _parse_backoff(raw) -> BackoffConfig:
    names = [f.name for f in fields(BackoffConfig)]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"backoff: allowed keys are {', '.join(names)}")
    d, out = BackoffConfig(), {}
    ranges = (("swap_growth_mb", 64, 65536), ("swap_window_s", 30, 3600), ("calm_samples", 1, 720))
    for name, lo, hi in ranges:
        v = raw.get(name, getattr(d, name))
        if not _is_int(v) or not lo <= v <= hi:
            raise ConfigError(f"backoff.{name}: expected an integer from {lo} to {hi}")
        out[name] = v
    p = raw.get("cpu_psi_pct", d.cpu_psi_pct)
    if isinstance(p, bool) or not isinstance(p, int | float) or not 1 <= p <= 100:
        raise ConfigError("backoff.cpu_psi_pct: expected a number from 1 to 100")
    return BackoffConfig(**out, cpu_psi_pct=float(p))


# [image]: the image train (beta and release container builds run in a night window; docs/protocol.md).
IMAGE_ENV_ALLOW = ("PATH", "HOME", "LANG", "DOCKER_HOST", "DOCKER_CONFIG", "LOADGOV_KEY")
_WINDOW_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


@dataclass(frozen=True)
class ImageConfig:
    window: str = "00:00-06:00"  # local HH:MM-HH:MM in `timezone`; may cross midnight
    timezone: str = "UTC"  # IANA name
    beta_interval_h: int = 48  # a project's beta starts at most this often (from the last beta's start)
    max_runtime_min: int = 90  # past this a running image job raises `image_overrun:<project>` (no kill)
    max_per_night: int = 6  # image jobs started per window
    env_allow: tuple[str, ...] = IMAGE_ENV_ALLOW  # variables a submitted job keeps
    # ILM-60: image jobs queue in a lane of their own and may run beside a heavy job (memory admission,
    # back-off); false = they queue in the heavy queue and never run beside another heavy job, as before
    separate_slot: bool = False


def _parse_image(raw) -> ImageConfig:
    d = ImageConfig()
    names = [f.name for f in fields(ImageConfig)]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"image: allowed keys are {', '.join(names)}")
    window, tz = raw.get("window", d.window), raw.get("timezone", d.timezone)
    m = _WINDOW_RE.match(window) if isinstance(window, str) else None
    if not m or m.group(1, 2) == m.group(3, 4):
        raise ConfigError("image.window: expected HH:MM-HH:MM with different start and end, e.g. 00:00-06:00")
    if not isinstance(tz, str) or not tz:
        raise ConfigError("image.timezone: expected an IANA time zone name")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"image.timezone: unknown time zone {tz!r}") from None
    out = {}
    for name, lo, hi in (("beta_interval_h", 1, 720), ("max_runtime_min", 5, 1440), ("max_per_night", 1, 50)):
        v = raw.get(name, getattr(d, name))
        if not _is_int(v) or not lo <= v <= hi:
            raise ConfigError(f"image.{name}: expected an integer from {lo} to {hi}")
        out[name] = v
    env = raw.get("env_allow", list(d.env_allow))
    if (
        not isinstance(env, list)
        or len(env) > 64
        or not all(isinstance(x, str) and _ENV_NAME_RE.match(x) for x in env)
    ):
        raise ConfigError("image.env_allow: expected a list of up to 64 environment variable names")
    sep = raw.get("separate_slot", d.separate_slot)
    if not isinstance(sep, bool):
        raise ConfigError("image.separate_slot: expected a boolean")
    return ImageConfig(window, tz, env_allow=tuple(dict.fromkeys(env)), separate_slot=sep, **out)


# [quiet]: quiet nights (ILM-52): a window in which all build work, docker builds included, shares max_cores.
QUIET_MIN_CORES = 0.5


@dataclass(frozen=True)
class QuietConfig:
    enabled: bool = False
    window: str = "23:00-07:00"  # local HH:MM-HH:MM in `timezone`; may cross midnight
    timezone: str = "UTC"  # IANA name
    max_cores: float = 2.0  # the total for build-work.slice and the BuildKit builder containers
    docker: bool = True  # also cap the BuildKit builder containers (buildx_buildkit_*) inside the total


def check_quiet_cores(v, cpu_count: int) -> float:
    """`max_cores` of `[quiet]`: a number from 0.5 to the CPU count; ValueError otherwise."""
    if isinstance(v, bool) or not isinstance(v, int | float) or not QUIET_MIN_CORES <= v <= cpu_count:
        raise ValueError(
            f"max_cores: expected a number from {QUIET_MIN_CORES:g} to {cpu_count} (the CPU count)"
        )
    return float(v)


def _parse_quiet(raw, cpu_count: int | None = None) -> QuietConfig:
    d = QuietConfig()
    names = [f.name for f in fields(QuietConfig)]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"quiet: allowed keys are {', '.join(names)}")
    for name in ("enabled", "docker"):
        if not isinstance(raw.get(name, False), bool):
            raise ConfigError(f"quiet.{name}: expected a boolean")
    window, tz = raw.get("window", d.window), raw.get("timezone", d.timezone)
    m = _WINDOW_RE.match(window) if isinstance(window, str) else None
    if not m or m.group(1, 2) == m.group(3, 4):
        raise ConfigError("quiet.window: expected HH:MM-HH:MM with different start and end, e.g. 23:00-07:00")
    if not isinstance(tz, str) or not tz:
        raise ConfigError("quiet.timezone: expected an IANA time zone name")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"quiet.timezone: unknown time zone {tz!r}") from None
    try:
        cores = check_quiet_cores(raw.get("max_cores", d.max_cores), cpu_count or os.cpu_count() or 1)
    except ValueError as e:
        raise ConfigError(f"quiet.{e}") from None
    return QuietConfig(raw.get("enabled", d.enabled), window, tz, cores, raw.get("docker", d.docker))


# [day]: daytime limits (ILM-56): inside the window the default profile's max_cores and target_cpu_pct are
# replaced by these values in the owner baseline (docs/protocol.md "Daytime limits").
@dataclass(frozen=True)
class DayConfig:
    enabled: bool = False
    window: str = "07:00-23:00"  # local HH:MM-HH:MM in `timezone`; may cross midnight
    timezone: str = "UTC"  # IANA name
    max_cores: float = 3.5  # the default profile's built-in value: enabling alone changes nothing
    target_cpu_pct: float = 65.0


def check_day_cpu_pct(v) -> float:
    """`target_cpu_pct` of `[day]`: the profiles' range (RANGES); ValueError otherwise."""
    return float(check_param("target_cpu_pct", v))


def _parse_day(raw, cpu_count: int | None = None) -> DayConfig:
    d = DayConfig()
    names = [f.name for f in fields(DayConfig)]
    if not isinstance(raw, dict) or set(raw) - set(names):
        raise ConfigError(f"day: allowed keys are {', '.join(names)}")
    if not isinstance(raw.get("enabled", False), bool):
        raise ConfigError("day.enabled: expected a boolean")
    window, tz = raw.get("window", d.window), raw.get("timezone", d.timezone)
    check_window(window, tz, "day")
    cores, pct = d.max_cores, d.target_cpu_pct
    try:  # the CPU count is checked only for a given value (the default must load on any host)
        if "max_cores" in raw:
            cores = check_quiet_cores(raw["max_cores"], cpu_count or os.cpu_count() or 1)
        if "target_cpu_pct" in raw:
            pct = check_day_cpu_pct(raw["target_cpu_pct"])
    except ValueError as e:
        raise ConfigError(f"day.{e}") from None
    return DayConfig(raw.get("enabled", d.enabled), window, tz, cores, pct)


@dataclass(frozen=True)
class AuditConfig:
    """Size rotation of the daemon's own audit.jsonl; max_mb 0 turns it off."""

    max_mb: int = 50
    keep: int = 5  # rotated files audit.jsonl.1 .. .keep


HOST_ID_MAX = 63
_HOST_ID_RE = re.compile(r"^[a-z0-9-]{1,63}$")
FALLBACK_HOST_ID = "host"  # a hostname with no usable character


def derive_host_id(hostname: str) -> str:
    """The default host id: lowercase, every run of characters outside `[a-z0-9-]` becomes one `-`, no
    leading or trailing `-`, at most 63 characters; `host` when nothing is left."""
    text = re.sub(r"[^a-z0-9-]+", "-", hostname.lower()).strip("-")[:HOST_ID_MAX].strip("-")
    return text or FALLBACK_HOST_ID


def check_host_id(value) -> str:
    if not isinstance(value, str) or not _HOST_ID_RE.match(value):
        raise ConfigError("host.id: expected 1 to 63 characters of a-z 0-9 -")
    return value


HOST_MODES = ("govern", "monitor")


@dataclass(frozen=True)
class HostConfig:
    id: str | None = None  # None = derived from the hostname (and then kept in state.json)
    mode: str = "govern"  # monitor: the daemon forces every enforce flag off and only reports WOULD decisions


def _parse_host(raw) -> HostConfig:
    if not isinstance(raw, dict) or set(raw) - {"id", "mode"}:
        raise ConfigError("host: expected a table with only the keys 'id' and 'mode'")
    mode = raw.get("mode", "govern")
    if mode not in HOST_MODES:
        raise ConfigError(f"host.mode: expected one of {', '.join(HOST_MODES)}")
    return HostConfig(check_host_id(raw["id"]) if "id" in raw else None, mode)


FLEET_MAX = 64
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


@dataclass(frozen=True)
class FleetHost:
    """One host of the fleet registry: where its REST surface is and how it is run (DEC-2)."""

    id: str
    url: str  # http(s)://host[:port] of that host's loadgov REST surface
    token_env: str  # the variable in tokens.env that holds that host's bearer token (never the token)
    mode: str = "monitor"  # monitor: only watched; govern: its own loadgovd decides for it


def check_fleet_url(value) -> str:
    if not isinstance(value, str):
        raise ConfigError("fleet.url: expected a string")
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        raise ConfigError("fleet.url: expected http(s)://host[:port]") from None
    if (
        u.scheme not in ("http", "https")
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or u.path not in ("", "/")
        or u.query
        or u.fragment
        or (port is not None and port < 1)
    ):
        raise ConfigError("fleet.url: expected http(s)://host[:port] without credentials or path")
    return value.rstrip("/")


def _parse_fleet(raw) -> tuple[FleetHost, ...]:
    if not isinstance(raw, list) or len(raw) > FLEET_MAX:
        raise ConfigError(f"fleet: expected a list of up to {FLEET_MAX} host tables")
    out, seen = [], set()
    for i, h in enumerate(raw):
        if not isinstance(h, dict) or set(h) - {"id", "url", "token_env", "mode"}:
            raise ConfigError(f"fleet[{i}]: expected a table with id, url, token_env and mode")
        for k in ("id", "url", "token_env", "mode"):
            if k not in h:
                raise ConfigError(f"fleet[{i}].{k}: required")
        try:
            hid = check_host_id(h["id"])
        except ConfigError:
            raise ConfigError(f"fleet[{i}].id: expected 1 to 63 characters of a-z 0-9 -") from None
        if hid in seen:
            raise ConfigError(f"fleet[{i}].id: duplicate host id {hid!r}")
        seen.add(hid)
        if not isinstance(h["token_env"], str) or not _ENV_VAR_RE.match(h["token_env"]):
            raise ConfigError(f"fleet[{i}].token_env: expected an environment variable name")
        if h["mode"] not in HOST_MODES:
            raise ConfigError(f"fleet[{i}].mode: expected one of {', '.join(HOST_MODES)}")
        out.append(FleetHost(hid, check_fleet_url(h["url"]), h["token_env"], h["mode"]))
    return tuple(out)


def apply_host_mode(c: Config) -> Config:
    """The config the engines run on: in monitor mode every enforce flag is off, whatever the file says."""
    if c.host.mode != "monitor":
        return c
    return replace(
        c, slots_enforce=False, governor_enforce=False, memguard=replace(c.memguard, enforce=False),
        reaper=replace(c.reaper, enforce=False), backstop=replace(c.backstop, enabled=False),
        strays=replace(c.strays, enforce=False),
    )  # fmt: skip


@dataclass(frozen=True)
class Config:
    default_profile: str = "balanced"
    profiles: dict[str, Profile] = field(default_factory=lambda: dict(BUILTIN_PROFILES))
    slots_enforce: bool = False  # [slots] enforce: take the real flock files; off = log WOULD events only
    compile_lock: str | None = None  # [slots] compile_lock: file name under the lock dir (env default)
    headroom: HeadroomConfig = field(default_factory=HeadroomConfig)
    rest: RestConfig = field(default_factory=RestConfig)
    ha: HaConfig = field(default_factory=HaConfig)
    compat: CompatConfig = field(default_factory=CompatConfig)
    governor_enforce: bool = False  # [governor] enforce: write cpu.max; off = log WOULD events only
    memguard: MemguardConfig = field(default_factory=MemguardConfig)
    reaper: ReaperConfig = field(default_factory=ReaperConfig)
    backstop: BackstopConfig = field(default_factory=BackstopConfig)
    principal: PrincipalConfig = field(default_factory=PrincipalConfig)
    strays: StraysConfig = field(default_factory=StraysConfig)
    keys: KeysConfig = field(default_factory=KeysConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)
    light: LightConfig = field(default_factory=LightConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    quiet: QuietConfig = field(default_factory=QuietConfig)
    compile: CompileConfig = field(default_factory=CompileConfig)
    heavy: HeavyConfig = field(default_factory=HeavyConfig)
    backoff: BackoffConfig = field(default_factory=BackoffConfig)
    day: DayConfig = field(default_factory=DayConfig)
    levels: LevelsConfig = field(default_factory=LevelsConfig)
    host: HostConfig = field(default_factory=HostConfig)
    fleet: tuple[FleetHost, ...] = ()  # other hosts to collect; empty = a fleet of one (this host)
    ui: UiConfig = field(default_factory=UiConfig)
    jobs: JobsConfig = field(default_factory=JobsConfig)


def eval_nproc(value, nproc: int) -> float:
    """A number, or an expression `nproc`, `nproc-2`, `nproc*0.5` (+ - * /)."""
    if isinstance(value, str):
        m = _NPROC_RE.match(value.strip())
        if not m:
            raise ConfigError(f"bad expression {value!r} (use a number or e.g. 'nproc-2')")
        op, num = m.groups()
        if op is None:
            return float(nproc)
        n = float(num)
        if op == "/" and n == 0:
            raise ConfigError(f"bad expression {value!r}: division by zero")
        return {"-": nproc - n, "+": nproc + n, "*": nproc * n, "/": nproc / n if n else 0.0}[op]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"expected a number or 'nproc' expression, got {value!r}")
    return float(value)


def _check_kind_overrides(where: str, raw) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a table")
    for key, v in raw.items():
        if key not in HEADROOM_DEFAULTS:
            raise ConfigError(f"{where}: unknown key {key!r}")
        if key == "load5_max" and v is False:
            continue
        if key not in ("load1_max", "load5_max") and isinstance(v, str):
            raise ConfigError(f"{where}.{key}: expected a number")
        try:
            # Shape only: "nproc-2" is negative on one core but fine on the real host (checked per decision).
            n = eval_nproc(v, 1_000_000)
        except ConfigError as e:
            raise ConfigError(f"{where}.{key}: {e}") from None
        if n < 0:
            raise ConfigError(f"{where}.{key}: expected a number >= 0")
    return raw


def thresholds(h: HeadroomConfig, kind: str, project: str | None, nproc: int) -> Thresholds:
    """defaults < [headroom.kinds.<kind>] < [projects.<project>.kinds.<kind>]."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    per_project = h.projects.get(project or DEFAULT_PROJECT, {})
    lane = {"review": REVIEW_DEFAULTS, "light": LIGHT_DEFAULTS}.get(kind, {})
    base = {**HEADROOM_DEFAULTS, **lane}
    raw = {**base, **h.kinds.get(kind, {}), **per_project.get(kind, {})}
    l5 = raw.pop("load5_max")
    num = {k: eval_nproc(v, nproc) for k, v in raw.items()}
    return Thresholds(load5_max=None if l5 is False else eval_nproc(l5, nproc), **num)


def _parse_headroom(raw) -> HeadroomConfig:
    if not isinstance(raw, dict):
        raise ConfigError("headroom: expected a table")
    for key in raw:
        if key not in ("io_psi_gate", "io_psi_max", "psi_busy_gate_pct", "kinds"):
            raise ConfigError(f"headroom: unknown key {key!r}")
    gate = raw.get("io_psi_gate", False)
    if not isinstance(gate, bool):
        raise ConfigError("headroom.io_psi_gate: expected a boolean")
    io_max = raw.get("io_psi_max", 25.0)
    if isinstance(io_max, bool) or not isinstance(io_max, int | float) or io_max <= 0:
        raise ConfigError("headroom.io_psi_max: expected a number > 0")
    gate_pct = raw.get("psi_busy_gate_pct", 80.0)
    if isinstance(gate_pct, bool) or not isinstance(gate_pct, int | float) or not 0 <= gate_pct <= 100:
        raise ConfigError("headroom.psi_busy_gate_pct: expected a number from 0 to 100")
    kinds = raw.get("kinds", {})
    if not isinstance(kinds, dict):
        raise ConfigError("headroom.kinds: expected a table")
    for k, v in kinds.items():
        if k not in KINDS:
            raise ConfigError(f"headroom.kinds.{k}: unknown kind ({', '.join(KINDS)})")
        _check_kind_overrides(f"headroom.kinds.{k}", v)
    return HeadroomConfig(gate, float(io_max), float(gate_pct), dict(kinds))


def _parse_projects(projects, h: HeadroomConfig) -> HeadroomConfig:
    if not isinstance(projects, dict):
        raise ConfigError("projects: expected a table")
    merged = {p: {k: dict(v) for k, v in kinds.items()} for p, kinds in h.projects.items()}
    for name, body in projects.items():
        if not isinstance(body, dict):
            raise ConfigError(f"projects.{name}: expected a table")
        kinds = body.get("kinds", {})  # other keys of a project table belong to other features
        if not isinstance(kinds, dict):
            raise ConfigError(f"projects.{name}.kinds: expected a table")
        for k, v in kinds.items():
            if k not in KINDS:
                raise ConfigError(f"projects.{name}.kinds.{k}: unknown kind ({', '.join(KINDS)})")
            _check_kind_overrides(f"projects.{name}.kinds.{k}", v)
            merged.setdefault(name, {}).setdefault(k, {}).update(v)
    return replace(h, projects=merged)


def check_lock_name(where: str, name) -> str:
    """A lock file name: a plain `*.lock` name under the lock directory."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.lock", name):
        raise ConfigError(f"{where}: expected a plain file name ending in .lock")
    return name


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _profile(name: str, base: Profile, raw: dict) -> Profile:
    known = {f.name for f in fields(Profile)}
    for key in raw:
        if key not in known:
            raise ConfigError(f"profiles.{name}: unknown key {key!r}")
    if "max_implementers" in raw and "impl_max_quiet" not in raw:
        raw = {**raw, "impl_max_quiet": raw["max_implementers"]}  # follows unless given
    out = replace(base, **raw)
    for p in PARAMS:
        try:
            check_param(p, getattr(out, p))
        except ConfigError as e:
            raise ConfigError(f"profiles.{name}: {e}") from None
    for key in ("cargo_build_jobs", "vitest_max_workers", "gate_shard_budget"):
        v = getattr(out, key)
        if not _is_int(v) or v < 1:
            raise ConfigError(f"profiles.{name}.{key}: expected an integer >= 1")
    if not _is_int(out.impl_max_quiet) or not 0 <= out.impl_max_quiet <= out.max_implementers:
        raise ConfigError(f"profiles.{name}.impl_max_quiet: expected an integer 0..max_implementers")
    if isinstance(out.load_hold, bool) or not isinstance(out.load_hold, int | float) or out.load_hold <= 0:
        raise ConfigError(f"profiles.{name}.load_hold: expected a number > 0")
    if not isinstance(out.hold_heavy_slot, bool):
        raise ConfigError(f"profiles.{name}.hold_heavy_slot: expected a boolean")
    return out


_MEMGUARD_KEYS = {
    "enforce",
    "pre_gate_reap_gb",
    "log_path",
    "projects",
    "deny_containers",
    "legacy_snapshot",
    "pause_marker",
    "swap_free_min_mb",
    "horizon_samples",
}
_GUARD_KEYS = ("low_mb", "high_mb", "swap_mb", "resume_samples", "containers", "agent_cwd")


def _parse_memguard(raw) -> MemguardConfig:
    if not isinstance(raw, dict) or set(raw) - _MEMGUARD_KEYS:
        raise ConfigError(f"memguard: allowed keys are {', '.join(sorted(_MEMGUARD_KEYS))}")
    enforce = raw.get("enforce", False)
    if not isinstance(enforce, bool):
        raise ConfigError("memguard.enforce: expected a boolean")
    gb = raw.get("pre_gate_reap_gb", MemguardConfig.pre_gate_reap_gb)
    if isinstance(gb, bool) or not isinstance(gb, int | float) or not 0 <= gb <= 64:
        raise ConfigError("memguard.pre_gate_reap_gb: expected a number 0..64 (0 = off)")
    log_path = raw.get("log_path")
    if log_path is not None and (not isinstance(log_path, str) or not os.path.isabs(log_path)):
        raise ConfigError("memguard.log_path: expected an absolute file path")
    projects: dict[str, GuardProject] = {}
    table = raw.get("projects", {})
    if not isinstance(table, dict):
        raise ConfigError("memguard.projects: expected a table")
    for name, body in table.items():
        where = f"memguard.projects.{name}"
        if not isinstance(body, dict) or set(body) - set(_GUARD_KEYS):
            raise ConfigError(f"{where}: allowed keys are {', '.join(_GUARD_KEYS)}")
        base = projects.get(name)
        vals = {k: getattr(base, k) for k in _GUARD_KEYS} if base else {}
        vals.update(body)
        if "low_mb" not in vals or "high_mb" not in vals:
            raise ConfigError(f"{where}: low_mb and high_mb are required")
        for k in ("low_mb", "high_mb", "resume_samples"):
            if k in vals and (not _is_int(vals[k]) or vals[k] < 1):
                raise ConfigError(f"{where}.{k}: expected an integer >= 1")
        if vals.get("swap_mb") is not None and (not _is_int(vals["swap_mb"]) or vals["swap_mb"] < 1):
            raise ConfigError(f"{where}.swap_mb: expected an integer >= 1")
        if vals["high_mb"] - vals["low_mb"] < 2048:  # the resume level must clear the pause level
            raise ConfigError(f"{where}: high_mb must be at least 2048 MB above low_mb")
        if vals.get("containers") is not None and not isinstance(vals["containers"], str):
            raise ConfigError(f"{where}.containers: expected a string")
        if vals.get("containers") is not None:
            try:
                re.compile(vals["containers"])
            except re.error as e:
                raise ConfigError(f"{where}.containers: bad regex ({e})") from None
        cwd = vals.get("agent_cwd")
        if cwd is not None:
            if isinstance(cwd, str):
                cwd = [cwd]
            if not isinstance(cwd, list) or not cwd or not all(isinstance(c, str) for c in cwd):
                raise ConfigError(f"{where}.agent_cwd: expected an absolute path or a non-empty list of them")
            if not all(os.path.isabs(c) for c in cwd):
                raise ConfigError(f"{where}.agent_cwd: expected an absolute path")
        projects[name] = GuardProject(**vals)
    deny = raw.get("deny_containers", list(DENY_CONTAINERS))
    if not isinstance(deny, list) or not all(isinstance(g, str) and g for g in deny):
        raise ConfigError("memguard.deny_containers: expected a list of name globs")
    snap = raw.get("legacy_snapshot")
    if snap is not None:
        snap = _table_of_strings("memguard.legacy_snapshot", snap, ("prefix", "marker", "project"))
        if not os.path.isabs(snap["prefix"]):
            raise ConfigError("memguard.legacy_snapshot.prefix: expected an absolute path prefix")
        snap = LegacySnapshot(**snap)
    marker = raw.get("pause_marker")
    if marker is not None:
        marker = _table_of_strings("memguard.pause_marker", marker, ("file", "project"))
        if "/" in marker["file"] or marker["file"] in (".", ".."):
            raise ConfigError("memguard.pause_marker.file: expected a plain file name")
        marker = PauseMarker(**marker)
    swap_free = raw.get("swap_free_min_mb", MemguardConfig.swap_free_min_mb)
    if not _is_int(swap_free) or not 0 <= swap_free <= 1048576:
        raise ConfigError("memguard.swap_free_min_mb: expected an integer 0..1048576 (0 = off)")
    horizon = raw.get("horizon_samples", MemguardConfig.horizon_samples)
    if not _is_int(horizon) or not 0 <= horizon <= 12:
        raise ConfigError("memguard.horizon_samples: expected an integer 0..12 (0 = off)")
    return MemguardConfig(
        enforce, float(gb), log_path, projects, tuple(deny), snap, marker, swap_free, horizon
    )


def _table_of_strings(where: str, raw, keys: tuple[str, ...]) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(keys):
        raise ConfigError(f"{where}: expected a table with the keys {', '.join(keys)}")
    for k in keys:
        if not isinstance(raw[k], str) or not raw[k] or "\0" in raw[k]:
            raise ConfigError(f"{where}.{k}: expected a non-empty string")
    return dict(raw)


def _parse_principal(raw) -> PrincipalConfig:
    keys = ("ancestor_deny", "deny_cgroups")
    if not isinstance(raw, dict) or set(raw) - set(keys):
        raise ConfigError(f"principal: allowed keys are {', '.join(keys)}")
    for k in keys:
        v = raw.get(k, [])
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            raise ConfigError(f"principal.{k}: expected a list of non-empty strings")
    for rx in raw.get("ancestor_deny", []):
        try:
            re.compile(rx)
        except re.error as e:
            raise ConfigError(f"principal.ancestor_deny: bad regex {rx!r} ({e})") from None
    for cg in raw.get("deny_cgroups", []):
        if not cg.startswith("/"):
            raise ConfigError("principal.deny_cgroups: expected cgroup paths starting with '/'")
    return PrincipalConfig(tuple(raw.get("ancestor_deny", [])), tuple(raw.get("deny_cgroups", [])))


def _parse_reaper(raw) -> ReaperConfig:
    if not isinstance(raw, dict) or set(raw) - {"enforce"}:
        raise ConfigError("reaper: expected a table with only the key 'enforce'")
    if not isinstance(raw.get("enforce", False), bool):
        raise ConfigError("reaper.enforce: expected a boolean")
    return ReaperConfig(raw.get("enforce", False))


PROJECT_CAP_MIN_MB = 1024  # a per-project cap below 1 GB would kill ordinary builds


def _parse_backstop(raw, projects=None, guard_projects=None) -> BackstopConfig:
    keys = ("enabled", "memory_max_mb", "memory_swap_max_mb", "cap_margin_mb", "project_memory_max_mb",
            "project_memory_high_pct", "leak_alert_mb", "leak_alert_min", "leftover_report_mb")  # fmt: skip
    if not isinstance(raw, dict) or set(raw) - set(keys):
        raise ConfigError(f"backstop: allowed keys are {', '.join(keys)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("backstop.enabled: expected a boolean")
    mem, swap = raw.get("memory_max_mb"), raw.get("memory_swap_max_mb")
    if mem is not None and (not _is_int(mem) or mem < BACKSTOP_MIN_MB):
        raise ConfigError(f"backstop.memory_max_mb: expected an integer >= {BACKSTOP_MIN_MB} (4 GB)")
    if swap is not None and (not _is_int(swap) or swap < 0):
        raise ConfigError("backstop.memory_swap_max_mb: expected an integer >= 0")
    if enabled and (mem is None or swap is None):
        raise ConfigError(
            "backstop.enabled needs both memory_max_mb and memory_swap_max_mb (no built-in values)"
        )
    margin = raw.get("cap_margin_mb", BackstopConfig.cap_margin_mb)
    if not _is_int(margin) or not 0 <= margin <= 65536:
        raise ConfigError("backstop.cap_margin_mb: expected an integer 0..65536")
    d = BackstopConfig()

    def cap(where: str, value) -> int:
        if not _is_int(value) or value < 0 or 0 < value < PROJECT_CAP_MIN_MB:
            raise ConfigError(f"{where}: expected 0 (no cap) or an integer >= {PROJECT_CAP_MIN_MB}")
        if value and mem is None:
            raise ConfigError(f"{where}: a per-project cap needs backstop.memory_max_mb")
        if value and value > mem:
            raise ConfigError(f"{where}: expected at most backstop.memory_max_mb ({mem})")
        return value

    default_cap = cap("backstop.project_memory_max_mb", raw.get("project_memory_max_mb", 0))
    overrides = {}
    for name, body in (projects or {}).items():
        if isinstance(body, dict) and "memory_max_mb" in body:
            overrides[name] = cap(f"projects.{name}.memory_max_mb", body["memory_max_mb"])
    names = sorted(set(projects or {}) | set(guard_projects or {}))
    pct = raw.get("project_memory_high_pct", d.project_memory_high_pct)
    if not _is_int(pct) or not 50 <= pct <= 100:
        raise ConfigError("backstop.project_memory_high_pct: expected an integer 50..100")
    vals = {}
    for k, hi in (("leak_alert_mb", 1048576), ("leak_alert_min", 1440), ("leftover_report_mb", 1048576)):
        vals[k] = raw.get(k, getattr(d, k))
        if not _is_int(vals[k]) or not 1 <= vals[k] <= hi:
            raise ConfigError(f"backstop.{k}: expected an integer 1..{hi}")
    return BackstopConfig(
        enabled, mem, swap, margin, default_cap, pct, tuple((n, overrides.get(n)) for n in names), **vals
    )


def _parse_strays(raw) -> StraysConfig:
    keys = ("enabled", "enforce", "check_s", "min_age_s", "min_cpu_pct", "exclude_cgroups")
    if not isinstance(raw, dict) or set(raw) - set(keys):
        raise ConfigError(f"strays: allowed keys are {', '.join(keys)}")
    d = StraysConfig()
    for k in ("enabled", "enforce"):
        if not isinstance(raw.get(k, getattr(d, k)), bool):
            raise ConfigError(f"strays.{k}: expected a boolean")
    check_s = raw.get("check_s", d.check_s)
    if not _is_int(check_s) or check_s < STRAYS_MIN_CHECK_S:
        raise ConfigError(f"strays.check_s: expected an integer >= {STRAYS_MIN_CHECK_S} (seconds)")
    min_age = raw.get("min_age_s", d.min_age_s)
    if not _is_int(min_age) or min_age < 0:
        raise ConfigError("strays.min_age_s: expected an integer >= 0 (seconds)")
    cpu = raw.get("min_cpu_pct", d.min_cpu_pct)
    if isinstance(cpu, bool) or not isinstance(cpu, int | float) or not 0 < cpu <= 10000:
        raise ConfigError("strays.min_cpu_pct: expected a number > 0 (percent of one core)")
    ex = raw.get("exclude_cgroups", [])
    if not isinstance(ex, list) or not all(isinstance(g, str) and g[:1] in ("/", "*") for g in ex):
        raise ConfigError("strays.exclude_cgroups: expected a list of cgroup globs starting with '/' or '*'")
    return StraysConfig(
        raw.get("enabled", d.enabled), raw.get("enforce", d.enforce), check_s, min_age, cpu, tuple(ex)
    )


def _parse_audit(raw) -> AuditConfig:
    if not isinstance(raw, dict) or set(raw) - {"max_mb", "keep"}:
        raise ConfigError("audit: allowed keys are max_mb, keep")
    d = AuditConfig()
    max_mb, keep = raw.get("max_mb", d.max_mb), raw.get("keep", d.keep)
    if not _is_int(max_mb) or max_mb < 0:
        raise ConfigError("audit.max_mb: expected an integer >= 0 (0 = no rotation)")
    if not _is_int(keep) or keep < 1:
        raise ConfigError("audit.keep: expected an integer >= 1")
    return AuditConfig(max_mb, keep)


def parse_config(text: str) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML: {e}") from None
    for key in raw:
        if key not in (
            "default_profile",
            "profiles",
            "headroom",
            "projects",
            "slots",
            "rest",
            "ui",
            "ha",
            "compat",
            "governor",
            "memguard",
            "reaper",
            "backstop",
            "principal",
            "strays",
            "keys",
            "audit",
            "light",
            "image",
            "quiet",
            "compile",
            "heavy",
            "backoff",
            "day",
            "levels",
            "host",
            "fleet",
            "jobs",
        ):
            raise ConfigError(f"unknown key {key!r}")
    profiles = dict(BUILTIN_PROFILES)
    for name, p in raw.get("profiles", {}).items():
        if name not in BUILTIN_PROFILES:
            raise ConfigError(f"profiles.{name}: unknown profile (silent, balanced, boost, drain)")
        if not isinstance(p, dict):
            raise ConfigError(f"profiles.{name}: expected a table")
        profiles[name] = _profile(name, BUILTIN_PROFILES[name], p)
    default = raw.get("default_profile", "balanced")
    if default not in profiles:
        raise ConfigError(f"default_profile {default!r} is not a profile")
    slots = raw.get("slots", {})
    if not isinstance(slots, dict) or set(slots) - {"enforce", "compile_lock"}:
        raise ConfigError("slots: allowed keys are enforce, compile_lock")
    if not isinstance(slots.get("enforce", False), bool):
        raise ConfigError("slots.enforce: expected a boolean")
    compile_lock = slots.get("compile_lock")
    if compile_lock is not None:
        check_lock_name("slots.compile_lock", compile_lock)
    governor = raw.get("governor", {})
    if not isinstance(governor, dict) or set(governor) - {"enforce"}:
        raise ConfigError("governor: expected a table with only the key 'enforce'")
    if not isinstance(governor.get("enforce", False), bool):
        raise ConfigError("governor.enforce: expected a boolean")
    headroom = _parse_projects(raw.get("projects", {}), _parse_headroom(raw.get("headroom", {})))
    return Config(
        default, profiles, slots.get("enforce", False), compile_lock, headroom,
        _parse_rest(raw.get("rest", {})),
        _parse_ha(raw.get("ha", {})), _parse_compat(raw.get("compat", {})), governor.get("enforce", False),
        _parse_memguard(raw.get("memguard", {})), _parse_reaper(raw.get("reaper", {})),
        _parse_backstop(raw.get("backstop", {}), raw.get("projects", {}),
                        (raw.get("memguard") or {}).get("projects")),
        _parse_principal(raw.get("principal", {})),
        _parse_strays(raw.get("strays", {})), _parse_keys(raw.get("keys", {})),
        _parse_audit(raw.get("audit", {})),
        light=_parse_light(raw.get("light", {})),
        image=_parse_image(raw.get("image", {})),
        quiet=_parse_quiet(raw.get("quiet", {})),
        compile=_parse_compile(raw.get("compile", {})),
        heavy=_parse_compile(raw.get("heavy", {}), "heavy", HeavyConfig),
        backoff=_parse_backoff(raw.get("backoff", {})),
        day=_parse_day(raw.get("day", {})),
        levels=_parse_levels(raw.get("levels", {})),
        host=_parse_host(raw.get("host", {})),
        fleet=_parse_fleet(raw.get("fleet", [])),
        ui=_parse_ui(raw.get("ui", {})),
        jobs=_parse_jobs(raw.get("jobs", {}), raw.get("projects", {})),
    )  # fmt: skip


def load_config(path: str | None) -> Config:
    """A missing file means the built-in defaults."""
    if not path:
        return Config()
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return Config()
    return parse_config(text)


def _flatten(value, prefix: str = "") -> dict[str, object]:
    if is_dataclass(value) and not isinstance(value, type):
        items = [(f.name, getattr(value, f.name)) for f in fields(value)]
    elif isinstance(value, dict):
        items = [(str(k), v) for k, v in value.items()]
    else:
        return {prefix: value}
    out: dict[str, object] = {}
    for k, v in items:
        out.update(_flatten(v, f"{prefix}.{k}" if prefix else k))
    return out


def changed_keys(old: Config, new: Config) -> list[str]:
    """Dotted paths of the settings that differ between two configs (a whole table that appears or goes)."""
    a, b = _flatten(old), _flatten(new)
    return sorted(k for k in a.keys() | b.keys() if a.get(k, _MISSING) != b.get(k, _MISSING))


_MISSING = object()
