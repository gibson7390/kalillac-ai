#!/usr/bin/env bash
# Kalillac AI: ACTIVATE a staged release, with automatic and verified rollback.
#
# Usage (as root, inside tmux or screen, after stage.sh printed STAGED_OK):
#   bash activate.sh 2>&1 | tee "activate-$(date -u +%Y%m%dT%H%M%SZ).log"
#
# Production changes, and nothing else:
#   * the release pointer drop-in. The EFFECTIVE pointer is the last loaded drop-in that assigns
#     WorkingDirectory or ExecStart (not necessarily the last drop-in: production loads
#     provider-ceilings.conf after it). It must be exactly "[Service] WorkingDirectory=<previous>/
#     candidate, ExecStart=, ExecStart=<venv python> <previous>/launch-production.py". It is replaced
#     by ONE pointer to the new release at the same position in the load order: a stable name
#     (<same z prefix>-kalillac-active-release.conf) that later releases rewrite in place. A legacy
#     per-release pointer is moved into the rollback directory, so the drop-in count does not grow.
#     Every other drop-in (including provider-ceilings.conf), unit file, environment file and flag is
#     left byte-for-byte as it is and verified so.
#   * one restart of the service.
# Before the restart, systemd's drop-in list and the effective WorkingDirectory and ExecStart are read
# back. After it, the main process (the launcher has exec'd the server in place) must carry exactly
# the approved argv (PROCESS_ARGV) from the release directory, hold the port, and keep the flags and
# provider ceilings it had before.
# The web root, Nginx, the database and its schema are not touched; the previous release directory is
# kept and verified as the rollback target. A release that moves the schema (DB_REVISION differs from
# PREVIOUS_DB_REVISION) is refused here: only window.sh activates it.
#
# Failure handling by phase:
#   preflight/backup  -> nothing in production changed: no reload, no restart, nothing to undo.
#   pointer/reloaded  -> drop-ins restored and reloaded; the original process was never restarted and
#                        is verified to be still serving.
#   restarted         -> drop-ins restored, reloaded, previous release restarted, and the running process
#                        verified (cwd, exact argv, executable, Git HEAD and every tracked file, launcher,
#                        configuration and provider-ceiling hashes, flags, listener, health).
# ROLLBACK_RECOVERED is printed only when all of that holds; otherwise ROLLBACK_INCOMPLETE.
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
load_all_conf
banner activate

TS=$(date -u +%Y%m%dT%H%M%SZ)
readonly TS
ROLLBACK_DIR=$ROLLBACK_PARENT/release-$RELEASE_SHORT-$TS
readonly ROLLBACK_DIR
PHASE=preflight
ACTIVATED=0
FAILED_LINE=""
OLD_PID=""

on_exit() {
    local status=$1
    trap - EXIT ERR INT TERM HUP
    ((status == 0 && ACTIVATED)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    case $PHASE in
        preflight|backup)
            local pid; pid=$(main_pid)
            echo "FAILED_BEFORE_PRODUCTION_CHANGE: drop-ins untouched, no reload, no restart (pid ${pid:-?} still running${OLD_PID:+, was $OLD_PID})."
            [[ -d $ROLLBACK_DIR ]] && echo "(backups were written to $ROLLBACK_DIR; they change nothing)"
            ;;
        pointer|reloaded)
            if rollback_to_previous no; then echo "ROLLBACK_RECOVERED: $PREVIOUS_SHORT never stopped; drop-ins restored; no restart was needed."
            else echo "ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED (see the messages above and $ROLLBACK_DIR)"; fi
            ;;
        *)
            if rollback_to_previous yes; then echo "ROLLBACK_RECOVERED: $PREVIOUS_SHORT restarted and verified running ($OLD_RELEASE)."
            else echo "ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED (see the messages above and $ROLLBACK_DIR)"; fi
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
! migrating_release || die "this release migrates the database ($PREVIOUS_DB_REVISION -> $DB_REVISION): activate it with window.sh, never here"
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
verify_webroot_policy "$NEW_RELEASE"
OLD_WEBROOT_HASH=$(webroot_hash)
log "staged: $NEW_RELEASE at $RELEASE_COMMIT verified by content; launcher identical to the running one"
app_preflight "$OLD_PID" "$NEW_RELEASE"
db_check

plan_pointer_swap
log "Preflight passed: $OLD_RELEASE ($PREVIOUS_SHORT) -> $NEW_RELEASE ($RELEASE_SHORT)"

# ================================================================ backups (no production change)
PHASE=backup
write_activation_state
log "backups and state written to $ROLLBACK_DIR"

# ================================================================ pointer swap (first production change)
PHASE=pointer
install_pointer

PHASE=reloaded
systemctl daemon-reload
verify_pointer_reloaded
# Immediately before the restart: the release (tracked files, artifacts, bytecode, permissions)
# and the configuration the restart will use, again.
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
env_check "$OLD_PID" "$ROLLBACK_DIR/state/env.approved"
log "release and next-start configuration verified immediately before restart"

# ================================================================ restart
PHASE=restarted
log "Restarting $SERVICE"
systemctl restart "$SERVICE"
wait_healthy "$NEW_CWD" new "$OLD_PID" || die "the new release did not become healthy"
NEW_PID=$HEALTHY_PID
env_check "$NEW_PID" "$ROLLBACK_DIR/state/env.approved"
log "healthy: pid $NEW_PID ($HEALTH_STABLE_CHECKS consecutive checks)"

# ================================================================ verification
verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
cmp -s "$OLD_RELEASE/$LAUNCHER_NAME" "$NEW_RELEASE/$LAUNCHER_NAME" || die "launchers differ"
[[ "$(config_hash "$NEW_PID")" == "$OLD_CONFIG_HASH" ]] || die "provider/feature configuration changed across the restart"
verify_flags "$NEW_PID"
verify_ceilings "$NEW_PID"
[[ "$(ceiling_hash "$NEW_PID")" == "$OLD_CEILING_HASH" ]] || die "provider ceiling settings changed across the restart"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"
[[ "$(webroot_hash)" == "$OLD_WEBROOT_HASH" ]] || die "web root changed"
verify_inactive_routes
verify_public
db_check
verify_release_tree "$OLD_RELEASE" "$PREVIOUS_COMMIT"
[[ "$(sha256 "$OLD_RELEASE/$LAUNCHER_NAME")" == "$OLD_LAUNCHER_SHA" ]] || die "previous release launcher changed"
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the new release did not stay healthy"
log "verified: process $NEW_PID runs $NEW_RELEASE at $RELEASE_COMMIT (tracked files exact, launcher identical);"
log "  argv exactly the approved invocation; executable $(readlink -f -- "$VENV_PYTHON"); listener owned by $NEW_PID"
log "  provider ceilings enabled, settings unchanged (hash); configuration hash unchanged; flags:"
flag_report "$NEW_PID"
log "  inactive routes 404; web root unchanged; previous release intact and verified by content"

systemctl show "$SERVICE" -p WorkingDirectory -p DropInPaths -p MainPID -p ActiveState >"$ROLLBACK_DIR/state/systemd-show.after.txt"
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state/state.txt"
PHASE=verified
ACTIVATED=1
echo "Running:          pid $NEW_PID, $NEW_CWD, HEAD $RELEASE_COMMIT"
echo "Rollback target:  $OLD_RELEASE ($PREVIOUS_COMMIT), kept"
echo "Manual rollback:  ROLLBACK_DIR=$ROLLBACK_DIR bash rollback.sh"
echo "KALILLAC_RELEASE_${RELEASE_SHORT^^}_ACTIVATED"
