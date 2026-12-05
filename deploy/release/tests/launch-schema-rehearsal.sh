#!/usr/bin/env bash
# Hosted only: the launch database path, end to end, on the REAL schema (synthetic data, disposable clusters),
# in the order window.sh follows in production.
#
#   1. a fresh PostgreSQL 16 cluster with every mandatory role (owner, migration login, runtime R, registration A,
#      V1 service S, executor E; then operator P and the administration role 0032 needs, by provision_roles.py),
#      built to 0015 by the PREVIOUS release's own migrations (54e38ecf, as production was);
#   2. the login fence BEFORE anything else changes: R and A NOLOGIN and their sessions gone; the migration login
#      still reaches the database; the source schema digest recorded (lib.sh schema_digest_sql);
#   3. a matched DR point at 0015 under the fence (the window's recovery point), inspected with identity and
#      custody, bound by recoverycheck.py to this cluster, database, maintenance id and fence window;
#   4. MD5 under the fence: a migration blocked by another session's lock fails within its lock_timeout (set
#      through PGOPTIONS, as window.sh sets it) and leaves the database at 0015 with the source digest; unblocked
#      it reaches 0034; the release digest recorded and different;
#   5. the production commercial preflight (commercialcheck.py catalog) through the migration login: exactly this
#      release's commercial catalog and routines, on this database;
#   6. a matched DR point at 0034 under the fence, bound the same way;
#   7. both points restored into isolated, non-listening clusters whose application roles are NOLOGIN, and
#      restorecheck.py run on each with the recovery operator's SIGNED reconciliation evidence: RESTORE_QUALIFIED
#      at 0015 and at 0034; refused with evidence for another point, with tampered evidence, and once a fenced
#      role can log in (no service before qualification).
#
# Needs the disaster-recovery tool at deploy/recovery and the full history (the previous release's checkout).
set -euo pipefail
umask 077

[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $EUID -ne 0 ]] || { echo "hosted runner only"; exit 2; }
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" ]]
[[ -f deploy/recovery/recovery.py ]] || { echo "deploy/recovery is not in this tree: merge the DR tool first (authorization required)"; exit 2; }
PREVIOUS=54e38ecf36a4a25db20946019dd298311a632c1d
git cat-file -e "$PREVIOUS^{commit}" || { echo "the previous release $PREVIOUS is not in this checkout (fetch-depth: 0)"; exit 2; }
bin=/usr/lib/postgresql/16/bin
release=$PWD
work=$(mktemp -d "${RUNNER_TEMP}/kalillac-launch.XXXXXXXX")
previous=$work/previous
src=$work/source
dst15=$work/target-0015
dst34=$work/target-0034
vault=$work/vault
collection=$work/collection
snapshot=$work/read-only
evidence=$RUNNER_TEMP/kalillac-launch-evidence
src_port=55491
dst15_port=55492
dst34_port=55493
point15=26122000000000000000000000000015
point34=26122000000000000000000000000034
target15=26122000000000150000000000000002
target34=26122000000000340000000000000002
db=kalillac
OS_USER=$(id -un)
mounted=no
stop() {
    [[ $mounted == yes ]] && sudo umount -- "$snapshot"
    for root in "$src" "$dst15" "$dst34"; do
        [[ -f $root/pg/postmaster.pid ]] && "$bin/pg_ctl" -D "$root/pg" -m immediate -w stop >/dev/null
    done
    git worktree remove --force "$previous" >/dev/null 2>&1 || true
    return 0
}
trap stop EXIT
mkdir -p "$src/socket" "$dst15/socket" "$dst34/socket" "$vault" "$collection" "$snapshot" "$evidence" "$src/files"
git worktree add -q --detach "$previous" "$PREVIOUS"
for root in "$src" "$dst15" "$dst34"; do
    "$bin/initdb" -D "$root/pg" -U "$OS_USER" --auth-local=peer --auth-host=scram-sha-256 --no-locale >/dev/null
done
# The source accepts the migration login over loopback (password); the targets never listen on TCP.
"$bin/pg_ctl" -D "$src/pg" -l "$work/source.log" -o "-c listen_addresses=127.0.0.1 -k $src/socket -p $src_port" -w start >/dev/null
"$bin/pg_ctl" -D "$dst15/pg" -l "$work/target-0015.log" -o "-c listen_addresses='' -k $dst15/socket -p $dst15_port" -w start >/dev/null
"$bin/pg_ctl" -D "$dst34/pg" -l "$work/target-0034.log" -o "-c listen_addresses='' -k $dst34/socket -p $dst34_port" -w start >/dev/null
pgsrc=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$src/socket" -p "$src_port" -U "$OS_USER")
pg15=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$dst15/socket" -p "$dst15_port" -U "$OS_USER")
pg34=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$dst34/socket" -p "$dst34_port" -U "$OS_USER")
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# ---------------------------------------------------------------- 1. every mandatory role, and 0015
password=$(openssl rand -hex 24)
roles="kalillac_owner kalillac_migrate kalillac_app kalillac_registration kalillac_v1_service kalillac_v1_executor"
"${pgsrc[@]}" -d postgres <<SQL >/dev/null
CREATE ROLE kalillac_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_v1_service NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_v1_executor NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_migrate LOGIN PASSWORD '$password' NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_app LOGIN PASSWORD '$password' NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_registration LOGIN PASSWORD '$password' NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT kalillac_owner TO kalillac_migrate;
GRANT kalillac_v1_executor TO kalillac_owner WITH INHERIT FALSE, SET TRUE;
CREATE DATABASE $db OWNER kalillac_owner;
REVOKE CONNECT ON DATABASE $db FROM PUBLIC;
GRANT CONNECT ON DATABASE $db TO kalillac_migrate, kalillac_app, kalillac_registration;
SQL
"${pgsrc[@]}" -d "$db" <<'SQL' >/dev/null
SET ROLE kalillac_owner;
CREATE SCHEMA kalillac AUTHORIZATION kalillac_owner;
GRANT USAGE ON SCHEMA kalillac TO kalillac_app;
SQL
migration_env() {
    env -i PATH=/usr/bin:/bin HOME="$work" PYTHONDONTWRITEBYTECODE=1 ${PGOPTIONS:+PGOPTIONS="$PGOPTIONS"} \
        KALILLAC_DB_ENABLED=1 KALILLAC_DATABASE_URL="postgresql+psycopg://kalillac_migrate:$password@127.0.0.1:$src_port/$db" \
        KALILLAC_MIGRATION_OWNER_ROLE=kalillac_owner KALILLAC_MIGRATION_APP_ROLE=kalillac_app \
        KALILLAC_MIGRATION_REGISTRATION_ROLE=kalillac_registration KALILLAC_V1_SECURITY_SERVICE_ROLE=kalillac_v1_service \
        KALILLAC_V1_SECURITY_EXECUTOR_ROLE=kalillac_v1_executor KALILLAC_V1_SECURITY_OPERATOR_ROLE=kalillac_v1_operator \
        KALILLAC_ADMIN_ROLE=kalillac_admin \
        "$@"
}
alembic_at() { local tree=$1; shift; (cd "$tree/candidate" && migration_env "$(command -v python)" -B -m alembic -c alembic.ini "$@"); }
revision() { "${pgsrc[@]}" -At -d "$db" -c "SELECT string_agg(version_num, ',') FROM kalillac.alembic_version"; }
digest_sql=$(DB_SCHEMA=kalillac bash -c 'source deploy/release/lib.sh; DB_SCHEMA=kalillac; schema_digest_sql')
digest() { "${pgsrc[@]}" -At -d "$db" -c "$digest_sql"; }
alembic_at "$previous" upgrade 0015_finance_ledger
[[ $(revision) == 0015_finance_ledger ]]
echo "step 1: 0015 built by the previous release's own migrations ($PREVIOUS)" | tee "$evidence/steps.txt"

python -I -B deploy/release/provision_roles.py plan --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-plan.jsonl"
grep -q '"state": "absent"' "$evidence/roles-plan.jsonl"
python -I -B deploy/release/provision_roles.py apply --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-apply.jsonl"
python -I -B deploy/release/provision_roles.py plan --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-ready.jsonl"
[[ $(grep -c '"state": "ready"' "$evidence/roles-ready.jsonl") == 2 ]]
for role in $roles kalillac_v1_operator kalillac_admin; do
    [[ $("${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname = '$role'") == 1 ]]
done
echo "step 1: every mandatory role present ($roles kalillac_v1_operator kalillac_admin)" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 2. the fence, before anything changes
# An application session is open when the fence comes down: it must be ended, not just refused new logins.
PGPASSWORD=$password "$bin/psql" -X -h 127.0.0.1 -p "$src_port" -U kalillac_app -d "$db" -c 'SELECT pg_sleep(600)' >/dev/null 2>&1 &
app_session=$!
for _ in $(seq 1 20); do
    [[ $("${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_stat_activity WHERE usename = 'kalillac_app'") == 1 ]] && break
    sleep 0.5
done
"${pgsrc[@]}" -d "$db" -c "ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN" >/dev/null
"${pgsrc[@]}" -At -d postgres -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
    WHERE usename IN ('kalillac_app', 'kalillac_registration')" >/dev/null
wait "$app_session" || true
[[ $("${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_stat_activity WHERE usename IN ('kalillac_app', 'kalillac_registration')") == 0 ]]
if PGPASSWORD=$password "$bin/psql" -X -h 127.0.0.1 -p "$src_port" -U kalillac_app -d "$db" -c 'SELECT 1' >/dev/null 2>&1; then
    echo "a fenced role logged in"; exit 1
fi
PGPASSWORD=$password "$bin/psql" -X -At -h 127.0.0.1 -p "$src_port" -U kalillac_migrate -d "$db" -c 'SELECT current_user' | grep -qx kalillac_migrate
fenced_at=$(now)
source_schema=$(digest)
[[ $source_schema =~ ^[0-9a-f]{64}$ ]]
echo "step 2: fenced at $fenced_at (R and A NOLOGIN, their sessions ended); source schema $source_schema" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 3. the window's recovery point at 0015
printf '%s' 'synthetic-launch-file' >"$src/files/marker.bin"
mkdir -p "$src/files/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
mv "$src/files/marker.bin" "$src/files/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/xxxxxxxxxxxxxxxxxxxxxx.bin"
python -B - "$src/files/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/xxxxxxxxxxxxxxxxxxxxxx.json" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
p.write_text(json.dumps({"file_id": "xxxxxxxxxxxxxxxxxxxxxx", "size": p.with_suffix(".bin").stat().st_size}))
PY
sudo mount --bind "$src/files" "$snapshot"; mounted=yes
sudo mount -o remount,bind,ro "$snapshot"
age-keygen -o "$vault/decrypt" 2>/dev/null
age-keygen -y "$vault/decrypt" >"$vault/recipients"
ssh-keygen -q -t ed25519 -N '' -f "$vault/signing"
printf 'kalillac-backup %s\n' "$(cut -d' ' -f1,2 "$vault/signing.pub")" >"$vault/allowed_signers"
ssh-keygen -q -t ed25519 -N '' -f "$vault/operator"
printf 'kalillac-recovery-operator namespaces="kalillac-restore-reconciliation" %s\n' "$(cut -d' ' -f1,2 "$vault/operator.pub")" \
    >"$vault/operator_signers"
openssl rand -out "$vault/registration-key" 32
system_id=$("${pgsrc[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
activation=$("${pgsrc[@]}" -At -d "$db" -c "SELECT database_instance_id::text FROM kalillac.account_registration_activation")
python -B - "$vault" <<'PY'
import json, sys
from pathlib import Path
vault = Path(sys.argv[1])
(vault / "custody.json").write_text(json.dumps(
    [{"purpose": "registration", "version": "v1", "path": str(vault / "registration-key")}]))
PY
profile() {   # profile <file> <source sha> <revision> <application checkout> <maintenance id>
    python -B - "$@" "$src" "$snapshot" "$system_id" "$src_port" "$OS_USER" "$activation" <<'PY'
import json, sys
from pathlib import Path
out, sha, revision, checkout, maintenance, src, files, system, port, user, activation = sys.argv[1:]
info = Path(files).stat()
Path(out).write_text(json.dumps({
    "deployment": "hosted-launch-rehearsal", "source_sha": sha, "revision": revision, "pg": str(Path(src) / "pg"),
    "socket": str(Path(src) / "socket"), "user": user, "database": "kalillac", "port": int(port), "system_id": system,
    "files": files, "application": checkout, "activation": activation or None, "files_inode": info.st_ino,
    "files_device": info.st_dev, "maintenance_id": maintenance,
    "configuration": ["KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"],
    "required_keys": ["registration/v1"], "features": {"governed_spaces": False, "encrypted_content": False}}))
PY
}
dr=(python -B deploy/recovery/recovery.py)
authorize() { "${dr[@]}" "$@" | python -B -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])'; }
take_point() {   # take_point <point> <source sha> <revision> <checkout> <maintenance id>: create, inspect, bind
    local point=$1 sha=$2 rev=$3 checkout=$4 maintenance=$5 created
    profile "$vault/source-$point.json" "$sha" "$rev" "$checkout" "$maintenance"
    local -a create=(create --source "$vault/source-$point.json" --destination "$collection" --point "$point"
                     --recipients "$vault/recipients" --signing-key "$vault/signing" --allowed-signers "$vault/allowed_signers"
                     --custody "$vault/custody.json")
    "${dr[@]}" "${create[@]}" --apply --authorize "$(authorize "${create[@]}")" >"$evidence/backup-$point.json"
    created=$(now)
    "${dr[@]}" inspect --collection "$collection" --point "$point" --allowed-signers "$vault/allowed_signers" \
        --identity "$vault/decrypt" --custody "$vault/custody.json" >"$evidence/inspect-$point.json"
    python -I -B deploy/release/recoverycheck.py --point "$point" --source-sha "$sha" --revision "$rev" \
        --system-id "$system_id" --database "$db" --maintenance-id "$maintenance" --not-before "$fenced_at" \
        --not-after "$created" <"$evidence/inspect-$point.json" | tee "$evidence/recoverycheck-$point.txt"
    grep -qx "RECOVERY_POINT_VERIFIED $point" "$evidence/recoverycheck-$point.txt"
    # Negative control: the same point is refused for another cluster.
    if python -I -B deploy/release/recoverycheck.py --point "$point" --source-sha "$sha" --revision "$rev" \
            --system-id 1 --database "$db" <"$evidence/inspect-$point.json" >/dev/null; then
        echo "a point was accepted for another cluster"; exit 1
    fi
}
take_point "$point15" "$PREVIOUS" 0015_finance_ledger "$previous" "$(printf '15%.0s' $(seq 16))"
[[ $(revision) == 0015_finance_ledger && $(digest) == "$source_schema" ]]
echo "step 3: recovery point $point15 taken at 0015 under the fence and bound to this cluster and window" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 4. lock_timeout through PGOPTIONS (MD5), still fenced
fifo=$work/holder
mkfifo "$fifo"
"${pgsrc[@]}" -d "$db" <"$fifo" >/dev/null &
holder=$!
exec {hold}>"$fifo"
printf 'BEGIN;\nLOCK TABLE kalillac.users IN ACCESS EXCLUSIVE MODE;\nSELECT 1;\n' >&"$hold"
sleep 2
started=$SECONDS
if PGOPTIONS="-c lock_timeout=3s -c statement_timeout=0" alembic_at "$release" upgrade 0034_commercial_checkout_fence \
        >"$work/blocked.log" 2>&1; then
    echo "the migration passed a held lock"; exit 1
fi
elapsed=$((SECONDS - started))
grep -q "lock timeout" "$work/blocked.log"
((elapsed < 60))
[[ $(revision) == 0015_finance_ledger && $(digest) == "$source_schema" ]]
printf 'ROLLBACK;\n' >&"$hold"
exec {hold}>&-
wait "$holder"
echo "step 4: blocked migration stopped after ${elapsed}s by lock_timeout; database still exactly the source state" | tee -a "$evidence/steps.txt"
PGOPTIONS="-c lock_timeout=30s -c statement_timeout=0" alembic_at "$release" upgrade 0034_commercial_checkout_fence >"$work/migrate.log" 2>&1
[[ $(revision) == 0034_commercial_checkout_fence ]]
release_schema=$(digest)
[[ $release_schema =~ ^[0-9a-f]{64}$ && $release_schema != "$source_schema" ]]
[[ $("${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname IN ('kalillac_app', 'kalillac_registration') AND rolcanlogin") == 0 ]]
printf 'source_schema=%s\nrelease_schema=%s\n' "$source_schema" "$release_schema" >"$evidence/schema-digests.txt"
echo "step 4: migrated to 0034 under the fence; release schema $release_schema" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 5. the production commercial preflight
db_oid=$("${pgsrc[@]}" -At -d postgres -c "SELECT oid FROM pg_database WHERE datname = '$db'")
migration_env "$(command -v python)" -I -B deploy/release/commercialcheck.py catalog "$(command -v python)" "$release/candidate" \
    | tee "$evidence/commercial-catalog.txt"
grep -q "^COMMERCIAL_CHECK_OK catalog identity=$db:$db_oid:$src_port:" "$evidence/commercial-catalog.txt"
echo "step 5: the commercial catalog and routines are exactly this release's, on this database" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 6. a recovery point at 0034
take_point "$point34" "$GITHUB_SHA" 0034_commercial_checkout_fence "$release" "$(printf '34%.0s' $(seq 16))"
echo "step 6: recovery point $point34 taken at 0034 under the fence and bound" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 7. restores, qualified before any service
reconciliation() {   # reconciliation <file> <point> <database>: the recovery operator's signed evidence
    python -B - "$@" <<'PY'
import json, sys
from datetime import datetime, timezone
out, point, database = sys.argv[1:]
open(out, "w").write(json.dumps({
    "format": "kalillac-restore-reconciliation v1", "point": point, "database": database,
    "prepared_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "post_backup_security": "unavailable", "security_changed_accounts": [], "closed_accounts": [],
    "billing": {"reconciled": False, "linked_subscriptions": 0, "pending_checkouts": 0, "unsettled_reservations": 0,
                "open_billing_cases": 0, "closures_in_progress": 0}}))
PY
    ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$vault/operator" "$1" >/dev/null 2>&1
}
restore_and_qualify() {   # <point> <revision> <checkout> <target dir> <port> <target id> <psql array name>
    local point=$1 rev=$2 checkout=$3 dir=$4 port=$5 target_id=$6 target_db=kalillac_dr_${6:0:16} system
    local -n pgt=$7
    "${pgt[@]}" -d postgres -c "CREATE DATABASE $target_db" >/dev/null
    for role in $roles kalillac_v1_operator kalillac_admin; do
        "${pgt[@]}" -d postgres -c "CREATE ROLE $role NOLOGIN NOINHERIT" >/dev/null
    done
    system=$("${pgt[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
    local -a enroll=(register-target --target "$dir" --target-id "$target_id" --port "$port" --system-id "$system" --user "$OS_USER")
    "${dr[@]}" "${enroll[@]}" --apply --authorize "$(authorize "${enroll[@]}")" >"$evidence/target-$point.json"
    local -a restore=(restore --target "$dir" --target-id "$target_id" --collection "$collection" --point "$point"
                      --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json"
                      --application "$checkout")
    "${dr[@]}" "${restore[@]}" --apply --authorize "$(authorize "${restore[@]}")" >"$evidence/restore-$point.json"
    [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT version_num FROM kalillac.alembic_version") == "$rev" ]]
    reconciliation "$vault/reconciliation-$point.json" "$point" "$target_db"
    local -a qualify=(python -I -B deploy/release/restorecheck.py --socket "$dir/socket" --port "$port" --database "$target_db"
                      --revision "$rev" --fenced-role kalillac_app --fenced-role kalillac_registration
                      --fenced-role kalillac_migrate --point "$point" --operator-signers "$vault/operator_signers"
                      --empty-table finance_ledger_buckets --empty-table finance_reservations
                      --empty-table finance_spending_holds --empty-table billing_cases)
    "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" | tee "$evidence/qualify-$point.txt"
    grep -qx RESTORE_QUALIFIED "$evidence/qualify-$point.txt"
    grep -q "\"status\": \"restore_qualified\"" "$evidence/qualify-$point.txt"
    # Negative controls: evidence for the other point; tampered evidence; a fenced role able to log in.
    local other=$point34; [[ $point == "$point34" ]] && other=$point15
    reconciliation "$vault/reconciliation-other-$point.json" "$other" "$target_db"
    if "${qualify[@]}" --reconciliation "$vault/reconciliation-other-$point.json" >"$evidence/qualify-other-$point.txt"; then
        echo "qualified with evidence for another point"; exit 1
    fi
    grep -q "^RESTORE_REFUSED .*recovery_evidence" "$evidence/qualify-other-$point.txt"
    cp "$vault/reconciliation-$point.json" "$vault/tampered-$point.json"
    cp "$vault/reconciliation-$point.json.sig" "$vault/tampered-$point.json.sig"
    sed -i 's/"unavailable"/"complete"/' "$vault/tampered-$point.json"
    if "${qualify[@]}" --reconciliation "$vault/tampered-$point.json" >"$evidence/qualify-tampered-$point.txt"; then
        echo "qualified with tampered evidence"; exit 1
    fi
    grep -q "^RESTORE_REFUSED .*recovery_evidence" "$evidence/qualify-tampered-$point.txt"
    "${pgt[@]}" -d postgres -c "ALTER ROLE kalillac_app LOGIN" >/dev/null
    if "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" >"$evidence/qualify-unfenced-$point.txt"; then
        echo "qualified while a fenced role could log in"; exit 1
    fi
    grep -q "^RESTORE_REFUSED .*fenced_roles_that_can_log_in" "$evidence/qualify-unfenced-$point.txt"
    "${pgt[@]}" -d postgres -c "ALTER ROLE kalillac_app NOLOGIN" >/dev/null
}
restore_and_qualify "$point15" 0015_finance_ledger "$previous" "$dst15" "$dst15_port" "$target15" pg15
echo "step 7: the 0015 point restored in isolation and QUALIFIED; refused for other evidence, tampering and an open login" | tee -a "$evidence/steps.txt"
restore_and_qualify "$point34" 0034_commercial_checkout_fence "$release" "$dst34" "$dst34_port" "$target34" pg34
echo "step 7: the 0034 point restored in isolation and QUALIFIED; refused for other evidence, tampering and an open login" | tee -a "$evidence/steps.txt"
printf '%s\n' "$GITHUB_SHA" >"$evidence/commit.txt"
echo "LAUNCH_SCHEMA_REHEARSAL_OK"
