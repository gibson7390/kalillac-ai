#!/usr/bin/env bash
# Kalillac AI: the MIGRATION WINDOW. Activates a staged release that moves the database schema
# (PREVIOUS_DB_REVISION -> DB_REVISION), which activate.sh refuses.
#
# Usage (as root, interactively inside tmux or screen, after stage.sh printed STAGED_OK and check.sh
# printed READY_FOR_WINDOW):
#   bash window.sh 2>&1 | tee "window-$(date -u +%Y%m%dT%H%M%SZ).log"
#
# The previous release checks no schema version, so it must never run against the migrated schema, and
# no rolling deployment is possible (B-5, D-7). In one run, holding the deploy lock throughout:
#   1. preflight (read-only): the running previous release by content; the staged release as activate.sh
#      checks it; the deployment's identity (DB_IDENTITY: cluster system identifier, database oid and name,
#      data directory, port) and its schema digest (SOURCE_SCHEMA); a signed, successful restoration rehearsal
#      of exactly this transition from THIS cluster and THIS schema (rehearsalcheck.py), whose point is decrypted
#      and shown to come from this cluster and database; the DR source profile bound to the same database and
#      the FileStore bound to the application's; verified encryption of every storage location the deployment
#      uses and the process identities (both required in production); the edge traffic fence; the roles to fence
#      (expanded to every login role that is a member of one, MD7) and the roles the new release may use.
#   2. state: the rollback directory window-<short>-<UTC>, as activate.sh writes it, plus the fence state.
#   3. FENCE (first production change): every running unit in WRITER_UNITS and the service are stopped;
#      no process may remain inside either release directory; every fenced login role is set NOLOGIN and
#      its sessions in this database are terminated; then no session of any non-superuser role may remain
#      in this database. The migration login (MIGRATION_DB_ROLE) is never fenced. The migration program is
#      shown to reach exactly the fenced database as exactly that login (migrationcheck.py: session and
#      current user, database name and oid, and a one-time nonce set on this database). Prints WINDOW_FENCED.
#   4. RECOVERY POINT, taken by the window itself under its fence, as backup-window.sh takes one (dr_create_point:
#      a read-only FileStore bind mount, a per-run DR source profile with a fresh maintenance id, a dry run and
#      the bound --apply, the fence shown to hold before and after), then decrypted and verified (contents_verified)
#      and bound to this window (recoverycheck.py: this cluster and database, the previous release and revision,
#      this window's maintenance id, created between the fence and the observed end of the creation).
#   5. CUTOVER AUTHORIZATION: the operator types `MIGRATE <point>`, naming exactly that point. ABORT, or any
#      failure up to here, restores the previous release.
#   6. MIGRATE: `alembic upgrade DB_REVISION` from the staged release, as MIGRATION_OS_USER with
#      MIGRATION_ENV_FILE, in ONE named transient systemd unit (MIGRATION_UNIT, recorded first), with lock_timeout
#      and statement_timeout set by PGOPTIONS (MD5). Its exit status is recorded but decides nothing: the outcome
#      is read from the database only once the unit and every session of the migration login have ended and no
#      prepared transaction remains (migration_settle), and must be exactly the source state or exactly the
#      rehearsed release state (revision AND schema digest) of the same database (migration_outcome).
#   7. ACTIVATE: the pointer swap of activate.sh (the service is stopped, so no restart of the previous
#      release ever happens); no process may run from the previous release; the edge traffic fence on; LOGIN
#      restored for exactly POST_MIGRATION_LOGIN_ROLES (every other fenced role stays NOLOGIN, so an old worker
#      cannot reach the migrated schema); the service started on the new release and verified exactly as
#      activate.sh verifies it, plus the process identities; the traffic fence lifted; the public checks; then
#      the writer units restarted, except any that runs, or triggers a unit that runs, the previous release.
#      Prints KALILLAC_RELEASE_<SHORT>_ACTIVATED_MIGRATED.
#
# Failures, by what is known about the database:
#   * before the migration started, or settled with the source state: the previous release is restarted under
#     the traffic fence and verified, the fence proven on the public path and only then lifted
#     (WINDOW_ABORTED_RECOVERED); an unproven fence stays, with the service stopped (WINDOW_ABORT_INCOMPLETE);
#   * settled with the release state: nothing restarts the previous release; the service is stopped, every
#     fenced role NOLOGIN again, the writers stopped (WINDOW_HALTED_AFTER_MIGRATION). Returning to the previous
#     release means restoring the recovery point (owner decision D-27); this script never restores, and
#     rollback.sh refuses while the schema differs;
#   * not settled, or neither state (an interrupted migration that cannot be shown to have ended, another
#     database, an unreadable catalog): nothing is started and nothing is unfenced
#     (WINDOW_HALTED_OUTCOME_UNKNOWN); the operator establishes the outcome first.
# An interruption (INT, TERM, HUP) during the recovery itself is ignored, so the recovery always completes.
#
# Never touched: the web root, Nginx, unit files, environment files, flags, other databases, and any role
# outside the fence. Nothing here prints a secret; the migration environment file is checked for names only.
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
load_all_conf
banner window

TS=$(date -u +%Y%m%dT%H%M%SZ)
readonly TS
ROLLBACK_DIR=$ROLLBACK_PARENT/window-$RELEASE_SHORT-$TS
RUN_DIR=/run/kalillac-window-$TS
readonly ROLLBACK_DIR RUN_DIR
PHASE=preflight
ACTIVATED=0
FAILED_LINE=""
OLD_PID=""
RECOVERY_POINT=""
MOUNTED=0
POINT=""
MAINTENANCE_ID=""
CREATE_OUT=""
INSPECT_OUT=""
CREATED_BY=""
FENCED_AT=""
MIGRATION_UNIT=""
MIGRATION_OUTCOME=""
NONCE_SET=0
DB_IDENTITY=""
SOURCE_SCHEMA=""
RELEASE_SCHEMA=""
KEPT_FENCED=""

# The fence helpers (fence_targets, fence_logins, unfence_logins, unfence_only, fence_holds, release_processes),
# the migration settlement (migration_settle, migration_outcome), the traffic fence and the recovery point
# procedure (dr_create_point, dr_inspect_point, dr_bound) are in lib.sh, shared with backup-window.sh.

# One program in a transient unit, as the migration OS user, with its environment file, from the staged release.
migration_unit() {   # migration_unit <name> <collect|keep> <command...>
    local name=kalillac-migration-$RELEASE_SHORT-$TS-$1 keep=$2; shift 2
    local -a collect=(--collect)
    [[ $keep == keep ]] && collect=()
    systemd-run --quiet --wait --pipe "${collect[@]}" --unit="$name" \
        -p User="$MIGRATION_OS_USER" -p EnvironmentFile="$MIGRATION_ENV_FILE" -p WorkingDirectory="$NEW_CWD" \
        -p TimeoutStopSec=60s -p KillMode=control-group \
        -E PGOPTIONS="-c lock_timeout=$MIGRATION_LOCK_TIMEOUT -c statement_timeout=$MIGRATION_STATEMENT_TIMEOUT" \
        -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONNOUSERSITE=1 "$@"
}

alembic_current() {   # the revision the migration program reads, as one word
    local out
    out=$(migration_unit current collect "$VENV_PYTHON" -m alembic -c alembic.ini current </dev/null 2>&1) \
        || { log "alembic current: $(tail -n 1 <<<"$out")"; return 1; }
    sed -nE 's/^([A-Za-z0-9_.-]{1,32})( \(head\))?$/\1/p' <<<"$out" | tail -n 1
}

set_nonce()   { psql_admin "ALTER DATABASE $DB_NAME SET kalillac.window_nonce = '$1'" >/dev/null && NONCE_SET=1; }
clear_nonce() { psql_admin "ALTER DATABASE $DB_NAME RESET kalillac.window_nonce" >/dev/null && NONCE_SET=0; }

# The migration login reaches exactly the fenced database, as exactly MIGRATION_DB_ROLE (session) acting as exactly
# MIGRATION_OWNER_ROLE (effective, by SET LOCAL ROLE through its explicit membership) (migrationcheck.py).
verify_migration_login() {
    local nonce out
    nonce=$(hex32)
    [[ $nonce =~ ^[0-9a-f]{32}$ ]] || die "could not allocate a nonce"
    set_nonce "$nonce" || die "could not set the window nonce on $DB_NAME"
    out=$(migration_unit identity collect "$VENV_PYTHON" -I -B - "$NEW_CWD" <"$KD_DIR/migrationcheck.py" 2>&1) || out="$out"$'\n''{"error": "exit"}'
    clear_nonce || die "could not clear the window nonce on $DB_NAME"
    "$SYSTEM_PYTHON" -I -B -c 'import json,sys
lines=[l for l in sys.stdin.read().splitlines() if l.strip()]
try: v=json.loads(lines[-1])
except Exception: v={"error":"unreadable"}
role,owner,name,oid,nonce,rev=sys.argv[1:7]
want={"session_user":role,"login_superuser":False,"current_user":owner,"database":name,"database_oid":oid,"nonce":nonce,"revision":rev}
bad=sorted(k for k in want if v.get(k)!=want[k])
print("the migration login "+role+" reaches the fenced database as "+owner if not bad else "the migration login differs in: "+(" ".join(bad) or "error"))
sys.exit(1 if bad or "error" in v or role==owner else 0)' "$MIGRATION_DB_ROLE" "$MIGRATION_OWNER_ROLE" "$DB_NAME" \
        "$(identity_field "$DB_IDENTITY" 1)" "$nonce" "$PREVIOUS_DB_REVISION" <<<"$out" \
        || die "the migration program does not reach exactly the fenced database as $MIGRATION_DB_ROLE acting as $MIGRATION_OWNER_ROLE"
}

# ---------------------------------------------------------------- recovery and halt
writers_restart() {   # restart the writer units this run stopped; on the new release, none that runs the previous one
    local unit ok=0
    for unit in $(cat "$ROLLBACK_DIR/state/writers.active" 2>/dev/null); do
        if [[ $1 == new ]] && ! writer_may_run_new "$unit"; then ok=1; continue; fi
        systemctl start "$unit" && log "writer restarted: $unit" || { log "writer $unit did not start"; ok=1; }
    done
    return $ok
}

# Before any migration committed (never started, or settled in the source state): the previous release again,
# started and verified under the traffic fence, the fence proven on the public path (an edge 5xx, the reject
# rule's counter rising, the service answering locally), and only then the fence lifted. A failed proof is a
# failed verification: the service is stopped, the logins fenced again, and the traffic fence stays.
restore_previous() {
    local ok=1 pid rev digest id approved=$ROLLBACK_DIR/state/env.approved
    if [[ $DB_CHECK != none ]]; then
        id=$(db_identity) || id=""
        rev=$(read_revision) || rev=""
        digest=$(schema_digest) || digest=""
        if [[ $id != "$DB_IDENTITY" || $rev != "$PREVIOUS_DB_REVISION" || -z $digest || $digest != "$SOURCE_SCHEMA" ]]; then
            log "RESTORE: the database is not in its source state (revision '${rev:-unreadable}', schema ${digest:-unreadable}): NOT starting $PREVIOUS_SHORT"
            return 1
        fi
    fi
    if (verify_effective_unit "$OLD_RELEASE"); then :; else log "RESTORE: the unit no longer points at $OLD_RELEASE"; return 1; fi
    traffic_fence_on || { log "RESTORE: the traffic fence could not be set: NOT starting $PREVIOUS_SHORT"; return 1; }
    unfence_logins && log "RESTORE: fenced roles may log in again" || { log "RESTORE: lifting the fence FAILED"; ok=0; }
    if ((ok)) && ! (env_check - "$approved"); then log "RESTORE: NOT starting: the next start would not use the approved configuration"; ok=0; fi
    if ((ok)); then
        systemctl start "$SERVICE" || { log "RESTORE: start failed"; ok=0; }
        if ((ok)) && wait_healthy "$OLD_RELEASE/candidate" new "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
    fi
    if ((ok)) && (verify_running "$pid" "$OLD_RELEASE" "$PREVIOUS_COMMIT" "$PREVIOUS_APP_BLOB") && (env_check "$pid" "$approved") \
        && [[ "$(config_hash "$pid")" == "$OLD_CONFIG_HASH" && "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] \
        && (verify_flags "$pid") && (verify_ceilings "$pid") && listener_owned_by "$pid" \
        && traffic_fence_proven running; then
        log "RESTORE: $PREVIOUS_SHORT running again as pid $pid, verified by content, configuration unchanged"
    else
        ok=0
        log "RESTORE: $PREVIOUS_SHORT is not verified: stopping it again and keeping the fences"
        systemctl stop "$SERVICE" || log "RESTORE: stop failed"
        fence_logins || log "RESTORE: fencing FAILED"
        return 1
    fi
    traffic_fence_off || { log "RESTORE: the traffic fence could not be lifted"; return 1; }
    writers_restart previous || ok=0
    ((ok))
}

halt() {   # never the previous release: the service and the writers stopped, every fenced role NOLOGIN again
    local unit
    log "HALT: stopping $SERVICE and the writers, and keeping the fence"
    systemctl stop "$SERVICE" || log "HALT: stop failed"
    for unit in $(cat "$ROLLBACK_DIR/state/writers.active" 2>/dev/null); do systemctl stop "$unit" || log "HALT: stopping $unit failed"; done
    if [[ -s $ROLLBACK_DIR/state/fenced-roles ]]; then
        fence_logins || log "HALT: fencing FAILED"
        fence_holds || log "HALT: the fence does not hold"
    fi
}

on_exit() {
    local status=$1
    trap - EXIT ERR
    trap '' INT TERM HUP          # the recovery below always runs to its end
    ((status == 0 && ACTIVATED)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    if ((MOUNTED)); then umount -- "$BACKUP_RO_MOUNT" && MOUNTED=0 || log "the read-only FileStore mount $BACKUP_RO_MOUNT could not be released"; fi
    ((NONCE_SET)) && { clear_nonce || log "the window nonce could not be cleared on $DB_NAME"; }
    rm -rf -- "$RUN_DIR"
    if [[ $PHASE == migrating ]]; then
        [[ -n $MIGRATION_OUTCOME ]] || migration_outcome
        [[ ! -d $ROLLBACK_DIR/state ]] || echo "migration_outcome=$MIGRATION_OUTCOME" >>"$ROLLBACK_DIR/state/state.txt"
        case $MIGRATION_OUTCOME in
            not_migrated) log "the migration did not commit: the database is in its source state"; PHASE=fenced ;;
            migrated) PHASE=migrated ;;
            *) PHASE=unknown ;;
        esac
    fi
    case $PHASE in
        preflight|backup)
            echo "FAILED_BEFORE_PRODUCTION_CHANGE: nothing was stopped or fenced (pid $(main_pid) still running)."
            [[ -d $ROLLBACK_DIR ]] && echo "(state was written to $ROLLBACK_DIR; it changes nothing)"
            ;;
        fencing|fenced)
            if restore_previous; then echo "WINDOW_ABORTED_RECOVERED: nothing migrated; $PREVIOUS_SHORT restarted and verified; fences lifted."
            else echo "WINDOW_ABORT_INCOMPLETE: MANUAL ACTION REQUIRED. Nothing migrated. See the messages above and $ROLLBACK_DIR."; fi
            ;;
        unknown)
            halt
            echo "WINDOW_HALTED_OUTCOME_UNKNOWN: the migration's outcome is NOT established (see SETTLE/OUTCOME above)."
            echo "  $SERVICE is STOPPED, every fenced role is NOLOGIN, the writers are stopped; nothing was started."
            echo "  Establish the outcome (unit $MIGRATION_UNIT, sessions of $MIGRATION_DB_ROLE, the revision and schema) before"
            echo "  any start. Recovery point: ${RECOVERY_POINT:-<none recorded>}. State: $ROLLBACK_DIR"
            ;;
        *)
            halt
            echo "WINDOW_HALTED_AFTER_MIGRATION: the database is at '$(read_revision 2>/dev/null)'. $SERVICE is STOPPED and the fence is in place."
            echo "  $PREVIOUS_SHORT must not be started on this schema. Either correct forward, or restore recovery point"
            echo "  ${RECOVERY_POINT:-<none recorded>} (owner decision D-27). State: $ROLLBACK_DIR"
            ((TRAFFIC_FENCED)) && echo "  The edge traffic fence is still in place (nft list table inet $TRAFFIC_TABLE)."
            ;;
    esac
    exit "$status"
}
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ preflight (read-only)
log "Preflight"
require_root_and_tools
for tool in psql systemd-run; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done
migrating_release || die "this release does not migrate the database (DB_REVISION = PREVIOUS_DB_REVISION): use activate.sh"
[[ $MIGRATION_HEAD == "$DB_REVISION" ]] || die "DB_REVISION $DB_REVISION is not the release's migration head $MIGRATION_HEAD"
[[ $DB_CHECK == psql-peer ]] || die "the migration window needs DB_CHECK=psql-peer"
[[ $DB_NAME =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || die "DB_NAME must be a plain database name"
for key in DB_FENCE_ROLES MIGRATION_DB_ROLE MIGRATION_OS_USER MIGRATION_ENV_FILE REHEARSAL_RECEIPT POST_MIGRATION_LOGIN_ROLES \
           RUNTIME_CREDENTIALS; do
    [[ -n ${!key} ]] || die "production.env: $key is not set (a production fact still to be recorded); the window cannot run"
done
dr_inputs_ok
for key in MIGRATION_ENV_FILE REHEARSAL_RECEIPT; do
    [[ ${!key} == /* && ${!key} != *[[:space:]]* ]] || die "$key must be an absolute path without spaces"
done
MIGRATION_OWNER_ROLE=${MIGRATION_OWNER_ROLE:-kalillac_owner}
[[ $MIGRATION_OWNER_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ && $MIGRATION_OWNER_ROLE != "$MIGRATION_DB_ROLE" ]] \
    || die "MIGRATION_OWNER_ROLE must be a plain role name other than the migration login"
[[ $MIGRATION_OS_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $MIGRATION_OS_USER != root ]] || die "MIGRATION_OS_USER must be an unprivileged user name"
id -u "$MIGRATION_OS_USER" >/dev/null 2>&1 || die "no OS user $MIGRATION_OS_USER"
[[ -z "$(migration_user_processes)" ]] || die "processes of $MIGRATION_OS_USER are running: the migration's outcome could not be told apart from them"
expect_file "$MIGRATION_ENV_FILE"
[[ "$(stat -c '%U' -- "$MIGRATION_ENV_FILE")" == root && -z "$(find "$MIGRATION_ENV_FILE" -maxdepth 0 -perm /077)" ]] \
    || die "$MIGRATION_ENV_FILE must be owned by root with mode 600 or stricter"
# Names only; no value is read into this process.
grep -Eq '^[[:space:]]*PGOPTIONS[[:space:]]*=' -- "$MIGRATION_ENV_FILE" && die "$MIGRATION_ENV_FILE sets PGOPTIONS: the window sets the migration timeouts itself"
grep -Eq '^(KALILLAC_DATABASE_URL|KALILLAC_DB_ENABLED)=' -- "$MIGRATION_ENV_FILE" || die "$MIGRATION_ENV_FILE names no database setting"
grep -Eq '^KALILLAC_V1_SECURITY_OPERATOR_ROLE=' -- "$MIGRATION_ENV_FILE" || die "$MIGRATION_ENV_FILE does not name KALILLAC_V1_SECURITY_OPERATOR_ROLE (0022 needs role P; see provision_roles.py)"
expect_file "$REHEARSAL_RECEIPT"; expect_file "$REHEARSAL_RECEIPT.sig"
traffic_fence_ready
exec {TTY_FD}</dev/tty || die "the window needs an interactive terminal (it asks for the cutover authorization)"
acquire_deploy_lock

identify_live "$OLD_RELEASE_EXPECTED" "$PREVIOUS_COMMIT" "$PREVIOUS_APP_BLOB"
OLD_PID=$LIVE_PID
OLD_RELEASE=$LIVE_RELEASE
OLD_CONFIG_HASH=$(config_hash "$OLD_PID")
OLD_LAUNCHER_SHA=$(sha256 "$OLD_RELEASE/$LAUNCHER_NAME")
log "running: pid $OLD_PID, $OLD_RELEASE at $PREVIOUS_COMMIT, verified by content"

verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
verify_launcher "$NEW_RELEASE" "$OLD_LAUNCHER_SHA"
verify_staged "$NEW_RELEASE" "$OLD_LAUNCHER_SHA"
[[ "$(stat -c '%U:%G' "$NEW_CWD")" == "$(stat -c '%U:%G' "$OLD_RELEASE/candidate")" ]] || die "staged release ownership differs from the previous release"
[[ "$(g "$NEW_RELEASE" rev-parse "$RELEASE_COMMIT:candidate/app_fastapi_candidate.py")" == "$APP_BLOB" ]] || die "staged application blob is not $APP_BLOB"
g "$NEW_RELEASE" diff --quiet "$PREVIOUS_COMMIT" "$RELEASE_COMMIT" -- $IDENTICAL_PATHS || die "unchanged paths differ: $IDENTICAL_PATHS"
[[ "$(migration_head "$NEW_RELEASE" "$RELEASE_COMMIT")" == "$DB_REVISION" ]] || die "the staged release's migration head is not $DB_REVISION"
expect_file "$NEW_CWD/alembic.ini"
verify_webroot_policy "$NEW_RELEASE"
verify_volume_encryption required "$OLD_PID"
verify_process_isolation "$OLD_PID" required
OLD_WEBROOT_HASH=$(webroot_hash)
app_preflight "$OLD_PID" "$NEW_RELEASE"
"$VENV_PYTHON" -I -B -c 'import alembic, sqlalchemy, psycopg' || die "the environment $VENV cannot import alembic, sqlalchemy and psycopg"
db_check "$PREVIOUS_DB_REVISION"

# The deployment's identity and schema; every piece of evidence below is bound to them.
DB_IDENTITY=$(db_identity) || die "the database identity cannot be read"
SOURCE_SCHEMA=$(schema_digest) || die "the schema digest cannot be read"
readonly DB_IDENTITY SOURCE_SCHEMA
log "database: $(identity_field "$DB_IDENTITY" 2) (oid $(identity_field "$DB_IDENTITY" 1)) in cluster $(identity_field "$DB_IDENTITY" 0); schema $SOURCE_SCHEMA"
DR_USER=$(dr_profile_user "$DB_IDENTITY") || die "BACKUP_SOURCE_PROFILE does not name this cluster, database, data directory and port"
filestore_bound "$OLD_PID"

# The rehearsal gate: this exact transition, from this cluster and this schema, restored from a real recovery point
# and migrated in isolation, must have succeeded and been signed by the recovery operator before anything here is
# fenced or migrated. Its release_schema is the only schema the migration may produce.
rehearsal=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/rehearsalcheck.py" --receipt "$REHEARSAL_RECEIPT" \
    --signature "$REHEARSAL_RECEIPT.sig" --operator-signers "$RECOVERY_OPERATOR_SIGNERS" \
    --collection "$RECOVERY_COLLECTION" --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" \
    --source-sha "$PREVIOUS_COMMIT" --source-revision "$PREVIOUS_DB_REVISION" \
    --release-commit "$RELEASE_COMMIT" --release-revision "$DB_REVISION" \
    --source-system-id "$(identity_field "$DB_IDENTITY" 0)" --source-schema "$SOURCE_SCHEMA" \
    --max-age-days "$REHEARSAL_MAX_AGE_DAYS") || die "no accepted restoration rehearsal: $rehearsal"
read -r verdict REHEARSAL_POINT RELEASE_SCHEMA <<<"$rehearsal"
[[ $verdict == REHEARSAL_VERIFIED && $REHEARSAL_POINT =~ ^[0-9a-f]{32}$ && $RELEASE_SCHEMA =~ ^[0-9a-f]{64}$ ]] \
    || die "unexpected rehearsal verdict"
readonly RELEASE_SCHEMA
# The rehearsed point itself, decrypted: taken from this cluster and database, at the previous release and revision.
dr_inspect_point "$REHEARSAL_POINT" || die "the rehearsed point $REHEARSAL_POINT cannot be verified with the operator identity"
dr_bound "$REHEARSAL_POINT" "$PREVIOUS_COMMIT" "$PREVIOUS_DB_REVISION" || die "the rehearsed point was not taken from this deployment"
log "rehearsal $REHEARSAL_POINT verified: this cluster's point, restored and migrated in isolation to schema $RELEASE_SCHEMA"

FENCE_TARGETS=$(fence_targets)
n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = ANY ($(sql_names $DB_FENCE_ROLES))")
[[ $n == "$(wc -w <<<"$DB_FENCE_ROLES")" ]] || die "not every role in DB_FENCE_ROLES exists"
[[ " $FENCE_TARGETS " != *" $MIGRATION_DB_ROLE "* ]] || die "the migration login $MIGRATION_DB_ROLE is a fenced role or a member of one"
[[ " $FENCE_TARGETS " != *" $DR_USER "* ]] || die "the DR tool's login $DR_USER is a fenced role or a member of one"
n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolcanlogin AND NOT rolsuper AND rolname = '$MIGRATION_DB_ROLE'")
[[ $n == 1 ]] || die "the migration login $MIGRATION_DB_ROLE is not an existing non-superuser login role"
log "login roles to fence (configured roles and their members): ${FENCE_TARGETS:-none}"
[[ -n $FENCE_TARGETS ]] || die "no login role would be fenced: DB_FENCE_ROLES does not cover the application"
for role in $POST_MIGRATION_LOGIN_ROLES; do
    [[ " $FENCE_TARGETS " == *" $role "* ]] || die "POST_MIGRATION_LOGIN_ROLES: $role is not a role this window fences"
    [[ $role != "$MIGRATION_DB_ROLE" ]] || die "POST_MIGRATION_LOGIN_ROLES may not name the migration login"
done
for role in $FENCE_TARGETS; do [[ " $POST_MIGRATION_LOGIN_ROLES " == *" $role "* ]] || KEPT_FENCED+="${KEPT_FENCED:+ }$role"; done
[[ -n $DEPLOYMENT_ID ]] || die "production.env: DEPLOYMENT_ID is not set: runtime access is bound to the release and deployment"
runtime_credentials_ok
log "after the migration only [$POST_MIGRATION_LOGIN_ROLES] may log in again; [${KEPT_FENCED:-none}] stay NOLOGIN"

plan_pointer_swap
log "Preflight passed: $OLD_RELEASE ($PREVIOUS_SHORT, $PREVIOUS_DB_REVISION) -> $NEW_RELEASE ($RELEASE_SHORT, $DB_REVISION)"

# ================================================================ state (no production change)
PHASE=backup
write_activation_state
printf '%s\n' "$FENCE_TARGETS" >"$ROLLBACK_DIR/state/fenced-roles"
: >"$ROLLBACK_DIR/state/writers.active"
{
    echo "window=migration"
    echo "previous_db_revision=$PREVIOUS_DB_REVISION"
    echo "db_revision=$DB_REVISION"
    echo "db_identity=$DB_IDENTITY"
    echo "source_schema=$SOURCE_SCHEMA"
    echo "release_schema=$RELEASE_SCHEMA"
    echo "rehearsal_point=$REHEARSAL_POINT"
    echo "post_migration_login_roles=$POST_MIGRATION_LOGIN_ROLES"
    echo "kept_fenced=$KEPT_FENCED"
} >>"$ROLLBACK_DIR/state/state.txt"
log "state written to $ROLLBACK_DIR"

# ================================================================ fence (first production change)
PHASE=fencing
for unit in $WRITER_UNITS; do
    if systemctl is-active --quiet "$unit"; then echo "$unit" >>"$ROLLBACK_DIR/state/writers.active"; fi
done
for unit in $WRITER_UNITS; do systemctl stop "$unit"; done
log "Stopping $SERVICE (pid $OLD_PID)"
systemctl stop "$SERVICE"
for unit in $WRITER_UNITS "$SERVICE"; do
    ! systemctl is-active --quiet "$unit" || die "$unit is still active after stop"
done
left=$(release_processes)
[[ -z $left ]] || die "processes still run inside a release directory: $(echo $left)"
fence_logins
for _ in $(seq 1 15); do fence_holds 2>/dev/null && break; sleep 2; done
fence_holds || die "the database fence does not hold"
FENCED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "fenced_at=$FENCED_AT" >>"$ROLLBACK_DIR/state/state.txt"
PHASE=fenced
log "fenced at $FENCED_AT: $SERVICE and writers stopped; [$FENCE_TARGETS] NOLOGIN; no non-superuser session in $DB_NAME"
[[ "$(db_identity)" == "$DB_IDENTITY" ]] || die "the database identity changed"
current=$(alembic_current) || die "the migration program cannot read the database while fenced"
[[ $current == "$PREVIOUS_DB_REVISION" ]] || die "the migration program reads revision '$current', expected $PREVIOUS_DB_REVISION"
verify_migration_login
log "the migration login $MIGRATION_DB_ROLE reaches exactly $DB_NAME (oid $(identity_field "$DB_IDENTITY" 1)) at $current while the fence holds"
echo "WINDOW_FENCED"

# ================================================================ recovery point (taken by the window, under its fence)
dr_create_point "$PREVIOUS_COMMIT" "$PREVIOUS_DB_REVISION" "$OLD_RELEASE"
dr_inspect_point "$POINT" || die "the recovery point $POINT could not be verified with the operator identity"
printf '%s\n' "$INSPECT_OUT" >"$ROLLBACK_DIR/state/recovery-inspect.json"
dr_bound "$POINT" "$PREVIOUS_COMMIT" "$PREVIOUS_DB_REVISION" fence || die "the recovery point is not bound to this window"
RECOVERY_POINT=$POINT
echo "recovery_point=$RECOVERY_POINT" >>"$ROLLBACK_DIR/state/state.txt"
rm -rf -- "$RUN_DIR"

# ================================================================ cutover authorization
echo
echo "Recovery point $RECOVERY_POINT: $PREVIOUS_SHORT at $PREVIOUS_DB_REVISION, taken under this window's fence, decrypted and verified."
echo "Then type exactly:   MIGRATE $RECOVERY_POINT     (the cutover authorization)"
echo "or:                  ABORT                                        (restart $PREVIOUS_SHORT; nothing migrates)"
while :; do
    read -r -u "$TTY_FD" -p "window> " answer || die "no answer (terminal closed)"
    case $answer in
        ABORT) log "operator: ABORT"; exit 3 ;;
        MIGRATE\ *)
            [[ ${answer#MIGRATE } == "$RECOVERY_POINT" ]] || { echo "the authorization must name this window's point, $RECOVERY_POINT"; continue; }
            log "operator: MIGRATE $RECOVERY_POINT"
            break ;;
        *) echo "type MIGRATE $RECOVERY_POINT or ABORT" ;;
    esac
done
fence_holds || die "the fence no longer holds"
db_check "$PREVIOUS_DB_REVISION"
[[ "$(db_identity)" == "$DB_IDENTITY" && "$(schema_digest)" == "$SOURCE_SCHEMA" ]] || die "the database is no longer the one rehearsed"

# ================================================================ migrate
MIGRATION_UNIT=kalillac-migration-$RELEASE_SHORT-$TS-upgrade.service
echo "migration_unit=$MIGRATION_UNIT" >>"$ROLLBACK_DIR/state/state.txt"
PHASE=migrating
log "Migrating $PREVIOUS_DB_REVISION -> $DB_REVISION in $MIGRATION_UNIT (lock_timeout $MIGRATION_LOCK_TIMEOUT, statement_timeout $MIGRATION_STATEMENT_TIMEOUT)"
if migration_unit upgrade keep "$VENV_PYTHON" -m alembic -c alembic.ini upgrade "$DB_REVISION" \
        </dev/null >"$ROLLBACK_DIR/state/migration.log" 2>&1; then
    MIGRATION_EXIT=0
else
    MIGRATION_EXIT=$?
fi
sed 's/^/  migration: /' "$ROLLBACK_DIR/state/migration.log"
echo "migration_exit=$MIGRATION_EXIT" >>"$ROLLBACK_DIR/state/state.txt"
# The exit status decides nothing: the outcome is read from the database once the migration has settled.
migration_outcome
echo "migration_outcome=$MIGRATION_OUTCOME" >>"$ROLLBACK_DIR/state/state.txt"
case $MIGRATION_OUTCOME in
    migrated)
        ((MIGRATION_EXIT == 0)) || log "WARNING: $MIGRATION_UNIT reported exit $MIGRATION_EXIT, but the database holds the release state (a commit its caller did not see)" ;;
    not_migrated) die "the migration did not commit (exit $MIGRATION_EXIT): the database is in its source state" ;;
    *) die "the migration's outcome is unknown (exit $MIGRATION_EXIT)" ;;
esac
PHASE=migrated
echo "migrated_utc=$(date -u +%Y%m%dT%H%M%SZ)" >>"$ROLLBACK_DIR/state/state.txt"
log "database at $DB_REVISION with the rehearsed schema $RELEASE_SCHEMA"
db_check
left=$(old_release_processes)
[[ -z $left ]] || die "processes run the previous release after the migration: $(echo $left)"

# ================================================================ pointer and start (no previous-release restart)
PHASE=pointer
install_pointer
PHASE=reloaded
systemctl daemon-reload
verify_pointer_reloaded 0
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
env_check - "$ROLLBACK_DIR/state/env.approved"
log "release and next-start configuration verified before start"

PHASE=started
traffic_fence_on || die "the traffic fence could not be set"
runtime_credential_loaders_stopped || die "a unit that loads a runtime credential runs: it would keep the previous password"
rotate_runtime_credentials || die "runtime access could not be bound to this release: nothing logs in again"
ROTATED_AT=$(monotonic_us) && [[ $ROTATED_AT =~ ^[0-9]+$ ]] || die "could not read the monotonic clock after the rotation"
unfence_only $POST_MIGRATION_LOGIN_ROLES
log "LOGIN restored for [$POST_MIGRATION_LOGIN_ROLES]; still NOLOGIN: [${KEPT_FENCED:-none}]"
systemctl start "$SERVICE"
wait_healthy "$NEW_CWD" new 0 || die "the new release did not become healthy"
NEW_PID=$HEALTHY_PID
env_check "$NEW_PID" "$ROLLBACK_DIR/state/env.approved"
# The edge stays fenced until the service is shown to run on the rotated credential files (else: halted, NOLOGIN).
runtime_credentials_consumed "$ROTATED_AT" "$NEW_PID" || die "$SERVICE does not run on the rotated runtime credentials"

verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
cmp -s "$OLD_RELEASE/$LAUNCHER_NAME" "$NEW_RELEASE/$LAUNCHER_NAME" || die "launchers differ"
[[ "$(config_hash "$NEW_PID")" == "$OLD_CONFIG_HASH" ]] || die "provider/feature configuration changed across the window"
verify_flags "$NEW_PID"
verify_ceilings "$NEW_PID"
[[ "$(ceiling_hash "$NEW_PID")" == "$OLD_CEILING_HASH" ]] || die "provider ceiling settings changed across the window"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"
[[ "$(webroot_hash)" == "$OLD_WEBROOT_HASH" ]] || die "web root changed"
verify_inactive_routes
verify_process_isolation "$NEW_PID" required
db_check
verify_release_tree "$OLD_RELEASE" "$PREVIOUS_COMMIT"
traffic_fence_proven running || die "the traffic fence was not shown to hold on the public path"
traffic_fence_off || die "the traffic fence could not be lifted"
verify_public
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the new release did not stay healthy"
left=$(old_release_processes)
[[ -z $left ]] || die "processes run the previous release: $(echo $left)"
log "verified: process $NEW_PID runs $NEW_RELEASE at $RELEASE_COMMIT on $DB_REVISION; configuration, flags and ceilings unchanged; flags:"
flag_report "$NEW_PID"
PHASE=verified
ACTIVATED=1
writers_restart new || log "WARNING: not every writer unit was restarted (see above); the release itself is verified"
runtime_credential_writers_settled "$ROTATED_AT" \
    || log "WARNING: a writer that does not run on the rotated runtime credential was stopped (see above)"

systemctl show "$SERVICE" -p WorkingDirectory -p DropInPaths -p MainPID -p ActiveState >"$ROLLBACK_DIR/state/systemd-show.after.txt"
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state/state.txt"
echo "Running:          pid $NEW_PID, $NEW_CWD, HEAD $RELEASE_COMMIT, database $DB_REVISION (schema $RELEASE_SCHEMA)"
echo "Recovery point:   $RECOVERY_POINT ($PREVIOUS_SHORT at $PREVIOUS_DB_REVISION, taken under this window's fence)"
echo "Still NOLOGIN:    ${KEPT_FENCED:-none} (roles the new release does not use; an old worker cannot log in)"
echo "Runtime access:   [$POST_MIGRATION_LOGIN_ROLES] with new passwords for $RELEASE_SHORT ($DEPLOYMENT_ID); the previous ones no longer log in"
echo "Previous release: $OLD_RELEASE kept; it must not run on $DB_REVISION (rollback.sh refuses)"
echo "KALILLAC_RELEASE_${RELEASE_SHORT^^}_ACTIVATED_MIGRATED"
