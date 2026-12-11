"""Render the synthetic inputs to the existing recovery and release tools."""

import importlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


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


def authorization(fixture, point, identity, target_id, database, port, deployment):
    fixture = Path(fixture)
    rr = rebind_module(fixture)
    activation = json.loads((fixture / "protected" / rr.FILES["activation"]).read_text())
    fields = {
        "point": point, "target": identity, "recovery_target": target_id, "database": database,
        "endpoint": f"{fixture}/target/socket:{port}", "deployment": deployment,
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
    options = SimpleNamespace(
        authorization=str(auth_file), protected_dir=str(protected), recovery_target=str(fixture / "target"),
        target_identity=fields["target"], database=fields["database"], endpoint=fields["endpoint"],
        point=fields["point"], deployment_id=fields["deployment"], role="kalillac_registration",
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
        "KALILLAC_PRICE_OPENAI_MODEL": "gpt-6-luna", "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS": "none",
        "KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS": 1, "KALILLAC_FINANCE_OPENAI_IMAGE_INPUT_TOKENS": 1,
        "KALILLAC_PRICE_BRAVE_USD_PER_REQUEST": "0.001", "KALILLAC_PRICE_TAVILY_USD_PER_CREDIT": "0.001",
        "KALILLAC_FINANCE_MIN_HEADROOM_PERCENT": 1,
    })
    for vendor in ("OPENAI", "BRAVE", "TAVILY"):
        settings[f"KALILLAC_{vendor}_TOTAL_ATTEMPTS"] = 100
        settings[f"KALILLAC_{vendor}_ANONYMOUS_ATTEMPTS"] = 10
        settings[f"KALILLAC_{vendor}_PERIOD_SECONDS"] = 86400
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
    commands = {"source": source, "authorization": authorization, "runtime": runtime, "interrupt": interrupt, "names": names}
    commands[sys.argv[1]](*sys.argv[2:])
