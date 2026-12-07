"""Fast, offline regression tests. PostgreSQL integration is in the hosted rehearsal."""

from contextlib import contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import archive
import guard
import recovery


POINT = "1" * 32
TARGET = "2" * 32
OWNER = "a" * 32
FILE_ID = "x" * 22
REVISION = "0033_commercial_closure_terminal"
SHA = "b" * 40


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.collection = self.root / "collection"
        self.collection.mkdir(mode=0o700)
        self.point = self.collection / POINT
        self.point.mkdir(mode=0o700)

    def example(self):
        root = self.root / "input"
        root.mkdir(mode=0o700)
        owner = root / OWNER
        owner.mkdir(mode=0o700)
        (owner / f"{FILE_ID}.bin").write_bytes(b"synthetic example")
        (owner / f"{FILE_ID}.json").write_text(json.dumps({"file_id": FILE_ID, "size": 17}), encoding="utf-8")
        return root

    def mocked_ciphertext(self):
        for name in archive.ARTIFACTS:
            (self.point / name).write_bytes(name.encode("ascii"))
        manifest = {"format": 1, "point": POINT, "created_at": "2026-12-03T00:00:00Z",
                    "artifacts": {name: guard.file_record(self.point / name) for name in archive.ARTIFACTS}}
        (self.point / archive.MANIFEST).write_bytes(guard.encode(manifest))
        (self.point / archive.SIGNATURE).write_bytes(b"signature fixture")
        (self.point / archive.COMPLETE).write_bytes(
            (guard.file_record(self.point / archive.MANIFEST)["sha256"] + "\n").encode("ascii"))
        return manifest

    def test_regular_file_pairs_round_trip_and_verify_file_hashes(self):
        source = self.example()
        tar = io.BytesIO()
        result = archive.create_files(source, tar)
        output = self.root / "output"
        output.mkdir(mode=0o700)
        archive.read_files(io.BytesIO(tar.getvalue()), result, output)
        for name, path in archive.file_paths(source):
            self.assertEqual(guard.file_record(path), guard.file_record(output / name))

    def test_backup_refuses_incomplete_and_mismatched_file_pairs(self):
        source = self.example()
        blob = source / OWNER / f"{FILE_ID}.bin"
        blob.write_bytes(b"wrong size")
        with self.assertRaisesRegex(guard.Refused, "file_record_size_mismatch"):
            archive.create_files(source, io.BytesIO())
        blob.unlink()
        with self.assertRaisesRegex(guard.Refused, "incomplete_file_pair"):
            archive.create_files(source, io.BytesIO())

    def test_archive_refuses_traversal_symlink_and_mismatched_contents(self):
        for name, kind in (("../outside", tarfile.REGTYPE), (f"{OWNER}/{FILE_ID}.bin", tarfile.SYMTYPE)):
            with self.subTest(name=name, kind=kind):
                output = io.BytesIO()
                with tarfile.open(fileobj=output, mode="w|") as tar:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    member.linkname = "../outside"
                    tar.addfile(member)
                expected = {"files": 1, "bytes": 0, "tree_sha256": "0" * 64}
                with self.assertRaisesRegex(guard.Refused, "unsafe_archive_member"):
                    archive.read_files(io.BytesIO(output.getvalue()), expected)
        output = io.BytesIO()
        fingerprint = archive.create_files(self.example(), output)
        with self.assertRaisesRegex(guard.Refused, "file_inventory_mismatch"):
            archive.read_files(io.BytesIO(output.getvalue()), {**fingerprint, "tree_sha256": "0" * 64})

    def test_missing_and_corrupted_artifacts_and_invalid_manifest(self):
        manifest = self.mocked_ciphertext()
        archive.check_artifacts(self.point, manifest)
        (self.point / "database.age").write_bytes(b"corrupt")
        with self.assertRaisesRegex(guard.Refused, "artifact_integrity_failed"):
            archive.check_artifacts(self.point, manifest)
        (self.point / "files.age").unlink()
        with self.assertRaisesRegex(guard.Refused, "incomplete_point"):
            archive.check_artifacts(self.point, manifest)
        with self.assertRaisesRegex(guard.Refused, "invalid_fields"):
            archive.check_artifacts(self.point, {**manifest, "extra": True})
        with self.assertRaisesRegex(guard.Refused, "duplicate_json_key"):
            guard.decode(b'{"format":1,"format":2}')

    def test_wrong_point_and_mixed_components_are_refused(self):
        manifest = self.mocked_ciphertext()
        with self.assertRaisesRegex(guard.Refused, "invalid_point"):
            archive.check_artifacts(self.point, {**manifest, "point": "3" * 32})
        (self.point / "inventory.age").write_bytes(b"component from a different point")
        with self.assertRaisesRegex(guard.Refused, "artifact_integrity_failed"):
            archive.check_artifacts(self.point, manifest)

    def test_untrusted_signature_prevents_artifact_read(self):
        self.mocked_ciphertext()
        signer = self.root / "allowed_signers"
        signer.write_text("synthetic signer", encoding="ascii")
        with (patch.object(archive, "verify_signature", side_effect=guard.Refused("signature_rejected")),
              patch.object(archive, "check_artifacts") as hashing):
            with self.assertRaisesRegex(guard.Refused, "signature_rejected"):
                recovery._open_point(self.collection, POINT, signer)
        hashing.assert_not_called()

    def test_backup_public_completion_marker_cannot_be_inferred(self):
        self.mocked_ciphertext()
        (self.point / archive.COMPLETE).write_bytes(b"truncated")
        signer = self.root / "allowed_signers"
        signer.write_text("synthetic signer", encoding="ascii")
        with self.assertRaisesRegex(guard.Refused, "missing_or_invalid_completion_evidence"):
            recovery._open_point(self.collection, POINT, signer)

    def test_copy_refuses_substitution_without_modifying_source(self):
        manifest = self.mocked_ciphertext()
        source = self.point / "database.age"
        source.write_bytes(b"replacement!")
        source_before = source.read_bytes()
        with self.assertRaisesRegex(guard.Refused, "artifact_integrity_failed"):
            recovery._copy_verified(source, self.root / "copy", manifest["artifacts"]["database.age"])
        self.assertEqual(source.read_bytes(), source_before)

    def test_missing_and_wrong_key_versions_are_refused_before_decryption(self):
        info = {"keys": {"database-key/v2": "1" * 64}}
        with (patch.object(recovery, "protected_file", return_value=self.root / "identity"),
              patch.object(recovery, "_private_inventory", return_value=info),
              patch.object(archive, "decrypted") as decrypt):
            for inventory in ({}, {"database-key/v2": "2" * 64}, {"database-key/v1": "1" * 64}):
                with self.subTest(inventory=inventory), patch.object(recovery, "custody", return_value=inventory):
                    with self.assertRaisesRegex(guard.Refused, "required_key_missing_or_wrong"):
                        recovery._verify_contents(self.point, "identity", "custody")
            decrypt.assert_not_called()

    def test_unsafe_target_and_operation_are_refused(self):
        preview = self.root / "recovered-preview"
        preview.mkdir(mode=0o700)
        with self.assertRaisesRegex(guard.Refused, "protected_target"):
            guard.target_identity(preview, TARGET)
        target = self.root / "isolated"
        target.mkdir(mode=0o700)
        info = target.stat()
        marker = {"format": 1, "id": TARGET, "purpose": "isolated-rehearsal", "database": "kalillac_dr_" + TARGET[:16],
                  "device": info.st_dev, "inode": info.st_ino, "user": "db_admin", "system_id": "1", "port": 8060}
        identity = target / guard.IDENTITY_FILE
        identity.touch(mode=0o600)                 # private, as the recovery tool writes it (write_new)
        identity.write_bytes(guard.encode(marker))
        with self.assertRaisesRegex(guard.Refused, "protected_database_port"):
            guard.target_identity(target, TARGET)
        with self.assertRaisesRegex(guard.Refused, "wrong_target_identity"):
            guard.target_identity(target, POINT)
        args = SimpleNamespace(action="restore", apply=True, authorize=recovery._op("create", marker))
        with self.assertRaisesRegex(guard.Refused, "operation_authorization_required"):
            recovery._operation(args, marker)
        with self.assertRaisesRegex(guard.Refused, "overlapping_paths"):
            guard.detached(self.root, target)

    def test_partial_backup_has_no_completion_marker_and_is_preserved(self):
        scratch = self.root / "scratch"
        files, pg, socket, checkout = (scratch / part for part in ("files", "pg", "socket", "checkout"))
        for p in (files, pg, socket, checkout):
            p.mkdir(parents=True, mode=0o700)
        profile = {"deployment": "disposable", "source_sha": SHA, "revision": REVISION,
                   "maintenance_id": "3" * 32, "files": str(files), "pg": str(pg), "socket": str(socket),
                   "application": str(checkout), "required_keys": [], "files_device": files.stat().st_dev,
                   "files_inode": files.stat().st_ino, "activation": None}
        args = SimpleNamespace(source="configuration", destination=self.collection, recipients="recipients",
                               signing_key="signing", allowed_signers="allowed", custody=None, point="4" * 32)
        with (patch.object(recovery, "source_profile", return_value=profile),
              patch.object(recovery, "protected_file", return_value=self.root / "protected"),
              patch.object(recovery, "file_record", return_value={"sha256": "0" * 64}),
              patch.object(recovery, "application"), patch.object(recovery, "_operation", return_value=True),
              patch.object(recovery.database, "endpoint", return_value=(socket, pg)),
              patch.object(recovery.os, "statvfs", create=True, return_value=SimpleNamespace(f_flag=1)),
              patch.object(recovery.os, "ST_RDONLY", 1, create=True),
              patch.object(recovery.database, "source_snapshot", side_effect=KeyboardInterrupt),
              redirect_stdout(io.StringIO())):
            with self.assertRaises(KeyboardInterrupt):
                recovery.create(args)
        incomplete = self.collection / args.point
        self.assertTrue(incomplete.is_dir())
        self.assertFalse((incomplete / archive.COMPLETE).exists())
        self.assertTrue(self.point.is_dir())

    def test_interrupted_restore_keeps_state_and_backup(self):
        manifest = self.mocked_ciphertext()
        before = {p.name: guard.file_record(p) for p in self.point.iterdir()}
        target = self.root / "isolated"
        target.mkdir(mode=0o700)
        (target / "pg").mkdir()
        (target / "socket").mkdir()
        (target / guard.IDENTITY_FILE).touch()
        args = SimpleNamespace(collection=self.collection, target=target, target_id=TARGET, point=POINT,
                               allowed_signers="allowed", identity="age", custody=None, application=self.root)
        config = {"system_id": "2", "database": "kalillac_dr_" + TARGET[:16], "id": TARGET}
        private = {"source_system_id": "1", "source_database": "kat", "source_sha": SHA, "postgres_major": 16,
                   "database": {"revision": REVISION}, "roles": [], "files": {}}

        @contextmanager
        def interrupt(*_):
            raise KeyboardInterrupt
            yield

        with (patch.object(recovery, "target_identity", return_value=config),
              patch.object(recovery, "_open_point", return_value=(self.point, manifest, "0" * 64)),
              patch.object(recovery, "_verify_contents", return_value=(private, "age")),
              patch.object(recovery, "application"), patch.object(recovery, "_operation", return_value=True),
              patch.object(recovery.database, "connect", return_value=(unittest.mock.MagicMock(), None, 16)),
              patch.object(recovery.database, "roles", return_value=set()), patch.object(recovery.database, "fresh"),
              patch.object(archive, "decrypted", side_effect=interrupt)):
            with self.assertRaises(KeyboardInterrupt):
                recovery.restore(args)
            with self.assertRaisesRegex(guard.Refused, "target_layout_not_fresh"):
                recovery.restore(args)
        state = target / "restore"
        self.assertTrue((state / "started.json").is_file())
        self.assertTrue((state / "failed.json").is_file())
        self.assertFalse((state / "restored.json").exists())
        self.assertEqual(before, {p.name: guard.file_record(p) for p in self.point.iterdir()})

    def test_the_receipt_records_the_restored_databases_cluster_and_oid(self):
        class Connection:
            def __init__(self, row):
                self.row = row

            def execute(self, sql):
                self.sql = sql
                return self

            def fetchone(self):
                return self.row

        connection = Connection(("7312345678901234567:16384",))
        self.assertEqual(recovery.database.identity(connection), "7312345678901234567:16384")
        self.assertIn("pg_control_system", connection.sql)
        self.assertIn("current_database()", connection.sql)
        for row in (None, ("0:16384",), ("7:0",), ("7",), ("7:1:2",), ("x:1",), (None,)):
            with self.assertRaises(guard.Refused):
                recovery.database.identity(Connection(row))
        # The receipt carries it, from the restored database itself, checked against the registered cluster.
        import inspect
        source = inspect.getsource(recovery.restore)
        self.assertIn('restored_identity = database.identity(connection)', source)
        self.assertIn('"identity": restored_identity', source)
        self.assertLess(source.index("restored_database_mismatch"), source.index("database.identity(connection)"))

    def test_retention_is_read_only_and_does_not_expire_incomplete_points(self):
        manifest = self.mocked_ciphertext()
        older, incomplete = "5" * 32, "6" * 32
        for name in (older, incomplete):
            (self.collection / name).mkdir()

        def open_point(root, point, signer):
            if point == incomplete:
                raise guard.Refused("incomplete_point")
            date = "2025-12-03T00:00:00Z" if point == older else "2026-12-03T00:00:00Z"
            return root / point, {**manifest, "created_at": date}, "0" * 64

        args = SimpleNamespace(collection=self.collection, allowed_signers="allowed", keep_latest=1, minimum_age_days=1)
        output = io.StringIO()
        with patch.object(recovery, "_open_point", side_effect=open_point), redirect_stdout(output):
            recovery.retention(args)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["review_for_expiration"], [older])
        self.assertEqual(plan["incomplete_points"], [incomplete])
        self.assertTrue((self.collection / older).is_dir())

    def test_activated_s4_is_explicitly_refused(self):
        with self.assertRaisesRegex(guard.Refused, "content_encryption_requires_separate_recovery"):
            recovery._scope({"governed_spaces": True, "encrypted_content": True})


if __name__ == "__main__":
    unittest.main()