"""The encrypting process's lifecycle, in the accepted order (lifecycle contract L-2 to L-6).

    1. the process finishes every process creation it needs itself (the caller's part);
    2. start_encrypting_process() starts the helper broker, a fresh interpreter, BEFORE activation;
    3. it activates the process's cryptographic authority and verifies the kernel boundary is established.

Any failure raises KeyStartupRefused, which the launcher treats as fatal: the process exits non-zero and never serves
with encryption deferred or without its broker. After step 3 this process can create threads but no process of any
kind; every helper is created by the broker. Nothing here is called from a request (L-3).

A process that encrypts but starts no helper (the existing-account provisioning tool) passes helpers=False: it
activates exactly the same way and starts no broker.
"""
from __future__ import annotations

import sys
import threading

import kalillac_epoch_authority as _authority
import kalillac_process_broker as _broker

from .errors import KeyStartupRefused

_LOCK = threading.Lock()
_STARTED = None


class EncryptingProcess:
    """This process's authority and, when it uses helpers, its broker. One per process."""

    def __init__(self, authority, broker) -> None:
        self.authority = authority
        self.broker = broker

    def __repr__(self) -> str:
        return "EncryptingProcess()"

    def wrap_ticket(self, kek: bytes, deployment_id, kek_version: str):
        """One wrap ticket: counted now, before any seal, and never refunded."""
        return self.authority.wrap_ticket(kek, deployment_id, kek_version)

    def current_epoch(self):
        return self.authority.current_epoch()

    def bind_document_worker(self) -> None:
        """L-4: from here on the document worker creates its child only through the broker."""
        if self.broker is None:
            raise KeyStartupRefused("broker_unavailable")
        from kalillac_files import worker
        worker.bind_process_launcher(self.broker.subprocess_interface())

    def close(self, timeout: float = 30.0):
        """Shut the broker down (it kills and reaps every helper it still owns). The authority needs no teardown:
        nothing is stored, and the next process draws its own epoch."""
        broker, self.broker = self.broker, None
        if broker is None:
            return None
        try:
            return broker.close(timeout)
        except Exception:
            return None


def lifecycle_established() -> bool:
    return _authority.lifecycle_established()


def start_encrypting_process(*, helpers: bool) -> EncryptingProcess:
    """Steps 2 and 3. Called once, at startup, by the launcher or an encrypting tool."""
    global _STARTED
    with _LOCK:
        if _STARTED is not None:
            raise KeyStartupRefused("already_started")
        if sys.platform != "linux":
            # L-6: the boundary exists on Linux only. Elsewhere activation would establish nothing.
            raise KeyStartupRefused("unsupported_platform")
        if _authority.lifecycle_established():
            # Activated by something else, earlier: the order cannot be shown, and a broker can no longer start.
            raise KeyStartupRefused("activated_out_of_order")
        broker = None
        if helpers:
            try:
                broker = _broker.start()
            except _broker.BrokerUnavailable as refused:
                raise KeyStartupRefused("broker_" + str(refused.code)) from None
            except Exception:
                raise KeyStartupRefused("broker_unavailable") from None
        try:
            authority = _authority.process_authority()
            if not _authority.lifecycle_established():
                raise KeyStartupRefused("lifecycle_unenforced")
        except _authority.BudgetUnavailable as refused:
            _dispose(broker)
            raise KeyStartupRefused(str(refused.code)) from None
        except BaseException:
            _dispose(broker)
            raise
        _STARTED = EncryptingProcess(authority, broker)
        return _STARTED


def _dispose(broker) -> None:
    if broker is not None:
        try:
            broker.close(10.0)
        except Exception:
            pass
