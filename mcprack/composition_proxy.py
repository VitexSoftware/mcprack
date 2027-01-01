"""Per-user FastMCP composition processes for the aggregate MCP endpoint."""

import argparse
import contextlib
import contextvars
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import user_proxy

logger = logging.getLogger(__name__)

STATE_DIR = user_proxy.STATE_DIR / "compositions"
IDLE_TIMEOUT = 900
HEALTH_RECHECK_INTERVAL = user_proxy.HEALTH_RECHECK_INTERVAL


class CompositionProxyError(RuntimeError):
    def __init__(self, message, public_message=None):
        super().__init__(message)
        self.public_message = public_message or "The aggregated MCP endpoint could not be started. Please try again."


def _ensure_state_dir():
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError:
        pass


# One composition per user (their selection) plus one per aggregate preset
# they use ("u7" and "u7p3"): a preset is a named subset of servers with its
# own URL, so a small model can be given only the tools its task needs.
_STATE_NAME = re.compile(r"^u(\d+)(?:p(\d+))?-composition\.pid$")


def _key(user_id, preset_id=None):
    return f"u{int(user_id)}" if preset_id is None else f"u{int(user_id)}p{int(preset_id)}"


def _paths(user_id, preset_id=None):
    base = STATE_DIR / f"{_key(user_id, preset_id)}-composition"
    return {
        "config": base.with_suffix(".json"),
        "meta": base.with_suffix(".meta.json"),
        "pid": base.with_suffix(".pid"),
        "port": base.with_suffix(".port"),
        "last_used": base.with_suffix(".last_used"),
        "healthy_at": base.with_suffix(".healthy_at"),
        "log": base.with_suffix(".log"),
    }


@contextlib.contextmanager
def _serialized(user_id, wait_seconds=None, preset_id=None):
    _ensure_state_dir()
    lock_path = STATE_DIR / f"{_key(user_id, preset_id)}-composition.lock"
    wait = user_proxy.LOCK_WAIT_TIMEOUT if wait_seconds is None else wait_seconds
    deadline = time.monotonic() + wait
    with open(lock_path, "a") as lock_file:
        os.fchmod(lock_file.fileno(), 0o600)
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CompositionProxyError("Timed out waiting for the user's composition process lock")
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _read_text(path):
    try:
        return path.read_text()
    except OSError:
        return None


def _process_is_ours(pid, config_path):
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
            arguments = handle.read().split(b"\0")
    except (OSError, ValueError):
        return None
    return os.fsencode(str(config_path)) in arguments


def _read_pid(path):
    raw = _read_text(path)
    if not raw:
        return None
    try:
        pid = int(raw.strip())
    except ValueError:
        return None
    if _process_is_ours(pid, path.with_suffix(".json")) is False:
        logger.warning("composition pid recorded in %s no longer belongs to mcprack", path)
        return None
    return pid


def _read_port(path):
    try:
        port = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _write_private(path, value):
    user_proxy._write_private(path, value)


def _clear(paths):
    for key in ("pid", "port", "meta", "config", "healthy_at"):
        try:
            paths[key].unlink()
        except OSError:
            pass


def _base_port(user_id, preset_id=None):
    # Presets start their search elsewhere than the user's own aggregate so
    # that the two rarely compete for the same port.
    return user_proxy._port_for(user_id, 0 if preset_id is None else 50000 + int(preset_id))


def _find_port(user_id, preset_id=None):
    base = _base_port(user_id, preset_id)
    for offset in range(user_proxy._PORT_SEARCH_RANGE):
        port = base + offset
        if user_proxy._is_port_available(port):
            return port
    raise CompositionProxyError("No free local port is available for this user's composition")


def ensure_user_composition_proxy(user_id, connectors, fingerprint, preset_id=None):
    """Return the port of a healthy composition of `connectors`: the user's
    selection, or with `preset_id` one of their aggregate presets."""
    if not connectors:
        raise CompositionProxyError("No servers are selected for this composition")

    paths = _paths(user_id, preset_id)
    # The child gets no MCPRACK_* variable (user_proxy._child_environment), so
    # its settings travel in its config file.
    config = json.dumps(
        {
            "servers": connectors,
            "backend_timeout": configured_backend_timeout(),
            "stable_tools": configured_stable_tools(),
        },
        sort_keys=True,
    )
    fingerprint = str(fingerprint)
    with _serialized(user_id, preset_id=preset_id):
        pid = _read_pid(paths["pid"])
        port = _read_port(paths["port"]) or _base_port(user_id, preset_id)
        running = user_proxy._pid_running(pid)

        if running and _read_text(paths["meta"]) == fingerprint:
            healthy_at = _read_text(paths["healthy_at"])
            try:
                health_is_fresh = healthy_at and time.time() - float(healthy_at) < HEALTH_RECHECK_INTERVAL
            except ValueError:
                health_is_fresh = False
            if health_is_fresh or user_proxy._probe_upstream_health(port):
                _write_private(paths["healthy_at"], str(time.time()))
                _write_private(paths["last_used"], str(int(time.time())))
                return port

        if running:
            user_proxy._stop_pid(pid)
        _clear(paths)

        port = _find_port(user_id, preset_id)
        _write_private(paths["config"], config)
        _write_private(paths["meta"], fingerprint)
        _write_private(paths["port"], str(port))

        try:
            # One log per start: why a backend was left out of the answer is
            # only ever written by this process. Private: an error text can
            # quote a relay URL, and those carry the user's path token.
            log_fd = os.open(paths["log"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(log_fd, 0o600)
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "mcprack.composition_proxy",
                        "--config",
                        str(paths["config"]),
                        "--port",
                        str(port),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log_fd,
                    stderr=log_fd,
                    env=user_proxy._child_environment(),
                    start_new_session=True,
                )
            finally:
                os.close(log_fd)
        except OSError as exc:
            _clear(paths)
            raise CompositionProxyError(f"Could not launch the composition process: {exc.strerror or exc}") from exc

        user_proxy._CHILDREN[proc.pid] = proc
        _write_private(paths["pid"], str(proc.pid))
        _write_private(paths["last_used"], str(int(time.time())))
        time.sleep(0.2)
        report = {}
        if proc.poll() is not None or not user_proxy._probe_upstream_health(
            port, proc=proc, report=report
        ):
            user_proxy._stop_pid(proc.pid)
            _clear(paths)
            raise CompositionProxyError(
                f"The composition process failed its MCP initialization ({report.get('kind', 'exited early')}); "
                f"see {paths['log']}"
            )

        _write_private(paths["healthy_at"], str(time.time()))
        return port


@contextlib.contextmanager
def relay_guard(user_id, preset_id=None):
    """Best-effort shared hold while a non-streaming relay uses the process."""
    _ensure_state_dir()
    lock_file = open(STATE_DIR / f"{_key(user_id, preset_id)}-composition.lock", "a")
    deadline = time.monotonic() + user_proxy.RELAY_GUARD_WAIT
    try:
        os.fchmod(lock_file.fileno(), 0o600)
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield
    finally:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
        finally:
            lock_file.close()


def _stop_locked(user_id, paths):
    pid = _read_pid(paths["pid"])
    if pid:
        user_proxy._stop_pid(pid)
    _clear(paths)
    try:
        paths["last_used"].unlink()
    except OSError:
        pass


def stop_user_composition(user_id, wait_seconds=5):
    """Stop and forget a user's aggregate processes (their selection and every
    preset of theirs), including their private URLs."""
    with _serialized(user_id, wait_seconds=wait_seconds):
        _stop_locked(user_id, _paths(user_id))
    if not STATE_DIR.exists():
        return
    for pid_path in STATE_DIR.glob(f"u{int(user_id)}p*-composition.pid"):
        match = _STATE_NAME.match(pid_path.name)
        if match and match.group(2) is not None:
            stop_preset_composition(user_id, int(match.group(2)), wait_seconds=wait_seconds)


def stop_preset_composition(user_id, preset_id, wait_seconds=5):
    """Stop one aggregate preset's process (the preset was changed or deleted)."""
    with _serialized(user_id, wait_seconds=wait_seconds, preset_id=preset_id):
        _stop_locked(user_id, _paths(user_id, preset_id))


def cleanup_idle_compositions(max_idle_seconds=IDLE_TIMEOUT):
    if not STATE_DIR.exists():
        return
    now = time.time()
    for pid_path in STATE_DIR.glob("u*-composition.pid"):
        match = _STATE_NAME.match(pid_path.name)
        if not match:
            continue
        user_id = int(match.group(1))
        preset_id = int(match.group(2)) if match.group(2) is not None else None
        paths = _paths(user_id, preset_id)
        pid = _read_pid(pid_path)
        if not pid:
            continue
        try:
            last_used = float((_read_text(paths["last_used"]) or "0").strip())
        except ValueError:
            last_used = 0
        if now - last_used <= max_idle_seconds:
            continue
        try:
            with _serialized(user_id, wait_seconds=0, preset_id=preset_id):
                try:
                    last_used = float((_read_text(paths["last_used"]) or "0").strip())
                except ValueError:
                    last_used = 0
                if now - last_used > max_idle_seconds:
                    _stop_locked(user_id, paths)
        except CompositionProxyError:
            continue


# How long the aggregate waits for ONE backend before it gives up on it for
# that request. Without a bound a single backend that accepts the connection
# but never answers (a stdio server stuck at start-up, a host behind a firewall)
# holds up tools/list of the whole aggregate until the client's own timeout, and
# the client sees no tools at all. With it the answer lists every backend that
# did respond and only the silent one is missing.
# Above a cold start: the first request to a stdio backend spawns it, and its
# relay allows MCP_PROXY_HANDSHAKE_TIMEOUT (15s) for the handshake plus the
# spawn itself (MCP_PROXY_LOCK_WAIT_TIMEOUT, 22s, is the same bound). 10s left
# every cold backend out of the first answer.
BACKEND_TIMEOUT = 25.0


def configured_backend_timeout():
    """MCPRACK_COMPOSITION_BACKEND_TIMEOUT of the mcprack service (app config,
    else its environment), read in the parent and handed to the child in its
    config file."""
    raw = None
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            raw = current_app.config.get("MCPRACK_COMPOSITION_BACKEND_TIMEOUT")
    except Exception:  # pragma: no cover
        pass
    if raw in (None, ""):
        raw = os.environ.get("MCPRACK_COMPOSITION_BACKEND_TIMEOUT", "")
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return BACKEND_TIMEOUT
    return seconds if seconds > 0 else BACKEND_TIMEOUT


def configured_stable_tools():
    """AGGREGATE_STABLE_TOOLS of the mcprack service, read in the parent like
    the backend timeout and handed to the child in its config file."""
    raw = None
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            raw = current_app.config.get("AGGREGATE_STABLE_TOOLS")
    except Exception:  # pragma: no cover
        pass
    if raw in (None, ""):
        raw = os.environ.get("AGGREGATE_STABLE_TOOLS", "")
    return str(raw or "true").lower() in ("1", "true", "yes", "on")


# --- backend failures ---------------------------------------------------------------------
# FastMCP's aggregate only logs a failing mounted provider ("Error during
# list_tools from provider ProxyProvider()" - no name) and answers with the
# others, so a client whose backends all failed got an empty tool list and no
# error (vitex#218). Each backend's client therefore records its failures under
# its namespace for the request being served; _AggregateGuard turns them into
# a log line per backend, an error instead of an empty list, and a tool error
# that names the server.
_FAILURES = contextvars.ContextVar("mcprack_backend_failures", default=None)
# Backend URLs are signed relay URLs: /proxy/mcp/<path token>/<server id>.
_URL_TOKEN = re.compile(r"(/proxy/mcp/(?:chat/)?)[^/\s'\"]+(?=/)")
_GUARDED_CLIENT_METHODS = (
    "list_tools", "list_resources", "list_resource_templates", "list_prompts",
    "call_tool_mcp", "get_prompt", "read_resource", "read_resource_mcp",
)


def _failure_reason(exc, limit=300):
    """The innermost useful message of an exception chain, without tokens."""
    parts, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # A task group reports only how many tasks failed; the reason is inside.
        if isinstance(current, BaseExceptionGroup):
            current = current.exceptions[0]
            continue
        text = str(current).strip()
        if text:
            parts.append(f"{type(current).__name__}: {text}")
        current = current.__cause__ or current.__context__
    reason = parts[-1] if parts else type(exc).__name__
    reason = _URL_TOKEN.sub(r"\1<token>", reason)
    # backend text in a log line and an error message: one line, bounded
    return "".join(ch if ch.isprintable() else " " for ch in reason)[:limit]


def _record_backend_failure(namespace, operation, exc):
    reason = _failure_reason(exc)
    failures = _FAILURES.get()
    if failures is not None:
        failures.setdefault(namespace, reason)
    logger.warning("aggregate backend %s: %s failed: %s", _display(namespace), operation, reason)


_namespaced_client_class = None


def _namespaced_client(url, namespace, list_timeout=None, **kwargs):
    """A FastMCP Client that records its failures under `namespace`. The proxy
    copies it per request (Client.new() keeps the subclass and attributes).
    `list_timeout` bounds a whole listing, not the tool calls."""
    global _namespaced_client_class
    if _namespaced_client_class is None:
        import anyio
        from fastmcp import Client

        def guarded(name):
            original = getattr(Client, name)

            async def method(self, *args, **kw):
                limit = self.mcprack_list_timeout if name.startswith("list_") else None
                try:
                    with anyio.fail_after(limit):
                        return await original(self, *args, **kw)
                except Exception as exc:
                    _record_backend_failure(self.mcprack_namespace, name, exc)
                    raise

            method.__name__ = name
            return method

        attributes = {"mcprack_namespace": None, "mcprack_list_timeout": None}

        async def __aenter__(self):
            try:
                return await Client.__aenter__(self)
            except Exception as exc:
                _record_backend_failure(self.mcprack_namespace, "connect", exc)
                raise

        attributes["__aenter__"] = __aenter__
        for name in _GUARDED_CLIENT_METHODS:
            if hasattr(Client, name):
                attributes[name] = guarded(name)
        _namespaced_client_class = type("NamespacedClient", (Client,), attributes)
    client = _namespaced_client_class(url, **kwargs)
    client.mcprack_namespace = namespace
    client.mcprack_list_timeout = list_timeout
    return client


# Clients (Claude, OpenAI-style) accept tool names of ^[a-zA-Z0-9_-]{1,64}$.
MAX_TOOL_NAME = 64
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _display(namespace):
    """`cnb_cache_` (the FastMCP namespace) as people know it: `cnb_cache`."""
    return (namespace or "").rstrip("_") or namespace


def _short_tool_name(name):
    """A client-acceptable stand-in for a too long or odd tool name: the start
    of the name plus 6 hex characters of its hash - stable across restarts."""
    import hashlib

    digest = hashlib.sha256(name.encode()).hexdigest()[:6]
    head = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[: MAX_TOOL_NAME - 7]
    return f"{head}_{digest}"


# a name _short_tool_name may have made
_SHORTENED = re.compile(r"_[0-9a-f]{6}$")


def _aggregate_guard(server, backends, legacy=None, stable=False):
    """Middleware of the composition: backend failures (see _FAILURES), the
    transition from `<name>_<id>_<tool>` names (`legacy`: old namespace -> new
    namespace), tool names a client would refuse and, with `stable`, the fixed
    tools of stable_tools.py. `server` is the composition, `backends` maps
    each namespace to what is mounted under it."""
    from fastmcp.exceptions import ToolError
    from fastmcp.server.middleware import Middleware
    from fastmcp.tools.base import ToolResult
    from mcp.types import INTERNAL_ERROR, TextContent

    from . import stable_tools

    try:  # mcp >= 2.0
        from mcp.shared.exceptions import MCPError

        def protocol_error(message):
            return MCPError(INTERNAL_ERROR, message)
    except ImportError:  # pragma: no cover - mcp 1.x
        from mcp.shared.exceptions import McpError
        from mcp.types import ErrorData

        def protocol_error(message):
            return McpError(ErrorData(code=INTERNAL_ERROR, message=message))

    namespaces = list(backends)
    ordered = sorted(namespaces, key=len, reverse=True)
    legacy = dict(legacy or {})
    legacy_ordered = sorted(legacy, key=len, reverse=True)
    shortened = {}  # short name -> real name, filled as tools are listed

    def namespace_of(tool_name):
        return next((ns for ns in ordered if tool_name.startswith(ns + "_")), None)

    def real_name(name):
        if name in shortened:
            return shortened[name]
        if namespace_of(name) is None:
            for old in legacy_ordered:
                if name.startswith(old + "_"):
                    new = legacy[old] + "_" + name[len(old) + 1:]
                    logger.info("aggregate tools/call: legacy tool name %s used for %s", _safe(name), _safe(new))
                    return new
        return name

    def _safe(name):
        return re.sub(r"[^A-Za-z0-9_.-]", "?", (name or "")[:128])

    def summary_of(failures):
        return "; ".join(f"{_display(ns)} ({reason})" for ns, reason in sorted(failures.items()))

    def listable(tool):
        """`tool` under a name clients accept, remembering the real one."""
        if _TOOL_NAME.match(tool.name):
            return tool
        short = _short_tool_name(tool.name)
        if shortened.get(short) != tool.name:
            logger.warning("aggregate tools/list: tool %s is listed as %s (%d characters or odd ones)",
                           _safe(tool.name), short, len(tool.name))
        shortened[short] = tool.name
        return tool.model_copy(update={"name": short})

    def check_answered(failures, tools, method, error=protocol_error):
        """Log the servers that did not answer; an error instead of an empty
        list when that is why there is nothing."""
        if not failures:
            return
        summary = summary_of(failures)
        logger.warning(
            "aggregate %s: %d of %d MCP servers did not answer: %s",
            method, len(failures), len(namespaces), summary,
        )
        if not tools:
            raise error(f"None of the {len(namespaces)} MCP servers of this aggregate answered: {summary}")

    async def backend_tools(namespace):
        """A fresh tools/list of one backend, under the aggregate's names."""
        try:
            tools = await backends[namespace].list_tools()
        except Exception as exc:
            _record_backend_failure(namespace, "tools/list", exc)
            return []
        return [tool.model_copy(update={"name": f"{namespace}_{tool.name}"}) for tool in tools]

    async def resolve(asked):
        """The mounted name of the tool a client calls `asked`."""
        name = real_name(asked)
        namespace = namespace_of(name)
        if name == asked and namespace and _SHORTENED.search(asked):
            # A short name this process has not listed yet (it was restarted,
            # or the client has it from find_tools).
            for tool in await backend_tools(namespace):
                listable(tool)
            name = shortened.get(asked, asked)
        return name

    async def find_tools(arguments):
        query, wanted = arguments.get("query"), arguments.get("server")
        limit = arguments.get("limit")
        limit = stable_tools.DEFAULT_LIMIT if limit is None else limit
        if not all(value is None or isinstance(value, str) for value in (query, wanted)):
            raise ToolError("query and server must be strings")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ToolError("limit must be a positive integer")
        namespace = None
        if wanted:
            namespace = next((ns for ns in namespaces if _display(ns) == wanted.rstrip("_")), None)
            if namespace is None:
                known = ", ".join(sorted(_display(ns) for ns in namespaces))
                raise ToolError(f"No server '{_safe(wanted)}' in this group; it has: {known}")

        # what tools/list would answer now, without the stable tools
        tools = list(await server.list_tools(run_middleware=False))
        failures = dict(_FAILURES.get() or {})
        check_answered(failures, tools, "find_tools", error=ToolError)
        if namespace is not None:
            tools = [tool for tool in tools if namespace_of(tool.name) == namespace]
            failures = {ns: reason for ns, reason in failures.items() if ns == namespace}
        found, omitted = stable_tools.search(
            [listable(tool) for tool in tools], query, min(limit, stable_tools.MAX_LIMIT)
        )
        payload = {
            # first, so it is read before the long list
            **({"how_to_call": stable_tools.HOW_TO_CALL} if found else {}),
            "tools": [stable_tools.describe(tool) for tool in found],
            "omitted": omitted,
            "unavailable": [
                {"server": _display(ns), "reason": reason} for ns, reason in sorted(failures.items())
            ],
        }
        return ToolResult(content=[TextContent(type="text", text=stable_tools.as_text(payload))])

    async def require_read_only(name):
        """Refuse `name` unless its server says, now, that it only reads."""
        hint = f"; if it may change data, call it with {stable_tools.CALL}"
        namespace = namespace_of(name)
        tools = await backend_tools(namespace) if namespace else []
        tool = next((tool for tool in tools if tool.name == name), None)
        if tool is None:
            reason = (_FAILURES.get() or {}).get(namespace)
            if reason:
                raise ToolError(f"MCP server '{_display(namespace)}' failed: {reason}")
            raise ToolError(f"Unknown tool {_safe(name)}: look it up with {stable_tools.FIND}")
        if tool.annotations is None or tool.annotations.read_only_hint is not True:
            raise ToolError(f"{_safe(name)} is not marked read-only (readOnlyHint){hint}")

    async def redirect(context):
        """The call a stable call tool stands for, as if made directly."""
        through = context.message.name
        arguments = context.message.arguments or {}
        target = arguments.get("name")
        passed = arguments.get("arguments")
        if not isinstance(target, str) or not target:
            raise ToolError(f"{through} needs the name of the tool to call")
        if passed is not None and not isinstance(passed, dict):
            raise ToolError(f"arguments of {through} must be an object")
        name = await resolve(target)
        if name in stable_tools.NAMES:
            raise ToolError(f"{through} cannot call {name}; call it directly")
        if through == stable_tools.CALL_READ:
            await require_read_only(name)
        elif namespace_of(name) is None:
            raise ToolError(f"Unknown tool {_safe(target)}: look it up with {stable_tools.FIND}")
        return target, context.copy(
            message=context.message.model_copy(update={"name": name, "arguments": passed or {}})
        )

    class AggregateGuard(Middleware):
        async def on_request(self, context, call_next):
            token = _FAILURES.set({})
            try:
                return await call_next(context)
            finally:
                _FAILURES.reset(token)

        async def on_list_tools(self, context, call_next):
            tools = await call_next(context)
            check_answered(_FAILURES.get() or {}, tools, "tools/list")
            listed = [listable(tool) for tool in tools]
            # not next to nothing: an empty list must stay one (verify, the
            # relay's empty-list warning)
            if stable and listed:
                listed += stable_tools.definitions()
            return listed

        async def on_call_tool(self, context, call_next):
            asked = getattr(context.message, "name", "") or ""
            if stable and asked == stable_tools.FIND:
                return await find_tools(context.message.arguments or {})
            if stable and asked in (stable_tools.CALL_READ, stable_tools.CALL):
                asked, context = await redirect(context)
                name = context.message.name
            else:
                name = await resolve(asked)
                if name != asked:
                    context = context.copy(message=context.message.model_copy(update={"name": name}))
            try:
                return await call_next(context)
            except Exception as exc:
                namespace = namespace_of(name)
                reason = (_FAILURES.get() or {}).get(namespace) if namespace else None
                if namespace is None or (reason is None and isinstance(exc, ToolError)):
                    raise  # not ours to explain: the backend's own tool error, or no such server
                reason = reason or _failure_reason(exc)
                logger.warning(
                    "aggregate tools/call %s: MCP server %s failed: %s", _safe(asked), _display(namespace), reason,
                )
                raise ToolError(f"MCP server '{_display(namespace)}' failed: {reason}") from exc

    return AggregateGuard()


def _bounded_proxy(url, timeout=None, namespace=None, list_timeout=None):
    from fastmcp.server import create_proxy

    seconds = BACKEND_TIMEOUT if timeout is None else timeout
    # connecting is part of every listing: a hung server must not hold the
    # whole aggregate for as long as one of its tool calls may take
    listing = seconds if list_timeout is None else min(seconds, list_timeout)
    return create_proxy(_namespaced_client(
        url, namespace or url, list_timeout=listing, timeout=seconds, init_timeout=listing,
    ))


def build_composition_server(config, proxy_factory=None):
    from fastmcp import FastMCP

    default_timeout = config.get("backend_timeout") or BACKEND_TIMEOUT
    server = FastMCP("mcprack-composition")
    backends = {}
    for entry in config["servers"]:
        if proxy_factory is None:
            backend = _bounded_proxy(
                entry["url"],
                timeout=entry.get("timeout") or default_timeout,
                namespace=entry["namespace"],
                **({"list_timeout": entry["list_timeout"]} if entry.get("list_timeout") else {}),
            )
        else:
            backend = proxy_factory(entry["url"])
        server.mount(backend, namespace=entry["namespace"])
        backends[entry["namespace"]] = backend
    legacy = {entry["legacy_namespace"]: entry["namespace"] for entry in config["servers"] if entry.get("legacy_namespace")}
    # only when the config says so: the parent decides (AGGREGATE_STABLE_TOOLS)
    stable = bool(config.get("stable_tools"))
    server.add_middleware(_aggregate_guard(server, backends, legacy, stable))
    return server


def _serve(config_path, port):
    with open(config_path, encoding="utf-8") as handle:
        config = json.load(handle)
    server = build_composition_server(config)

    logging.basicConfig(level=logging.WARNING)
    # Stateless: the process is restarted whenever the user's selection changes
    # (or after the idle reap); a session id issued by the old process would
    # then be "Session not found" forever for clients that do not re-initialize
    # (Cline 3.0.x). Nothing in the composition needs per-session state.
    server.run(
        transport="streamable-http", host="127.0.0.1", port=port, show_banner=False, stateless_http=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    _serve(args.config, args.port)


if __name__ == "__main__":
    main()