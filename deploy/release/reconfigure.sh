#!/usr/bin/env bash
# Kalillac AI: switch the RUNNING release to an authorized configuration profile (feature flags), with
# automatic and verified rollback. No code, schema, release pointer or web root change.
#
# Usage (as root, inside tmux or screen, with the owner's authorization for this profile):
#   bash reconfigure.sh check <profile.env>     read-only; ends READY_TO_RECONFIGURE <NAME>
#   bash reconfigure.sh apply <profile.env>     ends KALILLAC_PROFILE_<NAME>_ACTIVE
#
# A profile (profiles/*.env.template; KEY=VALUE, parsed, never sourced) names the release commit it is for
# and the complete flag policy that must hold once it is active: FLAGS_OFF, FLAGS_ON, FLAG_VALUES, the
# tables that must still be empty, the routes still inactive, and PROFILE_CHANGES: the exact non-flag names
# the operator adds to the service's EnvironmentFile for it BEFORE this runs (provider and Stripe keys,
# finance limits, SMTP settings). The next start may differ from the running process in those names and in
# the flags the profile changes, nothing else (envcheck.py --allow-changes, which also refuses any ceiling,
# the model and interpreter settings outright).
#
# Production changes, and nothing else:
#   * one drop-in owned by this tool, $DROPIN_DIR/zz-kalillac-profile.conf: Environment= lines for exactly
#     the flags whose value the profile sets differently from the release's own policy (never a secret);
#     a profile equal to the release policy removes it;
#   * one restart of the service;
#   * $ROLLBACK_PARENT/profile/active.env, written last, so check.sh, stage.sh, activate.sh and window.sh
#     judge the running release by the profile.
#
# Failure handling by phase:
#   preflight/backup  -> nothing changed: RECONFIGURE_NOT_STARTED.
#   dropin            -> drop-in restored exactly and systemd reloaded; the process was never restarted.
#   restarted         -> drop-in restored, reloaded, the service restarted under the previous policy and
#                        verified (release, flags, ceilings, health): RECONFIGURE_ROLLED_BACK.
# Otherwise RECONFIGURE_ROLLBACK_INCOMPLETE. Names in PROFILE_CHANGES stay in the EnvironmentFile after a
# rollback (their features are off again); the operator removes them if wanted.
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
MODE=${1:-}
PROFILE_FILE=${2:-}
[[ ($MODE == check || $MODE == apply) && -n $PROFILE_FILE ]] || die "usage: reconfigure.sh check|apply <profile.env>"
load_all_conf
banner reconfigure

readonly PROFILE_DROPIN_NAME=zz-kalillac-profile.conf
TS=$(date -u +%Y%m%dT%H%M%SZ)
PHASE=preflight
DONE=0
FAILED_LINE=""
OLD_PID=""
RESTARTED=0

restore_profile_dropin() {
    local target=$DROPIN_DIR/$PROFILE_DROPIN_NAME saved=$ROLLBACK_DIR/dropin.before tmp
    if [[ -f $saved ]]; then
        tmp=$DROPIN_DIR/.kalillac-profile-restore-$$.tmp
        cp -p -- "$saved" "$tmp" && mv -T -- "$tmp" "$target" || return 1
    else
        rm -f -- "$target" || return 1
    fi
    [[ -z ${DROPIN_TMP:-} ]] || rm -f -- "$DROPIN_TMP"
    systemctl daemon-reload
}

on_exit() {
    local status=$1
    trap - EXIT ERR INT TERM HUP
    ((status == 0 && DONE)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    case $PHASE in
        preflight|backup)
            echo "RECONFIGURE_NOT_STARTED: nothing in production changed${OLD_PID:+ (pid $OLD_PID still running)}."
            ;;
        *)
            policy_load BEFORE_
            if restore_profile_dropin && (verify_effective_unit "$NEW_RELEASE") \
                && { ((RESTARTED == 0)) && [[ "$(main_pid)" == "$OLD_PID" ]] && health_ok \
                     || { ((RESTARTED)) && systemctl restart "$SERVICE" && wait_healthy "$NEW_CWD" new "${NEW_PID:-$OLD_PID}"; }; } \
                && (verify_flags "$(main_pid)") && (verify_ceilings "$(main_pid)") \
                && [[ "$(ceiling_hash "$(main_pid)")" == "$OLD_CEILING_HASH" ]]; then
                echo "RECONFIGURE_ROLLED_BACK: previous configuration restored and verified (pid $(main_pid))."
            else
                echo "RECONFIGURE_ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED (saved drop-in and state in $ROLLBACK_DIR)"
            fi
            ;;
    esac
    exit "$status"
}
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ preflight (read-only)
require_root_and_tools
acquire_deploy_lock
read_profile "$PROFILE_FILE"
[[ $PROFILE_RELEASE == "$RELEASE_COMMIT" ]] || die "the profile is for $PROFILE_RELEASE, the release is $RELEASE_COMMIT"
policy_save BEFORE_

# Every flag the policy in force pins must be pinned by the profile too (a profile states the whole policy).
for name in $FLAGS_OFF $FLAGS_ON; do
    [[ " $PROFILE_POLICY_FLAGS_OFF $PROFILE_POLICY_FLAGS_ON " == *" $name "* ]] || die "the profile does not state $name"
done
for pair in $FLAG_VALUES; do
    [[ " ${PROFILE_POLICY_FLAG_VALUES} " == *" ${pair%%=*}="* ]] || die "the profile does not state ${pair%%=*}"
done
# flag_lines <prefix of the reference policy>: NAME=value for every profile flag that differs from it.
flag_lines() {
    local ref_on=${1}FLAGS_ON ref_off=${1}FLAGS_OFF ref_values=${1}FLAG_VALUES name pair
    for name in $PROFILE_POLICY_FLAGS_ON; do [[ " ${!ref_on-} " == *" $name "* ]] || echo "$name=true"; done
    for name in $PROFILE_POLICY_FLAGS_OFF; do [[ " ${!ref_off-} " == *" $name "* ]] || echo "$name=false"; done
    for pair in $PROFILE_POLICY_FLAG_VALUES; do [[ " ${!ref_values-} " == *" $pair "* ]] || echo "$pair"; done
}
CHANGED_NOW=$(flag_lines BEFORE_ | sed 's/=.*//' | tr '\n' ' ')
DROPIN_LINES=$(flag_lines RELEASE_POLICY_)
[[ -n ${CHANGED_NOW// /} || -n $PROFILE_CHANGES ]] || die "the profile changes nothing compared with the policy in force"
log "profile $PROFILE_NAME ($PROFILE_TITLE): flags changing now: ${CHANGED_NOW:-none}; added settings: ${PROFILE_CHANGES:-none}"

# The running release, exactly as identify_live proves it, except that the operator's added settings
# (PROFILE_CHANGES) may already be pending for the next start.
ENV_ALLOW_CHANGES=$PROFILE_CHANGES
identify_live "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
OLD_PID=$LIVE_PID
OLD_CEILING_HASH=$(ceiling_hash "$OLD_PID")
verify_volume_encryption required
db_check
# The next start under the profile: its policy, and no difference beyond the profile's own names.
policy_load PROFILE_POLICY_
ENV_ALLOW_CHANGES="$CHANGED_NOW $PROFILE_CHANGES"
log "the drop-in will set: $(tr '\n' ' ' <<<"$DROPIN_LINES")"
policy_load BEFORE_
if [[ $MODE == check ]]; then
    log "the next-start environment is checked against the profile after the drop-in is written (apply)"
    DONE=1
    echo "READY_TO_RECONFIGURE $PROFILE_NAME"
    exit 0
fi

# ================================================================ backups (no production change)
PHASE=backup
ROLLBACK_DIR=$ROLLBACK_PARENT/profile-$PROFILE_NAME-$TS
install -d -m 700 -- "$ROLLBACK_DIR"
if [[ -e $DROPIN_DIR/$PROFILE_DROPIN_NAME ]]; then
    [[ -f $DROPIN_DIR/$PROFILE_DROPIN_NAME && ! -L $DROPIN_DIR/$PROFILE_DROPIN_NAME ]] || die "$PROFILE_DROPIN_NAME is not a regular file"
    cp -p -- "$DROPIN_DIR/$PROFILE_DROPIN_NAME" "$ROLLBACK_DIR/dropin.before"
fi
install -m 600 -- "$PROFILE_FILE" "$ROLLBACK_DIR/profile.env"
dropin_snapshot >"$ROLLBACK_DIR/dropins.before"
{ echo "profile=$PROFILE_NAME"; echo "release=$RELEASE_COMMIT"; echo "old_pid=$OLD_PID"; echo "started=$TS"; } >"$ROLLBACK_DIR/state.txt"

# ================================================================ drop-in (first production change)
PHASE=dropin
if [[ -n $DROPIN_LINES ]]; then
    DROPIN_TMP=$DROPIN_DIR/.kalillac-profile-$$.tmp
    {
        echo "# Kalillac configuration profile $PROFILE_NAME for $RELEASE_COMMIT (deploy/release/reconfigure.sh, $TS)."
        echo "# Written and restored by the release tooling only; edits are refused by the next check."
        echo "[Service]"
        sed 's/^/Environment=/' <<<"$DROPIN_LINES"
    } >"$DROPIN_TMP"
    chmod 644 -- "$DROPIN_TMP"
    mv -T -- "$DROPIN_TMP" "$DROPIN_DIR/$PROFILE_DROPIN_NAME"
    DROPIN_TMP=""
else
    rm -f -- "$DROPIN_DIR/$PROFILE_DROPIN_NAME"
fi
systemctl daemon-reload
verify_effective_unit "$NEW_RELEASE"
[[ "$(effective_pointer)" != "$DROPIN_DIR/$PROFILE_DROPIN_NAME" ]] || die "the profile drop-in became the release pointer"
policy_load PROFILE_POLICY_
env_check "$OLD_PID" "" "$ROLLBACK_DIR/env.approved"
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
log "next-start configuration verified against profile $PROFILE_NAME"

# ================================================================ restart
PHASE=restarted
RESTARTED=1
log "Restarting $SERVICE under profile $PROFILE_NAME"
systemctl restart "$SERVICE"
wait_healthy "$NEW_CWD" new "$OLD_PID" || die "the service did not become healthy under the profile"
NEW_PID=$HEALTHY_PID
ENV_ALLOW_CHANGES=""
env_check "$NEW_PID" "$ROLLBACK_DIR/env.approved"

# ================================================================ verification
verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"
verify_flags "$NEW_PID"
verify_ceilings "$NEW_PID"
[[ "$(ceiling_hash "$NEW_PID")" == "$OLD_CEILING_HASH" ]] || die "provider ceiling settings changed across the restart"
verify_inactive_routes
verify_public
db_check
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the service did not stay healthy under the profile"

# ================================================================ record the profile as active (last)
install -d -m 700 -- "$ROLLBACK_PARENT/profile"
install -m 600 -- "$ROLLBACK_DIR/profile.env" "$ROLLBACK_PARENT/profile/.active.tmp"
mv -T -- "$ROLLBACK_PARENT/profile/.active.tmp" "$ROLLBACK_PARENT/profile/active.env"
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state.txt"
log "verified: pid $NEW_PID runs $RELEASE_COMMIT under profile $PROFILE_NAME; flags:"
flag_report "$NEW_PID"
PHASE=verified
DONE=1
echo "Previous configuration: $ROLLBACK_DIR (reapply the previous profile with this script to return to it)"
echo "KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE"
