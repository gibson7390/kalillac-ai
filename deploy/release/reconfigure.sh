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
# the model and interpreter settings outright). Further profile keys:
#   PROFILE_V1_LATCH      `active` exactly when the profile turns V1 account security on: the database's V1
#                         latch must then be active and bound to DEPLOYMENT_ID and this release; a latch still
#                         `prepared` is moved by the V1 operator transition (E2) inside this run, behind the
#                         traffic fence with the service and the writers stopped, and moved back on failure.
#   PROFILE_IMPORTS       the runtime modules the profile needs, imported as the service user in the release's
#                         own environment before anything changes (commercialcheck.py imports).
#   PROFILE_AI_BEHAVIOUR  `owner-supervised`, only in a profile that changes a protected AI-behaviour flag
#                         (the file assistant and its document-capability prompt, image input, reasoning
#                         modes) and nothing else, with the owner's approval file for this release and
#                         profile. Every other profile is refused if it would change one of those flags.
#
# Production changes, and nothing else:
#   * one drop-in owned by this tool, $DROPIN_DIR/zz-kalillac-profile.conf: Environment= lines for exactly
#     the flags whose value the profile sets differently from the release's own policy (never a secret);
#     a profile equal to the release policy removes it;
#   * the edge's traffic to the service fenced (traffic_fence_on) from before the restart until the restarted
#     process is verified, so no request reaches an unqualified process;
#   * with a V1 transition: the writer units and the service stopped (no application login connected), the
#     E2 transition applied, then the service and the writers started again;
#   * one restart of the service;
#   * $ROLLBACK_PARENT/profile/active.env, written last, so check.sh, stage.sh, activate.sh and window.sh
#     judge the running release by the profile.
#
# Failure handling by phase:
#   preflight/backup  -> nothing changed: RECONFIGURE_NOT_STARTED.
#   dropin            -> drop-in restored exactly and systemd reloaded; the process was never restarted.
#   stopped/latched/restarted -> the E2 transition settled and, if it committed, rolled back (a V1-off process
#                        refuses an active latch), the drop-in restored, the service started under the previous
#                        policy BEHIND the traffic fence and verified (release, flags, ceilings, health,
#                        process identity), the fence proven on the public path (traffic_fence_proven
#                        running); only then the fence lifted and the writers restarted:
#                        RECONFIGURE_ROLLED_BACK. An unproven fence is never lifted (also in phase dropin).
#   exposed           -> (a profile with billing on, once the edge may reach the verified process) payment
#                        obligations can exist: billing is NEVER turned off and reconciliation keeps running. The
#                        billing authority and the profile were recorded before the edge was opened; the service
#                        keeps running under the profile (started again if it stopped), the writers are started,
#                        and the run ends RECONFIGURE_HALTED_BILLING_LIVE for the operator. The emergency stop is
#                        the spending hold, not a rollback.
#   registering       -> (a profile that activates registration V2, below) before the activation is recorded:
#                        registration_activation.py undo puts the registration login back and removes its files,
#                        then the rollback above. Once it is recorded (the run directory's `committed`): THE
#                        ACTIVATION IS ONE-WAY; a process with registration V2 off refuses the activated database,
#                        so the previous profile stays retired. The edge is fenced or the service is stopped.
#                        The run ends RECONFIGURE_HALTED_REGISTRATION_ACTIVE, or
#                        RECONFIGURE_HALTED_REGISTRATION_UNCONTAINED if containment could not be verified.
# Registration V2 (owner decisions R1-R3, 2026-12-09; profiles C2R, C3R, F1R): turned on only from a profile with V1
# account security and account recovery in force (C2), never turned off again by a profile. When the database's
# registration activation is still `unactivated`, this run activates it: only with the owner's approval file
# ($ROLLBACK_PARENT/registration-activation.approved, root 600: `kalillac-registration-activation v1 <RELEASE_COMMIT>
# <DEPLOYMENT_ID> <recovery point>`), the named recovery point verified (decrypted, this cluster, database, release and
# revision, created within 24 hours) in the preflight and again behind the fence, and the service and writers stopped;
# registration_activation.py writes REGISTRATION_PROTECTED_DIR's four files, gives the registration login a new
# password (its LoadCredential file too) and records the activation as the schema owner. The restarted process must
# answer GET /api/account/registration-contract with email-first-v1 before the edge is opened.
# Otherwise RECONFIGURE_ROLLBACK_INCOMPLETE, with the service stopped or fenced from the edge. Names in
# PROFILE_CHANGES stay in the EnvironmentFile after a rollback (their features are off again); the operator
# removes them if wanted.
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
MODE=${1:-}
PROFILE_FILE=${2:-}
[[ ($MODE == check || $MODE == apply) && -n $PROFILE_FILE ]] || die "usage: reconfigure.sh check|apply <profile.env>"
load_all_conf
banner reconfigure

readonly PROFILE_DROPIN_NAME=zz-kalillac-profile.conf
# Protected AI behaviour: these flags change what the assistant says or can do (the file assistant swaps the
# system prompt's document-capability context). They are never part of a commercial activation.
readonly PROTECTED_AI_FLAGS="KALILLAC_FILES_ENABLED KALILLAC_FILES_IMAGES_ENABLED KALILLAC_REASONING_MODES_ENABLED"
readonly V1_FLAG=KALILLAC_V1_ACCOUNT_SECURITY_ENABLED
readonly E2_TOOL=tools/v1_security_transition.py
TS=$(date -u +%Y%m%dT%H%M%SZ)
PHASE=preflight
DONE=0
FAILED_LINE=""
OLD_PID=""
RESTARTED=0
TRANSITION=0
readonly REG_FLAG=KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED
REG_ACTIVATION=0      # this run records the registration activation
REG_STOPPED=0         # the service and writers were stopped for it (no V1 transition in the same run)
REG_COMMITTED=0       # the activation is recorded: one-way
REG_RUN_DIR=""
REG_POINT=""
SVC_GROUP=""
E2_UNIT=""
STOPPED_WRITERS=""
SVC_USER=""
declare -a SERVICE_CONTEXT=()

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

# ---------------------------------------------------------------- the V1 latch and its transition (E2)
# v1_latch: "<state> <deployment id or -> <release sha or ->", read as the database OS user.
v1_latch() {
    local out
    out=$(psql_ro "SELECT state || ' ' || coalesce(deployment_id::text, '-') || ' ' || coalesce(release_sha::text, '-')
                   FROM kalillac.account_security_activation WHERE singleton_id = 1") || return 1
    [[ $out =~ ^(prepared|active)\ [A-Za-z0-9._-]{1,64}\ ([0-9a-f]{40}|-)$ ]] || return 1
    printf '%s' "$out"
}
latch_is_bound() { [[ "$(v1_latch)" == "active $DEPLOYMENT_ID $RELEASE_COMMIT" ]]; }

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

# ---------------------------------------------------------------- the production commercial preflight
cc() {   # cc <as user> <mode> <arguments...>: commercialcheck.py, its text on stdin (no file access needed)
    local user=$1 out; shift
    out=$(runuser -u "$user" -- "$SYSTEM_PYTHON" -I -B - "$@" <"$KD_DIR/commercialcheck.py" 2>&1) || { log "$(tail -n 1 <<<"$out")"; return 1; }
    log "$(tail -n 1 <<<"$out")"
    [[ $(tail -n 1 <<<"$out") == COMMERCIAL_CHECK_OK* ]]
}
# The commercial catalog, read through the migration login (as the migration program would reach it), and
# its database compared with the one the database OS user reads: the check is of the production database.
cc_catalog() {
    local out line want
    out=$(systemd-run --quiet --wait --pipe --collect -p User="$MIGRATION_OS_USER" -p EnvironmentFile="$MIGRATION_ENV_FILE" \
        -p WorkingDirectory="$NEW_CWD" -E PYTHONDONTWRITEBYTECODE=1 -E PYTHONNOUSERSITE=1 \
        "$SYSTEM_PYTHON" -I -B - catalog "$VENV_PYTHON" "$NEW_CWD" <"$KD_DIR/commercialcheck.py" 2>&1) \
        || { log "$(tail -n 1 <<<"$out")"; return 1; }
    line=$(tail -n 1 <<<"$out"); log "$line"
    want="identity=$(identity_field "$DB_IDENTITY" 2):$(identity_field "$DB_IDENTITY" 1):$(identity_field "$DB_IDENTITY" 4):"
    [[ $line == COMMERCIAL_CHECK_OK\ catalog\ "$want"* ]] || { log "the commercial catalog was read from another database"; return 1; }
    [[ $line == *" session_user=$MIGRATION_DB_ROLE effective_role=$MIGRATION_OWNER_ROLE" ]] \
        || { log "the commercial catalog was not read as $MIGRATION_DB_ROLE acting as $MIGRATION_OWNER_ROLE"; return 1; }
}

# ---------------------------------------------------------------- writers (V1 transition only)
stop_writers() {
    local unit
    : >"$ROLLBACK_DIR/writers.active"
    for unit in $WRITER_UNITS; do
        systemctl is-active --quiet "$unit" && echo "$unit" >>"$ROLLBACK_DIR/writers.active"
    done
    STOPPED_WRITERS=$(tr '\n' ' ' <"$ROLLBACK_DIR/writers.active")
    for unit in $WRITER_UNITS; do systemctl stop "$unit"; done
}
start_writers() {
    local unit ok=0
    for unit in $STOPPED_WRITERS; do
        systemctl start "$unit" && log "writer restarted: $unit" || { log "writer $unit did not start"; ok=1; }
    done
    return $ok
}

# The service (re)started behind the traffic fence and verified under the policy in force; the fence lifted
# only after. verify_started <reference pid> <new|same>
verify_started() {
    wait_healthy "$NEW_CWD" "$2" "$1" || return 1
    local pid=$HEALTHY_PID
    (verify_effective_unit "$NEW_RELEASE") && (verify_running "$pid" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB") \
        && (verify_flags "$pid") && (verify_ceilings "$pid") && [[ "$(ceiling_hash "$pid")" == "$OLD_CEILING_HASH" ]] \
        && (verify_process_isolation "$pid" required) && { STARTED_PID=$pid; return 0; }
    return 1
}

# The billing authority: once billing has been exposed, it stays the payment authority. Appended (one line per
# exposure), root-only, synced, before the edge reaches the process; a profile that turns billing off is refused
# while it exists (account closure and checkout reconciliation need the billing adapter).
BILLING_AUTHORITY=$ROLLBACK_PARENT/profile/billing-authority
record_billing_authority() {
    local tmp=$ROLLBACK_PARENT/profile/.billing-authority.tmp
    install -d -m 700 -- "$ROLLBACK_PARENT/profile" || return 1
    rm -f -- "$tmp"
    { [[ ! -f $BILLING_AUTHORITY ]] || cat -- "$BILLING_AUTHORITY"
      printf 'kalillac-billing-authority v1 release=%s deployment=%s profile=%s since=%s\n' \
          "$RELEASE_COMMIT" "$DEPLOYMENT_ID" "$PROFILE_NAME" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"; } >"$tmp" || return 1
    chmod 600 -- "$tmp" && sync -- "$tmp" && mv -T -- "$tmp" "$BILLING_AUTHORITY" && sync -- "$ROLLBACK_PARENT/profile"
}
# Account recovery before payments (B5). The readiness: the reset route verified through the running process under a
# recovery profile of this release and deployment (one line, root-only, rewritten by each verified recovery profile).
readonly RECOVERY_FLAG=KALILLAC_ACCOUNT_RECOVERY_ENABLED
RECOVERY_READINESS=$ROLLBACK_PARENT/profile/recovery-readiness
RECOVERY_STAGING=$ROLLBACK_PARENT/recovery-staging.approved
# verify_recovery_route <pid>: the reset route is mounted with its prerequisites (the router mounts only with a valid
# recovery configuration and email provider) and answers through process <pid> on the loopback. The probe carries the
# canonical Origin that process was configured with (its own KALILLAC_SITE_ORIGIN), exactly as the site's pages send
# it: the request-origin guard (kalillac_accounts/request_guard.py) answers 403 origin_rejected, before any route, to
# every other Origin and to none, so only such a request can reach the route. A malformed token is refused before any
# account is read, so nothing is sent and nothing is written. The guard is unchanged and proven to stand: the same
# request from a foreign Origin, and with no Origin, is still refused.
verify_recovery_route() {
    local origin out url=$LOCAL_BASE/api/account/recovery/confirm
    local -a probe=(curl -sS --max-time 10 -X POST -H 'Content-Type: application/json'
                    --data '{"token": "kalillac-readiness-probe", "password": "kalillac-readiness-probe"}' -w ' %{http_code}')
    origin=$(proc_env "$1" KALILLAC_SITE_ORIGIN) || return 1
    [[ $origin =~ ^https://[a-z0-9.-]+(:[0-9]{1,5})?$ ]] \
        || { log "recovery probe: process $1 has no exact https KALILLAC_SITE_ORIGIN"; return 1; }
    out=$("${probe[@]}" -H "Origin: $origin" "$url") || return 1
    [[ $out == '{"error":"invalid_or_expired_token"} 400' ]] \
        || { log "recovery probe: the canonical origin did not reach the reset route (${out:0:120})"; return 1; }
    out=$("${probe[@]}" -H 'Origin: https://kalillac-readiness-probe.invalid' "$url") || return 1
    [[ $out == '{"error":"origin_rejected"} 403' ]] \
        || { log "recovery probe: a foreign origin was not rejected (${out:0:120})"; return 1; }
    out=$("${probe[@]}" "$url") || return 1
    [[ $out == '{"error":"origin_rejected"} 403' ]] \
        || { log "recovery probe: a request without Origin was not rejected (${out:0:120})"; return 1; }
}
recovery_ready() {
    [[ -n $DEPLOYMENT_ID && -f $RECOVERY_READINESS && ! -L $RECOVERY_READINESS \
       && "$(stat -c '%U %a' -- "$RECOVERY_READINESS")" == "root 600" ]] || return 1
    [[ $(cat -- "$RECOVERY_READINESS") =~ ^kalillac-recovery-readiness\ v1\ release="$RELEASE_COMMIT"\ deployment="$DEPLOYMENT_ID"\ profile=[A-Za-z0-9_-]{1,32}\ verified=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]
}
record_recovery_readiness() {
    local tmp=$ROLLBACK_PARENT/profile/.recovery-readiness.tmp
    install -d -m 700 -- "$ROLLBACK_PARENT/profile" || return 1
    printf 'kalillac-recovery-readiness v1 release=%s deployment=%s profile=%s verified=%s\n' \
        "$RELEASE_COMMIT" "$DEPLOYMENT_ID" "$PROFILE_NAME" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$tmp" || return 1
    chmod 600 -- "$tmp" && sync -- "$tmp" && mv -T -- "$tmp" "$RECOVERY_READINESS" && sync -- "$ROLLBACK_PARENT/profile"
}
record_active_profile() {
    install -d -m 700 -- "$ROLLBACK_PARENT/profile" || return 1
    install -m 600 -- "$ROLLBACK_DIR/profile.env" "$ROLLBACK_PARENT/profile/.active.tmp" \
        && mv -T -- "$ROLLBACK_PARENT/profile/.active.tmp" "$ROLLBACK_PARENT/profile/active.env"
}

rollback_v1() {   # the latch back to `prepared` when this run moved it; ingress is closed by the caller
    local latch
    e2_settle || return 1
    latch=$(v1_latch) || { log "ROLLBACK: the V1 latch is unreadable"; return 1; }
    case $latch in
        prepared\ *) return 0 ;;
        "active $DEPLOYMENT_ID $RELEASE_COMMIT")
            log "ROLLBACK: the V1 latch is active for this run: running the E2 rollback"
            e2 rollback-dry rollback && e2 rollback rollback --apply || return 1
            e2_settle && [[ "$(v1_latch)" == prepared\ * ]] ;;
        *) log "ROLLBACK: the V1 latch is '$latch', not this run's"; return 1 ;;
    esac
}

on_exit() {
    local status=$1 pid containment
    trap '' INT TERM HUP
    trap - EXIT ERR
    ((status == 0 && DONE)) && return 0
    ((status == 0)) && status=1
    set +e
    log "FAILED in phase $PHASE (status $status${FAILED_LINE:+, line $FAILED_LINE})"
    [[ -n $REG_RUN_DIR && -e $REG_RUN_DIR/committed ]] && REG_COMMITTED=1
    # A reply lost after the UPDATE was sent: the database, not the run directory, says whether it was recorded
    # (anything but a readable `unactivated` counts as recorded: nothing is rolled back on a guess).
    if [[ -n $REG_RUN_DIR && -e $REG_RUN_DIR/committing ]] && ((REG_COMMITTED == 0)) \
        && [[ $(psql_ro "SELECT state FROM $DB_SCHEMA.account_registration_activation" 2>/dev/null) != unactivated ]]; then
        REG_COMMITTED=1
    fi
    if ((REG_COMMITTED)) && [[ $PHASE != exposed ]]; then
        if traffic_fence_holds || traffic_fence_on; then
            containment="edge fenced"
        elif systemctl stop "$SERVICE" && [[ $(systemctl show -p ActiveState --value "$SERVICE") == inactive ]]; then
            containment="service stopped after the edge fence failed"
        else
            echo "RECONFIGURE_HALTED_REGISTRATION_UNCONTAINED: MANUAL ACTION REQUIRED. Could not verify the edge fence or service stop. State: $ROLLBACK_DIR"
            exit "$status"
        fi
        echo "RECONFIGURE_HALTED_REGISTRATION_ACTIVE: MANUAL ACTION REQUIRED. The registration activation may be committed ($containment)."
        echo "  Preserve the profile drop-in and verify the database and running profile before recovery."
        echo "  Recovery point: ${REG_POINT:-<see the approval>}. State: $ROLLBACK_DIR"
        exit "$status"
    fi
    case $PHASE in
        preflight|backup)
            echo "RECONFIGURE_NOT_STARTED: nothing in production changed${OLD_PID:+ (pid $OLD_PID still running)}."
            ;;
        dropin)
            # The process was never stopped or restarted: the drop-in back, and the fence (if set) lifted.
            policy_load BEFORE_; ENV_EXPECT=""; ENV_ALLOW_CHANGES=""
            # A fence set in this phase is lifted only once proven on the public path; unproven, it stays.
            if restore_profile_dropin && (verify_effective_unit "$NEW_RELEASE") && [[ "$(main_pid)" == "$OLD_PID" ]] && health_ok \
                && (verify_flags "$OLD_PID") && (verify_ceilings "$OLD_PID") \
                && { ((TRAFFIC_FENCED == 0)) || { traffic_fence_proven running && traffic_fence_off; }; }; then
                echo "RECONFIGURE_ROLLED_BACK: the drop-in is restored; pid $OLD_PID was never restarted."
            else
                echo "RECONFIGURE_ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED (saved drop-in and state in $ROLLBACK_DIR)"
            fi
            ;;
        exposed)
            # Payment obligations can exist: never turn billing off, never stop reconciliation. The profile's
            # drop-in stays; the service keeps running under it (started again if it stopped); the writers run.
            systemctl is-active --quiet "$SERVICE" || systemctl start "$SERVICE" || log "the service could not be started"
            ((TRANSITION)) && { start_writers || log "WARNING: not every writer unit was restarted"; }
            echo "RECONFIGURE_HALTED_BILLING_LIVE: MANUAL ACTION REQUIRED. Billing stays ON under profile $PROFILE_NAME"
            echo "  (recorded in $BILLING_AUTHORITY before the edge was opened): payment obligations may exist, and"
            echo "  turning billing off would leave them unreconciled. Service: $(systemctl is-active "$SERVICE" 2>/dev/null);"
            echo "  edge: $(traffic_fence_holds && echo fenced || echo open). Fix the failure, then: bash reconfigure.sh check"
            echo "  $PROFILE_FILE. To stop spending, use the spending hold (docs/OWNER_DASHBOARD.md). State: $ROLLBACK_DIR"
            ;;
        *)
            policy_load BEFORE_; ENV_EXPECT=""; ENV_ALLOW_CHANGES=""
            local ok=1 unit
            traffic_fence_holds || traffic_fence_on || ok=0
            if ((TRANSITION || REG_STOPPED)); then
                # Ingress closed again before the latch moves back: a V1-off process refuses an active latch.
                systemctl stop "$SERVICE"
                for unit in $WRITER_UNITS; do systemctl stop "$unit"; done
                ((ok && TRANSITION)) && { rollback_v1 || ok=0; }
            fi
            # A registration activation that was not recorded: the previous login back, this run's files removed.
            if ((ok)) && [[ -n $REG_RUN_DIR ]]; then
                out=$(reg_tool undo 2>&1) && [[ $(tail -n 1 <<<"$out") == UNDONE ]] \
                    || { log "ROLLBACK: registration undo: $(tail -n 1 <<<"$out")"; ok=0; }
            fi
            ((ok)) && { restore_profile_dropin || ok=0; }
            if ((ok)) && { ((TRANSITION)) || ((REG_STOPPED)) || ((RESTARTED)); }; then
                pid=$(main_pid)
                if ((TRANSITION || REG_STOPPED)); then systemctl start "$SERVICE"; else systemctl restart "$SERVICE"; fi \
                    && verify_started "${pid:-0}" new || ok=0
            fi
            # The restored process is shown behind the fence on the public path (an edge 5xx, the reject rule's
            # counter rising, the service answering locally) before the fence is lifted. A failed proof keeps the
            # fence, starts no writer and runs no public check (RECONFIGURE_ROLLBACK_INCOMPLETE below).
            if ((ok)) && env_check "$(main_pid)" "$ROLLBACK_DIR/env.before" && traffic_fence_proven running; then
                traffic_fence_off || ok=0
            else
                ok=0
            fi
            if ((ok)); then
                ((TRANSITION || REG_STOPPED)) && { start_writers || log "WARNING: not every writer unit was restarted"; }
                verify_public || log "WARNING: the public check failed after the rollback"
                echo "RECONFIGURE_ROLLED_BACK: previous configuration restored and verified (pid $(main_pid))."
            else
                systemctl is-active --quiet "$SERVICE" && ! traffic_fence_holds && systemctl stop "$SERVICE"
                echo "RECONFIGURE_ROLLBACK_INCOMPLETE: MANUAL ACTION REQUIRED. The service is stopped or fenced from the edge;"
                echo "  the V1 latch reads '$(v1_latch || echo unreadable)'. Saved drop-in, units and state: $ROLLBACK_DIR"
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
command -v systemd-run >/dev/null || die "missing tool: systemd-run"
acquire_deploy_lock
read_profile "$PROFILE_FILE"
[[ $PROFILE_RELEASE == "$RELEASE_COMMIT" ]] || die "the profile is for $PROFILE_RELEASE, the release is $RELEASE_COMMIT"
policy_save BEFORE_
is_on()  { local ref=${1}FLAGS_ON; [[ " ${!ref-} " == *" $2 "* ]]; }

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

# Protected AI behaviour is never changed as a side effect of another activation.
AI_CHANGES=""
for name in $CHANGED_NOW; do [[ " $PROTECTED_AI_FLAGS " == *" $name "* ]] && AI_CHANGES+="$name "; done
if [[ -n $AI_CHANGES ]]; then
    [[ $PROFILE_AI_BEHAVIOUR == owner-supervised ]] \
        || die "the profile changes protected AI behaviour ($AI_CHANGES); that needs its own owner-supervised profile"
    [[ "$CHANGED_NOW" == "$AI_CHANGES" ]] || die "an AI-behaviour profile may change only $PROTECTED_AI_FLAGS"
    approval=$ROLLBACK_PARENT/ai-behaviour.approved
    [[ -f $approval && ! -L $approval && "$(stat -c '%U %a' -- "$approval")" == "root 600" \
        && "$(cat -- "$approval")" == "kalillac-ai-behaviour v1 $RELEASE_COMMIT $PROFILE_NAME" ]] \
        || die "$approval must hold the owner's approval: kalillac-ai-behaviour v1 $RELEASE_COMMIT $PROFILE_NAME"
    log "protected AI-behaviour change under the owner's supervision: $AI_CHANGES"
else
    [[ -z $PROFILE_AI_BEHAVIOUR ]] || die "PROFILE_AI_BEHAVIOUR is set but the profile changes no protected AI-behaviour flag"
fi
# Billing is never turned off again by a profile: with billing unconfigured, account closure would rest on the
# database guard alone, which sees only the linked subscription. The emergency stop is the spending hold.
if is_on BEFORE_ KALILLAC_BILLING_ENABLED && ! is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then
    die "the profile turns billing off; use the spending hold (docs/OWNER_DASHBOARD.md), not a profile"
fi
if [[ -e $BILLING_AUTHORITY ]] && ! is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then
    die "billing has been exposed ($BILLING_AUTHORITY): payment obligations may exist; a profile cannot turn it off"
fi
# Account recovery before payments: no customer pays before they can get back into their account. A profile with
# billing on keeps recovery on; billing is turned on only once recovery is in force (an earlier profile, C2), its
# route was verified for this release and deployment, and the owner attested the staging recovery exercise of this
# release (recovery_staging.py). The route is verified again through the running process here, and through the
# restarted one before the edge is opened. recovery_gate sets BILLING_TURNS_ON when this run turns billing on.
recovery_gate() {
    BILLING_TURNS_ON=0
    is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED || return 0
    is_on PROFILE_POLICY_ "$RECOVERY_FLAG" || die "a profile with billing on must keep account recovery on ($RECOVERY_FLAG)"
    is_on BEFORE_ KALILLAC_BILLING_ENABLED && return 0
    is_on BEFORE_ "$RECOVERY_FLAG" \
        || die "billing is turned on only after account recovery is in force and verified: apply profile C2 first"
    recovery_ready \
        || die "$RECOVERY_READINESS does not hold a verified recovery readiness for $RELEASE_COMMIT and ${DEPLOYMENT_ID:-<no deployment>}"
    [[ -f $RECOVERY_STAGING && ! -L $RECOVERY_STAGING && "$(stat -c '%U %a' -- "$RECOVERY_STAGING")" == "root 600" \
       && "$(cat -- "$RECOVERY_STAGING")" == "kalillac-recovery-staging v1 $RELEASE_COMMIT passed" ]] \
        || die "$RECOVERY_STAGING must hold the owner's attestation: kalillac-recovery-staging v1 $RELEASE_COMMIT passed"
    BILLING_TURNS_ON=1
}
recovery_gate

# Registration V2 (R-c). The activation is one-way: a profile never turns V2 off again.
REG_APPROVAL=$ROLLBACK_PARENT/registration-activation.approved
readonly REG_POINT_MAX_AGE_HOURS=24
registration_gate() {
    local state approval
    if is_on BEFORE_ "$REG_FLAG" && ! is_on PROFILE_POLICY_ "$REG_FLAG"; then
        die "the profile turns registration V2 off: its activation is one-way and a V2-off process refuses the activated database"
    fi
    is_on PROFILE_POLICY_ "$REG_FLAG" || return 0
    is_on PROFILE_POLICY_ "$V1_FLAG" || die "registration V2 needs V1 account security on"
    is_on PROFILE_POLICY_ "$RECOVERY_FLAG" || die "registration V2 needs account recovery on (C2: its email provider; owner decision R3)"
    [[ -n $DEPLOYMENT_ID ]] || die "production.env: DEPLOYMENT_ID is required for registration V2"
    [[ $REGISTRATION_PROTECTED_DIR =~ ^(/[A-Za-z0-9._-]+)+$ && $REGISTRATION_PROTECTED_DIR != */.* ]] \
        || die "production.env: REGISTRATION_PROTECTED_DIR (a canonical absolute path) is required for registration V2"
    state=$(psql_ro "SELECT state FROM $DB_SCHEMA.account_registration_activation") || die "the registration activation could not be read"
    case $state in
        active_zero_legacy)
            log "registration activation: active_zero_legacy (recorded earlier); this run does not activate" ;;
        unactivated)
            is_on BEFORE_ "$REG_FLAG" && die "registration V2 is on but the database's registration activation is unactivated"
            is_on BEFORE_ "$RECOVERY_FLAG" && recovery_ready \
                || die "registration is activated only after account recovery is in force and verified: apply profile C2 first (owner decision R3)"
            if is_on BEFORE_ KALILLAC_BILLING_ENABLED || is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then
                die "registration must be activated from C2 before billing: apply C2R in its own window (owner decision R3)"
            fi
            [[ -f $REG_APPROVAL && ! -L $REG_APPROVAL && "$(stat -c '%U %a' -- "$REG_APPROVAL")" == "root 600" ]] \
                || die "$REG_APPROVAL (root 600) must hold the owner's approval: kalillac-registration-activation v1 $RELEASE_COMMIT $DEPLOYMENT_ID <recovery point>"
            approval=$(cat -- "$REG_APPROVAL")
            [[ $approval =~ ^kalillac-registration-activation\ v1\ ([0-9a-f]{40})\ ([A-Za-z0-9._-]{1,64})\ ([0-9a-f]{32})$ \
               && ${BASH_REMATCH[1]} == "$RELEASE_COMMIT" && ${BASH_REMATCH[2]} == "$DEPLOYMENT_ID" ]] \
                || die "$REG_APPROVAL must hold exactly: kalillac-registration-activation v1 $RELEASE_COMMIT $DEPLOYMENT_ID <recovery point>"
            REG_POINT=${BASH_REMATCH[3]}
            REG_ACTIVATION=1
            log "registration activation: unactivated; the owner approved activating it in this run (recovery point $REG_POINT)" ;;
        *) die "the registration activation is '$state'" ;;
    esac
}
registration_gate
# The recovery point the owner's approval names: decrypted with the operator identity (contents_verified), taken from
# this cluster and database at this release and revision, created within REG_POINT_MAX_AGE_HOURS.
registration_point_ok() {
    local out
    DB_IDENTITY=${DB_IDENTITY:-$(db_identity)} || return 1
    dr_inspect_point "$REG_POINT" || return 1
    out=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/recoverycheck.py" --point "$REG_POINT" --source-sha "$RELEASE_COMMIT" \
          --revision "$DB_REVISION" --system-id "$(identity_field "$DB_IDENTITY" 0)" --database "$(identity_field "$DB_IDENTITY" 2)" \
          --not-before "$(date -u -d "-$REG_POINT_MAX_AGE_HOURS hours" +%Y-%m-%dT%H:%M:%SZ)" <<<"$INSPECT_OUT") \
        || { log "registration recovery point: $out"; return 1; }
    log "registration recovery point: $out"
}
registration_volume_ok() {
    local out
    out=$(/usr/bin/python3 -I -B "$KD_DIR/volumecheck.py" "$REGISTRATION_PROTECTED_DIR") \
        || die "REGISTRATION_PROTECTED_DIR is not on encrypted storage: $(head -n 1 <<<"$out")"
    log "registration protected directory: $(head -n 1 <<<"$out")"
}
# registration_activation.py <plan|apply|undo>, as root with the system interpreter; it reaches the database as the
# database OS user and reads the files back as the service user through the release's own loader.
reg_tool() {
    "$SYSTEM_PYTHON" -I -B "$KD_DIR/registration_activation.py" "$1" --deployment-id "$DEPLOYMENT_ID" \
        --release-sha "$RELEASE_COMMIT" --stopped-release "$RELEASE_COMMIT" --lease-id "$REG_LEASE" \
        --database "$DB_NAME" --schema "$DB_SCHEMA" --owner-role "${MIGRATION_OWNER_ROLE:-kalillac_owner}" \
        --app-role "$REG_APP_ROLE" --registration-role "$REG_ROLE" --db-os-user "$DB_OS_USER" \
        --db-host "$REG_DB_HOST" --db-port "$REG_DB_PORT" --service-user "$SVC_USER" --service-group "$SVC_GROUP" \
        --protected-dir "$REGISTRATION_PROTECTED_DIR" --login-credential "$REG_LOGIN_FILE" --run-dir "$REG_RUN_DIR" \
        --release-cwd "$NEW_CWD" --venv-python "$VENV_PYTHON" --expect-latch active
}
# GET /api/account/registration-contract through process <pid>'s listener: email-first-v1, echoing a fresh nonce.
verify_registration_contract() {
    local nonce out
    nonce=$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')
    out=$(curl -sS --max-time 10 -H "X-Kalillac-Registration-Nonce: $nonce" -w ' %{http_code}' \
          "$LOCAL_BASE/api/account/registration-contract") || return 1
    [[ $out == "{\"contract\":\"email-first-v1\",\"nonce\":\"$nonce\"} 200" ]] \
        || { log "registration contract: ${out:0:120}"; return 1; }
    log "registration contract: email-first-v1 (registration V2 started with the activated database)"
}

# Stripe's secrets reach the service only as systemd credentials. With billing on, the service loads
# stripe_secret_key and stripe_webhook_secret (LoadCredential=, kalillac_billing/config.py reads them from
# CREDENTIALS_DIRECTORY), each exactly once from a root-only, non-empty regular file, and no EnvironmentFile of the
# service names KALILLAC_STRIPE_SECRET_KEY or KALILLAC_STRIPE_WEBHOOK_SECRET (a development fallback only). Neither
# secret is read here: only the unit's typed entries, the files' type, size, owner and mode, and the settings' names.
# The same sources are then read typed (credential_probe.py stripe-unit: D-Bus properties, the effective
# configuration): exactly one LoadCredential= each, no LoadCredentialEncrypted=/SetCredential*/ImportCredential= for
# either name, and no fallback in Environment=, an EnvironmentFile= (any spelling) or PassEnvironment=. Both views
# must name the same files.
readonly STRIPE_CREDENTIALS="stripe_secret_key stripe_webhook_secret"
# Staging bills in Stripe TEST mode only, and only once Stripe itself identified the key as a test-mode key:
# stripe_probes.py's evidence (`test_mode_identified`, the key's fingerprint), run by the operator with the key file
# staging loads and written here, root-only. Production bills in live mode and has no such file.
STRIPE_CONFIRMATION=$ROLLBACK_PARENT/stripe-test-mode.json
stripe_expected_mode() {
    case $ENVIRONMENT_KIND in staging) echo test ;; production) echo live ;; *) echo "" ;; esac
}
stripe_credentials_ready() {
    local name entry path n problems=0 envfile found="" typed
    for name in $STRIPE_CREDENTIALS; do
        n=0; path=""
        for entry in "${SERVICE_CONTEXT[@]}"; do
            [[ $entry == "LoadCredential=$name:/"* ]] || continue
            n=$((n + 1)); path=${entry#"LoadCredential=$name:"}
        done
        if ((n != 1)); then
            log "Stripe credential $name: $SERVICE loads it $n times; exactly one LoadCredential=$name:<root-only file> is required"
            problems=1; continue
        fi
        if [[ ! -f $path || -L $path || ! -s $path ]]; then
            log "Stripe credential $name: $path is not a non-empty regular file"; problems=1; continue
        fi
        [[ "$(stat -c '%U %a' -- "$path")" =~ ^root\ [46]00$ ]] \
            || { log "Stripe credential $name: $path must be owned by root with mode 600 or 400"; problems=1; }
        found+="$name:$path"$'\n'
    done
    for entry in "${SERVICE_CONTEXT[@]}"; do
        [[ $entry == EnvironmentFile=* ]] || continue
        envfile=${entry#EnvironmentFile=}; envfile=${envfile#-}
        [[ -e $envfile ]] || continue
        if grep -qE '^[[:space:]]*(export[[:space:]]+)?KALILLAC_STRIPE_(SECRET_KEY|WEBHOOK_SECRET)[[:space:]]*=' -- "$envfile"; then
            log "Stripe secret setting in $envfile: Stripe's secrets are systemd credentials only"; problems=1
        fi
    done
    ((problems == 0)) || return 1
    if strict_environment; then
        typed=$(credential_probe stripe-unit "$SERVICE" 2>&1) \
            || { log "Stripe credentials (typed): ${typed##*$'\n'}"; return 1; }
        [[ $typed == "${found%$'\n'}" ]] \
            || { log "Stripe credentials: the typed effective configuration names other files than the unit's entries"; return 1; }
    fi
    if [[ $(stripe_expected_mode) == test ]]; then
        [[ -f $STRIPE_CONFIRMATION && ! -L $STRIPE_CONFIRMATION && "$(stat -c '%U %a' -- "$STRIPE_CONFIRMATION")" =~ ^root\ [46]00$ ]] \
            || { log "Stripe test mode: $STRIPE_CONFIRMATION (stripe_probes.py evidence, root 600) is required before staging billing"; return 1; }
    fi
    log "Stripe credentials: $STRIPE_CREDENTIALS loaded from root-only files (not read); typed, no competing source; none in the environment"
}

# The restarted process, before the edge reaches it: it runs on systemd's copies of exactly those files (no
# environment fallback, systemd's credential directory, KALILLAC_STRIPE_MODE and the key's mode as expected) and,
# on staging, Stripe identified that very key as a test-mode key. Values are compared, never printed.
stripe_process_ready() {
    local mode out confirm=()
    mode=$(stripe_expected_mode)
    if [[ -z $mode ]]; then log "Stripe process check: SKIPPED (environment $ENVIRONMENT_KIND)"; return 0; fi
    [[ $mode == test ]] && confirm=(--confirmation "$STRIPE_CONFIRMATION")
    out=$(credential_probe stripe-process "$SERVICE" "$1" --expect-mode "$mode" "${confirm[@]}" 2>&1) || true
    [[ $out == STRIPE_CREDENTIALS_CONSUMED* ]] || { log "Stripe process check: ${out##*$'\n'}"; return 1; }
    log "$out"
}

# Values a profile sets beyond the release's own policy (FLAG_VALUES the release does not pin; the dependent
# setting KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true, which the application's finance loader refuses unless the
# Financial Safeguards are on) live in the profile's drop-in only, so a rollback, which restores exactly the previous
# drop-in, takes them back together with the flags they depend on. An EnvironmentFile assignment of such a name would
# override the drop-in (systemd applies EnvironmentFile= after Environment=) and outlive the rollback: the previous
# policy could then not start (M1 finding D2). Both the profile's and the policy in force's values are checked.
profile_values_dropin_only() {
    local pair name entry envfile names="" problems=0
    for pair in $PROFILE_POLICY_FLAG_VALUES $FLAG_VALUES; do
        name=${pair%%=*}
        [[ " ${RELEASE_POLICY_FLAG_VALUES-} " == *" $name="* || " $names " == *" $name "* ]] || names+=" $name"
    done
    for name in $names; do
        for entry in "${SERVICE_CONTEXT[@]}"; do
            [[ $entry == EnvironmentFile=* ]] || continue
            envfile=${entry#EnvironmentFile=}; envfile=${envfile#-}
            [[ -e $envfile ]] || continue
            if grep -qE "^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*=" -- "$envfile"; then
                log "$name is set in $envfile: it is a value of the profile's drop-in only (restored with it on a rollback)"
                problems=1
            fi
        done
    done
    ((problems == 0))
}

# The Resend key (account recovery's email provider) is read by the application from its environment only
# (kalillac_accounts/email_provider.py), so it reaches the service through EnvironmentFile lines: each file that
# names it root-only, and never Environment= (`systemctl show` prints that to any local user) or PassEnvironment=
# (credential_probe.py env-secret, typed). The value is never read here or printed; envcheck.py's snapshot holds
# only sha256(NAME=VALUE).
resend_key_protected() {
    local out
    out=$(credential_probe env-secret "$SERVICE" KALILLAC_RESEND_API_KEY 2>&1) \
        || { log "Resend key: ${out##*$'\n'}"; return 1; }
    log "$out"
}

# The running release, exactly as identify_live proves it, except that the operator's added settings
# (PROFILE_CHANGES) may already be pending for the next start.
ENV_ALLOW_CHANGES=$PROFILE_CHANGES
identify_live "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
OLD_PID=$LIVE_PID
if ((BILLING_TURNS_ON)); then
    verify_recovery_route "$OLD_PID" || die "the running process does not serve the account recovery route: recovery is not ready"
    log "account recovery verified (readiness, staging attestation and the live route): billing may be turned on"
fi
OLD_CEILING_HASH=$(ceiling_hash "$OLD_PID")
verify_volume_encryption required "$OLD_PID"
verify_process_isolation "$OLD_PID" required
traffic_fence_ready
db_check
service_context || die "the service's execution context could not be read"
profile_values_dropin_only || die "a profile value is also set in an EnvironmentFile of $SERVICE (above): remove it there first"
if is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then
    stripe_credentials_ready || die "billing requires Stripe's secrets as systemd credentials of $SERVICE (above)"
fi
if is_on PROFILE_POLICY_ "$RECOVERY_FLAG" && strict_environment; then
    resend_key_protected || die "account recovery requires the Resend key in root-only EnvironmentFile lines of $SERVICE only (above)"
fi

# The V1 latch the profile needs, and whether this run moves it.
if is_on PROFILE_POLICY_ "$V1_FLAG"; then
    [[ -n $DEPLOYMENT_ID ]] || die "production.env: DEPLOYMENT_ID is required for a profile with V1 account security"
    DB_IDENTITY=$(db_identity) || die "the database identity could not be read"
    LATCH=$(v1_latch) || die "the V1 latch could not be read"
    case $LATCH in
        "active $DEPLOYMENT_ID $RELEASE_COMMIT") log "V1 latch: active, bound to $DEPLOYMENT_ID and this release" ;;
        prepared\ *)
            is_on BEFORE_ "$V1_FLAG" && die "V1 is on but the latch is prepared"
            TRANSITION=1
            e2_inputs_ok
            [[ $(e2 check check) == *'"state": "prepared"'* ]] || die "the E2 tool does not read the latch as prepared"
            log "V1 latch: prepared; this run applies the E2 transition with the service and writers stopped" ;;
        *) die "the V1 latch is '$LATCH': not prepared and not bound to $DEPLOYMENT_ID and this release" ;;
    esac
    # What application startup will require of the next process.
    ENV_EXPECT_NEXT="KALILLAC_RELEASE_SHA=$RELEASE_COMMIT KALILLAC_DEPLOYMENT_ID=$DEPLOYMENT_ID"
else
    [[ $(v1_latch || echo unreadable) == prepared\ * || $DB_CHECK == none ]] \
        || die "the V1 latch is not prepared: a process without V1 account security refuses it"
    ENV_EXPECT_NEXT=""
fi
# Registration V2: the service's own endpoint and roles, the four protected files and the URL the next start must name.
if is_on PROFILE_POLICY_ "$REG_FLAG"; then
    REG_APP_ROLE=$(proc_env "$OLD_PID" KALILLAC_DB_USER); REG_DB_HOST=$(proc_env "$OLD_PID" KALILLAC_DB_HOST)
    REG_DB_PORT=$(proc_env "$OLD_PID" KALILLAC_DB_PORT); REG_DB_PORT=${REG_DB_PORT:-5432}
    # The registration role is production.env's REGISTRATION_ROLE (empty: the release's default). The next start names
    # it explicitly (KALILLAC_MIGRATION_REGISTRATION_ROLE, one of C2R's PROFILE_CHANGES), so the bootstrap reads the
    # role this run gives the credential; a running process that already names one must name the same.
    REG_ROLE=${REGISTRATION_ROLE:-kalillac_registration}
    reg_running=$(proc_env "$OLD_PID" KALILLAC_MIGRATION_REGISTRATION_ROLE)
    [[ -z $reg_running || $reg_running == "$REG_ROLE" ]] \
        || die "registration V2: the running service's KALILLAC_MIGRATION_REGISTRATION_ROLE is not production.env's REGISTRATION_ROLE ($REG_ROLE)"
    reg_running=$(proc_env "$OLD_PID" KALILLAC_MIGRATION_OWNER_ROLE)
    [[ ${reg_running:-kalillac_owner} == "${MIGRATION_OWNER_ROLE:-kalillac_owner}" ]] \
        || die "registration V2: the running service's KALILLAC_MIGRATION_OWNER_ROLE is not production.env's MIGRATION_OWNER_ROLE"
    REG_ORIGIN=$(proc_env "$OLD_PID" KALILLAC_SITE_ORIGIN)
    # The receipt's evidence names the endpoint and database the release connects to (registration_startup checks
    # them against its ordinary URL): the component settings, never a KALILLAC_DATABASE_URL that would override them.
    [[ -z $(proc_env "$OLD_PID" KALILLAC_DATABASE_URL) ]] \
        || die "registration V2: the running service uses KALILLAC_DATABASE_URL; the activation needs KALILLAC_DB_HOST/PORT/NAME"
    REG_DB_NAME=$(proc_env "$OLD_PID" KALILLAC_DB_NAME)
    [[ ${REG_DB_NAME:-kalillac} == "$DB_NAME" ]] \
        || die "registration V2: the running service's KALILLAC_DB_NAME is not production.env's DB_NAME ($DB_NAME)"
    [[ $REG_APP_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ && $REG_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ && $REG_DB_HOST =~ ^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$ \
       && $REG_DB_PORT =~ ^[0-9]{1,5}$ && $REG_ORIGIN =~ ^https://[a-z0-9.-]+(:[0-9]{1,5})?$ ]] \
        || die "registration V2: the running service has no plain KALILLAC_DB_USER, KALILLAC_DB_HOST, KALILLAC_DB_PORT and https KALILLAC_SITE_ORIGIN"
    [[ " $POST_MIGRATION_LOGIN_ROLES " == *" $REG_ROLE "* ]] && REG_LOGIN_FILE=$(runtime_credential_path "$REG_ROLE") \
        || die "registration V2: $REG_ROLE must be in POST_MIGRATION_LOGIN_ROLES with its RUNTIME_CREDENTIALS file"
    # The group the service runs as (its unit's Group=, else its user's primary group): the protected files' group.
    SVC_GROUP=$(systemctl show -p Group --value "$SERVICE") || die "the service's Group= could not be read"
    [[ -n $SVC_GROUP ]] || SVC_GROUP=$(id -gn "$SVC_USER") || die "the service user's group could not be read"
    ENV_EXPECT_NEXT+=" KALILLAC_MIGRATION_REGISTRATION_ROLE=$REG_ROLE"
    ENV_EXPECT_NEXT+=" KALILLAC_ACCOUNT_REGISTRATION_URL=$REG_ORIGIN/account/create/confirm"
    ENV_EXPECT_NEXT+=" KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE=$REGISTRATION_PROTECTED_DIR/registration-keyring.json"
    ENV_EXPECT_NEXT+=" KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE=$REGISTRATION_PROTECTED_DIR/registration-activation.json"
    ENV_EXPECT_NEXT+=" KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE=$REGISTRATION_PROTECTED_DIR/registration-credential.json"
    if ((REG_ACTIVATION)); then
        ((TRANSITION == 0)) || die "registration is activated only on a deployment whose V1 latch is already active (C2)"
        registration_volume_ok
        dr_inputs_ok
        registration_point_ok || die "the recovery point named in $REG_APPROVAL is not a verified recovery point of this deployment"
        REG_LEASE=$(cat /proc/sys/kernel/random/uuid)
        REG_RUN_DIR=$(mktemp -d /run/kalillac-registration-plan.XXXXXX) && chmod 700 -- "$REG_RUN_DIR"
        out=$(reg_tool plan 2>&1) && rc=0 || rc=$?
        rm -rf -- "$REG_RUN_DIR"; REG_RUN_DIR=""
        log "registration activation (plan): $(tail -n 1 <<<"$out")"
        ((rc == 0)) && [[ $(tail -n 1 <<<"$out") == REGISTRATION_ACTIVATION_READY ]] \
            || die "the registration activation's preconditions do not hold (above)"
    else
        for f in registration-keyring.json registration-activation.json registration-activation.json.evidence.json registration-credential.json; do
            [[ -f $REGISTRATION_PROTECTED_DIR/$f && ! -L $REGISTRATION_PROTECTED_DIR/$f ]] \
                || die "registration V2: $REGISTRATION_PROTECTED_DIR/$f is missing (the activation is recorded)"
        done
    fi
fi
# The commercial preflight that can vouch for production (deploy/commercial/preflight.py cannot).
if [[ -n $PROFILE_IMPORTS ]]; then
    cc "$SVC_USER" imports "$VENV_PYTHON" "$NEW_CWD" $PROFILE_IMPORTS || die "a runtime dependency of the profile does not import"
fi
if is_on PROFILE_POLICY_ KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED; then
    [[ -n $DEPLOYMENT_ID ]] || die "production.env: DEPLOYMENT_ID is required for a commercial profile"
    [[ -n $MIGRATION_OS_USER && -n $MIGRATION_ENV_FILE && $MIGRATION_DB_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ ]] \
        || die "production.env: MIGRATION_DB_ROLE, MIGRATION_OS_USER and MIGRATION_ENV_FILE are required to read the commercial catalog"
    MIGRATION_OWNER_ROLE=${MIGRATION_OWNER_ROLE:-kalillac_owner}
    [[ $MIGRATION_OWNER_ROLE =~ ^[a-z_][a-z0-9_]{0,62}$ && $MIGRATION_OWNER_ROLE != "$MIGRATION_DB_ROLE" ]] \
        || die "MIGRATION_OWNER_ROLE must be a plain role name other than the migration login"
    DB_IDENTITY=${DB_IDENTITY:-$(db_identity)} || die "the database identity could not be read"
    cc_catalog || die "the production database is not exactly this release's commercial catalog"
fi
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
# The previous configuration's approved environment, for the rollback's own check.
ENV_ALLOW_CHANGES=$PROFILE_CHANGES
env_check "$OLD_PID" "" "$ROLLBACK_DIR/env.before"
{ echo "profile=$PROFILE_NAME"; echo "release=$RELEASE_COMMIT"; echo "old_pid=$OLD_PID"; echo "started=$TS"
  echo "v1_transition=$TRANSITION"; } >"$ROLLBACK_DIR/state.txt"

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
ENV_ALLOW_CHANGES="$CHANGED_NOW $PROFILE_CHANGES"
ENV_EXPECT=$ENV_EXPECT_NEXT
env_check "$OLD_PID" "" "$ROLLBACK_DIR/env.approved"
verify_release_tree "$NEW_RELEASE" "$RELEASE_COMMIT"
log "next-start configuration verified against profile $PROFILE_NAME${ENV_EXPECT:+ (release and deployment bound)}"

# ================================================================ fence, and the V1 transition
traffic_fence_on || die "the traffic fence could not be set"
if ((TRANSITION)); then
    PHASE=stopped
    log "Stopping the writers and $SERVICE: the V1 transition needs every application login disconnected"
    stop_writers
    systemctl stop "$SERVICE"
    e2 activate-dry activate --release-sha "$RELEASE_COMMIT" || die "the E2 dry run did not pass"
    PHASE=latched
    e2 activate activate --release-sha "$RELEASE_COMMIT" --apply || die "the E2 transition did not apply"
    e2_settle || die "the E2 unit did not end"
    latch_is_bound || die "the V1 latch is not active and bound to $DEPLOYMENT_ID and this release after E2"
    log "V1 latch: active, bound to $DEPLOYMENT_ID and $RELEASE_COMMIT"
fi
if ((REG_ACTIVATION)); then
    PHASE=stopped
    REG_STOPPED=1
    log "Stopping the writers and $SERVICE: the registration activation needs every application login disconnected"
    stop_writers
    systemctl stop "$SERVICE"
    registration_point_ok || die "the recovery point $REG_POINT no longer verifies"
    # The keyring and the database credential go only to encrypted storage (also in the preflight's storage coverage):
    # checked again here, on the mount that holds REGISTRATION_PROTECTED_DIR (or would hold it) right now.
    registration_volume_ok
    REG_RUN_DIR=$ROLLBACK_DIR/registration
    install -d -m 700 -- "$REG_RUN_DIR"
    echo "registration_run=$REG_RUN_DIR" >>"$ROLLBACK_DIR/state.txt"
    PHASE=registering
    out=$(reg_tool apply 2>&1) && rc=0 || rc=$?
    [[ -e $REG_RUN_DIR/committed ]] && REG_COMMITTED=1
    log "registration activation: $(tail -n 1 <<<"$out")"
    ((rc == 0)) && [[ $(tail -n 1 <<<"$out") == REGISTRATION_ACTIVATED\ * ]] || die "the registration activation did not complete"
    REG_COMMITTED=1
    echo "registration_activation=$(tail -n 1 <<<"$out" | cut -d' ' -f2) point=$REG_POINT" >>"$ROLLBACK_DIR/state.txt"
fi

# ================================================================ restart, behind the traffic fence
PHASE=restarted
RESTARTED=1
log "Starting $SERVICE under profile $PROFILE_NAME (the edge is fenced until it is verified)"
if ((TRANSITION || REG_STOPPED)); then systemctl start "$SERVICE"; else systemctl restart "$SERVICE"; fi
wait_healthy "$NEW_CWD" new "$OLD_PID" || die "the service did not become healthy under the profile"
NEW_PID=$HEALTHY_PID
ENV_ALLOW_CHANGES=""
env_check "$NEW_PID" "$ROLLBACK_DIR/env.approved"

# ================================================================ verification (still fenced)
verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"
verify_process_isolation "$NEW_PID" required
verify_flags "$NEW_PID"
verify_ceilings "$NEW_PID"
[[ "$(ceiling_hash "$NEW_PID")" == "$OLD_CEILING_HASH" ]] || die "provider ceiling settings changed across the restart"
if is_on PROFILE_POLICY_ KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED; then
    cc "$SVC_USER" app "$NEW_PID" "$VENV_PYTHON" "$NEW_CWD" "$RELEASE_COMMIT" "$DEPLOYMENT_ID" \
        || die "the running process is not configured for this release, deployment and profile"
fi
if is_on PROFILE_POLICY_ "$V1_FLAG"; then latch_is_bound || die "the V1 latch changed under the running process"; fi
verify_inactive_routes
if is_on PROFILE_POLICY_ "$RECOVERY_FLAG"; then
    verify_recovery_route "$NEW_PID" || die "the account recovery route is not served by the restarted process"
fi
if is_on PROFILE_POLICY_ "$REG_FLAG"; then
    verify_registration_contract || die "the restarted process does not serve email-first registration"
fi
db_check
wait_healthy "$NEW_CWD" same "$NEW_PID" || die "the service did not stay healthy under the profile"
traffic_fence_proven running || die "the traffic fence was not shown to hold on the public path"
if is_on PROFILE_POLICY_ KALILLAC_BILLING_ENABLED; then
    stripe_process_ready "$NEW_PID" || die "the restarted process does not run on Stripe's verified systemd credentials"
    # From the moment the edge reaches this process, payment obligations can exist: the billing authority and
    # the profile are persisted first, and from here a failure never turns billing off (on_exit: exposed).
    record_billing_authority || die "the billing authority could not be recorded before exposure"
    record_active_profile || die "the profile could not be recorded before exposure"
    PHASE=exposed
    log "billing authority recorded for $RELEASE_COMMIT ($DEPLOYMENT_ID); the edge is opened next"
elif ((REG_COMMITTED)); then
    record_active_profile || die "the registration profile could not be recorded before exposure"
fi
traffic_fence_off || die "the traffic fence could not be lifted"
verify_public
if ((TRANSITION || REG_STOPPED)); then start_writers || log "WARNING: not every writer unit was restarted (see above); the profile itself is verified"; fi

# ================================================================ record the profile as active (last)
if is_on PROFILE_POLICY_ "$RECOVERY_FLAG"; then
    record_recovery_readiness || die "the recovery readiness could not be recorded"
fi
if ((!REG_COMMITTED)); then
    record_active_profile || die "the profile could not be recorded as active"
fi
echo "new_pid=$NEW_PID" >>"$ROLLBACK_DIR/state.txt"
log "verified: pid $NEW_PID runs $RELEASE_COMMIT under profile $PROFILE_NAME; flags:"
flag_report "$NEW_PID"
PHASE=verified
DONE=1
echo "Previous configuration evidence: $ROLLBACK_DIR"
echo "KALILLAC_PROFILE_${PROFILE_NAME}_ACTIVE"
