"""Render the synthetic inputs to the existing recovery and release tools."""

import importlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path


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
    "ACTIVATED_HANDOFF_HALTED_AFTER_V1_COMMIT",
    "ACTIVATED_HANDOFF_OTHER_DEPLOYMENT_CONTINUATION_REFUSED_UNCHANGED",
    "ACTIVATED_HANDOFF_SAME_DEPLOYMENT_CONTINUATION_PASS",
    "ACTIVATED_HANDOFF_LINKED_PUBLICATION_COMPLETED",
    "ACTIVATED_HANDOFF_REGISTERED_PEER_ROUTE_PASS",
    "ACTIVATED_HANDOFF_BILLING_DISABLED_ZERO_OBLIGATIONS_PASS",
    "ACTIVATED_HANDOFF_RECOVERY_DEPLOYMENT_PASS",
    "ACTIVATED_HANDOFF_SIGNED_SYSTEMD_EDGE_AND_REGISTRATION_PASS",
    "KALILLAC_RESTORE_HANDOFF_COMPLETE",
    "ACTIVATED_SECOND_RECOVERY_REUSED_AUTHORIZATION_REFUSED_UNCHANGED",
    "ACTIVATED_SECOND_RECOVERY_PREVIOUS_REBIND_REFUSED_UNCHANGED",
    "ACTIVATED_SECOND_RECOVERY_D3_PASS",
}
# The handoff's outcome, exported as fixed classifications only. Nothing a child process printed is copied: every
# exported word comes from the vocabularies below, chosen by matching the log, so no path, URL, credential, row or
# opaque value can reach the qualification log (test_handoff_diagnostics.py plants one in every family).
PROGRESS = ("restorecheck.py does not qualify", "restore target", "registration rebind (check)", "traffic fence on:",
            "runtime access could not be bound", "LOGIN restored", "rebind dry run", "outstanding obligations",
            "did not become healthy", "registration contract:", "traffic fence lifted:", "registration rebind (apply)",
            "issued for recovery deployment", "the rebind did not apply and verify", "the V1 latch is not bound to",
            "a halted handoff's qualification is continued", "the traffic fence of an earlier, halted handoff")
PHASES = ("preflight", "fenced", "credentials", "rebind", "reconciliation", "registration", "started", "exposed")
HALT_NAMES = ("edge_fence_on", "service_stop", "service_kill", "transient_unit_stop", "v1_latch_read", "v1_refence",
              "login_roles_nologin", "login_role_sessions_end", "service_disable", "unverified_record", "edge_fence",
              "service_stopped", "transient_units_ended", "application_processes", "database_fence", "s_and_p_fenced",
              "login_role_sessions")
HALT_REASONS = ("nft_refused", "stop_failed_or_timed_out", "kill_failed", "no_qualified_target", "no_committed_rebind",
                "statement_failed_or_timed_out", "write_failed", "unreadable", "no_edge_user_configured",
                "reject_rule_absent", "public_path_not_shown_refused", "not_shown")
HALT_TYPED = (r"exit_[0-9]{1,3}", r"remaining=[0-9]{1,6}",
              r"active_state=(?:active|inactive|failed|activating|deactivating|reloading|unknown)",
              r"was_(?:enabled|enabled-runtime|disabled|static|masked|linked|indirect|generated|transient|unknown)")
TOOL_KINDS = {"refused": "refused", "failed and rolled back": "failed_and_rolled_back", "failed": "failed"}
TOOL_CLASSES = (("operator_record", r"operator record"), ("deployment_binding", r"DEPLOYMENT_ID|deployment"),
                ("service_login", r"log in|login"), ("credentials", r"credential|password"), ("latch", r"latch"),
                ("target_identity", r"target|identity"), ("timeout", r"timed out|timeout"),
                ("privileges", r"privilege|permission|denied"), ("connection", r"connect|socket"))
EXCEPTIONS = ("OperationalError", "InterfaceError", "ProgrammingError", "DatabaseError", "InsufficientPrivilege",
              "TimeoutExpired", "CalledProcessError", "PermissionError", "FileNotFoundError", "OSError",
              "ConnectionError", "ValueError", "KeyError", "RuntimeError", "JSONDecodeError")
AUTH_FIELDS = ("point", "target", "recovery_target", "database", "endpoint", "recovery_deployment", "activation_id",
               "evidence_sha256")
REBIND_CLASSES = (("authorization_unsigned", r"signature is missing"),
                  ("authorization_wrong_signer", r"not signed by the recovery operator"),
                  ("activation_deployment_reused", r"a recovery is a new deployment"),
                  ("credential_not_issued_for_recovery_deployment", r"not issued for the recovery deployment"),
                  ("credential_other_role_or_instance", r"another role or database instance"),
                  ("publication_untrusted_temporary", r"unrecognized temporary"),
                  ("publication_foreign_linked_pair", r"interrupted publication of another rebind"),
                  ("publication_previous_rebind", r"a different rebind is already in place"),
                  ("target_custody", r"custody|not served by its own cluster"),
                  ("recovery_target_unregistered", r"not registered for this database|recovery target"),
                  ("receipt_mismatch", r"restored receipt"), ("evidence_mismatch", r"evidence"),
                  ("activation_file", r"activation file"))
ERROR_CLASSES = (("v1_rebind_dry_run", r"rebind dry run did not pass"),
                 ("v1_rebind_apply", r"rebind did not apply and verify"),
                 ("v1_rebind_settle", r"rebind's unit did not end"), ("v1_latch_binding", r"V1 latch is not bound"),
                 ("v1_latch_changed", r"V1 latch changed"), ("v1_fence", r"V1 fence does not hold"),
                 ("restore_fence", r"restore fence does not hold"),
                 ("credential_rotation", r"runtime access could not be bound"),
                 ("login_restore", r"LOGIN could not be restored"),
                 ("obligations", r"outstanding obligations|financial obligations"),
                 ("registration_rebind_apply", r"registration rebind could not be written"),
                 ("registration_rebind_check", r"not authorized to carry it"),
                 ("service_health", r"did not become healthy"), ("service_stability", r"did not stay healthy"),
                 ("runtime_credentials_not_consumed", r"rotated runtime credentials"),
                 ("filestore_served", r"does not serve the FileStore|FileStore is not bound"),
                 ("registration_contract", r"registration V2 did not start"),
                 ("continuation_binding", r"not its continuation"),
                 ("qualification", r"does not qualify"), ("target_custody", r"not in root custody"),
                 ("restore_identity", r"no longer the qualified restore target"),
                 ("traffic_fence", r"traffic fence"))
GATE_STAGES = ("unsigned", "untrusted-temporary", "outstanding-obligations", "interrupted-after-v1",
               "other-deployment", "continuation", "evidence", "second-reused-authorization",
               "second-previous-rebind", "second-recovery", "second-evidence")


def _alternatives(words):
    return "(?:" + "|".join(re.escape(word) for word in words) + ")"


def _classify(text, classes):
    return next((name for name, pattern in classes if re.search(pattern, text)), "other")


def outcome_lines(text):
    """The fixed classification of one handoff log: progress reached, the halt, and every refusal or error."""
    lines = [f"progress {marker}" for marker in PROGRESS if marker in text]
    for line in text.splitlines():
        if m := re.fullmatch(r"RESTORE_HANDOFF_HALTED(_UNVERIFIED)? in phase ([a-z_-]+)(?: \(line [0-9]+\))?", line):
            phase = m[2] if m[2] in PHASES else "other"
            lines.append(f"halted{'_unverified' if m[1] else ''} phase={phase}")
        elif m := re.fullmatch(r"  NOT ESTABLISHED: ([a-z0-9_ ]+)", line):
            lines.append("not_established " + " ".join(n if n in HALT_NAMES else "other" for n in m[1].split()))
        elif m := re.fullmatch(r"  halt (step|check) ([a-z0-9_]+) (ok|failed|verified|unverified)(?: (.*))?", line):
            reason = m[4] or ""
            if reason and reason not in HALT_REASONS and not any(re.fullmatch(p, reason) for p in HALT_TYPED):
                reason = "unit" if m[2] in ("transient_unit_stop", "transient_units_ended") else "other"
            name = m[2] if m[2] in HALT_NAMES else "other"
            lines.append(f"halt {m[1]} {name} {m[3]}" + (f" {reason}" if reason else ""))
        elif m := re.fullmatch(r"(refused|failed and rolled back|failed): (.*)", line):
            lines.append(f"tool {TOOL_KINDS[m[1]]} class={_classify(m[2], TOOL_CLASSES)}")
        elif m := re.fullmatch(r"unexpected_error (\S+)", line):
            lines.append(f"tool unexpected_error {m[1] if m[1] in EXCEPTIONS else 'other'}")
        elif m := re.fullmatch(r"\[[0-9:Z]{9}\] registration rebind \((check|apply)\): (REFUSED|FAILED): (.*)", line):
            field = re.search(r"the rebind authorization names another (\S+)$", m[3])
            reason = (f"authorization_names_another_{field[1]}" if field and field[1] in AUTH_FIELDS
                      else _classify(m[3], REBIND_CLASSES))
            lines.append(f"registration rebind {m[1]} {m[2]} reason={reason}")
        elif m := re.fullmatch(r"ERROR: (.*)", line):
            lines.append(f"error class={_classify(m[1], ERROR_CLASSES)}")
    return list(dict.fromkeys(lines))[:40]


def outcome(log):
    with open(log, "rb") as stream:
        text = stream.read(1 << 20).decode("utf-8", errors="replace")
    for line in outcome_lines(text):
        print(f"ACTIVATED_HANDOFF_DIAGNOSTIC {line}")


HANDOFF_DIAGNOSTICS = (
    rf"ACTIVATED_HANDOFF_FAILED stage={_alternatives(GATE_STAGES)} line=[0-9]{{1,4}}",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC progress {_alternatives(PROGRESS)}",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC halted(?:_unverified)? phase=(?:{_alternatives(PHASES)}|other)",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC not_established (?:{_alternatives(HALT_NAMES)}|other)"
    rf"(?: (?:{_alternatives(HALT_NAMES)}|other)){{0,20}}",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC halt (?:step|check) (?:{_alternatives(HALT_NAMES)}|other) "
    rf"(?:ok|failed|verified|unverified)(?: (?:{_alternatives(HALT_REASONS)}|{'|'.join(HALT_TYPED)}|unit|other))?",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC tool {_alternatives(TOOL_KINDS.values())} "
    rf"class=(?:{_alternatives(name for name, _ in TOOL_CLASSES)}|other)",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC tool unexpected_error (?:{_alternatives(EXCEPTIONS)}|other)",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC registration rebind (?:check|apply) (?:REFUSED|FAILED) "
    rf"reason=(?:authorization_names_another_{_alternatives(AUTH_FIELDS)}|"
    rf"{_alternatives(name for name, _ in REBIND_CLASSES)}|other)",
    rf"ACTIVATED_HANDOFF_DIAGNOSTIC error class=(?:{_alternatives(name for name, _ in ERROR_CLASSES)}|other)",
)


def write_json(path, value):
    path.write_text(json.dumps(value) + "\n")


def source(vault, src, snapshot, appdir, release, revision, deployment, point, port, user, system, instance,
           database="kalillac", name="source.json"):
    """The recovery source profile: the original source cluster, or (second recovery) the cluster serving D2."""
    vault, src, snapshot = map(Path, (vault, src, snapshot))
    info = snapshot.stat()
    write_json(vault / name, {
        "deployment": deployment, "source_sha": release, "revision": revision, "pg": str(src / "pg"),
        "socket": str(src / "socket"), "database": database, "user": user, "port": int(port),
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


def authorization(fixture, point, identity, target_id, database, port, recovery_deployment, target="target",
                  suffix=""):
    """The operator's documents for one recovery: <target> is the registered target's directory in the fixture; the
    second recovery (D3) writes authorization<suffix> and its reconciliations beside the first recovery's."""
    fixture = Path(fixture)
    rr = rebind_module(fixture)
    activation = json.loads((fixture / "protected" / rr.FILES["activation"]).read_text())
    fields = {
        "point": point, "target": identity, "recovery_target": target_id, "database": database,
        "endpoint": f"{fixture}/{target}/socket:{port}", "recovery_deployment": recovery_deployment,
        "activation_id": activation["activation_id"], "evidence_sha256": activation["evidence_sha256"],
    }
    if set(fields) != set(rr.AUTH_FIELDS):
        raise RuntimeError("the reviewed signer contract changed; update the fixture to match the delivered tooling")
    document = rr.HEADER + "\n" + "".join(f"{key}={fields[key]}\n" for key in rr.AUTH_FIELDS)
    (fixture / f"authorization{suffix}").write_text(document)
    reconciliation = {
        "format": "kalillac-restore-reconciliation v1", "point": point, "database": database,
        "prepared_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "post_backup_security": "complete", "security_changed_accounts": [], "closed_accounts": [],
        "billing": {"reconciled": False, "linked_subscriptions": 0, "pending_checkouts": 0,
                    "unsettled_reservations": 0, "open_billing_cases": 0, "closures_in_progress": 0},
    }
    write_json(fixture / f"reconciliation{suffix}.json", reconciliation)
    reconciliation["billing"].update(reconciled=True, pending_checkouts=1)
    write_json(fixture / f"reconciliation-obligation{suffix}.json", reconciliation)


def names(fixture):
    rr = rebind_module(Path(fixture))
    print(rr.REBIND_NAME, rr.TEMPORARY_NAME)


def env_file(path, settings):
    path.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))


def service_settings(profile, fixture, origin, deployment, release, database, pg_port, variant=""):
    settings = {key: "true" for key in profile["FLAGS_ON"].split()}
    settings.update({key: "false" for key in profile["FLAGS_OFF"].split()})
    settings.update(item.split("=", 1) for item in profile["FLAG_VALUES"].split())
    settings.update({
        "KALILLAC_DEPLOYMENT_ID": deployment, "KALILLAC_RELEASE_SHA": release,
        "KALILLAC_SITE_ORIGIN": origin, "OPENAI_MODEL": "gpt-6-luna", "OPENAI_REASONING_EFFORT": "low",
        "KALILLAC_ACCOUNT_COOKIE_SECURE": "true", "KALILLAC_DB_HOST": f"{fixture}/target{variant}/socket",
        "KALILLAC_DB_PORT": pg_port, "KALILLAC_DB_NAME": database, "KALILLAC_DB_USER": "kalillac_app",
        "KALILLAC_MIGRATION_REGISTRATION_ROLE": "kalillac_registration",
        "KALILLAC_V1_SECURITY_SERVICE_ROLE": "kalillac_v1_service", "KALILLAC_V1_SECURITY_OPERATOR_ROLE": "kalillac_v1_operator",
        "KALILLAC_V1_SECURITY_EXECUTOR_ROLE": "kalillac_v1_executor", "KALILLAC_ADMIN_ROLE": "kalillac_admin",
        "KALILLAC_V1_SERVICE_CREDENTIALS_FILE": f"{fixture}/operator/target{variant}-service.json",
        "KALILLAC_ACCOUNT_REGISTRATION_URL": f"{origin}/account/create/confirm",
        "KALILLAC_ACCOUNT_RECOVERY_URL": f"{origin}/account/recovery/confirm",
        "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": f"{fixture}/protected/registration-keyring.json",
        "KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE": f"{fixture}/protected/registration-activation.json",
        "KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE": f"{fixture}/protected/registration-credential.json",
        "KALILLAC_EMAIL_PROVIDER": "resend", "KALILLAC_EMAIL_FROM": "fixture@example.test",
        "KALILLAC_RESEND_API_KEY": "re_fixture_never_sent",
        "KALILLAC_FILES_ROOT": f"{fixture}/served-files{variant}", "KALILLAC_OPS_STATE_DIR": f"{fixture}/metrics",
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


def runtime(fixture, appdir, venv, release, deployment, database, pg_port, app_port, tls_port, app, rec, db, edge, service,
            variant=""):
    """The disposable environment, the service unit and the edge. variant "3" (the second recovery, D3) writes only
    its own environment and unit, for target3 and served-files3, beside the first recovery's."""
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
    candidate = appdir / "candidate"
    launcher = "launch-production.py"
    argv = [f"{venv}/bin/python3", f"{venv}/bin/uvicorn", "app_fastapi_candidate:api",
            "--host", "127.0.0.1", "--port", app_port, "--workers", "1"]
    if not variant:
        active.write_text("\n".join(f"PROFILE_RELEASE={release}" if line.startswith("PROFILE_RELEASE=") else line
                                    for line in profile_text) + "\n")
        (appdir / launcher).write_text(f"import os\nos.execv({argv[0]!r}, {argv!r})\n")
    env_file(fixture / f"disposable{variant}.env", {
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
        "V1_TRANSITION_ENV_FILE": private / f"v1{variant}.env", "DEPLOYMENT_ID": deployment, "EDGE_USER": edge,
        "RECOVERY_TARGET": fixture / f"target{variant}", "RECOVERY_FILES_ROOT": fixture / f"served-files{variant}",
        "REGISTRATION_PROTECTED_DIR": fixture / "protected", "REGISTRATION_ROLE": "kalillac_registration",
        "RECOVERY_OS_USER": rec, "OPS_USER": edge, "OPS_STATE_DIR": fixture / "ops",
    })
    env_file(private / f"app{variant}.env",
             service_settings(profile, fixture, origin, deployment, release, database, pg_port, variant))
    (private / f"app{variant}.service").write_text(f"""[Service]
Type=exec
User={app}
Group={app}
WorkingDirectory={candidate}
EnvironmentFile={private}/app{variant}.env
Environment=PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
LoadCredential=kalillac_db_password:{private}/app-password
LoadCredential=kalillac_registration_db_password:{private}/registration-password
ExecStart={argv[0]} {appdir}/{launcher}
NoNewPrivileges=yes
TimeoutStartSec=30s
TimeoutStopSec=15s
""")
    if variant:
        return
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


def _loader_class(line, units):
    """A fixed classification of one line of the packaged loader command's output; the line itself is never printed."""
    for name, unit in units.items():
        if line == unit:
            return name
    if not line.strip():
        return "blank"
    if line.startswith("ACTIVATED_") or re.fullmatch(r"(stage|line|exit)=\S*", line):
        return "fixture-diagnostic"
    if line.startswith("ERROR: "):
        return "guard-error"
    if re.match(r"\[\d\d:\d\d:\d\dZ\] ", line):
        return "guard-log"
    if re.fullmatch(r"kalillac-deploytest-[a-z0-9-]+\.(service|timer)", line):
        return "fixture-unit"
    if re.fullmatch(r"[A-Za-z0-9@_.:\\-]+\.(service|timer|socket|mount|path|target)", line):
        return "other-unit"
    return "unrecognized"


def loaders(stdout, stderr, status, expected, d3, d2, decoy, edge):
    """The packaged runtime_credential_loaders, from its stdout, stderr and status kept apart: exactly the expected
    fixture units (each once), an empty stderr and status 0. Prints one sanitized verdict line; exits 1 otherwise."""
    units = {"d3": d3, "d2": d2, "decoy": decoy, "edge": edge}
    out = Path(stdout).read_text(errors="replace").splitlines()
    err = Path(stderr).read_text(errors="replace").splitlines()
    classes = sorted(_loader_class(line, units) for line in out)
    want = sorted(expected.split(","))
    unexpected = sorted({c for c in classes if c not in want} | ({"duplicate"} if len(set(out)) != len(out) else set()))
    ok = status == "0" and classes == want and not err and not unexpected
    print(f"ACTIVATED_CREDENTIAL_LOADERS expected={','.join(want)} exit={int(status)} count={len(out)} "
          f"units={','.join(classes) or 'none'} unexpected={','.join(unexpected) or 'none'} stderr_lines={len(err)} "
          f"stderr={','.join(sorted({_loader_class(line, units) for line in err})) or 'none'} "
          f"verdict={'pass' if ok else 'fail'}")
    sys.exit(0 if ok else 1)


def residue(ident, d3, d2, decoy, edge, credentials, *unit_dirs):
    """Every entry beneath the packaged guard's own UNIT_DIRS (unit files, drop-in directories and files, symlinks):
    of this fixture's units only D3's unit (and drop-ins) and the edge's, none of D2's or the decoy's, no symlink, and
    no file but D3's naming a runtime credential file (comma-separated). Prints one sanitized verdict line: counts
    and fixture identities only, never a path or a file's contents."""
    prefix = f"kalillac-deploytest-{ident}"
    needles = [path.encode() for path in credentials.split(",")]
    identity = {d3: "d3", d2: "d2", decoy: "decoy", edge: "edge"}
    fixture, symlinks, referencing, missing = {}, 0, set(), 0
    for root in unit_dirs:
        if not os.path.isdir(root):
            missing += 1
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            parent = os.path.basename(dirpath)
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                unit = parent[:-2] if parent.endswith(".d") else (name[:-2] if name.endswith(".d") else name)
                kind = ("symlink" if os.path.islink(path) else "dropin" if parent.endswith(".d") or name.endswith(".d")
                        else "unit")
                owner = identity.get(unit, "fixture-other" if unit.startswith(prefix) else "system")
                if owner != "system":
                    fixture.setdefault(owner, set()).add(kind)
                    symlinks += kind == "symlink"
                if os.path.isfile(path):
                    try:
                        data = Path(path).read_bytes()
                    except OSError:
                        referencing.add("unreadable")
                        continue
                    if any(needle in data for needle in needles):
                        referencing.add(owner)
    ok = (set(fixture) - {"edge"} == {"d3"} and "unit" in fixture["d3"] and fixture["d3"] <= {"unit", "dropin"}
          and symlinks == 0 and referencing == {"d3"})
    entries = ";".join(k + ":" + ",".join(sorted(v)) for k, v in sorted(fixture.items())) or "none"
    print(f"ACTIVATED_CREDENTIAL_UNIT_RESIDUE dirs={len(unit_dirs)} missing_dirs={missing} fixture_entries={entries} "
          f"fixture_symlinks={symlinks} credential_references={','.join(sorted(referencing)) or 'none'} "
          f"verdict={'pass' if ok else 'fail'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    commands = {"source": source, "authorization": authorization, "runtime": runtime, "names": names,
                "legacy": legacy, "ancestry": ancestry, "access": access, "imports": imports, "diagnose": diagnose,
                "outcome": outcome, "loaders": loaders, "residue": residue}
    commands[sys.argv[1]](*sys.argv[2:])
