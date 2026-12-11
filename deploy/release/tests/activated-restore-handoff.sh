#!/usr/bin/env bash
# Hosted acceptance gate for an activated restore fixture prepared on this runner.
# The fixture provider must restore an actual C2R point and establish independent
# recovery-target custody, runtime credentials, a real app unit and a local TLS edge.
# Do not substitute the socket-only SQL fixture from registration-rebind-rehearsal.py.
set -euo pipefail
umask 077
export LC_ALL=C
[[ $EUID == 0 && ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $# == 3 ]]
fixture=$(realpath -e -- "$1")
[[ $fixture =~ ^/run/kalillac-activated-handoff\.[A-Za-z0-9]+$ && $fixture == "$1" ]]
[[ $2 =~ ^[a-f0-9]{40}$ && $3 =~ ^[a-f0-9]{40}$ ]]
[[ $(stat -c '%u:%g' -- "$fixture") == 0:0 && $(ps -p 1 -o comm=) == systemd ]]
case $(stat -c '%a' -- "$fixture") in 711|755) ;; *) exit 2 ;; esac
config=$fixture/disposable.env
package=$fixture/package
[[ -f $config && ! -L $config && $(stat -c '%u:%a' -- "$config") == 0:600 ]]
[[ -d $package && ! -L $package ]]
(cd "$package" && sha256sum --check --strict --quiet SHA256SUMS)
grep -qx "release_commit=$2" "$package/PACKAGE.txt"
grep -qx "tooling_commit=$3" "$package/PACKAGE.txt"
grep -qx 'ENVIRONMENT_KIND=disposable-test' "$config"

setting() { sed -n "s/^$1=//p" "$config"; }
service=$(setting SERVICE)
edge_user=$(setting EDGE_USER)
target=$(setting RECOVERY_TARGET)
database=$(setting DB_NAME)
db_user=$(setting DB_OS_USER)
protected=$(setting REGISTRATION_PROTECTED_DIR)
local_base=http://$(setting LISTEN_HOST):$(setting LISTEN_PORT)
public_base=$(setting PUBLIC_BASE)
[[ $service =~ ^kalillac-deploytest-[a-z0-9-]+\.service$ && $edge_user =~ ^[a-z_][a-z0-9_-]+$ && $edge_user != root ]]
[[ $target == "$fixture/target" && $protected == "$fixture/protected" && $database =~ ^kalillac_dr_[a-f0-9]{16}$ ]]
[[ $db_user =~ ^[a-z_][a-z0-9_-]+$ && $db_user != root ]]
[[ $local_base =~ ^http://127\.0\.0\.1:[0-9]{4,5}$ && $public_base =~ ^https://127\.0\.0\.1:[0-9]{4,5}$ ]]
[[ -s $fixture/edge-ca.pem && -s $fixture/reconciliation.json && -s $fixture/authorization.sig &&
   -s $fixture/reconciliation-obligation.json && -s $fixture/reconciliation-obligation.json.sig ]]
read -r point <"$fixture/point"
[[ $point =~ ^[a-f0-9]{32}$ ]]
if systemctl is-active --quiet "$service"; then exit 2; fi
edge_unit=${service%.service}-nginx.service
systemctl is-active --quiet "$edge_unit"
edge_pid=$(systemctl show --property=MainPID --value "$edge_unit")
[[ $(basename -- "$(readlink -f "/proc/$edge_pid/exe")") == nginx ]]

port=$(python3 -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$target/.kalillac-dr-target.json")
[[ $port =~ ^[0-9]{4,5}$ && $port != 5432 ]]
query() {
    runuser -u "$db_user" -- psql -h "$target/socket" -p "$port" -XAtw -v ON_ERROR_STOP=1 -d "$database" -c "$1"
}
receipt() { query 'SELECT row_to_json(r) FROM kalillac.account_registration_activation r'; }
[[ $(query 'SELECT state FROM kalillac.account_registration_activation') == active_zero_legacy ]]
target_identity=$(query "SELECT system_identifier || ':' || (SELECT oid FROM pg_database WHERE datname=current_database()) FROM pg_control_system()")
[[ $target_identity =~ ^[0-9]+:[0-9]+$ ]]
before_receipt=$(receipt | sha256sum)
activation_files() { sha256sum "$protected/registration-activation.json" "$protected/registration-activation.json.evidence.json"; }
before_activation=$(activation_files)
fingerprint() {
    find "$protected" -maxdepth 1 -type f -printf '%f %u %g %m %n\n' | sort | sha256sum
    find "$protected" -maxdepth 1 -type f -exec sha256sum {} + | sort | sha256sum
    sha256sum "$fixture/private/app-password" "$fixture/private/registration-password"
    query 'SELECT rolname,rolcanlogin,rolpassword FROM pg_catalog.pg_authid ORDER BY rolname' | sha256sum
    query 'SELECT row_to_json(r) FROM kalillac.account_security_activation r' | sha256sum
    query 'SELECT row_to_json(r) FROM kalillac.account_billing r ORDER BY user_id' | sha256sum
    nft list tables | sort | sha256sum
    find "$fixture/rollbacks" -maxdepth 3 -type f -printf '%P\n' | grep -vxF .deploy.lock | sort | sha256sum
    find "$fixture/rollbacks" -maxdepth 3 -type f ! -name .deploy.lock -exec sha256sum {} + | sort | sha256sum
    systemctl show "$service" -p ActiveState -p MainPID -p UnitFileState
}
before=$(fingerprint)
logdir=$(mktemp -d -- "$fixture/handoff-log.XXXXXX")
stage=unsigned
trap 'printf "ACTIVATED_HANDOFF_FAILED stage=%s line=%s\n" "$stage" "$LINENO" >&2' ERR
helper=$(dirname "$(realpath -e -- "$0")")/activated-restore-fixture.py
diagnose() {
    # The handoff's outcome as fixed classifications only (activated-restore-fixture.py outcome): nothing a child
    # printed is copied, so no path, URL, credential, row or opaque value is exported.
    python3 -I -B "$helper" outcome "$1" || true
}
holder=""
trap '[[ -z $holder ]] || kill "$holder" 2>/dev/null || true' EXIT
install -m 0600 "$fixture/authorization" "$logdir/unsigned"
handoff() {   # handoff <authorization> [reconciliation] [environment]
    # Conflicting ambient libpq inputs must not redirect any handoff connection.
    PGHOST=/run/unused-handoff-socket PGPORT=5432 PGHOSTADDR=127.0.0.1 PGDATABASE=postgres \
    KALILLAC_DEPLOY_ENV="${3:-$config}" REGISTRATION_REBIND_AUTHORIZATION="$1" CURL_CA_BUNDLE="$fixture/edge-ca.pem" \
        timeout --kill-after=10s 600s bash "$package/restore-handoff.sh" "$point" "${2:-$fixture/reconciliation.json}" \
        /etc/kalillac/recovery/operator_signers disabled
}
if handoff "$logdir/unsigned" >"$logdir/unsigned.log" 2>&1; then exit 1; fi
grep -Fq "registration rebind (check): REFUSED: the rebind authorization's signature is missing" "$logdir/unsigned.log" ||
    { diagnose "$logdir/unsigned.log"; exit 1; }
[[ $(fingerprint) == "$before" && $(receipt | sha256sum) == "$before_receipt" ]]
if systemctl is-active --quiet "$service"; then exit 1; fi
printf '%s\n' 'ACTIVATED_HANDOFF_UNSIGNED_REFUSED_UNCHANGED'

stage=untrusted-temporary
read -r final temporary < <(python3 -I -B "$helper" names "$fixture")
[[ $final =~ ^[a-zA-Z0-9._-]+$ && $temporary =~ ^[a-zA-Z0-9._-]+$ && $final != "$temporary" ]]
printf '%s\n' 'untrusted synthetic artifact' >"$protected/$temporary"
chown "$(setting RECOVERY_OS_USER)" "$protected/$temporary"
untrusted=$(fingerprint)
if handoff "$fixture/authorization" >"$logdir/untrusted.log" 2>&1; then exit 1; fi
grep -Eiq 'registration rebind \(check\): REFUSED:.*(temporary|publication)' "$logdir/untrusted.log" ||
    { diagnose "$logdir/untrusted.log"; exit 1; }
[[ $(fingerprint) == "$untrusted" && $(receipt | sha256sum) == "$before_receipt" && ! -e $protected/$final ]]
if systemctl is-active --quiet "$service"; then exit 1; fi
rm -- "$protected/$temporary"
printf '%s\n' ACTIVATED_HANDOFF_UNTRUSTED_TEMPORARY_REFUSED_UNCHANGED

stage=outstanding-obligations
# The signed evidence's count matches the real pending checkout, so general restore qualification
# passes. Only the billing-disabled handoff gate may supply the expected refusal.
query "INSERT INTO kalillac.account_billing (user_id, stripe_customer_id, checkout_attempt_id, checkout_customer_id,
           checkout_attempt_created_at, checkout_session_deadline)
       VALUES ('00000000-0000-4000-8000-0000000000a1', 'cus_fixture', '00000000-0000-4000-8000-0000000000d2',
               'cus_fixture', now(), now() + interval '1 hour')"
with_obligation=$(fingerprint)
if handoff "$fixture/authorization" "$fixture/reconciliation-obligation.json" >"$logdir/obligation.log" 2>&1; then exit 1; fi
grep -Fq 'billing is disabled and the restored database has outstanding or unverifiable financial obligations: OBLIGATIONS_OUTSTANDING pending_checkouts' \
    "$logdir/obligation.log" || { diagnose "$logdir/obligation.log"; exit 1; }
[[ $(fingerprint) == "$with_obligation" && $(receipt | sha256sum) == "$before_receipt" && ! -e $protected/$final ]]
query "DELETE FROM kalillac.account_billing WHERE user_id = '00000000-0000-4000-8000-0000000000a1'"
[[ $(fingerprint) == "$before" ]]
printf '%s\n' ACTIVATED_HANDOFF_OUTSTANDING_OBLIGATIONS_REFUSED_UNCHANGED

recovery=$(setting DEPLOYMENT_ID)
# The original activation's files and receipt, kept for the second recovery (D3) to compare against.
printf '%s\n' "$before_activation" >"$fixture/private/d1-activation.sha256"
receipt >"$fixture/private/d1-receipt.json"

stage=interrupted-after-v1
# A real interruption after the V1 rebind committed: the application's port is held, so the service cannot start
# (phase started), after V1 rebound to D2 and the registration rebind was written. The handoff halts, fenced.
coproc HOLD { exec python3 -I -c '
import socket, sys
s = socket.socket()
s.bind(("127.0.0.1", int(sys.argv[1])))
s.listen(16)
print("held", flush=True)
while True:
    s.accept()[0].close()' "${local_base##*:}"; }
holder=$HOLD_PID
read -r -t 10 held <&"${HOLD[0]}"
[[ $held == held ]]
if handoff "$fixture/authorization" >"$logdir/interrupted.log" 2>&1; then exit 1; fi
kill "$holder"
wait "$holder" 2>/dev/null || true
holder=""
grep -Eqx 'RESTORE_HANDOFF_HALTED in phase started( \(line [0-9]+\))?' "$logdir/interrupted.log" ||
    { diagnose "$logdir/interrupted.log"; exit 1; }
grep -Fq 'registration rebind (apply): REGISTRATION_REBIND_WRITTEN' "$logdir/interrupted.log"
mapfile -t runs < <(find "$fixture/rollbacks" -mindepth 1 -maxdepth 1 -type d -name 'restore-handoff-*')
[[ ${#runs[@]} == 1 ]]
grep -qxF "v1_rebound=$recovery $2" "${runs[0]}/state/state.txt"   # written only once the latch read "active D2"
grep -qxF 'halt step v1_refence ok' "${runs[0]}/state/halt.txt"     # the committed rebind, fenced again
[[ -f $protected/$final && ! -e $protected/$temporary && $(stat -c %h -- "$protected/$final") == 1 ]]
[[ $(receipt | sha256sum) == "$before_receipt" && $(activation_files) == "$before_activation" ]]
if systemctl is-active --quiet "$service"; then exit 1; fi
printf '%s\n' ACTIVATED_HANDOFF_HALTED_AFTER_V1_COMMIT

stage=other-deployment
# The halted handoff's authorization and qualification belong to D2: another deployment cannot continue it.
sed "s/^DEPLOYMENT_ID=.*/DEPLOYMENT_ID=$recovery-other/" "$config" >"$logdir/other-deployment.env"
halted=$(fingerprint)
if handoff "$fixture/authorization" "" "$logdir/other-deployment.env" >"$logdir/other-deployment.log" 2>&1; then exit 1; fi
grep -Eqx 'RESTORE_HANDOFF_HALTED in phase preflight( \(line [0-9]+\))?' "$logdir/other-deployment.log" ||
    { diagnose "$logdir/other-deployment.log"; exit 1; }
[[ $(fingerprint) == "$halted" && $(receipt | sha256sum) == "$before_receipt" ]]
printf '%s\n' ACTIVATED_HANDOFF_OTHER_DEPLOYMENT_CONTINUATION_REFUSED_UNCHANGED

stage=continuation
# The registration publication interrupted after V1 committed: the crash state between its link and its unlink.
ln -- "$protected/$final" "$protected/$temporary"
[[ $(stat -c %h -- "$protected/$final") == 2 ]]
handoff "$fixture/authorization" >"$logdir/signed.log" 2>&1 || { diagnose "$logdir/signed.log"; exit 1; }
grep -Fq "a halted handoff's qualification is continued" "$logdir/signed.log"
[[ -f $protected/$final && ! -e $protected/$temporary && $(stat -c %h -- "$protected/$final") == 1 ]]
printf '%s\n' ACTIVATED_HANDOFF_SAME_DEPLOYMENT_CONTINUATION_PASS ACTIVATED_HANDOFF_LINKED_PUBLICATION_COMPLETED
stage=evidence
grep -Fq "database sessions: $target/socket port $port (the registered recovery target, in root custody)" "$logdir/signed.log"
grep -Fq "Payments:         billing disabled: no financial obligation outstanding on $target_identity (no Stripe reconciliation)" "$logdir/signed.log"
grep -qxF "OBLIGATIONS_NONE $target_identity" "$fixture"/rollbacks/restore-handoff-*/state/obligations.txt
printf '%s\n' ACTIVATED_HANDOFF_REGISTERED_PEER_ROUTE_PASS ACTIVATED_HANDOFF_BILLING_DISABLED_ZERO_OBLIGATIONS_PASS
awk '
    /traffic fence on: connections|the traffic fence of an earlier, halted handoff is in place: kept/ && step == 0 { step=1 }
    /registration rebind \(apply\): REGISTRATION_REBIND_WRITTEN$/ && step == 1 { step=2 }
    /registration contract: email-first-v1/ && step == 2 { step=3 }
    /traffic fence proven: the public path answered HTTP 5[0-9][0-9], the fence refused [1-9][0-9]* packet/ && step == 3 { step=4 }
    /traffic fence lifted:/ && step == 4 { step=5 }
    /^KALILLAC_RESTORE_HANDOFF_COMPLETE$/ && step == 5 { step=6 }
    END { exit step != 6 }
' "$logdir/signed.log"
[[ $(receipt | sha256sum) == "$before_receipt" && $(activation_files) == "$before_activation" ]]
# The recovery deployment: V1 and registration both run as DEPLOYMENT_ID (D2), a new deployment; the activation, its
# evidence and the receipt keep the original (D1); the rebind binds both; the credential is issued for D2.
original=$(query 'SELECT deployment_id FROM kalillac.account_registration_activation')
[[ $recovery =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ && -n $original && $recovery != "$original" ]]
[[ $(query "SELECT state || ' ' || deployment_id FROM kalillac.account_security_activation") == "active $recovery" ]]
python3 -I -B - "$protected" "$recovery" "$original" <<'PY'
import json
import sys
from pathlib import Path

protected, recovery, original = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
activation = json.loads((protected / "registration-activation.json").read_bytes())
rebind = json.loads((protected / "registration-activation.json.rebind.json").read_bytes())
credential = json.loads((protected / "registration-credential.json").read_bytes())
assert activation["deployment_id"] == original
assert rebind["format_version"] == 2 and rebind["deployment_id"] == original and rebind["recovery_deployment"] == recovery
assert credential["deployment_id"] == recovery and credential["database_instance_id"] == activation["database_instance_id"]
PY
printf '%s\n' ACTIVATED_HANDOFF_RECOVERY_DEPLOYMENT_PASS
systemctl is-active --quiet "$service"
systemctl is-active --quiet "$edge_unit"
nonce=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
contract=$(curl -fsS --max-time 10 -H "X-Kalillac-Registration-Nonce: $nonce" "$local_base/api/account/registration-contract")
[[ $contract == "{\"contract\":\"email-first-v1\",\"nonce\":\"$nonce\"}" ]]
curl -fsS --max-time 10 --proto '=https' --cacert "$fixture/edge-ca.pem" "$public_base/api/health" >/dev/null
printf '%s\n' 'ACTIVATED_HANDOFF_SIGNED_SYSTEMD_EDGE_AND_REGISTRATION_PASS' 'KALILLAC_RESTORE_HANDOFF_COMPLETE'
