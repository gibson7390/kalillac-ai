#!/usr/bin/env bash
# Kalillac AI: the RESTORE HANDOFF. A restored commercial database that restorecheck.py QUALIFIED goes back into
# service fenced, and is exposed only once the service is shown to run on it safely. It completes the restore
# procedure of README.md ("Qualifying a restored database") with the existing parts only: lib.sh's runtime
# credential rotation and verification, tools/v1_security_transition.py rebind, tools/billing_reconcile_all.py and
# the service verification activate.sh and window.sh use.
#
# Usage (as root, interactively inside tmux or screen, on the recovery host, with the restored database as this
# deployment's DB_NAME, the release staged and its pointer the effective one, and the service stopped):
#   bash restore-handoff.sh <point> <reconciliation.json> <operator signers> <live|test> 2>&1 \
#       | tee "handoff-$(date -u +%Y%m%dT%H%M%SZ).log"
# (<point>: the recovery point's 32 hex id; <reconciliation.json>: the recovery operator's signed reconciliation
# evidence for this point and database, its signature beside it as <reconciliation.json>.sig; <operator signers>:
# the allowed-signers file restorecheck.py verifies it with.)
#
# Recovery authority (restore_binding.py) is never a success line, a revision, a file's age or an exit code alone:
#   * the qualification is restorecheck.py run HERE, live and read-only, with this point, this evidence, DB_NAME,
#     DB_REVISION and POST_MIGRATION_LOGIN_ROLES as the fenced roles; every check line, the exact outcome line
#     and the restore target's identity (the cluster's system identifier and the database's oid) are judged;
#   * it is then bound, in QUALIFICATION (root 600, $ROLLBACK_PARENT/restore-qualification-$DB_NAME), to the point,
#     the target identity, DB_NAME, DB_REVISION, DEPLOYMENT_ID and RELEASE_COMMIT. A rerun of a halted handoff
#     (whose earlier steps changed the restore, so it cannot qualify again) is accepted only for exactly that
#     binding; any other point, target, database, revision, deployment or release is refused;
#   * the actual restore fence is read live (restorecheck.py --fence) and must hold for that target before the
#     credential rotation (every POST_MIGRATION_LOGIN_ROLE, S and P NOLOGIN; no application session) and before
#     the rebind (S and P NOLOGIN; no application session), and the target identity is read again before startup;
#   * the reconciliation's per-account outcomes are judged, not its exit code: pending, escalated or unknown halts.
#
#   0. preflight (read-only): root and tools; the database is at DB_REVISION; the effective unit runs this release;
#      the service and every unit that loads a runtime credential are stopped; runtime_credentials_ok (typed systemd
#      evidence); the V1 transition inputs; the V1 latch active; the live qualification (or, on a rerun, exactly
#      the recorded binding); the edge traffic fence ready (or kept from a halted handoff).
#   1. traffic fence on: nothing public reaches the service until step 6.
#   2. runtime credential rotation, after the live restore fence holds: rotate_runtime_credentials (new
#      passwords; the server's verifier accepts each new one and refuses the previous one), then LOGIN for
#      exactly POST_MIGRATION_LOGIN_ROLES.
#   3. V1 authority rebinding, after the live V1 fence holds: rebind, dry run then --apply, in the service's
#      context with this deployment's own S and P credentials, each file read once by the tool; --expect-target
#      names the qualified target, so an administrative URL reaching another cluster or database is refused before
#      anything is recorded or changed; the tool verifies S's login through the application path and fences S and
#      P again if it fails. A rebind this deployment committed before a halt is fenced again
#      by the halt and redone by the next run, only with the same release, target and credential files (the
#      tool's own record). The latch must then read active, DEPLOYMENT_ID, RELEASE_COMMIT.
#   4. outstanding payments: billing_reconcile_all.py in the service's context, on the qualified target only
#      (--expect-target: the application's own connection must reach it): the dry run (accounts and categories,
#      recorded in the state), then --apply --expect-stripe-mode <mode>. Both examine EVERY account (bounded pages, no
#      limit) and say so (`enumeration: complete scanned=N total=N ... target=<identity>`); every listed account
#      reconciled or unchanged and both enumerations complete on this target (restore_binding.py reconciled), else
#      halted with the traffic fence on.
#   5. qualified startup: the service started on this release; healthy; runtime_credentials_consumed (typed
#      configuration, the process environment, actual authentication through the application's configuration,
#      the previous passwords refused); the effective unit, the running process, flags and process isolation;
#      the database revision; the latch bound to this deployment and release.
#   6. public exposure: the traffic fence lifted; the public checks. Prints KALILLAC_RESTORE_HANDOFF_COMPLETE.
#
# Any failure before step 6 halts fenced (RESTORE_HANDOFF_HALTED): the service stopped, POST_MIGRATION_LOGIN_ROLES
# NOLOGIN again with their sessions ended, S and P NOLOGIN without passwords if this deployment's rebind had
# committed (v1_security_transition.py refence; it refuses on any other latch, so restored verifiers are never
# erased), the traffic fence left on. Nothing is restored here and no backup is taken. Nothing printed holds a
# secret.
set -euo pipefail
umask 077
# shellcheck source=deploy/release/lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
RESTORE_POINT=${1:-}
RECONCILIATION=${2:-}
OPERATOR_SIGNERS=${3:-}
STRIPE_MODE=${4:-}
[[ $RESTORE_POINT =~ ^[0-9a-f]{32}$ && -n $RECONCILIATION && -n $OPERATOR_SIGNERS && ($STRIPE_MODE == live || $STRIPE_MODE == test) ]] \
    || die "usage: restore-handoff.sh <point> <reconciliation.json> <operator signers> <live|test>"
load_all_conf
banner restore-handoff

readonly E2_TOOL=tools/v1_security_transition.py
readonly RECONCILE_TOOL=tools/billing_reconcile_all.py
QUALIFICATION=""
IDENTITY=""
REBIND_APPLIED=0
declare -a fenced=()
TS=$(date -u +%Y%m%dT%H%M%SZ)
PHASE=preflight
DONE=0
TRAFFIC_FENCED=0
UNFENCED=0
E2_UNIT=""
SVC_USER=""
declare -a SERVICE_CONTEXT=()

# ---------------------------------------------------------------- the V1 latch and its tool, as reconfigure.sh runs them
# (identical copies of reconfigure.sh's helpers; tests/test_window_scripts.py keeps them identical)
# v1_latch: "<state> <deployment id or -> <release sha or ->", read as the database OS user.
v1_latch() {
    local out
    out=$(psql_ro "SELECT state || ' ' || coalesce(deployment_id::text, '-') || ' ' || coalesce(release_sha::text, '-')
                   FROM kalillac.account_security_activation WHERE singleton_id = 1") || return 1
    [[ $out =~ ^(prepared|active)\ [A-Za-z0-9._-]{1,64}\ ([0-9a-f]{40}|-)$ ]] || return 1
    printf '%s' "$out"
}

# The service's own execution context (user, group, environment files, credentials), for programs that must
# act exactly as the application does: the E2 transition logs in as S through the application path.
service_context() {
    local line group path flag
    SVC_USER=$(systemctl show -p User --value "$SERVICE") || return 1
    group=$(systemctl show -p Group --value "$SERVICE") || return 1
    [[ $SVC_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $SVC_USER != root ]] || { log "$SERVICE has no unprivileged User="; return 1; }
    SERVICE_CONTEXT=(-p User="$SVC_USER")
    [[ -z $group ]] || SERVICE_CONTEXT+=(-p Group="$group")
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        [[ $line =~ ^(/[^[:space:]]+)\ \(ignore_errors=(yes|no)\)$ ]] || { log "unreadable EnvironmentFiles entry of $SERVICE"; return 1; }
        path=${BASH_REMATCH[1]}; flag=""; [[ ${BASH_REMATCH[2]} == yes ]] && flag=-
        SERVICE_CONTEXT+=(-p EnvironmentFile="$flag$path")
    done < <(systemctl show -p EnvironmentFiles --value "$SERVICE")
    # The effective LoadCredential= entries as typed D-Bus properties (never parsed from systemctl's text output).
    local loaded
    loaded=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/credential_probe.py" load-credentials "${SERVICE%.service}.service" 2>&1) \
        || { log "$(tail -n 1 <<<"$loaded")"; return 1; }
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        [[ $line =~ ^[A-Za-z0-9_.-]+:/[^[:space:]]+$ ]] || { log "unreadable LoadCredential entry of $SERVICE"; return 1; }
        SERVICE_CONTEXT+=(-p LoadCredential="$line")
    done <<<"$loaded"
}

# e2 <step> <arguments...>: the E2 tool in a transient unit with the service's context plus the operator's
# transition settings (V1_TRANSITION_ENV_FILE), from this release. Its unit is recorded first, so an
# interrupted run can be stopped and settled before the latch is read.
e2() {
    local step=$1; shift
    E2_UNIT=kalillac-v1-transition-$RELEASE_SHORT-$TS-$step.service
    [[ -z ${ROLLBACK_DIR:-} ]] || echo "$E2_UNIT" >>"$ROLLBACK_DIR/e2-units"
    systemd-run --quiet --wait --pipe --collect --unit="$E2_UNIT" "${SERVICE_CONTEXT[@]}" \
        -p EnvironmentFile="$V1_TRANSITION_ENV_FILE" -p WorkingDirectory="$NEW_CWD" \
        -p TimeoutStopSec=60s -p KillMode=control-group \
        -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONNOUSERSITE=1 \
        "$VENV_PYTHON" -B "$E2_TOOL" "$@" </dev/null
}
# e2_settle: the last E2 unit has ended (stopped if it still runs): only then is its outcome read.
e2_settle() {
    local tries state
    [[ -n $E2_UNIT ]] || return 0
    for ((tries = 0; tries < 30; tries++)); do
        state=$(systemctl show -p ActiveState --value "$E2_UNIT" 2>/dev/null) || state=inactive
        [[ $state == inactive || $state == failed || -z $state ]] && return 0
        ((tries == 0)) && { log "E2: $E2_UNIT is '$state': stopping it"; systemctl stop "$E2_UNIT" || true; }
        sleep 2
    done
    log "E2: $E2_UNIT is still '$state'"
    return 1
}
# The operator's transition settings: a root-owned 600 file naming exactly the three operator files.
e2_inputs_ok() {
    [[ -n $V1_TRANSITION_ENV_FILE && -n $DEPLOYMENT_ID ]] \
        || die "production.env: V1_TRANSITION_ENV_FILE and DEPLOYMENT_ID are required for the V1 transition"
    [[ -f $V1_TRANSITION_ENV_FILE && ! -L $V1_TRANSITION_ENV_FILE && "$(stat -c '%U %a' -- "$V1_TRANSITION_ENV_FILE")" == "root 600" ]] \
        || die "V1_TRANSITION_ENV_FILE must be a regular root-owned file with mode 600"
    local names
    names=$(sed -nE 's/^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=.*/\1/p' -- "$V1_TRANSITION_ENV_FILE" | sort | tr '\n' ' ')
    [[ $names == "KALILLAC_V1_OPERATOR_CREDENTIALS_FILE KALILLAC_V1_OPERATOR_RECORD_FILE KALILLAC_V1_TRANSITION_ADMIN_URL_FILE " ]] \
        || die "V1_TRANSITION_ENV_FILE must set exactly KALILLAC_V1_TRANSITION_ADMIN_URL_FILE, KALILLAC_V1_OPERATOR_CREDENTIALS_FILE and KALILLAC_V1_OPERATOR_RECORD_FILE"
}

# reconcile <step> <arguments...>: billing_reconcile_all.py in a transient unit with the service's context (its
# database login and its Stripe configuration), from this release.
reconcile() {
    local step=$1; shift
    local unit=kalillac-restore-reconcile-$RELEASE_SHORT-$TS-$step.service
    [[ -z ${ROLLBACK_DIR:-} ]] || echo "$unit" >>"$ROLLBACK_DIR/reconcile-units"
    systemd-run --quiet --wait --pipe --collect --unit="$unit" "${SERVICE_CONTEXT[@]}" -p WorkingDirectory="$NEW_CWD" \
        -p TimeoutStopSec=60s -p KillMode=control-group -p RuntimeMaxSec=1800 \
        -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONNOUSERSITE=1 \
        "$VENV_PYTHON" -B "$RECONCILE_TOOL" "$@" </dev/null
}

# restore_binding <command> <arguments...>: the recovery-authority judge (read-only).
restore_binding() { "$SYSTEM_PYTHON" -I -B "$KD_DIR/restore_binding.py" "$@"; }
# restorecheck <arguments...>: restorecheck.py, live and read-only, as the database OS user's peer.
restorecheck() {
    "$SYSTEM_PYTHON" -I -B "$KD_DIR/restorecheck.py" --db-os-user "$DB_OS_USER" --database "$DB_NAME" \
        --revision "$DB_REVISION" "$@"
}
# restore_identity: "<cluster system identifier>:<database oid>", as restorecheck.py's target_identity reads it.
restore_identity() {
    psql_ro "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text
             FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()"
}
# The binding a qualification holds: everything a rerun must match exactly.
qualification_binding() {
    printf 'point=%s identity=%s database=%s revision=%s deployment=%s release=%s' \
        "$RESTORE_POINT" "$1" "$DB_NAME" "$DB_REVISION" "$DEPLOYMENT_ID" "$RELEASE_COMMIT"
}
# restore_fence_holds <step> [role...]: the live restore fence of the qualified target, judged whole.
restore_fence_holds() {
    local step=$1; shift
    local out=$ROLLBACK_DIR/state/fence-$step.txt role
    local -a fenced=()
    for role in "$@"; do fenced+=(--fenced-role "$role"); done
    restorecheck --fence "${fenced[@]}" >"$out" || { log "the restore fence does not hold before $step (see $out)"; return 1; }
    restore_binding fence "$out" --database "$DB_NAME" --revision "$DB_REVISION" --identity "$IDENTITY" >>"$out" \
        || { log "the restore fence before $step is not this qualified target's: $(tail -n 1 "$out")"; return 1; }
}

halt_fenced() {   # every failure before the exposure: fenced, nothing served, nothing new able to log in
    set +e
    systemctl stop "$SERVICE" >/dev/null 2>&1
    e2_settle >/dev/null 2>&1
    if ((REBIND_APPLIED)) || [[ $(v1_latch 2>/dev/null) == "active $DEPLOYMENT_ID "* ]]; then
        # A rebind of this deployment committed (in this run or an earlier one): S and P NOLOGIN without passwords
        # (the tool itself refuses any other latch, so restored verifiers are never erased). The next run redoes
        # it with the same release, target and credential files.
        [[ -z $IDENTITY ]] || e2 refence refence --expect-target "$IDENTITY" --apply >/dev/null 2>&1
        e2_settle >/dev/null 2>&1
    fi
    if ((UNFENCED)); then
        psql_admin "$(for r in $POST_MIGRATION_LOGIN_ROLES; do printf 'ALTER ROLE %s NOLOGIN; ' "$r"; done)" >/dev/null 2>&1
        psql_admin "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity
                    WHERE usename = ANY ($(sql_names $POST_MIGRATION_LOGIN_ROLES))" >/dev/null 2>&1
    fi
    ((TRAFFIC_FENCED)) || traffic_fence_on >/dev/null 2>&1
}
on_exit() {
    local status=$1
    trap - EXIT
    if ((DONE)); then exit 0; fi
    echo
    echo "RESTORE_HANDOFF_HALTED in phase $PHASE${FAILED_LINE:+ (line $FAILED_LINE)}"
    if [[ $PHASE != preflight ]]; then
        trap '' INT TERM HUP          # the halt itself always completes
        halt_fenced
        echo "  The service is stopped, [$POST_MIGRATION_LOGIN_ROLES] are NOLOGIN again and the edge traffic fence is on."
        echo "  Run this handoff again once the cause is fixed: a committed rebind is resumed, nothing else is repeated twice."
        [[ -z ${ROLLBACK_DIR:-} ]] || echo "  State: $ROLLBACK_DIR"
    fi
    exit $((status == 0 ? 1 : status))
}
FAILED_LINE=""
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ 0. preflight (read-only)
log "Preflight"
require_root_and_tools
for tool in psql systemd-run; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done
[[ $DB_CHECK == psql-peer ]] || die "the restore handoff needs DB_CHECK=psql-peer"
[[ -n $POST_MIGRATION_LOGIN_ROLES && -n $RUNTIME_CREDENTIALS && -n $DEPLOYMENT_ID ]] \
    || die "production.env: POST_MIGRATION_LOGIN_ROLES, RUNTIME_CREDENTIALS and DEPLOYMENT_ID are required"
expect_file "$RECONCILIATION"
expect_file "$OPERATOR_SIGNERS"
[[ $(db_revision) == "$DB_REVISION" ]] || die "the database is not at $DB_REVISION"
verify_effective_unit "$NEW_RELEASE"
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
[[ $(active_state) != active ]] || die "$SERVICE is running: the handoff starts it only after the recovery"
runtime_credential_loaders_stopped || die "a unit that loads a runtime credential runs: it would keep a previous password"
runtime_credentials_ok
e2_inputs_ok
service_context || die "the service's execution context could not be read"
latch=$(v1_latch) || die "the V1 latch cannot be read"
[[ $latch == active\ * ]] || die "the V1 latch is not active ($latch): a restored activated database is needed"
if traffic_fence_holds && [[ -n $EDGE_USER ]]; then
    TRAFFIC_FENCED=1
    log "the traffic fence of an earlier, halted handoff is in place: kept"
else
    traffic_fence_ready
fi
acquire_deploy_lock
# The recovery authority: a live qualification of exactly this point, evidence and target, or, on a rerun of a
# halted handoff, exactly the binding it recorded.
QUALIFICATION=$ROLLBACK_PARENT/restore-qualification-$DB_NAME
QUALIFIED_NOW=""
if [[ -e $QUALIFICATION || -L $QUALIFICATION ]]; then
    [[ -f $QUALIFICATION && ! -L $QUALIFICATION && "$(stat -c '%U %a' -- "$QUALIFICATION")" == "root 600" ]] \
        || die "$QUALIFICATION must be a regular root-owned file with mode 600"
    recorded=$(sed -n 's/^binding=//p' -- "$QUALIFICATION")
    [[ $recorded =~ \ identity=([0-9]{1,20}:[0-9]{1,10})\  ]] || die "$QUALIFICATION holds no qualified binding"
    IDENTITY=${BASH_REMATCH[1]}
    [[ $recorded == "$(qualification_binding "$IDENTITY")" ]] \
        || die "$QUALIFICATION binds another point, database, revision, deployment or release: this run is not its continuation"
    log "a halted handoff's qualification is continued: $recorded"
else
    for role in $POST_MIGRATION_LOGIN_ROLES; do fenced+=(--fenced-role "$role"); done
    QUALIFIED_NOW=$(restorecheck "${fenced[@]}" \
                    --point "$RESTORE_POINT" --reconciliation "$RECONCILIATION" --operator-signers "$OPERATOR_SIGNERS" 2>&1) \
        || die "restorecheck.py does not qualify this restore: $(tail -n 1 <<<"$QUALIFIED_NOW")"
    judged=$(restore_binding qualified /dev/stdin --point "$RESTORE_POINT" --database "$DB_NAME" \
             --revision "$DB_REVISION" <<<"$QUALIFIED_NOW") || die "the qualification is not this restore's: $judged"
    [[ $judged =~ ^identity=([0-9]{1,20}:[0-9]{1,10})$ ]] || die "the qualification names no restore target"
    IDENTITY=${BASH_REMATCH[1]}
fi
log "Preflight passed: restored database at $DB_REVISION, release $RELEASE_SHORT, deployment $DEPLOYMENT_ID, latch [$latch]"

ROLLBACK_DIR=$ROLLBACK_PARENT/restore-handoff-$RELEASE_SHORT-$TS
install -d -m 700 "$ROLLBACK_PARENT" "$ROLLBACK_DIR" "$ROLLBACK_DIR/state"
printf '%s\n' "$POST_MIGRATION_LOGIN_ROLES" >"$ROLLBACK_DIR/state/fenced-roles"
if [[ -n $QUALIFIED_NOW ]]; then
    printf '%s\n' "$QUALIFIED_NOW" >"$ROLLBACK_DIR/state/restorecheck.txt"
    {
        echo "binding=$(qualification_binding "$IDENTITY")"
        echo "restorecheck_sha256=$(sha256 "$ROLLBACK_DIR/state/restorecheck.txt")"
        echo "reconciliation_sha256=$(sha256 "$RECONCILIATION")"
        echo "first_handoff=$ROLLBACK_DIR"
    } >"$QUALIFICATION.new"
    chmod 600 "$QUALIFICATION.new" && mv -f -- "$QUALIFICATION.new" "$QUALIFICATION"
fi
{
    echo "handoff=restore"
    echo "release_commit=$RELEASE_COMMIT"
    echo "db_revision=$DB_REVISION"
    echo "deployment=$DEPLOYMENT_ID"
    echo "latch_before=$latch"
    echo "qualification=$(sed -n 's/^binding=//p' -- "$QUALIFICATION")"
    echo "qualification_sha256=$(sha256 "$QUALIFICATION")"
} >"$ROLLBACK_DIR/state/state.txt"

# ================================================================ 1. traffic fence
PHASE=fenced
traffic_fence_on || die "the traffic fence could not be set"

# ================================================================ 2. runtime credential rotation
PHASE=credentials
restore_fence_holds rotation $POST_MIGRATION_LOGIN_ROLES || die "the restore fence does not hold: nothing was rotated"
rotate_runtime_credentials || die "runtime access could not be bound to this release and deployment"
ROTATED_AT=$(monotonic_us) && [[ $ROTATED_AT =~ ^[0-9]+$ ]] || die "could not read the monotonic clock after the rotation"
UNFENCED=1
unfence_only $POST_MIGRATION_LOGIN_ROLES || die "LOGIN could not be restored for [$POST_MIGRATION_LOGIN_ROLES]"
log "LOGIN restored for [$POST_MIGRATION_LOGIN_ROLES] with new passwords, behind the traffic fence"

# ================================================================ 3. V1 authority rebinding
PHASE=rebind
restore_fence_holds rebind || die "the V1 fence does not hold: nothing was rebound"
e2 rebind-dry rebind --release-sha "$RELEASE_COMMIT" --expect-target "$IDENTITY" || die "the rebind dry run did not pass"
REBIND_APPLIED=1
e2 rebind rebind --release-sha "$RELEASE_COMMIT" --expect-target "$IDENTITY" --apply \
    || die "the rebind did not apply and verify"
e2_settle || die "the rebind's unit did not end"
[[ $(v1_latch) == "active $DEPLOYMENT_ID $RELEASE_COMMIT" ]] || die "the V1 latch is not bound to $DEPLOYMENT_ID and $RELEASE_COMMIT"
echo "v1_rebound=$DEPLOYMENT_ID $RELEASE_COMMIT" >>"$ROLLBACK_DIR/state/state.txt"

# ================================================================ 4. outstanding payments
PHASE=reconciliation
reconcile list --include-active --expect-target "$IDENTITY" >"$ROLLBACK_DIR/state/reconcile-dry-run.txt" \
    || die "the outstanding obligations could not be listed (see $ROLLBACK_DIR/state/reconcile-dry-run.txt)"
log "outstanding: $(tail -n 1 "$ROLLBACK_DIR/state/reconcile-dry-run.txt")"
reconcile apply --apply --expect-stripe-mode "$STRIPE_MODE" --include-active --expect-target "$IDENTITY" \
    >"$ROLLBACK_DIR/state/reconcile-apply.txt" \
    || die "not every outstanding obligation was reconciled with Stripe (see $ROLLBACK_DIR/state/reconcile-apply.txt)"
judged=$(restore_binding reconciled "$ROLLBACK_DIR/state/reconcile-dry-run.txt" "$ROLLBACK_DIR/state/reconcile-apply.txt" \
         --identity "$IDENTITY") \
    || die "the outstanding obligations are not all reconciled: $judged"
log "reconciled: $(tail -n 1 "$ROLLBACK_DIR/state/reconcile-apply.txt") ($judged)"

# ================================================================ 5. qualified startup (still fenced)
PHASE=started
[[ $(restore_identity) == "$IDENTITY" ]] || die "the database is no longer the qualified restore target"
systemctl start "$SERVICE"
wait_healthy "$NEW_CWD" new "" || die "the service did not become healthy on the restored database"
NEW_PID=$HEALTHY_PID
runtime_credentials_consumed "$ROTATED_AT" "$NEW_PID" || die "$SERVICE does not run on the rotated runtime credentials"
verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
verify_flags "$NEW_PID"
verify_process_isolation "$NEW_PID" required
db_check
[[ $(v1_latch) == "active $DEPLOYMENT_ID $RELEASE_COMMIT" ]] || die "the V1 latch changed while the service started"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"

# ================================================================ 6. public exposure
PHASE=exposed
traffic_fence_off || die "the traffic fence could not be lifted"
verify_public
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the service did not stay healthy"
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state/state.txt"
DONE=1
echo "Restored:         $DB_NAME at $DB_REVISION, served by pid $NEW_PID ($RELEASE_SHORT, deployment $DEPLOYMENT_ID)"
echo "Runtime access:   [$POST_MIGRATION_LOGIN_ROLES] with new passwords; every restored and previous one refused"
echo "V1 authority:     rebound to $DEPLOYMENT_ID at $RELEASE_COMMIT; the restored S and P credentials refused"
echo "Payments:         $(tail -n 1 "$ROLLBACK_DIR/state/reconcile-apply.txt")"
echo "KALILLAC_RESTORE_HANDOFF_COMPLETE"
