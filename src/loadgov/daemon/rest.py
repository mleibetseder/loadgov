"""REST control surface for Home Assistant: a minimal HTTP/1.1 server on asyncio, stdlib only.

One request per connection (`Connection: close`), JSON bodies only. Every caller holds a named token:
scope `owner` acts as the owner through the same `Daemon._mutate` path as the socket, so restriction rules
and the audit apply identically; scope `read` may only GET. The client name is in the audit line and the
log lines. The listener is a supervised task: a bind or token problem never stops the daemon.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote

from loadgov.config import ConfigError, RestConfig, check_rest_bind
from loadgov.daemon import runs_api
from loadgov.host.procfs import HostFS
from loadgov.workflow.records import RunStore, default_runs_dir

log = logging.getLogger("loadgovd.rest")

DEFAULT_TOKENS_FILE = "/etc/loadgov/tokens.env"
TOKEN_VAR = "LOADGOV_REST_TOKEN"
CLIENT_VAR = "LOADGOV_REST_CLIENT"  # one line per named client: `<name> <token> scope=owner|read`
DEFAULT_CLIENT = "default"  # the client of the single LOADGOV_REST_TOKEN line (scope owner)
CLIENT_NAME = re.compile(r"^[a-z0-9-]{1,32}$")
SCOPES = ("owner", "read")
MIN_TOKEN_CHARS = 43  # secrets.token_urlsafe(32): 32 random bytes
MAX_HEADER_BYTES = 8 * 1024
MAX_BODY_BYTES = 16 * 1024
READ_TIMEOUT_S = 10  # whole request, body included
HEADER_TIMEOUT_S = 5
BACKOFF_S = (2.0, 60.0)

REASONS = {
    200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
    405: "Method Not Allowed", 408: "Request Timeout", 409: "Conflict", 413: "Payload Too Large",
    422: "Unprocessable Entity",
    429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable",
}  # fmt: skip
SET_KEYS = {
    "profile", "max_cores", "target_cpu_pct", "load_max", "max_implementers", "max_reviewers", "max_light",
    "ram_floor_gb",
    "ttl", "until", "reason", "project",
    "image_window", "image_timezone", "image_beta_interval_h", "image_clear",
    "quiet_enabled", "quiet_window", "quiet_timezone", "quiet_max_cores", "quiet_clear",
    "compile_day_width", "compile_day_window", "compile_timezone", "compile_day_clear",
    "heavy_day_width", "heavy_day_window", "heavy_timezone", "heavy_day_clear",
    "day_enabled", "day_window", "day_timezone", "day_max_cores", "day_cpu_pct", "day_clear",
}  # fmt: skip
POST_KEYS = {
    "/v1/set": SET_KEYS,
    "/v1/reset": {"params", "all", "reason"},
    "/v1/ceiling": {"profile", "reason", "ttl", "until", "clear"},
    "/v1/action": {"action", "reason"},
    "/v1/cancel-holder": {"slot", "confirm", "reason"},
    "/v1/hold": {"on", "slot", "reason"},
    "/v1/freeze": {"project", "reason", "ttl"},
    "/v1/unfreeze": {"project", "reason"},
    "/v1/reap": {"reason"},
    "/v1/stray/kill": {"pid", "start_time", "reason"},
    "/v1/image/now": {"id", "reason"},
    "/v1/image/cancel": {"id"},
}
GET_PATHS = ("/v1/status", "/v1/fleet")  # plus /v1/runs and below (runs_api): all a `read` token may use
ACTION_RE = re.compile(r"^profile=([a-z][a-z0-9_-]*)$")


class TokenError(Exception):
    pass


def read_env_values(path: str, var: str) -> list[str]:
    """Every value of `var` in a 0600 env file, in file order; raise TokenError when it cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as e:
        raise TokenError(f"cannot read tokens file {path}: {e.strerror}") from None
    with os.fdopen(fd) as f:
        mode = os.fstat(f.fileno()).st_mode & 0o777
        if mode & 0o077:
            raise TokenError(f"tokens file {path} is accessible by group/other (mode {mode:04o}); chmod 600")
        try:
            lines = f.read().splitlines()
        except (OSError, UnicodeDecodeError) as e:
            raise TokenError(f"cannot read tokens file {path}: {e}") from None
    values = []
    for line in lines:
        line = line.strip().removeprefix("export ").strip()
        if line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.strip() == var:
            values.append(val.strip().strip("\"'"))
    return values


def read_env_value(path: str, var: str) -> str | None:
    """The last value of `var` (None when unset); raise TokenError when the file cannot be read."""
    values = read_env_values(path, var)
    return values[-1] if values else None


def _check_token(value: str, what: str) -> bytes:
    if len(value) < MIN_TOKEN_CHARS or not value.isascii() or any(c.isspace() for c in value):
        raise TokenError(f"{what} must be at least 32 random bytes ({MIN_TOKEN_CHARS}+ URL-safe characters)")
    return value.encode()


def load_token(path: str) -> bytes:
    """Read LOADGOV_REST_TOKEN from a 0600 env file; raise TokenError with a clear message."""
    value = read_env_value(path, TOKEN_VAR)
    if value is None:
        raise TokenError(f"{TOKEN_VAR} is not set in {path}")
    return _check_token(value, TOKEN_VAR)


@dataclass(frozen=True)
class Client:
    name: str
    token: bytes
    scope: str


def load_clients(path: str) -> list[Client]:
    """The REST clients of a 0600 env file: the single `LOADGOV_REST_TOKEN` line is client `default` (scope
    `owner`); each `LOADGOV_REST_CLIENT=<name> <token> scope=owner|read` line is a named one. Names and tokens
    are unique. A bad entry raises TokenError (the message never holds a token)."""
    clients, labels = [], []
    if read_env_value(path, TOKEN_VAR) is not None:
        clients.append(Client(DEFAULT_CLIENT, load_token(path), "owner"))
        labels.append(TOKEN_VAR)
    for i, raw in enumerate(read_env_values(path, CLIENT_VAR), 1):
        parts = raw.split()
        where = f"{CLIENT_VAR} entry {i}"
        if len(parts) != 3 or not parts[2].startswith("scope="):
            raise TokenError(f"{where}: expected `<name> <token> scope=owner|read`")
        name, token, scope = parts[0], parts[1], parts[2][len("scope=") :]
        if not CLIENT_NAME.match(name):
            raise TokenError(f"{where}: the name must match [a-z0-9-]{{1,32}}")
        if scope not in SCOPES:
            raise TokenError(f"{where}: scope must be one of {', '.join(SCOPES)}")
        clients.append(Client(name, _check_token(token, f"{where} token"), scope))
        labels.append(where)
    if not clients:
        raise TokenError(f"{TOKEN_VAR} is not set in {path}")
    for field, what in (("name", "duplicate client name {v!r}"), ("token", "a token shared by two clients")):
        first: dict = {}
        for c, label in zip(clients, labels, strict=True):
            v = getattr(c, field)
            if v in first:
                raise TokenError(f"{what.format(v=v if field == 'name' else '')}: {label} repeats {first[v]}")
            first[v] = label
    return clients


class RateLimiter:
    """Token bucket over all callers: `rate` requests per second, burst of one second."""

    def __init__(self, rate: float, clock=time.monotonic):
        self.rate, self.clock = rate, clock
        self.burst = max(1.0, rate)
        self.tokens, self.last = self.burst, clock()

    def allow(self) -> bool:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


def _norm(addr: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def status_for(reply: dict) -> int:
    if reply.get("ok"):
        return 200
    if reply.get("refused"):
        return 409
    return {"not_found": 404, "starting": 503, "not_ready": 503, "internal": 500}.get(reply.get("error"), 400)


class RestServer:
    """HTTP handler plus supervisor. `daemon` needs `.dispatch(req)` and `.rest_call(op, args, peer)`."""

    def __init__(
        self,
        daemon,
        cfg: RestConfig,
        tokens_file: str = DEFAULT_TOKENS_FILE,
        fs: HostFS | None = None,
        *,
        clock=time.monotonic,
        backoff: tuple[float, float] = BACKOFF_S,
        # Test-only: never reachable from config or the command line.
        own_addresses: set[str] | None = None,
        allow_loopback: bool = False,
        peer_addr: str | None = None,
        runs_dir: str | None = None,  # the run records (`[ui] runs_dir`); None: the default directory
    ):
        self.daemon, self.cfg, self.tokens_file = daemon, cfg, tokens_file
        self.fs = fs or getattr(daemon, "fs", None) or HostFS()
        self.backoff = backoff
        self._own, self._allow_loopback, self._peer_override = own_addresses, allow_loopback, peer_addr
        self._allow = [ipaddress.ip_network(a, strict=False) for a in cfg.allow]
        self._limiter = RateLimiter(cfg.rate_per_s, clock)
        self._clients: list[Client] = []
        self.tokens_warning: str | None = None  # why the last reload refused the tokens file (no token in it)
        self.runs_dir = runs_dir
        self._active = 0
        self._per_source: dict[str, int] = {}
        self.state, self.error, self.port = ("down" if cfg.enabled else "disabled"), None, cfg.port

    @property
    def source_cap(self) -> int:
        """Connections one source address may hold at once: half of `max_connections`, at least one."""
        return max(1, self.cfg.max_connections // 2)

    def status(self) -> dict:
        return {
            "enabled": self.cfg.enabled,
            "state": self.state,
            "error": self.error,
            "bind": self.cfg.bind,
            "port": self.port,
            "tokens_warning": self.tokens_warning,
        }

    def _down(self, error: str) -> None:
        if (self.state, self.error) != ("down", error):
            log.warning("rest down: %s", error)
        self.state, self.error = "down", error

    async def supervise(self) -> None:
        """Run until cancelled; any failure retries with backoff and leaves the daemon alone."""
        delay = self.backoff[0]
        while True:
            try:
                if not self._allow_loopback:
                    check_rest_bind(self.cfg.bind, self.cfg.allow_private_bridge)
                self._clients = load_clients(self.tokens_file)
                server = await asyncio.start_server(
                    self._handle, self.cfg.bind, self.cfg.port, limit=MAX_HEADER_BYTES
                )
            except (TokenError, ConfigError, OSError) as e:
                self._down(str(e))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # keep supervising whatever went wrong
                log.exception("rest start failed")
                self._down(f"{type(e).__name__}: {e}")
            else:
                self.port = server.sockets[0].getsockname()[1]
                self.state, self.error = "up", None
                log.info("rest listening on %s:%d", self.cfg.bind, self.port)
                delay = self.backoff[0]
                try:
                    await server.serve_forever()
                except asyncio.CancelledError:
                    server.close()
                    raise
                except Exception as e:
                    log.exception("rest listener failed")
                    self._down(f"{type(e).__name__}: {e}")
                finally:
                    server.close()
                continue
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.backoff[1])

    # --- request handling ---

    def _peer_refusal(self, peer: str) -> str | None:
        ip = _norm(peer)
        if ip is None:
            return "unparseable source address"
        try:
            own = self._own if self._own is not None else self.fs.local_addresses()
        except OSError as e:  # fail closed: without the address table nobody can be told from the host
            self.error = f"cannot read the host's addresses ({e}); refusing requests"
            return "host addresses unknown"
        if self.error and self.error.startswith("cannot read the host's addresses"):
            self.error = None
        if not self._allow_loopback:  # (test-only mode binds loopback, which is the peer)
            own = {*own, self.cfg.bind}
        if (ip.is_loopback and not self._allow_loopback) or str(ip) in own:
            return "requests from this host are refused"  # even with a valid token
        if self._allow and not any(ip in net for net in self._allow):
            return "source address is not allowed"
        return None

    def reload_tokens(self) -> None:
        """Re-read the tokens file (SIGHUP). A file that cannot be read keeps the clients in use. Only while
        the listener is up: otherwise `supervise` loads the file on its next start anyway."""
        if self.state != "up":
            return
        try:
            clients = load_clients(self.tokens_file)
        except TokenError as e:
            log.error("rest: tokens not reloaded, keeping the current ones: %s", e)
            self.tokens_warning = f"tokens file refused at reload, current tokens kept: {e}"
            self.daemon.rest_tokens_refused(str(e))
            return
        self.tokens_warning = None
        if clients != self._clients:
            log.info("rest: tokens reloaded: %s", ", ".join(f"{c.name}({c.scope})" for c in clients))
        self._clients = clients

    def _authorize(self, header: str | None) -> Client | None:
        """The client whose token the request presents. Every entry is compared and the match is picked
        after the loop, so the time does not say which entry (if any) matched."""
        scheme, _, given = (header or "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        try:
            given_b = given.strip().encode("latin-1")
        except UnicodeEncodeError:
            return None
        found = None
        for c in self._clients:
            if hmac.compare_digest(given_b, c.token) and found is None:
                found = c
        return found

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peername = writer.get_extra_info("peername")
        src = self._peer_override or (peername[0] if peername else "")
        # over the cap, or over one source's share of it (half, at least one): close at once, read nothing
        if self._active >= self.cfg.max_connections or self._per_source.get(src, 0) >= self.source_cap:
            writer.transport.abort()
            return
        self._active += 1
        self._per_source[src] = self._per_source.get(src, 0) + 1
        try:
            await self._handle_one(reader, writer)
        finally:
            self._active -= 1
            if self._per_source[src] <= 1:
                del self._per_source[src]
            else:
                self._per_source[src] -= 1

    async def _handle_one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            peername = writer.get_extra_info("peername")
            peer = self._peer_override or (peername[0] if peername else "")
            try:
                code, body, extra = await asyncio.wait_for(self._serve(reader, peer), READ_TIMEOUT_S)
            except TimeoutError:
                code, body, extra = 408, {"ok": False, "error": "timeout", "message": "read timeout"}, {}
            except Exception:  # a bad request must not take the listener down
                log.exception("rest request failed")
                code, body, extra = 500, {"ok": False, "error": "internal", "message": "internal error"}, {}
            payload = json.dumps(body, separators=(",", ":")).encode()
            head = [f"HTTP/1.1 {code} {REASONS.get(code, 'Error')}", "Content-Type: application/json",
                    f"Content-Length: {len(payload)}", "Connection: close"]  # fmt: skip
            head += [f"{k}: {v}" for k, v in extra.items()]
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + payload)
            await writer.drain()
            if code >= 400 and code != 408:  # swallow what the client still sends, so close() cannot reset
                with contextlib.suppress(TimeoutError, ConnectionError, OSError):
                    await asyncio.wait_for(reader.read(65536), 0.2)
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    @staticmethod
    def _err(code: int, error: str, message: str, extra: dict | None = None):
        return code, {"ok": False, "error": error, "message": message}, extra or {}

    async def _serve(self, reader: asyncio.StreamReader, peer: str):
        why = self._peer_refusal(peer)
        if why:
            log.warning("rest: refused %s: %s", peer, why)
            return self._err(403, "forbidden", why)  # nothing of the request is read or trusted
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S)
        except (asyncio.LimitOverrunError, asyncio.IncompleteReadError) as e:
            if isinstance(e, asyncio.LimitOverrunError):
                return self._err(413, "too_large", f"header block over {MAX_HEADER_BYTES} bytes")
            return self._err(400, "bad_request", "incomplete request")
        if len(raw) > MAX_HEADER_BYTES:
            return self._err(413, "too_large", f"header block over {MAX_HEADER_BYTES} bytes")
        try:
            lines = raw[:-4].decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ")
            headers = {}
            for ln in lines[1:]:
                k, sep, v = ln.partition(":")
                if not sep or not k or k != k.strip():
                    raise ValueError(ln)
                headers[k.lower()] = v.strip()
        except ValueError:
            return self._err(400, "bad_request", "malformed request")
        if not version.startswith("HTTP/1."):
            return self._err(400, "bad_request", "HTTP/1.x only")
        client = self._authorize(headers.get("authorization"))
        if client is None:
            log.warning("rest: 401 from %s", peer)  # never the presented token
            return self._err(401, "unauthorized", "bearer token required", {"WWW-Authenticate": "Bearer"})
        if not self._limiter.allow():
            return self._err(429, "rate_limited", "too many requests", {"Retry-After": "1"})
        path, _, query = target.partition("?")
        log.debug("rest: %s %s from %s client=%s", method, path, peer, client.name)
        if client.scope == "read" and method != "GET":  # before routing: every non-GET, known path or not
            log.warning("rest: 403 read_only: %s %s from %s client=%s", method, path, peer, client.name)
            self.daemon.rest_refused(client.name, peer, method, path)
            return self._err(403, "read_only", "this token may only read (GET)")
        if path in GET_PATHS:
            if method != "GET":
                return self._err(405, "method_not_allowed", "use GET", {"Allow": "GET"})
            reply = self.daemon.dispatch({"v": 1, "op": path.rsplit("/", 1)[1]})
            return status_for(reply), reply, {}
        if path == "/v1/runs" or path.startswith("/v1/runs/"):
            if method != "GET":
                return self._err(405, "method_not_allowed", "use GET", {"Allow": "GET"})
            parts = [unquote(s) for s in path[len("/v1/") :].split("/")]
            store = RunStore(self.runs_dir or default_runs_dir())
            code, body = await asyncio.to_thread(runs_api.serve, store, parts, parse_qs(query), "rest")
            return code, body, {}
        if path not in POST_KEYS:
            return self._err(404, "not_found", f"no such path {path}")
        if method != "POST":
            return self._err(405, "method_not_allowed", "use POST", {"Allow": "POST"})
        args = await self._read_json(reader, headers)
        if isinstance(args, tuple):  # an error response
            return args
        unknown = sorted(set(args) - POST_KEYS[path])
        if unknown:
            return self._err(400, "bad_request", f"unknown field(s): {', '.join(unknown)}")
        op = self._op_for(path, args, peer)
        if len(op) == 3:  # an error response
            return op
        reply = self.daemon.rest_call(op[0], op[1], peer, client.name)
        return status_for(reply), reply, {}

    async def _read_json(self, reader: asyncio.StreamReader, headers: dict):
        if "transfer-encoding" in headers:
            return self._err(400, "bad_request", "Transfer-Encoding is not supported; send Content-Length")
        cl = headers.get("content-length", "0")
        if not (cl.isascii() and cl.isdigit()):
            return self._err(400, "bad_request", "bad Content-Length")
        n = int(cl)
        if n > MAX_BODY_BYTES:
            return self._err(413, "too_large", f"body over {MAX_BODY_BYTES} bytes")
        try:
            data = await reader.readexactly(n) if n else b""
        except asyncio.IncompleteReadError:
            return self._err(400, "bad_request", "body shorter than Content-Length")
        if not data.strip():
            return {}
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):
            return self._err(400, "bad_request", "body is not valid JSON")
        if not isinstance(obj, dict):
            return self._err(400, "bad_request", "body must be a JSON object")
        return obj

    def _op_for(self, path: str, args: dict, peer: str):
        """(op, args) for the daemon, or an error response tuple."""
        if path in ("/v1/set", "/v1/reset", "/v1/ceiling") and args.get("reason") is None:
            args["reason"] = f"REST {path.rsplit('/', 1)[1]} from {peer}"  # the socket still requires one
        if path in ("/v1/freeze", "/v1/unfreeze", "/v1/reap"):
            return path.rsplit("/", 1)[1], args
        if path == "/v1/cancel-holder":
            return "cancel_holder", args
        if path == "/v1/stray/kill":
            return "stray_kill", args
        if path in ("/v1/image/now", "/v1/image/cancel"):
            if not isinstance(args.get("id"), int) or isinstance(args.get("id"), bool):
                return self._err(400, "bad_request", "id (integer) is required")
            if path.endswith("now"):
                reason = args.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    return self._err(400, "bad_request", "reason (non-empty string) is required")
                return "image_now", args
            return "image_cancel", args
        if path == "/v1/hold":
            on = args.pop("on", None)
            if not isinstance(on, bool):
                return self._err(400, "bad_request", "on (boolean) is required")
            return "hold", {**args, "state": "on" if on else "off"}
        if path == "/v1/set":
            return "set", args
        if path == "/v1/reset":
            return "reset", args
        if path == "/v1/ceiling":
            clear = args.pop("clear", None)
            if clear is not None and not isinstance(clear, bool):
                return self._err(400, "bad_request", "clear must be a boolean")
            if clear:
                if set(args) - {"reason"}:
                    return self._err(400, "bad_request", "clear takes only a reason")
                return "ceiling_clear", args
            if not isinstance(args.get("profile"), str):
                return self._err(400, "bad_request", "profile (string) or clear: true is required")
            return "ceiling_set", args
        action = args.get("action")  # /v1/action
        m = ACTION_RE.match(action) if isinstance(action, str) else None
        if not m:
            return self._err(400, "bad_request", "action must be profile=<name>")
        reason = args.get("reason")
        if reason is not None and not isinstance(reason, str):
            return self._err(400, "bad_request", "reason must be a string")
        return "set", {"profile": m.group(1), "reason": reason or f"REST action {action}"}
