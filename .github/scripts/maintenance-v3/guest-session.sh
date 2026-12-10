#!/usr/bin/env bash
# Supervise the protected tmux pane; only the bootstrap publishes the verdict.
set -euo pipefail
umask 077
export LC_ALL=C

mode=$1
case_name=$2
work=$3
case "$case_name" in clean|mount-refusal|state-failure|early-failure|late-failure) ;; *) exit 2 ;; esac
socket=/root/kalillac-maint.tmux
session=qualification
records=$work/driver.records
status=$work/driver.status

if [[ $mode == worker ]]; then
    export MAINT_CI_RECORDS=$records
    printf 'MAINT_CI CHECK %s worker-started\n' "$case_name" >>"$records"
    rc=0
    /bin/bash "$work/guest.sh" "$case_name" >"$work/driver.log" 2>&1 || rc=$?
    printf '%s\n' "$rc" >"$status.pending"
    mv -T -- "$status.pending" "$status"
    exit "$rc"
fi
[[ $mode == supervise ]] || exit 2

emit() { printf '\nMAINT_CI %s\n' "$*"; }
log_diagnostic() {
    local kind=$1 log=$2 reason=unclassified
    if grep -Eqi 'permission denied|operation not permitted' "$log"; then reason=permission-denied
    elif grep -Eqi 'duplicate session|address already in use' "$log"; then reason=session-or-socket-in-use
    elif grep -Eqi 'no server running|error connecting|failed to connect' "$log"; then reason=socket-connection-failed
    elif grep -Eqi 'syntax error|unexpected end of file' "$log"; then reason=shell-syntax-error
    elif grep -Eqi 'no such file|command not found' "$log"; then reason=missing-command-or-input
    fi
    emit "DIAG $case_name $kind reason=$reason bytes=$(wc -c <"$log")"
}
# The bootstrap allocates a fresh workspace for each guest. Refuse stale handshakes.
for file in "$records" "$status" "$status.pending"; do [[ ! -e $file && ! -L $file ]]; done
: >"$records"
emit "STAGE $case_name tmux-launch"
rc=0
timeout --kill-after=2s 10s tmux -f /dev/null -S "$socket" new-session -d -s "$session" \
    /bin/bash "$work/guest-session.sh" worker "$case_name" "$work" >"$work/tmux.log" 2>&1 || rc=$?
if ((rc != 0)); then
    emit "DIAG $case_name tmux-launch-failed exit=$rc"
    log_diagnostic tmux-output "$work/tmux.log"
    exit "$rc"
fi
trap 'timeout --kill-after=1s 3s tmux -S "$socket" kill-session -t "$session" >/dev/null 2>&1 || :' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
emit "CHECK $case_name tmux-launch-ok"

seen=0
driver_started=0
scenario_completed=0
last_progress=tmux-launch
record_pattern="^MAINT_CI (STAGE|CHECK|DIAG) $case_name [a-zA-Z0-9 ._:+~=-]{1,110}$"
stage_pattern="^MAINT_CI STAGE $case_name ([a-zA-Z0-9_-]+)$"
tool_pattern='^MAINT_CI TOOL (kernel|util-linux|systemd|cryptsetup-bin|postgresql-16|nginx|nftables|rsync) [a-zA-Z0-9._:+~=-]{1,80}$'
drain() {
    local line
    while IFS= read -r line; do
        seen=$((seen + 1))
        if [[ $line =~ $record_pattern || $line =~ $tool_pattern ]]; then
            printf '\n%s\n' "$line"
            if [[ $line == "MAINT_CI CHECK $case_name driver-started" ]]; then driver_started=1; fi
            if [[ $line == "MAINT_CI CHECK $case_name scenario-completed" ]]; then scenario_completed=1; fi
            if [[ $line =~ $stage_pattern ]]; then last_progress=$(awk '{print $4}' <<<"$line"); fi
        fi
    done < <(sed -n "$((seen + 1)),\$p" "$records")
}

start=$SECONDS
heartbeat=$start
while :; do
    drain
    if [[ -f $status ]]; then
        # The worker publishes status only after Bash closed the driver log.
        drain
        read -r rc <"$status"
        [[ $rc =~ ^(0|[1-9][0-9]{0,2})$ ]] && ((rc <= 255)) || exit 2
        emit "CHECK $case_name driver-exit=$rc"
        if ((rc != 0 || !driver_started)); then
            emit "DIAG $case_name driver-last-stage=$last_progress"
            log_diagnostic driver-output "$work/driver.log"
        fi
        if ((rc == 0 && (!driver_started || !scenario_completed))); then
            emit "DIAG $case_name driver-exited-before-scenario-completion"
            exit 2
        fi
        exit "$rc"
    fi
    if ((!driver_started && SECONDS - start >= 12)); then
        emit "DIAG $case_name driver-startup-deadline"
        exit 124
    fi
    if ! timeout --kill-after=1s 3s tmux -S "$socket" has-session -t "$session" >/dev/null 2>&1; then
        # A normal pane exit may race this query after our first status check.
        [[ -f $status ]] && continue
        drain
        emit "DIAG $case_name tmux-session-ended-without-status last-stage=$last_progress"
        exit 1
    fi
    if ((SECONDS - heartbeat >= 10)); then
        emit "CHECK $case_name driver-running elapsed-seconds=$((SECONDS - start)) last-stage=$last_progress"
        heartbeat=$SECONDS
    fi
    sleep 1
done
