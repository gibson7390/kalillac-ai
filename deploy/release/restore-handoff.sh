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
#      halted with the traffic fence on. ONLY when the unit's next start enables billing (credential_probe.py
#      billing-unit, the application's own reading of KALILLAC_BILLING_ENABLED). With billing disabled (C2R) the
#      operator passes `disabled` instead of a Stripe mode, Stripe is never called, and the restored database must
#      have NO outstanding financial obligation (restorecheck.py --obligations, live, on exactly this target: linked
#      subscriptions, pending checkouts, unsettled reservations, open billing cases, closures in progress all 0):
#      read in the preflight (before the fence, the rotation or any change) and again here behind the fence; any
#      count, an unreadable state or another target halts. The running process must then show billing off.
#   5. qualified startup: the service started on this release; healthy; runtime_credentials_consumed (typed
#      configuration, the process environment, actual authentication through the application's configuration,
#      the previous passwords refused); the effective unit, the running process, flags and process isolation;
#      the database revision; the latch bound to this deployment and release.
#   6. public exposure: the traffic fence lifted; the public checks. Prints KALILLAC_RESTORE_HANDOFF_COMPLETE.
#
# Any failure before the end halts fenced: the edge traffic fence on first, the service and every unit this run
# started stopped, S and P NOLOGIN without passwords if this deployment's rebind had committed
# (v1_security_transition.py refence; it refuses on any other latch, so restored verifiers are never erased, and it
# shows S and P without login or session), POST_MIGRATION_LOGIN_ROLES NOLOGIN again with their sessions ended. Each
# step is bounded and recorded. Then every condition is read again live (RH-2): the edge reject rule, the service
# inactive with no process of its user, the restore fence (restorecheck.py --fence), S and P, and no session of a
# fenced role in the cluster. RESTORE_HANDOFF_HALTED only if all of it is shown; otherwise
# RESTORE_HANDOFF_HALTED_UNVERIFIED: the service disabled and a record the preflight refuses until an operator has
# established the fence by hand. Nothing is restored here and no backup is taken. Nothing printed holds a secret.
set -euo pipefail
umask 077
# shellcheck source=deploy/release/lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"
RESTORE_POINT=${1:-}
RECONCILIATION=${2:-}
OPERATOR_SIGNERS=${3:-}
STRIPE_MODE=${4:-}
[[ $RESTORE_POINT =~ ^[0-9a-f]{32}$ && -n $RECONCILIATION && -n $OPERATOR_SIGNERS \
   && ($STRIPE_MODE == live || $STRIPE_MODE == test || $STRIPE_MODE == disabled) ]] \
    || die "usage: restore-handoff.sh <point> <reconciliation.json> <operator signers> <live|test|disabled>"
load_all_conf
banner restore-handoff

readonly E2_TOOL=tools/v1_security_transition.py
readonly RECONCILE_TOOL=tools/billing_reconcile_all.py
QUALIFICATION=""
FILESTORE=""
RESTORED_FILES=""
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
restore_binding() { ${HALT_BOUND[@]+"${HALT_BOUND[@]}"} "$SYSTEM_PYTHON" -I -B "$KD_DIR/restore_binding.py" "$@"; }
# restored_filestore_served <pid>: the started process's KALILLAC_FILES_ROOT is RECOVERY_FILES_ROOT, the copy the
# preflight bound to this point (device and inode). A release that sets no FileStore is accepted only when the
# point restored no file: otherwise files restored with the database would not be served with it.
restored_filestore_served() {
    local root
    if ! proc_has_env "$1" KALILLAC_FILES_ROOT; then
        [[ $RESTORED_FILES == 0 ]] && { log "FileStore: the release sets none; the point restored no file"; return 0; }
        log "FileStore: the process sets no KALILLAC_FILES_ROOT, but the point restored $RESTORED_FILES file(s)"; return 1
    fi
    root=$(proc_env "$1" KALILLAC_FILES_ROOT)
    [[ $root == /* && -d $root && "$(stat -L -c '%d:%i' -- "$root")" == "$(stat -L -c '%d:%i' -- "$RECOVERY_FILES_ROOT")" ]] \
        || { log "FileStore: the process uses $root, not $RECOVERY_FILES_ROOT (the restored point's FileStore)"; return 1; }
    log "FileStore: pid $1 serves $RECOVERY_FILES_ROOT, restored with the database from point $RESTORE_POINT"
}
# restorecheck <arguments...>: restorecheck.py, live and read-only, as the database OS user's peer.
restorecheck() {
    ${HALT_BOUND[@]+"${HALT_BOUND[@]}"} "$SYSTEM_PYTHON" -I -B "$KD_DIR/restorecheck.py" --db-os-user "$DB_OS_USER" \
        --socket "$TARGET_SOCKET" --port "$TARGET_PORT" --database "$DB_NAME" --revision "$DB_REVISION" "$@"
}
# no_obligations: the live financial obligations of exactly the qualified target (IDENTITY) are all 0
# (restorecheck.py --obligations); its output is kept in OBLIGATIONS_OUT. Billing-disabled recovery only.
no_obligations() {
    OBLIGATIONS_OUT=$(restorecheck --obligations 2>&1) || return 1
    [[ $(tail -n 1 <<<"$OBLIGATIONS_OUT") == "OBLIGATIONS_NONE $IDENTITY" ]]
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

# ---------------------------------------------------------------- the halt: fenced, and shown to be (RH-2)
# Nothing about a halt is assumed. Each cleanup step is bounded and its outcome recorded (never discarded); then
# every condition is read again, live. RESTORE_HANDOFF_HALTED only when every step succeeded and every condition is
# shown; otherwise RESTORE_HANDOFF_HALTED_UNVERIFIED names what is not established, disables the service (no start
# at boot, when the edge fence, an nft table, is gone) and leaves UNVERIFIED_HALT, which the preflight refuses until
# an operator has established the fence by hand and removed it. Every line is a fixed identifier: no secret.
readonly HALT_STEP_SECONDS=120      # one cleanup step: a stop, the refence, one statement
readonly HALT_CHECK_SECONDS=60      # one verification read
readonly HALT_SETTLE_SECONDS=30     # for ended sessions and stopped processes to be gone
declare -a HALT_BOUND=()            # the halt's bound on restorecheck.py and restore_binding.py
HALT_EVIDENCE=/dev/null
HALT_UNVERIFIED=""
HALT_ENABLED_BEFORE=unknown
UNVERIFIED_HALT=""

halt_note() {   # halt_note <step|check> <name> <ok|failed|verified|unverified> [fixed reason]: printed and recorded
    local line="halt $1 $2 $3${4:+ $4}"
    printf '  %s\n' "$line"
    printf '%s\n' "$line" >>"$HALT_EVIDENCE" 2>/dev/null
    [[ $3 == ok || $3 == verified ]] || HALT_UNVERIFIED+="${HALT_UNVERIFIED:+ }$2"
}
halt_sql() {      # halt_sql <statement>: as the database OS user's peer, bounded
    timeout -k 5 "$HALT_STEP_SECONDS" runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 \
        ${PSQL_ROUTE[@]+"${PSQL_ROUTE[@]}"} -d "$DB_NAME" -c "$1" 2>/dev/null
}
halt_sql_ro() {   # halt_sql_ro <query>: the same, read-only
    timeout -k 5 "$HALT_CHECK_SECONDS" runuser -u "$DB_OS_USER" -- psql -X -A -t -q -v ON_ERROR_STOP=1 \
        ${PSQL_ROUTE[@]+"${PSQL_ROUTE[@]}"} -d "$DB_NAME" -c 'SET default_transaction_read_only = on' -c "$1" 2>/dev/null
}
halt_unit_state() {   # <unit>: its ActiveState, or "unknown" when systemd does not answer within the bound
    local state
    state=$(timeout -k 5 "$HALT_CHECK_SECONDS" systemctl show -p ActiveState --value "$1" 2>/dev/null) || state=""
    state=${state//[^a-z-]/}
    printf '%s' "${state:-unknown}"
}
halt_units() {    # every transient unit this run started (the V1 tool, the reconciliation)
    [[ -n ${ROLLBACK_DIR:-} ]] || return 0
    cat -- "$ROLLBACK_DIR/e2-units" "$ROLLBACK_DIR/reconcile-units" 2>/dev/null \
        | { grep -Ex 'kalillac-(v1-transition|restore-reconcile)-[A-Za-z0-9._-]+\.service' || true; } | sort -u
}
edge_fence_verified() {   # the reject rule for EDGE_USER's connections to LISTEN_PORT, read from nft itself
    local uid rules
    uid=$(id -u "$EDGE_USER" 2>/dev/null) && [[ $uid =~ ^[1-9][0-9]*$ ]] || return 1
    traffic_fence_holds || return 1
    rules=$(timeout -k 5 "$HALT_CHECK_SECONDS" nft list table inet "$TRAFFIC_TABLE" 2>/dev/null) || return 1
    grep -Eq "skuid (\"?${EDGE_USER}\"?|${uid}) .*dport ${LISTEN_PORT} .*reject" <<<"$rules"
}
# The V1 tool's own verified outcome (v1_security_transition.py refence): S and P unable to log in, no session left.
readonly REFENCE_VERIFIED='^\{"applied": true, "command": "refence", "logins": 0, "sessions_ended": [0-9]+, "sessions_remaining": 0, "to": "fenced"\}$'

halt_fenced() {   # every failure before the exposure: fence, stop, refence, NOLOGIN; each bounded and recorded
    set +e
    local unit job tries status latch=""
    export PGCONNECT_TIMEOUT=10 PGOPTIONS="-c statement_timeout=30000 -c lock_timeout=10000"
    HALT_BOUND=(timeout -k 5 "$HALT_CHECK_SECONDS")
    [[ -n ${ROLLBACK_DIR:-} && -d $ROLLBACK_DIR/state ]] && HALT_EVIDENCE=$ROLLBACK_DIR/state/halt.txt
    # 1. the edge first: nothing public reaches the service while the rest is undone
    if [[ -n $EDGE_USER ]]; then
        if traffic_fence_on >/dev/null 2>&1; then halt_note step edge_fence_on ok
        else halt_note step edge_fence_on failed nft_refused; fi
    fi
    # 2. the service; a stop that fails or outlives its bound is followed by SIGKILL to the whole unit
    if timeout -k 10 "$HALT_STEP_SECONDS" systemctl stop "$SERVICE" >/dev/null 2>&1; then
        halt_note step service_stop ok
    else
        halt_note step service_stop failed stop_failed_or_timed_out
        if timeout -k 5 30 systemctl kill --signal=SIGKILL "$SERVICE" >/dev/null 2>&1; then halt_note step service_kill ok
        else halt_note step service_kill failed kill_failed; fi
    fi
    # 3. every unit this run started, if still running
    for unit in $(halt_units); do
        [[ $(halt_unit_state "$unit") =~ ^(inactive|failed)$ ]] && continue
        if timeout -k 10 "$HALT_STEP_SECONDS" systemctl stop "$unit" >/dev/null 2>&1; then halt_note step transient_unit_stop ok "$unit"
        else halt_note step transient_unit_stop failed "$unit"; fi
    done
    # 4. a rebind of this deployment committed (in this run or an earlier one): S and P NOLOGIN without passwords,
    # every session of theirs ended and shown ended by the tool (it refuses any other latch, so restored verifiers
    # are never erased). The next run redoes it with the same release, target and credential files.
    latch=$(v1_latch 2>/dev/null) || halt_note step v1_latch_read failed unreadable
    if ((REBIND_APPLIED)) || [[ -z $latch || $latch == "active $DEPLOYMENT_ID "* ]]; then
        if [[ -z $IDENTITY ]]; then
            halt_note step v1_refence failed no_qualified_target
        else
            e2 refence refence --expect-target "$IDENTITY" --apply >"$ROLLBACK_DIR/state/halt-refence.txt" 2>&1 &
            job=$! tries=0
            while kill -0 "$job" 2>/dev/null && ((tries++ < HALT_STEP_SECONDS)); do sleep 1; done
            E2_UNIT=kalillac-v1-transition-$RELEASE_SHORT-$TS-refence.service
            e2_settle >/dev/null 2>&1                 # its unit stopped if it outlived the bound
            kill -KILL "$job" 2>/dev/null             # TERM is ignored during the halt, and inherited as ignored
            wait "$job"; status=$?
            if ((status == 0)) && [[ $(tail -n 1 "$ROLLBACK_DIR/state/halt-refence.txt") =~ $REFENCE_VERIFIED ]]; then
                halt_note step v1_refence ok
            else
                halt_note step v1_refence failed "exit_$status"
            fi
        fi
    else
        halt_note step v1_refence ok no_committed_rebind
    fi
    # 5. NOLOGIN for every POST_MIGRATION_LOGIN_ROLE (again, whatever this run did), then their sessions ended
    if halt_sql "$(for r in $POST_MIGRATION_LOGIN_ROLES; do printf 'ALTER ROLE %s NOLOGIN; ' "$r"; done)" >/dev/null; then
        halt_note step login_roles_nologin ok
    else
        halt_note step login_roles_nologin failed statement_failed_or_timed_out
    fi
    if halt_sql "SELECT count(pg_catalog.pg_terminate_backend(pid)) FROM pg_catalog.pg_stat_activity
                 WHERE usename = ANY ($(sql_names $POST_MIGRATION_LOGIN_ROLES)) AND pid <> pg_catalog.pg_backend_pid()" >/dev/null; then
        halt_note step login_role_sessions_end ok
    else
        halt_note step login_role_sessions_end failed statement_failed_or_timed_out
    fi
    halt_verify
}

halt_verify() {   # every condition read again, live: nothing the steps above reported is taken as evidence
    local state pid out n tries broken unit status left=""
    # The edge: the reject rule itself, read from nft, and shown to act on the real public path (a request through
    # PUBLIC_BASE fails at the edge while the rule's own counter counts the web server's refused connection). An
    # installed rule alone, or the stopped service, is not evidence that the edge is fenced.
    if [[ -z $EDGE_USER ]]; then halt_note check edge_fence unverified no_edge_user_configured
    elif ! edge_fence_verified; then halt_note check edge_fence unverified reject_rule_absent
    elif traffic_fence_proven >/dev/null 2>&1; then halt_note check edge_fence verified
    else halt_note check edge_fence unverified public_path_not_shown_refused; fi
    # The service: inactive, no main process.
    state=$(halt_unit_state "$SERVICE")
    pid=$(timeout -k 5 "$HALT_CHECK_SECONDS" systemctl show -p MainPID --value "$SERVICE" 2>/dev/null) || pid=""
    if [[ $state =~ ^(inactive|failed)$ && $pid == 0 ]]; then halt_note check service_stopped verified
    else halt_note check service_stopped unverified "active_state=$state"; fi
    for unit in $(halt_units); do
        state=$(halt_unit_state "$unit")
        [[ $state =~ ^(inactive|failed)$ ]] || left+="${left:+,}$unit=$state"
    done
    if [[ -z $left ]]; then halt_note check transient_units_ended verified
    else halt_note check transient_units_ended unverified "$left"; fi
    # No process of the application's user is left (the service, its children, the units run in its context).
    for ((tries = 0; ; tries++)); do
        [[ -n $SVC_USER ]] || { n=unknown_user; break; }
        out=$(timeout -k 5 "$HALT_CHECK_SECONDS" pgrep -u "$SVC_USER"); status=$?
        ((status == 0 || status == 1)) || { n=unreadable; break; }
        n=$(grep -c . <<<"$out")
        ((n == 0 || tries >= HALT_SETTLE_SECONDS)) && break
        sleep 1
    done
    if [[ $n == 0 ]]; then halt_note check application_processes verified
    else halt_note check application_processes unverified "remaining=$n"; fi
    # The database: restorecheck.py --fence on the qualified target, judged whole (the same reading as before the
    # rotation): every POST_MIGRATION_LOGIN_ROLE and every role reaching V1 authority (S, P) unable to log in, no
    # non-superuser session in DB_NAME, the target and its revision.
    for ((tries = 0; ; tries += 2)); do
        restore_fence_holds halt $POST_MIGRATION_LOGIN_ROLES >/dev/null 2>&1 && break
        ((tries >= HALT_SETTLE_SECONDS)) && break
        sleep 2
    done
    out=$ROLLBACK_DIR/state/fence-halt.txt
    if [[ -n $IDENTITY ]] && grep -qx FENCE_HOLDS "$out" 2>/dev/null && [[ $(tail -n 1 "$out") == fence_holds ]]; then
        halt_note check database_fence verified
    else
        broken=$(sed -n 's/^FENCE_BROKEN //p' "$out" 2>/dev/null | tr -cd 'a-z_ ' | tr ' ' ',')
        halt_note check database_fence unverified "${broken:-unreadable}"
    fi
    # S and P explicitly: the fence's own V1-authority check passed, and the refence (when one was needed) showed
    # every session of S and P ended and neither able to log in.
    if grep -qxF '{"check": "v1_authority_logins", "ok": true, "value": "0"}' "$out" 2>/dev/null \
            && [[ " $HALT_UNVERIFIED " != *" v1_refence "* && " $HALT_UNVERIFIED " != *" v1_latch_read "* ]]; then
        halt_note check s_and_p_fenced verified
    else
        halt_note check s_and_p_fenced unverified not_shown
    fi
    # No session of a POST_MIGRATION_LOGIN_ROLE anywhere in the cluster (the fence above reads DB_NAME only).
    for ((tries = 0; ; tries++)); do
        n=$(halt_sql_ro "SELECT count(*) FROM pg_catalog.pg_stat_activity
                         WHERE usename = ANY ($(sql_names $POST_MIGRATION_LOGIN_ROLES)) AND pid <> pg_catalog.pg_backend_pid()") \
            && [[ $n =~ ^[0-9]+$ ]] || { n=unreadable; break; }
        ((n == 0 || tries >= HALT_SETTLE_SECONDS)) && break
        sleep 1
    done
    if [[ $n == 0 ]]; then halt_note check login_role_sessions verified
    else halt_note check login_role_sessions unverified "remaining=$n"; fi
}

halt_unverified() {   # no start at boot and no rerun until an operator has established the fence by hand
    HALT_ENABLED_BEFORE=$(timeout -k 5 "$HALT_CHECK_SECONDS" systemctl is-enabled "$SERVICE" 2>/dev/null)
    HALT_ENABLED_BEFORE=${HALT_ENABLED_BEFORE//[^a-z-]/}
    HALT_ENABLED_BEFORE=${HALT_ENABLED_BEFORE:-unknown}
    if timeout -k 10 "$HALT_STEP_SECONDS" systemctl disable --quiet "$SERVICE" >/dev/null 2>&1; then
        halt_note step service_disable ok "was_$HALT_ENABLED_BEFORE"
    else
        halt_note step service_disable failed "was_$HALT_ENABLED_BEFORE"
    fi
    if {
        echo "phase=$PHASE"
        echo "halted_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        echo "not_established=$HALT_UNVERIFIED"
        echo "service_enabled_before=$HALT_ENABLED_BEFORE"
        echo "evidence=${ROLLBACK_DIR:-}"
    } >"$UNVERIFIED_HALT.new" 2>/dev/null && chmod 600 "$UNVERIFIED_HALT.new" && mv -f -- "$UNVERIFIED_HALT.new" "$UNVERIFIED_HALT"
    then
        halt_note step unverified_record ok
    else
        halt_note step unverified_record failed write_failed
    fi
}

on_exit() {
    local status=$1 line=$FAILED_LINE
    trap - EXIT
    if ((DONE)); then exit 0; fi
    echo
    if [[ $PHASE == preflight ]]; then          # nothing was changed
        echo "RESTORE_HANDOFF_HALTED in phase preflight${line:+ (line $line)}"
        exit $((status == 0 ? 1 : status))
    fi
    trap '' INT TERM HUP                        # the halt itself always completes; each of its steps is bounded
    echo "The handoff failed in phase $PHASE${line:+ (line $line)}: fencing, then verifying the fence"
    halt_fenced
    if [[ -z $HALT_UNVERIFIED ]]; then
        echo "RESTORE_HANDOFF_HALTED in phase $PHASE${line:+ (line $line)}"
        echo "  Verified live: $SERVICE stopped with no process of $SVC_USER left; [$POST_MIGRATION_LOGIN_ROLES], S and P"
        echo "  unable to log in, with no session; the edge traffic fence on."
        echo "  Run this handoff again once the cause is fixed: a committed rebind is resumed, nothing else is repeated twice."
    else
        halt_unverified
        echo "RESTORE_HANDOFF_HALTED_UNVERIFIED in phase $PHASE${line:+ (line $line)}"
        echo "  NOT ESTABLISHED: $HALT_UNVERIFIED"
        echo "  OPERATOR INTERVENTION REQUIRED. Do not start $SERVICE and do not lift the edge traffic fence until each"
        echo "  condition is established by hand. $SERVICE was disabled (it was '$HALT_ENABLED_BEFORE')."
        echo "  This handoff refuses to run again until $UNVERIFIED_HALT is removed."
    fi
    [[ -z ${ROLLBACK_DIR:-} ]] || echo "  Evidence: $ROLLBACK_DIR/state/halt.txt"
    exit $((status == 0 ? 1 : status))
}
FAILED_LINE=""
trap 'FAILED_LINE=$LINENO' ERR
trap 'on_exit $?' EXIT
trap 'exit 130' INT; trap 'exit 143' TERM; trap 'exit 129' HUP

# ================================================================ 0. preflight (read-only)
log "Preflight"
require_root_and_tools
for tool in psql systemd-run timeout pgrep; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done
# Every database session of this handoff (restorecheck.py, psql_ro, psql_admin, the credential rotation, the halt)
# names the registered recovery target's socket directory and port explicitly: never libpq's defaults or an
# inherited PG* variable (all unset here). registration_rebind.py endpoint first verifies root custody of the target
# and that its live postmaster serves exactly the registered pg/ on that socket; restorecheck.py then requires the
# server reached to report that socket and port.
for pg_variable in ${!PG@}; do unset "$pg_variable"; done
[[ -n $RECOVERY_TARGET && -n $RECOVERY_FILES_ROOT ]] \
    || die "RECOVERY_TARGET (the registered recovery target) and RECOVERY_FILES_ROOT (the served copy of its FileStore) are required"
target_route=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/registration_rebind.py" endpoint --recovery-target "$RECOVERY_TARGET" \
               --database "$DB_NAME" --db-os-user "$DB_OS_USER") || die "the recovery target is not in root custody or not served by its own cluster: $target_route"
[[ $target_route =~ ^ENDPOINT\ (/[A-Za-z0-9._/-]+)\ ([0-9]{4,5})$ ]] || die "the recovery target's endpoint is malformed"
TARGET_SOCKET=${BASH_REMATCH[1]} TARGET_PORT=${BASH_REMATCH[2]}
[[ $TARGET_SOCKET == "$RECOVERY_TARGET/socket" ]] || die "the recovery target's socket is not RECOVERY_TARGET/socket"
PSQL_ROUTE=(-h "$TARGET_SOCKET" -p "$TARGET_PORT")
log "database sessions: $TARGET_SOCKET port $TARGET_PORT (the registered recovery target, in root custody)"
# registration_rebind <check|apply>: the restored receipt (read live) against the protected activation and the
# operator's authorization for this point, target (IDENTITY), DB_NAME, the unit's endpoint and DEPLOYMENT_ID.
registration_rebind() {
    local row out
    row=$(psql_ro "SELECT json_build_object('state', state, 'database_instance_id', database_instance_id,
          'activation_id', activation_id, 'cutover_id', cutover_id, 'deployment_id', deployment_id,
          'evidence_sha256', evidence_sha256, 'legacy_unverified_count', legacy_unverified_count)
          FROM $DB_SCHEMA.account_registration_activation") || { log "the restored registration receipt cannot be read"; return 1; }
    out=$("$SYSTEM_PYTHON" -I -B "$KD_DIR/registration_rebind.py" "$1" --protected-dir "$REGISTRATION_PROTECTED_DIR" \
          --authorization "$REGISTRATION_REBIND_AUTHORIZATION" --recovery-target "$RECOVERY_TARGET" \
          --point "$RESTORE_POINT" --target-identity "$IDENTITY" --database "$DB_NAME" --endpoint "$reg_endpoint" \
          --deployment-id "$DEPLOYMENT_ID" --role "$reg_role" --db-os-user "$DB_OS_USER" <<<"$row")
    log "registration rebind ($1): $out"
    [[ $out == REGISTRATION_REBIND_READY || $out == REGISTRATION_REBIND_WRITTEN || $out == REGISTRATION_REBIND_PRESENT ]]
}

UNVERIFIED_HALT=$ROLLBACK_PARENT/restore-handoff-unverified-$DB_NAME
[[ ! -e $UNVERIFIED_HALT && ! -L $UNVERIFIED_HALT ]] \
    || die "an earlier handoff halted without showing its fence ($UNVERIFIED_HALT): establish it by hand, re-enable $SERVICE if it was enabled, then remove that record"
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
# Registration's receipt binds the database name and endpoint it was activated on; a recovery target has its own.
# Active registration is carried only through registration_rebind.py: the recovery operator's signed authorization
# (REGISTRATION_REBIND_AUTHORIZATION, its .sig beside it, verified against the tool's fixed owner signer policy, never
# a handoff argument) for exactly this point, qualified target, the registered RECOVERY_TARGET, database, its socket
# endpoint and recovery deployment: DEPLOYMENT_ID, a NEW deployment (never the activation's, as the V1 rebind also
# requires). Checked in this preflight (nothing changed on refusal); the registration credential is then issued for
# DEPLOYMENT_ID in the credential rotation (REGISTRATION_CREDENTIAL_DEPLOYMENT); the rebind is written behind the
# traffic fence before the start, and proven by the live registration contract before exposure.
registration_state=$(psql_ro "SELECT state FROM $DB_SCHEMA.account_registration_activation") \
    || die "the restored registration state cannot be read"
REG_ACTIVE=0
case $registration_state in
    unactivated) ;;
    active_zero_legacy)
        [[ -n ${REGISTRATION_PROTECTED_DIR:-} && -n ${REGISTRATION_REBIND_AUTHORIZATION:-} ]] \
            || die "registration is active: REGISTRATION_PROTECTED_DIR and a signed REGISTRATION_REBIND_AUTHORIZATION are required"
        reg_unit=$(credential_probe registration-unit "${SERVICE%.service}.service") \
            || die "registration is active: the unit's registration settings cannot be read: $(tail -n 1 <<<"$reg_unit")"
        read -r reg_name reg_endpoint reg_role reg_activation reg_keyring reg_credential <<<"$reg_unit"
        [[ $reg_name == "$DB_NAME" && $reg_endpoint == "$TARGET_SOCKET:$TARGET_PORT" && $reg_role == "${REGISTRATION_ROLE:-kalillac_registration}" \
           && " $POST_MIGRATION_LOGIN_ROLES " == *" $reg_role "* \
           && $reg_activation == "$REGISTRATION_PROTECTED_DIR/registration-activation.json" \
           && $reg_keyring == "$REGISTRATION_PROTECTED_DIR/registration-keyring.json" \
           && $reg_credential == "$REGISTRATION_PROTECTED_DIR/registration-credential.json" ]] \
            || die "registration is active: the unit's next start does not name DB_NAME, the target's socket and port, REGISTRATION_ROLE and REGISTRATION_PROTECTED_DIR's files"
        REG_ACTIVE=1 ;;
    *) die "the restored registration state is unrecognized" ;;
esac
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
# The database and the FileStore from the same verified point: deploy/recovery's target registered for DB_NAME,
# the qualified database (IDENTITY) in the cluster registered for that target, its receipt this point's complete restore, and RECOVERY_FILES_ROOT (the copy the service is given) exactly the
# FileStore restored with it. The running process is then shown to use that copy (step 5).
[[ -n $RECOVERY_TARGET && -n $RECOVERY_FILES_ROOT ]] \
    || die "RECOVERY_TARGET (the registered recovery target) and RECOVERY_FILES_ROOT (the served copy of its FileStore) are required"
FILESTORE=$(restore_binding restored "$RECOVERY_TARGET" --point "$RESTORE_POINT" --database "$DB_NAME" \
            --identity "$IDENTITY" --files-root "$RECOVERY_FILES_ROOT") \
    || die "the FileStore is not bound to this restore: $FILESTORE"
[[ $FILESTORE =~ ^files=([0-9]+)\ bytes=[0-9]+\ tree=[0-9a-f]{64}$ ]] || die "the FileStore binding is unreadable"
RESTORED_FILES=${BASH_REMATCH[1]}
log "FileStore: $RECOVERY_FILES_ROOT holds exactly the point's restored FileStore ($FILESTORE)"
((REG_ACTIVE == 0)) || registration_rebind check || die "registration is active and this restore is not authorized to carry it"
# Verified just above for DEPLOYMENT_ID: the rotation (step 2) issues the registration credential for it.
# shellcheck disable=SC2034  # read by lib.sh rotate_runtime_credentials
((REG_ACTIVE == 0)) || REGISTRATION_CREDENTIAL_DEPLOYMENT=$DEPLOYMENT_ID
# Payments (step 4): Stripe reconciliation when the unit's next start enables billing; otherwise (C2R) none may be
# outstanding at all, shown here before anything changes.
BILLING_MODE=$(credential_probe billing-unit "${SERVICE%.service}.service") \
    || die "whether the unit's next start enables billing cannot be read: $(tail -n 1 <<<"$BILLING_MODE")"
case $BILLING_MODE in
    enabled) [[ $STRIPE_MODE == live || $STRIPE_MODE == test ]] \
                 || die "billing is enabled at the unit's next start: name the Stripe mode (live|test), not $STRIPE_MODE" ;;
    disabled)
        [[ $STRIPE_MODE == disabled ]] \
            || die "billing is disabled at the unit's next start (C2R): pass 'disabled', not a Stripe mode"
        no_obligations || die "billing is disabled and the restored database has outstanding or unverifiable financial obligations: $(tail -n 1 <<<"$OBLIGATIONS_OUT")"
        log "payments: billing disabled; no financial obligation outstanding on $IDENTITY" ;;
    *) die "the unit's billing setting is unrecognized" ;;
esac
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
    echo "filestore=$RECOVERY_FILES_ROOT $FILESTORE"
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
if [[ $BILLING_MODE == enabled ]]; then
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
    PAYMENTS=$(tail -n 1 "$ROLLBACK_DIR/state/reconcile-apply.txt")
else
    no_obligations || { printf '%s\n' "$OBLIGATIONS_OUT" >"$ROLLBACK_DIR/state/obligations.txt"
                        die "billing is disabled and financial obligations are outstanding or unverifiable (see $ROLLBACK_DIR/state/obligations.txt)"; }
    printf '%s\n' "$OBLIGATIONS_OUT" >"$ROLLBACK_DIR/state/obligations.txt"
    PAYMENTS="billing disabled: no financial obligation outstanding on $IDENTITY (no Stripe reconciliation)"
    log "payments: $PAYMENTS"
fi

# ================================================================ 5. qualified startup (still fenced)
if ((REG_ACTIVE)); then
    PHASE=registration
    registration_rebind apply || die "the registration rebind could not be written"
fi
PHASE=started
[[ $(restore_identity) == "$IDENTITY" ]] || die "the database is no longer the qualified restore target"
systemctl start "$SERVICE"
wait_healthy "$NEW_CWD" new "" || die "the service did not become healthy on the restored database"
NEW_PID=$HEALTHY_PID
runtime_credentials_consumed "$ROTATED_AT" "$NEW_PID" || die "$SERVICE does not run on the rotated runtime credentials"
restored_filestore_served "$NEW_PID" || die "$SERVICE does not serve the FileStore restored with this database"
verify_effective_unit "$NEW_RELEASE"
verify_running "$NEW_PID" "$NEW_RELEASE" "$RELEASE_COMMIT" "$APP_BLOB"
verify_flags "$NEW_PID"
verify_process_isolation "$NEW_PID" required
db_check
[[ $(v1_latch) == "active $DEPLOYMENT_ID $RELEASE_COMMIT" ]] || die "the V1 latch changed while the service started"
listener_owned_by "$NEW_PID" || die "port $LISTEN_PORT is not held by $NEW_PID"
[[ $BILLING_MODE == enabled ]] || ! truthy "$(proc_env "$NEW_PID" KALILLAC_BILLING_ENABLED)" \
    || die "billing is enabled in the running process: the billing-disabled recovery does not hold"
((REG_ACTIVE == 0)) || verify_registration_contract || die "registration V2 did not start on the restored database"
traffic_fence_proven running || die "the traffic fence was not shown to hold on the public path"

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
echo "Payments:         $PAYMENTS"
echo "KALILLAC_RESTORE_HANDOFF_COMPLETE"
