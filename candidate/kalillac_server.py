"""Controlled single-worker launcher. Implementation only: no service installation.

Deployment identities scope both PostgreSQL and host-file singleton locks.
A password gate remains process-local; shared limiter storage is Slice 8.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shlex
import tempfile
import threading
import time

HEALTH_INTERVAL_SECONDS = 1.0
HEALTH_TIMEOUT_SECONDS = 3.0
# Operator-approved maximum grace after a fatal singleton/monitor failure.
FATAL_SHUTDOWN_SECONDS = 2.0

# Exit statuses. 0, 1 and 2 are what supervisors have always seen (tools/preview_supervisor.py matches them and
# the markers exactly). 3 and 4 exist only when opted into: EXIT_HELD needs KALILLAC_LAUNCHER_DISTINCT_EXITS=1
# (without it a held singleton still exits 1), EXIT_MAINTENANCE needs KALILLAC_MAINTENANCE_FILE. A systemd unit
# lists 2 3 4 in RestartPreventExitStatus= (deploy/ops/kalillac-restart-policy.conf.template).
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_HELD = 3
EXIT_MAINTENANCE = 4

MAINTENANCE_FILE_VARIABLE = "KALILLAC_MAINTENANCE_FILE"
DISTINCT_EXITS_VARIABLE = "KALILLAC_LAUNCHER_DISTINCT_EXITS"


class LauncherConfigError(Exception):
    pass


class SingletonHeld(Exception):
    pass


class MaintenanceActive(Exception):
    """The operator's maintenance marker exists: no singleton, no database, no application."""


class SingletonLost(Exception):
    """Ownership of the singleton is gone. cause is a fixed code naming how that was seen (diagnostics only)."""

    def __init__(self, cause="ownership_lost"):
        super().__init__(cause)
        self.cause = cause


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise LauncherConfigError()


@dataclass(frozen=True)
class Settings:
    deployment_id: str
    host: str
    port: int
    lock_directory: Path
    # Opt-in only (unset or empty: off, the launcher behaves exactly as before).
    maintenance_file: Path | None = None
    distinct_exits: bool = False


def settings(argv=None, environ=None):
    env = os.environ if environ is None else environ
    # The controlled launcher owns worker configuration. No inherited
    # supervisor setting may silently override its fixed workers=1.
    if any(env.get(name) for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS")):
        raise LauncherConfigError()
    try:
        gunicorn = shlex.split(env.get("GUNICORN_CMD_ARGS", ""))
    except ValueError:
        raise LauncherConfigError() from None
    if any(value in {"-w", "--workers"} or value.startswith(("--workers=", "-w"))
           for value in gunicorn):
        raise LauncherConfigError()
    if env.get("UVICORN_RELOAD", "").lower() in {"1", "true", "yes", "on"}:
        raise LauncherConfigError()
    # Exactly "1" turns distinct exit statuses on; anything but unset, "" or "1" is a configuration error, so a
    # mistyped value can never silently fall back to the restartable status 1 for a held singleton.
    distinct = env.get(DISTINCT_EXITS_VARIABLE, "")
    if distinct not in {"", "1"}:
        raise LauncherConfigError()
    # The marker path must be absolute: a relative one would depend on the working directory, and an unreplaced
    # template placeholder ("<STATE_DIR>/MAINTENANCE") is refused here rather than never matching.
    maintenance = env.get(MAINTENANCE_FILE_VARIABLE, "")
    if maintenance and not Path(maintenance).is_absolute():
        raise LauncherConfigError()
    parser = _Parser(description="Kalillac controlled single-worker launcher")
    parser.add_argument("--deployment-id", default=env.get("KALILLAC_DEPLOYMENT_ID"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--lock-directory", type=Path,
                        default=Path(env.get("KALILLAC_SINGLETON_LOCK_DIRECTORY",
                                             str(Path(tempfile.gettempdir()) / "kalillac-singletons"))))
    args = parser.parse_args(argv)
    if (not args.deployment_id
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", args.deployment_id) is None
            or not 1 <= args.port <= 65535):
        raise LauncherConfigError()
    return Settings(args.deployment_id, args.host, args.port, args.lock_directory,
                    Path(maintenance) if maintenance else None, distinct == "1")


def maintenance_marker(path):
    """None when the marker is absent; otherwise why the launcher must not start.

    lstat, not stat: a symlink (even a dangling one) is a present marker. Only a definite FileNotFoundError
    means absent; any other failure to look (permissions, I/O) fails closed as present.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return "unverifiable_" + type(error).__name__
    return "present"


def lock_key(deployment_id):
    material = ("kalillac-singleton-v1\0" + deployment_id).encode("ascii")
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big", signed=True)


class DatabaseSingleton:
    def __init__(self, engine, deployment_id):
        self._engine = engine
        self._key = lock_key(deployment_id)
        self._connection = None
        self._pid = None

    def acquire(self):
        from sqlalchemy import text
        try:
            self._connection = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            self._pid, acquired = self._connection.execute(
                text("SELECT pg_backend_pid(), pg_try_advisory_lock(:key)"),
                {"key": self._key},
            ).one()
            if not acquired:
                raise SingletonHeld()
        except BaseException:
            self.close()
            raise

    def check(self):
        from sqlalchemy import text
        if self._connection is None:
            raise SingletonLost("connection_missing")
        if self._connection.closed:
            raise SingletonLost("connection_closed")
        if self._connection.invalidated:
            raise SingletonLost("connection_invalidated")
        # A reconnect is not continuity of the original session lock.
        key = self._key & ((1 << 64) - 1)
        from sqlalchemy.exc import DBAPIError
        try:
            pid, held = self._connection.execute(text(
                "SELECT pg_backend_pid(), EXISTS (SELECT 1 FROM pg_locks "
                "WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted "
                "AND classid=:high AND objid=:low AND objsubid=1)"
            ), {"high": key >> 32, "low": key & 0xffffffff}).one()
        except DBAPIError as error:
            if (error.connection_invalidated or self._connection.invalidated
                    or self._connection.closed):
                raise SingletonLost("connection_lost_during_probe") from None
            raise
        if pid != self._pid:
            raise SingletonLost("backend_changed")
        if not held:
            raise SingletonLost("advisory_lock_not_held")

    def close(self):
        connection, self._connection = self._connection, None
        if connection is not None:
            # Physical close prevents a session-level advisory lock from
            # leaking back into the application's connection pool.
            try:
                connection.invalidate()
            finally:
                connection.close()


class HostSingleton:
    """Linux flock; the Windows byte-lock branch supports local verification."""
    def __init__(self, directory, deployment_id):
        digest = hashlib.sha256(deployment_id.encode("ascii")).hexdigest()
        self._path = Path(directory) / (digest + ".lock")
        self._file = None

    def acquire(self):
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._path, flags, 0o600)
        self._file = os.fdopen(fd, "r+b", buffering=0)
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    self._file.write(b"\0")
                self._file.seek(0)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise SingletonHeld() from None

    def check(self):
        if self._file is None or self._file.closed:
            raise SingletonLost("lock_file_closed")
        try:
            own, current = os.fstat(self._file.fileno()), self._path.stat()
        except (OSError, ValueError) as error:
            import errno
            if (isinstance(error, (ValueError, FileNotFoundError, NotADirectoryError))
                    or error.errno == errno.EBADF):
                raise SingletonLost("lock_file_missing") from None
            raise
        if (own.st_dev, own.st_ino) != (current.st_dev, current.st_ino):
            raise SingletonLost("lock_file_replaced")

    def close(self):
        if self._file is not None:
            self._file.close()
            self._file = None
        # Never unlink: another process may already be waiting on this inode.


class FatalShutdown:
    """A prestarted supervisor survives request/executor shutdown deadlocks.

    Once tripped it is never disarmed: even a nominal server.run() return cannot
    prove that every non-daemon worker has stopped. Process exit ends the daemon.
    """
    def __init__(self, terminate=None):
        self._terminate = os._exit if terminate is None else terminate
        self._lock = threading.Lock()
        self._trigger = threading.Event()
        self._deadline = threading.Event()
        self._tripped = False
        self._expires_at = None
        self._closed = False
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._watch, daemon=True,
                                        name="kalillac-singleton-fatal")
        self._thread.start()

    def trip(self):
        with self._lock:
            if not self._closed and not self._tripped:
                self._expires_at = time.monotonic() + FATAL_SHUTDOWN_SECONDS
                self._tripped = True
                self._trigger.set()

    def _watch(self):
        try:
            self._trigger.wait()
            with self._lock:
                tripped = self._tripped
            if tripped:
                self._deadline.wait(max(0.0, self._expires_at - time.monotonic()))
                self._terminate(1)
        except BaseException:
            self._terminate(1)

    def close(self):
        with self._lock:
            if self._tripped:
                return
            self._closed = True
            self._trigger.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join()


class SingletonMonitor:
    """Typed failures and a serialized ownership handoff after draining."""
    def __init__(self, lease, server, *, on_failure=None):
        self.lease, self.server = lease, server
        self.lost = False
        self._on_failure = on_failure
        self._state_lock = threading.Lock()
        self._check_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._phase = "running"
        self._cleanup_failed = False
        self._stop = threading.Event()
        self._thread = None
        self._probe = None
        # Diagnostics only (never decide anything): the last check that confirmed ownership, and how late the
        # monitor's last wait returned compared with its interval (a starved or suspended process wakes late).
        self._last_ok = time.monotonic()
        self._loop_delay = 0.0
        self._probe_started = None

    def _lost(self, *, reason="ownership", cause="unknown"):
        with self._state_lock:
            if self.lost:
                return
            if self._phase in {"releasing", "closed"} and reason != "handoff":
                return
            if self._phase == "draining" and reason == "infrastructure":
                return
            self.lost = True
            phase = self._phase
            # Confirmed ownership loss is fatal in running AND draining.
            # No thread allocation is needed to arm the prestarted supervisor.
            if self._on_failure is not None:
                try:
                    self._on_failure()
                except BaseException:
                    os._exit(1)
            self.server.should_exit = True
        try:
            # Why, as fixed codes and durations, on its own line before the unchanged marker (which supervisors
            # match exactly): the cause, the category it was decided under, the phase, how long since ownership
            # was last confirmed, how late the monitor's last wait returned, and how long the probe had run.
            now = time.monotonic()
            probe = "none" if self._probe_started is None else int((now - self._probe_started) * 1000)
            print(f"SINGLETON_LOSS_REASON cause={cause} category={reason} phase={phase} "
                  f"since_last_ok_ms={int((now - self._last_ok) * 1000)} "
                  f"monitor_wake_delay_ms={int(self._loop_delay * 1000)} probe_ms={probe}", flush=True)
        except Exception:
            pass
        try:
            print("SINGLETON_LOCK_LOST", flush=True)
        except Exception:
            pass

    def _check_locked(self):
        with self._state_lock:
            if self._phase in {"releasing", "closed"}:
                return
        try:
            self.lease.check()
        except SingletonLost as lost:
            self._lost(reason="ownership", cause=lost.cause)
        except BaseException as error:
            self._lost(reason="infrastructure", cause="check_error_" + type(error).__name__)
        else:
            self._last_ok = time.monotonic()

    def check_once(self):
        with self._check_lock:
            self._check_locked()

    def _finish_release(self):
        # This is the only final ownership-release path once a monitor exists.
        # The final check and release are one serialized handoff: no timer tick
        # or caller-side gap separates stopping checks from intentional release.
        with self._check_lock:
            with self._state_lock:
                if self._phase == "closed":
                    return
            if not self.lost:
                self._check_locked()
            with self._state_lock:
                self._phase = "releasing"
            try:
                self.lease.close()
            except BaseException:
                self._cleanup_failed = True
                self._lost(reason="handoff", cause="release_failed")
                raise
            finally:
                with self._state_lock:
                    self._phase = "closed"

    def _watch(self):
        while True:
            try:
                # Never overlap access to the dedicated singleton connection,
                # even when a draining probe outlives its health timeout.
                if self._probe is not None and self._probe.ident is not None:
                    while self._probe.is_alive():
                        self._probe.join(timeout=HEALTH_INTERVAL_SECONDS)
                        if self.lost:
                            return
                waited = time.monotonic()
                if self._stop.wait(HEALTH_INTERVAL_SECONDS):
                    self._finish_release()
                    return
                self._loop_delay = max(0.0, time.monotonic() - waited - HEALTH_INTERVAL_SECONDS)
                done = threading.Event()
                def probe():
                    started = time.monotonic()
                    try:
                        self.check_once()
                    except BaseException as error:
                        self._lost(reason="infrastructure", cause="probe_error_" + type(error).__name__)
                    finally:
                        done.set()
                        if self.lost and self._probe_started is not None:
                            # A probe that finished after its loss was decided: whether ownership was in fact
                            # still confirmed (a starved probe) or not. Diagnostics only.
                            held = self._last_ok >= started
                            try:
                                print(f"SINGLETON_PROBE_FINISHED_LATE held={'yes' if held else 'no'} "
                                      f"probe_ms={int((time.monotonic() - started) * 1000)}", flush=True)
                            except Exception:
                                pass
                self._probe_started = time.monotonic()
                self._probe = threading.Thread(target=probe, daemon=True,
                                               name="kalillac-singleton-probe")
                self._probe.start()
                if not done.wait(HEALTH_TIMEOUT_SECONDS):
                    self._lost(reason="infrastructure", cause="probe_timeout")
                else:
                    self._probe_started = None
            except BaseException as error:
                self._lost(reason="infrastructure", cause="monitor_error_" + type(error).__name__)
            if self.lost:
                return
            # A suppressed teardown infrastructure failure does not stop the
            # monitor: it retries ownership checks until final handoff.

    def start(self):
        self._thread = threading.Thread(target=self._watch, daemon=True,
                                        name="kalillac-singleton-monitor")
        self._thread.start()

    def begin_shutdown(self):
        with self._state_lock:
            if self._phase == "running":
                self._phase = "draining"
        # Deliberately keep monitoring throughout graceful draining.

    def close(self):
        with self._close_lock:
            with self._state_lock:
                if self._phase == "closed":
                    return not self._cleanup_failed
            self.begin_shutdown()
            # Ask the existing monitor thread to perform the last check/release.
            # No new probe thread must be allocated during final cleanup.
            self._stop.set()
            if self._thread is not None and self._thread.ident is not None:
                self._thread.join(timeout=2 * HEALTH_TIMEOUT_SECONDS)
                if self._thread.is_alive():
                    self._lost(reason="handoff", cause="monitor_not_stopped")
                    return False
            if self._probe is not None and self._probe.ident is not None:
                self._probe.join(timeout=HEALTH_TIMEOUT_SECONDS)
                if self._probe.is_alive():
                    self._lost(reason="handoff", cause="probe_not_stopped")
                    return False
            # Startup failure or an already-latched fatal decision can leave
            # no monitor thread. There is then no concurrent ownership probe.
            self._finish_release()
            return not self._cleanup_failed


def main(argv=None):
    lease = monitor = fatal = config = None
    result = EXIT_FAILED
    try:
        config = settings(argv)
        # Maintenance is decided before anything else: no singleton, no database import, no application import.
        # A process that is already running is not affected; the operator stops it (deploy/ops/maintenance.md).
        if config.maintenance_file is not None:
            reason = maintenance_marker(config.maintenance_file)
            if reason is not None:
                if reason != "present":
                    print(f"MAINTENANCE_MARKER_UNVERIFIABLE error={reason[len('unverifiable_'):]}", flush=True)
                raise MaintenanceActive()
        # These imports remain lazy: disabled database/account mode does not
        # acquire a database dependency or connection merely to parse settings.
        from kalillac_db.config import database_enabled
        if database_enabled():
            from kalillac_db.engine import get_engine
            lease = DatabaseSingleton(get_engine(), config.deployment_id)
        else:
            lease = HostSingleton(config.lock_directory, config.deployment_id)
        lease.acquire()
        fatal = FatalShutdown()
        fatal.start()
        import uvicorn
        class ControlledServer(uvicorn.Server):
            async def shutdown(self, sockets=None):
                # Uvicorn calls this before closing listeners or draining work.
                # Do not defer the monitor transition until run() returns.
                monitor.begin_shutdown()
                await super().shutdown(sockets=sockets)

        server = ControlledServer(uvicorn.Config(
            "app_fastapi_candidate:api", host=config.host, port=config.port,
            workers=1, reload=False,
        ))
        monitor = SingletonMonitor(lease, server, on_failure=fatal.trip)
        monitor.start()
        print("SINGLETON_LOCK_ACQUIRED", flush=True)
        server.run()
        result = EXIT_FAILED if monitor.lost or not server.started else EXIT_OK
    except LauncherConfigError:
        print("LAUNCHER_CONFIG_INVALID", flush=True)
        result = EXIT_CONFIG
    except MaintenanceActive:
        print("MAINTENANCE_ACTIVE", flush=True)
        result = EXIT_MAINTENANCE
    except SingletonHeld:
        print("SINGLETON_LOCK_HELD", flush=True)
        # Unchanged (1) unless opted into: the preview supervisor reads the marker, systemd reads the status.
        result = EXIT_HELD if config is not None and config.distinct_exits else EXIT_FAILED
    except Exception:
        print("SINGLETON_START_FAILED", flush=True)
        result = EXIT_FAILED
    finally:
        try:
            if monitor is not None:
                if not monitor.close() or monitor.lost:
                    result = EXIT_FAILED
            elif lease is not None:
                # Only acquisition/monitor-construction failure reaches this
                # fallback; a constructed monitor owns final cleanup.
                lease.close()
        finally:
            if fatal is not None:
                fatal.close()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
