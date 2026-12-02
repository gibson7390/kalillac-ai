"""Stage S4 scenarios, each run in its own fresh interpreter (never inside pytest's process).

A scenario activates the real cryptographic authority (an activated process can never create a process again, which a
test runner must still be able to do), builds the real account-key service on the governed engine against the
disposable database as the runtime login, and prints exactly one JSON line. Usage:
python -I -B account_keys_scenarios.py <scenario> '<json>'

The environment carries: S4_RUNTIME_URL (the runtime login), S4_ADMIN_URL (the disposable superuser, only for the
steps that stand in for an operator or a closure), the keyring settings and the role settings. Faults are real
protocol faults: the engine can be routed through the accepted wire-protocol proxy (tests/governed_pg_support.Proxy),
which drops a message and closes, forwards it and swallows the reply, or delays the reply. Everything is synthetic.
Keys never leave this process: where two processes must show they hold the same key, each prints a truncated keyed tag
of a fixed public label (the way a key check value identifies a key), never material.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import create_engine, make_url, text  # noqa: E402

from kalillac_keys import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable  # noqa: E402
from kalillac_keys.keyring import load_keyring  # noqa: E402
from kalillac_keys.owned import deadline_after  # noqa: E402
from kalillac_keys.service import AccountKeys  # noqa: E402

APP = "kalillac-s4-scenario"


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


def engine_params(port=None):
    from account_keys_support import owned_params
    url = make_url(os.environ["S4_RUNTIME_URL"])
    return owned_params(url, APP, **({} if port is None else {"port": str(port)}))


def build(*, activate=True, helpers=False, pool=8, proxy=False):
    """The real service; with proxy=True its engine talks to the database through the wire-protocol proxy."""
    from kalillac_db.governed import create_owned_engine
    keyring, _synthetic = load_keyring(os.environ)
    process = recording = None
    if activate:
        from kalillac_keys.process import start_encrypting_process
        process = start_encrypting_process(helpers=helpers)
        recording = Recording(process)
    relay = None
    if proxy:
        from governed_pg_support import Proxy
        relay = Proxy(make_url(os.environ["S4_RUNTIME_URL"]).port)
    engine = create_owned_engine(engine_params(None if relay is None else relay.port), pool_size=min(pool, 8))
    service = AccountKeys(keyring, recording, engine, login=make_url(os.environ["S4_RUNTIME_URL"]).username)
    service.relay = relay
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


def set_user(account, assignment):
    """An operator-level change of the account's lifecycle (the 0011 identity guard paused for it alone)."""
    as_superuser("ALTER TABLE kalillac.users DISABLE TRIGGER trg_users_registration_identity",
                 f"UPDATE kalillac.users SET {assignment} WHERE id = :u",
                 "ALTER TABLE kalillac.users ENABLE ALWAYS TRIGGER trg_users_registration_identity", u=account)


def nth_statement_then(fragment, n, action, on_commit=False):
    """A proxy rule. on_commit=False: `action` on the n-th frontend message whose SQL contains `fragment`.
    on_commit=True: `action` on the COMMIT that follows the n-th such statement on its connection."""
    seen = {"count": 0, "armed": {}}

    def rule(st, mtype, payload):
        data = payload.decode(errors="replace")
        if mtype in ("P", "Q") and fragment in data:
            seen["count"] += 1
            if seen["count"] == n:
                if not on_commit:
                    rule.fired = True
                    return action
                seen["armed"][st["id"]] = True
            return None
        if on_commit and mtype == "Q" and data.rstrip("\0").strip().upper() == "COMMIT" and seen["armed"].pop(st["id"], 0):
            rule.fired = True
            return action
        return None
    rule.fired = False
    return rule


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
    flip = ("UPDATE kalillac.account_data_keys SET wrapped_dek = set_byte(wrapped_dek, 5, get_byte(wrapped_dek, 5) # 1)"
            " WHERE user_id = :u AND dek_version = 1")
    as_superuser("ALTER TABLE kalillac.account_data_keys DISABLE TRIGGER trg_account_data_keys_guard", flip,
                 "ALTER TABLE kalillac.account_data_keys ENABLE TRIGGER trg_account_data_keys_guard", u=account)
    out["tampered_read"] = code(lambda: tag(service.read_key(account, 1))).get("refused")
    out["tampered_write"] = code(lambda: tag(service.write_key(account)[1])).get("refused")
    out["tampered_ensure"] = code(lambda: state(service.ensure(account))).get("refused")
    as_superuser("ALTER TABLE kalillac.account_data_keys DISABLE TRIGGER trg_account_data_keys_guard", flip,
                 "ALTER TABLE kalillac.account_data_keys ENABLE TRIGGER trg_account_data_keys_guard", u=account)
    out["restored_read"] = hmac.compare_digest(service.read_key(account, 1), first)
    # 3. A second version, the switch with its audit, and the old generation presented afterwards.
    second = os.urandom(32)
    wrapped = service.wrap(account, 2, second)
    rotation = uuid.uuid4()
    out["create"] = as_maintenance("SELECT * FROM kalillac.create_account_key(:r, :u, 2, 'policy', :k, :e, :n, :w)",
                                   r=rotation, u=account, k=keyring.active_kek, e=wrapped.wrap_epoch,
                                   n=wrapped.wrap_nonce, w=wrapped.wrapped_dek)[0][0]
    out["switch"] = list(as_maintenance("SELECT * FROM kalillac.switch_write_version(:r, :u, 1, 1, 2)", r=rotation,
                                        u=account)[0])
    current, material = service.write_key(account)
    out["write_after_switch"] = [state(current), hmac.compare_digest(material, second)]
    out["stale_generation"] = code(lambda: tag(service.write_key(account, expected_generation=1)[1])).get("refused")
    out["old_version_still_readable"] = hmac.compare_digest(service.read_key(account, 1), first)
    # 4. Retirement: the old version's material is in the cache, and is not served.
    out["retire"] = as_maintenance("SELECT * FROM kalillac.retire_account_key(:u, 1)", u=account)[0][0]
    out["retired_read"] = code(lambda: tag(service.read_key(account, 1))).get("refused")
    out["tickets"] = len(recording.tickets)
    return out


def lifecycle(arguments):
    """F3: every path to an existing key decides the account's lifecycle again; a refusal evicts the cache; no ticket is
    ever taken to use an existing key."""
    service, recording, process, _keyring = build()
    account = uuid.UUID(arguments["account"])
    out = {"ensure": state(service.ensure(account))}
    service.read_key(account, 1)
    out["cached"] = service.cached()
    set_user(account, "quarantined_at = clock_timestamp()")
    out["suspended"] = {name: code(call).get("refused") for name, call in (
        ("ensure", lambda: state(service.ensure(account))), ("read", lambda: tag(service.read_key(account, 1))),
        ("write", lambda: tag(service.write_key(account)[1])), ("state", lambda: state(service.state(account))))}
    out["cached_after_refusal"] = service.cached()
    set_user(account, "quarantined_at = NULL")
    out["reinstated"] = code(lambda: state(service.ensure(account))).get("ok")
    set_user(account, "is_active = false")
    out["inactive"] = code(lambda: tag(service.read_key(account, 1))).get("refused")
    set_user(account, "is_active = true")
    engine = create_engine(os.environ["S4_ADMIN_URL"], hide_parameters=True)
    try:
        with engine.begin() as c:                              # the operator's deletion request, as P
            c.exec_driver_sql("SET LOCAL ROLE " + os.environ["KALILLAC_V1_SECURITY_OPERATOR_ROLE"])
            c.execute(text("SELECT * FROM kalillac.v1_request_deletion(gen_random_uuid(), :u)"), {"u": account})
    finally:
        engine.dispose()
    out["pending"] = {name: code(call).get("refused") for name, call in (
        ("ensure", lambda: state(service.ensure(account))), ("read", lambda: tag(service.read_key(account, 1))))}
    out["tickets"] = len(recording.tickets)
    service.evict()
    return out


def unknown_commit(arguments):
    """A lost acknowledgement of the first key's COMMIT (a real protocol fault): reported unknown, never as done or
    refused; a repeat resolves it from the database."""
    service, recording, process, keyring = build(proxy=True)
    account = uuid.UUID(arguments["account"])
    # The provisioning transaction is the second ensure_account_key statement (the first is the check).
    rule = nth_statement_then("ensure_account_key", 2, "drop_close" if arguments["mode"] == "before"
                              else "forward_swallow", on_commit=True)
    service.relay.rules.append(rule)
    first = code(lambda: state(service.ensure(account)))
    service.relay.rules.remove(rule)
    time.sleep(0.2)
    durable = code(lambda: state(service.state(account)))
    again = code(lambda: state(service.ensure(account)))
    return {"fired": rule.fired, "first": first.get("refused"), "durable_after_unknown": durable.get("ok"),
            "again": again.get("ok"), "tickets": len(recording.tickets), "tag": tag(service.write_key(account)[1])}


def deadline(arguments):
    """F2 through the service: one absolute deadline before acquisition and the caller's cancellation, enforced at the
    cold acquisition, a statement and the root COMMIT (real protocol: the proxy delays a reply)."""
    service, recording, process, keyring = build(proxy=True)
    account = uuid.UUID(arguments["account"])
    out = {}
    # Cold acquisition: the deadline has passed before anything is sent. The engine never connects.
    out["cold"] = code(lambda: state(service.ensure(account, deadline=time.monotonic() - 0.001))).get("refused")
    out["cold_connections"] = service.relay.accepts
    # A statement's reply arrives after the deadline: COMMIT is never sent, the attempt ends by ROLLBACK.
    rule = nth_statement_then("ensure_account_key", 2, ("delay_reply", 1.2))
    service.relay.rules.append(rule)
    started = time.monotonic()
    out["late_reply"] = code(lambda: state(service.ensure(account, deadline=deadline_after(0.8)))).get("refused")
    out["late_reply_seconds"] = round(time.monotonic() - started, 2)
    service.relay.rules.remove(rule)
    out["after_late_reply"] = code(lambda: state(service.state(account))).get("ok")
    # Cancellation while a reply is outstanding: nothing more is admitted, COMMIT included.
    cancel = threading.Event()
    rule = nth_statement_then("ensure_account_key", 2, ("delay_reply", 1.0))
    service.relay.rules.append(rule)
    threading.Timer(0.4, cancel.set).start()
    out["cancelled"] = code(lambda: state(service.ensure(account, deadline=deadline_after(10.0),
                                                         cancelled=cancel.is_set))).get("refused")
    service.relay.rules.remove(rule)
    out["after_cancel"] = code(lambda: state(service.state(account))).get("ok")
    # A lock wait bounded by the remaining time: the gate is held exclusively; the deadline ends the wait.
    holder = create_engine(os.environ["S4_ADMIN_URL"], hide_parameters=True)
    try:
        with holder.connect() as c:
            c.execute(text("BEGIN"))
            c.execute(text("SELECT 1 FROM kalillac.service_gate WHERE id = 1 FOR UPDATE"))
            started = time.monotonic()
            out["gate_held"] = code(lambda: state(service.ensure(account, deadline=deadline_after(1.0)))).get("refused")
            out["gate_held_seconds"] = round(time.monotonic() - started, 2)
            c.execute(text("ROLLBACK"))
    finally:
        holder.dispose()
    # Afterwards, with time: provisioned once.
    out["finally"] = code(lambda: state(service.ensure(account))).get("ok")
    out["tickets"] = len(recording.tickets)
    return out


def backfill(arguments):
    """The existing-account provisioning tool's provision(), in an encrypting process, with an optional fault."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import provision_account_keys as tool
    service, recording, process, keyring = build(proxy=True)
    fault = arguments.get("fault")
    rule = None
    if fault == "temporary":
        # The n-th ensure statement never reaches the server: the connection is lost before COMMIT was admitted.
        rule = nth_statement_then("ensure_account_key", arguments["at"], "drop_close")
    elif fault == "unknown":
        rule = nth_statement_then("ensure_account_key", arguments["at"], "forward_swallow", on_commit=True)
    if rule is not None:
        service.relay.rules.append(rule)
    target = tool.target_of(keyring) if not arguments.get("other_target") else {**tool.target_of(keyring),
                                                                                "deployment_id": str(uuid.uuid4())}
    checkpoint = Path(arguments["checkpoint"])
    try:
        counts = tool.provision(service, service._engine, target=target, checkpoint=checkpoint,
                                batch=arguments.get("batch", 100))
        result = {"done": counts}
    except tool.Stopped as stopped:
        result = {"stopped": [stopped.kind, stopped.code], "counts": stopped.counts}
    except tool.Refused as refused:
        result = {"refused": str(refused)}
    result["fired"] = None if rule is None else rule.fired
    result["tickets"] = len(recording.tickets)
    result["checkpoint"] = json.loads(checkpoint.read_text()) if checkpoint.exists() else None
    return result


def hold_open(arguments):
    """Start a first key and stop before COMMIT, so the parent can kill this process mid-transaction."""
    service, recording, process, keyring = build()
    account = uuid.UUID(arguments["account"])
    wrapped = service.wrap(account, 1, os.urandom(32))
    engine = create_engine(os.environ["S4_RUNTIME_URL"], hide_parameters=True)
    connection = engine.connect()
    connection.execute(text("BEGIN"))
    found = connection.execute(text("SELECT outcome FROM kalillac.ensure_account_key(:u, :k, :e, :n, :w)"),
                               {"u": account, "k": wrapped.kek_version, "e": wrapped.wrap_epoch,
                                "n": wrapped.wrap_nonce, "w": wrapped.wrapped_dek}).scalar_one()
    print(json.dumps({"holding": found}), flush=True)
    threading.Event().wait(120)
    return {"unreachable": True}


SCENARIOS = {name: function for name, function in list(globals().items())
             if callable(function) and name in ("startup", "ensure", "ensure_threads", "read", "authority", "lifecycle",
                                                "unknown_commit", "deadline", "backfill", "hold_open")}

if __name__ == "__main__":
    print(json.dumps(SCENARIOS[sys.argv[1]](json.loads(sys.argv[2]))), flush=True)
