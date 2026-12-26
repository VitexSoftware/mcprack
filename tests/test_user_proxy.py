import fcntl
import json
import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from mcprack import user_proxy


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    d = tmp_path / "user-proxies"
    monkeypatch.setattr(user_proxy, "STATE_DIR", d)
    return d


def _fake_proc(pid=99999, alive=True):
    proc = MagicMock()
    proc.pid = pid
    proc.poll.return_value = None if alive else 1
    return proc


def test_spawn_raises_and_cleans_up_when_probe_fails(state_dir):
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=False), \
         patch("mcprack.user_proxy._pid_running", return_value=False), \
         patch("mcprack.user_proxy._stop_pid"):
        with pytest.raises(user_proxy.UserProxyError, match="failed its startup handshake"):
            user_proxy.ensure_user_server_proxy(
                user_id=1, server_id=11, server_name="broken",
                command="/bin/broken-mcp", args=[], env={},
            )

    paths = user_proxy._paths(1, 11)
    assert not paths["pid"].exists()
    assert not paths["healthy_at"].exists()


def test_spawn_succeeds_and_records_healthy_at(state_dir):
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", return_value=False):
        port = user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="ok",
            command="/bin/ok-mcp", args=[], env={},
        )

    assert isinstance(port, int)
    paths = user_proxy._paths(1, 11)
    assert paths["healthy_at"].exists()


def test_reuse_skips_reprobe_within_recheck_interval(state_dir):
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True) as mock_probe, \
         patch("mcprack.user_proxy._pid_running", return_value=False):
        user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="ok",
            command="/bin/ok-mcp", args=[], env={},
        )
    assert mock_probe.call_count == 1

    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._probe_upstream_health") as mock_probe_2:
        port = user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="ok",
            command="/bin/ok-mcp", args=[], env={},
        )
    mock_probe_2.assert_not_called()
    assert isinstance(port, int)


def test_reuse_reprobes_after_recheck_interval_and_restarts_on_failure(state_dir):
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", return_value=False):
        user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="flaky",
            command="/bin/flaky-mcp", args=[], env={},
        )

    paths = user_proxy._paths(1, 11)
    # Force the recorded health check to look stale.
    stale = time.time() - user_proxy.HEALTH_RECHECK_INTERVAL - 1
    paths["healthy_at"].write_text(str(stale))

    # First probe (of the "still running" instance) fails, triggering a
    # restart; the second probe (of the freshly respawned instance, inside
    # _spawn) also fails -> should raise, not hang or silently hand back a
    # broken port.
    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._probe_upstream_health", side_effect=[False, False]), \
         patch("mcprack.user_proxy._stop_pid") as mock_stop, \
         patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc(pid=88888)):
        with pytest.raises(user_proxy.UserProxyError):
            user_proxy.ensure_user_server_proxy(
                user_id=1, server_id=11, server_name="flaky",
                command="/bin/flaky-mcp", args=[], env={},
            )
    mock_stop.assert_called()


def test_healthy_instance_is_reused_while_a_call_is_in_flight(state_dir, monkeypatch):
    """A relay holds the shared guard for its whole duration (vitex#404)."""
    kwargs = dict(user_id=1, server_id=11, server_name="busy", command="/bin/busy-mcp", args=[], env={})
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", return_value=False):
        port = user_proxy.ensure_user_server_proxy(**kwargs)

    monkeypatch.setattr(user_proxy, "LOCK_WAIT_TIMEOUT", 0.2)
    paths = user_proxy._paths(1, 11)
    with user_proxy.relay_guard(1, 11), \
         patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True):
        assert user_proxy.ensure_user_server_proxy(**kwargs) == port
        # also when the health check is due
        paths["healthy_at"].write_text("0")
        assert user_proxy.ensure_user_server_proxy(**kwargs) == port
        # a changed configuration needs a restart, which waits for the call
        with pytest.raises(user_proxy.UserProxyError, match="lock wait exceeded"):
            user_proxy.ensure_user_server_proxy(**{**kwargs, "env": {"A": "b"}})


def test_concurrent_requests_for_same_key_only_spawn_once(state_dir):
    """Regression test for GitHub issue #1: two near-simultaneous cold
    requests for the same (user, server) pair used to race past each
    other with no locking, and the loser's failure-cleanup would delete
    the still-alive winner's pid/meta/healthy_at files — producing 502s
    on every following request even while an already-warm session kept
    working fine. Under the per-key lock, only one caller should actually
    spawn; the rest must block, then see the freshly-healthy instance and
    reuse it."""
    paths = user_proxy._paths(1, 11)
    spawn_calls = []
    spawn_lock = threading.Lock()

    def fake_popen(*args, **kwargs):
        with spawn_lock:
            spawn_calls.append(len(spawn_calls) + 1)
        # Hold the "startup" window open to widen the race if the lock
        # doesn't actually serialize callers.
        time.sleep(0.2)
        return _fake_proc(pid=1000 + len(spawn_calls))

    def fake_pid_running(pid):
        return paths["pid"].exists()

    results = []
    errors = []

    def worker():
        try:
            results.append(
                user_proxy.ensure_user_server_proxy(
                    user_id=1, server_id=11, server_name="racey",
                    command="/bin/racey-mcp", args=[], env={},
                )
            )
        except Exception as exc:  # noqa: BLE001 - captured for assertion below
            errors.append(exc)

    with patch("mcprack.user_proxy.subprocess.Popen", side_effect=fake_popen), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", side_effect=fake_pid_running):
        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

    assert not errors, errors
    assert len(results) == 5
    assert len(set(results)) == 1
    assert len(spawn_calls) == 1
    assert paths["pid"].exists()
    assert paths["healthy_at"].exists()


def test_probe_treats_jsonrpc_error_as_unhealthy():
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = b'{"jsonrpc":"2.0","id":"mcprack-health-probe","error":{"code":-32000,"message":"Connection closed"}}'

    with patch("mcprack.user_proxy.http.client.HTTPConnection") as mock_conn_cls:
        mock_conn_cls.return_value.getresponse.return_value = resp
        assert user_proxy._probe_upstream_health(12345) is False


def test_probe_treats_connection_failure_as_unhealthy():
    with patch("mcprack.user_proxy.http.client.HTTPConnection") as mock_conn_cls:
        mock_conn_cls.return_value.request.side_effect = ConnectionRefusedError()
        # Explicit short timeout -- the retry-on-refused loop runs for the
        # full timeout budget, and this only needs to prove it eventually
        # gives up, not exercise the real (now larger) HANDSHAKE_TIMEOUT.
        assert user_proxy._probe_upstream_health(12345, timeout=0.3) is False


def test_probe_treats_clean_result_as_healthy():
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = b'{"jsonrpc":"2.0","id":"mcprack-health-probe","result":{"protocolVersion":"2024-11-05"}}'

    with patch("mcprack.user_proxy.http.client.HTTPConnection") as mock_conn_cls:
        mock_conn_cls.return_value.getresponse.return_value = resp
        assert user_proxy._probe_upstream_health(12345) is True


def test_probe_reads_sse_result_without_waiting_for_stream_to_close():
    import io

    resp = MagicMock()
    resp.status = 200
    resp.getheader.return_value = "text/event-stream"
    resp.read.side_effect = AssertionError("SSE streams need not close after a result")
    resp.readline.side_effect = io.BytesIO(
        b'event: message\ndata: {"jsonrpc":"2.0","id":"mcprack-health-probe","result":{}}\n\n'
    ).readline

    with patch("mcprack.user_proxy.http.client.HTTPConnection") as mock_conn_cls:
        mock_conn_cls.return_value.getresponse.return_value = resp
        assert user_proxy._probe_upstream_health(12345) is True


def test_probe_fails_open_on_non_json_body():
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = b"event: message\ndata: not-json\n\n"

    with patch("mcprack.user_proxy.http.client.HTTPConnection") as mock_conn_cls:
        mock_conn_cls.return_value.getresponse.return_value = resp
        assert user_proxy._probe_upstream_health(12345) is True


def _docker_server(env_var_names=(), env_config=None, auth_env_key=None):
    server = MagicMock()
    server.install_method = "docker"
    server.env_var_names = list(env_var_names)
    server.env_config = env_config or {}
    server.auth_env_key = auth_env_key
    return server


def test_effective_args_noop_for_non_docker_server():
    server = MagicMock(install_method="pip")
    args = ["run", "--rm", "-i", "ghcr.io/org/foo:latest"]
    assert user_proxy._effective_args(server, args) == args


def test_effective_args_noop_when_server_is_none():
    args = ["/some/binary"]
    assert user_proxy._effective_args(None, args) == args


def test_effective_args_injects_e_flags_for_docker_server_env_vars():
    server = _docker_server(env_var_names=["API_TOKEN"], env_config={"BASE_URL": "https://x"})
    args = ["run", "--rm", "-i", "ghcr.io/org/foo:latest"]
    result = user_proxy._effective_args(server, args)

    assert result[:3] == ["run", "--rm", "-i"]
    assert result[-1] == "ghcr.io/org/foo:latest"
    flags = result[3:-1]
    assert "-e" in flags
    for name in ("API_TOKEN", "BASE_URL"):
        idx = flags.index(name)
        assert flags[idx - 1] == "-e"


def test_effective_args_includes_auth_env_key():
    server = _docker_server(auth_env_key="AUTH_TOKEN")
    result = user_proxy._effective_args(server, ["run", "--rm", "-i", "img"])
    assert "-e" in result and "AUTH_TOKEN" in result


def test_effective_args_reflects_env_vars_added_after_registration():
    """Docker env forwarding must be computed fresh at spawn time — adding
    an env var later (e.g. via the credentials form) must show up on the
    next spawn without touching stored args."""
    server = _docker_server(env_var_names=[])
    args = ["run", "--rm", "-i", "img"]
    assert "-e" not in user_proxy._effective_args(server, args)

    server.env_var_names = ["NEW_VAR"]
    result = user_proxy._effective_args(server, args)
    assert "NEW_VAR" in result


def _make_idle_instance(user_id, server_id, idle_seconds=10_000, pid=9_099_999):  # above pid_max: never a real process
    paths = user_proxy._paths(user_id, server_id)
    paths["pid"].parent.mkdir(parents=True, exist_ok=True)
    paths["pid"].write_text(str(pid))
    paths["last_used"].write_text(str(time.time() - idle_seconds))
    return paths


def test_cleanup_stops_idle_proxy(state_dir):
    paths = _make_idle_instance(1, 11)
    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._stop_pid") as stop_pid:
        user_proxy.cleanup_idle_proxies()

    stop_pid.assert_called_once_with(9_099_999)
    # once the process is gone so are the files that held its credentials
    assert not paths["pid"].exists()


def test_cleanup_audit_entry_carries_server_name(state_dir):
    """Even when the McpServer row is gone by the time an idle proxy is
    reaped, the proxy_stop audit row must keep a readable name — the
    meta file written at spawn time is the only source left."""
    _make_idle_instance(1, 11)
    user_proxy._paths(1, 11)["meta"].write_text(
        json.dumps({"mcpServers": {"jenkins": {"type": "stdio"}}})
    )
    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._stop_pid"), \
         patch("mcprack.user_proxy.audit.log_audit_event") as audit_log:
        user_proxy.cleanup_idle_proxies()

    audit_log.assert_called_once_with(
        "proxy_stop",
        "success",
        user_id=1,
        server_id=11,
        server_name="jenkins",
        error_message="idle timeout",
    )


def test_stop_server_proxies_stops_every_instance_of_that_server(state_dir):
    """Regression (magnymph incident 2026-10-17): deleting a server row
    while per-user proxy processes are still running left orphans whose
    later proxy_stop audit insert violated the dead server_id FK. The
    delete paths must stop every instance of that server first."""
    jenkins_u1 = _make_idle_instance(1, 11, idle_seconds=0)
    jenkins_u2 = _make_idle_instance(2, 11, idle_seconds=0)
    other = _make_idle_instance(1, 12, idle_seconds=0)
    for user_id, server_id in ((1, 11), (2, 11), (1, 12)):
        user_proxy._paths(user_id, server_id)["meta"].write_text(
            json.dumps({"mcpServers": {"jenkins" if server_id == 11 else "other": {"type": "stdio"}}})
        )

    with patch("mcprack.user_proxy._stop_pid") as stop_pid, \
         patch("mcprack.user_proxy.audit.log_audit_event") as audit_log:
        user_proxy.stop_server_proxies(11)

    assert stop_pid.call_count == 2
    for paths in (jenkins_u1, jenkins_u2):
        assert not paths["pid"].exists()
        assert not paths["meta"].exists()
    assert other["pid"].exists()
    assert audit_log.call_count == 2
    audit_log.assert_any_call(
        "proxy_stop", "success", user_id=1, server_id=11, server_name="jenkins"
    )


def test_cleanup_skips_busy_lock_without_raising_or_waiting(state_dir):
    """Regression test for the request-killer: cleanup used to wait up to
    LOCK_WAIT_TIMEOUT for a pair's lock (held for a whole cold-start
    handshake by another worker) and then raise UserProxyError straight
    out of every /proxy/mcp request. It must instead skip a busy pair
    immediately and leave it for the next round."""
    paths = _make_idle_instance(1, 11)
    lock_path = user_proxy._lock_path(1, 11)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "w") as other_worker_lock:
        fcntl.flock(other_worker_lock, fcntl.LOCK_EX)
        try:
            with patch("mcprack.user_proxy._pid_running", return_value=True), \
                 patch("mcprack.user_proxy._stop_pid") as stop_pid:
                started = time.monotonic()
                user_proxy.cleanup_idle_proxies()
                waited = time.monotonic() - started
        finally:
            fcntl.flock(other_worker_lock, fcntl.LOCK_UN)

    # Must skip instantly, not queue behind the (22s-worth-of) lock holder.
    assert waited < 2, f"cleanup blocked for {waited:.1f}s on a busy lock"
    stop_pid.assert_not_called()
    assert paths["pid"].exists()

    # And once the lock is free again, the next round collects it.
    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._stop_pid") as stop_pid:
        user_proxy.cleanup_idle_proxies()

    stop_pid.assert_called_once_with(9_099_999)


def test_relay_guard_blocks_exclusive_lock(state_dir):
    """While a relay guard is held, a stop-path caller must not be able to
    take the pair's exclusive lock — cleanup/deletion skip the pair,
    ensure waits for the relay to drain. flock locks live on the open
    file description, so two fds in the same process conflict: no second
    process needed to prove it."""
    with user_proxy.relay_guard(1, 11):
        with pytest.raises(user_proxy.UserProxyError):
            with user_proxy._serialized(1, 11, wait_seconds=0):
                pass

    # After the guard is released, the exclusive lock is free again.
    with user_proxy._serialized(1, 11, wait_seconds=0):
        pass


def test_relay_guard_gives_up_and_proceeds_unguarded_on_contention(state_dir, monkeypatch):
    """If the exclusive lock is held longer than RELAY_GUARD_WAIT, the
    guard must neither fail nor hang the relay — it proceeds unguarded
    (the pre-guard behaviour)."""
    monkeypatch.setattr(user_proxy, "RELAY_GUARD_WAIT", 0.2)
    lock_path = user_proxy._lock_path(1, 11)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        with user_proxy.relay_guard(1, 11):
            waited = time.monotonic() - started
            # Proceeded unguarded: the other fd's exclusive lock is still
            # in effect, so a stop path would still be blocked out.
            with pytest.raises(user_proxy.UserProxyError):
                with user_proxy._serialized(1, 11, wait_seconds=0):
                    pass
        assert 0.15 <= waited < 2, f"guard waited {waited:.2f}s, expected ~0.2s"


def test_relay_guard_is_best_effort_when_lock_file_unavailable(tmp_path, monkeypatch):
    """The guard must never fail a relay: if the lock file cannot even be
    opened (here: STATE_DIR sits under a regular file), the relay
    proceeds unguarded."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(user_proxy, "STATE_DIR", blocker / "state")

    with user_proxy.relay_guard(1, 11):
        pass


def test_cleanup_skips_pair_with_active_relay(state_dir):
    """An in-flight relay holds a shared lock on the pair; the idle
    reaper's non-blocking exclusive grab must then skip the pair instead
    of SIGTERM-ing the proxy mid-request."""
    _make_idle_instance(1, 11)
    with patch("mcprack.user_proxy._pid_running", return_value=True), \
         patch("mcprack.user_proxy._stop_pid") as stop_pid:
        with user_proxy.relay_guard(1, 11):
            user_proxy.cleanup_idle_proxies()
        stop_pid.assert_not_called()

        # Control: without the guard the idle instance is collected.
        user_proxy.cleanup_idle_proxies()
        stop_pid.assert_called_once_with(9_099_999)


# The forked child only calls os._exit(0) — no locks are touched, so the
# multi-threaded-fork DeprecationWarning does not apply here.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_pid_running_treats_zombie_as_not_running():
    """A zombie holds no sockets and can never answer a probe, yet
    kill(pid, 0) reports it alive. _pid_running must treat it as gone so
    callers respawn instead of SIGTERM-ing a corpse and probing a dead
    port."""
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        # Wait until the child is really a zombie (it was never
        # waitpid-ed, so it stays one).
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                with open(f"/proc/{pid}/stat", "rb") as stat_file:
                    state = stat_file.read().rsplit(b")", 1)[1].split()[0]
            except OSError:
                state = b"X"
            if state == b"Z":
                break
            time.sleep(0.01)
        else:
            pytest.fail("child never became a zombie")
        assert user_proxy._pid_running(pid) is False
    finally:
        os.waitpid(pid, 0)

    assert user_proxy._pid_running(os.getpid()) is True
    assert user_proxy._pid_running(99_999_999) is False  # above any pid_max


def test_proxy_request_survives_cleanup_failure(app):
    """A raising cleanup must not take the user's proxy request down:
    the request should continue to its own (here: 403 for a bogus
    token) response instead of turning into a 500."""
    from unittest.mock import patch as _patch

    with _patch("mcprack.catalog.user_proxy.cleanup_idle_proxies",
                side_effect=RuntimeError("boom")):
        resp = app.test_client().post("/proxy/mcp/not-a-real-token/5")

    assert resp.status_code == 403


# --- fastmcp lookup ---------------------------------------------------------

def test_resolve_fastmcp_bin_prefers_configured_executable(app, tmp_path):
    binary = tmp_path / "fastmcp"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    app.config["FASTMCP_BIN"] = str(binary)

    with app.app_context():
        assert user_proxy._resolve_fastmcp_bin() == str(binary)


def test_resolve_fastmcp_bin_falls_back_to_path_when_config_is_not_executable(app, tmp_path):
    """A half-installed package (or a stale path in /etc/mcprack/env) must not
    win over a working binary on PATH."""
    not_executable = tmp_path / "fastmcp"
    not_executable.write_text("")
    not_executable.chmod(0o644)
    app.config["FASTMCP_BIN"] = str(not_executable)

    with app.app_context(), patch("mcprack.user_proxy.shutil.which", return_value="/opt/bin/fastmcp"):
        assert user_proxy._resolve_fastmcp_bin() == "/opt/bin/fastmcp"


def test_resolve_fastmcp_bin_raises_a_useful_error_when_missing(app):
    """Popen on a non-existent path raises FileNotFoundError, which callers
    catching only UserProxyError would surface as a 500 instead of a message
    naming the package to install."""
    app.config["FASTMCP_BIN"] = ""

    with app.app_context(), \
         patch("mcprack.user_proxy.shutil.which", return_value=None), \
         patch("mcprack.user_proxy.os.access", return_value=False):
        with pytest.raises(user_proxy.UserProxyError, match="python3-fastmcp"):
            user_proxy._resolve_fastmcp_bin()


# --- port allocation --------------------------------------------------------

def test_find_available_port_walks_past_a_busy_base_port(state_dir):
    base = user_proxy._port_for(1, 11)
    with patch("mcprack.user_proxy._is_port_available", side_effect=lambda p: p != base):
        assert user_proxy._find_available_port(1, 11) == base + 1


def test_find_available_port_raises_when_the_whole_range_is_busy(state_dir):
    """Returning the busy base port instead would fail later as a generic
    handshake timeout, with the real cause only in the instance log."""
    with patch("mcprack.user_proxy._is_port_available", return_value=False):
        with pytest.raises(user_proxy.UserProxyError, match="No free local port"):
            user_proxy._find_available_port(1, 11)


def test_spawn_records_the_port_it_actually_bound(state_dir):
    base = user_proxy._port_for(1, 11)
    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc()), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", return_value=False), \
         patch("mcprack.user_proxy._resolve_fastmcp_bin", return_value="/usr/bin/fastmcp"), \
         patch("mcprack.user_proxy._is_port_available", side_effect=lambda p: p != base):
        port = user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="ok",
            command="/bin/ok-mcp", args=[], env={},
        )

    assert port == base + 1
    assert user_proxy._paths(1, 11)["port"].read_text() == str(base + 1)


def test_running_proxy_port_and_listing_report_the_recorded_port(state_dir):
    """Both readers must use the .port file: after a collision the live
    process is not on _port_for()'s value, and Admin -> Proxy instances
    would otherwise print a port nothing is listening on."""
    paths = _make_idle_instance(1, 11, idle_seconds=5)
    moved = user_proxy._port_for(1, 11) + 3
    paths["port"].write_text(str(moved))

    with patch("mcprack.user_proxy._pid_running", return_value=True):
        assert user_proxy.running_proxy_port(1, 11) == moved
        rows = user_proxy.list_proxy_instances()

    assert [row["port"] for row in rows] == [moved]


def test_listing_falls_back_to_the_base_port_for_a_garbled_record(state_dir):
    paths = _make_idle_instance(1, 11, idle_seconds=5)
    paths["port"].write_text("not-a-port")

    with patch("mcprack.user_proxy._pid_running", return_value=True):
        rows = user_proxy.list_proxy_instances()

    assert [row["port"] for row in rows] == [user_proxy._port_for(1, 11)]


# --- process teardown -------------------------------------------------------

def test_stop_pid_signals_the_whole_process_group(state_dir):
    """fastmcp spawns the registered command as its own child, so signalling
    only fastmcp's pid leaves that child (node, python, uvx...) orphaned."""
    with patch("mcprack.user_proxy._pid_running", side_effect=[True, False]), \
         patch("mcprack.user_proxy.os.getpgid", return_value=4242), \
         patch("mcprack.user_proxy.os.killpg") as killpg, \
         patch("mcprack.user_proxy.os.kill") as kill:
        user_proxy._stop_pid(4242)

    killpg.assert_called_once_with(4242, 15)
    kill.assert_not_called()


def test_stop_pid_falls_back_to_the_bare_pid_when_there_is_no_group(state_dir):
    with patch("mcprack.user_proxy._pid_running", side_effect=[True, False]), \
         patch("mcprack.user_proxy.os.getpgid", return_value=4242), \
         patch("mcprack.user_proxy.os.killpg", side_effect=ProcessLookupError), \
         patch("mcprack.user_proxy.os.kill") as kill:
        user_proxy._stop_pid(4242)

    kill.assert_called_once_with(4242, 15)


# --- failure diagnostics ----------------------------------------------------

def test_spawn_error_carries_the_tail_of_the_instance_log(state_dir):
    """Without this the admin only ever sees "the registered command is
    likely broken" and has to go find the log by hand."""
    paths = user_proxy._paths(1, 11)
    paths["log"].parent.mkdir(parents=True, exist_ok=True)
    paths["log"].write_text("ModuleNotFoundError: No module named 'jira'\n")

    with patch("mcprack.user_proxy.subprocess.Popen", return_value=_fake_proc(alive=False)), \
         patch("mcprack.user_proxy._pid_running", return_value=False), \
         patch("mcprack.user_proxy._resolve_fastmcp_bin", return_value="/usr/bin/fastmcp"):
        with pytest.raises(user_proxy.UserProxyError, match="No module named 'jira'"):
            user_proxy.ensure_user_server_proxy(
                user_id=1, server_id=11, server_name="jira",
                command="/bin/jira-mcp", args=[], env={},
            )


def test_spawn_environment_sets_a_utf8_locale(state_dir):
    """systemd sets no LANG, so a Python MCP server would otherwise inherit an
    ASCII locale and die on its first non-ASCII byte."""
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs.get("env") or {})
        return _fake_proc()

    with patch("mcprack.user_proxy.subprocess.Popen", side_effect=fake_popen), \
         patch("mcprack.user_proxy._probe_upstream_health", return_value=True), \
         patch("mcprack.user_proxy._pid_running", return_value=False), \
         patch("mcprack.user_proxy._resolve_fastmcp_bin", return_value="/usr/bin/fastmcp"):
        user_proxy.ensure_user_server_proxy(
            user_id=1, server_id=11, server_name="ok",
            command="/bin/ok-mcp", args=[], env={},
        )

    assert captured["LANG"]
    assert captured["PYTHONIOENCODING"] == "utf-8"
    assert captured["PATH"]
