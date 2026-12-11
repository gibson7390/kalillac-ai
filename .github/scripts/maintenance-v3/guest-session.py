"""Own one attached tmux control client and its protected qualification worker."""

import errno
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import time


CASES = {"clean", "mount-refusal", "state-failure", "early-failure", "late-failure"}
SOCKET = Path("/root/kalillac-maint.tmux")
TMUX = "/usr/bin/tmux"
TOOLS = re.compile(r"MAINT_CI TOOL (kernel|util-linux|systemd|cryptsetup-bin|postgresql-16|nginx|nftables|rsync) [a-zA-Z0-9._:+~=-]{1,80}")


class BoundaryError(Exception):
    def __init__(self, operation, errno=0, written=0):
        self.operation = operation
        self.errno = errno or 0
        self.written = written


def io_call(operation, method, *args, **kwargs):
    try:
        return method(*args, **kwargs)
    except OSError as error:
        raise BoundaryError(operation, error.errno) from None


def write_frame(fd, frame):
    remaining = memoryview(frame)
    while remaining:
        written = len(frame) - len(remaining)
        try:
            count = os.write(fd, remaining)
        except OSError as error:
            raise BoundaryError("serial-write", error.errno, written) from None
        if not count:
            raise BoundaryError("serial-zero-write", written=written)
        remaining = remaining[count:]


def emit(record, serial):
    frame = f"\n{record}\n".encode("ascii")
    if serial is None:
        write_frame(1, frame)
        return
    # Open a fresh descriptor for each frame. Bootstrap has its own serial
    # writer and can relay an I/O diagnostic without inheriting this descriptor.
    fd = io_call("serial-open", os.open, serial, os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC)
    try:
        write_frame(fd, frame)
    except BoundaryError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    io_call("serial-close", os.close, fd)


def report_io(error):
    # Bootstrap captures this compact receipt on a pipe, independent of ttyS0.
    # No exception strings, paths, driver output, or environment values cross it.
    receipt = f"MAINT_IO {error.operation} {error.errno} {error.written}\n".encode("ascii")
    try:
        if os.write(2, receipt) != len(receipt):
            return 75
    except OSError:
        return 75
    return 74


def path_present(path, operation):
    try:
        io_call(operation, path.lstat)
    except BoundaryError as error:
        if error.errno == errno.ENOENT:
            return False
        raise
    return True


def exit_status(code):
    return code if code >= 0 else 128 - code


def client_failure_reason(path):
    with io_call("client-log-read-open", path.open, "rb") as log:
        detail = io_call("client-log-read", log.read, 4096).lower()
    if b"permission denied" in detail or b"operation not permitted" in detail:
        return "permission-denied"
    if b"address already in use" in detail or b"duplicate session" in detail:
        return "socket-or-session-conflict"
    if b"no server running" in detail or b"error connecting" in detail:
        return "socket-connection-failed"
    if b"no such file" in detail or b"not found" in detail:
        return "missing-command-or-input"
    return "unclassified"


def worker(case, work):
    records = work / "driver.records"
    status = work / "driver.status"
    driver = work / "guest.sh"
    if os.environ.get("TMUX", "").split(",", 1)[0] != str(SOCKET):
        return 2
    with records.open("a", encoding="ascii") as output:
        print(f"MAINT_CI CHECK {case} worker-started", file=output)
    with (work / "driver.log").open("xb") as log:
        if driver.is_file():
            rc = exit_status(subprocess.run(
                ["/bin/bash", driver, case], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                env={**os.environ, "MAINT_CI_RECORDS": str(records)},
            ).returncode)
        else:
            with records.open("a", encoding="ascii") as output:
                print(f"MAINT_CI DIAG {case} missing-driver", file=output)
            rc = 127
    pending = status.with_suffix(".pending")
    pending.write_text(f"{rc}\n", encoding="ascii")
    pending.replace(status)
    return rc


class SessionFailure(Exception):
    def __init__(self, reason, code):
        self.reason = reason
        self.code = code


def stop_client(client, tmux):
    """Close our protected socket and reap the exact client we launched."""
    io_call("client-control-close", client.stdin.close)
    try:
        io_call("client-wait", client.wait, timeout=3)
    except subprocess.TimeoutExpired:
        io_call("client-kill", client.kill)
        io_call("client-wait", client.wait)
    # A server exit can leave an unbound socket inode. Remove only a socket
    # created during this invocation, after confirming there is no listener.
    deadline = time.monotonic() + 2
    requested = False
    while path_present(SOCKET, "socket-cleanup-stat"):
        if time.monotonic() >= deadline:
            return False
        try:
            metadata = SOCKET.lstat()
        except FileNotFoundError:
            return True
        except OSError as error:
            raise BoundaryError("socket-cleanup-stat", error.errno) from None
        if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != 0:
            return False
        with io_call("socket-probe-open", socket.socket, socket.AF_UNIX) as probe:
            try:
                probe.settimeout(0.25)
                probe.connect(str(SOCKET))
            except FileNotFoundError:
                return True
            except ConnectionRefusedError:
                try:
                    if SOCKET.lstat().st_ino == metadata.st_ino:
                        SOCKET.unlink()
                except FileNotFoundError:
                    return True
                except OSError as error:
                    raise BoundaryError("socket-cleanup-unlink", error.errno) from None
                continue
            except TimeoutError:
                pass
            except OSError as error:
                raise BoundaryError("socket-probe-connect", error.errno) from None
        if not requested:
            requested = True
            try:
                subprocess.run([tmux, "-S", SOCKET, "kill-server"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
            except OSError as error:
                raise BoundaryError("socket-stop-spawn", error.errno) from None
            except subprocess.TimeoutExpired:
                return False
        time.sleep(0.05)
    return True


def supervise(case, work, startup_seconds=12, session_seconds=300, tmux=TMUX, serial=None):
    stop_signal = None

    def report(kind, detail):
        emit(f"MAINT_CI {kind} {case} {detail}", serial)

    def interrupted(signum, _frame):
        nonlocal stop_signal
        # Defer the interruption until the launched client is tracked.
        stop_signal = signum

    def check_interruption():
        if stop_signal is not None:
            raise SessionFailure(f"supervisor-interrupted signal={stop_signal}", 128 + stop_signal)

    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupted)

    client = None
    rc = 1
    last_stage = "tmux-launch"
    seen = set()
    pattern = re.compile(rf"MAINT_CI (CHECK|DIAG|STAGE) {case} ([a-zA-Z0-9 ._:+~=-]{{1,110}})")

    def drain(records):
        nonlocal last_stage
        while True:
            offset = io_call("records-tell", records.tell)
            line = io_call("records-read", records.readline)
            if not line.endswith(b"\n"):
                io_call("records-seek", records.seek, offset)
                return
            line = line.rstrip(b"\r\n").decode("ascii", errors="replace")
            match = pattern.fullmatch(line)
            if not match and not TOOLS.fullmatch(line):
                continue
            if match and match[1] == "STAGE" and re.fullmatch(r"[a-zA-Z0-9_-]+", match[2]):
                last_stage = match[2]
            if match and match[1] == "CHECK":
                if match[2] == "worker-started" and "worker-started" not in seen:
                    report("CHECK", "tmux-launch-ok")
                seen.add(match[2])
            emit(line, serial)

    try:
        report("STAGE", "tmux-launch")
        check_interruption()
        parent = io_call("socket-parent-stat", SOCKET.parent.stat)
        if os.geteuid() != 0 or parent.st_uid != 0 or parent.st_mode & 0o077:
            raise SessionFailure("unprotected-socket-parent", 2)
        if path_present(SOCKET, "socket-check"):
            raise SessionFailure("socket-already-exists", 2)
        status = work / "driver.status"
        if any(path_present(path, "worker-status-check") for path in (status, status.with_suffix(".pending"))):
            raise SessionFailure("stale-worker-status", 2)
        client_log = work / "tmux.log"
        with io_call("records-open", (work / "driver.records").open, "x+b") as records, \
                io_call("client-log-open", client_log.open, "xb") as private:
            try:
                # Control mode keeps an attached client with pipe input and no
                # controlling terminal. Keep stdin open for the whole session.
                client = subprocess.Popen(
                    [tmux, "-C", "-f", "/dev/null", "-S", SOCKET, "new-session", "-s", "qualification",
                     sys.executable, "-I", io_call("worker-path-resolve", Path(__file__).resolve),
                     "worker", case, work],
                    stdin=subprocess.PIPE, stdout=private, stderr=private, start_new_session=True,
                )
            except FileNotFoundError:
                raise SessionFailure("tmux-command-missing", 127) from None
            except OSError as error:
                raise BoundaryError("client-spawn", error.errno) from None
            start = heartbeat = time.monotonic()
            while True:
                check_interruption()
                drain(records)
                if path_present(status, "worker-status-check"):
                    drain(records)
                    value = io_call("worker-status-read", status.read_bytes)
                    if not re.fullmatch(rb"(0|[1-9][0-9]{0,2})\n", value) or int(value) > 255:
                        raise SessionFailure("invalid-worker-status", 2)
                    rc = int(value)
                    report("CHECK", f"driver-exit={rc}")
                    if rc:
                        raise SessionFailure("driver-failed", rc)
                    if not {"worker-started", "driver-started", "scenario-entered", "scenario-completed"} <= seen:
                        raise SessionFailure("driver-exited-before-scenario-completion", 2)
                    break
                if io_call("client-poll", client.poll) is not None:
                    if path_present(status, "worker-status-check"):
                        continue
                    drain(records)
                    phase = "without-worker-status" if "worker-started" in seen else "before-worker"
                    raise SessionFailure(
                        f"tmux-client-exited-{phase} exit={exit_status(client.returncode)} "
                        f"reason={client_failure_reason(client_log)}", 1,
                    )
                now = time.monotonic()
                if "driver-started" not in seen and now - start >= startup_seconds:
                    raise SessionFailure("driver-startup-deadline", 124)
                if now - start >= session_seconds:
                    raise SessionFailure("driver-session-deadline", 124)
                if now - heartbeat >= 10:
                    report("CHECK", f"driver-running elapsed-seconds={int(now - start)}")
                    heartbeat = now
                time.sleep(0.1)
    except SessionFailure as error:
        rc = error.code
        try:
            report("DIAG", f"{error.reason} last-stage={last_stage}")
        except BoundaryError as io_error:
            rc = report_io(io_error)
    except BoundaryError as error:
        rc = report_io(error)
    except OSError as error:
        rc = report_io(BoundaryError("supervisor-file-close", error.errno))
    finally:
        if client is not None:
            for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, signal.SIG_IGN)
            try:
                if not stop_client(client, tmux):
                    report("DIAG", "tmux-socket-cleanup-failed")
                    rc = rc or 1
            except BoundaryError as error:
                status_code = report_io(error)
                rc = max(rc, status_code) if rc in (74, 75) else status_code
            except OSError as error:
                status_code = report_io(BoundaryError("socket-cleanup-io", error.errno))
                rc = max(rc, status_code) if rc in (74, 75) else status_code
    return rc


if __name__ == "__main__":
    os.umask(0o077)
    mode, scenario, directory, *arguments = sys.argv[1:]
    if scenario not in CASES or mode not in {"supervise", "worker"}:
        raise SystemExit(2)
    if mode == "supervise" and len(arguments) <= 1:
        raise SystemExit(supervise(scenario, Path(directory), serial=arguments[0] if arguments else None))
    if mode == "worker" and not arguments:
        raise SystemExit(worker(scenario, Path(directory)))
    raise SystemExit(2)
