"""The process's started account-key service, for request code.

Request code never starts, activates or builds anything (lifecycle L-3). It asks for the service the launcher
installed at startup; when there is none (the feature is off, or startup has not run) it gets None from `installed()`
or a refusal from `current()`.
"""
from __future__ import annotations

import threading

from .errors import KeyStartupRefused, KeyUnavailable

_LOCK = threading.Lock()
_SERVICE = None


def install(service) -> None:
    """Once per process, by the launcher or an encrypting tool, after every startup check passed."""
    global _SERVICE
    with _LOCK:
        if _SERVICE is not None:
            raise KeyStartupRefused("already_installed")
        _SERVICE = service


def installed():
    """The service, or None. Never creates one."""
    return _SERVICE


def current():
    """The service, or KeyUnavailable("not_started"). Never creates one."""
    service = _SERVICE
    if service is None:
        raise KeyUnavailable("not_started")
    return service
