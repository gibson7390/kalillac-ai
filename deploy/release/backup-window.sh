#!/usr/bin/env bash
# Kalillac AI: the SCHEDULED BACKUP WINDOW. One encrypted, signed recovery point of the database and the
# FileStore, taken under a full writer fence, then verified with decryption and recorded for monitoring.
#
# Usage (as root; kalillac-backup.service runs it from kalillac-backup.timer):
#   bash backup-window.sh --live release|previous [--check]
#     --live release   the service runs RELEASE_COMMIT at DB_REVISION (after the launch window)
#     --live previous  the service runs PREVIOUS_COMMIT at PREVIOUS_DB_REVISION (before it; e.g. the point the
#                      restoration rehearsal restores)
#     --check          the read-only preflight only: prints READY_FOR_BACKUP and changes nothing
#
# A recovery point needs a maintenance window (deploy/recovery/README.md, "Operator procedure for backups"): the
# DR tool cannot prove that writers stopped, so this script proves it, exactly as the migration window does. In
# one run, holding the deploy lock (never concurrent with stage, activate, window, reconfigure or rollback):
#   1. preflight (read-only): the running release by content (identify_live), the database revision, the DR tool,
#      the recovery user and its private collection, the source profile, the FileStore root and mount point,
#      the monitoring user; verified encryption at rest (required in production).
#   2. FENCE: writer and quiet units (WRITER_UNITS, BACKUP_QUIET_UNITS: monitoring and the admin server hold
#      database sessions) and the service are stopped; no process may remain in the release directory; every
#      fenced login role is NOLOGIN and no non-superuser session remains in the database.
#   3. The live FileStore root is bind-mounted read-only on BACKUP_RO_MOUNT (no submounts) and its device and
#      inode go into a per-run source profile with a fresh maintenance id.
#   4. CREATE as RECOVERY_OS_USER (the DR tool refuses root): a dry run, then the same inputs with --apply and
#      the dry run's binding token, within BACKUP_MAX_FENCE_SECONDS.
#   5. The mount is released, the fence lifted, the service started and verified by content exactly as before
#      (same release, configuration, flags and ceilings), the stopped units restarted.
#   6. VERIFY as RECOVERY_OS_USER: `inspect --identity --custody` decrypts and checks every artifact and key
#      version (contents_verified). The script signs the exact outcome line it saw with BACKUP_ATTESTATION_KEY
#      (kalillac_ops.recovery_attest).
#   7. RECORD, as OPS_USER: tools/ops_record_recovery.py checks the point's producer signature and completion
#      marker itself (from copies of the public manifest, its signature and COMPLETE) and the attestation, and only
#      then records `backup_created` and `contents_verified`.
#
# BACKUP_VERIFIED <point> is printed only when both outcomes were accepted by the recorder. Any failure records a
# failure outcome (an empty one counts as `interrupted`), so monitoring raises backup_failed or
# backup_verified_missing; nothing here can report a backup that monitoring did not verify. On any failure the
# service is restored and verified first: BACKUP_FAILED_SERVICE_RESTORED, or BACKUP_FAILED_SERVICE_NOT_RESTORED
# (MANUAL ACTION). A failure before the fence prints BACKUP_NOT_STARTED and changed nothing.
#
# Never touched: release pointers, unit files, environment files, flags, ceilings, the web root, other databases,
# and any key material (the keys are only passed by path to the DR tool and ssh-keygen). Nothing is restored here.

source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
load_all_conf

LIVE=""; CHECK_ONLY=0
while (($#)); do
    case $1 in
        --live) LIVE=${2:-}; shift 2 ;;
        --check) CHECK_ONLY=1; shift ;;
        *) die "usage: backup-window.sh --live release|previous [--check]" ;;
    esac
done
case $LIVE in
    release) LIVE_EXPECTED=$NEW_RELEASE; LIVE_COMMIT=$RELEASE_COMMIT; LIVE_BLOB=$APP_BLOB; LIVE_REVISION=$DB_REVISION ;;
    previous) LIVE_EXPECTED=$OLD_RELEASE_EXPECTED; LIVE_COMMIT=$PREVIOUS_COMMIT; LIVE_BLOB=$PREVIOUS_APP_BLOB
              LIVE_REVISION=${PREVIOUS_DB_REVISION:-$DB_REVISION} ;;
    *) die "usage: backup-window.sh --live release|previous [--check]" ;;
esac
banner backup-window

TS=$(date -u +%Y%m%dT%H%M%SZ)
readonly TS
ROLLBACK_DIR=$ROLLBACK_PARENT/backup-$TS
RUN_DIR=/run/kalillac-backup-$TS
readonly ROLLBACK_DIR RUN_DIR
readonly SYSTEM_PYTHON=/usr/bin/python3
PHASE=preflight
DONE=0
STOPPED=0
MOUNTED=0
OLD_PID=""
POINT=""
CREATE_OUT=""
INSPECT_OUT=""
CREATE_RECORDED=0
VERIFY_RECORDED=0
FAILED_LINE=""

hex32() { od -An -tx1 -N16 /dev/urandom | tr -d ' \n'; }
as_recovery() { runuser -u "$RECOVERY_OS_USER" -- "$SYSTEM_PYTHON" -B -E -s "$RECOVERY_TOOL" "$@" </dev/null; }
last_status() { "$SYSTEM_PYTHON" -I -B -c 'import json,sys
lines=[l for l in sys.stdin.read().splitlines() if l.strip()]
try: v=json.loads(lines[-1]); print(v.get("status","")+" "+str(v.get(sys.argv[1],"")))
except Exception: print("unreadable ")' "$1"; }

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
record() {   # record <operation> <outcome text> [<attested at> <attestation file>]
    local args=("$1") rc
    if [[ -d $EVIDENCE/collection ]]; then
        args+=(--collection "$EVIDENCE/collection" --allowed-signers "$EVIDENCE/allowed_signers")
    fi
    if [[ -n ${3:-} ]]; then args+=(--attested-at "$3" --attestation "$4" --operator-signers "$EVIDENCE/operator_signers"); fi
    printf '%s\n' "$2" | runuser -u "$OPS_USER" -- env -i PATH=/usr/bin:/bin KALILLAC_OPS_STATE_DIR="$OPS_STATE_DIR" \
        "$VENV_PYTHON" -I -B "$LIVE_RELEASE/candidate/tools/ops_record_recovery.py" "${args[@]}" >/dev/null
    rc=$?
    log "monitoring record $1: exit $rc (0 recorded, 2 refused, 1 not written)"
    return $rc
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
restore_service() {   # release the mount, lift the fence, start and verify the same release, restart units
    local ok=1 pid="" unit
    if ((MOUNTED)); then
        if umount -- "$BACKUP_RO_MOUNT"; then MOUNTED=0; log "read-only FileStore mount released"; else log "RESTORE: unmount FAILED"; ok=0; fi
    fi
    if ((STOPPED)); then
        unfence_logins && log "fence lifted for [$(cat "$ROLLBACK_DIR/state/fenced-roles")]" || { log "RESTORE: lifting the fence FAILED"; ok=0; }
        if ((ok)) && ! (verify_effective_unit "$LIVE_RELEASE"); then log "RESTORE: the unit no longer points at $LIVE_RELEASE"; ok=0; fi
        if ((ok)) && systemctl is-active --quiet "$SERVICE" && [[ "$(main_pid)" == "$OLD_PID" ]]; then
            # The failure came before the service was stopped: it must still be the same, healthy process.
            if wait_healthy "$LIVE_RELEASE/candidate" same "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
        elif ((ok)); then
            systemctl start "$SERVICE" || { log "RESTORE: start failed"; ok=0; }
            if ((ok)) && wait_healthy "$LIVE_RELEASE/candidate" new "$OLD_PID"; then pid=$HEALTHY_PID; else ok=0; fi
        fi
        if ((ok)) && (verify_running "$pid" "$LIVE_RELEASE" "$LIVE_COMMIT" "$LIVE_BLOB") \
            && [[ "$(config_hash "$pid")" == "$OLD_CONFIG_HASH" && "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] \
            && (verify_flags "$pid") && (verify_ceilings "$pid") && listener_owned_by "$pid"; then
            log "service running again as pid $pid: $LIVE_RELEASE at $LIVE_COMMIT, configuration, flags and ceilings unchanged"
            for unit in $(cat "$ROLLBACK_DIR/state/writers.active" 2>/dev/null); do
                systemctl start "$unit" && log "writer restarted: $unit" || { log "writer $unit did not start"; ok=0; }
            done
            STOPPED=0
        else
            ok=0
        fi
        # Monitoring and the admin server come back in every case, so a failure is seen and alerted.
        for unit in $(cat "$ROLLBACK_DIR/state/quiet.active" 2>/dev/null); do
            systemctl start "$unit" && log "restarted: $unit" || { log "$unit did not start"; ok=0; }
        done
    fi
    ((ok))
}

on_exit() {
    local status=$1
    trap - EXIT ERR INT TERM HUP
    ((status == 0 && DONE)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    if [[ $PHASE == preflight ]]; then
        echo "BACKUP_NOT_STARTED: nothing was stopped, mounted or fenced."
        exit "$status"
    fi
    restore_service; local restored=$?
    if [[ -n $OPS_USER && -n $OPS_STATE_DIR ]]; then
        if ((!CREATE_RECORDED)); then record create "$CREATE_OUT"
        elif ((!VERIFY_RECORDED)); then record inspect "$INSPECT_OUT"; fi
    fi
    rm -rf -- "$RUN_DIR" "$EVIDENCE"
    if ((restored == 0)); then
        echo "BACKUP_FAILED_SERVICE_RESTORED: no verified backup was produced; $SERVICE runs $LIVE_COMMIT again, verified. State: $ROLLBACK_DIR"
    else
        echo "BACKUP_FAILED_SERVICE_NOT_RESTORED: MANUAL ACTION REQUIRED. See the messages above and $ROLLBACK_DIR."
    fi
    exit "$status"
}
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ preflight (read-only)
log "Preflight ($LIVE release)"
require_root_and_tools
for tool in psql runuser mount umount findmnt mountpoint ssh-keygen od timeout; do
    command -v "$tool" >/dev/null || die "missing tool: $tool"
done
[[ $DB_CHECK == psql-peer ]] || die "the backup window needs DB_CHECK=psql-peer"
for key in DB_FENCE_ROLES RECOVERY_OS_USER RECOVERY_TOOL RECOVERY_COLLECTION RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY \
           RECOVERY_CUSTODY RECOVERY_OPERATOR_SIGNERS BACKUP_SOURCE_PROFILE BACKUP_RECIPIENTS BACKUP_SIGNING_KEY \
           BACKUP_FILES_ROOT BACKUP_RO_MOUNT BACKUP_ATTESTATION_KEY OPS_USER OPS_STATE_DIR; do
    [[ -n ${!key} ]] || die "production.env: $key is not set; the backup window cannot run"
done
for key in RECOVERY_TOOL RECOVERY_COLLECTION RECOVERY_ALLOWED_SIGNERS RECOVERY_IDENTITY RECOVERY_CUSTODY \
           RECOVERY_OPERATOR_SIGNERS BACKUP_SOURCE_PROFILE BACKUP_RECIPIENTS BACKUP_SIGNING_KEY BACKUP_FILES_ROOT \
           BACKUP_RO_MOUNT BACKUP_ATTESTATION_KEY OPS_STATE_DIR; do
    [[ ${!key} == /* && ${!key} != *[[:space:]]* ]] || die "$key must be an absolute path without spaces"
done
recovery_user_ok
[[ $OPS_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $OPS_USER != root && $OPS_USER != "$RECOVERY_OS_USER" ]] \
    || die "OPS_USER must be an unprivileged user other than RECOVERY_OS_USER"
id -u "$OPS_USER" >/dev/null 2>&1 || die "no OS user $OPS_USER"
expect_dir "$OPS_STATE_DIR"; [[ "$(stat -c '%U' -- "$OPS_STATE_DIR")" == "$OPS_USER" ]] || die "$OPS_STATE_DIR is not owned by $OPS_USER"
expect_file "$RECOVERY_TOOL"; expect_file "$RECOVERY_ALLOWED_SIGNERS"; expect_file "$RECOVERY_OPERATOR_SIGNERS"
expect_file "$SYSTEM_PYTHON"
for key in BACKUP_SOURCE_PROFILE BACKUP_ATTESTATION_KEY; do
    expect_file "${!key}"
    [[ "$(stat -c '%U' -- "${!key}")" == root && -z "$(find "${!key}" -maxdepth 0 -perm /077)" ]] \
        || die "$key must be owned by root with mode 600 or stricter"
done
for key in RECOVERY_IDENTITY RECOVERY_CUSTODY BACKUP_RECIPIENTS BACKUP_SIGNING_KEY; do
    runuser -u "$RECOVERY_OS_USER" -- test -r "${!key}" || die "$key is not readable by $RECOVERY_OS_USER"
done
expect_dir "$BACKUP_FILES_ROOT"; expect_dir "$BACKUP_RO_MOUNT"
! mountpoint -q -- "$BACKUP_RO_MOUNT" || die "$BACKUP_RO_MOUNT is already a mount point"
[[ -z "$(ls -A -- "$BACKUP_RO_MOUNT")" ]] || die "$BACKUP_RO_MOUNT is not empty"
runuser -u "$RECOVERY_OS_USER" -- test -r "$BACKUP_FILES_ROOT" -a -x "$BACKUP_FILES_ROOT" \
    || die "$BACKUP_FILES_ROOT is not readable by $RECOVERY_OS_USER"
"$SYSTEM_PYTHON" -I -B -c 'import json,sys
p=json.load(open(sys.argv[1]))
need={"deployment","pg","socket","port","database","user","system_id","activation","configuration","required_keys","features"}
filled={"source_sha","revision","application","files","files_device","files_inode","maintenance_id"}
sys.exit(0 if isinstance(p,dict) and need<=set(p) and not set(p)&filled and set(p)<=need else 1)' "$BACKUP_SOURCE_PROFILE" \
    || die "BACKUP_SOURCE_PROFILE must hold exactly the fixed DR source fields (the per-run fields are filled here)"
verify_volume_encryption required
acquire_deploy_lock
identify_live "$LIVE_EXPECTED" "$LIVE_COMMIT" "$LIVE_BLOB"
OLD_PID=$LIVE_PID
OLD_CONFIG_HASH=$(config_hash "$OLD_PID")
OLD_CEILING_HASH=$(ceiling_hash "$OLD_PID")
db_check "$LIVE_REVISION"
FENCE_TARGETS=$(fence_targets)
[[ -n $FENCE_TARGETS ]] || die "no login role would be fenced: DB_FENCE_ROLES does not cover the application"
log "running: pid $OLD_PID, $LIVE_RELEASE at $LIVE_COMMIT, database $LIVE_REVISION; roles to fence: $FENCE_TARGETS"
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
{ echo "window=backup"; echo "live=$LIVE"; echo "commit=$LIVE_COMMIT"; echo "revision=$LIVE_REVISION"; echo "pid=$OLD_PID"; } \
    >"$ROLLBACK_DIR/state/state.txt"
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
OLD_RELEASE=$LIVE_RELEASE
left=$(release_processes)
[[ -z $left ]] || die "processes still run inside a release directory: $(echo $left)"
fence_logins
for _ in $(seq 1 15); do fence_holds 2>/dev/null && break; sleep 2; done
fence_holds || die "the database fence does not hold"
FENCED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "fenced_at=$FENCED_AT" >>"$ROLLBACK_DIR/state/state.txt"
PHASE=fenced
log "fenced at $FENCED_AT"

# ================================================================ the read-only FileStore and the source profile
mount --bind -- "$BACKUP_FILES_ROOT" "$BACKUP_RO_MOUNT"
MOUNTED=1
mount -o remount,bind,ro -- "$BACKUP_RO_MOUNT"
findmnt -n -o OPTIONS --mountpoint "$BACKUP_RO_MOUNT" | tr ',' '\n' | grep -qx ro || die "$BACKUP_RO_MOUNT is not read-only"
install -d -m 700 -o "$RECOVERY_OS_USER" -- "$RUN_DIR"
POINT=$(hex32)
MAINTENANCE_ID=$(hex32)
[[ $POINT =~ ^[0-9a-f]{32}$ && $MAINTENANCE_ID =~ ^[0-9a-f]{32}$ ]] || die "could not allocate ids"
echo "point=$POINT" >>"$ROLLBACK_DIR/state/state.txt"
"$SYSTEM_PYTHON" -I -B -c 'import json,os,sys
base=json.load(open(sys.argv[1])); st=os.stat(sys.argv[5])
base.update(source_sha=sys.argv[2], revision=sys.argv[3], application=sys.argv[4], files=sys.argv[5],
            files_device=st.st_dev, files_inode=st.st_ino, maintenance_id=sys.argv[6])
fd=os.open(sys.argv[7], os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
os.write(fd, json.dumps(base, sort_keys=True).encode()); os.close(fd)' \
    "$BACKUP_SOURCE_PROFILE" "$LIVE_COMMIT" "$LIVE_REVISION" "$LIVE_RELEASE" "$BACKUP_RO_MOUNT" "$MAINTENANCE_ID" \
    "$RUN_DIR/source.json"
chown -- "$RECOVERY_OS_USER" "$RUN_DIR/source.json"

# ================================================================ create (under the fence)
PHASE=creating
create_args=(create --source "$RUN_DIR/source.json" --destination "$RECOVERY_COLLECTION" --point "$POINT"
             --recipients "$BACKUP_RECIPIENTS" --signing-key "$BACKUP_SIGNING_KEY"
             --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" --custody "$RECOVERY_CUSTODY")
dry=$(as_recovery "${create_args[@]}" 2>&1) || { CREATE_OUT=$dry; die "the backup dry run failed: $(last_status authorization <<<"$dry")"; }
read -r status token <<<"$(last_status authorization <<<"$dry")"
[[ $status == dry_run && $token =~ ^create:[0-9a-f]{64}$ ]] || { CREATE_OUT=$dry; die "the backup dry run gave no binding token"; }
fence_holds || die "the fence no longer holds"
CREATE_OUT=$(timeout --kill-after=30 "$BACKUP_MAX_FENCE_SECONDS" runuser -u "$RECOVERY_OS_USER" -- \
    "$SYSTEM_PYTHON" -B -E -s "$RECOVERY_TOOL" "${create_args[@]}" --apply --authorize "$token" </dev/null 2>&1) \
    || die "the backup failed: $(last_status point <<<"$CREATE_OUT")"
read -r status named <<<"$(last_status point <<<"$CREATE_OUT")"
[[ $status == backup_created && $named == "$POINT" ]] || die "the backup did not report backup_created for $POINT"
PHASE=created
log "recovery point $POINT created under the fence"

# ================================================================ service back first, then verify
restore_service || die "the service could not be restored after the backup"
PHASE=verifying
evidence_prepare
create_line=$(grep -v '^[[:space:]]*$' <<<"$CREATE_OUT" | tail -n 1)
record create "$create_line" || die "monitoring refused the backup_created record"
CREATE_RECORDED=1
INSPECT_OUT=$(as_recovery inspect --collection "$RECOVERY_COLLECTION" --point "$POINT" \
    --allowed-signers "$RECOVERY_ALLOWED_SIGNERS" --identity "$RECOVERY_IDENTITY" --custody "$RECOVERY_CUSTODY" 2>&1) \
    || die "verification failed: $(last_status point <<<"$INSPECT_OUT")"
read -r status named <<<"$(last_status point <<<"$INSPECT_OUT")"
[[ $status == contents_verified && $named == "$POINT" ]] || die "verification did not report contents_verified for $POINT"
inspect_line=$(grep -v '^[[:space:]]*$' <<<"$INSPECT_OUT" | tail -n 1)
attest inspect "$inspect_line" || die "the verification could not be attested"
record inspect "$inspect_line" "$ATTESTED_AT" "$ATTESTATION" || die "monitoring refused the contents_verified record"
VERIFY_RECORDED=1
PHASE=verified
rm -rf -- "$RUN_DIR" "$EVIDENCE"
DONE=1
echo "Point:    $POINT ($LIVE_COMMIT at $LIVE_REVISION, fenced at $FENCED_AT), contents verified and recorded"
echo "Service:  $SERVICE running $LIVE_COMMIT again, verified"
echo "BACKUP_VERIFIED $POINT"
