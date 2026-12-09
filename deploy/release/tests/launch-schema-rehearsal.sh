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
#      it reaches 0039; the release digest recorded and different;
#   5. the production commercial preflight (commercialcheck.py catalog) and migrationcheck.py through the migration
#      login acting as the owner role (session and effective role checked): exactly this release's commercial
#      catalog and routines, on this database; refused for a direct read without the owner role, a login that is
#      not a member of the owner, a superuser login and another owner setting;
#   5c. the C1/C2 commercial state: a live subscription, a pending Checkout and an open dispute, and V1 ACTIVATED
#      by the real operator transition (tools/v1_security_transition.py activate: E1a, S and P logins, the latch
#      bound to this deployment and release);
#   6. a matched DR point at 0039 under the fence, bound the same way;
#   7. both points restored into isolated, non-listening clusters whose application roles are NOLOGIN, and
#      restorecheck.py run on each with the recovery operator's SIGNED reconciliation evidence: RESTORE_QUALIFIED
#      at 0015 and at 0039; refused with evidence for another point, with tampered evidence, and once a fenced
#      role can log in (no service before qualification). The activated 0039 point is restored with the source
#      cluster's roles as an operator recreates them (pg_dumpall --roles-only: memberships and the OLD verifiers),
#      fenced, and qualified only with evidence reconciling exactly its obligations (refused unreconciled,
#      mismatched, or with S able to log in). Then its recovery: R and A rotated (the window's part), the latch
#      rebound by tools/v1_security_transition.py rebind with the recovery deployment's NEW S and P credentials
#      (refused with S's restored one; interrupted after its commit, fenced again, redone, then resumed unchanged;
#      refused while a login reaches P by SET ROLE only), the outstanding payments listed through R alone (dry run,
#      no Stripe call), P reinstating the changed customer over its new login (the closed one refused), then S
#      resetting its password once (C3: the restore gate holds until then; the closed customer gets no token) and
#      issuing a session with the new credential only; every restored credential (R, S, P) refused.
#      What the V1 classifier finds is recorded, never gated on, before the backup, after the restore and after
#      the rotation (v1-stage-*.txt: the check command, its unmet requirements as fixed identifiers); a refused
#      rebind names both the restored state's and the rebound state's.
#      The IN-list checks both catalogs compare exactly are read on the real databases (restored_constraints.py):
#      as built on the source; a reviewed rendering after the restore, with negative controls (an added, altered or
#      reordered value, a dropped, unreviewed or unvalidated check: each refused; rebuilt as built: unchanged). The
#      commercial catalog is checked on the restored database as in step 5 (the migration login acting as the owner,
#      LOGIN for that check only, then its restored state back). These run before the rebind; their failures are
#      reported after step 7, so one run also shows what the rest of the recovery does.
#   8. runtime access bound to the release: lib.sh rotate_runtime_credentials (as window.sh runs it) gives each
#      post-migration role a new password in its own credential file and only its SCRAM verifier to the server;
#      per role, the new password logs in over TCP (libpq and psycopg), the previous one is refused on both, the
#      stored verifier is no password, and the unix socket (peer) admits neither.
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
conf=/etc/kalillac-rehearsal-${GITHUB_RUN_ID:-0}-$$
# Every read the rehearsal itself makes is bounded: a wait on a lock or a stuck statement fails the run, never
# hangs it. Progress markers name the operation in flight when anything stops (uploaded on failure too).
bounded=(timeout --signal=TERM --kill-after=5s 90s env PGOPTIONS="-c lock_timeout=20s -c statement_timeout=60s")
progress() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$evidence/progress.txt"; }
pgsrc=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$src/socket" -p "$src_port" -U "$OS_USER")
redact() {   # no credentials, URLs with credentials, or long tokens leave the runner
    sed -E 's#(postgres(ql)?(\+psycopg)?://)[^ @/]*@#\1<redacted>@#g; s/SCRAM-SHA-256\$[^[:space:]'"'"'"]*/SCRAM-SHA-256$<redacted>/g; s/[0-9A-Za-z_=-]{32,}/<redacted>/g; s/(PASSWORD|password)[^,;)]*/\1 <redacted>/g'
}
diagnose() {   # sanitized failure evidence: states, waits and locks, never query text; every query bounded
    local out=$evidence/failure
    mkdir -p "$out" || return 0
    tail -n 30 "$evidence/progress.txt" >"$out/progress-last.txt" 2>/dev/null || true
    if [[ -f $src/pg/postmaster.pid ]]; then
        "${bounded[@]}" "${pgsrc[@]}" -d postgres -c "SELECT pid, usename, application_name, backend_type, state,
            wait_event_type, wait_event, pg_catalog.pg_blocking_pids(pid) AS blocked_by,
            date_trunc('second', now() - xact_start) AS in_transaction_for,
            date_trunc('second', now() - state_change) AS in_state_for
            FROM pg_catalog.pg_stat_activity ORDER BY pid" >"$out/activity.txt" 2>&1 || true
        "${bounded[@]}" "${pgsrc[@]}" -d "$db" -c "SELECT l.pid, l.locktype, l.database,
            CASE WHEN l.relation IS NULL THEN NULL ELSE l.relation::regclass::text END AS relation, l.mode, l.granted
            FROM pg_catalog.pg_locks l WHERE l.locktype NOT IN ('virtualxid', 'transactionid') OR NOT l.granted
            ORDER BY l.granted, l.pid" >"$out/locks.txt" 2>&1 || true
    fi
    local log
    for log in blocked migrate holder migrate-restored15; do
        [[ -f $work/$log.log ]] || continue
        grep -Ei 'error|timeout|lock|cancel|fatal|running upgrade' "$work/$log.log" | redact | tail -n 40 >"$out/$log.txt" || true
    done
    [[ -f $work/source.log ]] && grep -E 'still waiting|acquired|deadlock|Process holding|lock timeout|canceling statement|terminating' \
        "$work/source.log" | redact | tail -n 60 >"$out/server.txt" || true
    return 0
}
stop() {
    local rc=$?
    trap - EXIT
    if ((rc != 0)); then
        progress "failed (exit $rc): collecting sanitized diagnostics" || true
        echo "rehearsal failed (exit $rc); last progress: $(tail -n 1 "$evidence/progress.txt" 2>/dev/null || true)"
        diagnose || true
    fi
    [[ $mounted == yes ]] && sudo umount -- "$snapshot"
    sudo rm -rf -- "$conf"
    for root in "$src" "$dst15" "$dst34"; do
        [[ -f $root/pg/postmaster.pid ]] && "$bin/pg_ctl" -D "$root/pg" -m immediate -w stop >/dev/null
    done
    git worktree remove --force "$previous" >/dev/null 2>&1 || true
    return "$rc"
}
trap stop EXIT
# The workflow's outer timeout sends TERM: exit through stop(), so the diagnostics are collected and uploaded.
trap 'exit 143' TERM INT HUP
mkdir -p "$src/socket" "$dst15/socket" "$dst34/socket" "$vault" "$collection" "$snapshot" "$evidence" "$src/files"
git worktree add -q --detach "$previous" "$PREVIOUS"
for root in "$src" "$dst15" "$dst34"; do
    "$bin/initdb" -D "$root/pg" -U "$OS_USER" --auth-local=peer --auth-host=scram-sha-256 --no-locale --encoding=UTF8 >/dev/null
done
# The source accepts the migration login over loopback (password); the targets never listen on TCP.
"$bin/pg_ctl" -D "$src/pg" -l "$work/source.log" -o "-c listen_addresses=127.0.0.1 -k $src/socket -p $src_port -c log_lock_waits=on" -w start >/dev/null
"$bin/pg_ctl" -D "$dst15/pg" -l "$work/target-0015.log" -o "-c listen_addresses='' -k $dst15/socket -p $dst15_port" -w start >/dev/null
"$bin/pg_ctl" -D "$dst34/pg" -l "$work/target-0034.log" -o "-c listen_addresses='' -k $dst34/socket -p $dst34_port" -w start >/dev/null
pg15=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$dst15/socket" -p "$dst15_port" -U "$OS_USER")
pg34=("$bin/psql" -X -q -v ON_ERROR_STOP=1 -h "$dst34/socket" -p "$dst34_port" -U "$OS_USER")
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
progress "started at $GITHUB_SHA"

# ---------------------------------------------------------------- 1. every mandatory role, and 0015
progress "step 1: started"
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
        KALILLAC_DB_ENABLED=1 KALILLAC_DATABASE_URL="${MIGRATION_URL:-postgresql+psycopg://kalillac_migrate:$password@127.0.0.1:$src_port/$db}" \
        KALILLAC_MIGRATION_OWNER_ROLE=kalillac_owner KALILLAC_MIGRATION_APP_ROLE=kalillac_app \
        KALILLAC_MIGRATION_REGISTRATION_ROLE=kalillac_registration KALILLAC_V1_SECURITY_SERVICE_ROLE=kalillac_v1_service \
        KALILLAC_V1_SECURITY_EXECUTOR_ROLE=kalillac_v1_executor KALILLAC_V1_SECURITY_OPERATOR_ROLE=kalillac_v1_operator \
        KALILLAC_ADMIN_ROLE=kalillac_admin \
        "$@"
}
alembic_at() {   # ALEMBIC_LIMIT (e.g. 120s) bounds the whole run: TERM, then KILL 10 s later
    local tree=$1; shift
    progress "alembic $* (${tree##*/}) starting"
    (cd "$tree/candidate" && migration_env ${ALEMBIC_LIMIT:+timeout --signal=TERM --kill-after=10s "$ALEMBIC_LIMIT"} \
        "$(command -v python)" -B -m alembic -c alembic.ini "$@")
}
revision() { "${bounded[@]}" "${pgsrc[@]}" -At -d "$db" -c "SELECT string_agg(version_num, ',') FROM kalillac.alembic_version"; }
digest_sql=$(DB_SCHEMA=kalillac bash -c 'source deploy/release/lib.sh; DB_SCHEMA=kalillac; schema_digest_sql')
digest() { "${bounded[@]}" "${pgsrc[@]}" -At -d "$db" -c "$digest_sql"; }
ALEMBIC_LIMIT=300s alembic_at "$previous" upgrade 0015_finance_ledger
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
progress "step 2: started"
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
progress "step 3: started"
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
    progress "recovery point $point: creating"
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
progress "step 4: started"
# The holder takes ACCESS EXCLUSIVE on kalillac.users under its own bounded lock_timeout, and is confirmed to hold
# it (pg_locks, granted, by its application_name) before the migration starts; the migration is bounded by its own
# lock_timeout and, outside it, by ALEMBIC_LIMIT. The lock is released and the holder confirmed gone BEFORE the
# revision and the schema digest are read (both bounded): the digest's catalog functions can wait on that lock.
holder_app=kalillac-rehearsal-holder
holder_locks() {   # granted ACCESS EXCLUSIVE locks on kalillac.users held by the holder's session
    "${bounded[@]}" "${pgsrc[@]}" -At -d "$db" -c "SELECT count(*) FROM pg_catalog.pg_locks l
        JOIN pg_catalog.pg_stat_activity a ON a.pid = l.pid
        WHERE a.application_name = '$holder_app' AND l.locktype = 'relation' AND l.granted
          AND l.mode = 'AccessExclusiveLock' AND l.relation = 'kalillac.users'::regclass"
}
holder_sessions() {
    "${bounded[@]}" "${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE application_name = '$holder_app'"
}
fifo=$work/holder
mkfifo "$fifo"
progress "step 4: holder starting"
PGAPPNAME=$holder_app PGOPTIONS="-c lock_timeout=10s" "${pgsrc[@]}" -d "$db" <"$fifo" >"$work/holder.log" 2>&1 &
holder=$!
exec {hold}>"$fifo"
printf 'BEGIN;\nLOCK TABLE kalillac.users IN ACCESS EXCLUSIVE MODE;\nSELECT 1;\n' >&"$hold"
held=no
for _ in $(seq 1 60); do
    [[ $(holder_locks) == 1 ]] && { held=yes; break; }
    kill -0 "$holder" 2>/dev/null || break
    sleep 0.25
done
[[ $held == yes ]] || { echo "the lock holder did not acquire ACCESS EXCLUSIVE on kalillac.users"; exit 1; }
progress "step 4: holder has the lock; blocked migration starting"
started=$SECONDS
blocked_rc=0
PGOPTIONS="-c lock_timeout=3s -c statement_timeout=0" ALEMBIC_LIMIT=120s alembic_at "$release" upgrade 0039_billing_closure_guard \
    >"$work/blocked.log" 2>&1 || blocked_rc=$?
elapsed=$((SECONDS - started))
progress "step 4: blocked migration ended (exit $blocked_rc) after ${elapsed}s"
((blocked_rc != 0)) || { echo "the migration passed a held lock"; exit 1; }
((blocked_rc != 124 && blocked_rc != 137)) || { echo "the blocked migration did not stop on its lock_timeout within 120s"; exit 1; }
grep -q "lock timeout" "$work/blocked.log" || { echo "the blocked migration failed, but not on its lock timeout"; exit 1; }
((elapsed < 60))
[[ $(holder_locks) == 1 ]] || { echo "the lock was no longer held when the migration failed"; exit 1; }
progress "step 4: releasing the lock"
printf 'ROLLBACK;\n' >&"$hold"
exec {hold}>&-
for _ in $(seq 1 60); do
    kill -0 "$holder" 2>/dev/null || break
    sleep 0.25
done
if kill -0 "$holder" 2>/dev/null; then
    "${bounded[@]}" "${pgsrc[@]}" -At -d postgres -c "SELECT count(pg_catalog.pg_terminate_backend(pid))
        FROM pg_catalog.pg_stat_activity WHERE application_name = '$holder_app'" >/dev/null || true
    kill -TERM "$holder" 2>/dev/null || true
    echo "the lock holder did not end within 15s of its ROLLBACK"; exit 1
fi
wait "$holder"
gone=no
for _ in $(seq 1 40); do
    [[ $(holder_sessions) == 0 ]] && { gone=yes; break; }
    sleep 0.25
done
[[ $gone == yes ]] || { echo "the lock holder's session is still open"; exit 1; }
progress "step 4: holder gone; reading the revision and the schema digest"
[[ $(revision) == 0015_finance_ledger ]] || { echo "the blocked migration changed the revision"; exit 1; }
[[ $(digest) == "$source_schema" ]] || { echo "the blocked migration changed the schema"; exit 1; }
echo "step 4: blocked migration stopped after ${elapsed}s by lock_timeout; database still exactly the source state" | tee -a "$evidence/steps.txt"
PGOPTIONS="-c lock_timeout=30s -c statement_timeout=0" ALEMBIC_LIMIT=600s alembic_at "$release" upgrade 0039_billing_closure_guard \
    >"$work/migrate.log" 2>&1
progress "step 4: migrated; reading the revision and the schema digest"
[[ $(revision) == 0039_billing_closure_guard ]]
release_schema=$(digest)
[[ $release_schema =~ ^[0-9a-f]{64}$ && $release_schema != "$source_schema" ]]
[[ $("${pgsrc[@]}" -At -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname IN ('kalillac_app', 'kalillac_registration') AND rolcanlogin") == 0 ]]
printf 'source_schema=%s\nrelease_schema=%s\n' "$source_schema" "$release_schema" >"$evidence/schema-digests.txt"
echo "step 4: migrated to 0039 under the fence; release schema $release_schema" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 5. the production commercial preflight
progress "step 5: started"
# The schema belongs to the NOLOGIN owner: the migration login reads it only by SET ROLE through its explicit
# membership, never directly, and never as a superuser or a login without that membership.
db_oid=$("${pgsrc[@]}" -At -d postgres -c "SELECT oid FROM pg_database WHERE datname = '$db'")
py=$(command -v python)
accepted="^COMMERCIAL_CHECK_OK catalog identity=$db:$db_oid:$src_port:[0-9]+ .* session_user=kalillac_migrate effective_role=kalillac_owner$"
catalog_as() {   # catalog_as <login> <owner role> <evidence name>: the catalog check with that login and owner setting
    migration_env env KALILLAC_DATABASE_URL="postgresql+psycopg://$1:$password@127.0.0.1:$src_port/$db" \
        KALILLAC_MIGRATION_OWNER_ROLE="$2" "$py" -I -B deploy/release/commercialcheck.py catalog "$py" "$release/candidate" \
        >"$evidence/$3" || true
}
login_as() {     # login_as <login> <owner role> <evidence name>: migrationcheck.py, as window.sh runs it
    migration_env env KALILLAC_DATABASE_URL="postgresql+psycopg://$1:$password@127.0.0.1:$src_port/$db" \
        KALILLAC_MIGRATION_OWNER_ROLE="$2" "$py" -I -B deploy/release/migrationcheck.py "$release/candidate" \
        >"$evidence/$3" || true
}
shows()  { grep -Eq -- "$2" "$evidence/$1" || { echo "$1 does not show: $2"; exit 1; }; }
denies() { [[ -s $evidence/$1 ]] && ! grep -Eq -- "$2" "$evidence/$1" || { echo "$1 shows what it must not: $2"; exit 1; }; }
nonce=$(openssl rand -hex 16)
"${pgsrc[@]}" -d postgres -c "ALTER DATABASE $db SET kalillac.window_nonce = '$nonce'" >/dev/null
# positive: the migration login, acting as the owner
catalog_as kalillac_migrate kalillac_owner commercial-catalog.txt
cat "$evidence/commercial-catalog.txt"
shows commercial-catalog.txt "$accepted"
login_as kalillac_migrate kalillac_owner migration-login.json
python -I - "$evidence/migration-login.json" "$db" "$db_oid" "$nonce" <<'PY'
import json, sys
v = json.loads(open(sys.argv[1]).read().splitlines()[-1])
want = {"session_user": "kalillac_migrate", "current_user": "kalillac_owner", "login_superuser": False,
        "database": sys.argv[2], "database_oid": sys.argv[3], "nonce": sys.argv[4],
        "revision": "0039_billing_closure_guard"}
bad = sorted(k for k in want if v.get(k) != want[k])
assert not bad and "error" not in v, ("migrationcheck", bad, v.get("error"))
PY
# negative 1 (the defect this corrects): the login itself cannot read the owner's schema
if PGPASSWORD=$password "$bin/psql" -X -At -h 127.0.0.1 -p "$src_port" -U kalillac_migrate -d "$db" \
    -c 'SELECT version_num FROM kalillac.alembic_version' >/dev/null 2>&1; then
    echo "the migration login reads the owner's schema without assuming the owner role"; exit 1
fi
# negative 2: a login that may connect but is not a member of the owner; negative 3: a superuser login
"${pgsrc[@]}" -d postgres <<SQL >/dev/null
CREATE ROLE kalillac_probe_nonmember LOGIN PASSWORD '$password' NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kalillac_probe_super LOGIN SUPERUSER PASSWORD '$password';
GRANT CONNECT ON DATABASE $db TO kalillac_probe_nonmember;
SQL
catalog_as kalillac_probe_nonmember kalillac_owner catalog-nonmember.txt
shows catalog-nonmember.txt '^COMMERCIAL_CHECK_FAILED catalog role: '
login_as kalillac_probe_nonmember kalillac_owner login-nonmember.json
shows login-nonmember.json '"error"'
catalog_as kalillac_probe_super kalillac_owner catalog-superuser.txt
shows catalog-superuser.txt '^COMMERCIAL_CHECK_FAILED catalog the login is a superuser'
login_as kalillac_probe_super kalillac_owner login-superuser.json
shows login-superuser.json '"login_superuser": true'
# negative 4: an owner setting naming another role the login can reach (owner -> V1 executor), one it cannot
# reach, and an invalid name: never accepted as the migration login acting as the owner
catalog_as kalillac_migrate kalillac_v1_executor catalog-other-owner.txt
denies catalog-other-owner.txt "$accepted"
catalog_as kalillac_migrate kalillac_app catalog-unrelated-owner.txt
denies catalog-unrelated-owner.txt "$accepted"
login_as kalillac_migrate kalillac_v1_executor login-other-owner.json
denies login-other-owner.json '"current_user": "kalillac_owner"'
catalog_as kalillac_migrate 'kalillac_owner;' catalog-invalid-owner.txt
shows catalog-invalid-owner.txt '^COMMERCIAL_CHECK_FAILED catalog'
"${pgsrc[@]}" -d postgres <<SQL >/dev/null
ALTER DATABASE $db RESET kalillac.window_nonce;
REVOKE CONNECT ON DATABASE $db FROM kalillac_probe_nonmember;
DROP ROLE kalillac_probe_nonmember;
DROP ROLE kalillac_probe_super;
SQL
echo "step 5: the commercial catalog and routines are exactly this release's, on this database, read by kalillac_migrate acting as kalillac_owner (refused: direct read, non-member login, superuser login, another owner setting)" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 5b. a populated commercial state at 0039
progress "step 5b: started"
# Three customers with live sessions, seeded by the disposable source's superuser (the registration provenance
# guard is lifted for the seed only and restored to ENABLE ALWAYS in the same transaction): U unchanged after the
# point, S whose credentials change after the point, C closed after the point. The 0039 restore must revive none
# of their sessions, never S's restored credential, and never C.
acct_u=00000000-0000-4000-8000-0000000000a1
acct_s=00000000-0000-4000-8000-0000000000a2
acct_c=00000000-0000-4000-8000-0000000000a3
"${pgsrc[@]}" -d "$db" -1 -f - >/dev/null <<'SQL'
ALTER TABLE kalillac.users DISABLE TRIGGER trg_users_registration_provenance;
INSERT INTO kalillac.users (id, email, password_hash, created_at, updated_at, is_active, email_verified_at) VALUES
 ('00000000-0000-4000-8000-0000000000a1', 'unchanged@rehearsal.invalid', 'restored-credential-u', now(), now(), true, now()),
 ('00000000-0000-4000-8000-0000000000a2', 'changed@rehearsal.invalid', 'restored-credential-s', now(), now(), true, now()),
 ('00000000-0000-4000-8000-0000000000a3', 'closed@rehearsal.invalid', 'restored-credential-c', now(), now(), true, now());
ALTER TABLE kalillac.users ENABLE ALWAYS TRIGGER trg_users_registration_provenance;
INSERT INTO kalillac.account_sessions (id, user_id, token_hash, created_at, expires_at)
SELECT ('00000000-0000-4000-8000-0000000000b' || n)::uuid, ('00000000-0000-4000-8000-0000000000a' || n)::uuid,
       encode(sha256(convert_to('rehearsal-session-' || n, 'UTF8')), 'hex'), now(), now() + interval '30 days'
  FROM generate_series(1, 3) AS n;
SQL
[[ $("${pgsrc[@]}" -At -d "$db" -c "SELECT count(*) FROM kalillac.users WHERE is_active") == 3 ]]
[[ $("${pgsrc[@]}" -At -d "$db" -c "SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_users_registration_provenance'") == A ]]
echo "step 5b: three active customers with live sessions seeded at 0039 (the provenance guard restored)" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 5c. obligations, and V1 activated as C1/C2 is
progress "step 5c: started"
# U holds a live subscription and an open dispute; S has a Checkout pending. These are the obligations the restored
# state carries and the recovery evidence must reconcile exactly (restorecheck billing_obligations).
"${pgsrc[@]}" -d "$db" -1 -f - >/dev/null <<'SQL'
INSERT INTO kalillac.account_billing (user_id, stripe_customer_id, stripe_subscription_id, stripe_price_id,
                                      subscription_status, cancel_at_period_end, current_period_end)
VALUES ('00000000-0000-4000-8000-0000000000a1', 'cus_rehearsal_u', 'sub_rehearsal_u', 'price_rehearsal', 'active',
        false, now() + interval '30 days');
INSERT INTO kalillac.account_billing (user_id, stripe_customer_id, checkout_attempt_id, checkout_customer_id,
                                      checkout_attempt_created_at, checkout_session_deadline)
VALUES ('00000000-0000-4000-8000-0000000000a2', 'cus_rehearsal_s', '00000000-0000-4000-8000-0000000000d2',
        'cus_rehearsal_s', now(), now() + interval '1 hour');
INSERT INTO kalillac.billing_cases (id, user_id, kind, provider_object_id, customer_id, provider_status, last_event_id)
VALUES ('00000000-0000-4000-8000-0000000000e1', '00000000-0000-4000-8000-0000000000a1', 'dispute', 'dp_rehearsal_u', 'cus_rehearsal_u', 'needs_response',
        'evt_rehearsal_dispute');
SQL
billing34='{"reconciled": true, "linked_subscriptions": 1, "pending_checkouts": 1, "unsettled_reservations": 0, "open_billing_cases": 1, "closures_in_progress": 0}'
billing34_unreconciled='{"reconciled": false, "linked_subscriptions": 1, "pending_checkouts": 1, "unsettled_reservations": 0, "open_billing_cases": 1, "closures_in_progress": 0}'
billing34_mismatched='{"reconciled": true, "linked_subscriptions": 0, "pending_checkouts": 1, "unsettled_reservations": 0, "open_billing_cases": 1, "closures_in_progress": 0}'
# The operator transition reads only protected files: root-owned, the caller's group, 0440, in root-owned directories.
sudo install -d -o root -g "$(id -g)" -m 0750 "$conf"
protected() {   # protected <path>: stdin into a file the strict protected-file loader accepts
    sudo sh -c 'umask 077; cat >"$1"; chown root:"$2" "$1"; chmod 0440 "$1"' sh "$1" "$(id -g)"
}
v1_password() { python -I -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="))'; }
v1_credential() {   # v1_credential <role> <database instance> <deployment> <password>
    printf '{"format_version": 1, "role": "%s", "database_instance_id": "%s", "deployment_id": "%s", "password": "%s"}' "$@"
}
v1_transition() {   # <admin url file> <S file> <P file> <deployment> <runtime url> <command...>: the real tool, as run
    local admin=$1 service=$2 operator=$3 deployment=$4 url=$5; shift 5
    (cd candidate && migration_env env KALILLAC_DATABASE_URL="$url" KALILLAC_V1_TRANSITION_ADMIN_URL_FILE="$admin" \
        KALILLAC_V1_SERVICE_CREDENTIALS_FILE="$service" KALILLAC_V1_OPERATOR_CREDENTIALS_FILE="$operator" \
        KALILLAC_DEPLOYMENT_ID="$deployment" KALILLAC_V1_OPERATOR_RECORD_FILE="$work/v1-record.jsonl" \
        "$(command -v python)" -B tools/v1_security_transition.py "$@")
}
v1_stage() {   # <admin url file> <stage>: what the classifier finds at this stage (the check command; recorded only)
    v1_transition "$1" "$conf/unused" "$conf/unused" "$deployment" "postgresql+psycopg://unused@127.0.0.1:1/unused" \
        check >"$evidence/v1-stage-$2.txt" 2>/dev/null || true
}
renderings() {   # <admin url file> <as_built|reviewed> <stage> [controls]: the reviewed IN-list check renderings
    (cd candidate && migration_env "$(command -v python)" -B ../deploy/release/tests/restored_constraints.py . "$1" "$2" \
        ${4:+"$4"}) >"$evidence/renderings-$3.txt" 2>/dev/null || echo "IN-list check renderings ($3)" >>"$work/deferred"
}
deployment=launch-schema-rehearsal
instance=$("${pgsrc[@]}" -At -d "$db" -c "SELECT database_instance_id FROM kalillac.account_registration_activation")
s_source=$(v1_password)
p_source=$(v1_password)
v1_credential kalillac_v1_service "$instance" "$deployment" "$s_source" | protected "$conf/source-service.json"
v1_credential kalillac_v1_operator "$instance" "$deployment" "$p_source" | protected "$conf/source-operator.json"
printf '%s' "postgresql+psycopg://$OS_USER@/$db?host=$src/socket&port=$src_port" | protected "$conf/source-admin.url"
# Activation happens with the runtime logins open behind the traffic fence (the classifier needs A to be a login, and
# the tool's own S check reads through R); they are fenced again at once.
"${pgsrc[@]}" -d postgres -c "ALTER ROLE kalillac_app LOGIN; ALTER ROLE kalillac_registration LOGIN" >/dev/null
v1_transition "$conf/source-admin.url" "$conf/source-service.json" "$conf/source-operator.json" "$deployment" \
    "postgresql+psycopg://kalillac_app:$password@127.0.0.1:$src_port/$db" activate --release-sha "$GITHUB_SHA" --apply \
    | tee "$evidence/v1-activate.txt"
"${pgsrc[@]}" -d postgres -c "ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN" >/dev/null
"${pgsrc[@]}" -At -d postgres -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
    WHERE usename IN ('kalillac_app', 'kalillac_registration', 'kalillac_v1_service', 'kalillac_v1_operator')" >/dev/null
[[ $("${pgsrc[@]}" -At -d "$db" -c "SELECT state || ' ' || deployment_id || ' ' || release_sha
      FROM kalillac.account_security_activation") == "active $deployment $GITHUB_SHA" ]]
[[ $("${pgsrc[@]}" -At -d postgres -c "SELECT string_agg(rolname || ':' || rolcanlogin, ' ' ORDER BY rolname) FROM pg_roles
      WHERE rolname IN ('kalillac_v1_service', 'kalillac_v1_operator')") == "kalillac_v1_operator:true kalillac_v1_service:true" ]]
tail -n 1 "$work/v1-record.jsonl" | grep -q '"outcome":"applied"'
v1_stage "$conf/source-admin.url" before-backup
renderings "$conf/source-admin.url" as_built before-backup
echo "step 5c: a live subscription, a pending Checkout and an open dispute; V1 activated (latch active, bound to $deployment)" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 6. a recovery point at 0039
progress "step 6: started"
take_point "$point34" "$GITHUB_SHA" 0039_billing_closure_guard "$release" "$(printf '34%.0s' $(seq 16))"
echo "step 6: recovery point $point34 taken at 0039 under the fence and bound" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 7. restores, qualified before any service
progress "step 7: started"
reconciliation() {   # reconciliation <file> <point> <database> [complete <changed account> <closed account>]
    python -B - "$@" <<'PY'
import json, sys
from datetime import datetime, timezone
import os
out, point, database = sys.argv[1:4]
complete = sys.argv[4:5] == ["complete"]
billing = json.loads(os.environ.get("RECON_BILLING") or json.dumps({
    "reconciled": False, "linked_subscriptions": 0, "pending_checkouts": 0, "unsettled_reservations": 0,
    "open_billing_cases": 0, "closures_in_progress": 0}))
open(out, "w").write(json.dumps({
    "format": "kalillac-restore-reconciliation v1", "point": point, "database": database,
    "prepared_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "post_backup_security": "complete" if complete else "unavailable",
    "security_changed_accounts": sys.argv[5:6] if complete else [], "closed_accounts": sys.argv[6:7] if complete else [],
    "billing": billing}))
PY
    ssh-keygen -q -Y sign -n kalillac-restore-reconciliation -f "$vault/operator" "$1" >/dev/null 2>&1
}
restore_and_qualify() {   # <point> <revision> <checkout> <target dir> <port> <target id> <psql array name>
    local point=$1 rev=$2 checkout=$3 dir=$4 port=$5 target_id=$6 target_db=kalillac_dr_${6:0:16} system
    local -n pgt=$7
    "${pgt[@]}" -d postgres -c "CREATE DATABASE $target_db" >/dev/null
    local billing=""
    if [[ $point == "$point34" ]]; then
        # The source cluster's roles as an operator recreates them for a recovery (pg_dumpall --roles-only: attributes,
        # memberships and the verifiers they had, the activated S and P logins included; recovery itself never
        # exports or provisions roles), then every application login fenced.
        billing=$billing34
        "$bin/pg_dumpall" -h "$src/socket" -p "$src_port" -U "$OS_USER" --roles-only \
            | grep -Ev "^(CREATE|ALTER) ROLE $OS_USER( |;)" >"$work/roles-$point.sql"
        "${pgt[@]}" -d postgres -f "$work/roles-$point.sql" >/dev/null
        for role in $roles kalillac_v1_operator kalillac_admin; do
            "${pgt[@]}" -d postgres -c "ALTER ROLE $role NOLOGIN" >/dev/null
        done
        [[ $("${pgt[@]}" -At -d postgres -c "SELECT count(*) FROM pg_authid WHERE rolname IN ('kalillac_v1_service',
              'kalillac_v1_operator', 'kalillac_app') AND rolpassword LIKE 'SCRAM-SHA-256\$%' AND NOT rolcanlogin") == 3 ]]
    else
        for role in $roles kalillac_v1_operator kalillac_admin; do
            "${pgt[@]}" -d postgres -c "CREATE ROLE $role NOLOGIN NOINHERIT" >/dev/null
        done
    fi
    system=$("${pgt[@]}" -At -d postgres -c "SELECT system_identifier FROM pg_control_system()")
    local -a enroll=(register-target --target "$dir" --target-id "$target_id" --port "$port" --system-id "$system" --user "$OS_USER")
    "${dr[@]}" "${enroll[@]}" --apply --authorize "$(authorize "${enroll[@]}")" >"$evidence/target-$point.json"
    local -a restore=(restore --target "$dir" --target-id "$target_id" --collection "$collection" --point "$point"
                      --allowed-signers "$vault/allowed_signers" --identity "$vault/decrypt" --custody "$vault/custody.json"
                      --application "$checkout")
    "${dr[@]}" "${restore[@]}" --apply --authorize "$(authorize "${restore[@]}")" >"$evidence/restore-$point.json"
    [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT version_num FROM kalillac.alembic_version") == "$rev" ]]
    local -a facts=()
    [[ $point != "$point34" ]] || facts=(complete "$acct_s" "$acct_c")
    RECON_BILLING=$billing reconciliation "$vault/reconciliation-$point.json" "$point" "$target_db" "${facts[@]}"
    local -a empty=(--empty-table finance_ledger_buckets --empty-table finance_reservations --empty-table finance_spending_holds)
    [[ $point == "$point34" ]] || empty+=(--empty-table billing_cases)
    local -a qualify=(python -I -B deploy/release/restorecheck.py --socket "$dir/socket" --port "$port" --database "$target_db"
                      --revision "$rev" --fenced-role kalillac_app --fenced-role kalillac_registration
                      --fenced-role kalillac_migrate --point "$point" --operator-signers "$vault/operator_signers"
                      "${empty[@]}")
    local check
    if [[ $point == "$point34" ]]; then
        # The populated state as restored (live sessions; the changed and the closed customer active): refused.
        if "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" >"$evidence/qualify-populated-$point.txt"; then
            echo "qualified a populated restore with live sessions and unrestricted accounts"; exit 1
        fi
        for check in usable_sessions accounts_unrestricted closed_accounts_active; do
            grep -Eq "^RESTORE_REFUSED( .*)? $check( |$)" "$evidence/qualify-populated-$point.txt"
        done
        # Exactly the statements restorecheck printed, with the evidence's accounts, run as the operator in the
        # isolated restore with every guard in force (identity guard v3 accepts the quarantine transition).
        python -I - "$evidence/qualify-populated-$point.txt" "$acct_s" "$acct_c" >"$work/restrict-$point.sql" <<'PY'
import sys
lines = [l for l in open(sys.argv[1]).read().splitlines() if l.startswith("Invalidation in this isolated restore")]
sql = lines[-1].split(": ", 1)[1]
sql = sql.replace("<the evidence's security-changed accounts>", "ARRAY['%s']::uuid[]" % sys.argv[2])
sql = sql.replace("<the evidence's closed accounts>", "ARRAY['%s']::uuid[]" % sys.argv[3])
assert "<" not in sql and "quarantined_at" in sql and "is_active = false" in sql, sql
print(sql)
PY
        "${pgt[@]}" -d "$target_db" -1 -f "$work/restrict-$point.sql" >/dev/null
        # U active (its session ended); S held recoverable; C inactive.
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT string_agg(id::text || ':' || is_active || ':' || (quarantined_at IS NOT NULL)
              || ':' || password_reset_required || ':' || (password_hash = '!kalillac-restore-reset-required'), ' ' ORDER BY id)
              FROM kalillac.users") == "$acct_u:true:false:false:false $acct_s:true:true:true:true $acct_c:false:false:false:false" ]]
    fi
    "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" | tee "$evidence/qualify-$point.txt"
    grep -qx RESTORE_QUALIFIED "$evidence/qualify-$point.txt"
    grep -q "\"status\": \"restore_qualified\"" "$evidence/qualify-$point.txt"
    # The outcome monitoring records names exactly this point and this restore target (never matched by time).
    grep -q "\"point\": \"$point\", \"revision\": \"$rev\", \"status\": \"restore_qualified\", \"target\": \"$target_db\"" \
        "$evidence/qualify-$point.txt"
    # Negative controls: evidence for the other point; tampered evidence; a fenced role able to log in.
    local other=$point34; [[ $point == "$point34" ]] && other=$point15
    RECON_BILLING=$billing reconciliation "$vault/reconciliation-other-$point.json" "$other" "$target_db" "${facts[@]}"
    if "${qualify[@]}" --reconciliation "$vault/reconciliation-other-$point.json" >"$evidence/qualify-other-$point.txt"; then
        echo "qualified with evidence for another point"; exit 1
    fi
    grep -q "^RESTORE_REFUSED .*recovery_evidence" "$evidence/qualify-other-$point.txt"
    cp "$vault/reconciliation-$point.json" "$vault/tampered-$point.json"
    cp "$vault/reconciliation-$point.json.sig" "$vault/tampered-$point.json.sig"
    sed -i -e 's/"reconciled": false/"reconciled": FLIP/' -e 's/"reconciled": true/"reconciled": false/' \
        -e 's/"reconciled": FLIP/"reconciled": true/' "$vault/tampered-$point.json"
    if cmp -s "$vault/reconciliation-$point.json" "$vault/tampered-$point.json"; then echo "the evidence was not tampered"; exit 1; fi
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
    if [[ $point == "$point34" ]]; then
        # The activated point: qualified with its latch active and the audited rebind named; refused when the
        # evidence does not reconcile exactly its obligations, and when S can log in (not a --fenced-role).
        grep -q '"check": "v1_latch", "ok": true, "value": "active"' "$evidence/qualify-$point.txt"
        grep -q "v1_security_transition.py rebind" "$evidence/qualify-$point.txt"
        grep -q '"linked_subscriptions": "1", "open_billing_cases": "1", "pending_checkouts": "1"' "$evidence/qualify-$point.txt"
        local wrong n=0
        for wrong in "$billing34_unreconciled" "$billing34_mismatched"; do
            n=$((n + 1))
            RECON_BILLING=$wrong reconciliation "$vault/reconciliation-billing$n-$point.json" "$point" "$target_db" "${facts[@]}"
            if "${qualify[@]}" --reconciliation "$vault/reconciliation-billing$n-$point.json" >"$evidence/qualify-billing$n-$point.txt"; then
                echo "qualified with obligations the evidence does not reconcile exactly"; exit 1
            fi
            grep -qx "RESTORE_REFUSED billing_obligations" "$evidence/qualify-billing$n-$point.txt"
        done
        "${pgt[@]}" -d postgres -c "ALTER ROLE kalillac_v1_service LOGIN" >/dev/null
        if "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" >"$evidence/qualify-s-login-$point.txt"; then
            echo "qualified while S could log in"; exit 1
        fi
        grep -qx "RESTORE_REFUSED v1_authority_logins" "$evidence/qualify-s-login-$point.txt"
        "${pgt[@]}" -d postgres -c "ALTER ROLE kalillac_v1_service NOLOGIN" >/dev/null
        # A login holding P only through SET ROLE (no inherited privilege: has_function_privilege says no) can still
        # SET ROLE kalillac_v1_operator and reinstate an account: refused too, then removed.
        "${pgt[@]}" -d postgres -v ON_ERROR_STOP=1 -q >/dev/null <<'SQL'
CREATE ROLE kalillac_rehearsal_set_role LOGIN NOINHERIT;
GRANT kalillac_v1_operator TO kalillac_rehearsal_set_role WITH INHERIT FALSE, SET TRUE;
SQL
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT has_function_privilege('kalillac_rehearsal_set_role',
              'kalillac.v1_reinstate(uuid, uuid)', 'EXECUTE') || ' ' || pg_has_role('kalillac_rehearsal_set_role',
              'kalillac_v1_operator', 'SET')") == "false true" ]]
        if "${qualify[@]}" --reconciliation "$vault/reconciliation-$point.json" >"$evidence/qualify-set-role-$point.txt"; then
            echo "qualified while a login could SET ROLE to P"; exit 1
        fi
        grep -Eq "^RESTORE_REFUSED( .*)? v1_authority_logins( |$)" "$evidence/qualify-set-role-$point.txt"
        "${pgt[@]}" -d postgres -c "DROP ROLE kalillac_rehearsal_set_role" >/dev/null
        printf '%s' "postgresql+psycopg://$OS_USER@/$target_db?host=$dir/socket&port=$port" | protected "$conf/target-admin.url"
        v1_stage "$conf/target-admin.url" after-restore

        # Recovery, after qualification and before any service. The target now listens on loopback only.
        "$bin/pg_ctl" -D "$dir/pg" -m fast -w restart -o "-c listen_addresses=127.0.0.1 -k $dir/socket -p $port" >/dev/null
        # The release window's part (lib.sh rotate_runtime_credentials, unfence_only): R and A get NEW passwords, only
        # their SCRAM verifiers sent, and LOGIN; R's restored password is refused.
        local r_new a_new verifier pair role new old target records recovery=launch-schema-recovery
        # The qualified restore target (cluster system identifier and database oid), as restorecheck named it.
        target=$("${pgt[@]}" -At -d "$target_db" -c "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text
              || ':' || d.oid::text FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()")
        grep -q "\"check\": \"target_identity\", \"ok\": true, \"value\": \"$target\"" "$evidence/qualify-$point.txt"
        r_new=$(openssl rand -hex 32)
        a_new=$(openssl rand -hex 32)
        for pair in "kalillac_app:$r_new" "kalillac_registration:$a_new"; do
            verifier=$(printf '%s' "${pair#*:}" | bash -c 'source deploy/release/lib.sh; scram_verifier')
            "${pgt[@]}" -d postgres >/dev/null <<<"ALTER ROLE ${pair%%:*} LOGIN PASSWORD '$verifier';"
        done
        if PGPASSWORD=$password "$bin/psql" -X -h 127.0.0.1 -p "$port" -U kalillac_app -d "$target_db" -c 'SELECT 1' >/dev/null 2>&1; then
            echo "the restored runtime password logs in"; exit 1
        fi
        v1_stage "$conf/target-admin.url" after-rotation
        renderings "$conf/target-admin.url" reviewed after-rotation controls
        # The commercial catalog on the restored database, read as step 5 reads it: the migration login acting as the
        # owner, never a superuser. Fenced here, the login gets a fresh password and LOGIN for this check alone, then
        # exactly its restored state back (NOLOGIN, the restored verifier) and no session left.
        local m_new m_saved m_state m_restore="PASSWORD NULL"
        m_state="SELECT md5(rolcanlogin::text || ':' || coalesce(rolpassword, '')) FROM pg_authid WHERE rolname = 'kalillac_migrate'"
        m_saved=$("${pgt[@]}" -At -d postgres -c "$m_state")
        m_new=$(openssl rand -hex 32)
        [[ $("${pgt[@]}" -At -d postgres -c "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = 'kalillac_migrate'") == t ]] \
            || m_restore="PASSWORD '$("${pgt[@]}" -At -d postgres -c "SELECT rolpassword FROM pg_authid WHERE rolname = 'kalillac_migrate'")'"
        verifier=$(printf '%s' "$m_new" | bash -c 'source deploy/release/lib.sh; scram_verifier')
        "${pgt[@]}" -d postgres >/dev/null <<<"ALTER ROLE kalillac_migrate LOGIN PASSWORD '$verifier';"
        migration_env env KALILLAC_DATABASE_URL="postgresql+psycopg://kalillac_migrate:$m_new@127.0.0.1:$port/$target_db" \
            KALILLAC_MIGRATION_OWNER_ROLE=kalillac_owner "$py" -I -B deploy/release/commercialcheck.py catalog "$py" \
            "$release/candidate" >"$evidence/commercial-catalog-restored.txt" 2>/dev/null || true
        "${pgt[@]}" -d postgres >/dev/null <<<"ALTER ROLE kalillac_migrate NOLOGIN $m_restore;"
        "${pgt[@]}" -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'kalillac_migrate'" >/dev/null
        [[ $("${pgt[@]}" -At -d postgres -c "$m_state") == "$m_saved" ]]
        unset m_new m_restore
        cat "$evidence/commercial-catalog-restored.txt"
        grep -Eq "^COMMERCIAL_CHECK_OK catalog identity=$target_db:[0-9]+:$port:[0-9]+ .* session_user=kalillac_migrate effective_role=kalillac_owner\$" \
            "$evidence/commercial-catalog-restored.txt" || echo "the commercial catalog after the restore" >>"$work/deferred"
        # S and P: the audited rebind with the recovery deployment's NEW credential files; refused with S's restored one.
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT database_instance_id FROM kalillac.account_registration_activation") == "$instance" ]]
        local s_new p_new runtime_url="postgresql+psycopg://kalillac_app:$r_new@127.0.0.1:$port/$target_db"
        s_new=$(v1_password)
        p_new=$(v1_password)
        v1_credential kalillac_v1_service "$instance" "$recovery" "$s_new" | protected "$conf/recovery-service.json"
        v1_credential kalillac_v1_operator "$instance" "$recovery" "$p_new" | protected "$conf/recovery-operator.json"
        v1_credential kalillac_v1_service "$instance" "$recovery" "$s_source" | protected "$conf/restored-service.json"
        # Only the qualified target: an administrative URL reaching another database of the cluster, or another
        # target named, is refused before anything is recorded or changed.
        printf '%s' "postgresql+psycopg://$OS_USER@/postgres?host=$dir/socket&port=$port" | protected "$conf/other-admin.url"
        records=$(wc -l <"$work/v1-record.jsonl")
        if v1_transition "$conf/other-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
                "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" --apply >"$evidence/v1-rebind-substituted.txt"; then
            echo "rebind accepted another database than the qualified restore target"; exit 1
        fi
        grep -q "does not reach the qualified restore target" "$evidence/v1-rebind-substituted.txt"
        if v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
                "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "${target%%:*}:1" --apply \
                >"$evidence/v1-rebind-other-target.txt"; then
            echo "rebind accepted another restore target than the qualified one"; exit 1
        fi
        grep -q "does not reach the qualified restore target" "$evidence/v1-rebind-other-target.txt"
        [[ $(wc -l <"$work/v1-record.jsonl") == "$records" ]]
        if v1_transition "$conf/target-admin.url" "$conf/restored-service.json" "$conf/recovery-operator.json" "$recovery" \
                "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" --apply >"$evidence/v1-rebind-restored.txt"; then
            echo "rebind accepted S's restored credential"; exit 1
        fi
        grep -q "restored with the database" "$evidence/v1-rebind-restored.txt"
        v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
            "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" | tee "$evidence/v1-rebind-dry.txt"
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT deployment_id FROM kalillac.account_security_activation") == "$deployment" ]]
        # Interrupted after the rebind commit: the service login fails (the runtime URL carries a wrong password), so
        # S and P are fenced again, NOLOGIN with no password, while the committed binding names the recovery.
        if v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
                "postgresql+psycopg://kalillac_app:not-$r_new@127.0.0.1:$port/$target_db" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" \
                --apply >"$evidence/v1-rebind-interrupted.txt"; then
            echo "rebind verified a service login that cannot log in"; exit 1
        fi
        tail -n 1 "$work/v1-record.jsonl" | grep -q '"action":"v1_transition_rebind".*"outcome":"failed_and_refenced"'
        [[ $("${pgt[@]}" -At -d postgres -c "SELECT string_agg(rolname || ':' || rolcanlogin || ':' || (rolpassword IS NULL), ' '
              ORDER BY rolname) FROM pg_authid WHERE rolname IN ('kalillac_v1_service', 'kalillac_v1_operator')") \
              == "kalillac_v1_operator:false:true kalillac_v1_service:false:true" ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT deployment_id FROM kalillac.account_security_activation") == "$recovery" ]]
        # The rerun, with this deployment's own operator record, rebinds the fenced-again state.
        v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
            "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" --apply | tee "$evidence/v1-rebind.txt"
        tail -n 1 "$work/v1-record.jsonl" | grep -q '"action":"v1_transition_rebind".*"outcome":"applied"'
        # Interrupted after the commit and before the outcome was recorded: the rerun verifies and changes nothing.
        v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
            "$runtime_url" rebind --release-sha "$GITHUB_SHA" --expect-target "$target" --apply | tee "$evidence/v1-rebind-resumed.txt"
        tail -n 1 "$work/v1-record.jsonl" | grep -q '"action":"v1_transition_rebind".*"outcome":"resumed"'
        v1_transition "$conf/target-admin.url" "$conf/recovery-service.json" "$conf/recovery-operator.json" "$recovery" \
            "$runtime_url" check | tee "$evidence/v1-check-recovered.txt"
        grep -q '"state": "active"' "$evidence/v1-check-recovered.txt"
        # Outstanding payments, before any service: the dry run lists them through R alone (no Stripe call); U's live
        # subscription and S's pending Checkout. The handoff applies it (--apply --expect-stripe-mode) in the service's
        # context; Stripe is never called here.
        # On the qualified target only, read through R itself; every account examined (bounded pages, no limit).
        (cd candidate && migration_env env KALILLAC_DATABASE_URL="$runtime_url" "$(command -v python)" -B \
            tools/billing_reconcile_all.py --include-active --expect-target "$target") | tee "$evidence/reconcile-dry-run.txt"
        grep -q "^$acct_u " "$evidence/reconcile-dry-run.txt"
        grep -q "^$acct_s .*checkout_pending" "$evidence/reconcile-dry-run.txt"
        grep -Eq "^enumeration: complete scanned=([0-9]+) total=\\1 pages=[0-9]+ target=$target\$" "$evidence/reconcile-dry-run.txt"
        grep -q "^dry run: 2 accounts need attention" "$evidence/reconcile-dry-run.txt"
        if (cd candidate && migration_env env KALILLAC_DATABASE_URL="$runtime_url" "$(command -v python)" -B \
                tools/billing_reconcile_all.py --include-active --expect-target "${target%%:*}:1") \
                >"$evidence/reconcile-other-target.txt"; then
            echo "the reconciliation ran on another restore target than the qualified one"; exit 1
        fi
        grep -qx "REFUSED: target_mismatch" "$evidence/reconcile-other-target.txt"
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT state || ' ' || deployment_id || ' ' || release_sha
              FROM kalillac.account_security_activation") == "active $recovery $GITHUB_SHA" ]]
        for pair in "kalillac_v1_service:$s_new:$s_source" "kalillac_v1_operator:$p_new:$p_source"; do
            IFS=: read -r role new old <<<"$pair"
            PGPASSWORD=$new "$bin/psql" -X -At -h 127.0.0.1 -p "$port" -U "$role" -d "$target_db" -c 'SELECT current_user' | grep -qx "$role"
            if PGPASSWORD=$old "$bin/psql" -X -h 127.0.0.1 -p "$port" -U "$role" -d "$target_db" -c 'SELECT 1' >/dev/null 2>&1; then
                echo "$role: the restored credential logs in"; exit 1
            fi
        done
        # The restricted, audited customer recovery, by P over its NEW login: P reinstates S (v1_reinstate, event
        # account_reinstate); S's sessions stay ended and its restored credential stays unusable until a reset. C,
        # closed after the point, is refused: nothing revives it.
        [[ $(PGPASSWORD=$p_new "$bin/psql" -X -q -v ON_ERROR_STOP=1 -At -h 127.0.0.1 -p "$port" -U kalillac_v1_operator \
              -d "$target_db" -f - <<SQL
SELECT outcome FROM kalillac.v1_reinstate('00000000-0000-4000-8000-0000000000c2', '$acct_s');
SELECT outcome FROM kalillac.v1_reinstate('00000000-0000-4000-8000-0000000000c3', '$acct_c');
SQL
) == $'reinstated\nnot_quarantined' ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT count(*) FROM kalillac.account_security_events
              WHERE event_type = 'account_reinstate' AND user_id = '$acct_s'") == 1 ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT string_agg(id::text || ':' || is_active || ':' || (quarantined_at IS NOT NULL)
              || ':' || password_reset_required || ':' || (password_hash = '!kalillac-restore-reset-required'), ' ' ORDER BY id)
              FROM kalillac.users WHERE id <> '$acct_u'") == "$acct_s:true:false:true:true $acct_c:false:false:false:false" ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT count(*) FROM kalillac.account_sessions s JOIN kalillac.users u ON u.id = s.user_id
              WHERE s.revoked_at IS NULL AND s.expires_at > now()
              AND (u.sessions_valid_after IS NULL OR s.created_at > u.sessions_valid_after)") == 0 ]]
        # The reinstated customer's way back (C3: account recovery), as the application runs it through S over its
        # NEW login: no session while the restore gate holds, whatever credential is presented; a reset token for
        # the verified, reinstated account only (never the closed one); the reset with a new argon2id hash; the
        # token never accepted twice; then a new session with the new credential only, the old ones staying ended.
        local reset_token reset_digest new_hash session_digest
        reset_token=$(python -I -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="))')
        reset_digest=$(printf '%s' "$reset_token" | sha256sum | cut -d' ' -f1)
        session_digest=$(openssl rand -hex 32)
        new_hash=$(python -c 'from argon2 import PasswordHasher; print(PasswordHasher().hash("rehearsal-new-credential"))')
        [[ $new_hash == '$argon2id$'* ]]
        PGPASSWORD=$s_new "$bin/psql" -X -q -v ON_ERROR_STOP=1 -At -h 127.0.0.1 -p "$port" -U kalillac_v1_service \
            -d "$target_db" -v s="$acct_s" -v c="$acct_c" -v reset="$reset_digest" -v session="$session_digest" \
            -v new_hash="$new_hash" -f - >"$work/reset-$point.txt" <<'SQL'
SELECT 'gated ' || outcome FROM kalillac.v1_issue_session('00000000-0000-4000-8000-0000000000f1', repeat('a', 64), :'s',
       '!kalillac-restore-reset-required', 30);
SELECT 'old ' || outcome FROM kalillac.v1_issue_session('00000000-0000-4000-8000-0000000000f2', repeat('b', 64), :'s',
       'restored-credential-s', 30);
SELECT 'closed ' || outcome FROM kalillac.v1_issue_reset_token('00000000-0000-4000-8000-0000000000f3',
       'closed@rehearsal.invalid', repeat('c', 64));
SELECT 'issue ' || outcome FROM kalillac.v1_issue_reset_token('00000000-0000-4000-8000-0000000000f4',
       'changed@rehearsal.invalid', :'reset');
SELECT 'reset ' || outcome FROM kalillac.v1_reset_password('00000000-0000-4000-8000-0000000000f5', :'reset', :'new_hash');
SELECT 'replay ' || outcome FROM kalillac.v1_reset_password('00000000-0000-4000-8000-0000000000f6', :'reset', :'new_hash');
SELECT 'old-after ' || outcome FROM kalillac.v1_issue_session('00000000-0000-4000-8000-0000000000f7', repeat('d', 64), :'s',
       'restored-credential-s', 30);
SELECT 'session ' || outcome FROM kalillac.v1_issue_session('00000000-0000-4000-8000-0000000000f8', :'session', :'s',
       :'new_hash', 30);
SELECT 'closed-session ' || outcome FROM kalillac.v1_issue_session('00000000-0000-4000-8000-0000000000f9', repeat('e', 64),
       :'c', 'restored-credential-c', 30);
SQL
        cp "$work/reset-$point.txt" "$evidence/customer-reset-$point.txt"
        [[ $(cat "$work/reset-$point.txt") == $'gated not_authenticated\nold not_authenticated\nclosed not_issued\nissue issued\nreset reset\nreplay invalid_token\nold-after not_authenticated\nsession issued\nclosed-session not_authenticated' ]]
        # Exactly one password_reset event; the gate cleared only by it; the restored sessions still ended and the
        # only live session of S the new one; C untouched (inactive, no token, no session).
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT count(*) FROM kalillac.account_security_events
              WHERE event_type = 'password_reset' AND user_id = '$acct_s'") == 1 ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT password_reset_required || ':' || (password_hash LIKE '\$argon2id\$%')
              FROM kalillac.users WHERE id = '$acct_s'") == "false:true" ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT string_agg(s.id::text, ' ' ORDER BY s.id) FROM kalillac.account_sessions s
              JOIN kalillac.users u ON u.id = s.user_id WHERE s.revoked_at IS NULL AND s.expires_at > now()
              AND (u.sessions_valid_after IS NULL OR s.created_at > u.sessions_valid_after)") \
              == "00000000-0000-4000-8000-0000000000f8" ]]
        [[ $("${pgt[@]}" -At -d "$target_db" -c "SELECT is_active || ':' || (SELECT count(*) FROM kalillac.account_recovery_tokens
              WHERE user_id = '$acct_c') FROM kalillac.users WHERE id = '$acct_c'") == "false:0" ]]
    fi
}
restore_and_qualify "$point15" 0015_finance_ledger "$previous" "$dst15" "$dst15_port" "$target15" pg15
echo "step 7: the 0015 point restored in isolation and QUALIFIED; refused for other evidence, tampering and an open login" | tee -a "$evidence/steps.txt"
restore_and_qualify "$point34" 0039_billing_closure_guard "$release" "$dst34" "$dst34_port" "$target34" pg34
if [[ -s $work/deferred ]]; then   # the checks run before the rebind, reported once the recovery has been rehearsed
    echo "step 7: refused:"; sed 's/^/  /' "$work/deferred"; cat "$evidence"/renderings-*.txt; exit 1
fi
echo "step 7: the activated 0039 point restored in isolation and QUALIFIED with its obligations reconciled; refused for other evidence, tampering, unreconciled or mismatched obligations, an open login, S able to log in and a SET ROLE-only path to P; recovered by rotation and the audited rebind (interrupted after its commit: fenced again, redone, then resumed unchanged), every restored credential refused, the outstanding payments listed through R alone, P reinstating only the changed customer, who signs in again only after a one-time password reset (the closed customer issued nothing)" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 7a. the restoration receipt, taken from the restore
# The receipt window.sh requires (README "Restoration rehearsal before the migration window") is read from the
# RESTORED copy, the window's checks from the live database: rehearsalcheck requires the receipt's source_schema to
# equal the live schema before the fence, and migration_outcome requires the migrated live schema to equal its
# release_schema. PostgreSQL prints some CHECK definitions differently after a restore (M1 staging, 2026-12-08), so
# this binds both sides on a real restore: the restored 0015 copy, then that copy migrated by this release's own
# migrations as the migration login, must digest exactly like the source before and after step 4's migration.
progress "step 7a: started"
db15=kalillac_dr_${target15:0:16}
digest15() { "${bounded[@]}" "${pg15[@]}" -At -d "$db15" -c "$digest_sql"; }
restored_source=$(digest15)
[[ $restored_source == "$source_schema" ]] \
    || { echo "the restored 0015 copy digests $restored_source, not the live source's $source_schema"; exit 1; }
# The source's roles and memberships (no verifier; missing roles NOLOGIN), then the migration login for the
# migration alone, on the private socket only.
"$bin/pg_dumpall" -h "$src/socket" -p "$src_port" -U "$OS_USER" --roles-only --no-role-passwords >"$work/roles-restored15.sql"
existing=" $("${pg15[@]}" -At -d postgres -c "SELECT string_agg(rolname, ' ') FROM pg_roles") "
for role in $(sed -nE 's/^CREATE ROLE ([a-z_][a-z0-9_]*);$/\1/p' "$work/roles-restored15.sql"); do
    [[ $existing == *" $role "* ]] || "${pg15[@]}" -d postgres -c "CREATE ROLE $role NOLOGIN" >/dev/null
done
grep '^GRANT ' "$work/roles-restored15.sql" | "${pg15[@]}" -d postgres -f - >/dev/null
printf "ALTER ROLE kalillac_migrate LOGIN PASSWORD '%s';\n" "$password" | "${pg15[@]}" -d postgres -f - >/dev/null
sed -i "1i local $db15 kalillac_migrate scram-sha-256" "$dst15/pg/pg_hba.conf"
"$bin/pg_ctl" -D "$dst15/pg" reload >/dev/null
MIGRATION_URL="postgresql+psycopg://kalillac_migrate:$password@/$db15?host=$dst15/socket&port=$dst15_port" \
    PGOPTIONS="-c lock_timeout=30s -c statement_timeout=0" ALEMBIC_LIMIT=600s alembic_at "$release" upgrade 0039_billing_closure_guard \
    >"$work/migrate-restored15.log" 2>&1
"${pg15[@]}" -d postgres -c "ALTER ROLE kalillac_migrate NOLOGIN PASSWORD NULL" >/dev/null
sed -i "1{/^local $db15 kalillac_migrate scram-sha-256\$/d}" "$dst15/pg/pg_hba.conf"
"$bin/pg_ctl" -D "$dst15/pg" reload >/dev/null
[[ $("${pg15[@]}" -At -d "$db15" -c "SELECT version_num FROM kalillac.alembic_version") == 0039_billing_closure_guard ]]
restored_release=$(digest15)
[[ $restored_release == "$release_schema" ]] \
    || { echo "the restored copy, migrated, digests $restored_release, not the migrated source's $release_schema"; exit 1; }
python -I -B deploy/release/restorecheck.py --socket "$dst15/socket" --port "$dst15_port" --database "$db15" \
    --revision 0039_billing_closure_guard --fenced-role kalillac_app --fenced-role kalillac_registration \
    --fenced-role kalillac_migrate --point "$point15" --operator-signers "$vault/operator_signers" \
    --reconciliation "$vault/reconciliation-$point15.json" --empty-table finance_ledger_buckets \
    --empty-table finance_reservations --empty-table finance_spending_holds --empty-table billing_cases \
    | tee "$evidence/qualify-$point15-migrated.txt"
grep -qx RESTORE_QUALIFIED "$evidence/qualify-$point15-migrated.txt"
# The signed v2 receipt from those values, verified exactly as window.sh's preflight does (the LIVE source schema).
receipt=$work/rehearsal-receipt
printf '%s\n' "kalillac-restore-rehearsal v2" "point=$point15" "target=$target15" "source_sha=$PREVIOUS" \
    "source_revision=0015_finance_ledger" "source_system_id=$system_id" "source_schema=$restored_source" \
    "restore=restored_isolated_review_required" "source_qualified=RESTORE_QUALIFIED" "release_commit=$GITHUB_SHA" \
    "release_revision=0039_billing_closure_guard" "release_schema=$restored_release" "release_qualified=RESTORE_QUALIFIED" \
    "completed_at=$(now)" >"$receipt"
printf 'kalillac-recovery-operator namespaces="kalillac-restore-rehearsal" %s\n' "$(cut -d' ' -f1,2 "$vault/operator.pub")" \
    >"$vault/rehearsal_signers"
ssh-keygen -q -Y sign -n kalillac-restore-rehearsal -f "$vault/operator" "$receipt" >/dev/null 2>&1
rehearsal_check() {
    python -I -B deploy/release/rehearsalcheck.py --receipt "$receipt" --signature "$receipt.sig" \
        --operator-signers "$vault/rehearsal_signers" --collection "$collection" --allowed-signers "$vault/allowed_signers" \
        --source-sha "$PREVIOUS" --source-revision 0015_finance_ledger --release-commit "$GITHUB_SHA" \
        --release-revision 0039_billing_closure_guard --source-system-id "$system_id" "$@"
}
rehearsal_check --source-schema "$source_schema" | tee "$evidence/rehearsal-verified.txt"
grep -qx "REHEARSAL_VERIFIED $point15 $release_schema" "$evidence/rehearsal-verified.txt"
# Fail-closed, each for its own reason: another live schema; the receipt edited after signing (release_schema made
# another well-formed digest, so the receipt still parses and only the signature can refuse it).
if rehearsal_check --source-schema "$release_schema" >"$evidence/rehearsal-other-schema.txt" 2>&1; then
    echo "a receipt was accepted for another live schema"; exit 1
fi
grep -qx 'REFUSED: the rehearsal covered another transition (source_schema)' "$evidence/rehearsal-other-schema.txt"
if [[ ${restored_release: -1} == 0 ]]; then edited_release=${restored_release%?}1; else edited_release=${restored_release%?}0; fi
sed -i "s/^release_schema=.*/release_schema=$edited_release/" "$receipt"
grep -qx "release_schema=$edited_release" "$receipt"
if rehearsal_check --source-schema "$source_schema" >"$evidence/rehearsal-edited.txt" 2>&1; then
    echo "a receipt edited after signing was accepted"; exit 1
fi
grep -qx 'REFUSED: the receipt is not signed by the recovery operator' "$evidence/rehearsal-edited.txt"
echo "step 7a: the restored 0015 copy digests like the live source, and migrated by this release like the migrated source ($release_schema); its signed receipt verified as window.sh does, refused for another live schema and after an edit" | tee -a "$evidence/steps.txt"

# ---------------------------------------------------------------- 8. runtime access bound to the release
progress "step 8: started"
# window.sh gives each post-migration role LOGIN back only after rotate_runtime_credentials wrote a new password to
# that role's own credential file and set only its SCRAM verifier (on stdin). The real function runs here against the
# source cluster; only runuser is replaced (the runner is not root: psql as the bootstrap superuser over the socket).
# The previous password ($password, step 1) is what an old worker still holds.
creds=$work/credentials
mkdir -m 700 "$creds" "$work/rollback" "$work/rollback/state"
runtime_roles="kalillac_app kalillac_registration"
runtime_credentials=""
for role in $runtime_roles; do
    (umask 077 && printf '%s' "$password" >"$creds/$role")
    runtime_credentials+=" $role:$creds/$role"
done
ROLLBACK_DIR=$work/rollback DB_NAME=$db DB_SCHEMA=kalillac DB_OS_USER=postgres POST_MIGRATION_LOGIN_ROLES=$runtime_roles \
RUNTIME_CREDENTIALS=${runtime_credentials# } RELEASE_COMMIT=$GITHUB_SHA RELEASE_SHORT=${GITHUB_SHA:0:8} \
DEPLOYMENT_ID=launch-schema-rehearsal KD_BIN=$bin KD_SOCKET=$src/socket KD_PORT=$src_port KD_OS_USER=$OS_USER \
    bash -c 'source deploy/release/lib.sh
runuser() { shift 3; [[ $1 == psql ]] && shift; "$KD_BIN/psql" -h "$KD_SOCKET" -p "$KD_PORT" -U "$KD_OS_USER" "$@"; }
rotate_runtime_credentials'
for role in $runtime_roles; do
    grep -qx "runtime_credential=$role release=$GITHUB_SHA deployment=launch-schema-rehearsal" "$work/rollback/state/state.txt"
done
scram_re=$(bash -c 'source deploy/release/lib.sh; printf "%s" "$SCRAM_RE"')
"${pgsrc[@]}" -d postgres -c "ALTER ROLE kalillac_app LOGIN; ALTER ROLE kalillac_registration LOGIN" >/dev/null
for role in $runtime_roles; do
    new=$(cat "$creds/$role")
    [[ $new =~ ^[0-9a-f]{64}$ && $new != "$password" ]] || { echo "$role: the credential file holds no new password"; exit 1; }
    stored=$("${pgsrc[@]}" -At -d postgres -c "SELECT rolpassword FROM pg_catalog.pg_authid WHERE rolname = '$role'")
    [[ $stored =~ $scram_re && $stored != *"$new"* ]] || { echo "$role: the server does not hold only a SCRAM verifier"; exit 1; }
    PGPASSWORD=$new "$bin/psql" -X -At -h 127.0.0.1 -p "$src_port" -U "$role" -d "$db" -c 'SELECT current_user' | grep -qx "$role"
    for secret in "$password" "$stored"; do       # the previous password; the verifier itself (never a password)
        if PGPASSWORD=$secret "$bin/psql" -X -h 127.0.0.1 -p "$src_port" -U "$role" -d "$db" -c 'SELECT 1' >/dev/null 2>&1; then
            echo "$role: an obsolete credential still logs in over TCP"; exit 1
        fi
    done
    for secret in "$new" "$password"; do          # the unix socket: peer authentication, no password route at all
        if PGPASSWORD=$secret "$bin/psql" -X -h "$src/socket" -p "$src_port" -U "$role" -d "$db" -c 'SELECT 1' >/dev/null 2>&1; then
            echo "$role logs in over the unix socket"; exit 1
        fi
    done
    python -I -B - "$role" "$new" "$password" "$src_port" "$db" <<'PY'
import sys

import psycopg

role, new, old, port, db = sys.argv[1:]


def connect(secret):
    return psycopg.connect(host="127.0.0.1", port=port, user=role, password=secret, dbname=db, connect_timeout=5)


with connect(new) as connection:
    assert connection.execute("SELECT current_user").fetchone()[0] == role
try:
    connect(old).close()
except psycopg.OperationalError:
    pass
else:
    raise SystemExit(f"{role}: the previous password still logs in through the application's driver")
PY
done
"${pgsrc[@]}" -d postgres -c "ALTER ROLE kalillac_app NOLOGIN; ALTER ROLE kalillac_registration NOLOGIN" >/dev/null
echo "step 8: both runtime roles rotated by rotate_runtime_credentials; new passwords log in (libpq, psycopg); the previous ones, the verifiers and the socket are refused" | tee -a "$evidence/steps.txt"
printf '%s\n' "$GITHUB_SHA" >"$evidence/commit.txt"
echo "LAUNCH_SCHEMA_REHEARSAL_OK"
