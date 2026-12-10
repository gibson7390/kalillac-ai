#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
export LC_ALL=C

image_url=https://cloud-images.ubuntu.com/releases/noble/release-20261017/ubuntu-24.04-server-cloudimg-amd64.img
image_sha=04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94
archive_sha=6ee90ebf3dc20cf93d532a924cd4bb5e122fb0f3840f58392ff0092bb95c177f
here=$(cd -- "$(dirname -- "$0")" && pwd)
[[ $(git rev-parse HEAD) == "$GITHUB_SHA" ]]
work=$(mktemp -d "${RUNNER_TEMP:?}/maintenance-v3.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

# Materialize pinned inputs from the restricted environment, then clear secret
# variables before installing software or starting either kind of guest.
install -d "$work/input"
python3 -I - "$work/input" "$archive_sha" <<'PY'
import base64
import hashlib
import os
from pathlib import Path
import sys

def materialize(filename, digest, *keys):
    try:
        content = base64.b64decode("".join(os.environ[key] for key in keys), validate=True)
    except (KeyError, ValueError):
        raise SystemExit(f"Missing or invalid protected input for {filename}.")
    if hashlib.sha256(content).hexdigest() != digest:
        raise SystemExit(f"SHA-256 mismatch for {filename}.")
    (Path(sys.argv[1]) / filename).write_bytes(content)


materialize("archive.tar.gz", sys.argv[2], "MAINT_V3_PART_1", "MAINT_V3_PART_2")
materialize("guest.sh", "d124a0ebd5863208ffdffce8911041d1d3ff8dd3eb17b982ba15b224717987c4", "MAINT_V3_SCENARIOS")
PY
unset MAINT_V3_PART_1 MAINT_V3_PART_2 MAINT_V3_SCENARIOS

free_mib() { df -Pm "$work" | awk 'NR == 2 {print $4}'; }
memory_mib=$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo)
disk_mib=$(free_mib)
cpus=$(nproc)
printf 'runner_cpus=%s runner_available_memory_mib=%s runner_available_disk_mib=%s\n' "$cpus" "$memory_mib" "$disk_mib"
((cpus >= 2 && memory_mib >= 6144 && disk_mib >= 10240))
test -c /dev/kvm || { echo 'KVM device unavailable on this runner'; exit 1; }
sudo -n apt-get update -qq
sudo -n apt-get install -y -qq --no-install-recommends acl cloud-image-utils genisoimage qemu-system-x86 qemu-utils
sudo -n setfacl -m "u:$(id -u):rw" /dev/kvm
python3 -I - <<'PY'
import fcntl
import os
with open("/dev/kvm", "rb+", buffering=0) as kvm:
    assert fcntl.ioctl(kvm, 0xAE00) == 12, "Unexpected KVM API version"
    os.close(fcntl.ioctl(kvm, 0xAE01, 0))  # KVM_CREATE_VM
print("KVM_CREATE_VM_OK")
PY
qemu-system-x86_64 --version | sed -n '1p'

curl -fsSL --connect-timeout 15 --max-time 180 "$image_url" -o "$work/noble.qcow2"
printf '%s  %s\n' "$image_sha" "$work/noble.qcow2" | sha256sum -c -
qemu-img create -q -f qcow2 -F qcow2 -b "$work/noble.qcow2" "$work/provisioned.qcow2" 36G

python3 -I - "$here/guest-bootstrap.sh" "$work/cloud-config" <<'PY'
import json
from pathlib import Path
import sys

source, target = map(Path, sys.argv[1:])
config = {
    "hostname": "kalillac-maint-fixture",
    "manage_etc_hosts": True,
    "users": [],
    "ssh_pwauth": False,
    "disable_root": True,
    "write_files": [{
        "path": "/usr/local/sbin/maintenance-qualification",
        "permissions": "0700",
        "content": source.read_text(),
    }],
    "runcmd": [["/usr/local/sbin/maintenance-qualification", "provision"]],
}
target.write_text("#cloud-config\n" + json.dumps(config) + "\n")
PY
printf 'instance-id: maintenance-qualification-v3\n' >"$work/meta-data"
cloud-localds "$work/provision.iso" "$work/cloud-config" "$work/meta-data"

boot() {
    local case_name=$1 disk=$2 iso=$3 limit=$4 rc=0
    shift 4
    local console="$work/$case_name.console"
    timeout --kill-after=10s "$limit" qemu-system-x86_64 \
        -accel kvm -cpu host -smp 2 -m 2048 -display none -monitor none -no-reboot -boot c \
        -serial "file:$console" \
        -drive "if=virtio,file=$disk,format=qcow2,discard=unmap,detect-zeroes=unmap" \
        -drive "media=cdrom,file=$iso,format=raw,readonly=on" \
        "$@" >"$work/$case_name.qemu" 2>&1 || rc=$?
    # The VM console and QEMU diagnostics are private scratch. Only the guest's
    # structured, bounded evidence lines enter the public workflow log.
    if [[ -f $console ]]; then
        tr -d '\r' <"$console" | sed -nE '/^MAINT_CI (CHECK|RESULT|TOOL) [a-zA-Z0-9 ._:+~=-]{1,150}$/p'
    fi
    printf '%s qemu_exit=%s remaining_disk_mib=%s\n' "$case_name" "$rc" "$(free_mib)"
    ((rc == 0)) && [[ -f $console ]] &&
        [[ $(tr -d '\r' <"$console" | grep -Fxc "MAINT_CI RESULT $case_name PASS") == 1 ]]
}

# Before the package is attached, permit outbound-only networking for Ubuntu
# dependencies. No guest NIC exists during seeding or any qualification case.
(( $(free_mib) >= 8192 ))
boot provision "$work/provisioned.qcow2" "$work/provision.iso" 720 \
    -nic user,model=virtio-net-pci
qemu-img check "$work/provisioned.qcow2"

failed=0
for case_name in clean mount-refusal state-failure early-failure late-failure; do
    (( $(free_mib) >= 4096 ))
    printf '%s\n' "$case_name" >"$work/input/case"
    genisoimage -quiet -R -V MAINT_CI -o "$work/input.iso" "$work/input"
    qemu-img create -q -f qcow2 -F qcow2 -b "$work/provisioned.qcow2" "$work/case.qcow2"
    if ! boot "$case_name" "$work/case.qcow2" "$work/input.iso" 330 -nic none; then failed=1; fi
    rm -- "$work/case.qcow2" "$work/input.iso"
done
((failed == 0))
printf 'MAINTENANCE_V3_QUALIFICATION_PASS %s\n' "$archive_sha"
