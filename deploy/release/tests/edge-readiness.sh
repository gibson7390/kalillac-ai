#!/usr/bin/env bash
# edge-readiness.sh <unit> <port> <ca-file> <expected-status> [deadline-seconds]
#
# Bounded readiness gate for the activated fixture's local TLS edge. The edge unit is Type=exec, so
# `systemctl start` returns as soon as nginx is exec'd, before it listens (hosted run 48716408378: the first HTTPS
# request, under a millisecond later, failed with curl exit 7). Ready only when, within the deadline:
#   * the unit is active and its main process is nginx;
#   * the port's only TCP listener is 127.0.0.1:<port>, held by that main process;
#   * one HTTPS request to /api/health, verified against <ca-file> and https only, answers exactly <expected-status>;
#   * the unit is still active on the same main process afterwards.
# The deadline bounds only the wait for the listener. Once this unit listens, its first answer decides. A stopped
# or failed unit, a wildcard or foreign listener, a TLS or transport failure, or any other status refuses at once.
# Output is fixed records only (systemd tokens, numbers, fixed class names): never a path, a body or a journal line.
#   EDGE_READY listener=127.0.0.1:<port> status=<status> waited_ms=<n>
#   EDGE_NOT_READY reason=<reason> [detail]  followed by EDGE_DIAGNOSTIC records; exit 1
set -uo pipefail
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
(($# == 4 || $# == 5)) || exit 2
unit=$1 port=$2 ca=$3 expected=$4 deadline_seconds=${5:-20}
[[ $unit =~ ^[A-Za-z0-9@._-]+\.service$ && $port =~ ^[1-9][0-9]{3,4}$ && $expected =~ ^[1-5][0-9]{2}$ ]] || exit 2
[[ $deadline_seconds =~ ^[1-9][0-9]{0,2}$ && -f $ca && -s $ca ]] || exit 2

now_us() { printf '%s\n' "${EPOCHREALTIME/./}"; }
started=$(now_us)
deadline=$((started + deadline_seconds * 1000000))
token() { [[ $1 =~ ^[A-Za-z0-9_-]{1,32}$ ]] && printf '%s' "$1" || printf unknown; }
prop() { systemctl show -p "$1" --value -- "$unit" 2>/dev/null; }

# listener_state <main pid>: none | ours | foreign (another holder, another address, or more than one socket)
listener_state() {
    local main=$1 lines count
    lines=$(ss -Hltnp "sport = :$port" 2>/dev/null) || { echo foreign; return; }
    [[ -n $lines ]] || { echo none; return; }
    count=$(grep -c '' <<<"$lines")
    if ((count == 1)) && [[ $(awk '{print $4}' <<<"$lines") == "127.0.0.1:$port" && $lines == *"pid=$main,"* ]]; then
        echo ours
    else
        echo foreign
    fi
}

journal_classes() {   # the unit's current invocation, classified into fixed names; nothing of the text is printed
    local invocation text
    invocation=$(prop InvocationID)
    [[ $invocation =~ ^[a-f0-9]{32}$ ]] || return 0
    text=$(journalctl "_SYSTEMD_INVOCATION_ID=$invocation" --no-pager -o cat 2>/dev/null | tail -n 200)
    local -a classes=(
        'address_in_use:bind\(\) to .* failed \(98'
        'bind_permission_denied:bind\(\) to .* failed \(13'
        'certificate_key_load_failed:cannot load certificate key'
        'certificate_load_failed:cannot load certificate "'
        'edge_user_unknown:getpwnam\(.*\) failed|getgrnam\(.*\) failed'
        'configuration_invalid:\[emerg\]'
        'exec_failed:Failed to execute|status=203/EXEC'
    )
    local entry
    for entry in "${classes[@]}"; do
        if grep -Eq -- "${entry#*:}" <<<"$text"; then printf 'EDGE_DIAGNOSTIC journal=%s\n' "${entry%%:*}"; fi
    done
}

not_ready() {   # not_ready <reason> [detail]
    local main
    printf 'EDGE_NOT_READY reason=%s%s\n' "$1" "${2:+ $2}"
    main=$(prop MainPID)
    [[ $main =~ ^[0-9]+$ ]] || main=0
    printf 'EDGE_DIAGNOSTIC unit active=%s sub=%s result=%s exec_main_status=%s main_pid_running=%s\n' \
        "$(token "$(prop ActiveState)")" "$(token "$(prop SubState)")" "$(token "$(prop Result)")" \
        "$(token "$(prop ExecMainStatus)")" "$( ((main > 0)) && [[ -d /proc/$main ]] && echo yes || echo no)"
    printf 'EDGE_DIAGNOSTIC listener=%s waited_ms=%d\n' "$(listener_state "$main")" $((($(now_us) - started) / 1000))
    journal_classes
    exit 1
}

main=0
while :; do
    state=$(prop ActiveState)
    case $state in
        active) ;;
        activating|reloading) state=waiting ;;
        *) not_ready unit_stopped ;;
    esac
    if [[ $state == active ]]; then
        main=$(prop MainPID)
        [[ $main =~ ^[1-9][0-9]*$ ]] || not_ready no_main_process
        case $(listener_state "$main") in
            ours)
                [[ $(basename -- "$(readlink -f "/proc/$main/exe")") == nginx ]] || not_ready listener_not_nginx
                break ;;
            foreign) not_ready foreign_listener ;;
        esac
    fi
    (($(now_us) < deadline)) || not_ready listener_timeout
    sleep 0.05   # spacing between the bounded checks above; readiness itself is never assumed from time
done

code=$(curl -s --proto '=https' --max-time 5 --cacert "$ca" -o /dev/null -w '%{http_code}' \
    "https://127.0.0.1:$port/api/health" 2>/dev/null)
rc=$?
((rc == 0)) || not_ready https_failed "curl_exit=$rc"
[[ $code =~ ^[0-9]{3}$ ]] || not_ready https_failed curl_exit=0
[[ $code == "$expected" ]] || not_ready unexpected_status "status=$code"
[[ $(prop ActiveState) == active && $(prop MainPID) == "$main" ]] || not_ready unit_changed_during_check
printf 'EDGE_READY listener=127.0.0.1:%s status=%s waited_ms=%d\n' "$port" "$code" $((($(now_us) - started) / 1000))
