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

State transitions and ownership (the model is STATE_TRANSITION_INVARIANTS in the S3 evidence). Every transition of a
request happens under ``Broker._lock``:

* ``pending`` (admitted, only while open; its helper record exists from here) becomes ``answered`` only when the
  reader observes the reply **at or before the request's absolute deadline** while the broker is open; a reply
  observed later is *late*. The caller whose wait ends without an accepted reply moves it to ``given_up(timeout)``;
  ``close()`` moves it to ``given_up(closed)``; a request never sent is retired at once (nothing can exist for it).
* ``answered`` becomes ``taken`` by its caller, or is retired by ``close()`` or a channel failure, which then close
  its descriptors themselves. A handoff either completes - every descriptor becomes the caller's file object - or
  releases every descriptor and stream it holds and kills the still-owned helper.
* A late reply is accounted for: its descriptors are closed at once and a helper it reports, still owned, is killed;
  every record is retired exactly once, each received descriptor closed exactly once.
* Admission: the timeout must be a finite int or float in (0, 3600] seconds (likewise for ``start`` and ``close``);
  anything else is refused with ValueError before any record exists. An unexpected failure while submitting retires
  the request and its helper record; an interruption while waiting gives the request up (pending) or retires it,
  closing its descriptors and killing its helper (accepted).
* In the broker (``_Service``), a helper is registered before any reply names it. It then goes running -> reaped ->
  reported -> retired: its record and its reaper stay until its exit report has been sent (or the channel has
  failed), so steady state holds only live and unreported helpers, and teardown - whatever ends the service - kills
  and reaps every helper it still owns and waits, within one bound, for every report still in flight before it
  closes the channel.
* ``close()``: the first call stops admissions, cancels pending and untaken requests, shuts the broker down
  cooperatively and reaps it within its timeout (killing it if needed: see the limitation below), and always ends
  with an integer status; every caller that observes completion gets that same status, and a caller whose own wait
  ends first gets ``TimeoutError``.
* A channel failure retires every request (``lost``), finishes every helper record with -255 and reaps the broker.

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
import io
import json
import math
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
_MAX_TIMEOUT = 3600.0                # a launch timeout must be finite and in (0, _MAX_TIMEOUT] seconds
_PENDING, _ANSWERED, _TAKEN, _GIVEN_UP, _RETIRED = "pending", "answered", "taken", "given_up", "retired"


class BrokerUnavailable(OSError):
    """No helper can be started through this broker. ``code`` is a fixed, content-free identifier: not_started,
    not_ready, unsupported_platform, closed, lost, timeout, spawn_failed, protocol or handoff_failed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _timeout_ok(timeout) -> bool:
    """A finite int or float in (0, _MAX_TIMEOUT] seconds. An int is range-checked as an int (never converted), so
    an oversized integer is simply out of range."""
    if type(timeout) is int:
        return 0 < timeout <= _MAX_TIMEOUT
    return type(timeout) is float and math.isfinite(timeout) and 0 < timeout <= _MAX_TIMEOUT


def _usable_timeout(timeout) -> None:
    if not _timeout_ok(timeout):
        raise ValueError("unusable timeout")                       # refused before anything is done


def _dispose(sock: socket.socket, process: subprocess.Popen) -> None:
    """Releases what a failed start acquired: the channel is closed (the broker sees its end and exits), then the
    broker process is reaped - killed if it has not exited within the bound."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
    try:
        process.wait(_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def start(*, python: str | None = None, timeout: float = 30.0) -> "Broker":
    """Start the broker. Must happen before the calling process activates its cryptographic authority (afterwards
    the kernel refuses to create it, and this raises BrokerUnavailable("not_started")).

    Startup is one acquisition: until readiness is confirmed it owns the channel and the broker process. If any step
    fails - the process, the reader thread, the readiness wait - everything acquired is released (channel closed,
    process reaped) and the failure is reported: BrokerUnavailable("not_started" | "not_ready"), with the original
    cause attached; an interruption (BaseException) is re-raised after the same cleanup."""
    _usable_timeout(timeout)
    if not sys.platform.startswith("linux"):
        raise BrokerUnavailable("unsupported_platform")
    try:
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    except OSError as error:                                       # nothing acquired yet
        raise BrokerUnavailable("not_started") from error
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
    try:
        broker = Broker(ours, process)                             # starts the reader thread
    except BaseException as error:
        _dispose(ours, process)
        if isinstance(error, Exception):
            raise BrokerUnavailable("not_started") from error
        raise
    try:
        broker._ready(timeout)                                     # closes the broker itself when not ready
    except BrokerUnavailable:
        raise
    except BaseException:
        broker.close(timeout=5.0)
        raise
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
    """One admitted request and its state (see the module docstring). ``deadline`` is absolute (monotonic); ``code``
    is the outcome given to a caller that did not take a reply."""
    __slots__ = ("ident", "deadline", "state", "code", "event", "reply", "fds")

    def __init__(self, ident: int, deadline: float = float("inf")) -> None:
        self.ident, self.deadline, self.state, self.code = ident, deadline, _PENDING, None
        self.event, self.reply, self.fds = threading.Event(), None, []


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

    def _retire(self, request: _Request, code: str) -> list:
        """Lock held: the request's terminal transition. Returns its received descriptors, for the caller to close
        outside the lock (exactly once)."""
        self._requests.pop(request.ident, None)
        fds, request.fds = request.fds, []
        self._held -= len(fds)
        request.state, request.code = _RETIRED, code
        request.event.set()
        return fds

    def _ready(self, timeout: float) -> None:
        request = self._readiness
        request.event.wait(timeout)
        with self._lock:
            reply = request.reply if request.state == _ANSWERED else None
            stray = self._retire(request, "not_ready") if request.state != _RETIRED else []
        _close_all(stray)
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
                or not (cwd is None or type(cwd) is str) or not _timeout_ok(timeout):
            raise ValueError("unsupported helper request")         # refused before anything is registered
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
            request, child = _Request(ident, deadline), BrokeredProcess(self, ident, list(args))
            self._requests[ident] = request                 # recorded from admission ...
            self._children[ident] = child                   # ... and so is the helper it may create
            self.stats["admitted"] += 1
        try:
            sent = self._send(data, deadline)
        except BrokerUnavailable:
            sent = None
        except BaseException:                               # an unexpected failure while submitting: not sent
            self._unsent(request, ident, "interrupted")
            raise
        if not sent:                                        # never reached the broker: nothing can exist for it
            code = self._unsent(request, ident, "lost" if sent is None else "timeout")
            self.stats["not_sent"] += 1
            raise BrokerUnavailable(code)
        expected = [n for n, s in (("stdin", stdin), ("stdout", stdout)) if s == subprocess.PIPE]
        try:
            reply, fds, code = self._decide(request, deadline)
        except BaseException:                               # interrupted while waiting: the request is given up
            self._interrupted(request, ident)
            raise
        if reply is None:
            self.stats[f"gave_up_{code}"] += 1
            raise BrokerUnavailable(code)
        if "pid" not in reply:                              # refused by the broker: no helper exists
            _close_all(fds)
            with self._lock:
                self._children.pop(ident, None)
            self.stats["refused_by_broker"] += 1
            raise BrokerUnavailable("timeout" if reply.get("error") == "expired" else "spawn_failed")
        return self._hand_off(child, reply, fds, expected)

    def _unsent(self, request: _Request, ident: int, code: str) -> str:
        """A request that never reached the broker: retired with its helper record (nothing can exist for it)."""
        with self._lock:
            if request.state == _RETIRED:
                code = request.code
            else:
                code = request.code if request.state == _GIVEN_UP else code
                self._retire(request, code)
            self._children.pop(ident, None)
        return code

    def _decide(self, request: _Request, deadline: float):
        """Waits for the request's decision until its deadline: (reply, descriptors, None) if a reply was accepted -
        it is taken here - else (None, [], outcome code)."""
        while True:
            request.event.wait(max(0.0, deadline - time.monotonic()))
            with self._lock:
                if request.state == _PENDING and time.monotonic() < deadline:
                    continue                                # not yet decided: wait out the rest of the deadline
                if request.state == _ANSWERED:              # accepted by the reader within the deadline: take it
                    self._requests.pop(request.ident, None)
                    reply, fds = request.reply, request.fds
                    request.state, request.fds = _TAKEN, []
                    self._held -= len(fds)
                    return reply, fds, None
                if request.state == _PENDING:               # no accepted reply by the deadline: a late one is cleaned
                    request.state, request.code = _GIVEN_UP, "timeout"
                return None, [], request.code

    def _interrupted(self, request: _Request, ident: int) -> None:
        """The caller was interrupted after sending: a pending request is given up (its late reply is cleaned up); an
        accepted, untaken one is retired, its descriptors closed and its still-owned helper killed."""
        with self._lock:
            kill, released = False, []
            if request.state == _PENDING:
                request.state, request.code = _GIVEN_UP, "interrupted"
            elif request.state == _ANSWERED:
                kill = "pid" in request.reply
                released = self._retire(request, "interrupted")
                if not kill:
                    self._children.pop(ident, None)
        _close_all(released)
        if kill:
            self._kill(ident)

    def _hand_off(self, child: BrokeredProcess, reply: dict, fds: list, expected: list) -> BrokeredProcess:
        """Turns every received descriptor into the caller's file object - all or nothing, with explicit ownership at
        every step: a descriptor belongs to this method until io.FileIO accepts it (a failed FileIO never closes a
        descriptor it was given), then to that raw file until the buffered stream wraps it. On any failure everything
        still held - streams, the raw file, unwrapped descriptors - is released exactly once and the helper, still
        owned, is killed; its record is retired by its exit report."""
        names = reply.get("fds")
        if names != expected or len(fds) != len(names):
            _close_all(fds)
            child.kill()
            raise BrokerUnavailable("protocol")
        remaining, opened, raw = list(zip(names, fds)), [], None
        try:
            while remaining:
                name, fd = remaining[0]
                os.set_inheritable(fd, False)
                raw = io.FileIO(fd, "w" if name == "stdin" else "r", closefd=True)
                remaining.pop(0)                            # the descriptor now belongs to `raw` ...
                stream = (io.BufferedWriter if name == "stdin" else io.BufferedReader)(raw)
                raw = None                                  # ... and `raw` to its stream
                opened.append((name, stream))
        except BaseException as error:
            if raw is not None:
                try:
                    raw.close()                             # closes its descriptor, once
                except OSError:
                    pass
            for _name, stream in opened:
                try:
                    stream.close()
                except OSError:
                    pass
            _close_all([fd for _name, fd in remaining])
            child.kill()
            self.stats["handoff_failed"] += 1
            if isinstance(error, (OSError, ValueError)):
                raise BrokerUnavailable("handoff_failed") from None
            raise
        for name, stream in opened:
            setattr(child, name, stream)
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
        """The reader's decision on a reply, under the lock: accepted (observed within its deadline while open) or
        late (accounted for at once). False: a reply nobody is waiting for - a protocol error."""
        with self._lock:
            request = self._requests.get(ident)
            if request is None or request.state not in (_PENDING, _GIVEN_UP):
                late = None
            elif request.state == _PENDING and time.monotonic() <= request.deadline and not self._closing:
                request.reply, request.fds, request.state = message, fds, _ANSWERED
                self._held += len(fds)
                request.event.set()
                return True
            else:                                        # given up, or observed after its deadline: late
                late = request
                self._retire(request, request.code or ("closed" if self._closing else "timeout"))
                closing = self._closing
                if "pid" not in message:
                    self._children.pop(ident, None)      # refused by the broker: no helper exists
        if late is None:
            _close_all(fds)
            return False
        self.stats["late_replies"] += 1
        self.stats["late_descriptors_closed"] += _close_all(fds)
        if "pid" in message:                             # a helper exists for it: still ours, ended now
            self.stats["late_helpers_killed"] += 1
            if not closing:
                self._kill(ident)
        return True

    def _fail_closed(self) -> None:
        with self._lock:
            self._lost = True
            released = []
            for request in list(self._requests.values()):
                released += self._retire(request, request.code if request.state == _GIVEN_UP else "lost")
            children, self._children = list(self._children.values()), {}
        _close_all(released)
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

    def close(self, timeout: float = 30.0) -> int:
        """End the broker: admissions stop, pending and untaken launches are cancelled, the broker kills and reaps
        every helper it owns and exits, and is reaped here. Returns its exit status - the same for every caller that
        observes completion; a concurrent caller whose wait ends first gets TimeoutError."""
        _usable_timeout(timeout)
        with self._lock:
            first, self._closing = not self._closing, True
            released = []
            if first:
                for request in list(self._requests.values()):
                    if request.state == _PENDING:
                        request.state, request.code = _GIVEN_UP, "closed"   # its late reply is cleaned up
                        request.event.set()
                    elif request.state == _ANSWERED:
                        released += self._retire(request, "closed")         # its helper ends at the shutdown
        _close_all(released)
        if not first:
            if not self._closed.wait(timeout):
                raise TimeoutError("the broker is still closing")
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
            if status is None:                           # interrupted: the broker is still ended and reaped
                try:
                    self._process.kill()
                except OSError:
                    pass
                status = self._process.wait()
            self._close_status = status
            self._closed.set()
        return status


# ---------------------------------------------------------------- the broker process

_SERVICE = None                       # the running service, in the broker process (diagnostics for in-place tests)


def _no_new_privileges() -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    zero = ctypes.c_ulong(0)
    libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1), zero, zero, zero)
    return libc.prctl(ctypes.c_int(_PR_GET_NO_NEW_PRIVS), zero, zero, zero, zero) == 1


class _Service:
    """The broker's side. ``children``: helpers registered before any reply names them, until reaped; ``reapers``:
    one per running helper, retired with it. Both hold only live helpers during service."""

    def __init__(self, fd: int) -> None:
        self.sock = socket.socket(fileno=fd)
        self.send_lock, self.lock = threading.Lock(), threading.Lock()
        self.children: dict = {}
        self.reapers: dict = {}
        self.status = 1

    def send(self, message, fds=()):
        data = json.dumps(message).encode("utf-8")
        with self.send_lock:
            if fds:
                socket.send_fds(self.sock, [data], list(fds))
            else:
                self.sock.send(data)

    def _start_reaper(self, ident, process):
        reaper = threading.Thread(target=self._reap, args=(ident, process), daemon=True)
        with self.lock:
            self.reapers[ident] = reaper                   # registered before it can retire itself
        reaper.start()

    def _reap(self, ident, process):
        """running -> reaped (exit status known) -> reported (exit sent, or the channel failed) -> retired. The helper
        and this reaper stay registered until the report is resolved, so teardown waits for it."""
        returncode = process.wait()
        try:
            self.send({"event": "exit", "id": ident, "returncode": returncode})
        except OSError:
            pass                                           # the channel failed: nobody can receive the report
        finally:
            with self.lock:
                self.children.pop(ident, None)             # retired once its report is resolved ...
                self.reapers.pop(ident, None)              # ... and so is this reaper

    def run(self) -> None:
        try:
            privileged = not _no_new_privileges()
            self.send({"id": 0, "ready": not privileged, "no_new_privileges": not privileged})
            if privileged:
                return
            streams = {"pipe": subprocess.PIPE, "devnull": subprocess.DEVNULL}
            while True:
                data = self.sock.recv(_MAX_MESSAGE)
                if not data:
                    self.status = 0                        # the encrypting process went away
                    break
                try:
                    request = json.loads(data)
                    op, ident = request["op"], request["id"]
                except (ValueError, TypeError, KeyError):
                    break
                if op == "shutdown":
                    self.status = 0
                    break
                if op == "kill":
                    with self.lock:
                        process = self.children.get(ident)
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
                    self.send({"id": ident, "error": "expired"})   # its caller has given up: nothing is started
                    continue
                try:
                    process = subprocess.Popen(request["args"], stdin=streams[request["stdin"]],
                                               stdout=streams[request["stdout"]], stderr=subprocess.DEVNULL,
                                               env=request["env"], cwd=request["cwd"], close_fds=True)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    self.send({"id": ident, "error": "spawn_failed", "errno": getattr(error, "errno", None)})
                    continue
                with self.lock:
                    self.children[ident] = process         # owned before any reply names it
                names = [name for name in ("stdin", "stdout") if getattr(process, name) is not None]
                try:
                    self.send({"id": ident, "pid": process.pid, "fds": names},
                              [getattr(process, n).fileno() for n in names])
                finally:
                    for name in names:
                        getattr(process, name).close()
                self._start_reaper(ident, process)
                del process                                # nothing here outlives the helper's own records
        except OSError:
            self.status = 1                                # the channel failed (a reply could not be sent)
        finally:
            self._teardown()

    def _teardown(self) -> None:
        with self.lock:
            owned = list(self.children.values())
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
        reports_due = time.monotonic() + _REAP_SECONDS     # one bound for every report still in flight
        with self.lock:
            reapers = list(self.reapers.values())
        for reaper in reapers:                            # their exit reports, while the channel still works
            reaper.join(max(0.0, reports_due - time.monotonic()))
        self.sock.close()


def _serve(fd: int) -> None:
    global _SERVICE
    _SERVICE = service = _Service(fd)
    service.run()
    sys.exit(service.status)
