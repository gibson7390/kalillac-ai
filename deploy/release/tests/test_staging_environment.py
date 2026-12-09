"""The staging environment kind: production's safeguards, nothing of production's.

lib.sh's REAL staging functions, extracted and run in bash with systemd replaced by a recorder. A staging
environment is accepted only with its own service, files, secrets, database, deployment, public origin and server,
and with every production safeguard required (no traffic fence, isolation or encryption check is skipped).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
LIB = (HERE / "lib.sh").read_text(encoding="utf-8")


def _function(name):
    start = LIB.index(f"\n{name}() {{") + 1
    return LIB[start:LIB.index("\n}\n", start) + 3]


def _one_line(name):
    return re.search(rf"^{name}\(\) \{{.*\}}$", LIB, re.M).group(0) + "\n"


CONSTANTS = "".join(re.search(rf"^readonly {name}=.*$", LIB, re.M).group(0) + "\n"
                    for name in ("PRODUCTION_SERVICE", "STAGING_SERVICE_RE", "STAGING_FILES", "PRODUCTION_HOSTS_RE"))

VALID = {
    "ENVIRONMENT_KIND": "staging",
    "SERVICE": "kalillac-rehearsal-app.service",
    "APP_PREFLIGHT": "import",
    "DB_CHECK": "psql-peer",
    "EDGE_USER": "www-data",
    "PUBLIC_BASE": "https://rehearsal.example.net",
    "DB_NAME": "kalillac_rehearsal",
    "DEPLOYMENT_ID": "rehearsal-1",
    "RELEASE_PARENT": "/srv/kalillac-rehearsal/releases",
    "ROLLBACK_PARENT": "/srv/kalillac-rehearsal/rollback",
    "VENV": "/srv/kalillac-rehearsal/venv",
    "WEBROOT": "/srv/kalillac-rehearsal/www",
    "OPS_STATE_DIR": "/srv/kalillac-rehearsal/ops",
    "BACKUP_FILES_ROOT": "/srv/kalillac-rehearsal/files",
    "REHEARSAL_RECEIPT": "/srv/kalillac-rehearsal/rollback/rehearsal-receipt",
    "RECOVERY_COLLECTION": "/srv/kalillac-rehearsal/recovery",
    "BACKUP_RO_MOUNT": "/srv/kalillac-rehearsal/files-ro",
    "RECOVERY_IDENTITY": "/etc/kalillac-rehearsal/recovery/identity",
    "RECOVERY_CUSTODY": "/etc/kalillac-rehearsal/recovery/custody.json",
    "RECOVERY_ALLOWED_SIGNERS": "/etc/kalillac-rehearsal/recovery/allowed_signers",
    "RECOVERY_OPERATOR_SIGNERS": "/etc/kalillac-rehearsal/recovery/operator_signers",
    "BACKUP_SOURCE_PROFILE": "/etc/kalillac-rehearsal/recovery/source.json",
    "BACKUP_RECIPIENTS": "/etc/kalillac-rehearsal/recovery/recipients",
    "BACKUP_SIGNING_KEY": "/etc/kalillac-rehearsal/recovery/signing_key",
    "BACKUP_ATTESTATION_KEY": "/etc/kalillac-rehearsal/recovery/attestation_key",
    "EDGE_ACCESS_CREDENTIAL": "/etc/kalillac-rehearsal/private/access-service-token",
    "RECOVERY_TARGET": "",                 # optional keys are set, empty, by load_conf
    "RECOVERY_FILES_ROOT": "",
    "REGISTRATION_PROTECTED_DIR": "/srv/kalillac-rehearsal/protected",
    "MIGRATION_ENV_FILE": "/etc/kalillac-rehearsal/migration.env",
    "V1_TRANSITION_ENV_FILE": "/etc/kalillac-rehearsal/v1-transition.env",
    "RUNTIME_CREDENTIALS": "kalillac_app:/etc/kalillac-rehearsal/private/app kalillac_worker:/etc/kalillac-rehearsal/private/worker",
}


def _run(settings, load_state="not-found", systemctl_rc=0):
    # The recorder writes to fd 3 (stderr): the function under test discards systemctl's own stderr.
    lines = ["set -Eeuo pipefail", "exec 3>&2", "die() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 1; }",
             "log() { :; }",
             f"systemctl() {{ echo \"systemctl $*\" >&3; [[ {systemctl_rc} == 0 ]] || return {systemctl_rc}; "
             f"echo {load_state}; }}"]
    script = "\n".join(lines) + "\n" + CONSTANTS + _one_line("strict_environment")
    script += _function("staging_environment_ok") + _function("staging_host_isolated")
    for key, value in settings.items():
        script += f"{key}='{value}'\n"
    script += "staging_environment_ok\necho STAGING_OK\n"
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout, done.stderr


pytestmark = pytest.mark.skipif(BASH is None, reason="bash")


def test_a_complete_staging_environment_is_accepted_after_asking_systemd_about_production():
    code, out, err = _run(VALID)
    assert code == 0 and out.strip() == "STAGING_OK", err
    assert "systemctl show -p LoadState --value -- kalillac-ai-fastapi-staging.service" in err


REFUSED = {
    "production-service": ({"SERVICE": "kalillac-ai-fastapi-staging.service"}, "its own kalillac-rehearsal-* service"),
    "test-service": ({"SERVICE": "kalillac-deploytest-x.service"}, "its own kalillac-rehearsal-* service"),
    "skipped-preflight": ({"APP_PREFLIGHT": "skip"}, "APP_PREFLIGHT=import"),
    "no-database-check": ({"DB_CHECK": "none"}, "DB_CHECK=psql-peer"),
    "no-edge-user": ({"EDGE_USER": ""}, "the traffic fence is never skipped"),
    "production-origin": ({"PUBLIC_BASE": "https://kalillac.ai"}, "must not be a production host"),
    "production-www-origin": ({"PUBLIC_BASE": "https://www.kalillac.ai"}, "must not be a production host"),
    "former-production-origin": ({"PUBLIC_BASE": "https://kalillac" + ".com"}, "must not be a production host"),
    "plain-http": ({"PUBLIC_BASE": "http://rehearsal.example.net"}, "PUBLIC_BASE=https://"),
    "origin-with-path": ({"PUBLIC_BASE": "https://rehearsal.example.net/app"}, "PUBLIC_BASE=https://"),
    "production-database": ({"DB_NAME": "kalillac"}, "kalillac_rehearsal* database"),
    "production-deployment": ({"DEPLOYMENT_ID": "prod-1"}, "rehearsal-* identifier"),
    "production-releases": ({"RELEASE_PARENT": "/opt"}, "RELEASE_PARENT must lie under"),
    "production-webroot": ({"WEBROOT": "/var/www/kalillac"}, "WEBROOT must lie under"),
    "production-registration-directory": ({"REGISTRATION_PROTECTED_DIR": "/srv/kalillac/protected"},
                                          "REGISTRATION_PROTECTED_DIR must lie under"),
    "escaping-path": ({"VENV": "/srv/kalillac-rehearsal/../../opt/venv"}, "VENV must lie under"),
    "shared-ops-state": ({"OPS_STATE_DIR": "/var/lib/kalillac-ops"}, "OPS_STATE_DIR must lie under"),
    "shared-backup-files": ({"BACKUP_FILES_ROOT": "/var/lib/kalillac/files"}, "BACKUP_FILES_ROOT must lie under"),
    "shared-receipt": ({"REHEARSAL_RECEIPT": "/root/rehearsal-receipt"}, "REHEARSAL_RECEIPT must lie under"),
    "shared-migration-settings": ({"MIGRATION_ENV_FILE": "/etc/kalillac/migration.env"}, "MIGRATION_ENV_FILE"),
    "shared-transition-settings": ({"V1_TRANSITION_ENV_FILE": "/etc/kalillac/v1.env"}, "V1_TRANSITION_ENV_FILE"),
    "shared-recovery-collection": ({"RECOVERY_COLLECTION": "/var/lib/kalillac-recovery"}, "RECOVERY_COLLECTION must lie under"),
    "shared-backup-mount": ({"BACKUP_RO_MOUNT": "/mnt/kalillac-files-ro"}, "BACKUP_RO_MOUNT must lie under"),
    "production-recovery-identity": ({"RECOVERY_IDENTITY": "/etc/kalillac/recovery/identity"}, "RECOVERY_IDENTITY must lie under"),
    "production-recovery-custody": ({"RECOVERY_CUSTODY": "/etc/kalillac/recovery/custody.json"}, "RECOVERY_CUSTODY"),
    "production-recovery-signers": ({"RECOVERY_ALLOWED_SIGNERS": "/etc/kalillac/allowed_signers"}, "RECOVERY_ALLOWED_SIGNERS"),
    "production-operator-signers": ({"RECOVERY_OPERATOR_SIGNERS": "/etc/kalillac/operators"}, "RECOVERY_OPERATOR_SIGNERS"),
    "production-backup-source": ({"BACKUP_SOURCE_PROFILE": "/root/source.json"}, "BACKUP_SOURCE_PROFILE"),
    "production-backup-recipients": ({"BACKUP_RECIPIENTS": "/etc/kalillac/recipients"}, "BACKUP_RECIPIENTS"),
    "production-backup-signing-key": ({"BACKUP_SIGNING_KEY": "/etc/kalillac/signing_key"}, "BACKUP_SIGNING_KEY"),
    "production-attestation-key": ({"BACKUP_ATTESTATION_KEY": "/etc/kalillac/attestation"}, "BACKUP_ATTESTATION_KEY"),
    "no-access-credential": ({"EDGE_ACCESS_CREDENTIAL": ""}, "the public checks never use a bypass"),
    "shared-access-credential": ({"EDGE_ACCESS_CREDENTIAL": "/etc/kalillac/access"}, "EDGE_ACCESS_CREDENTIAL must lie under"),
    "shared-credential": ({"RUNTIME_CREDENTIALS": "kalillac_app:/etc/kalillac/private/app"}, "RUNTIME_CREDENTIALS"),
    # The launcher acts after the staging guard's financial admission: it may add no billable credential.
    "launcher-brave-key": ({"LAUNCHER_ENV_VARS": "BRAVE_API_KEY"}, "on staging every credential comes from the unit"),
    "launcher-tavily-key": ({"LAUNCHER_ENV_VARS": "SOME_NAME TAVILY_API_KEY"}, "may not contain TAVILY_API_KEY"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_staging_refuses_anything_of_production_or_any_skipped_safeguard(case):
    change, message = REFUSED[case]
    code, out, err = _run({**VALID, **change})
    assert code != 0 and "STAGING_OK" not in out
    assert message in err, err


@pytest.mark.parametrize("state, rc, message", [
    ("loaded", 0, "is loaded on this host"),
    ("masked", 0, "is masked on this host"),
    ("not-found", 1, "cannot ask systemd"),
])
def test_staging_refuses_a_server_where_production_is_installed_or_unknowable(state, rc, message):
    code, out, err = _run(VALID, load_state=state, systemctl_rc=rc)
    assert code != 0 and "STAGING_OK" not in out
    assert message in err, err


def test_staging_requires_every_production_safeguard():
    # Wherever a disposable test environment may go without a safeguard, staging is held to production's rule.
    assert "strict_environment() { [[ $ENVIRONMENT_KIND == production || $ENVIRONMENT_KIND == staging ]]; }" in LIB
    for name in ("traffic_fence_ready", "verify_process_isolation", "verify_volume_encryption"):
        body = _function(name)
        assert "strict_environment" in body, name
        assert "ENVIRONMENT_KIND != production" not in body and "ENVIRONMENT_KIND == production" not in body, name
    assert LIB.count("ENVIRONMENT_KIND != production") == 0 and LIB.count("ENVIRONMENT_KIND == production") == 2   # strict_environment and production.env


def test_only_kalillac_deploy_env_selects_staging_and_production_env_stays_production():
    body = _function("load_all_conf")
    staging = body.index('if [[ -n ${KALILLAC_DEPLOY_ENV:-} && $ENVIRONMENT_KIND == staging ]]; then')
    test = body.index("elif [[ -n ${KALILLAC_DEPLOY_ENV:-} ]]; then")
    production = body.index('[[ $ENVIRONMENT_KIND == production && $SERVICE == "$PRODUCTION_SERVICE" ]]')
    assert staging < body.index("staging_environment_ok") < test < production


def test_a_staging_environment_with_an_empty_edge_user_is_refused_by_the_fence_preflight_too():
    script = ("set -Eeuo pipefail\ndie() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 1; }\nlog() { echo \"LOG $*\"; }\n"
              + _one_line("strict_environment") + _function("traffic_fence_ready")
              + "ENVIRONMENT_KIND=staging EDGE_USER='' ENV_FILE=/srv/x/staging.env\ntraffic_fence_ready\necho READY\n")
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode != 0 and "READY" not in done.stdout and "SKIPPED" not in done.stdout
    assert "EDGE_USER" in done.stderr



# ---------------------------------------------------------------- the staging guard drop-in and env_check
def _env_check_args(settings):
    """lib.sh's REAL env_check and reviewed_pre_set, with envcheck.py replaced by a recorder of its arguments."""
    script = ("set -Eeuo pipefail\nexec 3>&2\ndie() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 1; }\nlog() { :; }\n"
              "fakepy() { printf '<%s>\\n' \"$@\" >&3; echo ENV_CHECK_OK; }\n" + CONSTANTS
              + _function("reviewed_pre_set") + _function("env_check")
              + "VENV_PYTHON=fakepy KD_DIR=/kd FLAGS_OFF= FLAGS_ON= FLAG_VALUES= OPENAI_MODEL_ALLOWED=m "
                "LAUNCHER_ENV_VARS=\n")
    for key, value in settings.items():
        script += f"{key}='{value}'\n"
    script += "env_check 4242\n"
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    args = re.findall(r"^<(.*)>$", done.stderr, re.M)
    return args[args.index("--reviewed-pre") + 1]


STAGING = {"ENVIRONMENT_KIND": "staging", "SERVICE": "kalillac-rehearsal-app.service", "STAGING_ENV_VALIDATED": "1"}


@pytest.mark.skipif(BASH is None, reason="bash")
def test_env_check_admits_the_guard_commands_only_in_the_validated_staging_environment():
    assert _env_check_args(STAGING) == "staging-guards"
    assert _env_check_args({"ENVIRONMENT_KIND": "production", "SERVICE": "kalillac-ai-fastapi-staging.service",
                            "STAGING_ENV_VALIDATED": "1"}) == ""
    assert _env_check_args({**STAGING, "STAGING_ENV_VALIDATED": "0"}) == ""          # kind not validated
    assert _env_check_args({**STAGING, "SERVICE": "kalillac-ai-fastapi-staging.service"}) == ""
    assert _env_check_args({**STAGING, "ENVIRONMENT_KIND": "disposable-test",
                            "SERVICE": "kalillac-deploytest-a.service"}) == ""


def test_the_staging_kind_is_marked_validated_only_after_staging_environment_ok():
    body = _function("load_all_conf")
    assert body.index("STAGING_ENV_VALIDATED=0") < body.index("staging_environment_ok") \
        < body.index("STAGING_ENV_VALIDATED=1")


def test_every_tooling_script_validates_the_next_start_through_env_check_only():
    """window.sh, reconfigure.sh, rollback.sh, backup-window.sh, activate.sh and check.sh reach envcheck.py only
    through lib.sh's env_check (directly or by identify_live, rollback_to_previous, write_activation_state), so the
    staging admission applies to all of them; restore-handoff.sh never composes the next start (its start is
    guarded by the drop-in itself)."""
    calls = [line for script in HERE.glob("*.sh") for line in script.read_text(encoding="utf-8").splitlines()
             if "envcheck.py" in line and not line.lstrip().startswith("#")]
    assert len([c for c in calls if '"$KD_DIR/envcheck.py"' in c]) == 1 and "--reviewed-pre" in \
        next(c for c in calls if '"$KD_DIR/envcheck.py"' in c)
    assert not any("python" in c for c in calls if '"$KD_DIR/envcheck.py"' not in c)
    for name in ("window.sh", "reconfigure.sh"):
        text = (HERE / name).read_text(encoding="utf-8")
        assert "env_check " in text or "identify_live " in text
    assert "env_check" not in (HERE / "restore-handoff.sh").read_text(encoding="utf-8")
