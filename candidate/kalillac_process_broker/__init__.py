"""Helper-process broker (Phase 4C.3B stage S3, lifecycle boundary S3-L). DORMANT: no application module imports it.

A process whose cryptographic authority is active can create no processes at all (S3-L: the kernel refuses fork,
vfork, every non-thread clone and clone3 in that process), so no code ever runs as a child in its address space.
Legitimate helpers - the file-generation worker is one - are created by this broker instead:

* The broker is a **fresh interpreter** (``python -I -B``), started by the encrypting process **before** that process
  activates its authority. It never imports the authority or the foundation and holds no key material. It sets its
  own no-new-privileges flag, so neither it nor any helper it starts can gain privileges.
* The encrypting process talks to it over a private Unix ``SOCK_SEQPACKET`` socket pair (the only handle to it). The
  broker starts each helper with ``subprocess.Popen`` (``close_fds=True``, an explicit environment and working
  directory), so every pre-exec step of the helper runs in the broker, never in the encrypting process. The parent's
  ends of the helper's pipes are passed back over the socket (``SCM_RIGHTS``); the encrypting process then reads and
  writes them directly, and asks the broker to kill a helper. The broker reports each helper's exit status.
* Fail closed: a broker that cannot be started (for example after activation: the kernel refuses), that does not
  confirm readiness and no-new-privileges, or that is lost, refuses every further launch with ``BrokerUnavailable``
  (an ``OSError``), and any helper whose exit status can no longer be learned reports a failure status.

Ownership and lifecycle (the complete contract is PROCESS_BROKER_LIFECYCLE in the S3 evidence):

* **Requests.** A launch is admitted only while the broker is open (not closing, not lost). From admission it is
  recorded, and so is the helper it may create (the helper is owned from that moment, before it exists). One
  absolute deadline covers submission, the reply and completion: sending never waits past it (a blocked channel
  cannot hold a caller), the reply is awaited only until it, and it travels with the request, so the broker refuses
  to start a helper for a request that has already expired. Every request record is retired exactly once: on its
  reply, when it was never sent, when it is answered late, or when the channel fails.
* **Late replies.** A reply that arrives after its caller has given up (deadline or close) is accounted for: its
  descriptors are closed at once (each transferred descriptor is closed exactly once, by the caller who took it or
  here), and a helper it reports is killed and stays owned until its exit is reported.
* **Helpers.** In the broker, each helper is registered before any reply names it. Whatever ends the broker's
  service - an ordinary shutdown, the encrypting process going away, a reply that cannot be sent, a malformed
  request - it kills every helper it still owns, reaps it, reports its exit while it still can, and exits.
* **Shutdown.** ``close()`` stops admissions first, cancels pending launches, and asks the broker to shut down; it
  then collects the remaining replies and exit reports, closes the channel and reaps the broker, all within its
  deadline (if the broker does not finish in time it is killed: see the limitation below). Repeated and concurrent
  calls are safe and return the same status.
* **Channel failure.** If the channel fails or the broker sends anything malformed, the encrypting side marks the
  broker lost (every further launch is refused, every helper whose status is unknown reports the failure status
  -255), shuts its end down so the broker ends its helpers, and reaps the broker.

``Broker.subprocess_interface()`` returns the subset of the ``subprocess`` module a caller such as the file worker
uses (``Popen`` with ``stdin``/``stdout`` = ``PIPE`` or ``DEVNULL``, ``stderr`` = ``DEVNULL``, ``env``, ``cwd``,
``close_fds=True``; the process's ``stdin``, ``stdout``, ``poll``, ``wait(timeout)``, ``kill``, ``returncode``,
``pid``; ``PIPE``, ``DEVNULL``, ``TimeoutExpired``). Anything else is refused, never approximated.

Linux only (the platform on which S3-L is enforced). Not claimed: protection against hostile code in the encrypting
process (it holds the socket and may ask for any program to be started - always a fresh image, never a continuation
of itself), or against other processes of the same user. Abrupt death of the broker itself (SIGKILL, or killed at a
close deadline) leaves the helpers it was running without their owner: they end when their pipes close or by their
own limits, not by the broker.
"""
from __future__ import annotations

import collections
import ctypes
import json
import os
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

__all__ = ["BrokerUnavailable", "Broker", "BrokeredProcess", "start"]

_PACKAGE_PARENT = str(Path(__file__).resolve().parents[1])
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); import kalillac_process_broker as broker; "
         "broker._serve(int(sys.argv[2]))")
_MAX_MESSAGE = 1 << 20
_MAX_DESCRIPTORS = 2                 # a reply carries at most a helper's stdin and stdout
_PR_SET_NO_NEW_PRIVS, _PR_GET_NO_NEW_PRIVS = 38, 39
_LOST = -255                         # the status of a helper whose real exit status can no longer be learned
_BROKER_ENVIRONMENT = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "HOME")
_KILL_SEND_SECONDS = 1.0             # how long a kill request may wait for the channel
_REAP_SECONDS = 10.0                 # how long the broker waits for a killed helper (SIGKILL: normally at once)


class BrokerUnavailable(OSError):
    """No helper can be started through this broker. ``code`` is a fixed, content-free identifier: not_started,
    not_ready, unsupported_platform, closed, lost, timeout, spawn_failed or protocol."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def start(*, python: str | None = None, timeout: float = 30.0) -> "Broker":
    """Start the broker. Must happen before the calling process activates its cryptographic authority (afterwards
    the kernel refuses to create it, and this raises BrokerUnavailable("not_started"))."""
    if not sys.platform.startswith("linux"):
        raise BrokerUnavailable("unsupported_platform")
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        environment = {name: os.environ[name] for name in _BROKER_ENVIRONMENT if name in os.environ}
        process = subprocess.Popen([python or sys.executable, "-I", "-B", "-c", _BOOT, _PACKAGE_PARENT,
                                    str(theirs.fileno())], pass_fds=[theirs.fileno()], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, close_fds=True, env=environment, cwd=_PACKAGE_PARENT)
    except (OSError, ValueError):
        ours.close()
        raise BrokerUnavailable("not_started") from None
    finally:
        theirs.close()
    broker = Broker(ours, process)
    broker._ready(timeout)
    return broker


class BrokeredProcess:
    """A helper started by the broker: the ``subprocess.Popen`` subset documented above."""

    def __init__(self, broker: "Broker", ident: int, args: list) -> None:
        self._broker, self._ident, self.args = broker, ident, args
        self.pid = None
        self.stdin = self.stdout = self.stderr = None
        self.returncode = None
        self._exited = threading.Event()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            self._broker._kill(self._ident)

    def _finish(self, returncode: int) -> None:
        if self.returncode is None:
            self.returncode = returncode
        self._exited.set()


class _Request:
    """One admitted request. state: pending (sent or being sent, no reply yet), answered (reply stored, not yet taken
    by its caller), or abandoned (its caller gave up: deadline, close or loss; a late reply is accounted for)."""
    __slots__ = ("ident", "state", "event", "reply", "fds")

    def __init__(self, ident: int) -> None:
        self.ident, self.state, self.event, self.reply, self.fds = ident, "pending", threading.Event(), None, []


def _close_all(fds) -> int:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass
    return len(fds)


class Broker:
    """The encrypting process's side of a running broker."""

    def __init__(self, sock: socket.socket, process: subprocess.Popen) -> None:
        self._sock, self._process = sock, process
        self._send_lock, self._lock = threading.Lock(), threading.Lock()
        self._readiness = _Request(0)                  # kept here: a broker that dies at once is failed closed
        self._requests: dict = {0: self._readiness}    # ident -> _Request, until retired (0: the readiness reply)
        self._children: dict = {}                      # ident -> BrokeredProcess, owned until its exit is known
        self._next, self._held = 0, 0                  # _held: received descriptors not yet taken or closed
        self._lost = self._closing = False
        self._closed, self._close_status = threading.Event(), None
        self.stats = collections.Counter()
        self._reader = threading.Thread(target=self._read, name="kalillac-process-broker", daemon=True)
        self._reader.start()

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def lost(self) -> bool:
        return self._lost

    def resources(self) -> dict:
        """What this side currently owns (all zero once a closed broker has been reaped)."""
        with self._lock:
            return {"requests": len(self._requests), "children": len(self._children),
                    "held_descriptors": self._held, "lost": self._lost, "closing": self._closing,
                    "broker_running": self._process.poll() is None}

    def _ready(self, timeout: float) -> None:
        request = self._readiness
        request.event.wait(timeout)
        with self._lock:
            reply = request.reply if request.state == "answered" else None
            self._requests.pop(0, None)
            self._held -= _close_all(request.fds)
            request.state = "abandoned"
        if not isinstance(reply, dict) or reply.get("ready") is not True or reply.get("no_new_privileges") is not True:
            self.close(timeout=5.0)
            raise BrokerUnavailable("not_ready")

    def _send(self, data: bytes, deadline: float) -> bool:
        """Sends one message by the monotonic deadline: True if sent, False if the deadline passed first (nothing was
        sent: a message is queued whole or not at all). Raises BrokerUnavailable("lost") if the channel failed."""
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._send_lock.acquire(timeout=remaining):
            return False
        try:
            writable = select.poll()
            writable.register(self._sock, select.POLLOUT)
            while True:
                try:
                    self._sock.send(data, socket.MSG_DONTWAIT)
                    return True
                except (BlockingIOError, InterruptedError):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    if writable.poll(max(1, int(min(remaining, 0.05) * 1000))):
                        time.sleep(min(0.005, remaining))    # writable, yet not for this message: no busy loop
                except OSError:
                    raise BrokerUnavailable("lost") from None
        except (OSError, ValueError):                    # the socket is already closed
            raise BrokerUnavailable("lost") from None
        finally:
            self._send_lock.release()

    def _kill(self, ident: int) -> None:
        data = json.dumps({"op": "kill", "id": ident}).encode("utf-8")
        try:
            if not self._send(data, time.monotonic() + _KILL_SEND_SECONDS):
                self.stats["kill_not_sent"] += 1             # the broker still owns it: ended at its shutdown
        except BrokerUnavailable:
            pass

    def popen(self, args, *, stdin=None, stdout=None, stderr=None, env=None, cwd=None, close_fds=True,
              timeout: float = 30.0) -> BrokeredProcess:
        streams = {subprocess.PIPE: "pipe", subprocess.DEVNULL: "devnull"}
        if not (isinstance(args, (list, tuple)) and args and all(type(a) is str for a in args)) \
                or stdin not in streams or stdout not in streams or stderr != subprocess.DEVNULL \
                or close_fds is not True or not (env is None or (type(env) is dict and all(
                    type(k) is str and type(v) is str for k, v in env.items()))) \
                or not (cwd is None or type(cwd) is str) or type(timeout) not in (int, float) or timeout <= 0:
            raise ValueError("unsupported helper request")
        deadline = time.monotonic() + timeout
        with self._lock:
            if self._closing:
                raise BrokerUnavailable("closed")
            if self._lost:
                raise BrokerUnavailable("lost")
            self._next += 1
            ident = self._next
            data = json.dumps({"op": "spawn", "id": ident, "args": list(args), "env": env, "cwd": cwd,
                               "stdin": streams[stdin], "stdout": streams[stdout], "deadline": deadline}).encode()
            if len(data) > _MAX_MESSAGE:
                raise ValueError("unsupported helper request")
            request, child = _Request(ident), BrokeredProcess(self, ident, list(args))
            self._requests[ident] = request                 # recorded from admission ...
            self._children[ident] = child                   # ... and so is the helper it may create
            self.stats["admitted"] += 1
        try:
            sent = self._send(data, deadline)
        except BrokerUnavailable:
            sent = None
        if not sent:                                        # never reached the broker: nothing can exist for it
            with self._lock:
                self._requests.pop(ident, None)
                self._children.pop(ident, None)
                request.state = "abandoned"
            self.stats["not_sent"] += 1
            raise BrokerUnavailable("lost" if sent is None else "timeout")
        request.event.wait(max(0.0, deadline - time.monotonic()))
        with self._lock:
            if request.state == "answered":                 # the reply arrived: this caller takes it
                self._requests.pop(ident, None)
                reply, fds = request.reply, request.fds
                self._held -= len(fds)
                request.fds = []
            else:                                           # deadline, close or loss: the caller gives up
                reply, fds = None, []
                code = "lost" if self._lost else "closed" if self._closing else "timeout"
                if self._lost:
                    self._requests.pop(ident, None)
                request.state = "abandoned"                 # a late reply is accounted for by the reader
            request.event.set()
        if reply is None:
            self.stats[f"gave_up_{code}"] += 1
            raise BrokerUnavailable(code)
        if "pid" not in reply:                              # refused by the broker: no helper exists
            _close_all(fds)
            with self._lock:
                self._children.pop(ident, None)
            self.stats["refused_by_broker"] += 1
            raise BrokerUnavailable("timeout" if reply.get("error") == "expired" else "spawn_failed")
        names = reply.get("fds")
        expected = [n for n, s in (("stdin", stdin), ("stdout", stdout)) if s == subprocess.PIPE]
        if names != expected or len(fds) != len(names):
            _close_all(fds)
            child.kill()                                    # stays owned until its exit is reported
            raise BrokerUnavailable("protocol")
        for name, fd in zip(names, fds):                    # each descriptor now belongs to the caller's file object
            os.set_inheritable(fd, False)
            setattr(child, name, os.fdopen(fd, "wb" if name == "stdin" else "rb"))
        child.pid = reply["pid"]
        self.stats["completed"] += 1
        return child

    def subprocess_interface(self):
        """A stand-in for the ``subprocess`` module, for a caller that only uses the documented subset."""
        broker = self

        class _Interface:
            PIPE, DEVNULL, TimeoutExpired = subprocess.PIPE, subprocess.DEVNULL, subprocess.TimeoutExpired

            @staticmethod
            def Popen(args, **kwargs):                  # noqa: N802 - the subprocess API's name
                return broker.popen(args, **kwargs)
        return _Interface()

    def _read(self) -> None:
        while True:
            try:
                data, fds, flags, _address = socket.recv_fds(self._sock, _MAX_MESSAGE, _MAX_DESCRIPTORS)
            except OSError:
                break
            if not data or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
                _close_all(fds)
                break
            try:
                message = json.loads(data)
                ident = message["id"]
                if type(ident) is not int:
                    raise TypeError
            except (ValueError, TypeError, KeyError):
                _close_all(fds)
                break                                    # a malformed message: the broker is no longer trusted
            if message.get("event") == "exit":
                _close_all(fds)
                with self._lock:
                    child = self._children.pop(ident, None)
                if child is not None:
                    child._finish(message.get("returncode") if type(message.get("returncode")) is int else _LOST)
                continue
            if not self._deliver(ident, message, fds):
                break
        self._fail_closed()

    def _deliver(self, ident: int, message: dict, fds: list) -> bool:
        """Hands a reply to its waiting caller, or accounts for it if the caller has gone. False: a protocol error."""
        with self._lock:
            request = self._requests.get(ident)
            if request is None or request.state == "answered":
                late = None
            elif request.state == "pending":
                request.reply, request.fds, request.state = message, fds, "answered"
                self._held += len(fds)
                request.event.set()
                return True
            else:                                        # abandoned: the caller gave up before this reply arrived
                self._requests.pop(ident, None)
                late = request
                closing = self._closing
        if late is None:
            _close_all(fds)
            return False                                 # a reply nobody asked for, or a second one
        self.stats["late_replies"] += 1
        self.stats["late_descriptors_closed"] += _close_all(fds)
        if "pid" in message:                             # a helper exists for it: still ours, ended now
            self.stats["late_helpers_killed"] += 1
            if not closing:
                self._kill(ident)
        else:
            with self._lock:
                self._children.pop(ident, None)
        return True

    def _fail_closed(self) -> None:
        with self._lock:
            self._lost = True
            pending = [r for r in self._requests.values() if r.state != "answered"]
            for request in pending:                      # answered ones are taken by their callers
                self._requests.pop(request.ident, None)
            children, self._children = list(self._children.values()), {}
        for request in pending:
            request.event.set()
        for child in children:
            child._finish(_LOST)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)        # the broker sees the end and ends its helpers
        except OSError:
            pass
        try:
            self._process.wait(_REAP_SECONDS)            # and is reaped here
        except subprocess.TimeoutExpired:
            pass

    def close(self, timeout: float = 30.0) -> int | None:
        """End the broker: admissions stop, pending launches are cancelled, the broker kills and reaps every helper it
        owns and exits, and is reaped here. Returns its exit status. Safe to call again or concurrently."""
        with self._lock:
            first, self._closing = not self._closing, True
            if first:
                for request in self._requests.values():
                    if request.state == "pending":
                        request.event.set()              # its caller gives up with "closed"
        if not first:
            self._closed.wait(timeout)
            return self._close_status
        deadline = time.monotonic() + timeout
        status = None
        try:
            if not self._lost:
                try:
                    self._send(b'{"op": "shutdown", "id": 0}', deadline)
                except BrokerUnavailable:
                    pass
            self._reader.join(max(0.0, deadline - time.monotonic()))
            if self._reader.is_alive():                  # the broker did not finish in time: it is ended abruptly
                self.stats["broker_killed_at_close"] += 1
                self._process.kill()
                self._reader.join(_REAP_SECONDS)
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._sock.close()
            try:
                status = self._process.wait(max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._process.kill()
                status = self._process.wait()
            self._fail_closed()                          # nothing left pending: idempotent after the reader's
        finally:
            self._close_status = status
            self._closed.set()
        return status


# ---------------------------------------------------------------- the broker process

def _no_new_privileges() -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    zero = ctypes.c_ulong(0)
    libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1), zero, zero, zero)
    return libc.prctl(ctypes.c_int(_PR_GET_NO_NEW_PRIVS), zero, zero, zero, zero) == 1


def _serve(fd: int) -> None:
    sock = socket.socket(fileno=fd)
    send_lock, lock, children, reapers = threading.Lock(), threading.Lock(), {}, []
    status = 1

    def send(message, fds=()):
        data = json.dumps(message).encode("utf-8")
        with send_lock:
            if fds:
                socket.send_fds(sock, [data], list(fds))
            else:
                sock.send(data)

    def reap(ident, process):
        returncode = process.wait()
        with lock:
            children.pop(ident, None)                     # retired once its exit is known
        try:
            send({"event": "exit", "id": ident, "returncode": returncode})
        except OSError:
            pass

    try:
        privileged = not _no_new_privileges()
        send({"id": 0, "ready": not privileged, "no_new_privileges": not privileged})
        if privileged:
            return
        streams = {"pipe": subprocess.PIPE, "devnull": subprocess.DEVNULL}
        while True:
            data = sock.recv(_MAX_MESSAGE)
            if not data:
                status = 0                                # the encrypting process went away
                break
            try:
                request = json.loads(data)
                op, ident = request["op"], request["id"]
            except (ValueError, TypeError, KeyError):
                break
            if op == "shutdown":
                status = 0
                break
            if op == "kill":
                with lock:
                    process = children.get(ident)
                if process is not None and process.poll() is None:
                    try:
                        process.kill()
                    except OSError:
                        pass
                continue
            if op != "spawn":
                break
            deadline = request.get("deadline")
            if type(deadline) not in (int, float) or time.monotonic() >= deadline:
                send({"id": ident, "error": "expired"})   # its caller has given up: nothing is started
                continue
            try:
                process = subprocess.Popen(request["args"], stdin=streams[request["stdin"]],
                                           stdout=streams[request["stdout"]], stderr=subprocess.DEVNULL,
                                           env=request["env"], cwd=request["cwd"], close_fds=True)
            except (OSError, ValueError, TypeError, KeyError) as error:
                send({"id": ident, "error": "spawn_failed", "errno": getattr(error, "errno", None)})
                continue
            with lock:
                children[ident] = process                 # owned before any reply names it
            names = [name for name in ("stdin", "stdout") if getattr(process, name) is not None]
            try:
                send({"id": ident, "pid": process.pid, "fds": names}, [getattr(process, n).fileno() for n in names])
            finally:
                for name in names:
                    getattr(process, name).close()
            reaper = threading.Thread(target=reap, args=(ident, process), daemon=True)
            reaper.start()
            reapers.append(reaper)
    except OSError:
        status = 1                                        # the channel failed (a reply could not be sent)
    finally:
        with lock:
            owned = list(children.values())
        for process in owned:                             # whatever ended the service: end every helper still owned
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
        for process in owned:
            try:
                process.wait(timeout=_REAP_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        for reaper in reapers:                            # their exit reports, while the channel still works
            reaper.join(_REAP_SECONDS)
        sock.close()
    sys.exit(status)
