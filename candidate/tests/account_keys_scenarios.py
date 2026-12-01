"""Stage S4 scenarios, each run in its own fresh interpreter (never inside pytest's process).

A scenario activates the real cryptographic authority (an activated process can never create a process again, which
a test runner must still be able to do), builds the real account-key service against the disposable database as the
runtime login, and prints exactly one JSON line. Usage: python -I -B account_keys_scenarios.py <scenario> '<json>'

The environment carries: S4_RUNTIME_URL (the runtime login), S4_ADMIN_URL (the disposable superuser, only for the
steps that stand in for an operator), the keyring settings and the role settings. Everything is synthetic. Keys never
leave this process: where two processes must show they hold the same key, each prints a truncated keyed tag of a
fixed public label (the way a key check value identifies a key), never material.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from kalillac_keys import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable  # noqa: E402
from kalillac_keys.keyring import load_keyring  # noqa: E402
from kalillac_keys.service import AccountKeys  # noqa: E402


def tag(material: bytes) -> str:
    return hmac.new(material, b"kalillac s4 test probe", hashlib.sha256).hexdigest()[:16]


class Recording:
    """The real process authority, recording each ticket's public sequence number and epoch as it is issued."""

    def __init__(self, process) -> None:
        self._process, self.tickets, self._lock = process, [], threading.Lock()

    def wrap_ticket(self, kek, deployment_id, kek_version):
        ticket = self._process.wrap_ticket(kek, deployment_id, kek_version)
        with self._lock:
            self.tickets.append((ticket.sequence, ticket.epoch.hex()))
        return ticket


def build(*, activate=True, helpers=False, pool=8):
    keyring, _synthetic = load_keyring(os.environ)
    process = recording = None
    if activate:
        from kalillac_keys.process import start_encrypting_process
        process = start_encrypting_process(helpers=helpers)
        recording = Recording(process)
    engine = create_engine(os.environ["S4_RUNTIME_URL"], hide_parameters=True, pool_size=pool, max_overflow=0)
    service = AccountKeys(keyring, recording, sessionmaker(bind=engine, expire_on_commit=False))
    return service, recording, process, keyring


def code(call):
    try:
        return {"ok": call()}
    except (KeyUnavailable, KeyStartupRefused, KeyOutcomeUnknown) as refused:
        return {"refused": type(refused).__name__ + ":" + str(refused.code)}


def state(value):
    return None if value is None else [value.write_dek_version, value.key_state_generation]


def as_maintenance(statement, **parameters):
    """One statement as the key-maintenance role, the way an operator tool reaches it."""
    engine = create_engine(os.environ["S4_ADMIN_URL"], hide_parameters=True)
    try:
        with engine.begin() as c:
            c.exec_driver_sql("SET LOCAL ROLE " + os.environ["KALILLAC_MIGRATION_OWNER_ROLE"])
            c.exec_driver_sql("SET LOCAL ROLE " + os.environ["KALILLAC_KEY_MAINTENANCE_ROLE"])
            return [tuple(row) for row in c.execute(text(statement), parameters).all()]
    finally:
        engine.dispose()


def as_superuser(*statements, **parameters):
    """Each statement in its own transaction (a deferred trigger's pending events end with it)."""
    engine = create_engine(os.environ["S4_ADMIN_URL"], hide_parameters=True)
    try:
        for statement in statements:
            with engine.begin() as c:
                c.execute(text(statement), parameters if ":u" in statement else {})
    finally:
        engine.dispose()


# --- scenarios ----------------------------------------------------------------------------------------------------------

def startup(arguments):
    service, recording, process, _keyring = build()
    if arguments.get("break_known_answer"):
        # Stands in for an image whose primitives do not reproduce the accepted vectors.
        import kalillac_keys.service as module

        class Broken:
            def __getattr__(self, name):
                if name == "self_test":
                    def fail():
                        raise RuntimeError("synthetic known-answer mismatch")
                    return fail
                return getattr(module_foundation, name)
        module_foundation, module._foundation = module._foundation, Broken()
    result = code(lambda: service.startup_checks() or "passed")
    result["established"] = __import__("kalillac_keys.process", fromlist=["x"]).lifecycle_established()
    return result


def ensure(arguments):
    """The first key for each account, in order; then each again (idempotent); with tickets and keyed tags."""
    service, recording, process, _keyring = build()
    out = {"first": [], "again": [], "tags": {}}
    for account in arguments["accounts"]:
        out["first"].append(code(lambda: state(service.ensure(uuid.UUID(account)))))
    issued_after_first = len(recording.tickets)
    for account in arguments["accounts"]:
        out["again"].append(code(lambda: state(service.ensure(uuid.UUID(account)))))
    for account in arguments["accounts"]:
        found = code(lambda: tag(service.write_key(uuid.UUID(account))[1]))
        out["tags"][account] = found.get("ok", found.get("refused"))
    out.update(tickets=recording.tickets, issued_after_first=issued_after_first, epoch=process.current_epoch().hex(),
               cached=service.cached())
    return out


def ensure_threads(arguments):
    """Many threads of one process ask for the same account's first key at once."""
    service, recording, process, _keyring = build(pool=arguments["threads"])
    account = uuid.UUID(arguments["account"])
    barrier, results = threading.Barrier(arguments["threads"]), [None] * arguments["threads"]

    def call(i):
        barrier.wait()
        results[i] = code(lambda: state(service.ensure(account)))
    threads = [threading.Thread(target=call, args=(i,)) for i in range(arguments["threads"])]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    return {"results": results, "tickets": len(recording.tickets),
            "distinct_sequences": len({sequence for sequence, _epoch in recording.tickets}),
            "tag": tag(service.write_key(account)[1])}


def read(arguments):
    """Historical reads: no ticket, in an activated or a dormant process."""
    service, recording, process, _keyring = build(activate=arguments.get("activate", True))
    account = uuid.UUID(arguments["account"])
    out = {"state": code(lambda: state(service.state(account))), "versions": {}}
    for version in arguments["versions"]:
        found = code(lambda: tag(service.read_key(account, version)))
        out["versions"][str(version)] = found.get("ok", found.get("refused"))
    write = code(lambda: tag(service.write_key(account, expected_generation=arguments.get("generation"))[1]))
    out["write"] = write.get("ok", write.get("refused"))
    out["tickets"] = 0 if recording is None else len(recording.tickets)
    out["epoch"] = None if process is None else process.current_epoch().hex()
    out["ensure_without_authority"] = None if process is not None else code(
        lambda: state(service.ensure(uuid.UUID(arguments["unkeyed"]))))["refused"]
    return out


def authority(arguments):
    """The database decides on every use, with or without a cache hit: a rewrap, a tampered wrap, a switch, a stale
    generation and a retirement are each seen at once by a process that holds the old material in its cache."""
    service, recording, process, keyring = build()
    account = uuid.UUID(arguments["account"])
    out = {"ensure": state(service.ensure(account))}
    first = service.read_key(account, 1)
    out["cached_after_first_read"] = service.cached()
    # 1. An authentic rewrap of the same key under the same KEK: new nonce, new epoch binding.
    wrapped = service.wrap(account, 1, first)
    out["rewrap"] = as_maintenance("SELECT * FROM kalillac.rewrap_account_key(:u, 1, :x, :k, :e, :n, :w)", u=account,
                                   x=keyring.active_kek, k=keyring.active_kek, e=wrapped.wrap_epoch,
                                   n=wrapped.wrap_nonce, w=wrapped.wrapped_dek)[0][0]
    out["same_key_after_rewrap"] = hmac.compare_digest(service.read_key(account, 1), first)
    # 2. The stored wrap is altered behind the service's back: the cached material is not served for it.
    as_superuser("ALTER TABLE kalillac.account_data_keys DISABLE TRIGGER trg_account_data_keys_guard",
                 "UPDATE kalillac.account_data_keys SET wrapped_dek = set_byte(wrapped_dek, 5, get_byte(wrapped_dek, 5) # 1)"
                 " WHERE user_id = :u AND dek_version = 1",
                 "ALTER TABLE kalillac.account_data_keys ENABLE TRIGGER trg_account_data_keys_guard", u=account)
    out["tampered_read"] = code(lambda: tag(service.read_key(account, 1))).get("refused")
    out["tampered_write"] = code(lambda: tag(service.write_key(account)[1])).get("refused")
    out["tampered_ensure"] = code(lambda: state(service.ensure(account))).get("refused")
    as_superuser("ALTER TABLE kalillac.account_data_keys DISABLE TRIGGER trg_account_data_keys_guard",
                 "UPDATE kalillac.account_data_keys SET wrapped_dek = set_byte(wrapped_dek, 5, get_byte(wrapped_dek, 5) # 1)"
                 " WHERE user_id = :u AND dek_version = 1",
                 "ALTER TABLE kalillac.account_data_keys ENABLE TRIGGER trg_account_data_keys_guard", u=account)
    out["restored_read"] = hmac.compare_digest(service.read_key(account, 1), first)
    # 3. A second version, the switch, and the old generation presented afterwards.
    second = os.urandom(32)
    wrapped = service.wrap(account, 2, second)
    out["create"] = as_maintenance("SELECT * FROM kalillac.create_account_key(:u, 2, :k, :e, :n, :w)", u=account,
                                   k=keyring.active_kek, e=wrapped.wrap_epoch, n=wrapped.wrap_nonce,
                                   w=wrapped.wrapped_dek)[0][0]
    out["switch"] = list(as_maintenance("SELECT * FROM kalillac.switch_write_version(:u, 1, 1, 2)", u=account)[0])
    current, material = service.write_key(account)
    out["write_after_switch"] = [state(current), hmac.compare_digest(material, second)]
    out["stale_generation"] = code(lambda: tag(service.write_key(account, expected_generation=1)[1])).get("refused")
    out["old_version_still_readable"] = hmac.compare_digest(service.read_key(account, 1), first)
    # 4. Retirement: the old version's material is in the cache, and is not served.
    out["retire"] = as_maintenance("SELECT * FROM kalillac.retire_account_key(:u, 1)", u=account)[0][0]
    out["retired_read"] = code(lambda: tag(service.read_key(account, 1))).get("refused")
    out["tickets"] = len(recording.tickets)
    return out


class _LostCommit:
    """A session factory whose sessions fail at COMMIT: before it is sent, or after the server applied it."""

    def __init__(self, factory, mode) -> None:
        self._factory, self._mode, self.armed = factory, mode, False

    def __call__(self):
        session = self._factory()
        if self.armed:
            real, mode = session.commit, self._mode

            def commit():
                if mode == "after":
                    real()
                raise ConnectionError("synthetic: the acknowledgement of COMMIT was lost")
            session.commit = commit
        return session


def unknown_commit(arguments):
    """A failure at the COMMIT of the first key: reported as unknown, never as done or refused; a repeat resolves it."""
    service, recording, process, keyring = build()
    account = uuid.UUID(arguments["account"])
    failing = _LostCommit(service._factory, arguments["mode"])
    service._factory = failing
    failing.armed = True
    first = code(lambda: state(service.ensure(account)))
    failing.armed = False
    durable = state(service.state(account))
    again = code(lambda: state(service.ensure(account)))
    return {"first": first.get("refused"), "durable_after_unknown": durable, "again": again.get("ok"),
            "tickets": len(recording.tickets), "tag": tag(service.write_key(account)[1])}


def hold_open(arguments):
    """Start a first key and stop before COMMIT, so the parent can kill this process mid-transaction."""
    service, recording, process, keyring = build()
    account = uuid.UUID(arguments["account"])
    wrapped = service.wrap(account, 1, os.urandom(32))
    session = service._factory()
    session.begin()
    found = session.execute(text("SELECT outcome FROM kalillac.ensure_account_key(:u, :k, :e, :n, :w)"),
                            {"u": account, "k": wrapped.kek_version, "e": wrapped.wrap_epoch, "n": wrapped.wrap_nonce,
                             "w": wrapped.wrapped_dek}).scalar_one()
    print(json.dumps({"holding": found}), flush=True)
    threading.Event().wait(120)
    return {"unreachable": True}


SCENARIOS = {name: function for name, function in list(globals().items())
             if callable(function) and name in ("startup", "ensure", "ensure_threads", "read", "authority",
                                                "unknown_commit", "hold_open")}

if __name__ == "__main__":
    print(json.dumps(SCENARIOS[sys.argv[1]](json.loads(sys.argv[2]))), flush=True)
