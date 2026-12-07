"""Kalillac disaster recovery. All mutation paths require an exact dry-run authorization."""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

import archive
import database
from guard import (
    HEX, IDENT, IDENTITY_FILE, LABEL, MAX_METADATA, POINT, REVISION, SHA, Refused, authorized, canonical,
    decode, detached, directory, encode, fields, file_record, fsync_dir, match, open_regular, read_json,
    reject_nested_mounts, require, sha256, target_identity, write_new,
)

CONFIG_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
KEY_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}/[a-zA-Z0-9_.-]{1,64}")
REQUIRED_CONFIG = {"KALILLAC_DEPLOYMENT_ID", "KALILLAC_DB_NAME", "KALILLAC_FILES_ROOT"}


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def instant(value):
    try:
        require(type(value) is str, "invalid_timestamp")
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Refused("invalid_timestamp") from None


def protected_file(path, *roots, secret=False):
    path = canonical(path)
    directory(path.parent, private=secret)
    for root in roots:
        detached(path, root)
    with open_regular(path, private=secret):
        pass
    return path


def _git(checkout, *arguments):
    git = shutil.which("git", path=os.defpath)
    require(git, "required_tool_missing")
    result = subprocess.run([git, "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(checkout), *arguments],
                            env=archive.clean_environment(),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=30)
    require(result.returncode == 0, "application_checkout_unverified")
    return result.stdout.decode("utf-8").strip()


def application(checkout, expected_sha, expected_revision):
    checkout = directory(checkout, private=False)
    require(_git(checkout, "rev-parse", "--show-toplevel") == str(checkout)
            and _git(checkout, "rev-parse", "HEAD") == match(SHA, expected_sha)
            and _git(checkout, "status", "--porcelain", "--untracked-files=no") == "",
            "application_commit_mismatch")
    revisions, parents = set(), set()
    for path in (checkout / "candidate/migrations/versions").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for name in node.targets:
                    if isinstance(name, ast.Name) and name.id in ("revision", "down_revision"):
                        values[name.id] = ast.literal_eval(node.value)
        if "revision" in values:
            revisions.add(values["revision"])
            parent = values["down_revision"]
            parents.update(parent if isinstance(parent, tuple) else [parent])
    require(revisions - parents == {match(REVISION, expected_revision)}, "application_schema_mismatch")


def custody(file, *roots):
    """Read private, out-of-band key material and retain only a digest inside inventory.age."""
    if file is None:
        return {}
    definitions = read_json(protected_file(file, *roots, secret=True), private=True)
    require(type(definitions) is list and len(definitions) <= 100, "invalid_custody_inventory")
    result = {}
    for entry in definitions:
        fields(entry, "purpose version path")
        name = match(LABEL, entry["purpose"]) + "/" + match(archive.KEY_VERSION, entry["version"])
        require(name not in result, "duplicate_key_version")
        path = protected_file(entry["path"], *roots, secret=True)
        with open_regular(path, private=True) as stream:
            info = os.fstat(stream.fileno())
            require(0 < info.st_size <= MAX_METADATA, "invalid_custody_file_size")
            result[name] = sha256(stream)
            require(file_record(path)["sha256"] == result[name], "custody_key_changed")
    return result


def _configuration(names):
    require(type(names) is list and all(type(n) is str and CONFIG_NAME.fullmatch(n) for n in names)
            and REQUIRED_CONFIG <= set(names) and len(names) == len(set(names)), "invalid_configuration_inventory")
    return sorted(names)


def _scope(features):
    fields(features, "governed_spaces encrypted_content")
    require(type(features["governed_spaces"]) is bool and features["encrypted_content"] is False,
            "content_encryption_requires_separate_recovery")


def source_profile(path):
    profile = read_json(protected_file(path, secret=True), private=True)
    fields(profile, "deployment source_sha revision pg socket database user port system_id files files_device "
                    "files_inode activation application maintenance_id configuration required_keys features")
    match(LABEL, profile["deployment"])
    for name in ("files_device", "files_inode"):
        require(type(profile[name]) is int and profile[name] >= 0, "invalid_file_store_identity")
    if profile["activation"] is not None:
        match(re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"), profile["activation"],
              "invalid_database_activation")
    match(POINT, profile["maintenance_id"])
    _configuration(profile["configuration"])
    _scope(profile["features"])
    keys = profile["required_keys"]
    require(type(keys) is list and all(type(k) is str and KEY_ID.fullmatch(k) for k in keys)
        and len(keys) == len(set(keys)), "invalid_required_keys")
    return profile


def _op(name, value):
    return name + ":" + hashlib.sha256(encode(value)).hexdigest()


def _operation(args, value):
    token = _op(args.action, value)
    if args.apply:
        authorized(args.authorize, token)
    else:
        emit("dry_run", operation=args.action, authorization=token)
    return args.apply


def _checksum_marker(point, manifest_sha):
    with open_regular(point / archive.COMPLETE) as marker:
        fingerprint = marker.read(66)
    require(fingerprint == (manifest_sha + "\n").encode("ascii"), "missing_or_invalid_completion_evidence")


def _open_point(root, point_id, signer):
    point = directory(root / match(POINT, point_id))
    signer = protected_file(signer, root)
    reject_nested_mounts(point)
    with open_regular(point / archive.MANIFEST) as stream:
        raw = stream.read(MAX_METADATA + 1)
    manifest = decode(raw)
    digest = hashlib.sha256(raw).hexdigest()
    instant(manifest.get("created_at") if type(manifest) is dict else None)
    _checksum_marker(point, digest)
    archive.verify_signature(raw, point / archive.SIGNATURE, signer)
    archive.check_artifacts(point, manifest)
    return point, manifest, digest


def create(args):
    profile = source_profile(args.source)
    destination = directory(args.destination)
    files = directory(profile["files"], private=False)
    info = files.stat()
    require((info.st_dev, info.st_ino) == (profile["files_device"], profile["files_inode"]),
            "wrong_file_store_identity")
    socket, pg = database.endpoint(profile)
    detached(destination, files, pg, socket)
    reject_nested_mounts(files)
    recipients = protected_file(args.recipients, destination, files, pg, socket)
    signing_key = protected_file(args.signing_key, destination, files, pg, socket, secret=True)
    signer = protected_file(args.allowed_signers, destination, files, pg, socket)
    protected_file(args.source, destination, files, pg, socket, secret=True)
    point_id = match(POINT, args.point)
    point = destination / point_id
    require(not os.path.lexists(point), "point_already_exists")
    keys = custody(args.custody, destination, files, pg, socket)
    require(set(keys) == set(profile["required_keys"]), "required_key_versions_missing")
    application(profile["application"], profile["source_sha"], profile["revision"])
    decision = {"profile": profile, "destination": str(destination), "point": point_id,
                "recipients": file_record(recipients)["sha256"], "signer": file_record(signer)["sha256"],
                "signing_key": str(signing_key), "key_versions": sorted(keys)}
    if not _operation(args, decision):
        return
    require(bool(os.statvfs(files).f_flag & os.ST_RDONLY), "file_store_snapshot_must_be_read_only")
    point.mkdir(mode=0o700)
    fsync_dir(destination)
    try:
        with database.source_snapshot(profile) as (connection, endpoint, major, snapshot, info):
            require(info["revision"] == profile["revision"], "source_schema_mismatch")
            require(info["activation"] == profile["activation"], "wrong_database_activation")
            require(info["extensions"].keys() == {"plpgsql"}, "unsupported_source_extension")
            require(connection.execute("SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.pg_prepared_xacts "
                                       "WHERE database = current_database())").fetchone()[0],
                    "prepared_database_writer_present")
            with archive.encrypted(point / "database.age", recipients) as output:
                database.dump(profile, endpoint, snapshot, output)
            with archive.encrypted(point / "files.age", recipients) as output:
                file_info = archive.create_files(files, output)
            private = {"format": 1, "point": point_id, "source_sha": profile["source_sha"],
                       "deployment": profile["deployment"], "source_system_id": profile["system_id"],
                       "source_database": profile["database"], "maintenance_id": profile["maintenance_id"],
                       "postgres_major": major, "database": info, "files": file_info,
                       "configuration": _configuration(profile["configuration"]), "keys": keys,
                       "features": profile["features"], "roles": sorted(database.roles(connection))}
            with archive.encrypted(point / "inventory.age", recipients) as output:
                output.write(encode(private))
        public = {"format": 1, "point": point_id, "created_at": timestamp(),
                  "artifacts": {name: file_record(point / name) for name in archive.ARTIFACTS}}
        manifest = point / archive.MANIFEST
        write_new(manifest, encode(public))
        archive.sign(manifest, signing_key)
        archive.verify_signature(encode(public), point / archive.SIGNATURE, signer)
        with open_regular(point / archive.SIGNATURE) as signature:
            os.fsync(signature.fileno())
        write_new(point / archive.COMPLETE, (file_record(manifest)["sha256"] + "\n").encode("ascii"))
    except (Exception, KeyboardInterrupt):
        # Preserve all incomplete output for diagnosis. Absence of COMPLETE prevents use.
        emit("incomplete_backup", point=point_id)
        raise
    emit("backup_created", point=point_id, revision=private["database"]["revision"], source_sha=private["source_sha"])


def _private_inventory(point, identity, point_id):
    value = archive.inventory(point / "inventory.age", identity)
    fields(value, "format point source_sha deployment source_system_id source_database maintenance_id "
                  "postgres_major database files configuration keys features roles")
    require(type(value["format"]) is int and value["format"] == 1 and value["point"] == point_id,
            "mismatched_recovery_point")
    match(SHA, value["source_sha"])
    match(POINT, value["maintenance_id"])
    match(IDENT, value["source_database"])
    match(re.compile(r"[1-9][0-9]{0,19}"), value["source_system_id"], "invalid_cluster_identity")
    fields(value["database"], "revision activation extensions tables")
    match(REVISION, value["database"]["revision"])
    require(type(value["database"]["extensions"]) is dict and value["database"]["extensions"].keys() == {"plpgsql"},
            "unsupported_source_extension")
    fields(value["files"], "bytes files tree_sha256")
    for name in ("bytes", "files"):
        require(type(value["files"][name]) is int and value["files"][name] >= 0, "invalid_file_inventory")
    match(HEX, value["files"]["tree_sha256"])
    _configuration(value["configuration"])
    _scope(value["features"])
    require(type(value["keys"]) is dict and all(KEY_ID.fullmatch(k) and type(d) is str and HEX.fullmatch(d)
                                                 for k, d in value["keys"].items())
            and type(value["roles"]) is list and all(type(r) is str for r in value["roles"])
            and type(value["database"]["tables"]) is list
            and all(type(t) is str for t in value["database"]["tables"])
            and type(value["postgres_major"]) is int and value["postgres_major"] == database.POSTGRES_MAJOR,
            "invalid_private_inventory")
    return value


def _verify_contents(point, identity, key_file, *protected, point_id=None):
    identity = protected_file(identity, point.parent, *protected, secret=True)
    private = _private_inventory(point, identity, point_id or point.name)
    keys = custody(key_file, point.parent, *protected)
    require(all(keys.get(name) == digest for name, digest in private["keys"].items()), "required_key_missing_or_wrong")
    with archive.decrypted(point / "database.age", identity) as stream:
        require(stream.read(5) == b"PGDMP", "invalid_database_archive")
    with archive.decrypted(point / "files.age", identity) as stream:
        archive.read_files(stream, private["files"])
    return private, identity


def inspect(args):
    root = directory(args.collection)
    point, manifest, _ = _open_point(root, args.point, args.allowed_signers)
    details = {"point": point.name, "created_at": manifest["created_at"]}
    if args.identity is not None:
        private, _ = _verify_contents(point, args.identity, args.custody)
        details.update(source_sha=private["source_sha"], revision=private["database"]["revision"],
                       configuration=private["configuration"], key_versions=sorted(private["keys"]),
                       postgres_major=private["postgres_major"], file_entries=private["files"]["files"],
                       # The deployment the point was taken from, as create verified it against the live
                       # connection: callers bind the point to the cluster, database and fence they hold.
                       source_system_id=private["source_system_id"], source_database=private["source_database"],
                       deployment=private["deployment"], maintenance_id=private["maintenance_id"],
                       activation=private["database"]["activation"])
    emit("contents_verified" if args.identity else "ciphertext_verified", **details)


def register_target(args):
    root = directory(args.target)
    target_id = match(POINT, args.target_id)
    identity = root / IDENTITY_FILE
    require(not os.path.lexists(identity), "target_identity_exists")
    info = root.stat()
    config = {"format": 1, "purpose": "isolated-rehearsal", "id": target_id,
              "device": info.st_dev, "inode": info.st_ino, "database": "kalillac_dr_" + target_id[:16],
              "port": args.port, "user": args.user, "system_id": args.system_id}
    require(not any("preview" in part.lower() or "local-staging" in part.lower() or
                    "production" in part.lower() for part in root.parts), "protected_target")
    require({p.name for p in root.iterdir()} == {"pg", "socket"}, "target_layout_not_fresh")
    reject_nested_mounts(root)
    database.endpoint(config, root)
    if not _operation(args, {"root": str(root), "identity": config}):
        return
    connection, _, _ = database.connect(config, root)
    with connection:
        database.fresh(connection, {"extensions": database.addons(connection)})
    write_new(identity, encode(config))
    emit("target_registered", target=target_id)


def _copy_verified(source, destination, expected):
    # Recovery restores only from its private ciphertext copy. Source replacement between a prior
    # verification and this read cannot substitute unverified content.
    with open_regular(source) as reader, destination.open("xb") as writer:
        remaining = expected["bytes"]
        while remaining:
            block = reader.read(min(1024 * 1024, remaining))
            require(block, "artifact_integrity_failed")
            writer.write(block)
            remaining -= len(block)
        require(not reader.read(1), "artifact_integrity_failed")
        writer.flush()
        os.fsync(writer.fileno())
    require(file_record(destination) == expected, "artifact_integrity_failed")


def restore(args):
    root = directory(args.collection)
    target = directory(args.target)
    detached(root, target)
    config = target_identity(target, args.target_id)
    reject_nested_mounts(target)
    require({p.name for p in target.iterdir()} == {"pg", "socket", IDENTITY_FILE}, "target_layout_not_fresh")
    point, manifest, manifest_sha = _open_point(root, args.point, args.allowed_signers)
    private, identity = _verify_contents(point, args.identity, args.custody, target)
    require(config["system_id"] != private["source_system_id"]
            and config["database"] != private["source_database"], "source_is_restore_target")
    application(args.application, private["source_sha"], private["database"]["revision"])
    decision = {"target": config, "root": str(target), "point": point.name,
                "manifest": manifest_sha, "application": private["source_sha"]}
    if not _operation(args, decision):
        return
    connection, socket, major = database.connect(config, target)
    state = target / "restore"
    with connection:
        require(major == private["postgres_major"], "postgres_major_mismatch")
        database.fresh(connection, private["database"])
        require(set(private["roles"]) <= database.roles(connection), "required_database_roles_missing")
        connection.commit()
        # The dedicated target is single-use even if a process dies before writing its first receipt.
        state.mkdir(mode=0o700)
        fsync_dir(target)
        write_new(state / "started.json", encode({"status": "incomplete", "target": config["id"], "point": point.name}))
        try:
            verified = state / "verified-input"
            verified.mkdir(mode=0o700)
            for name in archive.ARTIFACTS:
                _copy_verified(point / name, verified / name, manifest["artifacts"][name])
            fsync_dir(verified)
            private, _ = _verify_contents(verified, identity, args.custody, target, root, point_id=point.name)
            files = state / "files"
            files.mkdir(mode=0o700)
            with archive.decrypted(verified / "files.age", identity) as stream:
                archive.read_files(stream, private["files"], files)
            # Check the target again immediately before applying the database archive.
            database.fresh(connection, private["database"])
            connection.commit()
            with archive.decrypted(verified / "database.age", identity) as stream:
                database.restore(config, socket, stream)
            require(database.contents(connection) == private["database"], "restored_database_mismatch")
            # The exact restored database (cluster and oid), recorded for the handoff to require.
            restored_identity = database.identity(connection)
            require(restored_identity.split(":")[0] == config["system_id"], "wrong_database_identity")
            require(archive.files_summary({
                name: file_record(path) for name, path in archive.file_paths(files)
            }) == private["files"], "restored_file_store_mismatch")
            archive.check_artifacts(point, manifest)
            _checksum_marker(point, manifest_sha)
            require(file_record(point / archive.MANIFEST)["sha256"] == manifest_sha, "source_manifest_changed")
            connection.commit()
            receipt = {"status": "restored_isolated_review_required", "point": point.name, "target": config["id"],
                       "identity": restored_identity,
                       "revision": private["database"]["revision"], "source_sha": private["source_sha"]}
            write_new(state / "restored.json", encode(receipt))
        except (Exception, KeyboardInterrupt):
            write_new(state / "failed.json", encode({"status": "incomplete", "point": point.name,
                                                       "target": config["id"]}))
            raise
    emit("restored_isolated_review_required", **{key: value for key, value in receipt.items() if key != "status"})


def retention(args):
    root = directory(args.collection)
    require(args.keep_latest >= 1 and args.minimum_age_days >= 1, "invalid_retention_policy")
    valid, incomplete = [], []
    for path in sorted(root.iterdir()):
        if not POINT.fullmatch(path.name):
            continue
        try:
            _, manifest, _ = _open_point(root, path.name, args.allowed_signers)
            valid.append((instant(manifest["created_at"]), path.name))
        except (OSError, Refused):
            incomplete.append(path.name)
    valid.sort(reverse=True)
    threshold = datetime.now(timezone.utc) - timedelta(days=args.minimum_age_days)
    emit("retention_plan", verified_points=len(valid), incomplete_points=incomplete,
         review_for_expiration=[point for created, point in valid[args.keep_latest:] if created < threshold])


def emit(status, **details):
    print(json.dumps({"status": status, **details}, sort_keys=True), flush=True)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    sub = result.add_subparsers(dest="action", required=True)
    backup = sub.add_parser("create")
    backup.add_argument("--source", required=True)
    backup.add_argument("--destination", required=True)
    backup.add_argument("--recipients", required=True)
    backup.add_argument("--signing-key", required=True)
    inspection, recovery, policy = (sub.add_parser(name) for name in ("inspect", "restore", "retention"))
    for item in (backup, inspection, recovery, policy):
        item.add_argument("--allowed-signers", required=True)
    for item in (inspection, recovery, policy):
        item.add_argument("--collection", required=True)
    for item in (backup, inspection, recovery):
        item.add_argument("--point", required=True)
    for item in (inspection, recovery):
        item.add_argument("--identity", required=item is recovery)
    for item in (backup, inspection, recovery):
        item.add_argument("--custody")
    enroll = sub.add_parser("register-target")
    for item in (enroll, recovery):
        item.add_argument("--target", required=True)
        item.add_argument("--target-id", required=True)
    for item in (backup, enroll, recovery):
        item.add_argument("--apply", action="store_true")
        item.add_argument("--authorize")
    enroll.add_argument("--user", required=True)
    enroll.add_argument("--port", required=True, type=int)
    enroll.add_argument("--system-id", required=True)
    recovery.add_argument("--application", required=True)
    policy.add_argument("--keep-latest", required=True, type=int)
    policy.add_argument("--minimum-age-days", required=True, type=int)
    return result


COMMANDS = {"create": create, "inspect": inspect, "restore": restore, "retention": retention,
            "register-target": register_target}


def main():
    args = parser().parse_args()
    try:
        require(sys.platform == "linux", "linux_execution_required")
        require(os.geteuid() != 0, "root_execution_refused")
        os.umask(0o077)
        COMMANDS[args.action](args)
    except Refused as error:
        emit("refused", reason=str(error))
        return 2
    except KeyboardInterrupt:
        emit("interrupted")
        return 130
    except (OSError, tarfile.TarError, subprocess.SubprocessError):
        emit("failed", reason="local_io_or_tool_failure")
        return 2
    except Exception:
        # Database driver exceptions can include SQL, paths or endpoint details.
        emit("failed", reason="operation_failed")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())