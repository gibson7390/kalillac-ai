#!/usr/bin/env bash
# Kalillac AI: the SCHEDULED BACKUP WINDOW. One encrypted, signed recovery point of the database and the
# FileStore, taken under a full writer fence, then verified with decryption and recorded for monitoring.
#
# Usage (as root; kalillac-backup.service runs it from kalillac-backup.timer with --scheduled):
#   bash backup-window.sh --live release|previous [--check] [--scheduled]
#     --live release   the service runs RELEASE_COMMIT at DB_REVISION (after the launch window)
#     --live previous  the service runs PREVIOUS_COMMIT at PREVIOUS_DB_REVISION (before it; e.g. the point the
#                      restoration rehearsal restores)
#     --check          the read-only preflight only: prints READY_FOR_BACKUP and changes nothing
#     --scheduled      run by the timer: refused unless the owner recorded that this exact release's backup window
#                      passed its staging verification ($ROLLBACK_PARENT/backup-schedule.approved, one line
#                      `kalillac-backup-schedule v1 <RELEASE_COMMIT>`, root-owned, mode 600). The timer therefore
#                      does nothing before that verification, even if it is enabled by mistake.
#
# A recovery point needs a maintenance window (deploy/recovery/README.md, "Operator procedure for backups"): the
# DR tool cannot prove that writers stopped, so this script proves it, exactly as the migration window does. In
# one run, holding the deploy lock (never concurrent with stage, activate, window, reconfigure or rollback):
#   1. preflight (read-only): the running release by content (identify_live), the database revision and identity
#      (cluster, database, data directory, port), the DR source profile bound to that database and the FileStore
#      bound to the application's, the DR tool, the recovery user and its private collection, the monitoring
#      recorder (from the STAGED release RELEASE_COMMIT, verified by content: the previous production release has no
#      recorder), the monitoring user, verified encryption of every storage location and the process identities
#      (required in production), and the edge traffic fence.
#   2. FENCE: writer and quiet units (WRITER_UNITS, BACKUP_QUIET_UNITS: monitoring and the admin server hold
#      database sessions) and the service are stopped; no process may remain in the release directory; every
#      fenced login role is NOLOGIN and no non-superuser session remains in the database.
#   3. CREATE under the fence (lib.sh dr_create_point): the FileStore bind-mounted read-only, a per-run DR source
#      profile with a fresh maintenance id, a dry run, then the same inputs with --apply and the dry run's binding
#      token, within BACKUP_MAX_FENCE_SECONDS; the fence is shown to hold before and after.
#   4. The service comes back UNDER THE EDGE TRAFFIC FENCE: the next-start configuration is the approved one, the
#      logins are unfenced, the service started and verified by content exactly as before (same release,
#      configuration, flags, ceilings, listener, process identities); only then is the traffic fence lifted and
#      the stopped units restarted. A service that does not verify is stopped again, its logins fenced again, and
#      the traffic fence stays: an unqualified application never gets traffic or database access.
#   5. VERIFY as RECOVERY_OS_USER: `inspect --identity --custody` decrypts and checks every artifact and key
#      version (contents_verified), and recoverycheck.py binds the point to this cluster, database, release,
#      revision and this run's fence (maintenance id, between the fence and the observed end of the creation).
#      The script signs the exact outcome line it saw with BACKUP_ATTESTATION_KEY (kalillac_ops.recovery_attest).
#   6. RECORD, as OPS_USER: tools/ops_record_recovery.py checks the point's producer signature and completion
#      marker itself (from copies of the public manifest, its signature and COMPLETE) and the attestation, and only
#      then records `backup_created` and `contents_verified`.
#
# BACKUP_VERIFIED <point> is printed only when both outcomes were accepted by the recorder. EVERY failure, from the
# first preflight check that can reach the recorder onwards, records a failure (an interrupted outcome, never a
# success line it did not complete), so monitoring raises backup_failed or backup_verified_missing; the last line
# says whether monitoring accepted that record (MONITORING_FAILURE_RECORDED) or not (MONITORING_NOT_TOLD: MANUAL
# ACTION). On any failure after the fence the service is restored and verified first: BACKUP_FAILED_SERVICE_RESTORED,
# or BACKUP_FAILED_SERVICE_NOT_RESTORED (MANUAL ACTION; the service is stopped and fenced). A failure before the
# fence prints BACKUP_NOT_STARTED and changed nothing. INT, TERM and HUP during that recovery are ignored.
#
# Never touched: release pointers, unit files, environment files, flags, ceilings, the web root, other databases,
# and any key material (the keys are only passed by path to the DR tool and ssh-keygen). Nothing is restored here.

source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
load_all_conf

LIVE=""; CHECK_ONLY=0; SCHEDULED=0
while (($#)); do
    case $1 in
        --live) LIVE=${2:-}; shift 2 ;;
        --check) CHECK_ONLY=1; shift ;;
        --scheduled) SCHEDULED=1; shift ;;
        *) die "usage: backup-window.sh --live release|previous [--check] [--scheduled]" ;;
    esac
done
case $LIVE in
    release) LIVE_EXPECTED=$NEW_RELEASE; LIVE_COMMIT=$RELEASE_COMMIT; LIVE_BLOB=$APP_BLOB; LIVE_REVISION=$DB_REVISION ;;
    previous) LIVE_EXPECTED=$OLD_RELEASE_EXPECTED; LIVE_COMMIT=$PREVIOUS_COMMIT; LIVE_BLOB=$PREVIOUS_APP_BLOB
              LIVE_REVISION=${PREVIOUS_DB_REVISION:-$DB_REVISION} ;;
    *) die "usage: backup-window.sh --live release|previous [--check] [--scheduled]" ;;
esac
banner backup-window

TS=$(date -u +%Y%m%dT%H%M%SZ)
readonly TS
ROLLBACK_DIR=$ROLLBACK_PARENT/backup-$TS
RUN_DIR=/run/kalillac-backup-$TS
readonly ROLLBACK_DIR RUN_DIR
# The monitoring recorder always comes from the staged release (it has the monitoring package; 54e38ecf does not).
readonly RECORDER=$NEW_RELEASE/candidate/tools/ops_record_recovery.py
PHASE=preflight
DONE=0
STOPPED=0
MOUNTED=0
RECORDER_OK=0
OLD_PID=""
POINT=""
MAINTENANCE_ID=""
CREATED_BY=""
FENCED_AT=""
CREATE_OUT=""
INSPECT_OUT=""
CREATE_RECORDED=0
VERIFY_RECORDED=0
FAILED_LINE=""

# ---------------------------------------------------------------- evidence for monitoring
# Owned by OPS_USER, beside (not inside) the recovery user's private run directory.
EVIDENCE=/run/kalillac-backup-evidence-$TS
evidence_prepare() {   # public copies only: the manifest, its signature, COMPLETE, the signers files
    install -d -m 700 -o "$OPS_USER" -- "$EVIDENCE"
    install -d -m 700 -o "$OPS_USER" -- "$EVIDENCE/collection"
    install -d -m 700 -o "$OPS_USER" -- "$EVIDENCE/collection/$POINT"
    local name
    for name in manifest.json manifest.json.sig COMPLETE; do
        install -m 600 -o "$OPS_USER" -- "$RECOVERY_COLLECTION/$POINT/$name" "$EVIDENCE/collection/$POINT/$name"
    done
    install -m 600 -o "$OPS_USER" -- "$RECOVERY_ALLOWED_SIGNERS" "$EVIDENCE/allowed_signers"
    install -m 600 -o "$OPS_USER" -- "$RECOVERY_OPERATOR_SIGNERS" "$EVIDENCE/operator_signers"
}
record() {   # record <operation> <outcome text> [<attested at> <attestation file> [--expect-* ...]]
    local args=("$1") text=$2 rc
    if [[ -d $EVIDENCE/collection ]]; then
        args+=(--collection "$EVIDENCE/collection" --allowed-signers "$EVIDENCE/allowed_signers")
    fi
    if [[ -n ${3:-} ]]; then
        args+=(--attested-at "$3" --attestation "$4" --operator-signers "$EVIDENCE/operator_signers")
        shift 4; args+=("$@")
    fi
    printf '%s\n' "$text" | runuser -u "$OPS_USER" -- env -i PATH=/usr/bin:/bin KALILLAC_OPS_STATE_DIR="$OPS_STATE_DIR" \
        "$VENV_PYTHON" -I -B "$RECORDER" "${args[@]}" >/dev/null
    rc=$?
    log "monitoring record $1: exit $rc (0 recorded, 2 refused, 1 not written)"
    return $rc
}
# A failure is recorded as what it was: the tool's own failure line when it printed one, otherwise an empty
# (interrupted) outcome. A success line this run did not finish with (backup_created or contents_verified that
# was not bound, attested or followed by a restored service) is never replayed as a success.
failure_text() {   # failure_text <tool output>
    local status
    read -r status _ <<<"$(last_status point <<<"$1")"
    case $status in backup_created|contents_verified|dry_run|unreadable|"") printf '' ;; *) grep -v '^[[:space:]]*$' <<<"$1" | tail -n 1 ;; esac
}
attest() {   # attest <operation> <exact outcome line> -> sets ATTESTED_AT, ATTESTATION
    ATTESTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    local message=$RUN_DIR/attestation-$1
    printf 'kalillac-recovery-outcome v1\n%s\n%s\n%s' "$1" "$ATTESTED_AT" "$2" >"$message"
    ssh-keygen -q -Y sign -n kalillac-recovery-outcome -f "$BACKUP_ATTESTATION_KEY" "$message" >/dev/null 2>&1 \
        || { log "the attestation could not be signed"; return 1; }
    install -m 600 -o "$OPS_USER" -- "$message.sig" "$EVIDENCE/attestation-$1.sig"
    ATTESTATION=$EVIDENCE/attestation-$1.sig
}

# ---------------------------------------------------------------- restoring the service
# The mount released; the service started and verified UNDER THE TRAFFIC FENCE before the fence is lifted; the
# stopped units restarted. A service that does not verify is stopped and fenced again, and gets no traffic.
restore_service() {
    local ok=1 pid="" unit approved=$ROLLBACK_DIR/state/env.approved
    if ((MOUNTED)); then
        if umount -- "$BACKUP_RO_MOUNT"; then MOUNTED=0; log "read-only FileStore mount released"; else log "RESTORE: unmount FAILED"; ok=0; fi
    fi
    ((STOPPED)) || return $((ok ? 0 : 1))
    if ! (verify_effective_unit "$LIVE_RELEASE"); then log "RESTORE: the unit no longer points at $LIVE_RELEASE"; ok=0; fi
    if ((ok)) && [[ -f $approved ]] && ! (env_check - "$approved"); then log "RESTORE: the next start would not use the approved configuration"; ok=0; fi
    if ((ok)) && systemctl is-active --quiet "$SERVICE" && [[ "$(main_pid)" == "$OLD_PID" ]]; then
        # The failure came before the service was stopped (and so before any login was fenced): it is the same,
        # still-serving process; it must still verify.
        if wait_healthy "$LIVE_RELEASE/candidate" same "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
        unfence_logins || { log "RESTORE: lifting the fence FAILED"; ok=0; }
    elif ((ok)); then
        traffic_fence_on || { log "RESTORE: the traffic fence could not be set: NOT starting $SERVICE"; ok=0; }
        if ((ok)); then unfence_logins && log "fence lifted for [$(cat "$ROLLBACK_DIR/state/fenced-roles")]" || { log "RESTORE: lifting the fence FAILED"; ok=0; }; fi
        if ((ok)); then systemctl start "$SERVICE" || { log "RESTORE: start failed"; ok=0; }; fi
        if ((ok)) && wait_healthy "$LIVE_RELEASE/candidate" new "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
    fi
    if ((ok)) && (verify_running "$pid" "$LIVE_RELEASE" "$LIVE_COMMIT" "$LIVE_BLOB") \
        && [[ "$(config_hash "$pid")" == "$OLD_CONFIG_HASH" && "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] \
        && (verify_flags "$pid") && (verify_ceilings "$pid") && listener_owned_by "$pid" \
        && { [[ ! -f $approved ]] || (env_check "$pid" "$approved"); } && (verify_process_isolation "$pid" required) \
        && { ((TRAFFIC_FENCED == 0)) || traffic_fence_proven running; }; then
        log "service verified as pid $pid: $LIVE_RELEASE at $LIVE_COMMIT, configuration, flags and ceilings unchanged"
        if ((TRAFFIC_FENCED)); then traffic_fence_off || { log "RESTORE: the traffic fence could not be lifted"; ok=0; }; fi
    else
        ok=0
        log "RESTORE: $SERVICE is NOT verified: stopping it, fencing its logins again, keeping the traffic fence"
        systemctl stop "$SERVICE" || log "RESTORE: stop failed"
        fence_logins || log "RESTORE: fencing FAILED"
    fi
    if ((ok)); then
        for unit in $(cat "$ROLLBACK_DIR/state/writers.active" 2>/dev/null); do
            systemctl start "$unit" && log "writer restarted: $unit" || { log "writer $unit did not start"; ok=0; }
        done
        STOPPED=0
    fi
    # Monitoring and the admin server come back in every case, so a failure is seen and alerted.
    for unit in $(cat "$ROLLBACK_DIR/state/quiet.active" 2>/dev/null); do
        systemctl start "$unit" && log "restarted: $unit" || { log "$unit did not start"; ok=0; }
    done
    ((ok))
}

report_monitoring() {   # report_monitoring <operation> <outcome text>: record the failure; say whether it was accepted
    if ((!RECORDER_OK)); then echo "MONITORING_NOT_TOLD: the recorder could not be verified; record this failure by hand."; return; fi
    if record "$1" "$2"; then echo "MONITORING_FAILURE_RECORDED: $1 (monitoring raises the backup alerts)"
    else echo "MONITORING_NOT_TOLD: the failure record was not accepted; MANUAL ACTION (see above)."; fi
}

on_exit() {
    local status=$1 restored
    trap - EXIT ERR
    trap '' INT TERM HUP          # the recovery below always runs to its end
    ((status == 0 && DONE)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    if [[ $PHASE == preflight ]]; then
        echo "BACKUP_NOT_STARTED: nothing was stopped, mounted or fenced."
        ((CHECK_ONLY)) || report_monitoring create ""
        exit "$status"
    fi
    restore_service; restored=$?
    if ((!CREATE_RECORDED)); then report_monitoring create "$(failure_text "$CREATE_OUT")"
    elif ((!VERIFY_RECORDED)); then report_monitoring inspect "$(failure_text "$INSPECT_OUT")"; fi
    rm -rf -- "$RUN_DIR" "$EVIDENCE"
    if ((restored == 0)); then
        echo "BACKUP_FAILED_SERVICE_RESTORED: no verified backup was produced; $SERVICE runs $LIVE_COMMIT again, verified. State: $ROLLBACK_DIR"
    else
        echo "BACKUP_FAILED_SERVICE_NOT_RESTORED: MANUAL ACTION REQUIRED. $SERVICE is not serving (stopped and fenced, or"
        echo "  not verified). See the messages above and $ROLLBACK_DIR."
        ((TRAFFIC_FENCED)) && echo "  The edge traffic fence is in place (nft list table inet $TRAFFIC_TABLE)."
    fi
    exit "$status"
}
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ preflight (read-only)
log "Preflight ($LIVE release)"
require_root_and_tools
for tool in psql runuser ssh-keygen; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done
[[ $DB_CHECK == psql-peer ]] || die "the backup window needs DB_CHECK=psql-peer"
for key in DB_FENCE_ROLES BACKUP_ATTESTATION_KEY OPS_USER OPS_STATE_DIR; do
    [[ -n ${!key} ]] || die "production.env: $key is not set; the backup window cannot run"
done
for key in BACKUP_ATTESTATION_KEY OPS_STATE_DIR; do
    [[ ${!key} == /* && ${!key} != *[[:space:]]* ]] || die "$key must be an absolute path without spaces"
done
[[ $OPS_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $OPS_USER != root && $OPS_USER != "$RECOVERY_OS_USER" ]] \
    || die "OPS_USER must be an unprivileged user other than RECOVERY_OS_USER"
id -u "$OPS_USER" >/dev/null 2>&1 || die "no OS user $OPS_USER"
expect_dir "$OPS_STATE_DIR"; [[ "$(stat -c '%U' -- "$OPS_STATE_DIR")" == "$OPS_USER" ]] || die "$OPS_STATE_DIR is not owned by $OPS_USER"
# The recorder, by content, from the staged release; from here on every failure is recorded.
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
expect_file "$RECORDER"
runuser -u "$OPS_USER" -- test -r "$RECORDER" || die "the monitoring recorder is not readable by $OPS_USER"
RECORDER_OK=1
if ((SCHEDULED)); then
    approval=$ROLLBACK_PARENT/backup-schedule.approved
    [[ -f $approval && ! -L $approval && "$(stat -c '%U %a' -- "$approval")" == "root 600" ]] \
        || die "scheduled backups are not approved: no $approval (written by the owner after the staging verification)"
    [[ "$(cat -- "$approval")" == "kalillac-backup-schedule v1 $RELEASE_COMMIT" ]] \
        || die "scheduled backups are approved for another release, not $RELEASE_COMMIT"
fi
dr_inputs_ok
# The DR source profile's deployment label: monitoring credits a verified point only when the decrypted point names
# it, this cluster and database, and this run's maintenance id (the binding dr_bound verified).
DR_DEPLOYMENT=$("$SYSTEM_PYTHON" -I -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["deployment"])' \
    "$BACKUP_SOURCE_PROFILE" 2>/dev/null) || die "the DR source profile names no deployment"
[[ $DR_DEPLOYMENT =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] || die "the DR source profile's deployment label is not a plain identifier"
for key in BACKUP_ATTESTATION_KEY; do
    expect_file "${!key}"
    [[ "$(stat -c '%U' -- "${!key}")" == root && -z "$(find "${!key}" -maxdepth 0 -perm /077)" ]] \
        || die "$key must be owned by root with mode 600 or stricter"
done
traffic_fence_ready
acquire_deploy_lock
identify_live "$LIVE_EXPECTED" "$LIVE_COMMIT" "$LIVE_BLOB"
OLD_PID=$LIVE_PID
OLD_RELEASE=$LIVE_RELEASE
OLD_CONFIG_HASH=$(config_hash "$OLD_PID")
OLD_CEILING_HASH=$(ceiling_hash "$OLD_PID")
verify_volume_encryption required "$OLD_PID"
verify_process_isolation "$OLD_PID" required
db_check "$LIVE_REVISION"
DB_IDENTITY=$(db_identity) || die "the database identity cannot be read"
DR_USER=$(dr_profile_user "$DB_IDENTITY") || die "BACKUP_SOURCE_PROFILE does not name this cluster, database, data directory and port"
filestore_bound "$OLD_PID"
FENCE_TARGETS=$(fence_targets)
[[ -n $FENCE_TARGETS ]] || die "no login role would be fenced: DB_FENCE_ROLES does not cover the application"
[[ " $FENCE_TARGETS " != *" $DR_USER "* ]] || die "the DR tool's login $DR_USER is a fenced role or a member of one"
log "running: pid $OLD_PID, $LIVE_RELEASE at $LIVE_COMMIT, database $LIVE_REVISION ($(identity_field "$DB_IDENTITY" 2) in cluster $(identity_field "$DB_IDENTITY" 0)); roles to fence: $FENCE_TARGETS"
log "Preflight passed"
if ((CHECK_ONLY)); then
    DONE=1
    echo "READY_FOR_BACKUP ($LIVE: $LIVE_COMMIT at $LIVE_REVISION)"
    exit 0
fi

# ================================================================ state, then the fence (first production change)
install -d -m 700 -- "$ROLLBACK_DIR" "$ROLLBACK_DIR/state"
printf '%s\n' "$FENCE_TARGETS" >"$ROLLBACK_DIR/state/fenced-roles"
: >"$ROLLBACK_DIR/state/writers.active"; : >"$ROLLBACK_DIR/state/quiet.active"
{ echo "window=backup"; echo "live=$LIVE"; echo "commit=$LIVE_COMMIT"; echo "revision=$LIVE_REVISION"; echo "pid=$OLD_PID"
  echo "db_identity=$DB_IDENTITY"; } >"$ROLLBACK_DIR/state/state.txt"
env_check "$OLD_PID" "" "$ROLLBACK_DIR/state/env.approved"
PHASE=fencing
for unit in $WRITER_UNITS; do systemctl is-active --quiet "$unit" && echo "$unit" >>"$ROLLBACK_DIR/state/writers.active"; done
for unit in $BACKUP_QUIET_UNITS; do systemctl is-active --quiet "$unit" && echo "$unit" >>"$ROLLBACK_DIR/state/quiet.active"; done
STOPPED=1
for unit in $BACKUP_QUIET_UNITS $WRITER_UNITS; do systemctl stop "$unit"; done
log "Stopping $SERVICE (pid $OLD_PID)"
systemctl stop "$SERVICE"
for unit in $BACKUP_QUIET_UNITS $WRITER_UNITS "$SERVICE"; do
    ! systemctl is-active --quiet "$unit" || die "$unit is still active after stop"
done
left=$(release_processes)
[[ -z $left ]] || die "processes still run inside a release directory: $(echo $left)"
fence_logins
for _ in $(seq 1 15); do fence_holds 2>/dev/null && break; sleep 2; done
fence_holds || die "the database fence does not hold"
[[ "$(db_identity)" == "$DB_IDENTITY" ]] || die "the database identity changed"
FENCED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "fenced_at=$FENCED_AT" >>"$ROLLBACK_DIR/state/state.txt"
PHASE=fenced
log "fenced at $FENCED_AT"

# ================================================================ create (under the fence)
PHASE=creating
dr_create_point "$LIVE_COMMIT" "$LIVE_REVISION" "$LIVE_RELEASE"
PHASE=created

# ================================================================ service back first, then verify
restore_service || die "the service could not be restored after the backup"
PHASE=verifying
evidence_prepare
create_line=$(grep -v '^[[:space:]]*$' <<<"$CREATE_OUT" | tail -n 1)
record create "$create_line" || die "monitoring refused the backup_created record"
CREATE_RECORDED=1
dr_inspect_point "$POINT" || die "verification of $POINT failed"
dr_bound "$POINT" "$LIVE_COMMIT" "$LIVE_REVISION" fence || die "the point is not bound to this deployment and this run's fence"
inspect_line=$(grep -v '^[[:space:]]*$' <<<"$INSPECT_OUT" | tail -n 1)
attest inspect "$inspect_line" || die "the verification could not be attested"
record inspect "$inspect_line" "$ATTESTED_AT" "$ATTESTATION" --expect-system-id "$(identity_field "$DB_IDENTITY" 0)" \
    --expect-database "$(identity_field "$DB_IDENTITY" 2)" --expect-maintenance-id "$MAINTENANCE_ID" \
    --expect-deployment "$DR_DEPLOYMENT" || die "monitoring refused the contents_verified record"
VERIFY_RECORDED=1
PHASE=verified
rm -rf -- "$RUN_DIR" "$EVIDENCE"
DONE=1
echo "Point:    $POINT ($LIVE_COMMIT at $LIVE_REVISION, fenced at $FENCED_AT, maintenance id $MAINTENANCE_ID), contents verified and recorded"
echo "Service:  $SERVICE running $LIVE_COMMIT again, verified before it got traffic"
echo "BACKUP_VERIFIED $POINT"
