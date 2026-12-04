"""Nothing secret leaves a job: synthetic secrets in every supported format, and unknown formats, fed through the
redaction and the evidence builder (stdlib unittest; no pytest, no database)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from xml.sax.saxutils import quoteattr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import catalogue  # noqa: E402
import evidence  # noqa: E402
import manifest  # noqa: E402
import sanitize  # noqa: E402

COMMIT = "0123456789abcdef0123456789abcdef01234567"

# Every value below is synthetic. Each tuple: (label, text containing it, the secret part that must never survive).
KNOWN = [
    ("stripe live", "key sk_live_51HxQabcDEF0123456789ghijKLMN", "51HxQabcDEF0123456789ghijKLMN"),
    ("stripe test", "sk_test_4eC39HqLyjWDarjtT1zdp7dc failed", "4eC39HqLyjWDarjtT1zdp7dc"),
    ("stripe restricted", "rk_live_Zz9Yy8Xx7Ww6Vv5Uu4Tt3", "Zz9Yy8Xx7Ww6Vv5Uu4Tt3"),
    ("stripe webhook", "signing secret whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"),
    ("bearer", "Authorization: Bearer abc.DEF-123_xyz~987", "abc.DEF-123_xyz~987"),
    ("basic", "header Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
    ("jwt", "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
     "eyJzdWIiOiIxMjM0NTY3ODkwIn0"),
    ("postgres dsn", "could not connect postgres://app:s3cr3t-Pw@127.0.0.1:5432/kalillac", "s3cr3t-Pw"),
    ("postgresql+driver dsn", "url=postgresql+psycopg://postgres:Disp0sable!X@127.0.0.1:41234/postgres",
     "Disp0sable!X"),
    ("generic url credentials", "fetch https://user:hunter2hunter2@example.invalid/x", "hunter2hunter2"),
    ("pem", "-----BEGIN PRIVATE KEY-----MIIEvQIBADANBgkqhkiG9w0BAQEFAASC-----END PRIVATE KEY-----",
     "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"),
    ("pem header only", "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEA7bq9", "MIIEowIBAAKCAQEA7bq9"),
    ("long hex", "digest 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08 mismatch",
     "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"),
    ("base64 secret", "secret value QWxhZGRpbjpvcGVuIHNlc2FtZQ9xK2mZ7 seen", "QWxhZGRpbjpvcGVuIHNlc2FtZQ9xK2mZ7"),
    ("email", "sent to alice.customer+tag@example.com today", "alice.customer+tag@example.com"),
    ("password setting", "password=Tr0ub4dor&3 rejected", "Tr0ub4dor&3"),
    ("pgpassword", "PGPASSWORD=zxcvbnm12345 psql", "zxcvbnm12345"),
    ("json password", '{"password": "correct horse battery"}', "correct horse battery"),
    ("api key setting", "api_key: k-7f3a9b2c1d", "k-7f3a9b2c1d"),
    ("client secret", "client_secret='cs_abcdef'", "cs_abcdef"),
    ("sql role password", "CREATE ROLE app LOGIN PASSWORD 'p@ss''word'", "p@ss''word"),
    ("sql parameters", "[parameters: ('alice', 'Sup3rSecret')]", "Sup3rSecret"),
    ("openai style", "using sk-proj-AbCdEf0123456789GhIjKl", "AbCdEf0123456789GhIjKl"),
    ("github token", "ghp_0123456789abcdefABCDEF0123456789abcd leaked", "0123456789abcdefABCDEF0123456789abcd"),
    ("slack token", "xoxb-123456789012-abcdefghijkl", "123456789012-abcdefghijkl"),
    ("aws key id", "AKIAIOSFODNN7EXAMPLE used", "AKIAIOSFODNN7EXAMPLE"),
]
# Formats no rule names: they must still not survive (generic token rule) or the value must be withheld.
UNKNOWN = [
    ("unknown prefixed token", "vendor key zq_9Kx2LmP4nQ7rS1tU3vW5xY8 rejected", "9Kx2LmP4nQ7rS1tU3vW5xY8"),
    ("unknown bare token", "got Q2xvdWRmbGFyZVRva2VuMTIzNDU2Nzg5 back", "Q2xvdWRmbGFyZVRva2VuMTIzNDU2Nzg5"),
    ("unknown lowercase alnum", "id a8f3k2m9p1q7w4e6r5t0y2u8i3o1 expired", "a8f3k2m9p1q7w4e6r5t0y2u8i3o1"),
    ("unparsed secret statement", "the password is hunter2 for alice", "hunter2"),
    ("unparsed token statement", "token was ab12", "ab12"),
    ("authorization header unknown scheme", "authorization: Custom zz-top", "zz-top"),
]


def _ctx(secrets=()):
    return sanitize.context(COMMIT, secrets=secrets)


class SafeTextTest(unittest.TestCase):
    def test_every_known_format_is_redacted(self):
        for label, text, secret in KNOWN:
            with self.subTest(label):
                out = sanitize.safe_text(text, _ctx())
                self.assertNotIn(secret, out)
                self.assertEqual(sanitize.residue(out, _ctx()), [])

    def test_unknown_formats_fail_closed(self):
        for label, text, secret in UNKNOWN:
            with self.subTest(label):
                out = sanitize.safe_text(text, _ctx())
                self.assertNotIn(secret, out)

    def test_unparsable_secret_statements_withhold_the_whole_value(self):
        self.assertEqual(sanitize.safe_text("the password is hunter2 for alice", _ctx()), sanitize.WITHHELD)
        self.assertEqual(sanitize.safe_text("-----BEGIN OPENSSH PRIVATE KEY", _ctx()), sanitize.WITHHELD)
        self.assertEqual(sanitize.safe_text("token was ab12", _ctx()), sanitize.WITHHELD)

    def test_literal_per_run_secrets_are_removed_whatever_their_shape(self):
        out = sanitize.safe_text("connected with abc def ghi", _ctx(secrets=["abc def ghi"]))
        self.assertNotIn("abc def ghi", out)

    def test_non_text_and_control_characters_fail_closed(self):
        self.assertEqual(sanitize.safe_text(b"sk_live_x", _ctx()), sanitize.WITHHELD)
        self.assertEqual(sanitize.safe_text({"a": 1}, _ctx()), sanitize.WITHHELD)
        out = sanitize.safe_text("line one\x1b[31m red ‮ evil\nsecond line sk_live_abc", _ctx())
        self.assertTrue(all(" " <= c <= "~" for c in out))
        self.assertNotIn("second line", out)

    def test_ordinary_text_and_identifiers_survive(self):
        ctx = _ctx()
        for text in ("AssertionError: assert 3 == 4", "tests/test_billing_checkout_resolution.py::test_x",
                     "KALILLAC_V1_SECURITY_SERVICE_ROLE", f"commit {COMMIT}", "wrong password refused"):
            self.assertEqual(sanitize.safe_text(text, ctx), text)

    def test_the_document_scan_finds_what_safe_text_did_not_handle(self):
        ctx = _ctx()
        doc = {"ok": "fine", "commit": COMMIT, "nested": [{"x": "postgres://a:b@h/d"}], "num": 3, "flag": True}
        self.assertEqual(len(sanitize.scan_document(doc, ctx)), 1)
        self.assertTrue(sanitize.scan_document({"sha256": "not-a-digest"}, ctx))
        self.assertTrue(sanitize.scan_document({"x": object()}, ctx))           # unknown type: fail closed
        self.assertTrue(sanitize.scan_document({"sk_live_abcdefgh": 1}, ctx))   # keys are scanned too


def _junit(cases: list[tuple[str, str, str, str | None]]) -> str:
    """JUnit text: (classname, name, outcome, message) tuples, plus system-out/err that must never be copied."""
    body, counts = [], {"failures": 0, "errors": 0, "skipped": 0}
    for classname, name, outcome, message in cases:
        inner = ""
        if outcome in ("failure", "error", "skipped"):
            counts[{"failure": "failures", "error": "errors", "skipped": "skipped"}[outcome]] += 1
            inner = (f"<{outcome} type=\"AssertionError\" message={quoteattr(message or '')}>"
                     f"full traceback with SYSOUT_CANARY_postgres://u:TRACEBACK_SECRET@h/d</{outcome}>")
        body.append(f"<testcase classname={quoteattr(classname)} name={quoteattr(name)} time=\"0.5\">{inner}"
                    "<system-out>SYSOUT_CANARY password=SYSOUT_SECRET_1</system-out>"
                    "<system-err>SYSERR_CANARY sk_live_SYSERRSECRET</system-err></testcase>")
    return (f"<?xml version=\"1.0\" encoding=\"utf-8\"?><testsuites><testsuite name=\"s\" tests=\"{len(cases)}\" "
            f"failures=\"{counts['failures']}\" errors=\"{counts['errors']}\" skipped=\"{counts['skipped']}\">"
            + "".join(body) + "<properties><property name=\"url\" value=\"postgres://x:PROPSECRET@h/d\"/>"
            "</properties></testsuite></testsuites>")


class EvidenceBuilderTest(unittest.TestCase):
    """Builds the admin-privileges job's evidence from a synthetic raw directory full of secrets."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self.tmp.name)
        parsed, _ = manifest.load("admin-privileges")
        self.secret_env = "COMMERCIAL_TEST_PER_RUN_SECRET"
        os.environ[self.secret_env] = "PerRunLiteralSecret-77"
        cases = []
        for base in parsed["cases"]:
            module, *rest = base.split("::")
            cases.append((module[:-3].replace("/", "."), rest[-1], "passed", None))
        secret_texts = [t for _l, t, _s in KNOWN + UNKNOWN] + ["uses PerRunLiteralSecret-77 here"]
        first_module = next(iter(parsed["cases"])).split("::")[0][:-3].replace("/", ".")
        for i, text in enumerate(secret_texts):
            # Secrets in parametrized ids and in failure, error and skip messages of unexpected cases.
            outcome = ("failure", "error", "skipped")[i % 3]
            cases.append((first_module, f"test_secret_case[{text}]", outcome, text))
        self.secrets = [s for _l, _t, s in KNOWN + UNKNOWN] + [
            "PerRunLiteralSecret-77", "SYSOUT_CANARY", "SYSERR_CANARY", "SYSOUT_SECRET_1", "SYSERRSECRET",
            "TRACEBACK_SECRET", "PROPSECRET"]
        (self.raw / "admin-privileges.xml").write_bytes(_junit(cases).encode("utf-8"))
        run = {"suite": "admin-privileges", "files": parsed["files"], "deselect": [], "missing_paths": [],
               "environment": {k: v for k, v in catalogue.SUITES["admin-privileges"].env.items()},
               "environment_problems": [], "initial": {"exit": 1, "exit_category": "tests-failed",
                                                      "timed_out": False, "seconds": 1.0},
               "rerun": {"rerun": False, "ids": [], "reason": "1 failing id(s) not on the infrastructure allowlist",
                         "unlisted": ["tests/x.py::test_y[postgres://a:RERUNSECRET@h/d]"]}}
        self.secrets.append("RERUNSECRET")
        (self.raw / "admin-privileges.run.json").write_bytes(json.dumps(run).encode())
        # Files that must never be read into evidence.
        (self.raw / "admin-privileges.log").write_text("LOG_CANARY sk_live_LOGSECRET")
        (self.raw / "server.log").write_text("SERVER_LOG_CANARY")
        self.secrets += ["LOG_CANARY", "LOGSECRET", "SERVER_LOG_CANARY"]

    def tearDown(self):
        os.environ.pop(self.secret_env, None)
        self.tmp.cleanup()

    def test_no_secret_reaches_the_evidence_and_the_scan_is_clean(self):
        root = HERE.parents[2] / "candidate"
        doc, ctx = evidence.build("admin-privileges", self.raw, root, COMMIT, [os.environ[self.secret_env]])
        self.assertEqual(sanitize.scan_document(doc, ctx), [])
        text = json.dumps(doc)
        for secret in self.secrets:
            self.assertNotIn(secret, text, secret)
        suite = doc["suites"][0]
        self.assertFalse(doc["accepted"])
        self.assertFalse(suite["accepted"])
        self.assertTrue(suite["verification"]["unexpected"])
        self.assertTrue(suite["failures"])
        self.assertTrue(all(f["category"] in ("AssertionError",) for f in suite["failures"]))

    def test_an_unknown_report_structure_copies_nothing_and_is_rejected(self):
        (self.raw / "admin-privileges.xml").write_text("<report><case name='sk_live_UNKNOWNFMT'/></report>")
        root = HERE.parents[2] / "candidate"
        doc, _ctx_ = evidence.build("admin-privileges", self.raw, root, COMMIT, [])
        self.assertNotIn("UNKNOWNFMT", json.dumps(doc))
        suite = doc["suites"][0]
        self.assertFalse(suite["accepted"])
        self.assertEqual(suite["cases"], [])
        self.assertIn("no readable JUnit (report-not-junit)", suite["verification"]["problems"])


if __name__ == "__main__":
    unittest.main()
