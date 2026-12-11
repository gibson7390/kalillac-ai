"""Render the synthetic inputs to the existing recovery and release tools."""

import importlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


def public_path(path):
    """Only fixture and runner paths, without arbitrary text from exception messages."""
    value = str(path)
    return value if re.fullmatch(r"/[A-Za-z0-9._/-]{1,240}", value) else "<fixture-path>"


def access_path(value, flags):
    """Report the first failing directory search or final file access as the current UID."""
    path = Path(value)
    for target, required in [(parent, os.X_OK) for parent in reversed(path.parents)] + [(path, flags)]:
        try:
            target.stat()
        except OSError as error:
            print(f"access_failed path={public_path(target)} errno={error.errno}")
            return False
        if not os.access(target, required):
            print(f"access_denied path={public_path(target)} mode={stat.S_IMODE(target.stat().st_mode):04o}")
            return False
    return True


def legacy(venv):
    if not access_path(Path(venv) / "bin/python3", os.X_OK):
        raise SystemExit(126)


def ancestry(*paths):
    for value in paths:
        path = Path(value)
        for hop in (path, *path.parents):
            details = hop.lstat()
            if not stat.S_ISDIR(details.st_mode) or details.st_uid != 0 or details.st_mode & 0o022:
                print(f"unprotected_ancestor path={public_path(hop)}")
                raise SystemExit(1)


def access(fixture, venv, package, checkout, role):
    fixture, venv, package, checkout = map(Path, (fixture, venv, package, checkout))
    required = [(venv / "bin/python3", os.X_OK), (venv / "pyvenv.cfg", os.R_OK),
                (venv / "bin/uvicorn", os.R_OK), (checkout / "candidate/alembic.ini", os.R_OK),
                (checkout / "candidate/migrations/env.py", os.R_OK), (package / "SHA256SUMS", os.R_OK)]
    if not all(access_path(path, flags) for path, flags in required):
        raise SystemExit(126)
    for row in (package / "SHA256SUMS").read_text().splitlines():
        name = row.split(maxsplit=1)[1].removeprefix("*")
        if not access_path(package / name, os.R_OK):
            raise SystemExit(126)
    if role != "root" and (os.access(fixture / "private", os.X_OK)
                           or any(os.access(path, os.W_OK) for path in (fixture, venv, package, checkout))):
        print("unexpected_access fixture_inputs_or_private_scratch")
        raise SystemExit(1)
    if os.access(fixture / "protected", os.X_OK) != (role in ("root", "application")):
        print("unexpected_access protected_registration_directory")
        raise SystemExit(1)
    if os.access(fixture / "operator", os.X_OK) != (role in ("root", "application")):
        print("unexpected_access protected_operator_directory")
        raise SystemExit(1)


def imports(venv):
    if Path(sys.prefix) != Path(venv) or sys.prefix == sys.base_prefix:
        print("unexpected_python_prefix")
        raise SystemExit(1)
    for module in ("alembic", "argon2", "cryptography", "fastapi", "gradio", "httpx", "langchain_core",
                   "psycopg", "pydantic", "sqlalchemy", "starlette", "tavily", "uvicorn"):
        try:
            importlib.import_module(module)
        except Exception:
            print(f"import_failed module={module}")
            raise SystemExit(1) from None


def diagnose(log, mode="summary"):
    """Emit a bounded classification and structured, allowlisted probe records."""
    with open(log, "rb") as stream:
        stream.seek(max(0, stream.seek(0, os.SEEK_END) - 16384))
        output = stream.read().decode("utf-8", errors="replace")
    patterns = (
        r"access_failed path=(?:/[A-Za-z0-9._/-]{1,240}|<fixture-path>) errno=[0-9]{1,3}",
        r"access_denied path=(?:/[A-Za-z0-9._/-]{1,240}|<fixture-path>) mode=[0-7]{4}",
        r"unprotected_ancestor path=(?:/[A-Za-z0-9._/-]{1,240}|<fixture-path>)",
        r"unexpected_access (?:fixture_inputs_or_private_scratch|protected_registration_directory|protected_operator_directory)",
        r"unexpected_python_prefix",
        r"import_failed module=(?:alembic|argon2|cryptography|fastapi|gradio|httpx|langchain_core|psycopg|pydantic|sqlalchemy|starlette|tavily|uvicorn)",
    )
    records = []
    if mode == "probe":
        records = [line for line in output.splitlines() if any(re.fullmatch(pattern, line) for pattern in patterns)]
    if mode == "edge":
        # edge-readiness.sh prints fixed records only; anything else in the log is never exported.
        for line in output.splitlines():
            if re.fullmatch(EDGE_RECORD, line):
                print(f"ACTIVATED_FIXTURE_DIAGNOSTIC {line}")
        return
    if mode == "handoff":
        for line in output.splitlines():
            if line in HANDOFF_MARKERS or any(re.fullmatch(pattern, line) for pattern in HANDOFF_DIAGNOSTICS):
                print(line)
        return
    activation_reasons = {
        "the database refused a statement": "activation_database_statement_refused",
        "the server's verifier does not hold exactly the new registration password": "activation_verifier_mismatch",
        "the registration login does not authenticate to the service's endpoint as itself with SCRAM": "activation_scram_refused",
        "the service user cannot read the protected files with the release's strict loader": "activation_service_loader_refused",
        "the activation row was not moved exactly once": "activation_transition_row_count",
        "the recorded activation differs from the receipt": "activation_receipt_mismatch",
        "PermissionError": "permission_denied",
        "FileNotFoundError": "missing_path_or_executable",
        "TimeoutExpired": "subprocess_timeout",
    }
    explicit = next((activation_reasons[line.removeprefix("FAILED: ")] for line in output.splitlines()
                     if line.startswith("FAILED: ") and line.removeprefix("FAILED: ") in activation_reasons), None)
    reasons = (("permission_denied", r"permission denied|operation not permitted|(?m:^access_denied )"),
               ("missing_path_or_executable", r"no such file|command not found"),
               ("dependency_import", r"ImportError|ModuleNotFoundError|failed to map segment"),
               ("postgres_authentication", r"authentication failed|no pg_hba.conf entry"),
               ("postgres_connection", r"connection refused|could not connect|connection timed out"),
               ("database_privileges", r"InsufficientPrivilege|must be (?:owner|superuser)"),
               ("migration_revision", r"Can't locate revision|Can't find Python file|No config file"),
               ("dependency_install", r"No matching distribution|ResolutionImpossible|Could not find a version"),
               ("readonly_snapshot_required", r'"reason":\s*"file_store_snapshot_must_be_read_only"'),
               ("recovery_target_not_fresh", r'"reason":\s*"target_layout_not_fresh"'),
               ("recovery_io_or_tool_failure", r'"reason":\s*"local_io_or_tool_failure"'),
               ("recovery_operation_failed", r'"reason":\s*"operation_failed"'),
               ("target_custody_refused", r"not in root custody|not served by its own cluster"),
               ("signing_or_key_read_failed", r"Load key .*failed|Couldn't sign|could not sign|signing failed"),
               ("systemd_unit_failure", r"failed to start|control process exited|unit .* not found"),
               ("tls_certificate_validation", r"SSL certificate problem|certificate verify failed"))
    category = explicit or next((name for name, pattern in reasons if re.search(pattern, output, re.IGNORECASE)),
                                "unclassified")
    for line in dict.fromkeys(records[-5:]):
        print(f"ACTIVATED_FIXTURE_DIAGNOSTIC {line}")
    print(f"ACTIVATED_FIXTURE_DIAGNOSTIC category={category}")


EDGE_RECORD = (r"EDGE_(?:READY listener=127\.0\.0\.1:[0-9]{4,5} status=[0-9]{3} waited_ms=[0-9]{1,7}|"
               r"NOT_READY reason=[a-z_]{1,32}(?: (?:curl_exit|status)=[0-9]{1,3})?|"
               r"DIAGNOSTIC (?:unit active=[A-Za-z0-9_-]{1,32} sub=[A-Za-z0-9_-]{1,32} result=[A-Za-z0-9_-]{1,32} "
               r"exec_main_status=[A-Za-z0-9_-]{1,32} main_pid_running=(?:yes|no)|"
               r"listener=(?:none|ours|foreign) waited_ms=[0-9]{1,7}|journal=[a-z_]{1,32}))")
HANDOFF_MARKERS = {
    "ACTIVATED_HANDOFF_UNSIGNED_REFUSED_UNCHANGED",
    "ACTIVATED_HANDOFF_UNTRUSTED_TEMPORARY_REFUSED_UNCHANGED",
    "ACTIVATED_HANDOFF_OUTSTANDING_OBLIGATIONS_REFUSED_UNCHANGED",
    "ACTIVATED_HANDOFF_LINKED_PUBLICATION_COMPLETED",
    "ACTIVATED_HANDOFF_REGISTERED_PEER_ROUTE_PASS",
    "ACTIVATED_HANDOFF_BILLING_DISABLED_ZERO_OBLIGATIONS_PASS",
    "ACTIVATED_HANDOFF_RECOVERY_DEPLOYMENT_PASS",
    "ACTIVATED_HANDOFF_SIGNED_SYSTEMD_EDGE_AND_REGISTRATION_PASS",
    "KALILLAC_RESTORE_HANDOFF_COMPLETE",
}
HANDOFF_DIAGNOSTICS = (
    r"ACTIVATED_HANDOFF_FAILED stage=(?:unsigned|untrusted-temporary|outstanding-obligations|interrupted-publication|evidence) line=[0-9]{1,4}",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC (?:restorecheck\.py does not qualify|restore target|registration rebind \(check\)|"
    r"traffic fence on:|runtime access could not be bound|LOGIN restored|rebind dry run|outstanding obligations|"
    r"did not become healthy|registration contract:|traffic fence lifted:|registration rebind \(apply\)|"
    r"issued for recovery deployment|the rebind did not apply and verify|the V1 latch is not bound to)",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind (?:check|apply) (?:REFUSED|FAILED) - [A-Za-z0-9 ,.;_'()=-]{0,200}",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC RESTORE_HANDOFF_HALTED(?:_UNVERIFIED)? in phase [a-z_-]{1,32}(?: \(line [0-9]{1,5}\))?",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC NOT ESTABLISHED: [a-z0-9_ ]{1,200}",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC halt (?:step|check) [a-z0-9_]{1,40} (?:ok|failed|verified|unverified)(?: [a-z0-9_=-]{1,60})*",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC tool (?:refused|failed and rolled back|failed) - [A-Za-z0-9 ,.;_'()=-]{0,200}",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC tool unexpected_error [A-Za-z_][A-Za-z0-9_]{0,63}",
    r"ACTIVATED_HANDOFF_DIAGNOSTIC error [A-Za-z0-9 ,.;_'()=-]{0,200}",
)


def write_json(path, value):
    path.write_text(json.dumps(value) + "\n")


def source(vault, src, snapshot, appdir, release, revision, deployment, point, port, user, system, instance):
    vault, src, snapshot = map(Path, (vault, src, snapshot))
    info = snapshot.stat()
    write_json(vault / "source.json", {
        "deployment": deployment, "source_sha": release, "revision": revision, "pg": str(src / "pg"),
        "socket": str(src / "socket"), "database": "kalillac", "user": user, "port": int(port),
        "system_id": system, "files": str(snapshot), "application": appdir, "activation": instance,
        "files_inode": info.st_ino, "files_device": info.st_dev, "maintenance_id": point,
        "configuration": ["KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"],
        "required_keys": ["registration/v1"], "features": {"governed_spaces": False, "encrypted_content": False},
    })
    write_json(vault / "custody.json", [{
        "purpose": "registration", "version": "v1", "path": str(vault / "registration-key"),
    }])


def rebind_module(fixture):
    sys.path.insert(0, str(fixture / "package"))
    return importlib.import_module("registration_rebind")


def authorization(fixture, point, identity, target_id, database, port, recovery_deployment):
    fixture = Path(fixture)
    rr = rebind_module(fixture)
    activation = json.loads((fixture / "protected" / rr.FILES["activation"]).read_text())
    fields = {
        "point": point, "target": identity, "recovery_target": target_id, "database": database,
        "endpoint": f"{fixture}/target/socket:{port}", "recovery_deployment": recovery_deployment,
        "activation_id": activation["activation_id"], "evidence_sha256": activation["evidence_sha256"],
    }
    if set(fields) != set(rr.AUTH_FIELDS):
        raise RuntimeError("the reviewed signer contract changed; update the fixture to match the delivered tooling")
    document = rr.HEADER + "\n" + "".join(f"{key}={fields[key]}\n" for key in rr.AUTH_FIELDS)
    (fixture / "authorization").write_text(document)
    reconciliation = {
        "format": "kalillac-restore-reconciliation v1", "point": point, "database": database,
        "prepared_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "post_backup_security": "complete", "security_changed_accounts": [], "closed_accounts": [],
        "billing": {"reconciled": False, "linked_subscriptions": 0, "pending_checkouts": 0,
                    "unsettled_reservations": 0, "open_billing_cases": 0, "closures_in_progress": 0},
    }
    write_json(fixture / "reconciliation.json", reconciliation)
    reconciliation["billing"].update(reconciled=True, pending_checkouts=1)
    write_json(fixture / "reconciliation-obligation.json", reconciliation)


def interrupt(fixture, protected, db_os_user):
    fixture, protected = Path(fixture), Path(protected)
    rr = rebind_module(fixture)
    auth_file = fixture / "authorization"
    fields = rr.authorization(str(auth_file))
    # An apply runs only after the credential rotation issued the registration credential for the recovery deployment
    # (restore-handoff.sh): so does the one interrupted here. Issued as lib.sh's registration_json_stage does.
    credential = protected / rr.FILES["credential"]
    issued = json.loads(credential.read_bytes())
    issued["deployment_id"] = fields["recovery_deployment"]
    st = credential.stat()
    staged = protected / (rr.FILES["credential"] + ".kalillac-new")
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.write(fd, json.dumps(issued, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())
    os.fsync(fd)
    os.fchown(fd, st.st_uid, st.st_gid)
    os.fchmod(fd, st.st_mode & 0o777)
    os.close(fd)
    os.replace(staged, credential)
    options = SimpleNamespace(
        authorization=str(auth_file), protected_dir=str(protected), recovery_target=str(fixture / "target"),
        target_identity=fields["target"], database=fields["database"], endpoint=fields["endpoint"],
        point=fields["point"], deployment_id=fields["recovery_deployment"], role="kalillac_registration",
        db_os_user=db_os_user,
    )
    row = json.loads((fixture / "private/row.json").read_text())
    if rr.apply(options, row, stop_at="linked") != "INTERRUPTED":
        raise RuntimeError("the production publication did not stop at the linked state")
    final = protected / rr.REBIND_NAME
    temporary = protected / rr.TEMPORARY_NAME
    if not final.samefile(temporary) or final.stat().st_nlink != 2:
        raise RuntimeError("the interrupted publication did not leave the linked pair")


def names(fixture):
    rr = rebind_module(Path(fixture))
    print(rr.REBIND_NAME, rr.TEMPORARY_NAME)


def env_file(path, settings):
    path.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))


def service_settings(profile, fixture, origin, deployment, release, database, pg_port):
    settings = {key: "true" for key in profile["FLAGS_ON"].split()}
    settings.update({key: "false" for key in profile["FLAGS_OFF"].split()})
    settings.update(item.split("=", 1) for item in profile["FLAG_VALUES"].split())
    settings.update({
        "KALILLAC_DEPLOYMENT_ID": deployment, "KALILLAC_RELEASE_SHA": release,
        "KALILLAC_SITE_ORIGIN": origin, "OPENAI_MODEL": "gpt-6-luna", "OPENAI_REASONING_EFFORT": "low",
        "KALILLAC_ACCOUNT_COOKIE_SECURE": "true", "KALILLAC_DB_HOST": f"{fixture}/target/socket",
        "KALILLAC_DB_PORT": pg_port, "KALILLAC_DB_NAME": database, "KALILLAC_DB_USER": "kalillac_app",
        "KALILLAC_MIGRATION_REGISTRATION_ROLE": "kalillac_registration",
        "KALILLAC_V1_SECURITY_SERVICE_ROLE": "kalillac_v1_service", "KALILLAC_V1_SECURITY_OPERATOR_ROLE": "kalillac_v1_operator",
        "KALILLAC_V1_SECURITY_EXECUTOR_ROLE": "kalillac_v1_executor", "KALILLAC_ADMIN_ROLE": "kalillac_admin",
        "KALILLAC_V1_SERVICE_CREDENTIALS_FILE": f"{fixture}/operator/target-service.json",
        "KALILLAC_ACCOUNT_REGISTRATION_URL": f"{origin}/account/create/confirm",
        "KALILLAC_ACCOUNT_RECOVERY_URL": f"{origin}/account/recovery/confirm",
        "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": f"{fixture}/protected/registration-keyring.json",
        "KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE": f"{fixture}/protected/registration-activation.json",
        "KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE": f"{fixture}/protected/registration-credential.json",
        "KALILLAC_EMAIL_PROVIDER": "resend", "KALILLAC_EMAIL_FROM": "fixture@example.test",
        "KALILLAC_RESEND_API_KEY": "re_fixture_never_sent",
        "KALILLAC_FILES_ROOT": f"{fixture}/served-files", "KALILLAC_OPS_STATE_DIR": f"{fixture}/metrics",
        "KALILLAC_USAGE_LIMIT_FREE_DAILY": 10, "KALILLAC_USAGE_LIMIT_PAID_DAILY": 20,
        "KALILLAC_ACCOUNT_DAILY_PROVIDER_ATTEMPTS_FREE": 20, "KALILLAC_ACCOUNT_DAILY_PROVIDER_ATTEMPTS_PAID": 40,
        "KALILLAC_REQUEST_DEADLINE_SECONDS": 60, "KALILLAC_REQUEST_QUEUE_WAIT_SECONDS": 5,
        "KALILLAC_REQUEST_MAX_MODEL_ATTEMPTS": 6, "KALILLAC_REQUEST_MAX_SEARCH_ATTEMPTS": 6,
        "KALILLAC_OPENAI_MAX_BYTES": 2097152, "KALILLAC_TAVILY_SEARCH_MAX_BYTES": 262144,
        "KALILLAC_TAVILY_EXTRACT_MAX_BYTES": 524288,
        "KALILLAC_PRICE_OPENAI_MODEL": "gpt-6-luna", "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS": "none",
        "KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS": 1, "KALILLAC_FINANCE_OPENAI_IMAGE_INPUT_TOKENS": 1,
        "KALILLAC_PRICE_BRAVE_USD_PER_REQUEST": "0.001", "KALILLAC_PRICE_TAVILY_USD_PER_CREDIT": "0.001",
        "KALILLAC_FINANCE_MIN_HEADROOM_PERCENT": 1,
    })
    for vendor in ("OPENAI", "BRAVE", "TAVILY"):
        settings[f"KALILLAC_{vendor}_TOTAL_ATTEMPTS"] = 100
        settings[f"KALILLAC_{vendor}_ANONYMOUS_ATTEMPTS"] = 10
        settings[f"KALILLAC_{vendor}_PERIOD_SECONDS"] = 86400
    for prefix, outstanding, close_timeout in (("TRANSPORT", 4, 3), ("TAVILY_TRANSPORT", 3, 2)):
        for suffix, value in (
            ("MAX_OUTSTANDING", outstanding), ("DNS_THREADS", 1), ("MAX_PENDING_DNS", outstanding),
            ("CANCEL_POLL_INTERVAL_SECONDS", "0.02"), ("BACKSTOP_GRACE_SECONDS", "0.5"),
            ("CLEANUP_GRACE_SECONDS", 1), ("CLOSE_TIMEOUT_SECONDS", close_timeout),
        ):
            settings[f"KALILLAC_{prefix}_{suffix}"] = value
    for token_class in ("INPUT", "CACHED_INPUT", "CACHE_WRITE", "OUTPUT"):
        settings[f"KALILLAC_PRICE_OPENAI_{token_class}_USD_PER_MTOK"] = 1
    for operation in ("SEARCH_BASIC", "SEARCH_ADVANCED", "EXTRACT_BASIC", "EXTRACT_ADVANCED"):
        settings[f"KALILLAC_FINANCE_TAVILY_MAX_CREDITS_{operation}"] = 2
    for period, multiplier in (("DAY", 1), ("MONTH", 30)):
        for label, amount in (("GLOBAL", 100), ("FREE", 20), ("PAID", 60), ("OPENAI", 50), ("BRAVE", 20), ("TAVILY", 20)):
            settings[f"KALILLAC_FINANCE_{period}_{label}_LIMIT_USD"] = amount * multiplier
        for plan, amount in (("FREE", 1), ("PAID", 3)):
            settings[f"KALILLAC_FINANCE_ACCOUNT_{period}_{plan}_LIMIT_USD"] = amount * multiplier
            settings[f"KALILLAC_FINANCE_MAX_REQUEST_{plan}_USD"] = "0.05"
    return settings


def runtime(fixture, appdir, venv, release, deployment, database, pg_port, app_port, tls_port, app, rec, db, edge, service):
    fixture, appdir = Path(fixture), Path(appdir)
    private = fixture / "private"
    origin = f"https://127.0.0.1:{tls_port}"
    active = fixture / "rollbacks/profile/active.env"
    profile_source = fixture / "package/profile-C2R-registration.env.template"
    profile_text = profile_source.read_text().splitlines()
    profile = dict(line.split("=", 1) for line in profile_text if line and not line.startswith("#"))
    assert profile["PROFILE_NAME"] == "C2R" and profile["PROFILE_V1_LATCH"] == "active"
    assert "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED" in profile["FLAGS_ON"].split()
    assert "KALILLAC_BILLING_ENABLED" in profile["FLAGS_OFF"].split()
    active.write_text("\n".join(f"PROFILE_RELEASE={release}" if line.startswith("PROFILE_RELEASE=") else line
                                for line in profile_text) + "\n")
    candidate = appdir / "candidate"
    launcher = "launch-production.py"
    argv = [f"{venv}/bin/python3", f"{venv}/bin/uvicorn", "app_fastapi_candidate:api",
            "--host", "127.0.0.1", "--port", app_port, "--workers", "1"]
    (appdir / launcher).write_text(f"import os\nos.execv({argv[0]!r}, {argv!r})\n")
    env_file(fixture / "disposable.env", {
        "ENVIRONMENT_KIND": "disposable-test", "SERVICE": service, "RELEASE_PARENT": fixture / "releases",
        "RELEASE_PREFIX": "kalillac-release-", "VENV": venv, "DROPIN_DIR": f"/run/systemd/system/{service}.d",
        "ROLLBACK_PARENT": fixture / "rollbacks", "LISTEN_HOST": "127.0.0.1", "LISTEN_PORT": app_port,
        "HEALTH_PATH": "/api/health", "HEALTH_BODY": '{"status":"ok"}', "HEALTH_TIMEOUT_SECONDS": 60,
        "HEALTH_STABLE_CHECKS": 2, "WEBROOT": fixture / "www", "LAUNCHER_NAME": launcher, "LAUNCHER_OWNER": f"root:{app}",
        "LAUNCHER_MODE": "640", "DEPLOY_ARTIFACTS": launcher, "PROCESS_ARGV": " ".join(argv),
        "LAUNCHER_ENV_VARS": "", "REQUIRED_UNITS": "", "PUBLIC_BASE": origin, "APP_PREFLIGHT": "import",
        "DB_CHECK": "psql-peer", "DB_OS_USER": db, "DB_NAME": database, "DB_SCHEMA": "kalillac",
        "POST_MIGRATION_LOGIN_ROLES": "kalillac_app kalillac_registration",
        "RUNTIME_CREDENTIALS": f"kalillac_app:{private}/app-password kalillac_registration:{private}/registration-password",
        "V1_TRANSITION_ENV_FILE": private / "v1.env", "DEPLOYMENT_ID": deployment, "EDGE_USER": edge,
        "RECOVERY_TARGET": fixture / "target", "RECOVERY_FILES_ROOT": fixture / "served-files",
        "REGISTRATION_PROTECTED_DIR": fixture / "protected", "REGISTRATION_ROLE": "kalillac_registration",
        "RECOVERY_OS_USER": rec, "OPS_USER": edge, "OPS_STATE_DIR": fixture / "ops",
    })
    env_file(private / "app.env", service_settings(profile, fixture, origin, deployment, release, database, pg_port))
    (private / "app.service").write_text(f"""[Service]
Type=exec
User={app}
Group={app}
WorkingDirectory={candidate}
EnvironmentFile={private}/app.env
Environment=PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
LoadCredential=kalillac_db_password:{private}/app-password
LoadCredential=kalillac_registration_db_password:{private}/registration-password
ExecStart={argv[0]} {appdir}/{launcher}
NoNewPrivileges=yes
TimeoutStartSec=30s
TimeoutStopSec=15s
""")
    (private / "nginx.conf").write_text(f"""user {edge};
worker_processes 1;
pid {private}/nginx.pid;
error_log stderr warn;
events {{ worker_connections 64; }}
http {{
    access_log off;
    server {{
        listen 127.0.0.1:{tls_port} ssl;
        ssl_certificate {fixture}/edge-ca.pem;
        ssl_certificate_key {private}/edge.key;
        root {fixture}/www;
        location /api/ {{
            proxy_pass http://127.0.0.1:{app_port};
        }}
    }}
}}
""")
    (private / "edge.service").write_text(f"""[Service]
Type=exec
ExecStart=/usr/sbin/nginx -c {private}/nginx.conf -g "daemon off;"
TimeoutStopSec=15s
""")


if __name__ == "__main__":
    commands = {"source": source, "authorization": authorization, "runtime": runtime, "interrupt": interrupt,
                "names": names, "legacy": legacy, "ancestry": ancestry, "access": access, "imports": imports,
                "diagnose": diagnose}
    commands[sys.argv[1]](*sys.argv[2:])
