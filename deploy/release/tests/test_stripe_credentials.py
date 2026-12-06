"""C3: Stripe's secrets reach the service only as systemd credentials, and the tooling never reads them.

reconfigure.sh's REAL stripe_credentials_ready, extracted and run in bash over real files, with `stat` replaced so
ownership can be stated on any test host.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
RECONFIGURE = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
SECRET = "sk_" + "live_NEVER_PRINTED_0123456789"

pytestmark = pytest.mark.skipif(BASH is None, reason="bash")


def _function(source, name):
    start = source.index(f"\n{name}() {{") + 1
    return source[start:source.index("\n}\n", start) + 3]


LIB = (HERE / "lib.sh").read_text(encoding="utf-8")
# credential_probe.py stand-in: records its arguments; by default the typed view agrees with the unit's entries.
PROBE_STUB = r"""
credential_probe() {
    echo "credential_probe $*" >>"$T/probe-calls"
    if [[ -n ${KD_PROBE_FAIL:-} ]]; then printf 'detail\nCREDENTIAL_REFUSED: %s\n' "$KD_PROBE_FAIL"; return 1; fi
    case $1 in
        stripe-unit) if [[ -n ${KD_TYPED:-} ]]; then printf '%b\n' "$KD_TYPED"
                     else printf 'stripe_secret_key:%s\nstripe_webhook_secret:%s\n' "$T/key" "$T/hook"; fi ;;
        stripe-process) echo "STRIPE_CREDENTIALS_CONSUMED unit=$2 pid=$3 mode=$5" ;;
    esac
}
"""


def _script(tmp_path, owners, body):
    stat_cases = "".join(f'        */{name}) echo "{owner}" ;;\n' for name, owner in (owners or {}).items())
    return ("set -Eeuo pipefail\nT=$KD_T\ncommand -v cygpath >/dev/null && T=$(cygpath -u \"$T\")\n"
            "log() { echo \"LOG $*\"; }\nSERVICE=kalillac.service\n"
            "ENVIRONMENT_KIND=${KD_KIND:-production}\nROLLBACK_PARENT=$T\n: >\"$T/probe-calls\"\n"
            f"stat() {{\n    case \"${{@: -1}}\" in\n{stat_cases}        *) echo \"root 600\" ;;\n    esac\n}}\n"
            + re.search(r"^strict_environment\(\) \{.*\}$", LIB, re.M).group(0) + "\n" + PROBE_STUB
            + re.search(r"^readonly STRIPE_CREDENTIALS=.*$", RECONFIGURE, re.M).group(0) + "\n"
            + re.search(r"^STRIPE_CONFIRMATION=.*$", RECONFIGURE, re.M).group(0) + "\n"
            + "".join(_function(RECONFIGURE, name) for name in ("stripe_expected_mode", "stripe_credentials_ready",
                                                                "stripe_process_ready"))
            + body)


def _bash(tmp_path, script, env):
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "KD_T": str(tmp_path), **env})
    assert done.returncode == 0, done.stderr
    assert SECRET not in done.stdout + done.stderr
    return done.stdout


def _run(tmp_path, entries, files=None, owners=None, envfiles=None, **env):
    """entries: SERVICE_CONTEXT LoadCredential/EnvironmentFile values naming files under tmp_path as $T/<name>."""
    for name, content in {**(files or {}), **(envfiles or {})}.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return _bash(tmp_path, _script(tmp_path, owners, "SERVICE_CONTEXT=(-p User=kalillac "
                                   + " ".join(f'-p "{e}"' for e in entries) + ")\n"
                                   + "if stripe_credentials_ready; then echo READY; else echo REFUSED; fi\n"), env)


KEY, HOOK = "LoadCredential=stripe_secret_key:$T/key", "LoadCredential=stripe_webhook_secret:$T/hook"
FILES = {"key": SECRET, "hook": "whsec_" + "NEVER_PRINTED"}


def test_both_secrets_as_root_only_credentials_are_ready(tmp_path):
    out = _run(tmp_path, [KEY, HOOK, "EnvironmentFile=$T/app.env", "EnvironmentFile=-$T/absent.env"], FILES,
               envfiles={"app.env": "KALILLAC_STRIPE_MODE=live\nKALILLAC_STRIPE_PRICE_ID=price_1\n"})
    assert out.splitlines()[-1] == "READY"
    assert "loaded from root-only files (not read)" in out


def test_read_only_root_files_are_accepted(tmp_path):
    assert _run(tmp_path, [KEY, HOOK], FILES, owners={"key": "root 400", "hook": "root 400"}).endswith("READY\n")


@pytest.mark.parametrize("entries, files, owners, envfiles, named", [
    ([KEY], FILES, {}, {}, "stripe_webhook_secret: kalillac.service loads it 0 times"),
    ([HOOK], FILES, {}, {}, "stripe_secret_key: kalillac.service loads it 0 times"),
    ([KEY, KEY, HOOK], FILES, {}, {}, "stripe_secret_key: kalillac.service loads it 2 times"),
    ([KEY, HOOK], {"key": "", "hook": "whsec_x"}, {}, {}, "is not a non-empty regular file"),
    (["LoadCredential=stripe_secret_key:$T/missing", HOOK], {"hook": "whsec_x"}, {}, {}, "is not a non-empty"),
    ([KEY, HOOK], FILES, {"key": "kalillac 600"}, {}, "must be owned by root with mode 600 or 400"),
    ([KEY, HOOK], FILES, {"hook": "root 644"}, {}, "must be owned by root with mode 600 or 400"),
    ([KEY, HOOK, "EnvironmentFile=$T/app.env"], FILES, {}, {"app.env": f"KALILLAC_STRIPE_SECRET_KEY={SECRET}\n"},
     "Stripe's secrets are systemd credentials only"),
    ([KEY, HOOK, "EnvironmentFile=-$T/app.env"], FILES, {},
     {"app.env": "  export KALILLAC_STRIPE_WEBHOOK_SECRET = whsec_x\n"}, "Stripe's secrets are systemd credentials only"),
], ids=["no-webhook-secret", "no-secret-key", "secret-key-twice", "empty-file", "missing-file", "not-root",
        "readable-by-others", "secret-in-environment", "webhook-secret-in-optional-environment"])
def test_billing_is_refused_without_stripes_secrets_as_root_only_credentials(tmp_path, entries, files, owners,
                                                                              envfiles, named):
    out = _run(tmp_path, entries, files, owners, envfiles)
    assert out.splitlines()[-1] == "REFUSED"
    assert named in out, out


def test_a_symlinked_credential_is_refused(tmp_path):
    (tmp_path / "real").write_text(SECRET, encoding="utf-8")
    try:
        (tmp_path / "key").symlink_to(tmp_path / "real")
    except OSError:
        pytest.skip("symbolic links are not available")
    out = _run(tmp_path, [KEY, HOOK], {"hook": "whsec_x"})
    assert out.splitlines()[-1] == "REFUSED" and "is not a non-empty regular file" in out


def test_billing_profiles_name_no_stripe_secret_and_reconfigure_requires_the_credentials():
    c3 = (HERE / "profiles" / "C3-billing.env.template").read_text(encoding="utf-8")
    changes = re.search(r"^PROFILE_CHANGES=(.*)$", c3, re.M).group(1).split()
    assert "KALILLAC_STRIPE_SECRET_KEY" not in changes and "KALILLAC_STRIPE_WEBHOOK_SECRET" not in changes
    assert {"KALILLAC_STRIPE_MODE", "KALILLAC_STRIPE_PRICE_ID"} <= set(changes)
    assert "LoadCredential=stripe_secret_key:" in c3 and "LoadCredential=stripe_webhook_secret:" in c3
    for name in os.listdir(HERE / "profiles"):
        profile = (HERE / "profiles" / name).read_text(encoding="utf-8")
        listed = re.search(r"^PROFILE_CHANGES=(.*)$", profile, re.M)
        assert not listed or not {"KALILLAC_STRIPE_SECRET_KEY", "KALILLAC_STRIPE_WEBHOOK_SECRET"} & set(
            listed.group(1).split()), name
    # The gate runs on the service's own context, for every profile with billing on, before anything changes.
    gate = RECONFIGURE.index('stripe_credentials_ready || die "billing requires Stripe')
    assert RECONFIGURE.index('service_context || die "the service\'s execution context could not be read"') < gate
    assert gate < RECONFIGURE.index('echo "READY_TO_RECONFIGURE $PROFILE_NAME"')   # `check` stops there
    assert RECONFIGURE[gate - 120:gate].count("if is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then") == 1


# --- the typed effective configuration, staging's test-mode confirmation, and the restarted process ----------------

def test_the_typed_effective_configuration_is_read_in_strict_environments(tmp_path):
    out = _run(tmp_path, [KEY, HOOK], FILES)
    assert out.splitlines()[-1] == "READY" and "typed, no competing source" in out
    assert (tmp_path / "probe-calls").read_text().splitlines() == ["credential_probe stripe-unit kalillac.service"]


@pytest.mark.parametrize("env, named", [
    ({"KD_PROBE_FAIL": "kalillac.service sets KALILLAC_STRIPE_SECRET_KEY: an environment fallback"},
     "an environment fallback"),
    ({"KD_PROBE_FAIL": "kalillac.service has 1 competing source(s) for stripe_webhook_secret"}, "competing source"),
    ({"KD_TYPED": "stripe_secret_key:/etc/other/key\nstripe_webhook_secret:/etc/other/hook"}, "names other files"),
], ids=["environment-fallback", "competing-source", "another-effective-file"])
def test_a_typed_refusal_or_another_effective_file_refuses_billing(tmp_path, env, named):
    out = _run(tmp_path, [KEY, HOOK], FILES, **env)
    assert out.splitlines()[-1] == "REFUSED" and named in out, out


def test_a_disposable_environment_does_not_read_the_typed_configuration(tmp_path):
    assert _run(tmp_path, [KEY, HOOK], FILES, KD_KIND="disposable-test").endswith("READY\n")
    assert (tmp_path / "probe-calls").read_text() == ""


def test_staging_billing_requires_stripes_test_mode_confirmation_root_only(tmp_path):
    out = _run(tmp_path, [KEY, HOOK], FILES, KD_KIND="staging")
    assert out.splitlines()[-1] == "REFUSED" and "stripe-test-mode.json (stripe_probes.py evidence, root 600)" in out
    (tmp_path / "stripe-test-mode.json").write_text("{}", encoding="utf-8")
    assert _run(tmp_path, [KEY, HOOK], FILES, KD_KIND="staging").endswith("READY\n")
    out = _run(tmp_path, [KEY, HOOK], FILES, {"stripe-test-mode.json": "kalillac 600"}, KD_KIND="staging")
    assert out.splitlines()[-1] == "REFUSED"


def _process(tmp_path, **env):
    return _bash(tmp_path, _script(tmp_path, {}, "if stripe_process_ready 4242; then echo READY; else echo REFUSED; fi\n"),
                 env)


def test_the_restarted_process_is_checked_live_in_production_and_confirmed_test_on_staging(tmp_path):
    out = _process(tmp_path)
    assert out.splitlines()[-1] == "READY" and "STRIPE_CREDENTIALS_CONSUMED unit=kalillac.service pid=4242 mode=live" in out
    assert (tmp_path / "probe-calls").read_text().splitlines() == [
        "credential_probe stripe-process kalillac.service 4242 --expect-mode live"]
    out = _process(tmp_path, KD_KIND="staging")
    assert out.splitlines()[-1] == "READY"
    call = (tmp_path / "probe-calls").read_text().splitlines()
    assert len(call) == 1 and call[0].startswith("credential_probe stripe-process kalillac.service 4242 --expect-mode test "
                                                  "--confirmation ") and call[0].endswith("/stripe-test-mode.json")


def test_a_refused_process_check_stops_before_exposure(tmp_path):
    out = _process(tmp_path, KD_KIND="staging", KD_PROBE_FAIL="the confirmation is for another key")
    assert out.splitlines()[-1] == "REFUSED" and "CREDENTIAL_REFUSED: the confirmation is for another key" in out
    assert "SKIPPED" in _process(tmp_path, KD_KIND="disposable-test")


def test_the_process_check_runs_fenced_after_the_fence_proof_and_before_the_billing_authority():
    proof = RECONFIGURE.index('traffic_fence_proven running || die')
    check = RECONFIGURE.index('stripe_process_ready "$NEW_PID" || die')
    assert proof < check < RECONFIGURE.index("record_billing_authority || die") < RECONFIGURE.index("PHASE=exposed\n")
    assert check < RECONFIGURE.index("traffic_fence_off || die")


# --- the Resend key (C2 and later): root-only EnvironmentFile lines only, checked typed ----------------------------

def test_a_profile_with_recovery_requires_the_resend_key_in_root_only_environment_files_only():
    gate = RECONFIGURE.index('resend_key_protected || die "account recovery requires the Resend key')
    assert RECONFIGURE.index('service_context || die "the service\'s execution context could not be read"') < gate
    assert gate < RECONFIGURE.index('echo "READY_TO_RECONFIGURE $PROFILE_NAME"')
    assert 'if is_on PROFILE_POLICY_ "$RECOVERY_FLAG" && strict_environment; then' in RECONFIGURE[gate - 120:gate]
    assert 'credential_probe env-secret "$SERVICE" KALILLAC_RESEND_API_KEY' in _function(RECONFIGURE,
                                                                                         "resend_key_protected")
