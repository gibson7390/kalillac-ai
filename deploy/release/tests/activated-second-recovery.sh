#!/usr/bin/env bash
# Hosted acceptance gate for the second recovery (D2 -> D3) prepared by activated-restore-fixture.sh: D2's own state,
# restored from a signed encrypted point onto a freshly registered target in independent root custody (target3).
# A recovery of a recovered deployment is a new deployment (D3) with its own signed authorization; D2's
# authorization and D2's rebind are refused there and change nothing; the original activation (D1), its evidence and
# the receipt are never rewritten; real V1 and registration then run as D3, and registration answers live.
set -euo pipefail
umask 077
export LC_ALL=C
[[ $EUID == 0 && ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $# == 3 ]]
fixture=$(realpath -e -- "$1")
[[ $fixture =~ ^/run/kalillac-activated-handoff\.[A-Za-z0-9]+$ && $fixture == "$1" ]]
[[ $2 =~ ^[a-f0-9]{40}$ && $3 =~ ^[a-f0-9]{40}$ ]]
[[ $(stat -c '%u:%g' -- "$fixture") == 0:0 && $(ps -p 1 -o comm=) == systemd ]]
config=$fixture/disposable3.env
package=$fixture/package
[[ -f $config && ! -L $config && $(stat -c '%u:%a' -- "$config") == 0:600 ]]
(cd "$package" && sha256sum --check --strict --quiet SHA256SUMS)
grep -qx "release_commit=$2" "$package/PACKAGE.txt"
grep -qx "tooling_commit=$3" "$package/PACKAGE.txt"
grep -qx 'ENVIRONMENT_KIND=disposable-test' "$config"

setting() { sed -n "s/^$1=//p" "$config"; }
service=$(setting SERVICE)
target=$(setting RECOVERY_TARGET)
database=$(setting DB_NAME)
db_user=$(setting DB_OS_USER)
protected=$(setting REGISTRATION_PROTECTED_DIR)
recovery=$(setting DEPLOYMENT_ID)
local_base=http://$(setting LISTEN_HOST):$(setting LISTEN_PORT)
public_base=$(setting PUBLIC_BASE)
[[ $service =~ ^kalillac-deploytest-[a-z0-9-]+\.service$ && $target == "$fixture/target3" ]]
[[ $protected == "$fixture/protected" && $database =~ ^kalillac_dr_[a-f0-9]{16}$ && $db_user != root ]]
[[ $recovery =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]
[[ -s $fixture/authorization3.sig && -s $fixture/reconciliation3.json.sig && -s $fixture/authorization.sig ]]
[[ -s $fixture/private/d1-activation.sha256 && -s $fixture/private/d1-receipt.json ]]
if systemctl is-active --quiet "$service"; then exit 2; fi
edge_unit=$(sed -n 's/^SERVICE=//p' "$fixture/disposable.env")
edge_unit=${edge_unit%.service}-nginx.service
systemctl is-active --quiet "$edge_unit"
port=$(python3 -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$target/.kalillac-dr-target.json")
[[ $port =~ ^[0-9]{4,5}$ && $port != 5432 ]]
query() {
    runuser -u "$db_user" -- psql -h "$target/socket" -p "$port" -XAtw -v ON_ERROR_STOP=1 -d "$database" -c "$1"
}
receipt() { query 'SELECT row_to_json(r) FROM kalillac.account_registration_activation r'; }
activation_files() { sha256sum "$protected/registration-activation.json" "$protected/registration-activation.json.evidence.json"; }
# D2's state carries D1's receipt and activation unchanged.
[[ $(receipt) == "$(<"$fixture/private/d1-receipt.json")" ]]
[[ $(activation_files) == "$(<"$fixture/private/d1-activation.sha256")" ]]
latch() { query "SELECT state || ' ' || deployment_id FROM kalillac.account_security_activation"; }
previous=$(sed -n 's/^DEPLOYMENT_ID=//p' "$fixture/disposable.env")
[[ $(latch) == "active $previous" && $previous != "$recovery" ]]   # restored from D2: V1 latched to D2
fingerprint() {
    find "$protected" -maxdepth 1 -type f -printf '%f %u %g %m %n\n' | sort | sha256sum
    find "$protected" -maxdepth 1 -type f -exec sha256sum {} + | sort | sha256sum
    sha256sum "$fixture/private/app-password" "$fixture/private/registration-password"
    query 'SELECT rolname,rolcanlogin,rolpassword FROM pg_catalog.pg_authid ORDER BY rolname' | sha256sum
    latch
    query 'SELECT row_to_json(r) FROM kalillac.account_billing r ORDER BY user_id' | sha256sum
    nft list tables | sort | sha256sum
    find "$fixture/rollbacks" -maxdepth 3 -type f -printf '%P\n' | grep -vxF .deploy.lock | sort | sha256sum
    systemctl show "$service" -p ActiveState -p MainPID -p UnitFileState
}
helper=$(dirname "$(realpath -e -- "$0")")/activated-restore-fixture.py
diagnose() { python3 -I -B "$helper" outcome "$1" || true; }
read -r final _ < <(python3 -I -B "$helper" names "$fixture")
logdir=$(mktemp -d -- "$fixture/second-recovery-log.XXXXXX")
stage=second-reused-authorization
trap 'printf "ACTIVATED_HANDOFF_FAILED stage=%s line=%s\n" "$stage" "$LINENO" >&2' ERR
handoff() {   # handoff <authorization>
    PGHOST=/run/unused-handoff-socket PGPORT=5432 PGHOSTADDR=127.0.0.1 PGDATABASE=postgres \
    KALILLAC_DEPLOY_ENV="$config" REGISTRATION_REBIND_AUTHORIZATION="$1" CURL_CA_BUNDLE="$fixture/edge-ca.pem" \
        timeout --kill-after=10s 600s bash "$package/restore-handoff.sh" "$(<"$fixture/point3")" \
        "$fixture/reconciliation3.json" /etc/kalillac/recovery/operator_signers disabled
}
# D2's own signed authorization (its point, target and deployment), offered for D3's target: refused, unchanged.
before=$(fingerprint)
if handoff "$fixture/authorization" >"$logdir/reused.log" 2>&1; then exit 1; fi
grep -Fq 'registration rebind (check): REFUSED: the rebind authorization names another' "$logdir/reused.log" ||
    { diagnose "$logdir/reused.log"; exit 1; }
[[ $(fingerprint) == "$before" ]]
printf '%s\n' ACTIVATED_SECOND_RECOVERY_REUSED_AUTHORIZATION_REFUSED_UNCHANGED

stage=second-previous-rebind
# D3's own authorization while D2's rebind (another target) is still in place: never replaced, so refused.
[[ -f $protected/$final ]]
if handoff "$fixture/authorization3" >"$logdir/previous.log" 2>&1; then exit 1; fi
grep -Fq 'registration rebind (check): REFUSED: a different rebind is already in place' "$logdir/previous.log" ||
    { diagnose "$logdir/previous.log"; exit 1; }
[[ $(fingerprint) == "$before" ]]
printf '%s\n' ACTIVATED_SECOND_RECOVERY_PREVIOUS_REBIND_REFUSED_UNCHANGED

stage=second-recovery
# The operator moves D2's rebind aside, kept as evidence, and runs the signed D3 handoff.
mv -- "$protected/$final" "$fixture/private/d2-rebind.json"
handoff "$fixture/authorization3" >"$logdir/signed.log" 2>&1 || { diagnose "$logdir/signed.log"; exit 1; }
grep -qxF KALILLAC_RESTORE_HANDOFF_COMPLETE "$logdir/signed.log"
grep -Fq 'registration rebind (apply): REGISTRATION_REBIND_WRITTEN' "$logdir/signed.log"
grep -Fq "issued for recovery deployment $recovery" "$logdir/signed.log"

stage=second-evidence
[[ $(latch) == "active $recovery" ]]
[[ $(receipt) == "$(<"$fixture/private/d1-receipt.json")" ]]
[[ $(activation_files) == "$(<"$fixture/private/d1-activation.sha256")" ]]
target_id=$(python3 -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$target/.kalillac-dr-target.json")
python3 -I -B - "$protected" "$fixture/private/d2-rebind.json" "$recovery" "$previous" "$target_id" <<'PY'
import json
import sys
from pathlib import Path

protected, d2_rebind, recovery, previous, target_id = Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:]
activation = json.loads((protected / "registration-activation.json").read_bytes())
rebind = json.loads((protected / "registration-activation.json.rebind.json").read_bytes())
earlier = json.loads(d2_rebind.read_bytes())
credential = json.loads((protected / "registration-credential.json").read_bytes())
original = activation["deployment_id"]
assert original not in (recovery, previous)
assert rebind["format_version"] == 2 and rebind["deployment_id"] == original and rebind["recovery_deployment"] == recovery
assert rebind["target"]["recovery_target"]["id"] == target_id
assert earlier["deployment_id"] == original and earlier["recovery_deployment"] == previous
assert earlier["target"]["recovery_target"]["id"] != target_id
assert credential["deployment_id"] == recovery and credential["database_instance_id"] == activation["database_instance_id"]
PY
systemctl is-active --quiet "$service"
systemctl is-active --quiet "$edge_unit"
nonce=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
contract=$(curl -fsS --max-time 10 -H "X-Kalillac-Registration-Nonce: $nonce" "$local_base/api/account/registration-contract")
[[ $contract == "{\"contract\":\"email-first-v1\",\"nonce\":\"$nonce\"}" ]]
curl -fsS --max-time 10 --proto '=https' --cacert "$fixture/edge-ca.pem" "$public_base/api/health" >/dev/null
printf '%s\n' ACTIVATED_SECOND_RECOVERY_D3_PASS
