"""The V1 account-security operator transition (V1-02E, E2), and its rollback. Operator command only.

Usage (from candidate/, with the application's settings, during a maintenance window):
    python tools/v1_security_transition.py check
    python tools/v1_security_transition.py activate --release-sha <40 hex> [--apply]
    python tools/v1_security_transition.py rollback [--apply]
    python tools/v1_security_transition.py rebind --release-sha <40 hex> --expect-target <identity> [--apply]
        (a restored database only)
    python tools/v1_security_transition.py refence --expect-target <identity> [--apply]
        (a rebind of THIS deployment, fenced again)

rebind and refence act only on the restore target restorecheck.py qualified: --expect-target is its identity
('<cluster system identifier>:<database oid>', the restore handoff's qualified binding). The administrative
connection's own target is read first; another cluster or database (a substituted URL) is refused before anything
is recorded or changed.

The S and P credential files are read ONCE per run, each through one protected file handle
(registration_files.read_protected), and every later use takes those captured bytes: the credentials installed, the
fingerprint recorded with a rebind intent and the one compared with an earlier intent are always the same
contents, so replacing a file during the run changes nothing.

activate, in ONE transaction on the operator's administrative connection:
  1. the database is at this release's head and the classifier accepts it as `prepared` (exact catalog,
     legacy runtime grants); no application login (R, A, S, P) has an open session (ingress closed);
  2. E1a: the runtime login's final account grants (kalillac_accounts.v1_final_grants);
  3. S and P get LOGIN with the passwords in their own protected credential files, sent to the server
     only as SCRAM-SHA-256 verifiers (no password ever appears in SQL or a server log), and CONNECT on
     this database if they do not already have it;
  4. the latch moves to `active`, bound to this database instance, KALILLAC_DEPLOYMENT_ID, the release
     and the authority version;
  5. inside the same transaction the classifier must now accept the catalog as `active` and the
     binding must be exactly the one written; otherwise everything rolls back.
  Without --apply the transaction is always rolled back at the end: a dry run executes and verifies
  every step and changes nothing. With --apply it commits, then logs in as S through the real
  application path; if that fails, the rollback runs automatically.

rollback is the exact inverse (legacy grants, S and P NOLOGIN without passwords, CONNECT grants removed,
latch back to `prepared`), verified the same way.

rebind is only for a RESTORED database whose latch was active (deploy/release/restorecheck.py qualified it under
the fence, S and P NOLOGIN): S and P get new logins from the recovery deployment's own credential files, never
the restored ones, and the latch is bound to that deployment and release, verified the same way (see rebind()).
If S then cannot log in through the application path, S and P are NOLOGIN again and nothing V1 can start. A V1-off or older binary refuses to start against an
active latch, so redeploying an older application is never a rollback: this command is.

refence puts S and P back to NOLOGIN without passwords, only when the latch is bound to THIS deployment (a rebind of
it committed): a halted restore handoff (deploy/release/restore-handoff.sh) leaves nothing V1 able to log in, and
the next run redoes the rebind with the same deployment's credential files. It refuses on any other latch, so the
verifiers restored with S and P (which rebind compares the new passwords against) are never erased.

Settings: KALILLAC_V1_TRANSITION_ADMIN_URL_FILE (a protected file holding the operator's administrative
database URL: superuser, or CREATEROLE with ADMIN OPTION on S and P and SET on the owner role),
KALILLAC_V1_SERVICE_CREDENTIALS_FILE, KALILLAC_V1_OPERATOR_CREDENTIALS_FILE, KALILLAC_DEPLOYMENT_ID,
the role settings, KALILLAC_V1_OPERATOR_RECORD_FILE (append-only record; required for --apply).

Writing or testing this tool is not authorization to run it against production. Exit codes: 0 done or
dry run passed; 1 failed and rolled back; 2 refused before any change.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

HEAD = "0039_billing_closure_guard"
ADMIN_URL_FILE_ENV = "KALILLAC_V1_TRANSITION_ADMIN_URL_FILE"
SERVICE_FILE_ENV = "KALILLAC_V1_SERVICE_CREDENTIALS_FILE"
OPERATOR_FILE_ENV = "KALILLAC_V1_OPERATOR_CREDENTIALS_FILE"
RECORD_FILE_ENV = "KALILLAC_V1_OPERATOR_RECORD_FILE"
_SHA = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


class Failed(Exception):
    pass


class Unfenced(Failed):
    """refence committed NOLOGIN, but S and P were not shown fenced within the bound (a login or a session left)."""


def scram_verifier(password, iterations=4096, salt=None):
    """PostgreSQL's SCRAM-SHA-256 verifier for password (RFC 5802/7677): the server stores only this."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda raw: base64.b64encode(raw).decode("ascii")  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def _roles():
    from kalillac_db.migration_roles import (migration_app_role, migration_owner_role, v1_security_executor_role,
                                             v1_security_operator_role, v1_security_service_role)
    return {"runtime": migration_app_role(), "owner": migration_owner_role(),
            "service": v1_security_service_role(), "executor": v1_security_executor_role(),
            "operator": v1_security_operator_role()}


def _append(path, entry):
    line = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _state(session, roles):
    """(alembic version, classifier state, registration role, database instance)."""
    from sqlalchemy import text
    from kalillac_accounts.v1_schema import classify
    version = session.execute(text("SELECT version_num FROM kalillac.alembic_version")).scalar_one()
    state = classify(session)
    receipt = json.loads(session.execute(text(
        "SELECT obj_description('kalillac.account_registration_activation'::regclass, 'pg_class')")).scalar_one())
    instance = session.execute(text("SELECT database_instance_id FROM kalillac.account_registration_activation"
                                    " WHERE singleton_id = 1")).scalar_one()
    return version, state, receipt["registration_role"], instance


def _named(refused):
    """The unmet requirements a classifier refusal names (fixed identifiers only), for the refusal's message."""
    from kalillac_accounts.v1_schema import mismatches
    return " mismatches=" + mismatches(refused) if getattr(refused, "details", ()) else ""


REBIND_SAVEPOINT = "kalillac_v1_rebind"


def _restored(connection, session, roles):
    """What the classifier finds in the restored state a refused rebind started from: the rebind's own changes undone
    (rolled back to the savepoint taken before them; the whole transaction is rolled back afterwards), classified as
    the owner. `accepted`, or the refusal and its unmet requirements: those also named for the rebound state were
    already in the restored database, any other was introduced by the rebind. Reads only."""
    from kalillac_accounts.v1_schema import V1SchemaRefused, classify, mismatches
    try:
        connection.exec_driver_sql("ROLLBACK TO SAVEPOINT " + REBIND_SAVEPOINT)
        connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
        classify(session)
        return "accepted"
    except V1SchemaRefused as refused:
        return refused.reason + ":" + mismatches(refused)
    except Exception:
        return "unreadable"


def _ingress_closed(session, logins):
    from sqlalchemy import text
    return session.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                " AND usename = ANY(:l) AND pid <> pg_backend_pid()"), {"l": logins}).scalar_one() == 0


def _binding(session):
    from sqlalchemy import text
    return tuple(session.execute(text("SELECT state, authority_version, deployment_id, release_sha"
                                      " FROM kalillac.account_security_activation WHERE singleton_id = 1")).one())


def _passwords(environ, read_file, roles, instance, deployment):
    from kalillac_accounts.v1_authority import V1AuthorityUnavailable, parse_service_credential
    try:
        service = parse_service_credential(read_file(environ.get(SERVICE_FILE_ENV, ""), 8192), role=roles["service"],
                                           database_instance_id=instance, deployment_id=deployment)
        operator = parse_service_credential(read_file(environ.get(OPERATOR_FILE_ENV, ""), 8192),
                                            role=roles["operator"], database_instance_id=instance,
                                            deployment_id=deployment, forbidden_passwords=(service,))
    except (V1AuthorityUnavailable, OSError, ValueError):
        raise Refused("the S or P credential file is missing, not protected, or not bound to this database and"
                      " deployment, or both hold the same password") from None
    return service, operator


def _verifier_accepts(password, verifier, role):
    """Whether the password the server stores as verifier (rolpassword) would log in: SCRAM-SHA-256
    recomputed with the stored salt and iteration count, or md5(password + role). NULL accepts nothing."""
    if not verifier:
        return False
    if verifier.startswith("md5"):
        return hmac.compare_digest(verifier, "md5" + hashlib.md5((password + role).encode("utf-8")).hexdigest())
    match = re.fullmatch(r"SCRAM-SHA-256\$([0-9]+):([A-Za-z0-9+/=]+)\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+", verifier)
    if not match:
        return True              # an unknown form: never assumed harmless
    try:
        salt = base64.b64decode(match.group(2), validate=True)
    except ValueError:
        return True
    return hmac.compare_digest(scram_verifier(password, int(match.group(1)), salt), verifier)


_FENCED_SESSIONS = ("FROM pg_catalog.pg_stat_activity WHERE usename = ANY(:r)"
                    " AND pid <> pg_catalog.pg_backend_pid()")
_FENCED_LOGINS = "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolcanlogin AND rolname = ANY(:r)"
REFENCE_SETTLE_SECONDS = 15.0
REFENCE_POLL_SECONDS = 0.25


def refence(connection, *, deployment=None, apply=True):
    """S and P back to NOLOGIN without passwords (a failed rebind's fail-closed state: the classifier then refuses
    the active latch again, so nothing that needs V1 can start). With deployment (the refence command): only if
    the latch is active and bound to that deployment, else Refused with nothing changed.

    Without apply nothing live is touched: the statements run in a transaction that is rolled back, and no session
    is ended (ending a backend cannot be rolled back); the sessions that apply would end are only counted. With
    apply, the NOLOGIN is committed first and only then is every remaining session of S and P ended, so no login
    can begin between the two. Ending a backend only signals it: S and P count as fenced only once neither can log
    in and no session of either is left anywhere in the cluster, each read in a new transaction (a fresh activity
    snapshot) within REFENCE_SETTLE_SECONDS; otherwise Unfenced, with the counts."""
    from sqlalchemy import text
    roles = _roles()
    fenced = [roles["service"], roles["operator"]]
    transaction = connection.begin()
    try:
        if deployment is not None:
            bound = connection.execute(text("SELECT state, deployment_id FROM kalillac.account_security_activation"
                                            " WHERE singleton_id = 1 FOR UPDATE")).one_or_none()
            if not deployment or bound is None or tuple(bound) != ("active", deployment):
                raise Refused("refence fences only a rebind of this deployment (the latch is not bound to it)")
        for role in fenced:
            connection.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN PASSWORD NULL")
        if not apply:
            open_sessions = connection.execute(text("SELECT count(*) " + _FENCED_SESSIONS), {"r": fenced}).scalar_one()
            transaction.rollback()
            return {"command": "refence", "to": "fenced", "applied": False, "sessions_to_end": open_sessions}
        transaction.commit()
    except BaseException:
        if transaction.is_active:
            transaction.rollback()
        raise
    with connection.begin():
        ended = connection.execute(text("SELECT count(*) FILTER (WHERE pg_catalog.pg_terminate_backend(pid)) "
                                        + _FENCED_SESSIONS), {"r": fenced}).scalar_one()
    deadline = time.monotonic() + REFENCE_SETTLE_SECONDS
    while True:
        with connection.begin():
            logins = connection.execute(text(_FENCED_LOGINS), {"r": fenced}).scalar_one()
            remaining = connection.execute(text("SELECT count(*) " + _FENCED_SESSIONS), {"r": fenced}).scalar_one()
        if logins == 0 and remaining == 0:
            return {"command": "refence", "to": "fenced", "applied": True, "sessions_ended": ended,
                    "logins": 0, "sessions_remaining": 0}
        if time.monotonic() >= deadline:
            raise Unfenced(f"S and P are not shown fenced: {int(logins)} can log in and {int(remaining)} session(s)"
                           f" remain after {REFENCE_SETTLE_SECONDS:g}s")
        time.sleep(REFENCE_POLL_SECONDS)


def rebind(connection, *, environ, read_file, release_sha=None, apply=False, resumable=False, begun=False):
    """A RESTORED, fenced database whose latch was active (deploy/release/restorecheck.py qualified it): bind it to
    this recovery deployment and release in one transaction, on the operator's administrative login (superuser:
    it reads the restored verifiers).

    The restore fence leaves S and P NOLOGIN while the latch says `active`, and the classifier accepts an active
    latch only with S and P logins, so no V1 binary and no other transition command accepts the restored catalog.
    That stays so: nothing here relaxes the classifier. Refused before any change unless the database is at this
    release's head; the latch is `active`; KALILLAC_DEPLOYMENT_ID is set and differs from the restored binding (a
    recovery is a new deployment, with credential files of its own); S and P exist and are NOLOGIN (the restore
    fence) and R, A, S and P have no open session; the S and P files are bound to this database instance and this
    deployment; and neither password is accepted by the verifier restored with S or P (a restored or reused
    credential never logs in again). R and A are the release window's: it rotates their passwords and gives them
    LOGIN behind the traffic fence with the service stopped (deploy/release/window.sh), and the classifier needs
    the registration login A to be a login role, so rebind runs after that and before the service starts. Then: S and P get LOGIN
    with only the SCRAM verifiers of their new passwords (and CONNECT); the latch keeps `active` and its authority
    version and gets a new activation id, this deployment, this release and the time. Inside the same transaction
    the classifier must accept the catalog as `active` with exactly that binding; otherwise everything rolls back.
    Without apply it always rolls back.

    Interruption (resumable: the operator record holds an earlier rebind intent of THIS deployment for the same
    release, the same restore target and the same S and P credential files, whose outcome may have committed,
    _rebind_authorized; a refused or rolled-back intent, another release, target or credential files never
    authorize, so neither a restored nor a substituted credential is accepted after S and P were fenced again).
    A rebind that committed and was then interrupted before its service login was verified leaves the latch bound
    to this deployment and release with S and P LOGIN; one whose verification failed was fenced again (S and P
    NOLOGIN, no password). Rerun with the same deployment, either is resumed instead of refused: the first only if
    the latch is exactly this deployment's binding and S's and P's stored verifiers accept exactly this
    deployment's credential files (nothing is changed; the caller then verifies the service login, and fences
    again on failure); the second only if S and P carry no password at all (no restored credential can remain),
    and it is rebound as above with new verifiers. Any other state with this deployment is refused."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from kalillac_accounts.v1_schema import ACTIVE, AUTHORITY_VERSION, V1SchemaRefused, classify
    if not release_sha or not _SHA.fullmatch(release_sha):
        raise Refused("--release-sha must be the release's full 40-character commit")
    roles = _roles()
    deployment = environ.get("KALILLAC_DEPLOYMENT_ID", "")
    transaction = connection.begin()
    try:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
        connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
        session = Session(bind=connection)
        version = session.execute(text("SELECT version_num FROM kalillac.alembic_version")).scalar_one()
        if version != HEAD:
            raise Refused(f"the database is at {version}, not this release's head {HEAD}")
        restored = session.execute(text("SELECT state, deployment_id FROM kalillac.account_security_activation"
                                        " WHERE singleton_id = 1 FOR UPDATE")).one_or_none()
        if restored is None or restored[0] != ACTIVE:
            raise Refused(f"the latch is {restored[0] if restored else 'absent'}; rebind needs a restored active latch")
        resuming = bool(deployment) and restored[1] == deployment
        if resuming and not resumable and begun:
            raise Refused("S and P are not as this deployment's interrupted rebind left them: it is resumed only for"
                          " the same release, restore target and credential files, never after a refused rebind")
        if not deployment or (resuming and not resumable):
            raise Refused("KALILLAC_DEPLOYMENT_ID must name the recovery deployment, not the restored binding's"
                          " (a rebind of this deployment is resumed only with its own operator record)")
        binding = _binding(session)
        receipt = json.loads(session.execute(text(
            "SELECT obj_description('kalillac.account_registration_activation'::regclass, 'pg_class')")).scalar_one())
        instance = session.execute(text("SELECT database_instance_id FROM kalillac.account_registration_activation"
                                        " WHERE singleton_id = 1")).scalar_one()
        connection.exec_driver_sql("RESET ROLE")
        logins = [roles["runtime"], receipt["registration_role"], roles["service"], roles["operator"]]
        fenced = [roles["service"], roles["operator"]]
        can_login = dict(session.execute(text("SELECT rolname, rolcanlogin FROM pg_catalog.pg_roles"
                                              " WHERE rolname = ANY(:r)"), {"r": fenced}).all())
        if set(can_login) != set(fenced):
            raise Refused("rebind runs under the restore fence: S and P must exist and be NOLOGIN")
        if not session.execute(text("SELECT has_table_privilege('pg_catalog.pg_authid', 'SELECT')")).scalar_one():
            raise Refused("the administrative login cannot read the restored verifiers (pg_authid): use a superuser")
        stored = dict(session.execute(text("SELECT rolname, rolpassword FROM pg_catalog.pg_authid"
                                           " WHERE rolname = ANY(:r)"), {"r": [roles["service"], roles["operator"]]}).all())
        if resuming and all(can_login.values()):
            # Committed, then interrupted before the service login was verified: resumed only if it is exactly
            # this deployment's binding and credentials. Nothing changes; the caller verifies the service login.
            service, operator = _passwords(environ, read_file, roles, instance, deployment)
            if (binding != (ACTIVE, AUTHORITY_VERSION, deployment, release_sha)
                    or not _verifier_accepts(service, stored.get(roles["service"]), roles["service"])
                    or not _verifier_accepts(operator, stored.get(roles["operator"]), roles["operator"])):
                raise Refused("S and P can log in, but not as this deployment's interrupted rebind left them")
            connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
            try:
                after = classify(session)
            except V1SchemaRefused as refused:
                raise Failed(f"the classifier refused the interrupted rebind ({refused.reason})"
                             + _named(refused)) from None
            if after != ACTIVE:
                raise Failed("the interrupted rebind did not verify")
            transaction.rollback()
            return {"command": "rebind", "from": "active_rebound_unverified", "to": after, "applied": bool(apply),
                    "resumed": True}
        if any(can_login.values()):
            raise Refused("rebind runs under the restore fence: S and P must exist and be NOLOGIN")
        if resuming and any(stored.get(role) for role in fenced):
            # A fenced-again rebind leaves no password at all; anything else under this deployment is not ours.
            raise Refused("S and P are fenced but still carry a password: not a rebind of this deployment fenced again")
        if not _ingress_closed(session, logins):
            raise Refused("an application login still has an open session: close ingress first")
        service, operator = _passwords(environ, read_file, roles, instance, deployment)
        for password in (service, operator):
            for other in (roles["service"], roles["operator"]):
                if _verifier_accepts(password, stored.get(other), other):
                    raise Refused("an S or P credential is the one restored with the database: issue new ones")
        # Every change below is undone on any failure; on a refusal, rolling back to here first shows what the
        # classifier finds in the restored state itself (_restored), to tell it from what the rebind introduced.
        connection.exec_driver_sql("SAVEPOINT " + REBIND_SAVEPOINT)
        for role, password in ((roles["service"], service), (roles["operator"], operator)):
            # The verifier is base64 and '$'/':' only: it cannot end the literal.
            connection.exec_driver_sql(f"ALTER ROLE {role} LOGIN PASSWORD '{scram_verifier(password)}'")
            if not connection.execute(text("SELECT has_database_privilege(:r, current_database(), 'CONNECT')"),
                                      {"r": role}).scalar_one():
                connection.exec_driver_sql(f'GRANT CONNECT ON DATABASE "{connection.engine.url.database}" TO {role}')
        connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
        connection.execute(text(
            "UPDATE kalillac.account_security_activation SET authority_version = :v, activation_id = :a,"
            " deployment_id = :d, release_sha = :r, activated_at = clock_timestamp()"
            " WHERE singleton_id = 1 AND state = 'active'"),
            {"v": AUTHORITY_VERSION, "a": uuid.uuid4(), "d": deployment, "r": release_sha})
        try:
            after = classify(session)
        except V1SchemaRefused as refused:
            from kalillac_accounts.v1_schema import mismatches
            raise Failed(f"the classifier refused the result ({refused.reason}) rebound={mismatches(refused)}"
                         f" restored={_restored(connection, session, roles)}") from None
        if after != ACTIVE or _binding(session) != (ACTIVE, AUTHORITY_VERSION, deployment, release_sha):
            raise Failed("the result did not verify")
        summary = {"command": "rebind", "from": "active_rebound_fenced" if resuming else "active_restored_fenced",
                   "to": after, "applied": bool(apply)}
        if apply:
            transaction.commit()
        else:
            transaction.rollback()
        return summary
    except BaseException:
        if transaction.is_active:
            transaction.rollback()
        raise


def transition(connection, command, *, environ, read_file, release_sha=None, apply=False, resumable=False,
               begun=False):
    """One transaction on connection (the operator's administrative login). Returns a summary; raises
    Refused (nothing changed) or Failed (rolled back)."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from kalillac_accounts.v1_final_grants import e1a_statements, rollback_statements, user_columns
    from kalillac_accounts.v1_schema import ACTIVE, AUTHORITY_VERSION, PREPARED, V1SchemaRefused
    if command == "rebind":
        return rebind(connection, environ=environ, read_file=read_file, release_sha=release_sha, apply=apply,
                      resumable=resumable, begun=begun)
    if command == "refence":
        return refence(connection, deployment=environ.get("KALILLAC_DEPLOYMENT_ID", ""), apply=apply)
    roles = _roles()
    deployment = environ.get("KALILLAC_DEPLOYMENT_ID", "")
    if command == "activate" and (not release_sha or not _SHA.fullmatch(release_sha)):
        raise Refused("--release-sha must be the release's full 40-character commit")
    transaction = connection.begin()
    try:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
        connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
        session = Session(bind=connection)
        try:
            version, state, registration, instance = _state(session, roles)
        except V1SchemaRefused as refused:
            raise Refused(f"the classifier refuses the catalog ({refused.reason})" + _named(refused)) from None
        connection.execute(text("SELECT 1 FROM kalillac.account_security_activation WHERE singleton_id = 1"
                                " FOR UPDATE"))
        if version != HEAD:
            raise Refused(f"the database is at {version}, not this release's head {HEAD}")
        if command == "check":
            return {"version": version, "state": state}
        expected = PREPARED if command == "activate" else ACTIVE
        if state != expected:
            raise Refused(f"the latch is {state}; {command} needs {expected}")
        if not _ingress_closed(session, [roles["runtime"], registration, roles["service"], roles["operator"]]):
            raise Refused("an application login still has an open session: close ingress first")
        columns = user_columns(session)
        if command == "activate":
            service, operator = _passwords(environ, read_file, roles, instance, deployment)
            for statement in e1a_statements(roles["runtime"], columns):
                connection.exec_driver_sql(statement)
            connection.execute(text(
                "UPDATE kalillac.account_security_activation SET state = 'active', authority_version = :v,"
                " activation_id = :a, deployment_id = :d, release_sha = :r, activated_at = clock_timestamp()"
                " WHERE singleton_id = 1"), {"v": AUTHORITY_VERSION, "a": uuid.uuid4(), "d": deployment,
                                             "r": release_sha})
            connection.exec_driver_sql("RESET ROLE")
            for role, password in ((roles["service"], service), (roles["operator"], operator)):
                # The verifier is base64 and '$'/':' only: it cannot end the literal.
                connection.exec_driver_sql(f"ALTER ROLE {role} LOGIN PASSWORD '{scram_verifier(password)}'")
                if not connection.execute(text("SELECT has_database_privilege(:r, current_database(), 'CONNECT')"),
                                          {"r": role}).scalar_one():
                    connection.exec_driver_sql(f'GRANT CONNECT ON DATABASE "{connection.engine.url.database}" TO {role}')
        else:
            for statement in rollback_statements(roles["runtime"], columns):
                connection.exec_driver_sql(statement)
            connection.execute(text(
                "UPDATE kalillac.account_security_activation SET state = 'prepared', authority_version = NULL,"
                " activation_id = NULL, deployment_id = NULL, release_sha = NULL, activated_at = NULL"
                " WHERE singleton_id = 1"))
            connection.exec_driver_sql("RESET ROLE")
            for role in (roles["service"], roles["operator"]):
                connection.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN PASSWORD NULL")
                connection.exec_driver_sql(f'REVOKE CONNECT ON DATABASE "{connection.engine.url.database}" FROM {role}')
        # Verify inside the same transaction, as the owner, exactly as startup will.
        connection.exec_driver_sql("SET LOCAL ROLE " + roles["owner"])
        try:
            after = _state(session, roles)[1]
        except V1SchemaRefused as refused:
            raise Failed(f"the classifier refused the result ({refused.reason})" + _named(refused)) from None
        binding = _binding(session)
        wanted = (ACTIVE, AUTHORITY_VERSION, deployment, release_sha) if command == "activate" else (
            PREPARED, None, None, None)
        if after != wanted[0] or binding != wanted:
            raise Failed("the result did not verify")
        summary = {"command": command, "from": state, "to": after, "applied": bool(apply)}
        if apply:
            transaction.commit()
        else:
            transaction.rollback()
        return summary
    except BaseException:
        if transaction.is_active:
            transaction.rollback()
        raise


def _rebind_begun(record, deployment):
    """Whether the operator record (one JSON object per line, _append) holds an earlier rebind intent of this
    deployment: the only evidence that a binding to it was made by this procedure, so it may be resumed."""
    if not record or not deployment:
        return False
    try:
        lines = Path(record).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (isinstance(entry, dict) and entry.get("action") == "v1_transition_rebind"
                and entry.get("phase") == "intent" and entry.get("deployment_id") == deployment):
            return True
    return False


# A recorded rebind authorizes resuming only if it may have committed: applied, resumed, fenced again after a
# failed service login, or interrupted (no outcome recorded). A refused or rolled-back rebind changed nothing.
AUTHORIZING_OUTCOMES = frozenset({"applied", "resumed", "failed_and_refenced", "failed_refence_unverified", None})
_TARGET_SQL = ("SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text"
               " FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()")


def _target_identity(engine):
    """The restore target this connection reaches: '<cluster system identifier>:<database oid>' (the same value
    deploy/release/restorecheck.py reports as target_identity)."""
    from sqlalchemy import text
    with engine.connect() as connection:
        value = connection.execute(text(_TARGET_SQL)).scalar_one()
        connection.rollback()
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}:[0-9]{1,10}", value):
        raise ValueError("no target identity")
    return value


_IDENTITY = re.compile(r"[0-9]{1,20}:[0-9]{1,10}")
CREDENTIAL_CEILING = 8192


def _capture_credentials(environ, read_file):
    """(S bytes, P bytes), each credential file read exactly once (read_file: one protected file handle each), or
    None if either cannot be read. Every later use in this run takes these bytes, never the files again."""
    try:
        service = read_file(environ.get(SERVICE_FILE_ENV, ""), CREDENTIAL_CEILING)
        operator = read_file(environ.get(OPERATOR_FILE_ENV, ""), CREDENTIAL_CEILING)
    except Exception:
        return None
    if not isinstance(service, bytes) or not isinstance(operator, bytes):
        return None
    return service, operator


def _captured_reader(environ, captured):
    """A read_file serving only the captured S and P bytes (by their configured paths); nothing is read again."""
    def read(path, ceiling):
        if captured is None:
            raise OSError("the S or P credential file could not be read")
        if path and path == environ.get(SERVICE_FILE_ENV, ""):
            data = captured[0]
        elif path and path == environ.get(OPERATOR_FILE_ENV, ""):
            data = captured[1]
        else:
            raise OSError("not a captured credential file")
        if len(data) > ceiling:
            raise OSError("the credential file is too large")
        return data
    return read


def _credential_material(captured):
    """The captured S and P bytes, for a salted fingerprint only (never recorded). None if not captured."""
    return None if captured is None else captured[0] + b"\0" + captured[1]


def _credential_fingerprint(material, salt):
    return hashlib.pbkdf2_hmac("sha256", material, salt, 100_000).hex()


def _rebind_authorized(record, current, material):
    """Whether the operator record holds a rebind intent that authorizes resuming THIS rebind: the same deployment,
    release and restore target, the same S and P credential files (by their salted fingerprint: no credential is
    ever recorded), and an outcome that may have committed (AUTHORIZING_OUTCOMES; a refused intent never
    authorizes). Intents recorded without these bindings never authorize."""
    if not record or not current.get("deployment_id") or material is None or not current.get("target"):
        return False
    try:
        lines = Path(record).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    intents, outcomes = [], {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("action") != "v1_transition_rebind":
            continue
        operation = entry.get("operation_id")
        if entry.get("phase") == "intent" and isinstance(operation, str):
            intents.append(entry)
        elif entry.get("phase") == "outcome" and isinstance(operation, str):
            outcomes[operation] = entry.get("outcome")
    for intent in intents:
        if any(intent.get(key) != current.get(key) for key in ("deployment_id", "release_sha", "target")):
            continue
        if outcomes.get(intent["operation_id"]) not in AUTHORIZING_OUTCOMES:
            continue
        try:
            salt = base64.b64decode(intent.get("credential_salt") or "", validate=True)
        except ValueError:
            continue
        digest = intent.get("credential_digest")
        if len(salt) == 16 and isinstance(digest, str) and hmac.compare_digest(
                _credential_fingerprint(material, salt), digest):
            return True
    return False


def run(argv, *, admin_engine_factory, environ, read_file, verify_service=None):
    parser = argparse.ArgumentParser(prog="v1_security_transition.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    activate = commands.add_parser("activate")
    activate.add_argument("--release-sha", required=True)
    activate.add_argument("--apply", action="store_true")
    commands.add_parser("rollback").add_argument("--apply", action="store_true")
    restored = commands.add_parser("rebind")
    restored.add_argument("--release-sha", required=True)
    restored.add_argument("--expect-target", required=True)
    restored.add_argument("--apply", action="store_true")
    fence = commands.add_parser("refence")
    fence.add_argument("--expect-target", required=True)
    fence.add_argument("--apply", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return 0 if stop.code == 0 else 2
    apply = getattr(args, "apply", False)
    record = environ.get(RECORD_FILE_ENV, "")
    if apply and not record:
        print(f"refused: {RECORD_FILE_ENV} is required with --apply")
        return 2
    expected = getattr(args, "expect_target", None)
    if expected is not None and not _IDENTITY.fullmatch(expected):
        print("refused: --expect-target must be the qualified restore target, <cluster system identifier>:<database oid>")
        return 2
    captured = None
    if args.command in ("activate", "rebind"):
        # Each credential file read once; everything below (the credentials installed, the fingerprints) uses these.
        captured = _capture_credentials(environ, read_file)
        read_file = _captured_reader(environ, captured)
    entry = {"action": "v1_transition_" + args.command, "release_sha": getattr(args, "release_sha", None),
             "deployment_id": environ.get("KALILLAC_DEPLOYMENT_ID", ""), "operation_id": str(uuid.uuid4())}
    try:
        engine = admin_engine_factory()
    except Exception:
        print("refused: the administrative connection is not configured or not readable")
        return 2
    resumable = begun = False
    if expected is not None:
        # The administrative connection must reach exactly the qualified restore target, before anything is
        # recorded or changed: a substituted URL (another cluster, or another database of it) is refused here.
        try:
            entry["target"] = _target_identity(engine)
        except Exception:
            engine.dispose()
            print("refused: the restore target (cluster and database) cannot be identified")
            return 2
        if entry["target"] != expected:
            engine.dispose()
            print("refused: the administrative connection does not reach the qualified restore target (another"
                  " cluster or database); nothing was recorded or changed")
            return 2
    if args.command == "rebind":
        # The rebind's own bindings, recorded with its intent and outcome: the restore target and a salted
        # fingerprint of the S and P credential files (no credential, password or verifier is ever recorded).
        material = _credential_material(captured)
        if material is not None:
            salt = secrets.token_bytes(16)
            entry["credential_salt"] = base64.b64encode(salt).decode("ascii")
            entry["credential_digest"] = _credential_fingerprint(material, salt)
        begun = _rebind_begun(record, entry["deployment_id"])
        resumable = _rebind_authorized(record, entry, material)
    try:
        if apply:
            try:
                _append(record, {**entry, "at": datetime.now(timezone.utc).isoformat(), "phase": "intent"})
            except OSError:
                print("refused: the operator record could not be written; nothing was changed")
                return 2
        try:
            with engine.connect() as connection:
                summary = transition(connection, args.command, environ=environ, read_file=read_file,
                                     release_sha=getattr(args, "release_sha", None), apply=apply,
                                     resumable=resumable, begun=begun)
        except Refused as refused:
            print(f"refused: {refused}")
            outcome, code = "refused", 2
        except Unfenced as unfenced:        # NOLOGIN committed; a login or session left: not a rollback
            print(f"failed: {unfenced}")
            outcome, code = "refence_unverified", 1
        except Failed as failed:
            print(f"failed and rolled back: {failed}")
            outcome, code = "failed", 1
        else:
            outcome, code = "applied" if apply else ("checked" if args.command == "check" else "dry_run_passed"), 0
            if apply and summary.get("resumed"):
                outcome = "resumed"
            print(json.dumps(summary, sort_keys=True))
            if apply and args.command == "activate" and verify_service is not None and not verify_service():
                print("failed: S could not log in through the application path; rolling back")
                with engine.connect() as connection:
                    transition(connection, "rollback", environ=environ, read_file=read_file, apply=True)
                outcome, code = "failed_and_rolled_back", 1
            elif apply and args.command == "rebind" and verify_service is not None and not verify_service():
                print("failed: S could not log in through the application path; S and P are NOLOGIN again")
                outcome, code = "failed_and_refenced", 1
                try:
                    with engine.connect() as connection:
                        refence(connection)
                except Unfenced as unfenced:
                    print(f"failed: {unfenced}")
                    outcome = "failed_refence_unverified"
        if apply:
            _append(record, {**entry, "at": datetime.now(timezone.utc).isoformat(), "phase": "outcome",
                             "outcome": outcome})
        return code
    finally:
        engine.dispose()


def main(argv=None):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from kalillac_accounts.registration_files import read_protected

    def admin_engine():
        url = read_protected(os.environ.get(ADMIN_URL_FILE_ENV, ""), 4096).decode("utf-8").strip()
        return create_engine(make_url(url), hide_parameters=True, pool_size=1, max_overflow=0)

    def verify_service():
        from kalillac_accounts.v1_authority import load_v1_authority
        from kalillac_db.engine import get_session_factory
        try:
            load_v1_authority(get_session_factory, os.environ).dispose()
            return True
        except Exception:
            return False
    try:
        return run(sys.argv[1:] if argv is None else argv, admin_engine_factory=admin_engine, environ=os.environ,
                   read_file=read_protected, verify_service=verify_service)
    except Exception as error:  # A class name only: never a URL, a password or a row.
        print(f"unexpected_error {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
