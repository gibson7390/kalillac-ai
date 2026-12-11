#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C

work=/run/qualification-bootstrap
mkdir -p "$work"
phase=$1
step=admission
emit() { printf '\nMAINT_CI %s\n' "$*" >/dev/ttyS0; }
stage() {
    step=$1
    emit "STAGE $phase $step"
}

run_protected_session() {
    local receipts line rc=0 accepted=0 operation error_number written
    # The supervisor sends progress to serial itself. Its typed I/O receipts
    # reach this shell through a pipe even when that serial descriptor fails.
    receipts=$(/usr/bin/python3 -I "$work/guest-session.py" supervise "$scenario" "$work" /dev/ttyS0 2>&1) || rc=$?
    while IFS= read -r line; do
        [[ $line =~ ^MAINT_IO\ ([a-z-]+)\ ([0-9]{1,3})\ ([0-9]{1,3})$ ]] || continue
        operation=${BASH_REMATCH[1]}
        error_number=${BASH_REMATCH[2]}
        written=${BASH_REMATCH[3]}
        case "$operation" in
            serial-open|serial-write|serial-zero-write|serial-close|socket-parent-stat|socket-check|\
            worker-status-check|worker-status-read|worker-path-resolve|records-open|records-tell|\
            records-read|records-seek|client-log-open|client-log-read-open|client-log-read|\
            client-spawn|client-poll|client-control-close|client-wait|client-kill|\
            socket-cleanup-stat|socket-cleanup-unlink|socket-probe-open|socket-probe-connect|\
            socket-stop-spawn|socket-cleanup-io|supervisor-file-close)
                accepted=1
                emit "DIAG $phase supervisor-io op=$operation errno=$error_number written=$written" || :
                ;;
        esac
    done <<<"$receipts"
    if ((accepted && rc == 0)); then rc=74; fi
    case "$rc" in
        74) ((accepted)) || emit "DIAG $phase supervisor-io-receipt-missing" || : ;;
        75) emit "DIAG $phase supervisor-io-receipt-write-failed" || : ;;
        126|127) emit "DIAG $phase protected-supervisor-command-status=$rc" || : ;;
    esac
    if ((rc != 0)); then emit "DIAG $phase protected-supervisor-exit=$rc" || :; fi
    return "$rc"
}

finish() {
    local rc=$?
    trap - EXIT
    if ((rc != 0)); then
        if [[ $step == apt-update || $step == apt-install ]]; then
            if grep -Eqi 'Temporary failure resolving|Could not resolve' "$work/apt.log"; then
                emit "DIAG provision apt-dns-failure" || :
            elif grep -Eqi 'Could not connect|Connection timed out|Network is unreachable' "$work/apt.log"; then
                emit "DIAG provision apt-network-failure" || :
            elif grep -Eqi 'Unable to locate package|no installation candidate' "$work/apt.log"; then
                emit "DIAG provision apt-package-unavailable" || :
            else
                emit "DIAG provision apt-command-failed" || :
            fi
        fi
    fi
    if ! timeout --kill-after=2s 10s sync >"$work/shutdown.log" 2>&1; then
        emit "DIAG $phase shutdown-sync-failed" || :
        if ((rc == 0)); then rc=1; step=shutdown; fi
    fi
    if ((rc == 0)); then emit "RESULT $phase PASS" || rc=74
    else emit "RESULT $phase FAIL $step exit=$rc" || :; fi
    emit "CHECK $phase shutdown-requested" || { if ((rc == 0)); then rc=74; fi; }
    if ! timeout --kill-after=2s 10s systemctl --no-block poweroff >>"$work/shutdown.log" 2>&1; then
        emit "DIAG $phase poweroff-request-failed" || :
        if ((rc == 0)); then rc=1; fi
    fi
    exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
stage admission
[[ $EUID == 0 && $(ps -p 1 -o comm=) == systemd ]]
systemd-detect-virt --vm --quiet

if [[ $phase == provision ]]; then
    stage apt-update
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=0 -o APT::Update::Error-Mode=any update >"$work/apt.log" 2>&1
    stage apt-install
    apt-get -o Acquire::Retries=0 install -y --no-install-recommends \
        age cryptsetup curl git nginx nftables openssl postgresql-16 python3 rsync tmux >"$work/apt.log" 2>&1
    stage guest-capacity
    free_mib=$(df -Pm / | awk 'NR == 2 { print $4 }')
    emit "CHECK provision root-available-mib $free_mib"
    ((free_mib >= 24576))
    stage guest-service
    systemctl disable systemd-networkd-wait-online.service >>"$work/apt.log" 2>&1
    touch /etc/cloud/cloud-init.disabled
    cat >/etc/systemd/system/maintenance-ci.service <<'UNIT'
[Unit]
Description=Isolated maintenance qualification
After=postgresql@16-main.service
Wants=postgresql@16-main.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/maintenance-qualification case

[Install]
WantedBy=multi-user.target
UNIT
    systemctl enable maintenance-ci.service >>"$work/apt.log" 2>&1
    exit 0
fi

stage offline-network
[[ $phase == case && $(ls -A /sys/class/net) == lo ]]
stage postgres-admission
systemctl is-active --quiet postgresql@16-main.service
stage readonly-input
for ((i=0; i<20; i++)); do
    [[ ! -b /dev/disk/by-label/MAINT_CI ]] || break
    sleep 1
done
mkdir -p "$work/input"
mount -o ro,nodev,nosuid,noexec /dev/disk/by-label/MAINT_CI "$work/input"
scenario=$(<"$work/input/case")
case "$scenario" in clean|mount-refusal|state-failure|early-failure|late-failure) ;; *) exit 2 ;; esac
phase=$scenario
install -m 0700 "$work/input/guest.sh" "$work/input/guest-session.py" "$work/"
umount "$work/input"
stage protected-session
run_protected_session
