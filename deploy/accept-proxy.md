# Stable TCP listener and backend generations

`accept_proxy.py` is a stdlib TCP relay bound to loopback. It never parses HTTP,
replays a request, or reconnects a failed pair. Every accepted connection keeps
its original backend, including HTTP keepalive connections. A generation change
only affects newly accepted TCP connections. A client reusing an old keepalive
connection may still receive a drain response; this scheme does not migrate that
connection. Restarting the proxy itself interrupts its established connections.

## Configuration

- `--listen-port` / `BRIDGE_ACCEPT_PROXY_PORT`: existing public port 9882.
- `--backend-port` / `BRIDGE_ACCEPT_PROXY_BACKEND_PORT`: required initial backend.
- `--control-file` / `BRIDGE_ACCEPT_PROXY_CONTROL_FILE`: optional port file.
- `--buffer-bytes` / `BRIDGE_ACCEPT_PROXY_BUFFER_BYTES`: stdlib
  `io.DEFAULT_BUFFER_SIZE` fallback, controls stream limits and copy chunks.

The proxy uses no application wall or idle timeout. TCP backpressure controls
buffering. Its only upstream destination is `127.0.0.1`. Limit resource consumption
with the supervisor/OS just as for other long-lived TCP services.

Replace the control file atomically with a decimal backend port and a newline,
then send **SIGHUP to the proxy PID**. Do not restart the proxy to switch ports.
SIGHUP publishes the new port in the acceptor's event loop; existing pairs retain
their snapshot. Invalid, missing, or self-referential ports leave the current
backend unchanged. No readiness check is performed by this byte relay. Check
readiness before publishing a port. On startup the proxy adopts the port from
an existing, valid `--control-file` (so a supervisor restart does not revert to a
stale plist `--backend-port`); a missing or invalid file keeps `--backend-port`.
After startup the control file is consulted only on SIGHUP.

## Installation by the orchestrator after merge

Templates: `launchd/com.user.dsh-hub-accept-proxy.plist.in` and
`launchd/com.user.dsh-hub-generation.plist.in`. Render all `@...@` placeholders
before installing them in `~/Library/LaunchAgents`. Do not edit the existing
home plist or home start script during code review.

1. Prepare two **separate release directories**, each with its own `workspace/`
   and `logs/`, and a separate `BRIDGE_STATE_DIR`. Sharing the same source root
   would share workspace sweeps; sharing state would fail its writer flock.
   Keep `BRIDGE_ZERO_CANON_KEYED_RESIDENT_ENABLED=false` in both generations
   during overlap to avoid sharing slot homes (the slots root is process-global). Existing sessions/state do not automatically migrate across generations.
2. Select two unused loopback backend ports (`BLUE_PORT`, `GREEN_PORT`) from the
   host's port inventory. There are deliberately no newly invented fixed ports.
   In each rendered generation plist set `BRIDGE_PORT` to its port,
   `BRIDGE_HOST=127.0.0.1`, `BRIDGE_SO_REUSEPORT_ENABLED=false`, and a unique label
   `com.user.dsh-hub-generation.<generation>`. Use the generation's own `start.sh`.
   The existing `start.sh` already exports `BRIDGE_PORT` (line 26); no change is needed.
3. Set `BRIDGE_DRAIN_CLOSE_LISTENER_EARLY_ENABLED=true` for these services, ensuring
   the selected dynamic config does not override it to false. The repository
   template `generation.dynamic_config.json` declares the flag with default false.
   Copy existing measured drain/exit settings from `com.user.dsh-hub` unchanged;
   do not reduce its 300-second launchd `ExitTimeOut`.
4. Bootstrap blue with `launchctl bootstrap gui/$(id -u) <blue.plist>` and check
   its direct `/health` and `/v1/models`, plus an authenticated synthetic request,
   without logging the key. Readiness must succeed before any publication.
5. The first transfer of :9882 from the existing direct listener to the new proxy
   needs a coordinated migration window: drain/bootout `com.user.dsh-hub`, then
   bootstrap `com.user.dsh-hub-accept-proxy` with blue as its initial backend.
   **This initial installation is not proven zero downtime.** The new proxy
   cannot bind while the old service still owns :9882.
6. For later upgrades, bootstrap green and verify direct readiness. Write
   `GREEN_PORT\n` to a sibling temporary file and atomically rename it over the
   control file (private parent directory, operator-owned). Send `kill -HUP
   <proxy-pid>`. This switches new TCP connections without replacing the proxy.
7. Verify new connections reach green and old streams continue on blue. Only
   then remove blue with `launchctl bootout gui/$(id -u) <blue.plist>`. Confirm
   that launchd delivers SIGTERM and honors its existing ExitTimeOut on the host.
   Its early-close flag closes just the listener before waiting for admitted
   turns. Templates retain `KeepAlive=true` for crash supervision; bootout removes
   the old job so intentional termination cannot respawn a retired generation.
   Keep the old release directory until all old connections and turns finish.
8. If green is unready, leave the file and proxy unchanged. If validation after
   switching fails, atomically restore the blue port and send SIGHUP **before**
   draining blue. Once blue has begun draining it is not a rollback target: launch
   and verify a fresh generation first.

Keep the stable proxy's `--backend-port` launch configuration aligned with the
last published generation before a proxy restart. A crash/restart of the proxy
is outside the uninterrupted backend-handover guarantee.

## Acceptance still required on the host/CI

Run `tests/test_accept_proxy.py` and `tests/test_drain_early_listener.py`, then a
real long SSE stream on blue while opening new TCP connections across a verified
green switch. Check sequence continuity, no duplication, no new connections to
blue, and readiness-failure rollback. The socket integration test skips on a
sandbox bind denial; such a skip is not evidence that handover works on macOS.
