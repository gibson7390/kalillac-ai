#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
export LC_ALL=C
ulimit -c 0

image_url=https://cloud-images.ubuntu.com/releases/noble/release-20261017/ubuntu-24.04-server-cloudimg-amd64.img
image_sha=04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94
archive_sha=c64d0c2a97605a5ab409d4f657ced8a31e5648b0219f1f47181d49415edac096
here=$(cd -- "$(dirname -- "$0")" && pwd)
# Execution budget (seconds). Each case guest gets case_limit: about 85 s of
# software-emulated boot, the in-guest driver session (480 s, guest-session.py)
# and power-off. budget_limit leaves 2 of the job's 70 minutes for checkout and
# teardown; a case that cannot finish inside it is refused and fails the run.
provision_limit=900
case_limit=600
budget_limit=4080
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
materialize("guest.sh", "f358a3f45ead86950323d30278ff091d1b63b89fa4fa3b61718353b20d25c3e8", "MAINT_V3_SCENARIOS")
PY
unset MAINT_V3_PART_1 MAINT_V3_PART_2 MAINT_V3_SCENARIOS
install -m 0700 "$here/guest-session.py" "$work/input/guest-session.py"

free_mib() { df -Pm "$work" | awk 'NR == 2 {print $4}'; }
memory_mib=$(awk '/^MemAvailable:/ {print int($2/1024)}' /proc/meminfo)
disk_mib=$(free_mib)
cpus=$(nproc)
printf 'runner_cpus=%s runner_available_memory_mib=%s runner_available_disk_mib=%s\n' "$cpus" "$memory_mib" "$disk_mib"
((cpus >= 2 && memory_mib >= 6144 && disk_mib >= 10240))
echo 'Installing host QEMU dependencies'
sudo -n timeout --kill-after=5s 120s apt-get update -qq -o APT::Update::Error-Mode=any
sudo -n timeout --kill-after=5s 120s apt-get install -y -qq --no-install-recommends \
    acl cloud-image-utils genisoimage libslirp0 qemu-system-x86 qemu-utils seabios
bios=/usr/share/seabios/bios-256k.bin
[[ -s $bios && -r $bios ]] || { echo 'SeaBIOS firmware is missing or unreadable'; exit 1; }
qemu-system-x86_64 --version | sed -n '1p'
qemu-system-x86_64 -netdev help >"$work/net-backends" 2>&1
grep -Eq '^[[:space:]]*user[[:space:]]*$' "$work/net-backends" || { echo 'QEMU user networking backend is missing'; exit 1; }
echo 'QEMU host dependencies verified: SeaBIOS, raw ISO, QCOW2 and user networking'

kvm_available() {
    if [[ ! -c /dev/kvm ]]; then
        echo 'MAINT_CI DIAG host kvm-device-unavailable'
        return 1
    fi
    if ! sudo -n setfacl -m "u:$(id -u):rw" /dev/kvm; then
        echo 'MAINT_CI DIAG host kvm-access-setup-failed'
        return 1
    fi
    python3 -I - <<'PY'
import fcntl
import os

try:
    with open("/dev/kvm", "rb+", buffering=0) as kvm:
        if fcntl.ioctl(kvm, 0xAE00) != 12:
            raise SystemExit("Unexpected KVM API version")
        os.close(fcntl.ioctl(kvm, 0xAE01, 0))  # KVM_CREATE_VM
except OSError as exc:
    raise SystemExit(f"KVM allocation failed errno={exc.errno}") from None
print("KVM_CREATE_VM_OK")
PY
}

vm_command() {
    local disk=$1 iso=$2 console=$3 network=$4
    vm=(qemu-system-x86_64 -no-user-config -nodefaults -machine pc,dump-guest-core=off
        -accel "$accel" -cpu "$cpu" -smp 2 -m 2048 -bios "$bios"
        -display none -monitor none -no-reboot -boot order=c
        -serial "file:$console"
        -drive "if=virtio,file=$disk,format=qcow2,discard=unmap,detect-zeroes=unmap"
        -drive "if=ide,index=2,media=cdrom,file=$iso,format=raw,readonly=on")
    if [[ $network == provision ]]; then
        vm+=(-netdev user,id=provision-net -device virtio-net-pci,netdev=provision-net,romfile=)
    else
        vm+=(-nic none)
    fi
}

report_qemu() {
    local name=$1 visibility=$2 source="$work/$1.qemu"
    # Only the public Ubuntu image and bootstrap are attached during startup and
    # provision. Publish typed error lines there, with locations scrubbed. With
    # private media attached, emit only fixed categories derived from stderr.
    if [[ $visibility == provision ]]; then
        head -c 4096 "$source" | sed -nE '
            s/[[:cntrl:]]/ /g
            /^(qemu-system-x86_64:|qemu:|QMP:|KVM:|timeout:)/ {
                s@(/[-A-Za-z0-9_.%+]+)+@[path]@g
                s@([0-9]{1,3}\.){3}[0-9]{1,3}@[ip]@g
                s/^(.{220}).*$/\1/
                p
            }' | sed -n '1,6p'
    else
        head -c 4096 "$source" | awk -v stage="$name" '
            /No space left on device/ {disk_full=1}
            /Read-only file system|Permission denied/ {access_error=1}
            /Input\/output error|I\/O error/ {io_error=1}
            /Could not open|Failed to get .*lock|[Ii]mage format/ {block_error=1}
            /Could not load PC BIOS|failed to find romfile/ {firmware_error=1}
            /KVM internal error|KVM_RUN|failed to initialize kvm/ {kvm_error=1}
            /Cannot allocate memory|Out of memory/ {memory_error=1}
            function report(reason) { print "MAINT_CI DIAG " stage " host-" reason }
            END {
                if (disk_full) report("disk-full")
                if (access_error) report("file-access-failed")
                if (io_error) report("disk-io-error")
                if (block_error) report("disk-open-or-format-failed")
                if (firmware_error) report("firmware-load-failed")
                if (kvm_error) report("kvm-execution-error")
                if (memory_error) report("memory-allocation-failed")
            }'
    fi
    if [[ -s $source ]]; then
        printf 'MAINT_CI DIAG %s qemu-stderr-bytes=%s\n' "$name" "$(stat -c %s "$source")"
    fi
}

probe() {
    local name=$1 rc=0
    vm_command "$work/provisioned.qcow2" "$work/provision.iso" "$work/$name.console" provision
    timeout --kill-after=3s 15s python3 -I "$here/qemu-probe.py" "${vm[@]}" >"$work/$name.qemu" 2>&1 || rc=$?
    report_qemu "$name" provision
    printf 'MAINT_CI CHECK %s qmp-startup-exit=%s\n' "$name" "$rc"
    return "$rc"
}

curl -fsSL --connect-timeout 15 --max-time 120 "$image_url" -o "$work/noble.qcow2"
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
cloud-localds --disk-format raw --filesystem iso "$work/provision.iso" "$work/cloud-config" "$work/meta-data"

accel=kvm cpu=host
if ! kvm_available || ! probe kvm; then
    echo 'MAINT_CI DIAG host selecting-software-emulation-at-admission'
    accel=tcg,thread=multi cpu=max
    probe tcg
fi
printf 'QEMU admitted accelerator=%s cpu=%s memory_mib=2048 vcpus=2 machine=pc\n' "$accel" "$cpu"

case_evidence() {
    local name=$1 records=$2 specific step restored=()
    case "$name" in
        clean) specific=encrypted-postgresql-state-and-credential-bind ;;
        mount-refusal) specific=live-mounts-refused-before-changes ;;
        state-failure) specific=app-database-and-edge-unchanged ;;
        early-failure) specific=archived-stale-counts-not-used ;;
        late-failure) specific=rollback-after-published-credential-bind ;;
        *) return 1 ;;
    esac
    # Each rollback case also needs the driver's independent rollback verdict.
    case "$name" in clean|early-failure|late-failure) restored=(original-storage-login-and-edge-restored) ;; esac
    # Prove entry, case-specific work and completion independently of bootstrap.
    for step in tmux-launch-ok worker-started driver-started offline-systemd-ext4-no-swap \
        exact-package installed-utilities production-like-fixture-identity fixture-ready scenario-entered "$specific" \
        "${restored[@]}" scenario-completed driver-exit=0; do
        if [[ $(grep -Fxc "MAINT_CI CHECK $name $step" <<<"$records") != 1 ]]; then
            printf 'MAINT_CI DIAG %s required-evidence-missing %s\n' "$name" "$step"
            return 1
        fi
    done
}

boot() {
    local case_name=$1 disk=$2 iso=$3 limit=$4 network=$5 rc=0 observed=''
    local console="$work/$case_name.console"
    vm_command "$disk" "$iso" "$console" "$network"
    python3 -I "$here/serial-watch.py" "$console" "$work/$case_name.records" "$work/$case_name.qemu" \
        timeout --kill-after=10s "$limit" "${vm[@]}" || rc=$?
    report_qemu "$case_name" "$network"
    if [[ -f $work/$case_name.records ]]; then observed=$(<"$work/$case_name.records"); fi
    printf '%s qemu_exit=%s remaining_disk_mib=%s\n' "$case_name" "$rc" "$(free_mib)"
    if ((rc == 124 || rc == 137)); then
        printf 'MAINT_CI DIAG %s guest-deadline limit-seconds=%s\n' "$case_name" "$limit"
    fi
    if [[ $observed != *'MAINT_CI STAGE '* && $observed != *'MAINT_CI RESULT '* ]]; then
        printf 'MAINT_CI DIAG %s no-guest-bootstrap-status\n' "$case_name"
        if [[ -s $console ]]; then
            tail -c 65536 "$console" | awk -v stage="$case_name" '
                /No bootable device/ {missing_disk=1}
                /Kernel panic/ {panic=1}
                END {
                    if (missing_disk) print "MAINT_CI DIAG " stage " firmware-no-bootable-device"
                    if (panic) print "MAINT_CI DIAG " stage " guest-kernel-panic"
                }'
        fi
    fi
    if [[ $(grep -Fxc "MAINT_CI CHECK $case_name shutdown-requested" <<<"$observed") != 1 ]]; then
        printf 'MAINT_CI DIAG %s guest-shutdown-record-missing-or-duplicate\n' "$case_name"
        return 1
    fi
    if grep -Fq "MAINT_CI RESULT $case_name FAIL " <<<"$observed"; then return 1; fi
    if [[ $(grep -Fxc "MAINT_CI RESULT $case_name PASS" <<<"$observed") != 1 ]]; then
        printf 'MAINT_CI DIAG %s guest-result-record-missing-or-duplicate\n' "$case_name"
        return 1
    fi
    ((rc == 0)) && ! grep -Fxq "MAINT_CI DIAG $case_name poweroff-request-failed" <<<"$observed" || return 1
    if [[ $network == offline ]]; then case_evidence "$case_name" "$observed"; fi
}

# Before the package is attached, permit outbound-only networking for Ubuntu
# dependencies. No guest NIC exists during seeding or any qualification case.
(( $(free_mib) >= 8192 ))
boot provision "$work/provisioned.qcow2" "$work/provision.iso" "$provision_limit" provision
qemu-img check "$work/provisioned.qcow2"

failed=0
for case_name in clean mount-refusal state-failure early-failure late-failure; do
    # Start a case only if its whole deadline, kill grace and evidence fit the budget.
    if ((SECONDS + case_limit + 30 > budget_limit)); then
        printf 'MAINT_CI DIAG %s host-budget-exhausted elapsed-seconds=%s\n' "$case_name" "$SECONDS"
        failed=1
        break
    fi
    (( $(free_mib) >= 4096 ))
    printf '%s\n' "$case_name" >"$work/input/case"
    genisoimage -quiet -R -V MAINT_CI -o "$work/input.iso" "$work/input"
    qemu-img create -q -f qcow2 -F qcow2 -b "$work/provisioned.qcow2" "$work/case.qcow2"
    case_failed=0
    boot "$case_name" "$work/case.qcow2" "$work/input.iso" "$case_limit" offline || case_failed=1
    rm -- "$work/case.qcow2" "$work/input.iso"
    if ((case_failed)); then
        failed=1
        if ! grep -Fsxq "MAINT_CI CHECK $case_name scenario-entered" "$work/$case_name.records"; then
            printf 'MAINT_CI DIAG %s common-startup-failure remaining-scenarios-skipped\n' "$case_name"
            break
        fi
    fi
done
((failed == 0))
printf 'MAINTENANCE_V3_QUALIFICATION_PASS %s\n' "$archive_sha"
