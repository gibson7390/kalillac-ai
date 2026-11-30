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
* When the encrypting process goes away (its socket closes), the broker kills every helper it started and exits.
* Fail closed: a broker that cannot be started (for example after activation: the kernel refuses), that does not
  confirm readiness and no-new-privileges, or that is lost, refuses every further launch with ``BrokerUnavailable``
  (an ``OSError``), and any helper whose exit status can no longer be learned reports a failure status.

``Broker.subprocess_interface()`` returns the subset of the ``subprocess`` module a caller such as the file worker
uses (``Popen`` with ``stdin``/``stdout`` = ``PIPE`` or ``DEVNULL``, ``stderr`` = ``DEVNULL``, ``env``, ``cwd``,
``close_fds=True``; the process's ``stdin``, ``stdout``, ``poll``, ``wait(timeout)``, ``kill``, ``returncode``,
``pid``; ``PIPE``, ``DEVNULL``, ``TimeoutExpired``). Anything else is refused, never approximated.

Linux only (the platform on which S3-L is enforced). Not claimed: protection against hostile code in the encrypting
process (it holds the socket and may ask for any program to be started - always a fresh image, never a continuation
of itself), or against other processes of the same user.
"""
from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

__all__ = ["BrokerUnavailable", "Broker", "BrokeredProcess", "start"]

_PACKAGE_PARENT = str(Path(__file__).resolve().parents[1])
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); import kalillac_process_broker as broker; "
         "broker._serve(int(sys.argv[2]))")
_MAX_MESSAGE = 1 << 20
_PR_SET_NO_NEW_PRIVS, _PR_GET_NO_NEW_PRIVS = 38, 39
_LOST = -255                         # the status of a helper whose real exit status can no longer be learned
_BROKER_ENVIRONMENT = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP", "HOME")


class BrokerUnavailable(OSError):
    """No helper can be started through this broker. ``code`` is a fixed, content-free identifier."""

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
            self._broker._send({"op": "kill", "id": self._ident}, quiet=True)

    def _finish(self, returncode: int) -> None:
        if self.returncode is None:
            self.returncode = returncode
        self._exited.set()


class Broker:
    """The encrypting process's side of a running broker."""

    def __init__(self, sock: socket.socket, process: subprocess.Popen) -> None:
        self._sock, self._process = sock, process
        self._send_lock, self._state_lock = threading.Lock(), threading.Lock()
        self._replies: dict = {}                       # id -> [Event, reply or None, fds]
        self._children: dict = {}                      # id -> BrokeredProcess, until it has exited
        self._next, self._lost = 0, False
        self._reader = threading.Thread(target=self._read, name="kalillac-process-broker", daemon=True)
        self._reader.start()

    @property
    def pid(self) -> int:
        return self._process.pid

    def _ready(self, timeout: float) -> None:
        box = self._expect(0)
        if not box[0].wait(timeout) or not isinstance(box[1], dict) or box[1].get("ready") is not True \
                or box[1].get("no_new_privileges") is not True:
            self.close()
            raise BrokerUnavailable("not_ready")

    def _expect(self, ident: int) -> list:
        with self._state_lock:
            box = self._replies.setdefault(ident, [threading.Event(), None, []])
            if self._lost:
                box[0].set()
            return box

    def _send(self, message: dict, *, quiet: bool = False) -> None:
        data = json.dumps(message).encode("utf-8")
        try:
            with self._send_lock:
                self._sock.send(data)
        except OSError:
            if not quiet:
                raise BrokerUnavailable("lost") from None

    def popen(self, args, *, stdin=None, stdout=None, stderr=None, env=None, cwd=None, close_fds=True,
              timeout: float = 30.0) -> BrokeredProcess:
        streams = {subprocess.PIPE: "pipe", subprocess.DEVNULL: "devnull"}
        if not (isinstance(args, (list, tuple)) and args and all(type(a) is str for a in args)) \
                or stdin not in streams or stdout not in streams or stderr != subprocess.DEVNULL \
                or close_fds is not True or not (env is None or (type(env) is dict and all(
                    type(k) is str and type(v) is str for k, v in env.items()))) \
                or not (cwd is None or type(cwd) is str):
            raise ValueError("unsupported helper request")
        with self._state_lock:
            if self._lost:
                raise BrokerUnavailable("lost")
            self._next += 1
            ident = self._next
            child = BrokeredProcess(self, ident, list(args))
            self._children[ident] = child                # registered first: its exit event may come at once
        box = self._expect(ident)
        self._send({"op": "spawn", "id": ident, "args": list(args), "env": env, "cwd": cwd,
                    "stdin": streams[stdin], "stdout": streams[stdout]})
        if not box[0].wait(timeout) or not isinstance(box[1], dict) or "pid" not in box[1]:
            for fd in box[2]:
                os.close(fd)
            with self._state_lock:
                self._children.pop(ident, None)
            raise BrokerUnavailable("spawn_failed" if isinstance(box[1], dict) else "lost")
        fds = list(box[2])
        names = box[1].get("fds", [])
        if sorted(names) != sorted(n for n, s in (("stdin", stdin), ("stdout", stdout)) if s == subprocess.PIPE) \
                or len(fds) != len(names):
            for fd in fds:
                os.close(fd)
            child.kill()
            raise BrokerUnavailable("protocol")
        for name, fd in zip(names, fds):
            os.set_inheritable(fd, False)
            setattr(child, name, os.fdopen(fd, "wb" if name == "stdin" else "rb"))
        child.pid = box[1]["pid"]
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
                data, fds, _flags, _address = socket.recv_fds(self._sock, _MAX_MESSAGE, 4)
            except OSError:
                break
            if not data:
                break
            try:
                message = json.loads(data)
                ident = message["id"] if "id" in message else 0
            except (ValueError, TypeError, KeyError):
                for fd in fds:
                    os.close(fd)
                break                                    # a malformed message: the broker is no longer trusted
            if message.get("event") == "exit":
                with self._state_lock:
                    child = self._children.pop(ident, None)
                if child is not None:
                    child._finish(message.get("returncode") if type(message.get("returncode")) is int else _LOST)
                continue
            box = self._expect(ident)
            box[1], box[2] = message, fds
            box[0].set()
        self._fail_closed()

    def _fail_closed(self) -> None:
        with self._state_lock:
            self._lost = True
            children, self._children = list(self._children.values()), {}
            boxes = list(self._replies.values())
        for child in children:
            child._finish(_LOST)
        for box in boxes:
            box[0].set()

    @property
    def lost(self) -> bool:
        return self._lost

    def close(self, timeout: float = 30.0) -> int | None:
        """End the broker: it kills every helper it started and exits. Returns its exit status."""
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()
        try:
            return self._process.wait(timeout)
        except subprocess.TimeoutExpired:
            self._process.kill()
            return self._process.wait()


# ---------------------------------------------------------------- the broker process

def _no_new_privileges() -> bool:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    zero = ctypes.c_ulong(0)
    libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1), zero, zero, zero)
    return libc.prctl(ctypes.c_int(_PR_GET_NO_NEW_PRIVS), zero, zero, zero, zero) == 1


def _serve(fd: int) -> None:
    sock = socket.socket(fileno=fd)
    send_lock, children = threading.Lock(), {}

    def send(message, fds=()):
        data = json.dumps(message).encode("utf-8")
        with send_lock:
            if fds:
                socket.send_fds(sock, [data], list(fds))
            else:
                sock.send(data)

    def reap(ident, process):
        returncode = process.wait()
        children.pop(ident, None)
        try:
            send({"event": "exit", "id": ident, "returncode": returncode})
        except OSError:
            pass

    privileged = not _no_new_privileges()
    send({"id": 0, "ready": not privileged, "no_new_privileges": not privileged})
    if privileged:
        sys.exit(1)
    streams = {"pipe": subprocess.PIPE, "devnull": subprocess.DEVNULL}
    while True:
        try:
            data = sock.recv(_MAX_MESSAGE)
        except OSError:
            break
        if not data:
            break
        try:
            request = json.loads(data)
            op, ident = request["op"], request["id"]
        except (ValueError, TypeError, KeyError):
            break
        if op == "spawn":
            try:
                process = subprocess.Popen(request["args"], stdin=streams[request["stdin"]],
                                           stdout=streams[request["stdout"]], stderr=subprocess.DEVNULL,
                                           env=request["env"], cwd=request["cwd"], close_fds=True)
            except (OSError, ValueError, TypeError, KeyError) as error:
                send({"id": ident, "error": "spawn_failed", "errno": getattr(error, "errno", None)})
                continue
            names = [name for name in ("stdin", "stdout") if getattr(process, name) is not None]
            send({"id": ident, "pid": process.pid, "fds": names}, [getattr(process, n).fileno() for n in names])
            for name in names:
                getattr(process, name).close()
            children[ident] = process
            threading.Thread(target=reap, args=(ident, process), daemon=True).start()
        elif op == "kill":
            process = children.get(ident)
            if process is not None:
                try:
                    process.kill()
                except OSError:
                    pass
    for process in list(children.values()):              # the encrypting process went away: end every helper
        try:
            process.kill()
        except OSError:
            pass
    for process in list(children.values()):
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    sys.exit(0)
