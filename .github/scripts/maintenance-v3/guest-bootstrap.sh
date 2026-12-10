#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C

work=/run/qualification-bootstrap
mkdir -p "$work"
phase=$1
step=admission
finish() {
    local rc=$?
    trap - EXIT
    if ((rc != 0)); then
        printf 'MAINT_CI RESULT %s FAIL %s exit=%s\n' "$phase" "$step" "$rc" >/dev/ttyS0
    elif [[ $phase == provision ]]; then
        printf 'MAINT_CI RESULT provision PASS\n' >/dev/ttyS0
    else
        return
    fi
    sync
    systemctl --no-block poweroff
}
trap finish EXIT
[[ $EUID == 0 && $(ps -p 1 -o comm=) == systemd ]]
systemd-detect-virt --vm --quiet

if [[ $phase == provision ]]; then
    step=dependencies
    export DEBIAN_FRONTEND=noninteractive
    apt-get -o Acquire::Retries=0 update >"$work/apt.log" 2>&1
    apt-get -o Acquire::Retries=0 install -y --no-install-recommends \
        age cryptsetup curl git nginx nftables openssl postgresql-16 python3 rsync tmux >>"$work/apt.log" 2>&1
    step=guest-capacity
    free_mib=$(df -Pm / | awk 'NR == 2 { print $4 }')
    ((free_mib >= 24576))
    printf 'MAINT_CI CHECK provision root-available-mib %s\n' "$free_mib" >/dev/ttyS0
    step=guest-service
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

[[ $phase == case && $(ls -A /sys/class/net) == lo ]]
step=readonly-input
for ((i=0; i<20; i++)); do
    [[ ! -b /dev/disk/by-label/MAINT_CI ]] || break
    sleep 1
done
mkdir -p "$work/input"
mount -o ro,nodev,nosuid,noexec /dev/disk/by-label/MAINT_CI "$work/input"
install -m 0700 "$work/input/guest.sh" "$work/guest.sh"
umount "$work/input"
step=protected-session
tmux -S /root/kalillac-maint.tmux new-session -d -s qualification "$work/guest.sh"
