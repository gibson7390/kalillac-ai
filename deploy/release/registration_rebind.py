#!/usr/bin/env python3
"""registration_rebind.py: carry ACTIVE registration V2 onto an authorized, qualified disaster-recovery target.

    restore-handoff.sh only, as root with the system interpreter; the restored receipt as JSON on stdin:
    registration_rebind.py <check|apply> --protected-dir D --authorization A --operator-signers S --point P \
        --target-identity SYSID:OID --database N --endpoint HOST:PORT --deployment-id ID --role ROLE

Registration's activation evidence binds the database name and endpoint it was activated on; recovery restores into
an isolated kalillac_dr_* database on another port (deploy/recovery's guard). The release accepts that only through
<activation>.rebind.json (kalillac_accounts.registration_startup._rebind_shape). This tool writes it, and only when:

  * the recovery operator signed an authorization for exactly this point, qualified target ("<system identifier>:
    <database oid>", restorecheck's target_identity), database, endpoint, deployment, activation and evidence digest
    (`ssh-keygen -Y sign -n kalillac-registration-rebind`, principal kalillac-recovery-operator, verified against
    --operator-signers with the system ssh-keygen). Its format, one line each, in this order:
        kalillac-registration-rebind v1
        point=<32 hex>  target=<sysid:oid>  database=<name>  endpoint=<host:port>  deployment=<id>
        activation_id=<uuid>  evidence_sha256=<64 hex>
  * the restored receipt is active and is the protected activation's (ids, deployment, digest, count), the evidence
    matches its digest, and the JSON credential belongs to this role, instance and deployment;
  * the target differs from the activated identity (nothing to rebind otherwise).

The activation, evidence, keyring, credential and the database are never written. `apply` writes the rebind once
(no-clobber, root:<the activation file's group> 0440); a rerun after an interrupted handoff accepts the identical file
and refuses any other (replay, another target or authorization). Prints REGISTRATION_REBIND_READY (check),
REGISTRATION_REBIND_WRITTEN or REGISTRATION_REBIND_PRESENT (apply), or REFUSED: <reason> (exit 2).
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

FILES = {"keyring": "registration-keyring.json", "activation": "registration-activation.json",
         "evidence": "registration-activation.json.evidence.json", "credential": "registration-credential.json"}
REBIND_NAME = FILES["activation"] + ".rebind.json"
LIMITS = {"keyring": 16384, "activation": 8192, "evidence": 65536, "credential": 8192}
ACTIVATION_KEYS = {"format_version", "policy_version", "database_instance_id", "activation_id", "cutover_id",
                   "deployment_id", "schema_revision", "evidence_sha256", "inventory_at", "activated_at",
                   "legacy_unverified_count"}
EVIDENCE_KEYS = {"query_text", "query_sha256", "aggregates", "database_identity", "schema_revision", "inventory_at",
                 "cutover_id", "deployment_id", "writer_exclusion"}
CREDENTIAL_KEYS = {"format_version", "role", "database_instance_id", "deployment_id", "password"}
ROW_KEYS = ("database_instance_id", "activation_id", "cutover_id", "deployment_id", "evidence_sha256",
            "legacy_unverified_count")
PURPOSE = "kalillac-registration-recovery-rebind"          # registration_startup.REBIND_PURPOSE
NAMESPACE, PRINCIPAL = "kalillac-registration-rebind", "kalillac-recovery-operator"
HEADER = "kalillac-registration-rebind v1"
AUTH_FIELDS = ("point", "target", "database", "endpoint", "deployment", "activation_id", "evidence_sha256")
PATTERNS = {"point": r"[0-9a-f]{32}", "target": r"[0-9]{1,20}:[0-9]{1,10}", "database": r"[a-z_][a-z0-9_]{0,62}",
            "endpoint": r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}:[0-9]{1,5}", "deployment": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
            "activation_id": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            "evidence_sha256": r"[0-9a-f]{64}", "role": r"[a-z_][a-z0-9_]{0,62}"}
TOOL_PATH = os.defpath      # ssh-keygen from the system default path, never the caller's PATH


class Refused(Exception):
    pass


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def strict(raw: bytes, what: str):
    def no_duplicates(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise Refused(f"{what} has a duplicate key")
        return dict(pairs)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)
    except (UnicodeError, ValueError):
        raise Refused(f"{what} is not valid JSON") from None


def read_file(path: Path, limit: int, owner_checked: bool) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Refused(f"{path.name} is missing") from None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= limit:
        raise Refused(f"{path.name} is not a bounded single-link regular file")
    if owner_checked and (st.st_uid != 0 or st.st_mode & 0o022):
        raise Refused(f"{path.name} is not root-owned or is writable by others")
    return path.read_bytes()


def ssh_verify(data: bytes, signature: Path, signers: Path) -> bool:
    tool = shutil.which("ssh-keygen", path=TOOL_PATH)
    if not tool:
        raise Refused("ssh-keygen is not available")
    try:
        done = subprocess.run([tool, "-Y", "verify", "-f", str(signers), "-I", PRINCIPAL, "-n", NAMESPACE,
                               "-s", str(signature)], input=data, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        raise Refused("ssh-keygen could not run") from None
    return done.returncode == 0


def authorization(path: Path, signers: Path, owner_checked: bool, verify=ssh_verify) -> dict:
    raw = read_file(path, 4096, owner_checked)
    signature = Path(str(path) + ".sig")
    read_file(signature, 16384, owner_checked)
    read_file(signers, 65536, owner_checked)
    if not verify(raw, signature, signers):
        raise Refused("the rebind authorization is not signed by the recovery operator")
    try:
        lines = raw.decode("ascii").split("\n")
    except UnicodeError:
        raise Refused("the rebind authorization is not ASCII") from None
    if lines[-1:] != [""] or lines[0] != HEADER or len(lines) != len(AUTH_FIELDS) + 2:
        raise Refused("the rebind authorization is not a kalillac-registration-rebind v1 document")
    values = {}
    for field, line in zip(AUTH_FIELDS, lines[1:-1]):
        key, sep, value = line.partition("=")
        if key != field or not sep or not re.fullmatch(PATTERNS[field], value):
            raise Refused(f"the rebind authorization's {field} line is malformed")
        values[field] = value
    values["sha256"] = hashlib.sha256(raw).hexdigest()
    return values


def plan(o, row, owner_checked=True, verify=ssh_verify) -> bytes:
    """Every check, nothing written; returns the exact rebind document's bytes."""
    for key in ("point", "database", "endpoint", "role"):
        if not re.fullmatch(PATTERNS[key], getattr(o, key)):
            raise Refused(f"invalid --{key}")
    if not re.fullmatch(PATTERNS["target"], o.target_identity) or not re.fullmatch(PATTERNS["deployment"],
                                                                                    o.deployment_id):
        raise Refused("invalid --target-identity or --deployment-id")
    if not isinstance(row, dict) or row.get("state") != "active_zero_legacy" or not set(ROW_KEYS) <= set(row):
        raise Refused("the restored receipt is not an active registration: nothing may be rebound")
    d = Path(o.protected_dir)
    docs = {k: strict(read_file(d / FILES[k], LIMITS[k], owner_checked), FILES[k])
            for k in ("activation", "evidence", "credential")}
    read_file(d / FILES["keyring"], LIMITS["keyring"], owner_checked)
    activation, evidence, credential = docs["activation"], docs["evidence"], docs["credential"]
    if not isinstance(activation, dict) or set(activation) != ACTIVATION_KEYS:
        raise Refused("the activation file is not a registration activation")
    if not isinstance(evidence, dict) or set(evidence) != EVIDENCE_KEYS:
        raise Refused("the evidence file is not activation evidence")
    if hashlib.sha256(canonical(evidence)).hexdigest() != activation["evidence_sha256"]:
        raise Refused("the evidence does not match the activation's digest")
    for key in ROW_KEYS:
        if str(row[key]) != str(activation[key]):
            raise Refused(f"the restored receipt's {key} is not the protected activation's")
    if activation["deployment_id"] != o.deployment_id:
        raise Refused("the activation belongs to another deployment")
    if not isinstance(credential, dict) or set(credential) != CREDENTIAL_KEYS or credential["role"] != o.role \
            or credential["database_instance_id"] != activation["database_instance_id"] \
            or credential["deployment_id"] != o.deployment_id:
        raise Refused("the registration credential belongs to another role, instance or deployment")
    identity = evidence["database_identity"]
    if not isinstance(identity, dict) or identity.get("database_instance_id") != activation["database_instance_id"]:
        raise Refused("the evidence names another database instance")
    source = {"database_name": identity.get("database_name"), "endpoint_identity": identity.get("endpoint_identity")}
    if (source["database_name"], source["endpoint_identity"]) == (o.database, o.endpoint):
        raise Refused("the target is the activated database itself: there is nothing to rebind")
    auth = authorization(Path(o.authorization), Path(o.operator_signers), owner_checked, verify)
    expected = {"point": o.point, "target": o.target_identity, "database": o.database, "endpoint": o.endpoint,
                "deployment": o.deployment_id, "activation_id": activation["activation_id"],
                "evidence_sha256": activation["evidence_sha256"]}
    for field, value in expected.items():
        if auth[field] != value:
            raise Refused(f"the rebind authorization names another {field}")
    rebind = {"format_version": 1, "purpose": PURPOSE,
              **{k: activation[k] for k in ("activation_id", "cutover_id", "database_instance_id", "deployment_id",
                                            "evidence_sha256")},
              "recovery_point": o.point, "source": source,
              "target": {"database_name": o.database, "endpoint_identity": o.endpoint,
                         "target_identity": o.target_identity},
              "authorization_sha256": auth["sha256"]}
    return canonical(rebind)


def apply(o, row, owner_checked=True, verify=ssh_verify) -> str:
    raw = plan(o, row, owner_checked, verify)
    d = Path(o.protected_dir)
    final = d / REBIND_NAME
    if os.path.lexists(final):
        if read_file(final, 8192, owner_checked) != raw:
            raise Refused("a different rebind is already in place (another target, point or authorization)")
        return "REGISTRATION_REBIND_PRESENT"
    ref = os.lstat(d / FILES["activation"])
    temporary = d / (REBIND_NAME + ".kalillac-new")
    if os.path.lexists(temporary):
        os.unlink(temporary)                         # a write interrupted before its link: never read by anyone
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, raw)
        if owner_checked:
            os.fchown(fd, 0, ref.st_gid)
        os.fchmod(fd, 0o440) if hasattr(os, "fchmod") else os.chmod(temporary, 0o440)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(temporary, final)                    # no-clobber: fails if another writer got there first
    finally:
        os.unlink(temporary)
    if hasattr(os, "O_DIRECTORY"):
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    if read_file(final, 8192, owner_checked) != raw:
        raise Refused("the written rebind does not read back")
    return "REGISTRATION_REBIND_WRITTEN"


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("check", "apply"))
    for flag in ("protected-dir", "authorization", "operator-signers", "point", "target-identity", "database",
                 "endpoint", "deployment-id", "role"):
        parser.add_argument("--" + flag, required=True)
    o = parser.parse_args(argv)
    try:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise Refused("run as root on the recovery host, by restore-handoff.sh")
        for path in (o.protected_dir, o.authorization, o.operator_signers):
            if not path.startswith("/") or ".." in path.split("/"):
                raise Refused("paths must be absolute")
        row = strict(sys.stdin.buffer.read(4096), "the restored receipt")
        if o.mode == "check":
            plan(o, row)
            print("REGISTRATION_REBIND_READY")
        else:
            print(apply(o, row))
        return 0
    except Refused as error:
        print(f"REFUSED: {error}")
        return 2
    except Exception as error:   # never a traceback that could carry a value
        print(f"FAILED: {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
