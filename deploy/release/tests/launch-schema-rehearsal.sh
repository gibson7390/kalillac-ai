#!/usr/bin/env bash
# Hosted only: the launch database path, end to end, on the REAL schema (synthetic data, disposable clusters).
#
#   1. a fresh PostgreSQL 16 cluster provisioned like production at 0015 (owner, migration, runtime and
#      registration logins, V1 service and executor roles), migrated to 0015 by this release's migrations;
#   2. provision_roles.py: plan (P absent), apply, plan again (P ready) - the role 0022 requires;
#   3. MD5: a migration 0015 -> 0034 blocked by another session's lock fails within its lock_timeout (set
#      through PGOPTIONS, as window.sh sets it) and leaves the database at 0015; unblocked it reaches 0034;
#   4. the login fence: the runtime login set NOLOGIN, its sessions gone;
#   5. a matched DR backup at 0034 (deploy/recovery), inspected with identity and custody, checked by
#      recoverycheck.py; restored into a second, non-listening cluster whose application roles are NOLOGIN;
#   6. restorecheck.py on the restored database: RESTORE_QUALIFIED with the fence in place, and refused once a
#      fenced role can log in (no service before qualification).
#
# Needs the disaster-recovery tool at deploy/recovery (merged separately, by authorization). Without it this
# script stops at once and says so; it never fetches it.
set -euo pipefail
umask 077

[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $EUID -ne 0 ]] || { echo "hosted runner only"; exit 2; }
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" ]]
[[ -f deploy/recovery/recovery.py ]] || { echo "deploy/recovery is not in this tree: merge the DR tool first (authorization required)"; exit 2; }
bin=/usr/lib/postgresql/16/bin
release=$PWD
work=$(mktemp -d "${RUNNER_TEMP}/kalillac-launch.XXXXXXXX")
src=$work/source
dst=$work/target
vault=$work/vault
collection=$work/collection
snapshot=$work/read-only
evidence=$RUNNER_TEMP/kalillac-launch-evidence
src_port=55491
dst_port=55492
point=26122000000000000000000000000001
target_id=26122000000000000000000000000002
target_db=kalillac_dr_${target_id:0:16}
db=kalillac
OS_USER=$(id -un)
mounted=no
stop() {
    [[ $mounted == yes ]] && sudo umount -- "$snapshot"
    for root in "$src" "$dst"; do
        [[ -f $root/pg/postmaster.pid ]] && "$bin/pg_ctl" -D "$root/pg" -m immediate -w stop >/dev/null
    done
    return 0
}
trap stop EXIT
mkdir -p "$src/socket" "$dst/socket" "$vault" "$collection" "$snapshot" "$evidence" "$src/files"
for root in "$src" "$dst"; do
    "$bin/initdb" -D "$root/pg" -U "$OS_USER" --auth-local=peer --auth-host=scram-sha-256 --no-locale >/dev/null
done
# The source accepts the migration login over loopback (password); the target never listens on TCP.
"$bin/pg_ctl" -D "$src/pg" -l "$work/source.log" -o "-c listen_addresses=127.0.0.1 -k $src/socket -p $src_port" -w start >/dev/null
"$bin/pg_ctl" -D "$dst/pg" -l "$work/target.log" -o "-c listen_addresses='' -k $dst/socket -p $dst_port" -w start >/dev/null
pgsrc=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$src/socket" -p "$src_port" -U "$OS_USER")
pgdst=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$dst/socket" -p "$dst_port" -U "$OS_USER")

# ---------------------------------------------------------------- 1. production-like roles and 0015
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
GRANT CONNECT ON DATABASE $db TO kalillac_migrate, kalillac_app;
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
        "$@"
}
alembic() { (cd "$release/candidate" && migration_env "$(command -v python)" -B -m alembic -c alembic.ini "$@"); }
revision() { "${pgsrc[@]}" -At -d "$db" -c "SELECT string_agg(version_num, ',') FROM kalillac.alembic_version"; }
alembic upgrade 0015_finance_ledger
[[ $(revision) == 0015_finance_ledger ]]
echo "step 1: 0015 provisioned" | tee "$evidence/steps.txt"

# ---------------------------------------------------------------- 2. role P for 0022
python -I -B deploy/release/provision_roles.py plan --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-plan.jsonl"
grep -q '"state": "absent"' "$evidence/roles-plan.jsonl"
python -I -B deploy/release/provision_roles.py apply --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-apply.jsonl"
python -I -B deploy/release/provision_roles.py plan --socket "$src/socket" --port "$src_port" --database "$db" \
    --operator-role kalillac_v1_operator --admin-role kalillac_admin >"$evidence/roles-ready.jsonl"
[[ $(grep -c '"state": "ready"' "$evidence/roles-ready.jsonl") == 2 ]]
echo "step 2: operator and administration roles provisioned" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 3. lock_timeout through PGOPTIONS (MD5)
# Another session holds a lock 0016 needs; the migration must give up within its lock_timeout and commit nothing.
fifo=$work/holder
mkfifo "$fifo"
"${pgsrc[@]}" -d "$db" <"$fifo" >/dev/null &
holder=$!
exec {hold}>"$fifo"
printf 'BEGIN;\nLOCK TABLE kalillac.users IN ACCESS EXCLUSIVE MODE;\nSELECT 1;\n' >&"$hold"
sleep 2
started=$SECONDS
if PGOPTIONS="-c lock_timeout=3s -c statement_timeout=0" alembic upgrade 0034_commercial_checkout_fence \
        >"$work/blocked.log" 2>&1; then
    echo "the migration passed a held lock"; exit 1
fi
elapsed=$((SECONDS - started))
grep -q "lock timeout" "$work/blocked.log"
((elapsed < 60))
[[ $(revision) == 0015_finance_ledger ]]
printf 'ROLLBACK;\n' >&"$hold"
exec {hold}>&-
wait "$holder"
echo "step 3: blocked migration stopped after ${elapsed}s by lock_timeout; database still at 0015" | tee -a "$evidence/steps.txt"
PGOPTIONS="-c lock_timeout=30s -c statement_timeout=0" alembic upgrade 0034_commercial_checkout_fence >"$work/migrate.log" 2>&1
[[ $(revision) == 0034_commercial_checkout_fence ]]
echo "step 3: migrated to 0034" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 4. the login fence
"${pgsrc[@]}" -d "$db" -c "ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN" >/dev/null
if PGPASSWORD=$password "$bin/psql" -X -h 127.0.0.1 -p "$src_port" -U kalillac_app -d "$db" -c 'SELECT 1' >/dev/null 2>&1; then
    echo "a fenced role logged in"; exit 1
fi
echo "step 4: fenced runtime and registration logins refused" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 5. DR backup, inspection, restore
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
openssl rand -out "$vault/registration-key" 32
system_id=$("${pgsrc[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
target_system=$("${pgdst[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
activation=$("${pgsrc[@]}" -At -d "$db" -c "SELECT database_instance_id::text FROM kalillac.account_registration_activation")
python -B - "$vault" "$src" "$snapshot" "$release" "$system_id" "$src_port" "$OS_USER" "$activation" <<'PY'
import json, os, sys
from pathlib import Path
vault, src, files, checkout = map(Path, sys.argv[1:5])
system, port, user, activation = sys.argv[5:]
info = files.stat()
(vault / "source.json").write_text(json.dumps({
    "deployment": "hosted-launch-rehearsal", "source_sha": os.environ["GITHUB_SHA"],
    "revision": "0034_commercial_checkout_fence", "pg": str(src / "pg"), "socket": str(src / "socket"),
    "user": user, "database": "kalillac", "port": int(port), "system_id": system, "files": str(files),
    "application": str(checkout), "activation": activation or None, "files_inode": info.st_ino,
    "files_device": info.st_dev, "maintenance_id": "4" * 32,
    "configuration": ["KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"],
    "required_keys": ["registration/v1"], "features": {"governed_spaces": False, "encrypted_content": False}}))
(vault / "custody.json").write_text(json.dumps(
    [{"purpose": "registration", "version": "v1", "path": str(vault / "registration-key")}]))
PY
dr=(python -B deploy/recovery/recovery.py)
authorize() { "${dr[@]}" "$@" | python -B -c 'import json,sys; r=json.load(sys.stdin); assert r["status"]=="dry_run"; print(r["authorization"])'; }
fenced_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
create=(create --source "$vault/source.json" --destination "$collection" --point "$point" --recipients "$vault/recipients"
        --signing-key "$vault/signing" --allowed-signers "$vault/allowed_signers" --custody "$vault/custody.json")
"${dr[@]}" "${create[@]}" --apply --authorize "$(authorize "${create[@]}")" >"$evidence/backup.json"
"${dr[@]}" inspect --collection "$collection" --point "$point" --allowed-signers "$vault/allowed_signers" \
    --identity "$vault/decrypt" --custody "$vault/custody.json" >"$evidence/inspect.json"
python -I -B deploy/release/recoverycheck.py --point "$point" --source-sha "$GITHUB_SHA" \
    --revision 0034_commercial_checkout_fence --not-before "$fenced_at" <"$evidence/inspect.json" | tee "$evidence/recoverycheck.txt"
grep -qx "RECOVERY_POINT_VERIFIED $point" "$evidence/recoverycheck.txt"
echo "step 5: recovery point $point taken at 0034 and verified" | tee -a "$evidence/steps.txt"

# The restored cluster gets the application's role names, every one NOLOGIN: nothing can serve from it yet.
"${pgdst[@]}" -d postgres -c "CREATE DATABASE $target_db" >/dev/null
for role in $roles kalillac_v1_operator kalillac_admin; do
    "${pgdst[@]}" -d postgres -c "CREATE ROLE $role NOLOGIN NOINHERIT" >/dev/null
done
enroll=(register-target --target "$dst" --target-id "$target_id" --port "$dst_port" --system-id "$target_system" --user "$OS_USER")
"${dr[@]}" "${enroll[@]}" --apply --authorize "$(authorize "${enroll[@]}")" >"$evidence/target.json"
restore=(restore --target "$dst" --target-id "$target_id" --collection "$collection" --point "$point"
         --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json" --application "$release")
"${dr[@]}" "${restore[@]}" --apply --authorize "$(authorize "${restore[@]}")" >"$evidence/restore.json"
[[ $("${pgdst[@]}" -At -d "$target_db" -c "SELECT version_num FROM kalillac.alembic_version") == 0034_commercial_checkout_fence ]]
echo "step 5: restored into an isolated cluster" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 6. qualification before any service
qualify=(python -I -B deploy/release/restorecheck.py --socket "$dst/socket" --port "$dst_port" --database "$target_db"
         --revision 0034_commercial_checkout_fence --fenced-role kalillac_app --fenced-role kalillac_registration
         --fenced-role kalillac_migrate
         --empty-table finance_ledger_buckets --empty-table finance_reservations --empty-table finance_unsafe_latches
         --empty-table finance_provider_buckets --empty-table finance_account_buckets --empty-table finance_spending_holds
         --empty-table finance_operator_actions --empty-table billing_cases)
"${qualify[@]}" | tee "$evidence/qualify.txt"
grep -qx RESTORE_QUALIFIED "$evidence/qualify.txt"
"${pgdst[@]}" -d postgres -c "ALTER ROLE kalillac_app LOGIN" >/dev/null
if "${qualify[@]}" >"$evidence/qualify-unfenced.txt"; then echo "qualified while a fenced role could log in"; exit 1; fi
grep -q "^RESTORE_REFUSED fenced_roles_that_can_log_in" "$evidence/qualify-unfenced.txt"
echo "step 6: restored database qualified with the fence in place; refused once a fenced role could log in" | tee -a "$evidence/steps.txt"
printf '%s\n' "$GITHUB_SHA" >"$evidence/commit.txt"
echo "LAUNCH_SCHEMA_REHEARSAL_OK"
