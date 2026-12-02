"""The process's started account-key service, for request code, and the enabled-mode readiness rule.

Request code never starts, activates or builds anything (lifecycle L-3). It asks for the service the launcher
installed at startup; when there is none it gets None from `installed()` or a refusal from `current()`.

**Readiness (F4).** With KALILLAC_ACCOUNT_KEYS on, the application may serve only in a process the controlled launcher
prepared: the service installed by the launcher's single pre-serving sequence, in this very process (not a fork), with
its authority's kernel boundary established and the launcher's topology attestation (one worker, no reload, the
singleton held). `ready()` answers that; `require_ready()` refuses the ASGI startup without it; `ReadinessGuard`
answers every HTTP or WebSocket request with 503 without it, so an entry point that skips the lifespan (a direct
`uvicorn app_fastapi_candidate:api --lifespan off`, a test client, another ASGI server) cannot serve either. With
the feature off none of this is installed and nothing changes.
"""
from __future__ import annotations

import os
import threading

from .errors import KeyStartupRefused, KeyUnavailable

_LOCK = threading.Lock()
_SERVICE = None
_STARTED = None                 # (process id, the launcher's topology attestation, the encrypting process)
LAUNCHER_TOPOLOGY = "kalillac-controlled-launcher:workers=1:reload=false:singleton"


def install(service, *, process=None, topology: str | None = None) -> None:
    """Once per process, by the launcher (with its topology attestation) or an encrypting tool (without one: a tool
    never serves), after every startup check passed."""
    global _SERVICE, _STARTED
    with _LOCK:
        if _SERVICE is not None:
            raise KeyStartupRefused("already_installed")
        _SERVICE = service
        _STARTED = (os.getpid(), topology, process)


def installed():
    """The service, or None. Never creates one."""
    return _SERVICE


def current():
    """The service, or KeyUnavailable("not_started"). Never creates one."""
    service = _SERVICE
    if service is None:
        raise KeyUnavailable("not_started")
    return service


def ready() -> bool:
    """True only in the process the controlled launcher prepared, with its boundary established."""
    started = _STARTED
    if _SERVICE is None or started is None:
        return False
    pid, topology, process = started
    if pid != os.getpid() or topology != LAUNCHER_TOPOLOGY or process is None:
        return False
    from .process import lifecycle_established
    return bool(lifecycle_established())


def enabled() -> bool:
    from . import account_keys_enabled
    return account_keys_enabled(os.environ)


async def require_ready() -> None:
    """The application's startup event in enabled mode: refuses readiness (the server does not start) unless ready."""
    if not ready():
        print("ACCOUNT_KEYS_NOT_READY code=not_started_by_launcher", flush=True)
        raise RuntimeError("KALILLAC_ACCOUNT_KEYS requires the controlled launcher (kalillac_server.py)")


class ReadinessGuard:
    """Pure ASGI middleware, installed only in enabled mode: every HTTP or WebSocket request is answered 503 (a
    WebSocket is closed) until the process is ready. Lifespan messages pass through: require_ready refuses there."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket") and not ready():
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
                return
            body = b'{"error":"service_unavailable"}'
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
