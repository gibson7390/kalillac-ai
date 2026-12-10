"""Own one attached tmux control client and its protected qualification worker."""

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


def emit(record):
    # Frame each typed record as one system call on the shared serial device.
    frame = f"\n{record}\n".encode("ascii")
    if os.write(1, frame) != len(frame):
        raise OSError("short serial write")


def exit_status(code):
    return code if code >= 0 else 128 - code


def client_failure_reason(path):
    with path.open("rb") as log:
        detail = log.read(4096).lower()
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
    client.stdin.close()
    try:
        client.wait(timeout=3)
    except subprocess.TimeoutExpired:
        client.kill()
        client.wait()
    # A server exit can leave an unbound socket inode. Remove only a socket
    # created during this invocation, after confirming there is no listener.
    deadline = time.monotonic() + 2
    requested = False
    while os.path.lexists(SOCKET):
        if time.monotonic() >= deadline:
            return False
        try:
            metadata = SOCKET.lstat()
        except FileNotFoundError:
            return True
        if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != 0:
            return False
        with socket.socket(socket.AF_UNIX) as probe:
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
                continue
            except TimeoutError:
                pass
        if not requested:
            requested = True
            try:
                subprocess.run([tmux, "-S", SOCKET, "kill-server"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                return False
        time.sleep(0.05)
    return True


def supervise(case, work, startup_seconds=12, session_seconds=300, tmux=TMUX):
    stop_signal = None

    def report(kind, detail):
        emit(f"MAINT_CI {kind} {case} {detail}")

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
            offset = records.tell()
            line = records.readline()
            if not line.endswith(b"\n"):
                records.seek(offset)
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
            emit(line)

    try:
        report("STAGE", "tmux-launch")
        check_interruption()
        parent = SOCKET.parent.stat()
        if os.geteuid() != 0 or parent.st_uid != 0 or parent.st_mode & 0o077:
            raise SessionFailure("unprotected-socket-parent", 2)
        if os.path.lexists(SOCKET):
            raise SessionFailure("socket-already-exists", 2)
        status = work / "driver.status"
        if any(os.path.lexists(path) for path in (status, status.with_suffix(".pending"))):
            raise SessionFailure("stale-worker-status", 2)
        client_log = work / "tmux.log"
        with (work / "driver.records").open("x+b") as records, client_log.open("xb") as private:
            try:
                # Control mode keeps an attached client with pipe input and no
                # controlling terminal. Keep stdin open for the whole session.
                client = subprocess.Popen(
                    [tmux, "-C", "-f", "/dev/null", "-S", SOCKET, "new-session", "-s", "qualification",
                     sys.executable, "-I", Path(__file__).resolve(), "worker", case, work],
                    stdin=subprocess.PIPE, stdout=private, stderr=private, start_new_session=True,
                )
            except FileNotFoundError:
                raise SessionFailure("tmux-command-missing", 127) from None
            start = heartbeat = time.monotonic()
            while True:
                check_interruption()
                drain(records)
                if status.exists():
                    drain(records)
                    value = status.read_bytes()
                    if not re.fullmatch(rb"(0|[1-9][0-9]{0,2})\n", value) or int(value) > 255:
                        raise SessionFailure("invalid-worker-status", 2)
                    rc = int(value)
                    report("CHECK", f"driver-exit={rc}")
                    if rc:
                        raise SessionFailure("driver-failed", rc)
                    if not {"worker-started", "driver-started", "scenario-entered", "scenario-completed"} <= seen:
                        raise SessionFailure("driver-exited-before-scenario-completion", 2)
                    break
                if client.poll() is not None:
                    if status.exists():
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
        except OSError:
            rc = 74
    except OSError as error:
        # A failed serial write may also prevent the diagnostic from reaching
        # the runner. Bootstrap reports the reserved I/O status separately.
        rc = 74
        try:
            report("DIAG", f"supervisor-io-error errno={error.errno or 0}")
        except OSError:
            pass
    finally:
        if client is not None:
            for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, signal.SIG_IGN)
            try:
                if not stop_client(client, tmux):
                    report("DIAG", "tmux-socket-cleanup-failed")
                    rc = rc or 1
            except OSError:
                rc = 74
    return rc


if __name__ == "__main__":
    os.umask(0o077)
    mode, scenario, directory = sys.argv[1:]
    if scenario not in CASES or mode not in {"supervise", "worker"}:
        raise SystemExit(2)
    run = supervise if mode == "supervise" else worker
    raise SystemExit(run(scenario, Path(directory)))
