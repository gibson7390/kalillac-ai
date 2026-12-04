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
#      checks it; the database at PREVIOUS_DB_REVISION; the migration configuration and the recovery tool;
#      the roles to fence, expanded to every login role that is a member of one (MD7).
#   2. state: the rollback directory window-<short>-<UTC>, as activate.sh writes it, plus the fence state.
#   3. FENCE (first production change): every running unit in WRITER_UNITS and the service are stopped;
#      no process may remain inside either release directory; every fenced login role is set NOLOGIN and
#      its sessions in this database are terminated; then no session of any non-superuser role may remain
#      in this database. The migration login (MIGRATION_DB_ROLE) is never fenced, and the migration
#      program is shown able to read the revision while the fence holds. Prints WINDOW_FENCED.
#   4. RECOVERY POINT: the operator takes a backup now, with deploy/recovery (the DR tool), from the
#      previous release at PREVIOUS_DB_REVISION, and types `MIGRATE <point>`. The point is inspected with
#      the operator's identity and custody (contents_verified) and must have been created after the fence
#      (recoverycheck.py). Typing ABORT, or any failure up to here, restores the previous release.
#      Typing MIGRATE is the explicit cutover authorization: nothing migrates without it.
#   5. MIGRATE: `alembic upgrade DB_REVISION` from the staged release, as MIGRATION_OS_USER with
#      MIGRATION_ENV_FILE, in a transient systemd unit, with lock_timeout and statement_timeout set by
#      PGOPTIONS (MD5). Alembic runs every revision in one transaction: on failure the database stays at
#      PREVIOUS_DB_REVISION and the previous release is restored.
#   6. ACTIVATE: the pointer swap of activate.sh (the service is stopped, so no restart of the previous
#      release ever happens), the fence lifted, the service started on the new release and verified
#      exactly as activate.sh verifies it, then the writer units restarted (any that runs from the
#      previous release directory stays stopped). Prints KALILLAC_RELEASE_<SHORT>_ACTIVATED_MIGRATED.
#
# After the migration has committed, nothing restarts the previous release: on any later failure the
# service is stopped, the fence put back, the writers left stopped, and WINDOW_HALTED_AFTER_MIGRATION is
# printed. Returning to the previous release then means restoring the recovery point (owner decision
# D-27); this script never restores, and rollback.sh refuses while the schema differs.
#
# Never touched: the web root, Nginx, unit files, environment files, flags, other databases, and any role
# outside the fence. Nothing here prints a secret; the migration environment file is checked for names only.
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
load_all_conf
banner window

TS=$(date -u +%Y%m%dT%H%M%SZ)
readonly TS
ROLLBACK_DIR=$ROLLBACK_PARENT/window-$RELEASE_SHORT-$TS
readonly ROLLBACK_DIR
PHASE=preflight
ACTIVATED=0
FAILED_LINE=""
OLD_PID=""
RECOVERY_POINT=""
readonly SYSTEM_PYTHON=/usr/bin/python3

# ---------------------------------------------------------------- fence helpers
sql_names() { local n out=""; for n in "$@"; do out+="${out:+,}'$n'"; done; printf 'ARRAY[%s]::name[]' "${out:-NULL}"; }

# Login roles to fence: the configured roles and every non-superuser role that is a member of one.
fence_targets() {
    local fence; fence=$(sql_names $DB_FENCE_ROLES)
    psql_ro "SELECT coalesce(string_agg(r.rolname, ' ' ORDER BY r.rolname), '') FROM pg_catalog.pg_roles r
             WHERE NOT r.rolsuper AND r.rolcanlogin
               AND (r.rolname = ANY ($fence) OR EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles g WHERE g.rolname = ANY ($fence)
                      AND pg_catalog.pg_has_role(r.oid, g.oid, 'MEMBER')))"
}

# Sessions in this database of any non-superuser role (other than this one).
foreign_sessions() {
    psql_ro "SELECT coalesce(string_agg(DISTINCT a.usename::text, ' '), '-') FROM pg_catalog.pg_stat_activity a
             JOIN pg_catalog.pg_roles r ON r.oid = a.usesysid
             WHERE a.datname = pg_catalog.current_database() AND a.pid <> pg_catalog.pg_backend_pid() AND NOT r.rolsuper"
}

fence_logins() {   # NOLOGIN for every recorded role, then terminate their sessions in this database
    local roles; roles=$(cat "$ROLLBACK_DIR/state/fenced-roles")
    [[ -n $roles ]] || return 0
    local sql="" r
    for r in $roles; do sql+="ALTER ROLE $r NOLOGIN; "; done
    psql_admin "$sql" >/dev/null
    psql_admin "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity
                WHERE datname = pg_catalog.current_database() AND pid <> pg_catalog.pg_backend_pid()
                  AND usename = ANY ($(sql_names $roles))" >/dev/null
}

unfence_logins() {   # LOGIN again for exactly the roles this run set NOLOGIN
    local roles; roles=$(cat "$ROLLBACK_DIR/state/fenced-roles" 2>/dev/null) || return 1
    [[ -n $roles ]] || return 0
    local sql="" r
    for r in $roles; do sql+="ALTER ROLE $r LOGIN; "; done
    psql_admin "$sql" >/dev/null
}

fence_holds() {   # every recorded role NOLOGIN and no non-superuser session in this database
    local roles n
    roles=$(cat "$ROLLBACK_DIR/state/fenced-roles")
    if [[ -n $roles ]]; then
        n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolcanlogin AND rolname = ANY ($(sql_names $roles))")
        [[ $n == 0 ]] || { log "fence: $n fenced role(s) can log in again"; return 1; }
    fi
    # '-' means none; an empty answer means the query failed (this function may run where errexit is off).
    n=$(foreign_sessions)
    [[ $n == - ]] || { log "fence: sessions of [${n:-unknown: the check failed}] are open in $DB_NAME"; return 1; }
}

release_processes() {   # processes whose working directory is inside a release directory
    local proc cwd
    for proc in /proc/[0-9]*; do
        cwd=$(readlink "$proc/cwd" 2>/dev/null) || continue
        case $cwd in "$OLD_RELEASE"|"$OLD_RELEASE"/*|"$NEW_RELEASE"|"$NEW_RELEASE"/*) echo "${proc#/proc/}" ;; esac
    done
}

# The migration program, as the migration OS user, with its environment file, from the staged release.
run_alembic() {   # run_alembic <alembic arguments...>
    systemd-run --quiet --wait --pipe --collect --unit="kalillac-migration-$RELEASE_SHORT-$TS-$1" \
        -p User="$MIGRATION_OS_USER" -p EnvironmentFile="$MIGRATION_ENV_FILE" -p WorkingDirectory="$NEW_CWD" \
        -E PGOPTIONS="-c lock_timeout=$MIGRATION_LOCK_TIMEOUT -c statement_timeout=$MIGRATION_STATEMENT_TIMEOUT" \
        -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONNOUSERSITE=1 \
        "$VENV_PYTHON" -m alembic -c alembic.ini "$@" </dev/null
}

alembic_current() {   # the revision the migration program reads, as one word
    local out
    out=$(run_alembic current 2>&1) || { log "alembic current: $(tail -n 1 <<<"$out")"; return 1; }
    sed -nE 's/^([A-Za-z0-9_.-]{1,32})( \(head\))?$/\1/p' <<<"$out" | tail -n 1
}

# ---------------------------------------------------------------- recovery and halt
writers_restart() {   # restart the writer units this run stopped, except any that runs the previous release
    local unit ok=0
    for unit in $(cat "$ROLLBACK_DIR/state/writers.active" 2>/dev/null); do
        if [[ $1 == new && "$(systemctl cat "$unit" 2>/dev/null)" == *"$OLD_RELEASE"* ]]; then
            log "WRITER $unit references $OLD_RELEASE: left STOPPED (it must not run on $DB_REVISION)"; ok=1; continue
        fi
        systemctl start "$unit" && log "writer restarted: $unit" || { log "writer $unit did not start"; ok=1; }
    done
    return $ok
}

restore_previous() {   # before the migration committed: lift the fence, start the previous release, verify
    local ok=1 pid rev approved=$ROLLBACK_DIR/state/env.approved
    if [[ $DB_CHECK != none ]]; then
        rev=$(db_revision 2>/dev/null)
        [[ $rev == "$PREVIOUS_DB_REVISION" ]] || { log "RESTORE: the database is at '$rev', not $PREVIOUS_DB_REVISION: NOT starting $PREVIOUS_SHORT"; return 1; }
    fi
    if (verify_effective_unit "$OLD_RELEASE"); then :; else log "RESTORE: the unit no longer points at $OLD_RELEASE"; return 1; fi
    unfence_logins && log "RESTORE: fenced roles may log in again" || { log "RESTORE: lifting the fence FAILED"; ok=0; }
    if ((ok)) && ! (env_check - "$approved"); then log "RESTORE: NOT starting: the next start would not use the approved configuration"; ok=0; fi
    if ((ok)); then
        systemctl start "$SERVICE" || { log "RESTORE: start failed"; ok=0; }
        if ((ok)) && wait_healthy "$OLD_RELEASE/candidate" new "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
    fi
    if ((ok)) && (verify_running "$pid" "$OLD_RELEASE" "$PREVIOUS_COMMIT" "$PREVIOUS_APP_BLOB") && (env_check "$pid" "$approved") \
        && [[ "$(config_hash "$pid")" == "$OLD_CONFIG_HASH" && "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] \
        && (verify_flags "$pid") && (verify_ceilings "$pid"); then
        log "RESTORE: $PREVIOUS_SHORT running again as pid $pid, verified by content, configuration unchanged"
    else ok=0; fi
    writers_restart previous || ok=0
    ((ok))
}

halt_after_migration() {   # after the migration committed: never the previous release
    log "HALT: stopping $SERVICE and putting the fence back"
    systemctl stop "$SERVICE" || log "HALT: stop failed"
    fence_logins || log "HALT: fencing FAILED"
    fence_holds || log "HALT: the fence does not hold"
}

on_exit() {
    local status=$1 rev
    trap - EXIT ERR INT TERM HUP
    ((status == 0 && ACTIVATED)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    if [[ $PHASE == migrating ]]; then
        rev=$(db_revision 2>/dev/null)
        if [[ $rev == "$PREVIOUS_DB_REVISION" ]]; then log "the migration did not commit: the database is still at $rev"; PHASE=fenced
        else PHASE=migrated; fi
    fi
    case $PHASE in
        preflight|backup)
            echo "FAILED_BEFORE_PRODUCTION_CHANGE: nothing was stopped or fenced (pid $(main_pid) still running)."
            [[ -d $ROLLBACK_DIR ]] && echo "(state was written to $ROLLBACK_DIR; it changes nothing)"
            ;;
        fencing|fenced)
            if restore_previous; then echo "WINDOW_ABORTED_RECOVERED: nothing migrated; $PREVIOUS_SHORT restarted and verified; fence lifted."
            else echo "WINDOW_ABORT_INCOMPLETE: MANUAL ACTION REQUIRED. Nothing migrated. See the messages above and $ROLLBACK_DIR."; fi
            ;;
        *)
            halt_after_migration
            echo "WINDOW_HALTED_AFTER_MIGRATION: the database is at '$(db_revision 2>/dev/null)'. $SERVICE is STOPPED and the fence is in place."
            echo "  $PREVIOUS_SHORT must not be started on this schema. Either correct forward, or restore recovery point"
            echo "  ${RECOVERY_POINT:-<none recorded>} (owner decision D-27). State: $ROLLBACK_DIR"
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
for key in DB_FENCE_ROLES MIGRATION_DB_ROLE MIGRATION_OS_USER MIGRATION_ENV_FILE RECOVERY_TOOL RECOVERY_COLLECTION \
           RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY RECOVERY_CUSTODY; do
    [[ -n ${!key} ]] || die "production.env: $key is not set (a production fact still to be recorded); the window cannot run"
done
for key in MIGRATION_ENV_FILE RECOVERY_TOOL RECOVERY_COLLECTION RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY RECOVERY_CUSTODY; do
    [[ ${!key} == /* && ${!key} != *[[:space:]]* ]] || die "$key must be an absolute path without spaces"
done
[[ $MIGRATION_OS_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $MIGRATION_OS_USER != root ]] || die "MIGRATION_OS_USER must be an unprivileged user name"
id -u "$MIGRATION_OS_USER" >/dev/null 2>&1 || die "no OS user $MIGRATION_OS_USER"
expect_file "$MIGRATION_ENV_FILE"
[[ "$(stat -c '%U' -- "$MIGRATION_ENV_FILE")" == root && -z "$(find "$MIGRATION_ENV_FILE" -maxdepth 0 -perm /077)" ]] \
    || die "$MIGRATION_ENV_FILE must be owned by root with mode 600 or stricter"
# Names only; no value is read into this process.
grep -Eq '^[[:space:]]*PGOPTIONS[[:space:]]*=' -- "$MIGRATION_ENV_FILE" && die "$MIGRATION_ENV_FILE sets PGOPTIONS: the window sets the migration timeouts itself"
grep -Eq '^(KALILLAC_DATABASE_URL|KALILLAC_DB_ENABLED)=' -- "$MIGRATION_ENV_FILE" || die "$MIGRATION_ENV_FILE names no database setting"
grep -Eq '^KALILLAC_V1_SECURITY_OPERATOR_ROLE=' -- "$MIGRATION_ENV_FILE" || die "$MIGRATION_ENV_FILE does not name KALILLAC_V1_SECURITY_OPERATOR_ROLE (0022 needs role P; see provision_roles.py)"
expect_file "$RECOVERY_TOOL"; expect_dir "$RECOVERY_COLLECTION"; expect_file "$RECOVERY_ALLOWED_SIGNERS"
expect_file "$RECOVERY_IDENTITY"; expect_file "$RECOVERY_CUSTODY"; expect_file "$SYSTEM_PYTHON"
exec {TTY_FD}</dev/tty || die "the window needs an interactive terminal (it asks for the recovery point)"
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
verify_volume_encryption
OLD_WEBROOT_HASH=$(webroot_hash)
app_preflight "$OLD_PID" "$NEW_RELEASE"
"$VENV_PYTHON" -I -B -c 'import alembic, sqlalchemy, psycopg' || die "the environment $VENV cannot import alembic, sqlalchemy and psycopg"
db_check "$PREVIOUS_DB_REVISION"

FENCE_TARGETS=$(fence_targets)
n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = ANY ($(sql_names $DB_FENCE_ROLES))")
[[ $n == "$(wc -w <<<"$DB_FENCE_ROLES")" ]] || die "not every role in DB_FENCE_ROLES exists"
[[ " $FENCE_TARGETS " != *" $MIGRATION_DB_ROLE "* ]] || die "the migration login $MIGRATION_DB_ROLE is a fenced role or a member of one"
n=$(psql_ro "SELECT count(*) FROM pg_catalog.pg_roles WHERE rolcanlogin AND NOT rolsuper AND rolname = '$MIGRATION_DB_ROLE'")
[[ $n == 1 ]] || die "the migration login $MIGRATION_DB_ROLE is not an existing non-superuser login role"
log "login roles to fence (configured roles and their members): ${FENCE_TARGETS:-none}"
[[ -n $FENCE_TARGETS ]] || die "no login role would be fenced: DB_FENCE_ROLES does not cover the application"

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
current=$(alembic_current) || die "the migration program cannot read the database while fenced"
[[ $current == "$PREVIOUS_DB_REVISION" ]] || die "the migration program reads revision '$current', expected $PREVIOUS_DB_REVISION"
log "the migration login reads $current while the fence holds"
echo "WINDOW_FENCED"

# ================================================================ recovery point and cutover authorization
echo
echo "Take the recovery point now, with the DR tool (deploy/recovery), from $PREVIOUS_SHORT at $PREVIOUS_DB_REVISION."
echo "Then type exactly:   MIGRATE <32-hex point id>     (the cutover authorization)"
echo "or:                  ABORT                        (restart $PREVIOUS_SHORT; nothing migrates)"
while :; do
    read -r -u "$TTY_FD" -p "window> " answer || die "no answer (terminal closed)"
    case $answer in
        ABORT) log "operator: ABORT"; exit 3 ;;
        MIGRATE\ *)
            point=${answer#MIGRATE }
            [[ $point =~ ^[0-9a-f]{32}$ ]] || { echo "the point id is 32 lowercase hex characters"; continue; }
            out=$("$SYSTEM_PYTHON" -B -E -s "$RECOVERY_TOOL" inspect --collection "$RECOVERY_COLLECTION" --point "$point" \
                --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" --identity "$RECOVERY_IDENTITY" --custody "$RECOVERY_CUSTODY" 2>&1) \
                || { echo "inspection failed: $(tail -n 1 <<<"$out")"; continue; }
            printf '%s\n' "$out" >"$ROLLBACK_DIR/state/recovery-inspect.json"
            verdict=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/recoverycheck.py" --point "$point" --source-sha "$PREVIOUS_COMMIT" \
                --revision "$PREVIOUS_DB_REVISION" --not-before "$FENCED_AT" <<<"$out") || { echo "$verdict"; continue; }
            log "$verdict"
            RECOVERY_POINT=$point
            echo "recovery_point=$point" >>"$ROLLBACK_DIR/state/state.txt"
            break ;;
        *) echo "type MIGRATE <point> or ABORT" ;;
    esac
done
fence_holds || die "the fence no longer holds"
db_check "$PREVIOUS_DB_REVISION"

# ================================================================ migrate
PHASE=migrating
log "Migrating $PREVIOUS_DB_REVISION -> $DB_REVISION (lock_timeout $MIGRATION_LOCK_TIMEOUT, statement_timeout $MIGRATION_STATEMENT_TIMEOUT)"
run_alembic upgrade "$DB_REVISION" 2>&1 | sed 's/^/  migration: /'
rev=$(db_revision)
[[ $rev == "$DB_REVISION" ]] || die "after the migration the database is at '$rev', not $DB_REVISION"
PHASE=migrated
echo "migrated_utc=$(date -u +%Y%m%dT%H%M%SZ)" >>"$ROLLBACK_DIR/state/state.txt"
log "database at $DB_REVISION"
db_check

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
unfence_logins
log "fence lifted for [$FENCE_TARGETS]"
systemctl start "$SERVICE"
wait_healthy "$NEW_CWD" new 0 || die "the new release did not become healthy"
NEW_PID=$HEALTHY_PID
env_check "$NEW_PID" "$ROLLBACK_DIR/state/env.approved"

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
verify_public
db_check
verify_release_tree "$OLD_RELEASE" "$PREVIOUS_COMMIT"
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the new release did not stay healthy"
log "verified: process $NEW_PID runs $NEW_RELEASE at $RELEASE_COMMIT on $DB_REVISION; configuration, flags and ceilings unchanged; flags:"
flag_report "$NEW_PID"
PHASE=verified
ACTIVATED=1
writers_restart new || log "WARNING: not every writer unit was restarted (see above); the release itself is verified"

systemctl show "$SERVICE" -p WorkingDirectory -p DropInPaths -p MainPID -p ActiveState >"$ROLLBACK_DIR/state/systemd-show.after.txt"
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state/state.txt"
echo "Running:          pid $NEW_PID, $NEW_CWD, HEAD $RELEASE_COMMIT, database $DB_REVISION"
echo "Recovery point:   $RECOVERY_POINT ($PREVIOUS_SHORT at $PREVIOUS_DB_REVISION, taken after the fence)"
echo "Previous release: $OLD_RELEASE kept; it must not run on $DB_REVISION (rollback.sh refuses)"
echo "KALILLAC_RELEASE_${RELEASE_SHORT^^}_ACTIVATED_MIGRATED"
