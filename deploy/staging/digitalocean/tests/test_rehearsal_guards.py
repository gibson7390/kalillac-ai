"""Regression tests and negative controls for the staging rehearsal's guards (Codex FAIL, 2026-12-06, and its
residual findings): the credential installer, production isolation, the billable-provider gate, the deadline and
teardown controls, and the admin database credential. Synthetic only: no nft, systemd, network, provider or
credential is touched. Tests marked linux_only need directory descriptors or POSIX ownership; they run in
deploy-tooling-verification."""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
ROOT = KIT.parents[2]
RELEASE = ROOT / "deploy" / "release"
BASH = shutil.which("bash")


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ic = _load(KIT / "install_credential.py", "install_credential")
iso = _load(KIT / "staging_isolation.py", "staging_isolation")
gate = _load(KIT / "provider_gate.py", "provider_gate")
sd = _load(KIT / "staging_deadline.py", "staging_deadline")
td = _load(KIT / "teardown_check.py", "teardown_check")

linux_only = pytest.mark.skipif(os.open not in os.supports_dir_fd or not hasattr(os, "getuid"),
                                reason="directory descriptors and POSIX ownership (Linux)")
ACCESS_ID, ACCESS_SECRET = "0123456789abcdef0123456789abcdef.access", "ab" * 32
STRIPE_KEY = "rk_test_abcdefgh12345678"


def answers(*values):
    queue = list(values)
    return lambda prompt: queue.pop(0)


# Synthetic values in Cloudflare's two Client Secret formats: the legacy 64 hex characters, and (since 2026-08-26)
# cfast_ + 40 alphanumerics + an 8-hex checksum.
ACCESS_SECRET_CFAST = "cfast_" + "A1b2C3d4E5" * 4 + "0a1b2c3d"


# =========================================================================================== SG-1 credential installer
@pytest.mark.parametrize("secret", [ACCESS_SECRET, ACCESS_SECRET_CFAST])
def test_access_credential_accepts_cloudflare_format_and_satisfies_both_consumers(secret):
    text, _ = ic.content_for("edge-access", answers(ACCESS_ID, secret))
    lines = text.splitlines()
    assert lines == [f"CF-Access-Client-Id: {ACCESS_ID}", f"CF-Access-Client-Secret: {secret}"]
    rs = _load(RELEASE / "recovery_staging.py", "recovery_staging")
    assert rs.ACCESS_ID.fullmatch(lines[0]) and rs.ACCESS_SECRET.fullmatch(lines[1])
    lib = (RELEASE / "lib.sh").read_text()
    span = lib[lib.index("EDGE_ACCESS_CREDENTIAL $file must be owned"):lib.index("must hold exactly the lines CF-Access")]
    patterns = re.findall(r"grep -cxE '([^']+)'", span)
    assert len(patterns) == 2
    for pattern in patterns:
        assert sum(bool(re.fullmatch(pattern, line)) for line in lines) == 1


@pytest.mark.parametrize("client_id", [
    "0123456789ABCDEF0123456789ABCDEF.access", "0123456789abcdef0123456789abcdef", "0123456789abcdef.access",
    "0123456789abcdef0123456789abcdef.access extra", "CF-Access-Client-Id: 0123456789abcdef0123456789abcdef.access"])
def test_access_client_id_outside_the_format_is_refused(client_id):
    with pytest.raises(ic.Refused, match="Client ID"):
        ic.content_for("edge-access", answers(client_id, ACCESS_SECRET))


@pytest.mark.parametrize("secret", [
    "ab" * 31 + "a", "ab" * 32 + "a", "AB" * 32, "ab" * 32 + " ",                         # legacy: length, case, space
    ACCESS_SECRET_CFAST[:-1], ACCESS_SECRET_CFAST + "a",                                 # checksum 7 or 9
    ACCESS_SECRET_CFAST[:-8] + "0A1B2C3D", ACCESS_SECRET_CFAST[:-8] + "0a1b2c3g",        # checksum not lower-case hex
    "cfast_" + "A1b2C3d4E" + "A1b2C3d4E5" * 3 + "0a1b2c3d",                            # 39 alphanumerics
    "cfast_" + "A1b2C3d4E_" + "A1b2C3d4E5" * 3 + "0a1b2c3d",                           # body not alphanumeric
    "CFAST_" + ACCESS_SECRET_CFAST[6:], "cfast-" + ACCESS_SECRET_CFAST[6:],              # prefix
    "x" + ACCESS_SECRET_CFAST, ACCESS_SECRET_CFAST + " ", ACCESS_SECRET + "|" + ACCESS_SECRET_CFAST,
    "CF-Access-Client-Secret: " + ACCESS_SECRET_CFAST, ""])
def test_access_client_secret_outside_both_formats_is_refused(secret):
    with pytest.raises(ic.Refused, match="Client Secret"):
        ic.content_for("edge-access", answers(ACCESS_ID, secret))


@pytest.mark.parametrize("kind,value", [("stripe-key", "sk_" + "live_abcdefgh12345678"), ("stripe-key", "rk_" + "live_abcdefgh1"),
                                        ("tunnel-token", "x" * 120), ("stripe-webhook", "whsec_short")])
def test_wrong_kind_of_value_is_refused(kind, value):
    with pytest.raises(ic.Refused):
        ic.content_for(kind, answers(value))


def test_provider_keys_are_exactly_the_three_billable_keys_and_resend_is_its_own_kind():
    text, _ = ic.content_for("provider-keys", answers("sk-" + "a" * 30, "b" * 20, "tvly-" + "c" * 20))
    assert [line.split("=")[0] for line in text.splitlines()] == list(gate.PROVIDER_KEYS)
    text, _ = ic.content_for("email-key", answers("re_" + "d" * 20))
    assert text.startswith("KALILLAC_RESEND_API_KEY=re_")


@pytest.mark.parametrize("values,match", [(["10.0.0.5", ""], "public"), (["198.51.100.7", ""], "public"),
                                          (["203.0.113.300", ""], "IP address"), ([""], "no address"),
                                          (["8.8.8.8", "8.8.8.8", ""], "already")])
def test_production_origin_inventory_input_is_validated(values, match):
    with pytest.raises(ic.Refused, match=match):
        ic.content_for("production-origins", answers(*values))


def test_outcome_never_says_nothing_was_written_once_a_file_was_published():
    line, code = ic.outcome("interrupted", {"published": ["/etc/x/key"]})
    assert code == 3 and "/etc/x/key WAS INSTALLED" in line and "nothing was written" not in line
    line, code = ic.outcome("interrupted", {})
    assert code == 2 and line.endswith("nothing was written")


def test_run_reports_an_interruption_after_publication_as_installed(monkeypatch):
    def published_then_interrupted(kind, dest, read, state, params):
        state.setdefault("published", []).append(dest)
        raise ic.Interrupted(2)
    monkeypatch.setattr(ic, "install", published_then_interrupted)
    line, code = ic.run(["x", "stripe-key", "/etc/k"], None, True, True, {})
    assert code == 3 and "/etc/k WAS INSTALLED" in line


def test_postgres_login_generates_a_password_that_only_the_url_file_holds():
    url, sql = ic.postgres_login({"login": "kalillac_admin", "port": "5432", "database": "kalillac"})
    password = re.fullmatch(r"postgresql\+psycopg://kalillac_admin:([0-9a-f]{64})@127\.0\.0\.1:5432/kalillac\n", url)[1]
    assert password not in sql
    verifier = re.fullmatch(r"ALTER ROLE \"kalillac_admin\" PASSWORD '(.+)';\n", sql)[1]
    iterations, salt, stored, server = re.fullmatch(r"SCRAM-SHA-256\$(\d+):([^$]+)\$([^:]+):(.+)", verifier).groups()
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iterations))
    client = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    assert base64.b64decode(stored) == hashlib.sha256(client).digest()
    assert base64.b64decode(server) == hmac.new(salted, b"Server Key", hashlib.sha256).digest()


@pytest.mark.parametrize("params", [{"login": "a;drop", "port": "5432", "database": "d"},
                                    {"login": "a", "port": "5432"}, {"login": "a", "port": "0x1", "database": "d"},
                                    {"login": "a", "port": "1", "database": "d", "password": "x"}])
def test_postgres_login_refuses_malformed_parameters(params):
    with pytest.raises(ic.Refused):
        ic.postgres_login(params)


def test_main_never_echoes_and_takes_no_secret_from_argv():
    source = (KIT / "install_credential.py").read_text()
    assert 'warnings.simplefilter("error", getpass.GetPassWarning)' in source and "input(" not in source
    assert "pthread_sigmask" in source


PROCEDURES = ["deploy/release/STAGING_REHEARSAL.md", "deploy/staging/README.md", "deploy/staging/digitalocean/README.md",
              "docs/STRIPE_TEST_MODE_SETUP.md", "deploy/staging/CLOUDFLARE-ACCESS.md", "deploy/admin/README.md"]


@pytest.mark.parametrize("doc", PROCEDURES)
def test_no_procedure_types_a_credential_into_an_echoing_terminal(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert "/dev/stdin" not in text and "install-credential.sh" not in text
    for found in re.finditer("cloudflared service install", text):     # only ever as a prohibition
        assert "never" in text[max(0, found.start() - 30):found.start()]


def test_the_admin_database_password_is_never_displayed():
    text = (ROOT / "deploy/admin/README.md").read_text(encoding="utf-8")
    assert "print(secrets.token_hex" not in text and "<password>" not in text
    assert "install_credential.py postgres-login" in text and "db_login.py apply" in text


def test_no_admin_step_feeds_a_privileged_file_through_the_operator_s_shell():
    text = (ROOT / "deploy/admin/README.md").read_text(encoding="utf-8")
    assert not re.search(r"<\s*<ADMIN_DIR>", text) and "sudo rm <ADMIN_DIR>" not in text
    assert "remove `<ADMIN_DIR>/kalillac_admin_database_url` deliberately" not in text
    rotation = text[text.index("* **Database password.**"):text.index("* **Emergency revocation:**")]
    order = [rotation.index(step) for step in ("postgres-login", "db_login.py rotate", "systemctl restart",
                                               "discard-previous")]
    assert order == sorted(order) and "restore-previous" in rotation



# ===================================================================== production admin login (deploy/admin/db_login.py)
db = _load(ROOT / "deploy/admin/db_login.py", "db_login")
LOGIN, OLD, NEW = "kalillac_admin", "a" * 64, "b" * 64
OWNER = os.getuid() if hasattr(os, "getuid") else 0


def _url(password, login=LOGIN, port="5432"):
    return f"postgresql+psycopg://{login}:{password}@127.0.0.1:{port}/kalillac\n"


class FakePostgres:
    """A cluster that stores SCRAM verifiers and authenticates against them, as PostgreSQL does."""
    SQL = re.compile(r"ALTER ROLE \"(\w+)\" PASSWORD '(SCRAM-SHA-256\$4096:([A-Za-z0-9+/=]+)\$[A-Za-z0-9+/=]+:"
                     r"[A-Za-z0-9+/=]+)';\n")

    REJECTED = ('psql: error: connection to server at "127.0.0.1", port 5432 failed: FATAL:  password '
                'authentication failed for user "kalillac_admin"\n')
    OUTAGE = 'psql: error: connection to server at "127.0.0.1", port 5432 failed: timeout expired\n'

    def __init__(self, current=None, refuse=(), trust=False, hba=True, deny=(), outage=(), down=False):
        self.verifier = ic.scram_verifier(current) if current else None
        self.refuse, self.trust, self.hba, self.calls, self.passfiles = set(refuse), trust, hba, [], []
        self.deny = set(deny)                   # passwords whose connection fails even with a matching verifier
        self.outage = set(outage) if isinstance(outage, (tuple, list)) else outage   # attempts that time out
        self.down = down                        # the server cannot be reached at all

    def _matches(self, verifier, password):
        salt = base64.b64decode(verifier.split("$")[1].split(":")[1])
        return ic.scram_verifier(password, salt) == verifier

    def accepts(self, password):
        return self.verifier is not None and self._matches(self.verifier, password)

    def run(self, argv, input=None, env=None, **kwargs):
        self.calls.append((list(argv), dict(env or {}), input))
        pg = self

        class Out:
            returncode, stdout, stderr = 1, "", ""
        if argv[:4] == ["runuser", "-u", "postgres", "--"]:
            found = pg.SQL.fullmatch(input or "")
            if found and found.group(1) == LOGIN and not any(pg._matches(found.group(2), r) for r in pg.refuse):
                pg.verifier, Out.returncode = found.group(2), 0
        elif argv[0] == "psql" and "-w" in argv and argv[argv.index("-h") + 1] == "127.0.0.1":
            pg.passfiles.append(env["PGPASSFILE"])
            password = Path(env["PGPASSFILE"]).read_text().strip().split(":")[-1]
            if pg.down or password in pg.outage:
                Out.returncode, Out.stderr = 2, pg.OUTAGE
            elif pg.hba and password not in pg.deny and (pg.trust or pg.accepts(password)):
                Out.returncode, Out.stdout = 0, argv[argv.index("-U") + 1] + "\n"
            else:
                Out.returncode, Out.stderr = 2, pg.REJECTED
        return Out()


@pytest.fixture
def admin(tmp_path, monkeypatch):
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(db, "_private_ok", lambda st, owner: True)    # no POSIX ownership on this platform

    def put(name, text):
        path = tmp_path / name
        path.write_bytes(text.encode())
        os.chmod(path, 0o600)
    put("url", _url(OLD))
    return str(tmp_path / "url"), put


def _never_exposed(pg):
    for argv, env, stdin in pg.calls:
        for secret in (OLD, NEW):
            assert secret not in " ".join(argv) and secret not in " ".join(env.values()) and secret not in (stdin or "")
    assert pg.passfiles and not any(os.path.exists(f) for f in pg.passfiles)       # the pgpass files are gone


def test_apply_installs_the_verifier_proves_authentication_then_removes_the_sql(admin):
    url, put = admin
    put("url.scram.sql", "ALTER ROLE ...;\n")
    pg = FakePostgres()
    assert db.apply(url, pg.run, OWNER).startswith("ADMIN_LOGIN_APPLIED")
    assert pg.accepts(OLD) and not os.path.exists(url + ".scram.sql")
    assert pg.calls[0][0][:5] == ["runuser", "-u", "postgres", "--", "psql"] and "ON_ERROR_STOP=1" in pg.calls[0][0]
    _never_exposed(pg)


@pytest.mark.parametrize("pg,match", [
    (FakePostgres(refuse=[OLD]), "did not accept the verifier"),
    (FakePostgres(hba=False), "does not authenticate"),
    (FakePostgres(trust=True), "not explicitly rejected"),
], ids=["verifier-refused", "no-authentication", "authenticates-without-password"])
def test_apply_removes_nothing_unless_the_login_authenticates_with_exactly_its_password(admin, pg, match):
    url, put = admin
    put("url.scram.sql", "ALTER ROLE ...;\n")
    with pytest.raises(db.Refused, match=match):
        db.apply(url, pg.run, OWNER)
    assert os.path.exists(url + ".scram.sql") and Path(url).read_bytes() == _url(OLD).encode()


@pytest.mark.parametrize("text", [_url(OLD).replace("127.0.0.1", "10.0.0.5"), _url("c" * 63),
                                  _url(OLD).replace("postgresql+psycopg", "postgresql"), ""])
def test_apply_refuses_a_url_the_installer_did_not_write(admin, text):
    url, put = admin
    put("url", text)
    with pytest.raises(db.Refused, match="not a URL written by"):
        db.apply(url, FakePostgres().run, OWNER)


@linux_only
def test_a_credential_file_others_can_read_is_refused(admin):
    url, _ = admin
    os.chmod(url, 0o640)
    with pytest.raises(db.Refused, match="root-only"):
        db.read_login(url, OWNER)


def _rotation(admin, pg):
    url, put = admin
    put("url.next", _url(NEW))
    put("url.next.scram.sql", "ALTER ROLE ...;\n")
    return url, db.rotate(url, pg.run, OWNER)


def test_rotation_replaces_the_credential_only_after_proving_it_and_keeps_the_previous(admin):
    pg = FakePostgres(OLD)
    url, out = _rotation(admin, pg)
    assert out.startswith("ADMIN_LOGIN_ROTATED") and pg.accepts(NEW) and not pg.accepts(OLD)
    assert Path(url).read_bytes() == _url(NEW).encode() and Path(url + ".previous").read_bytes() == _url(OLD).encode()
    assert not os.path.exists(url + ".next") and not os.path.exists(url + ".next.scram.sql")
    _never_exposed(pg)


@pytest.mark.parametrize("pg", [FakePostgres(OLD, refuse=[NEW]), FakePostgres(OLD, deny=[NEW])],
                         ids=["new-verifier-refused", "new-password-not-proven"])
def test_a_failed_rotation_restores_the_previous_credential_and_changes_no_file(admin, pg):
    url, put = admin
    put("url.next", _url(NEW))
    with pytest.raises(db.Refused, match="ROTATION_FAILED_PREVIOUS_RESTORED"):
        db.rotate(url, pg.run, OWNER)
    assert pg.accepts(OLD) and not pg.accepts(NEW)
    assert Path(url).read_bytes() == _url(OLD).encode() and os.path.exists(url + ".next")
    assert not os.path.exists(url + ".previous")


def test_a_rotation_whose_restore_also_fails_says_so_and_keeps_both_files(admin):
    pg = FakePostgres(OLD, refuse=[NEW, OLD])
    url, put = admin
    put("url.next", _url(NEW))
    with pytest.raises(db.RestoreFailed):
        db.rotate(url, pg.run, OWNER)
    assert Path(url).read_bytes() == _url(OLD).encode() and Path(url + ".next").read_bytes() == _url(NEW).encode()


@pytest.mark.parametrize("next_text,match", [(_url(NEW, login="other_login"), "different login"),
                                             (_url(NEW, port="5433"), "different login, port"),
                                             (_url(OLD), "holds the current password")])
def test_rotation_refuses_a_replacement_for_another_login_or_the_same_password(admin, next_text, match):
    url, put = admin
    put("url.next", next_text)
    pg = FakePostgres(OLD)
    with pytest.raises(db.Refused, match=match):
        db.rotate(url, pg.run, OWNER)
    assert pg.calls == [] and pg.accepts(OLD)


def test_rotation_never_overwrites_a_previous_credential(admin):
    url, put = admin
    put("url.previous", _url("c" * 64))
    with pytest.raises(db.Refused, match="earlier rotation"):
        _rotation(admin, FakePostgres(OLD))
    assert Path(url + ".previous").read_bytes() == _url("c" * 64).encode()


def test_rotation_changes_nothing_when_no_credential_authenticates(admin):
    pg = FakePostgres("c" * 64)
    with pytest.raises(db.Refused, match="nothing was changed"):
        _rotation(admin, pg)
    assert pg.accepts("c" * 64) and not any(c[0][0] == "runuser" for c in pg.calls)


def test_an_interrupted_rotation_is_finished_by_running_it_again(admin):
    pg = FakePostgres(NEW)                                  # the new verifier was set; the files were not switched
    url, out = _rotation(admin, pg)
    assert out.startswith("ADMIN_LOGIN_ROTATED") and Path(url).read_bytes() == _url(NEW).encode()
    assert not any(c[0][0] == "runuser" for c in pg.calls)


def test_restore_previous_puts_the_proven_previous_credential_back(admin):
    pg = FakePostgres(OLD)
    url, _ = _rotation(admin, pg)
    assert db.restore_previous(url, pg.run, OWNER).startswith("ADMIN_LOGIN_PREVIOUS_RESTORED")
    assert pg.accepts(OLD) and Path(url).read_bytes() == _url(OLD).encode()
    assert not os.path.exists(url + ".previous")


def test_restore_previous_that_fails_keeps_both_files(admin):
    pg = FakePostgres(OLD)
    url, _ = _rotation(admin, pg)
    pg.refuse = {OLD}
    with pytest.raises(db.RestoreFailed):
        db.restore_previous(url, pg.run, OWNER)
    assert Path(url).read_bytes() == _url(NEW).encode() and Path(url + ".previous").read_bytes() == _url(OLD).encode()


def test_the_previous_credential_is_discarded_only_while_the_current_one_authenticates(admin):
    pg = FakePostgres(OLD)
    url, _ = _rotation(admin, pg)
    pg.verifier = ic.scram_verifier(OLD)                    # as if the cluster lost the new verifier
    with pytest.raises(db.Refused, match="keep .previous"):
        db.discard_previous(url, pg.run, OWNER)
    assert os.path.exists(url + ".previous")
    pg.verifier = ic.scram_verifier(NEW)
    assert db.discard_previous(url, pg.run, OWNER) == "ADMIN_LOGIN_PREVIOUS_DISCARDED"
    assert not os.path.exists(url + ".previous")


class AnyWrong(set):
    """Matches every password except the two real ones: the random wrong one of the control."""
    def __contains__(self, password):
        return password not in (OLD, NEW)


@pytest.mark.parametrize("pg", [FakePostgres(outage=AnyWrong()), FakePostgres(down=True)],
                         ids=["control-times-out", "server-unreachable"])
def test_apply_needs_an_explicit_rejection_not_a_failed_connection(admin, pg):
    url, put = admin
    put("url.scram.sql", "ALTER ROLE ...;\n")
    with pytest.raises(db.Refused):
        db.apply(url, pg.run, OWNER)
    assert os.path.exists(url + ".scram.sql")


def test_rotation_treats_a_timeout_of_the_replaced_password_as_unproven_and_restores(admin):
    pg = FakePostgres(OLD)
    url, put = admin
    put("url.next", _url(NEW))
    original = pg.run

    def run(argv, **kw):                       # once the new verifier is set, the old password only times out
        pg.outage = {OLD} if pg.accepts(NEW) else set()
        return original(argv, **kw)
    with pytest.raises(db.Refused, match="ROTATION_FAILED_PREVIOUS_RESTORED"):
        db.rotate(url, run, OWNER)
    assert pg.accepts(OLD) and Path(url).read_bytes() == _url(OLD).encode() and not os.path.exists(url + ".previous")


def test_rotation_changes_nothing_while_postgres_cannot_be_reached(admin):
    pg = FakePostgres(OLD, down=True)
    url, _ = _rotation_files(admin)
    with pytest.raises(db.Refused, match="could not be reached"):
        db.rotate(url, pg.run, OWNER)
    assert not any(c[0][0] == "runuser" for c in pg.calls) and pg.accepts(OLD)
    assert Path(url + ".next").exists() and not Path(url + ".previous").exists()


def _rotation_files(admin):
    url, put = admin
    put("url.next", _url(NEW))
    put("url.next.scram.sql", "ALTER ROLE ...;\n")
    return url, put


class Interrupted(BaseException):
    """A crash or power loss at a transition (BaseException: nothing in db_login may catch it)."""


def _interrupt(monkeypatch, step):
    def stop(*args, **kwargs):
        raise Interrupted(step)
    monkeypatch.setattr(db, step, stop, raising=False)


FINAL = {"url": _url(NEW), "url.previous": _url(OLD)}


def _files(url):
    folder = Path(url).parent
    return {p.name: p.read_text() for p in folder.iterdir() if p.name.startswith("url")}


@pytest.mark.parametrize("step", ["_keep_previous", "_promote", "_cleanup"],
                         ids=["after-verifier-change", "after-previous-before-promotion", "after-promotion"])
def test_an_interrupted_rotation_resumes_to_the_same_final_state(admin, monkeypatch, step):
    pg = FakePostgres(OLD)
    url, _ = _rotation_files(admin)
    _interrupt(monkeypatch, step)
    with pytest.raises(Interrupted):
        db.rotate(url, pg.run, OWNER)
    assert pg.accepts(NEW) and Path(url + ".previous").exists() == (step != "_keep_previous")
    assert Path(url).read_text() == (_url(NEW) if step == "_cleanup" else _url(OLD))   # never without a working file
    monkeypatch.undo()
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(db, "_private_ok", lambda st, owner: True)
    assert db.rotate(url, pg.run, OWNER).startswith("ADMIN_LOGIN_ROTATED")
    assert _files(url) == FINAL and pg.accepts(NEW) and not pg.accepts(OLD)


@pytest.mark.parametrize("step", ["_keep_previous", "_promote", "_cleanup"],
                         ids=["after-verifier-change", "after-previous-before-promotion", "after-promotion"])
def test_an_interrupted_rotation_can_instead_return_to_the_previous_credential(admin, monkeypatch, step):
    pg = FakePostgres(OLD)
    url, _ = _rotation_files(admin)
    _interrupt(monkeypatch, step)
    with pytest.raises(Interrupted):
        db.rotate(url, pg.run, OWNER)
    monkeypatch.undo()
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(db, "_private_ok", lambda st, owner: True)
    if step == "_keep_previous":                         # no .previous yet: the current file is the old credential
        assert db.apply(url, pg.run, OWNER).startswith("ADMIN_LOGIN_APPLIED")
    else:
        assert db.restore_previous(url, pg.run, OWNER).startswith("ADMIN_LOGIN_PREVIOUS_RESTORED")
    assert pg.accepts(OLD) and not pg.accepts(NEW) and Path(url).read_text() == _url(OLD)
    assert not Path(url + ".previous").exists()


def test_a_new_rotation_never_overwrites_an_earlier_previous(admin):
    url, put = _rotation_files(admin)
    put("url.previous", _url("c" * 64))                 # an older rotation not yet discarded
    with pytest.raises(db.Refused, match="earlier rotation"):
        db.rotate(url, FakePostgres(OLD).run, OWNER)
    assert Path(url + ".previous").read_text() == _url("c" * 64)


def test_discarding_the_previous_needs_its_explicit_rejection(admin):
    pg = FakePostgres(OLD)
    url, _ = _rotation(admin, pg)
    pg.outage = {OLD}                                   # the previous password's check times out
    with pytest.raises(db.Refused):
        db.discard_previous(url, pg.run, OWNER)
    assert Path(url + ".previous").exists()


def test_db_login_takes_only_an_absolute_file_and_no_secret_in_argv(capsys):
    assert db.main(["db_login.py", "apply", "relative/url"]) == 2
    assert db.main(["db_login.py", "apply"]) == 2 and db.main(["db_login.py", "remove", "/x"]) == 2


@pytest.fixture
def tree(tmp_path):
    os.chmod(tmp_path, 0o755)
    (tmp_path / "etc").mkdir(mode=0o755)
    return tmp_path


def _install(tree, dest, *values, kind="stripe-key", state=None, params=None):
    return ic.install(kind, str(dest), answers(*values), owner=os.getuid(), group=os.getgid(), anchor=str(tree),
                      state=state, params=params)


def _leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.startswith(ic.TEMP_PREFIX)]


@linux_only
def test_installs_a_root_only_file_at_the_exact_name(tree):
    dest, state = tree / "etc" / "stripe_secret_key", {}
    assert _install(tree, dest, STRIPE_KEY, state=state) == "24 characters"
    st = dest.lstat()
    assert dest.read_text() == STRIPE_KEY + "\n" and oct(st.st_mode & 0o777) == "0o600"
    assert st.st_nlink == 1 and _leftovers(tree / "etc") == [] and state["published"] == [str(dest)]


@linux_only
def test_an_interruption_immediately_after_publication_is_reported_as_installed(tree, monkeypatch):
    dest, state, real_stat, real_link, linked = tree / "etc" / "key", {}, os.stat, os.link, []

    def link_then_mark(*args, **kwargs):
        real_link(*args, **kwargs)
        linked.append(True)

    def stat_after_link(*args, **kwargs):            # the first call after link(): the signal arrives here
        if linked:
            raise ic.Interrupted(2)
        return real_stat(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", link_then_mark)
    monkeypatch.setattr(ic.os, "stat", stat_after_link)
    with pytest.raises(ic.Interrupted):
        _install(tree, dest, STRIPE_KEY, state=state)
    monkeypatch.undo()
    assert linked and dest.read_text() == STRIPE_KEY + "\n" and _leftovers(tree / "etc") == []
    line, code = ic.outcome("interrupted", state)
    assert code == 3 and f"{dest} WAS INSTALLED" in line


@linux_only
def test_a_signal_during_publication_is_held_until_publication_is_recorded_and_cleaned(tree, monkeypatch):
    dest, state, real_link = tree / "etc" / "key", {}, os.link
    previous = signal.signal(signal.SIGTERM, ic._interrupted)

    def link_with_signal(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)          # arrives while held: delivered only after cleanup
        return real_link(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", link_with_signal)
    try:
        with pytest.raises(ic.Interrupted):
            _install(tree, dest, STRIPE_KEY, state=state)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert state["published"] == [str(dest)] and dest.exists() and _leftovers(tree / "etc") == []


@linux_only
@pytest.mark.parametrize("occupant", ["file", "dangling-symlink", "symlink-to-file", "directory"])
def test_an_existing_destination_of_any_kind_is_never_replaced_or_followed(tree, occupant):
    dest, target = tree / "etc" / "key", tree / "etc" / "elsewhere"
    if occupant == "file":
        dest.write_text("old\n")
    elif occupant == "dangling-symlink":
        dest.symlink_to(target)
    elif occupant == "symlink-to-file":
        target.write_text("victim\n")
        dest.symlink_to(target)
    else:
        dest.mkdir()
    state = {}
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, STRIPE_KEY, state=state)
    assert state == {} and _leftovers(tree / "etc") == []
    assert (occupant != "file" or dest.read_text() == "old\n") and (occupant != "dangling-symlink" or not target.exists())
    assert (occupant != "symlink-to-file" or target.read_text() == "victim\n")
    assert (occupant != "directory" or list(dest.iterdir()) == [])


@linux_only
def test_a_destination_that_appears_during_publication_is_not_replaced(tree, monkeypatch):
    dest, real_link = tree / "etc" / "key", os.link

    def racing_link(*args, **kwargs):
        dest.mkdir()
        return real_link(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", racing_link)
    state = {}
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, STRIPE_KEY, state=state)
    assert list(dest.iterdir()) == [] and _leftovers(tree / "etc") == [] and state == {}
    assert ic.outcome("x", state)[1] == 2


@linux_only
def test_a_symlinked_parent_is_refused(tree):
    real = tree / "real"
    real.mkdir(mode=0o755)
    (tree / "etc" / "private").symlink_to(real)
    with pytest.raises(ic.Refused, match="symlink"):
        _install(tree, tree / "etc" / "private" / "key", STRIPE_KEY)
    assert list(real.iterdir()) == []


@linux_only
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_parent_others_can_write_is_refused(tree, mode):
    os.chmod(tree / "etc", mode)
    with pytest.raises(ic.Refused, match="only root can change"):
        _install(tree, tree / "etc" / "key", STRIPE_KEY)
    assert list((tree / "etc").iterdir()) == []


@linux_only
def test_a_parent_owned_by_someone_else_is_refused(tree):
    with pytest.raises(ic.Refused, match="only root can change"):
        ic.install("stripe-key", str(tree / "etc" / "key"), answers(STRIPE_KEY), owner=os.getuid() + 1,
                   group=os.getgid(), anchor=str(tree))


@linux_only
def test_interruption_at_the_prompt_writes_nothing(tree):
    def interrupted(prompt):
        raise ic.Interrupted(2)
    state = {}
    with pytest.raises(ic.Interrupted):
        ic.install("stripe-key", str(tree / "etc" / "key"), interrupted, owner=os.getuid(), group=os.getgid(),
                   anchor=str(tree), state=state)
    assert list((tree / "etc").iterdir()) == [] and ic.outcome("interrupted", state)[1] == 2


@linux_only
@pytest.mark.parametrize("stage", ["write", "link"])
def test_interruption_before_publication_leaves_nothing(tree, monkeypatch, stage):
    def interrupt(*args, **kwargs):
        raise ic.Interrupted(15)
    monkeypatch.setattr(ic.os, "fsync" if stage == "write" else "link", interrupt)
    state = {}
    with pytest.raises(ic.Interrupted):
        _install(tree, tree / "etc" / "key", STRIPE_KEY, state=state)
    assert list((tree / "etc").iterdir()) == [] and state == {}


@linux_only
def test_postgres_login_publishes_the_url_and_the_verifier_root_only(tree):
    dest, state = tree / "etc" / "admin_url", {}
    _install(tree, dest, kind="postgres-login", state=state,
             params={"login": "kalillac_admin", "port": "5432", "database": "kalillac"})
    sql = Path(str(dest) + ".scram.sql")
    assert oct(dest.stat().st_mode & 0o777) == oct(sql.stat().st_mode & 0o777) == "0o600"
    assert state["published"] == [str(sql), str(dest)] and "SCRAM-SHA-256$" in sql.read_text()
    with pytest.raises(ic.Refused, match="already exists"):          # never a second password over the first
        _install(tree, dest, kind="postgres-login", params={"login": "a", "port": "1", "database": "d"})


# ============================================================================================ SG-2 production isolation
ORIGIN, ORIGIN6 = "203.0.113.10", "2001:db8::10"     # documentation addresses, standing in for the inventory
COUNTER = {"counter": {"packets": 0, "bytes": 0}}


def origin_rule(address=ORIGIN, index=1, packets=0, extra=(), family="ip", reject=iso.REJECT):
    return {"expr": [{"match": {"op": "==", "left": {"payload": {"protocol": family, "field": "daddr"}},
                                "right": address}}, *extra, {"counter": {"packets": packets, "bytes": 0}}, reject],
            "comment": iso.comment(index)}


def ipv6_rule(comment=iso.IPV6_COMMENT, oif=True):
    return {"expr": [{"match": {"op": "==", "left": {"meta": {"key": "nfproto"}}, "right": "ipv6"}},
                     *([{"match": {"op": "!=", "left": {"meta": {"key": "oifname"}}, "right": "lo"}}] if oif else []),
                     COUNTER, iso.REJECT], "comment": comment}


def ruleset(rules, prio=0, policy="accept", others=()):
    """nft -j list ruleset: the isolation table, the release tooling's fence, and any other chains given."""
    items = [{"table": {"family": "inet", "name": iso.TABLE}},
             {"chain": {"family": "inet", "table": iso.TABLE, "name": "output", "type": "filter", "hook": "output",
                        "prio": prio, "policy": policy}}]
    items += [{"rule": {"family": "inet", "table": iso.TABLE, "chain": "output", **r}} for r in rules]
    fence = {"family": "inet", "table": "kalillac_traffic_fence", "name": "output", "type": "filter",
             "hook": "output", "prio": 0, "policy": "accept"}
    items += [{"table": {"family": "inet", "name": "kalillac_traffic_fence"}}, {"chain": fence},
              {"rule": {"family": "inet", "table": "kalillac_traffic_fence", "chain": "output", "expr": [
                  {"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": 33}}, COUNTER,
                  {"reject": {"type": "tcp reset"}}]}}]
    for chain, rule_exprs in others:
        items.append({"chain": chain})
        items += [{"rule": {"family": chain["family"], "table": chain["table"], "chain": chain["name"], "expr": e}}
                  for e in rule_exprs]
    return {"nftables": items}


GOOD = [origin_rule(), ipv6_rule()]


def test_render_replaces_only_its_own_table_and_matches_what_check_expects():
    text = iso.render([ORIGIN, ORIGIN6])
    assert "flush" not in text and "kalillac" not in text
    assert text.splitlines()[:3] == [f"table inet {iso.TABLE}", f"delete table inet {iso.TABLE}",
                                     f"table inet {iso.TABLE} {{"]
    assert re.findall(r'comment "([^"]*)"', text) == [c for c, _ in iso.expected_rules([ORIGIN, ORIGIN6])]
    assert f"ip6 daddr {ORIGIN6} counter reject with icmpx admin-prohibited" in text


def test_the_exact_chain_alongside_the_release_fence_is_accepted():
    assert iso.counters(ruleset(GOOD), [ORIGIN]) == {ORIGIN: 0, "ipv6": 0}


NAT_LATE = ({"family": "ip", "table": "nat", "name": "out", "type": "nat", "hook": "output", "prio": 100},
            [[{"dnat": {"addr": ORIGIN}}]])
MANGLE_LATE = ({"family": "inet", "table": "m", "name": "out", "type": "filter", "hook": "output", "prio": 10},
               [[{"mangle": {"key": {"payload": {"protocol": "ip", "field": "daddr"}}, "value": ORIGIN}}]])
QUEUE_EARLY = ({"family": "inet", "table": "q", "name": "out", "type": "filter", "hook": "output", "prio": -10},
               [[{"queue": {"num": 0}}]])


@pytest.mark.parametrize("document", [
    ruleset([origin_rule(extra=[{"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                                           "right": 9999}}]), ipv6_rule()]),       # an extra match condition
    ruleset([{"expr": [{"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "daddr"}},
                                  "right": ORIGIN}}, {"accept": None}]}, *GOOD]),   # makes the reject unreachable
    ruleset([origin_rule(), ipv6_rule(oif=False)]),                                 # IPv6 rule, different expression
    ruleset([origin_rule(), {**origin_rule("203.0.113.99"), "comment": iso.IPV6_COMMENT}]),   # misleading comment
    ruleset([{**origin_rule(), "comment": "production origin 2"}, ipv6_rule()]),    # comment for another rule
    ruleset([origin_rule(reject={"reject": {"type": "tcp reset"}}), ipv6_rule()]),  # another reject
    ruleset([{"expr": [e for e in origin_rule()["expr"] if "counter" not in e], "comment": iso.comment(1)},
             ipv6_rule()]),                                                         # no counter
    ruleset([origin_rule("203.0.113.99"), ipv6_rule()]),                            # not the inventory's address
    ruleset([origin_rule()]),                                                       # no IPv6 refusal
    ruleset([*GOOD, origin_rule("203.0.113.99", 2)]),                               # an extra rule
    ruleset(GOOD, prio=10),                                                         # after the standard priority
    ruleset(GOOD, policy="drop"),
    ruleset(GOOD, others=[NAT_LATE]),                                               # dnat after the check
    ruleset(GOOD, others=[MANGLE_LATE]),                                            # daddr rewritten after the check
    ruleset(GOOD, others=[QUEUE_EARLY]),                                            # userspace before the check
], ids=["extra-match", "unreachable", "ipv6-expression", "misleading-ipv6-comment", "misleading-origin-comment",
        "other-reject", "no-counter", "other-address", "no-ipv6", "extra-rule", "late-priority", "drop-policy",
        "late-dnat", "late-daddr-mangle", "early-queue"])
def test_anything_but_the_exact_effective_isolation_is_refused(document):
    with pytest.raises(iso.NotIsolated):
        iso.counters(document, [ORIGIN])


def _chain(name, hook="output", prio=-5, family="inet", kind="filter", table="other"):
    chain = {"family": family, "table": table, "name": name, "type": kind, "prio": prio}
    return {**chain, "hook": hook} if hook else chain


SUB_DNAT = (_chain("sub", hook=None), [[{"dnat": {"addr": ORIGIN}}]])           # regular chain: no hook of its own
SUB_QUEUE = (_chain("subq", hook=None), [[{"queue": {"num": 0}}]])
DADDR = {"payload": {"protocol": "ip", "field": "daddr"}}


@pytest.mark.parametrize("others", [
    [(_chain("out"), [[{"jump": {"target": "sub"}}]]), SUB_DNAT],                  # indirect rewrite by jump
    [(_chain("out", prio=10), [[{"goto": {"target": "subq"}}]]), SUB_QUEUE],      # indirect queue by goto
    [(_chain("out"), [[{"vmap": {"key": DADDR, "data": {"set": [[ORIGIN, {"jump": {"target": "sub"}}]]}}}]]),
     SUB_DNAT],                                                                   # verdict map into a rewrite
    [(_chain("out"), [[{"jump": {"target": "sub"}}]]), (_chain("sub", hook=None), [[{"accept": None}]])],
                                                                                  # any unreviewed jump
    [(_chain("out", prio=10), [[{"queue": {"num": 0, "flags": ["bypass"]}}]])],   # a queue after the check
    [(_chain("out"), [[{"dup": {"addr": "198.51.100.1"}}]])],                     # a copy sent past netfilter
    [(_chain("nat", prio=-100, kind="nat", family="ip"), [[{"dnat": {"addr": "198.51.100.1"}}]])],  # early dnat
    [(_chain("nat", prio=-100, kind="nat", family="ip"), [])],                    # a NAT chain at all
    [(_chain("post", hook="postrouting", prio=0), [[{"mangle": {"key": DADDR, "value": ORIGIN}}]])],
    [(_chain("eg", hook="egress", family="netdev", prio=0), [[{"fwd": {"dev": "eth0"}}]])],
    [(_chain("eg", hook="egress", family="netdev", prio=0), [[{"mangle": {"key": DADDR, "value": ORIGIN}}]])],
], ids=["jump-to-dnat", "goto-to-queue", "vmap-to-dnat", "any-jump", "late-queue", "dup", "early-dnat",
        "nat-chain", "postrouting-mangle", "egress-fwd", "egress-mangle"])
def test_indirect_rewrites_queues_and_unreviewed_paths_cannot_bypass_isolation(others):
    with pytest.raises(iso.NotIsolated):
        iso.counters(ruleset(GOOD, others=others), [ORIGIN])


M = lambda left, right, op="==": {"match": {"op": op, "left": left, "right": right}}  # noqa: E731
TCP_DPORT, IP_SADDR = {"payload": {"protocol": "tcp", "field": "dport"}}, {"payload": {"protocol": "ip", "field": "saddr"}}


def test_reviewed_filter_expressions_are_accepted():
    rules = [
        [M({"ct": {"key": "state"}}, {"set": ["established", "related"]}, "in"), {"accept": None}],
        [M(IP_SADDR, {"prefix": {"addr": "10.0.0.0", "len": 8}}), COUNTER, {"drop": None}],
        [M({"meta": {"key": "l4proto"}}, "tcp"), M(TCP_DPORT, {"set": [80, 443, {"range": [8000, 8100]}]}),
         {"counter": {"packets": 3, "bytes": 180}}, {"reject": {"type": "tcp reset"}}],
        [M({"meta": {"key": "oifname"}}, "lo", "!="), {"limit": {"rate": 5, "per": "minute"}},
         {"log": {"prefix": "out "}}, {"return": None}],
        [{"counter": None}, {"reject": None}],
    ]
    for hook, family in (("output", "inet"), ("postrouting", "ip"), ("egress", "netdev")):
        chain = (_chain("c", hook=hook, family=family), rules)
        assert iso.counters(ruleset(GOOD, others=[chain]), [ORIGIN]) == {ORIGIN: 0, "ipv6": 0}


@pytest.mark.parametrize("rule,kind", [
    ([{"xt": {"type": "target", "name": "MASQUERADE"}}], {}),                       # opaque iptables-nft target
    ([{"xt": {"type": "match", "name": "owner"}}, {"accept": None}], {}),             # opaque compatibility match
    ([{"notrack": None}], {}),
    ([{"flow": {"op": "add", "flowtable": "@ft"}}], {}),                             # flow offload skips netfilter
    ([{"tproxy": {"family": "ip", "addr": "198.51.100.1", "port": 1}}], {}),
    ([{"ct helper": "ftp"}], {}),
    ([{"set": {"op": "add", "elem": {"payload": {"protocol": "ip", "field": "daddr"}}, "set": "@s"}}], {}),
    ([{"synproxy": {"mss": 1460}}], {}),
    ([M({"fib": {"result": "oif", "flags": ["daddr"]}}, "eth0")], {}),               # an unknown expression
    ([M({"payload": {"protocol": "ip", "field": "ttl"}}, 1)], {}),                    # an unreviewed field
    ([M({"meta": {"key": "skuid"}}, {"payload": {"protocol": "ip", "field": "saddr"}})], {}),   # nested right side
    ([{"counter": "named-counter"}], {}),
    ([{"log": {"group": 1}}], {}),                                                    # a copy to userspace
    ([{"reject": {"type": "icmpx", "expr": "admin-prohibited", "extra": 1}}], {}),
    ([{"accept": None, "drop": None}], {}),
    (["accept"], {}),
    ([{"accept": None}], {"kind": "route"}),                                         # route chains re-route
    ([{"accept": None}], {"kind": "unknown"}),
], ids=["xt-target", "xt-match", "notrack", "flow-offload", "tproxy", "ct-helper", "set-update", "synproxy",
        "fib", "unreviewed-field", "nested-right", "named-counter", "log-group", "reject-extra", "two-statements",
        "bare-string", "route-chain", "unknown-chain-type"])
def test_any_unreviewed_expression_or_chain_type_is_refused(rule, kind):
    chain = (_chain("c", prio=5, **kind), [rule])
    with pytest.raises(iso.NotIsolated):
        iso.counters(ruleset(GOOD, others=[chain]), [ORIGIN])


def test_plain_filter_chains_and_other_hooks_are_accepted():
    plain = (_chain("out", prio=5), [[{"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": 1000}},
                                      COUNTER, {"drop": None}]])
    inbound = (_chain("in", hook="input"), [[{"jump": {"target": "sub"}}]])       # never meets an outgoing packet
    assert iso.counters(ruleset(GOOD, others=[plain, inbound, SUB_DNAT]), [ORIGIN]) == {ORIGIN: 0, "ipv6": 0}


def _proc(tmp_path, interfaces=None, if_inet6=""):
    for name, value in (interfaces or {"all": "1", "default": "1", "lo": "1", "eth0": "1"}).items():
        path = tmp_path / "sys/net/ipv6/conf" / name
        path.mkdir(parents=True)
        (path / "disable_ipv6").write_text(value + "\n")
    (tmp_path / "net").mkdir(parents=True)
    (tmp_path / "net/if_inet6").write_text(if_inet6)
    return str(tmp_path)


def test_ipv6_is_checked_on_every_interface_and_any_address_refuses(tmp_path):
    assert iso.ipv6_disabled(_proc(tmp_path / "a"))
    assert not iso.ipv6_disabled(_proc(tmp_path / "b", {"all": "1", "default": "1", "eth1": "0"}))
    assert not iso.ipv6_disabled(_proc(tmp_path / "c", if_inet6="00000000000000000000000000000001 01 80 10 80 lo\n"))


def test_no_procedure_records_the_raw_ruleset_or_keeps_the_user_data_placeholder():
    for doc in ("deploy/release/STAGING_REHEARSAL.md", "deploy/staging/digitalocean/README.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "nft list ruleset | head" not in text and "nft list table inet staging_isolation" not in text
        assert "PRODUCTION_ORIGIN" not in text and "grep -oE 'ip daddr" not in text
    assert "PRODUCTION_ORIGIN" not in (KIT / "cloud-init.yaml").read_text()


class FakeNet:
    """A fake ruleset and network: refused IPv4 ports raise the counter, as the kernel's reject rule would."""
    def __init__(self, outcomes=None, control="connected", unrelated_raises=False, ipv6="Network is unreachable",
                 rules=None):
        self.packets, self.outcomes, self.control = 0, outcomes or {}, control
        self.unrelated_raises, self.ipv6, self.rules = unrelated_raises, ipv6, rules

    def run(self, *args, **kwargs):
        net = self

        class Out:
            returncode = 0
            stdout = json.dumps(ruleset(net.rules or [origin_rule(packets=net.packets), ipv6_rule()]))
        return Out()

    def connect(self, address, port):
        if address == ORIGIN:
            outcome, counted = self.outcomes.get(port, ("No route to host", True))
            self.packets += counted
            return outcome
        if ":" in address:
            return self.ipv6
        if (address, port) == iso.UNRELATED_FAILURE:
            self.packets += self.unrelated_raises
            return "timeout"
        return self.control


def _probe(net, tmp_path, proc=None):
    lines = []
    ok = iso.probe(lambda: [ORIGIN], net.run, net.connect, proc=proc or _proc(tmp_path / "p"), out=lines.append)
    assert not any(ORIGIN in line for line in lines)        # evidence never names the address
    return ok, lines


def test_probe_proves_isolation_only_when_each_refusal_raises_the_origin_counter(tmp_path):
    ok, lines = _probe(FakeNet(), tmp_path)
    assert ok and sum("refused by isolation" in line for line in lines) == len(iso.PORTS)


def test_probe_runs_the_full_check_first_and_stops_on_a_wrong_ruleset(tmp_path):
    with pytest.raises(iso.NotIsolated):
        _probe(FakeNet(rules=[origin_rule()]), tmp_path)
    with pytest.raises(iso.NotIsolated, match="IPv6"):
        _probe(FakeNet(), tmp_path, _proc(tmp_path / "q", {"all": "0"}))


@pytest.mark.parametrize("net,needle", [
    (FakeNet({5432: ("Connection timed out", False)}), "port 5432: UNEXPLAINED"),
    (FakeNet({443: ("connected", False)}), "port 443: REACHABLE"),
    (FakeNet(unrelated_raises=True), "negative control"),
    (FakeNet(control="timeout"), "positive control"),
    (FakeNet(ipv6="connected"), "IPv6 control"),
], ids=["unrelated-failure", "reachable", "misattributed-control", "general-outage", "ipv6-reachable"])
def test_probe_fails_on_every_unexplained_or_reachable_case(net, needle, tmp_path):
    ok, lines = _probe(net, tmp_path)
    assert not ok and any(needle in line for line in lines)


def test_units_gate_every_start_on_deadline_isolation_and_providers():
    guards = (KIT / "units/10-staging-guards.conf").read_text()
    pre = re.findall(r"^ExecStartPre=\+/usr/bin/python3 -I /usr/local/lib/kalillac-staging/(\S+ \S+)$", guards, re.M)
    assert pre == ["staging_deadline.py admit", "staging_isolation.py check", "provider_gate.py startcheck"]
    tunnel = (KIT / "units/cloudflared-staging.service").read_text()
    assert re.findall(r"kalillac-staging/(\S+ \S+)$", tunnel, re.M) == ["staging_deadline.py admit",
                                                                         "staging_isolation.py check"]
    assert "LoadCredential=tunnel-token:/etc/cloudflared/tunnel-token" in tunnel
    assert "--token-file %d/tunnel-token" in tunnel and not re.search(r"--token\s", tunnel)
    service = " ".join(line for line in (KIT / "units/staging-isolation.service").read_text().splitlines()
                       if not line.startswith("#"))
    assert "ExecStop" not in service and "flush" not in service


def test_cloud_init_keeps_ipv6_and_forwarding_off_and_never_flushes_the_ruleset():
    text = (KIT / "cloud-init.yaml").read_text()
    assert "flush ruleset" not in text and "[systemctl, mask, nftables.service]" in text
    assert "net.ipv6.conf.all.disable_ipv6 = 1" in text and "net.ipv6.conf.default.disable_ipv6 = 1" in text
    for line in ("AllowAgentForwarding no", "AllowTcpForwarding no", "AllowStreamLocalForwarding no"):
        assert line in text
    assert "ssh -a -o ForwardAgent=no -o IdentitiesOnly=yes -o IdentityAgent=none" in \
        (KIT / "README.md").read_text(encoding="utf-8")


# ============================================================================== SG-3 billable providers and the tooling
KEYS = {"OPENAI_API_KEY": "sk-test", "BRAVE_API_KEY": "b", "TAVILY_API_KEY": "tvly-x"}
C1 = {**{name: "true" for name in gate.REQUIRED_ON}, **{n: str(v) for n, v in gate.APPROVED_MAX.items()},
      **{n: str(v) for n, v in gate.APPROVED_MIN_PRICE.items()}}
N1 = {"KALILLAC_DB_ENABLED": "true"}        # the dormant launch release: no safeguards


def test_a_start_without_provider_keys_is_not_billable_and_proceeds():
    assert gate.startcheck(N1).startswith("PROVIDERS_NOT_ATTACHED")
    assert gate.startcheck({**N1, "OPENAI_API_KEY": "  "}).startswith("PROVIDERS_NOT_ATTACHED")


@pytest.mark.parametrize("environ,match", [
    ({**N1, **KEYS}, "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED is not on"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD": "0.51"}, "above the approved 0.50"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_MONTH_OPENAI_LIMIT_USD": "1"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD": "0.21"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_PRICE_OPENAI_OUTPUT_USD_PER_MTOK": "0.10"}, "below the approved price"),
    ({**{k: v for k, v in C1.items() if k != "KALILLAC_FINANCE_DAY_BRAVE_LIMIT_USD"}, **KEYS}, "missing"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_TAVILY_LIMIT_USD": "NaN"}, "not a finite"),
])
def test_a_start_with_a_provider_key_and_no_approved_safeguards_is_refused(environ, match):
    with pytest.raises(gate.Refused, match=match):
        gate.startcheck(environ)


GUARD_PRE = [line.split("=+", 1)[1].split() for line in (KIT / "units/10-staging-guards.conf").read_text().splitlines()
             if line.startswith("ExecStartPre=+")]           # the reviewed guard commands, from the drop-in itself


class FakeSystem:
    """systemd for the application unit: `systemctl show` for the running process, and the D-Bus properties that
    envcheck.next_start_environment composes the next start from."""
    def __init__(self, tmp_path, environ, cgroup_unit=gate.UNIT, pids=("4242", "4242"), env_files=(),
                 environment=(), manager=(), props=None, credentials=None, handed=None, mounts=()):
        self.proc, self.pids, self.calls = tmp_path / "proc", list(pids), []
        self.env_files, self.environment, self.manager = list(env_files), list(environment), list(manager)
        self.props = {"PassEnvironment": [], "UnsetEnvironment": [], "PAMName": "", "LoadCredential": [],
                      "LoadCredentialEncrypted": [], "SetCredential": [], "SetCredentialEncrypted": [],
                      "ImportCredential": [],
                      "ExecStartPre": [[argv[0], argv, False, 0, 0, 0, 0, 0, 0, 0] for argv in GUARD_PRE],
                      "ExecStartPreEx": [[argv[0], argv, ["privileged"], 0, 0, 0, 0, 0, 0, 0] for argv in GUARD_PRE],
                      **(props or {})}
        self.credentials, self.gate_keys = credentials, gate.KEYS_FILE
        tmp_path.mkdir(parents=True, exist_ok=True)
        (self.proc / "1").mkdir(parents=True, exist_ok=True)              # systemd's mounts (bind mounts show here)
        escape = lambda p: str(p).replace("\\", "\\134").replace(" ", "\\040")      # noqa: E731  (mountinfo)
        (self.proc / "1" / "mountinfo").write_bytes("".join(
            f"{n} 1 8:1 / {escape(point)} rw - ext4 /dev/vda1 rw\n" for n, point in enumerate(["/", *mounts], 20)).encode())
        self.keys = tmp_path / "provider-keys.env"
        self.keys.write_bytes("".join(f"{k}={v}\n" for k, v in KEYS.items()).encode())
        for pid in set(pids):
            (self.proc / pid).mkdir(parents=True, exist_ok=True)
            (self.proc / pid / "cgroup").write_bytes(f"0::/system.slice/{cgroup_unit}\n".encode())
            (self.proc / pid / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in environ.items()))
            (self.proc / pid / "stat").write_bytes(f"{pid} (python3) S {' '.join(['0'] * 18)} 777 0\n".encode())
            if handed is not None:                    # the copies systemd handed it, in its own mount namespace
                folder = self.proc / pid / "root" / "run" / "credentials" / gate.UNIT
                folder.mkdir(parents=True, exist_ok=True)
                for name, content in handed.items():
                    (folder / name).write_bytes(content.encode())
        self.base, self.state = tmp_path / "systemd", str(tmp_path / "gate.pid")
        (self.base / (gate.UNIT + ".d")).mkdir(parents=True)
        self.envcheck = _load(RELEASE / "envcheck.py", "envcheck_for_gate")
        self.envcheck.bus = self.bus
        self.envcheck.bus_typed = lambda *args: {"type": "a(sasasttttuii)", "data": self.props[args[-1]]}

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        system = self

        class Out:
            stdout = ""
        if argv[1] == "show" and "EnvironmentFiles" in argv:          # what systemctl show prints of the same
            files = " ".join(f"{p} (ignore_errors={'yes' if i else 'no'})" for p, i in system.env_files)
            env = " ".join(f'"{e}"' if " " in e else e for e in system.environment)
            Out.stdout = f"EnvironmentFiles={files}\nEnvironment={env}\nDropInPaths=\n"
        elif argv[1] == "show":
            pid = system.pids.pop(0) if len(system.pids) > 1 else system.pids[0]     # the last one stays
            Out.stdout = f"LoadState=loaded\nActiveState=active\nMainPID={pid}\n"
        return Out()

    def bus(self, *args):
        if args[0] == "call":
            return ["/org/freedesktop/systemd1/unit/app"]
        _, _, path, interface, name = args
        if interface.endswith(".Manager"):
            return list(self.manager)
        return {"EnvironmentFiles": [[p, i] for p, i in self.env_files], "Environment": list(self.environment),
                **self.props}[name]

    def _with_envcheck(self, call):
        had = hasattr(gate, "_envcheck")
        original = getattr(gate, "_envcheck", None)
        gate._envcheck = lambda: self.envcheck
        try:
            return call()
        finally:
            if had:
                gate._envcheck = original
            else:
                del gate._envcheck

    def attach(self):
        return gate.attach(run=self.run, proc=str(self.proc), base=str(self.base), state=self.state,
                           check_keys=lambda path: None)

    def verify(self):
        return gate.verify(keys=str(self.keys), run=self.run, proc=str(self.proc), state=self.state,
                           check_keys=lambda path: None)

    def _extra(self, function):
        """The allowlist, owner and credentials directory of this fake, where the gate accepts them."""
        import inspect
        accepted = inspect.signature(function).parameters
        extra = {"credentials": self.credentials, "owner": OWNER}
        return {k: v for k, v in extra.items() if k in accepted and v is not None}

    def detach(self):
        return self._with_envcheck(lambda: gate.detach(keys=self.gate_keys, run=self.run, proc=str(self.proc),
                                                       base=str(self.base), state=self.state,
                                                       **self._extra(gate.detach)))

    def verify_detached(self):
        return self._with_envcheck(lambda: gate.verify_detached(keys=self.gate_keys, run=self.run,
                                                                proc=str(self.proc), state=self.state,
                                                                **self._extra(gate.verify_detached)))


def test_attach_refuses_while_the_running_process_is_n1_and_attaches_nothing(tmp_path):
    system = FakeSystem(tmp_path, N1)
    with pytest.raises(gate.Refused, match="not on"):
        system.attach()
    assert not Path(gate.dropin_path(base=str(system.base))).exists()


def test_attach_then_verify_proves_the_restart_and_the_ceilings(tmp_path):
    system = FakeSystem(tmp_path, C1)
    assert system.attach().startswith("PROVIDER_KEYS_ATTACHED_PENDING_RESTART")
    assert f"EnvironmentFile={gate.KEYS_FILE}" in Path(gate.dropin_path(base=str(system.base))).read_text()
    assert Path(system.state).read_text().strip() == "4242" and ["systemctl", "daemon-reload"] in system.calls
    restarted = FakeSystem(tmp_path / "after", {**C1, **KEYS}, pids=("5151", "5151"))
    restarted.state = system.state
    assert restarted.verify().startswith("PROVIDERS_ENABLED_UNDER_SAFEGUARDS")


@pytest.mark.parametrize("environ,pid,match", [
    ({**C1, **KEYS}, "4242", "no restart happened"),
    (C1, "5151", "OPENAI_API_KEY is missing"),
    ({**C1, **KEYS, "TAVILY_API_KEY": ""}, "5151", "TAVILY_API_KEY is missing"),
    ({**C1, **KEYS, "BRAVE_API_KEY": "b-other"}, "5151", "BRAVE_API_KEY in the restarted process is not the installed"),
    ({**C1, **KEYS, "OPENAI_API_KEY": "sk-tes"}, "5151", "OPENAI_API_KEY in the restarted process is not"),
    ({**N1, **KEYS}, "5151", "not on")])
def test_verify_refuses_without_a_restart_keys_or_ceilings(tmp_path, environ, pid, match):
    Path(tmp_path / "gate.pid").write_text("4242\n")
    system = FakeSystem(tmp_path / "s", environ, pids=(pid, pid))
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused, match=match):
        system.verify()


@pytest.mark.parametrize("cgroup_unit,pids,match", [("other.service", ("4242", "4242"), "does not belong"),
                                                    (gate.UNIT, ("4242", "4243"), "restarted while")])
def test_attach_reads_only_the_units_own_unchanged_process(tmp_path, cgroup_unit, pids, match):
    with pytest.raises(gate.Refused, match=match):
        FakeSystem(tmp_path, C1, cgroup_unit, pids).attach()


def test_the_key_values_are_compared_but_never_shown(tmp_path, capsys):
    Path(tmp_path / "gate.pid").write_text("4242\n")
    system = FakeSystem(tmp_path / "s", {**C1, **KEYS, "TAVILY_API_KEY": "tvly-wrong"}, pids=("5151", "5151"))
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused) as refused:
        system.verify()
    assert not any(value in str(refused.value) for value in (*KEYS.values(), "tvly-wrong"))


def test_detach_proves_the_next_start_names_no_key_file(tmp_path):
    system = FakeSystem(tmp_path, C1, pids=("4242",) * 4)
    system.attach()
    assert system.detach().startswith("PROVIDER_KEYS_DETACHED")
    assert not Path(gate.dropin_path(base=str(system.base))).exists()
    assert Path(system.state).read_text().split() == ["detached", "4242"]


def _other_env(tmp_path, text):
    path = tmp_path / "other.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path.as_posix(), False


@pytest.mark.parametrize("make,match", [
    (lambda t: {"env_files": [(gate.KEYS_FILE, False)]}, "provider key file"),
    (lambda t: {"env_files": [(gate.KEYS_FILE, True)]}, "provider key file"),
    (lambda t: {"environment": ["LANG=C", "BRAVE_API_KEY=x"]}, "BRAVE_API_KEY"),
    (lambda t: {"environment": ["LANG=C", "OPENAI_API_KEY=a b"]}, "OPENAI_API_KEY"),      # quoted by systemctl show
    (lambda t: {"env_files": [_other_env(t, "# OPENAI_API_KEY=\nexport OPENAI_API_KEY=x\n")]}, "EnvironmentFile"),
    (lambda t: {"env_files": [_other_env(t, "LANG=C\nTAVILY_API_KEY = 'x'\n")]}, "TAVILY_API_KEY"),
    (lambda t: {"manager": ["PATH=/usr/bin", "OPENAI_API_KEY=x"]}, "OPENAI_API_KEY"),      # systemctl set-environment
    (lambda t: {"props": {"PassEnvironment": ["OPENAI_API_KEY"]}}, "PassEnvironment"),
    (lambda t: {"props": {"UnsetEnvironment": ["LANG"]}}, "UnsetEnvironment"),
    (lambda t: {"props": {"PAMName": "login"}}, "PAMName"),
    (lambda t: {"props": {"ExecStartPre": [["/bin/sh", ["/bin/sh", "-c", "cp /root/k /etc/x.env"], False,
                                            0, 0, 0, 0, 0, 0, 0]]}}, "ExecStartPre"),
    (lambda t: {"props": {"LoadCredential": [["openai_api_key", "/etc/kalillac-rehearsal/private/x"]]}}, "credential"),
    (lambda t: {"props": {"LoadCredential": [["k", gate.KEYS_FILE]]}}, "credential"),
    (lambda t: {"props": {"SetCredential": [["tavily", [1, 2]]]}}, "credential"),
    (lambda t: {"props": {"ImportCredential": ["brave*"]}}, "credential"),
    (lambda t: {"props": {"LoadCredential": [["db_backup", "/etc/kalillac-rehearsal/private/app"]]}}, "credential"),
    (lambda t: {"props": {"SetCredential": [["kalillac_db_password", [1]]]}}, "credential"),
    (lambda t: {"props": {"LoadCredentialEncrypted": [["stripe_secret_key", "/etc/x.cred"]]}}, "credential"),
    (lambda t: {"props": {"ImportCredential": ["kalillac_db_password"]}}, "credential"),
], ids=["key-file", "key-file-optional", "environment", "environment-quoted", "env-file-syntax", "env-file-spaces",
        "manager-environment", "pass-environment", "unset-environment", "pam", "unreviewed-pre",
        "credential-id", "credential-key-file", "set-credential", "import-credential", "unreviewed-id",
        "set-credential-reviewed-id", "encrypted-credential", "import-reviewed-id"])
def test_detach_refuses_while_any_part_of_the_next_start_still_carries_a_key(tmp_path, make, match):
    system = FakeSystem(tmp_path, C1, **make(tmp_path / "x"))
    with pytest.raises(gate.Refused, match=match):
        system.detach()
    assert not Path(system.state).exists()             # nothing recorded as detached


def test_detach_reports_success_only_with_the_complete_next_start_composed(tmp_path):
    """The reviewed guard commands, other settings, the manager's own environment and unrelated credentials are
    all accepted; the result is the composed environment, not a text search."""
    other = _other_env(tmp_path / "x", "LANG=C\nKALILLAC_DB_ENABLED=true\n")
    system = FakeSystem(tmp_path, C1, env_files=[other], environment=["TZ=UTC"], manager=["PATH=/usr/bin"])
    assert system.detach().startswith("PROVIDER_KEYS_DETACHED")


def test_verify_detached_composes_the_next_start_too(tmp_path):
    Path(tmp_path / "gate.pid").write_text("detached 4242\n")
    system = FakeSystem(tmp_path / "s", C1, pids=("5151", "5151"), manager=["BRAVE_API_KEY=x"])
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused, match="BRAVE_API_KEY"):
        system.verify_detached()


def test_the_gate_admits_exactly_the_guard_commands_and_envcheck_still_refuses_any_other(tmp_path):
    system = FakeSystem(tmp_path, C1)
    assert [list(a) for a in system.envcheck.STAGING_GUARD_PRE] == GUARD_PRE      # one list: envcheck's
    with pytest.raises(system.envcheck.Refuse, match="ExecStartPre"):    # the release tooling's default: unchanged
        system.envcheck.next_start_environment(gate.UNIT)


def test_the_gate_reuses_the_release_tooling_s_envcheck_and_b4_installs_it():
    module = gate._envcheck()
    assert Path(module.__file__).resolve() == (RELEASE / "envcheck.py").resolve()
    assert "reviewed_pre" in module.next_start_environment.__code__.co_varnames
    probe = gate._credential_probe()             # the process-specific copy check, shared with stripe-process
    assert Path(probe.__file__).resolve() == (RELEASE / "credential_probe.py").resolve()
    assert "handed_copy" in probe.cmd_stripe_process.__code__.co_names
    install = [line for line in (KIT / "README.md").read_text(encoding="utf-8").splitlines()
               if "/usr/local/lib/kalillac-staging/" in line and line.strip().startswith("install -o root")]
    assert install and "../../release/envcheck.py" in install[0] and "provider_gate.py" in install[0]
    assert "../../release/credential_probe.py" in install[0]


def test_a_commented_key_name_in_another_env_file_is_not_a_key(tmp_path):
    system = FakeSystem(tmp_path, C1, env_files=[_other_env(tmp_path / "x", "# OPENAI_API_KEY=\nLANG=C\n")])
    assert system.detach().startswith("PROVIDER_KEYS_DETACHED")


@pytest.mark.parametrize("environ,pid,match", [
    (C1, "4242", "still the one that held the keys"),
    ({**C1, "OPENAI_API_KEY": ""}, "5151", "still has OPENAI_API_KEY"),
    ({**C1, **KEYS}, "5151", "still has"),
])
def test_verify_detached_requires_a_new_process_without_any_key_name(tmp_path, environ, pid, match):
    Path(tmp_path / "gate.pid").write_text("detached 4242\n")
    system = FakeSystem(tmp_path / "s", environ, pids=(pid, pid))
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused, match=match):
        system.verify_detached()


def test_verify_detached_needs_a_detach_record(tmp_path):
    Path(tmp_path / "gate.pid").write_text("4242\n")                                 # an attach record
    system = FakeSystem(tmp_path / "s", C1, pids=("5151", "5151"))
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused, match="no detach record"):
        system.verify_detached()


def test_the_whole_provider_sequence_from_n1_to_detached(tmp_path, portable):
    """N1 (no keys) -> C1b -> attach -> the tooling's restart under C1-staging-providers -> verify -> later starts
    (C2/C3, the fenced restore handoff) admitted with the safeguards -> detach -> restart -> verify-detached; a start
    without the safeguards that still has the keys is refused at every point."""
    assert gate.startcheck(N1).startswith("PROVIDERS_NOT_ATTACHED")                 # N1 runs without keys
    with pytest.raises(gate.Refused, match="not on"):
        FakeSystem(tmp_path / "n1", N1).attach()                                     # not before C1b
    c1 = FakeSystem(tmp_path / "c1", C1)
    assert c1.attach().startswith("PROVIDER_KEYS_ATTACHED_PENDING_RESTART")
    envcheck = _load(RELEASE / "envcheck.py", "envcheck")
    assert envcheck.compare({**C1, **KEYS}, C1, set(), set(_profile(STAGING_PROFILE)["PROFILE_CHANGES"].split())) == []
    assert gate.startcheck({**C1, **KEYS}).startswith("PROVIDERS_UNDER_SAFEGUARDS")           # the restart is admitted
    restarted = FakeSystem(tmp_path / "c1b", {**C1, **KEYS}, pids=("5151",) * 6)
    restarted.state, restarted.base = c1.state, c1.base
    assert restarted.verify().startswith("PROVIDERS_ENABLED_UNDER_SAFEGUARDS")
    assert gate.startcheck({**C1, **KEYS, "KALILLAC_C3": "1"}).startswith("PROVIDERS_UNDER_SAFEGUARDS")   # C2/C3, RH-1
    with pytest.raises(gate.Refused):
        gate.startcheck({**N1, **KEYS})                                              # no safeguards: refused
    assert restarted.detach().startswith("PROVIDER_KEYS_DETACHED")
    paths = _creds(tmp_path / "c")
    clean = FakeSystem(tmp_path / "clean", {**C1, "CREDENTIALS_DIRECTORY": f"/run/credentials/{gate.UNIT}"},
                       pids=("6161",) * 3, props=_load_creds(paths), credentials=paths, handed=_contents(paths))
    clean.state = restarted.state
    assert clean.verify_detached().startswith("PROVIDER_KEYS_ABSENT")


def test_no_procedure_rolls_back_below_c1_with_the_keys():
    for doc in (RELEASE / "STAGING_REHEARSAL.md", KIT / "README.md"):
        text = doc.read_text(encoding="utf-8")
        assert "Before any rollback below C1" not in text and "before any rollback" not in text.lower()
        assert "verify-detached" in text and "restore-handoff" in text
    assert "before any rollback" not in (KIT / "provider_gate.py").read_text().lower()


@linux_only
@pytest.mark.parametrize("content,ok", [("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\nTAVILY_API_KEY=c\n", True),
                                        ("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\n", False),
                                        ("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\nTAVILY_API_KEY=c\nKALILLAC_X=1\n", False)])
def test_the_key_file_holds_exactly_the_names_the_staging_profile_allows(tmp_path, content, ok):
    path = tmp_path / "keys.env"
    path.write_text(content)
    os.chmod(path, 0o600)
    if ok:
        gate.keys_file_ok(str(path), owner=os.getuid())
    else:
        with pytest.raises(gate.Refused, match="exactly"):
            gate.keys_file_ok(str(path), owner=os.getuid())


def _profile(path):
    return dict(line.split("=", 1) for line in Path(path).read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#"))


STAGING_PROFILE = KIT / "profiles/C1-staging-providers.env.template"
C1_PROFILE = RELEASE / "profiles/C1-commercial.env.template"


def test_the_staging_profile_is_c1_with_only_the_three_keys_allowed_to_change():
    staging, c1 = _profile(STAGING_PROFILE), _profile(C1_PROFILE)
    assert staging.pop("PROFILE_CHANGES").split() == list(gate.PROVIDER_KEYS)
    assert staging.pop("PROFILE_TITLE") != c1.pop("PROFILE_TITLE")
    c1.pop("PROFILE_CHANGES")
    assert staging == c1


def test_no_production_profile_lets_a_provider_key_change():
    for template in (RELEASE / "profiles").glob("*.env.template"):
        assert not set(_profile(template).get("PROFILE_CHANGES", "").split()) & set(gate.PROVIDER_KEYS), template


def test_the_tooling_admits_attaching_keys_only_through_the_staging_profile():
    envcheck = _load(RELEASE / "envcheck.py", "envcheck")
    running = {**C1, "KALILLAC_DB_ENABLED": "true"}
    next_start = {**running, **KEYS}
    with pytest.raises(envcheck.Refuse, match="pending change"):        # C1's own changes: refused (the defect)
        envcheck.compare(next_start, running, set(), set(_profile(C1_PROFILE)["PROFILE_CHANGES"].split()))
    assert envcheck.compare(next_start, running, set(), set(_profile(STAGING_PROFILE)["PROFILE_CHANGES"].split())) == []


@pytest.mark.skipif(BASH is None, reason="bash")
def test_the_staging_profile_parses_with_the_tooling_s_own_parser(tmp_path):
    path = tmp_path / "C1-staging-providers.env"
    path.write_bytes(STAGING_PROFILE.read_bytes().replace(b"<40-hex RELEASE_COMMIT of N1>", b"a" * 40))
    script = 'source "$1"; read_profile "$2"; echo "OK $PROFILE_NAME $PROFILE_CHANGES"'
    done = subprocess.run([BASH, "-c", script, "x", (RELEASE / "lib.sh").as_posix(), path.as_posix()],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "OK C1 OPENAI_API_KEY BRAVE_API_KEY TAVILY_API_KEY", done.stderr


def test_the_global_ceiling_is_the_approved_fifty_cents():
    assert gate.GLOBAL_CEILING == td.AI_CAP == max(gate.APPROVED_MAX.values())


# ========================================================================================== SG-4 deadline and teardown
NOW = 1796636000.0        # 2026-12-07T09:33:20Z


def test_no_service_starts_after_the_authorized_expiry():
    assert sd.admit(NOW + 3600, NOW).startswith("DEADLINE_ADMITTED")
    with pytest.raises(sd.Refused, match="window has ended"):
        sd.admit(NOW, NOW)


DOWN = "LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"


class FakeUnits:
    def __init__(self, after_stop, returncode=0):
        self.after_stop, self.calls, self.returncode = after_stop, [], returncode

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        units = self

        class Out:
            stdout, returncode = "", 0
        if argv[1] == "show":
            Out.stdout, Out.returncode = units.after_stop[argv[2]], units.returncode
        return Out()


def test_containment_is_reported_only_after_each_service_is_verified_down():
    stopped = FakeUnits({u: DOWN for u in sd.UNITS})
    assert sd.enforce(NOW, NOW, stopped.run).startswith("DEADLINE_CONTAINED")
    assert stopped.calls[0] == ["systemctl", "stop", *sd.UNITS]
    failed = FakeUnits({u: DOWN.replace("inactive", "failed").replace("dead", "failed") for u in sd.UNITS})
    assert sd.enforce(None, NOW, failed.run).startswith("DEADLINE_CONTAINED")       # no valid record: contain
    early = FakeUnits({})
    assert sd.enforce(NOW + 60, NOW, early.run) == "DEADLINE_NOT_REACHED" and early.calls == []


@pytest.mark.parametrize("app,returncode", [
    ("LoadState=loaded\nActiveState=deactivating\nSubState=stop-sigterm\nMainPID=777\n", 0),   # still running
    ("LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=777\n", 0),    # inactive, but a main process
    ("LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=\n", 0),       # no explicit "no process"
    ("LoadState=loaded\nActiveState=inactive\nMainPID=0\n", 0),                      # incomplete status
    ("", 0),                                                                          # nothing shown
    (DOWN, 1),                                                                        # the inspection failed
    ("LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=0\n", 0),
], ids=["deactivating", "main-process", "empty-pid", "incomplete", "empty", "show-failed", "active"])
def test_containment_needs_explicit_evidence_from_a_successful_inspection(app, returncode):
    units = FakeUnits({sd.UNITS[0]: DOWN, sd.UNITS[1]: app}, returncode)
    with pytest.raises(sd.Refused, match="not shown to be down after the stop"):
        sd.enforce(NOW, NOW, units.run)


CREATED_TEXT = "2026-12-07T09:00:00Z"
CREATED_AT = 1796634000            # CREATED_TEXT as epoch seconds; NOW is 33 minutes 20 seconds later


def _receipt(tmp_path, when="2026-12-07T09:04:10Z"):
    path = tmp_path / "receipt"
    path.write_bytes(f"KALILLAC_STAGING_CLOUD_INIT_DONE {when}\n".encode())
    return str(path)


def test_the_deadline_is_anchored_to_the_recorded_creation_time_not_the_boot(tmp_path):
    assert sd.instant(CREATED_TEXT, "t") == CREATED_AT
    path = str(tmp_path / "deadline")
    out = sd.record(CREATED_TEXT, NOW, path, _receipt(tmp_path))
    assert out == "DEADLINE_RECORDED: containment 2026-12-11T05:00Z, expiry 2026-12-11T09:00Z"
    assert Path(path).read_bytes() == (f"created={CREATED_TEXT}\ncontainment={CREATED_AT + 92 * 3600}\n"
                                       f"expiry={CREATED_AT + 96 * 3600}\n").encode()
    with pytest.raises(sd.Refused, match="never re-anchored"):
        sd.record("2026-12-07T09:01:00Z", NOW, path, _receipt(tmp_path))           # never extended


@pytest.mark.parametrize("created,receipt,match", [
    ("2026-12-07T09:10:00Z", "2026-12-07T09:04:10Z", "first boot"),                 # after the boot it caused
    ("2026-12-07T06:00:00Z", "2026-12-07T09:04:10Z", "first boot"),                 # hours earlier: an invented time
    ("2026-12-07T09:40:00Z", "2026-12-07T09:41:00Z", "in the future"),
    ("2026-12-07T09:00:00", "2026-12-07T09:04:10Z", "ending in Z"),
    ("2026-02-30T09:00:00Z", "2026-12-07T09:04:10Z", "not a valid"),
    ("2025-12-07T09:00:00Z", "2026-12-07T09:04:10Z", "before December 2026"),
    (CREATED_TEXT, None, "receipt is missing"),
    (CREATED_TEXT, "2026-12-07T25:00:00Z", "not a valid"),
])
def test_a_missing_or_inconsistent_creation_time_is_never_recorded(tmp_path, created, receipt, match):
    path = tmp_path / "deadline"
    receipt_path = _receipt(tmp_path, receipt) if receipt else str(tmp_path / "none")
    with pytest.raises(sd.Refused, match=match):
        sd.record(created, NOW, str(path), receipt_path)
    assert not path.exists()


def _stored(tmp_path, text):
    path = tmp_path / "deadline"
    path.write_bytes(text.encode())
    os.chmod(path, 0o644)
    return str(path)


GOOD_RECORD = f"created={CREATED_TEXT}\ncontainment={CREATED_AT + 92 * 3600}\nexpiry={CREATED_AT + 96 * 3600}\n"


@linux_only
def test_a_consistent_record_gives_containment_at_creation_plus_92_hours(tmp_path):
    path = _stored(tmp_path, GOOD_RECORD)
    assert sd.read_deadline(path, NOW, _receipt(tmp_path), owner=os.getuid()) == CREATED_AT + 92 * 3600


@linux_only
@pytest.mark.parametrize("text,match", [
    ("", "incomplete"),
    (str(int(NOW) + 3600), "incomplete"),                                            # the old boot-time format
    (GOOD_RECORD.replace(f"expiry={CREATED_AT + 96 * 3600}\n", ""), "incomplete"),
    (GOOD_RECORD + "extended=1\n", "incomplete"),
    (GOOD_RECORD.replace(str(CREATED_AT + 92 * 3600), str(CREATED_AT + 95 * 3600)), "inconsistent"),
    (GOOD_RECORD.replace(str(CREATED_AT + 96 * 3600), str(CREATED_AT + 120 * 3600)), "inconsistent"),
    (GOOD_RECORD.replace(CREATED_TEXT, "2026-12-07T11:00:00Z"), "inconsistent"),     # moved creation, old sums
])
def test_a_missing_incomplete_or_inconsistent_record_is_refused(tmp_path, text, match):
    with pytest.raises(sd.Refused, match=match):
        sd.read_deadline(_stored(tmp_path, text), NOW, _receipt(tmp_path), owner=os.getuid())


@linux_only
def test_a_record_others_could_change_or_no_record_is_refused(tmp_path):
    path = _stored(tmp_path, GOOD_RECORD)
    os.chmod(path, 0o666)
    with pytest.raises(sd.Refused, match="root-owned"):
        sd.read_deadline(path, NOW, _receipt(tmp_path), owner=os.getuid())
    with pytest.raises(sd.Refused, match="no deadline is recorded"):
        sd.read_deadline(str(tmp_path / "none"), NOW, _receipt(tmp_path), owner=os.getuid())


def test_without_a_valid_record_admit_refuses_and_enforce_contains(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sd, "DEADLINE_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(sd, "read_deadline", lambda **kw: (_ for _ in ()).throw(sd.Refused("no deadline")))
    assert sd.main(["x", "admit"]) == 2 and "DEADLINE_REFUSED" in capsys.readouterr().out
    units = FakeUnits({u: DOWN for u in sd.UNITS})
    assert sd.main(["x", "enforce"], units.run) == 0 and units.calls[0][1] == "stop"
    stuck = FakeUnits({u: DOWN for u in sd.UNITS}, returncode=1)
    assert sd.main(["x", "enforce"], stuck.run) == 1


def test_the_deadline_timer_and_cloud_init_never_destroy_and_cloud_init_writes_no_deadline():
    text = (KIT / "cloud-init.yaml").read_text()
    runcmd = text.split("runcmd:")[1]
    assert "/etc/staging-deadline" not in "".join(l for l in runcmd.splitlines() if not l.lstrip().startswith("#"))
    assert "date -u -d" not in text and "staging-deadline.timer" not in runcmd
    assert "KALILLAC_STAGING_CLOUD_INIT_DONE" in runcmd
    readme = (KIT / "README.md").read_text(encoding="utf-8")
    assert readme.index("staging_deadline.py record <created>") < readme.index("enable --now staging-isolation")
    assert "staging_deadline.py enforce" in (KIT / "units/staging-deadline.service").read_text()
    for path in [KIT / "cloud-init.yaml", *KIT.glob("units/*"), KIT / "staging_deadline.py"]:
        assert not re.search(r"doctl|api\.digitalocean\.com|DIGITALOCEAN_TOKEN", path.read_text()), path


CREATED = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 12, tzinfo=timezone.utc)
EMPTY = {"billable": {kind: [] for kind in td.BILLABLE}, "free": {kind: [] for kind in td.FREE}}


def record(**changes):
    base = {"droplet_id": "123", "created": "2026-12-07T09:00:00Z", "destroyed": "2026-12-10T08:00:00Z",
            "droplet_lookup": "not_found", "production_droplet_unchanged": True, "invoice_usd": None, **EMPTY}
    return {**base, **changes}


def test_schedule_fits_the_budget_and_says_destruction_is_manual():
    lines = td.schedule(CREATED, CREATED + timedelta(hours=10))
    assert "planned destroy 2026-12-10T09:00Z" in lines[1] and "hard deadline 2026-12-11T09:00Z" in lines[2]
    assert "worst case $3.93 of $5.00" in lines[3] and "manual" in lines[4]
    assert "PAST THE DEADLINE" in td.schedule(CREATED, CREATED + timedelta(hours=97))[2]


def test_the_notification_is_a_calendar_file_with_alarms_off_the_server():
    ics = td.notify(CREATED, "987654")
    assert ics.count("BEGIN:VEVENT") == 2 and ics.count("BEGIN:VALARM") == 4
    assert "DTSTART:20261210T090000Z" in ics and "DTSTART:20261211T050000Z" in ics
    assert "987654" in ics and "(manual)" in ics and ics.endswith("END:VCALENDAR\r\n")


def test_verified_teardown():
    assert td.verify(record(), LATER).startswith("TEARDOWN_VERIFIED droplet 123")


@pytest.mark.parametrize("changes,match", [
    ({"droplet_lookup": "off"}, "only 'not_found' is destruction"),
    ({"billable": {**EMPTY["billable"], "snapshots": ["s1"]}}, "1 snapshots remain and bill"),
    ({"free": {**EMPTY["free"], "vpcs": ["v"]}}, "vpcs remain"),
    ({"production_droplet_unchanged": None}, "production's droplet"),
    ({"destroyed": "2026-12-11T09:01:00Z"}, "after the 96-hour deadline"),
    ({"invoice_usd": 5.01}, "above the \\$5.00 budget"),
    # impossible timestamps
    ({"destroyed": "2026-12-07T08:00:00Z"}, "not after created"),
    ({"destroyed": "2026-12-20T08:00:00Z"}, "impossible"),
    ({"created": "2025-12-07T09:00:00Z"}, "impossible"),
    ({"created": "2026-12-07T09:00:00"}, "ending in Z"),
    ({"created": "2026-13-07T09:00:00Z"}, "not a valid"),
    # malformed inventories
    ({"billable": {k: [] for k in td.BILLABLE if k != "reserved_ips"}}, "billable must list exactly"),
    ({"billable": {**EMPTY["billable"], "kubernetes": []}}, "billable must list exactly"),
    ({"billable": ["droplets"]}, "billable must list exactly"),
    ({"billable": {**EMPTY["billable"], "volumes": [7]}}, "must be a list"),
    ({"free": {**EMPTY["free"], "vpcs": "none"}}, "must be a list"),
    ({"droplet_id": "staging-1"}, "numeric ID"),
    ({"invoice_usd": True}, "non-negative amount"),
    ({"invoice_usd": -1}, "non-negative amount"),
    ({"extra": 1}, "exactly"),
])
def test_leftovers_impossible_times_and_malformed_records_are_not_teardown(changes, match):
    with pytest.raises(td.Refused, match=match):
        td.verify(record(**changes), LATER)


def test_a_record_missing_a_key_is_refused():
    broken = record()
    del broken["free"]
    with pytest.raises(td.Refused, match="exactly"):
        td.verify(broken, LATER)



# ============================================================ SG-3: credential sources, reviewed by purpose and identity
CRED_IDS = ("kalillac_db_password", "kalillac_registration_db_password", "stripe_secret_key", "stripe_webhook_secret")


def _creds(tmp_path, mode=0o600):
    """The four reviewed credentials as real files: {id: absolute path}."""
    folder = tmp_path / "private"
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name in CRED_IDS:
        path = folder / name
        path.write_bytes(f"{name}-value\n".encode())
        os.chmod(path, mode)
        paths[name] = os.path.abspath(path)
    return paths


def _contents(paths):
    return {name: Path(path).read_text() for name, path in paths.items()}


@pytest.fixture
def portable():
    """Windows has no POSIX owner or mode bits: there, and only there, the root-only check is relaxed; every other
    check of a credential file (link, type, hard link, identity, mounts, content) runs as on Linux."""
    if os.name == "posix":
        yield
        return
    real = gate._credential_file

    def credential_file(path, owner):
        try:
            return real(path, owner)
        except gate.Refused as error:
            if "not root-only" not in str(error):
                raise
            st = os.stat(path)
            return st.st_dev, st.st_ino
    gate._credential_file = credential_file
    try:
        yield
    finally:
        gate._credential_file = real


def _load_creds(paths, **override):
    return {"LoadCredential": [[name, override.get(name, path)] for name, path in paths.items()]}


def test_the_gate_reviews_exactly_the_rehearsal_unit_s_four_credentials():
    assert sorted(gate.ALLOWED_CREDENTIALS) == sorted(CRED_IDS)
    assert gate.ALLOWED_CREDENTIALS == {
        "kalillac_db_password": "/etc/kalillac-rehearsal/private/app",
        "kalillac_registration_db_password": "/etc/kalillac-rehearsal/private/registration",   # exact ID and source
        "stripe_secret_key": "/etc/kalillac-rehearsal/private/stripe_secret_key",
        "stripe_webhook_secret": "/etc/kalillac-rehearsal/private/stripe_webhook_secret"}
    draft = (KIT / "staging.env.draft").read_text(encoding="utf-8")
    assert "kalillac_app:/etc/kalillac-rehearsal/private/app" in draft


@pytest.mark.parametrize("make,match", [
    (lambda p, t: {"LoadCredential": [["stripe_secret_key", "stripe_secret_key"]]}, "credential"),     # credstore name
    (lambda p, t: {"LoadCredential": [["stripe_secret_key", p["stripe_webhook_secret"]]]}, "credential"),
    (lambda p, t: {"LoadCredential": [*_load_creds(p)["LoadCredential"], ["stripe_secret_key",
                                                                       p["stripe_secret_key"]]]}, "credential"),
    (lambda p, t: {"LoadCredential": [["kalillac_db_password", os.path.dirname(p["stripe_secret_key"])]]},
     "credential"),                                                                # a directory of credentials
    (lambda p, t: _load_creds(p, kalillac_db_password=p["stripe_secret_key"]), "credential"),   # one file, two ids
], ids=["credstore-name", "another-id-s-file", "duplicate-id", "directory", "same-file-twice"])
def test_detach_refuses_unreviewed_aliases_and_directory_loading(tmp_path, make, match):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=make(paths, tmp_path), credentials=paths)
    with pytest.raises(gate.Refused, match=match):
        system.detach()
    assert not Path(system.state).exists()


def test_detach_refuses_a_hard_linked_alias_of_a_reviewed_credential(tmp_path):
    paths = _creds(tmp_path / "c")
    os.link(paths["stripe_secret_key"], str(tmp_path / "c" / "alias"))
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    with pytest.raises(gate.Refused, match="credential"):
        system.detach()


@linux_only
def test_detach_refuses_a_symlinked_credential(tmp_path):
    paths = _creds(tmp_path / "c")
    link = tmp_path / "c" / "link"
    os.symlink(tmp_path / "elsewhere", link)
    (tmp_path / "elsewhere").write_bytes(b"x")
    os.chmod(tmp_path / "elsewhere", 0o600)
    reviewed = {**paths, "stripe_secret_key": str(link)}       # reviewed path and source agree: only the link differs
    system = FakeSystem(tmp_path, C1, props=_load_creds(reviewed), credentials=reviewed)
    with pytest.raises(gate.Refused, match="symbolic link"):
        system.detach()


@linux_only
def test_detach_refuses_a_credential_file_others_could_read(tmp_path):
    paths = _creds(tmp_path / "c", mode=0o640)
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    with pytest.raises(gate.Refused, match="credential"):
        system.detach()


@linux_only
def test_detach_accepts_exactly_the_reviewed_credentials(tmp_path):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    assert system.detach().startswith("PROVIDER_KEYS_DETACHED")


CRED_DIR = {"CREDENTIALS_DIRECTORY": f"/run/credentials/{gate.UNIT}"}


def _detached(tmp_path, paths=None, handed="same", environ=CRED_DIR, pids=("5151",) * 3, **kwargs):
    """After detach and the restart: the next start loads `paths`; the new process (5151) was handed `handed`."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    Path(tmp_path / "gate.pid").write_text("detached 4242\n")
    paths = paths or _creds(tmp_path / "c")
    system = FakeSystem(tmp_path / "s", {**C1, **environ}, pids=pids, props=_load_creds(paths), credentials=paths,
                        handed=_contents(paths) if handed == "same" else handed, **kwargs)
    system.state = str(tmp_path / "gate.pid")
    return system, paths


def test_after_the_restart_copies_of_exactly_the_reviewed_sources_are_accepted(tmp_path, portable):
    system, _ = _detached(tmp_path)
    assert system.verify_detached().startswith("PROVIDER_KEYS_ABSENT")
    paths = _creds(tmp_path / "db-only")
    only_db = {"kalillac_db_password": paths["kalillac_db_password"]}            # before C3: the database only
    system, _ = _detached(tmp_path / "db", paths=only_db)
    assert system.verify_detached().startswith("PROVIDER_KEYS_ABSENT")


def _stale(p):
    return {**_contents(p), "kalillac_db_password": "the password before the rotation\n"}


def _without(p, name):
    return {n: c for n, c in _contents(p).items() if n != name}


@pytest.mark.parametrize("handed,environ,match", [
    (None, CRED_DIR, "no credential directory"),                                     # no directory of its own
    ("same", {"CREDENTIALS_DIRECTORY": "/tmp/elsewhere"}, "systemd's directory"),
    ("same", {}, "systemd's directory"),
    (_stale, CRED_DIR, "is not its source file"),                                    # a stale copy
    (lambda p: {**_contents(p), "openai_api_key": "x"}, CRED_DIR, "unreviewed credential"),
    (lambda p: {**_contents(p), "provider-keys.env": "x"}, CRED_DIR, "unreviewed credential"),
    (lambda p: _without(p, "stripe_webhook_secret"), CRED_DIR, "lacks a credential"),
    (lambda p: {**_contents(p), "stripe_secret_key": "OPENAI_API_KEY=sk-test\n"}, CRED_DIR, "not its source"),
], ids=["no-directory", "other-directory", "no-credentials-directory", "stale-copy", "unexpected",
        "key-file-name", "missing-copy", "copy-is-not-the-source"])
def test_after_the_restart_the_process_s_own_copies_must_be_exactly_the_reviewed_sources(tmp_path, portable,
                                                                                         handed, environ, match):
    paths = _creds(tmp_path / "c")
    system, _ = _detached(tmp_path, paths, handed(paths) if callable(handed) else handed, environ)
    with pytest.raises(gate.Refused, match=match) as refused:
        system.verify_detached()
    shown = str(refused.value)                       # names may appear; no value (one-letter fakes aside) does
    assert not any(value.strip() in shown for value in (*_contents(paths).values(), *KEYS.values()) if len(value) > 3)


def test_a_host_view_of_the_copies_does_not_stand_in_for_the_process_s_own(tmp_path, portable, monkeypatch):
    paths = _creds(tmp_path / "c")
    host = tmp_path / "run-credentials" / gate.UNIT                       # what this namespace sees, not the process
    host.mkdir(parents=True)
    for name, content in _contents(paths).items():
        (host / name).write_bytes(content.encode())
    probe = gate._credential_probe()
    monkeypatch.setattr(gate, "_credential_probe", lambda: probe)
    monkeypatch.setattr(probe, "RUN_CREDENTIALS", tmp_path / "run-credentials")
    system, _ = _detached(tmp_path, paths, handed=None)
    with pytest.raises(gate.Refused, match="no credential directory"):
        system.verify_detached()


@pytest.mark.parametrize("value", ["sk-test", "tvly-x"])
def test_a_credential_carrying_an_installed_provider_key_is_refused(tmp_path, portable, value):
    paths = _creds(tmp_path / "c")
    Path(paths["stripe_webhook_secret"]).write_text(value + "\n")               # a copy of a key, at a reviewed path
    system, _ = _detached(tmp_path, paths)
    system.gate_keys = str(system.keys)                                           # the installed provider key file
    with pytest.raises(gate.Refused, match="holds a provider key") as refused:
        system.verify_detached()
    assert value not in str(refused.value)


def test_the_main_process_must_stay_the_same_throughout_the_verification(tmp_path, portable, monkeypatch):
    system, _ = _detached(tmp_path, pids=("5151", "5151", "6161"))                # restarted before the last read
    with pytest.raises(gate.Refused, match="changed during the verification"):
        system.verify_detached()
    system, _ = _detached(tmp_path / "reused")                                    # the PID reused by a new process
    reads = []
    monkeypatch.setattr(gate, "_start_time", lambda proc, pid: "777" if not reads.append(1) and len(reads) == 1
                        else "888")
    with pytest.raises(gate.Refused, match="changed during the verification"):
        system.verify_detached()


def _replace_process(system, pid="5151"):
    """The PID now names another process: same PID, same unit, a later start time."""
    (system.proc / pid / "stat").write_bytes(f"{pid} (python3) S {' '.join(['0'] * 18)} 888 0\n".encode())


def test_a_pid_reused_while_its_environment_is_read_is_refused(tmp_path, portable, monkeypatch):
    """The environment read must be the process whose identity was captured before it: here the process is
    replaced (same PID, a new start time) right after its environment was read."""
    system, _ = _detached(tmp_path)
    real_open = open

    def opening(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        if str(path).endswith("/5151/environ") and not getattr(opening, "done", False):
            opening.done = True
            _replace_process(system)
        return handle
    monkeypatch.setattr(gate, "open", opening, raising=False)
    with pytest.raises(gate.Refused, match="changed during the verification"):
        system.verify_detached()


def test_a_process_replaced_during_the_credential_inspection_stops_it_at_once(tmp_path, portable, monkeypatch):
    system, _ = _detached(tmp_path)
    probe = gate._credential_probe()
    monkeypatch.setattr(gate, "_credential_probe", lambda: probe)
    copies = []
    real = probe.handed_copy

    def copy_then_replaced(*args):
        copies.append(args[1])
        value = real(*args)
        _replace_process(system)
        return value
    monkeypatch.setattr(probe, "handed_copy", copy_then_replaced)
    with pytest.raises(gate.Refused, match="changed during the verification"):
        system.verify_detached()
    assert len(copies) == 1                       # revalidated after the first copy, not only at the end


def _in_place(path, text):
    with open(path, "r+b") as handle:             # the same file (same inode), new content
        handle.truncate(0)
        handle.write(text.encode())


@pytest.mark.parametrize("when,match", [
    ("after-the-copies", "sources changed during the verification"),       # the source edited after the copy check
    ("source-and-copy", "not the content reviewed before"),                # both edited after the first snapshot
], ids=["after-the-copies", "source-and-copy"])
def test_a_credential_changed_in_place_during_the_verification_is_refused(tmp_path, portable, monkeypatch, when,
                                                                          match):
    import hashlib
    system, paths = _detached(tmp_path)
    source = paths["stripe_secret_key"]
    before, after = Path(source).read_text(), "stripe_secret_key-rotated\n"
    identity = (os.stat(source).st_dev, os.stat(source).st_ino)
    copy = system.proc / "5151" / "root" / "run" / "credentials" / gate.UNIT / "stripe_secret_key"
    real = gate.handed_credentials_match

    def around(*args, **kwargs):
        if when == "source-and-copy":
            _in_place(source, after)
            _in_place(copy, after)
        real(*args, **kwargs)
        if when == "after-the-copies":
            _in_place(source, after)
    monkeypatch.setattr(gate, "handed_credentials_match", around)
    with pytest.raises(gate.Refused, match=match) as refused:
        system.verify_detached()
    assert (os.stat(source).st_dev, os.stat(source).st_ino) == identity      # same file: only the content changed
    shown = str(refused.value)
    for text in (before, after):
        assert text.strip() not in shown and hashlib.sha256(text.strip().encode()).hexdigest() not in shown


def test_a_credential_source_replaced_during_the_verification_is_refused(tmp_path, portable, monkeypatch):
    system, paths = _detached(tmp_path)
    real = gate.handed_credentials_match

    def then_replaced(*args, **kwargs):
        real(*args, **kwargs)
        source = paths["stripe_secret_key"]
        Path(source + ".new").write_bytes(Path(source).read_bytes())
        os.chmod(source + ".new", 0o600)                    # root-only like the original: only its identity differs
        os.replace(source + ".new", source)                                        # same content, another file
    monkeypatch.setattr(gate, "handed_credentials_match", then_replaced)
    with pytest.raises(gate.Refused, match="sources changed during the verification"):
        system.verify_detached()


def test_detach_refuses_a_reviewed_source_that_is_the_provider_key_file(tmp_path, portable):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    system.gate_keys = paths["stripe_secret_key"]          # the key file resolves to it: a bind mount of one onto the other
    with pytest.raises(gate.Refused, match="provider key file"):
        system.detach()
    assert not Path(system.state).exists()


@pytest.mark.parametrize("mounted", [lambda p: p["stripe_secret_key"], lambda p: os.path.dirname(p["stripe_secret_key"])],
                         ids=["the-file", "its-directory"])
def test_detach_refuses_a_bind_mounted_credential_source(tmp_path, portable, mounted):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths, mounts=[mounted(paths)])
    with pytest.raises(gate.Refused, match="mount point"):
        system.detach()
    assert not Path(system.state).exists()


def test_detach_refuses_when_systemd_s_mounts_cannot_be_read(tmp_path, portable):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    (system.proc / "1" / "mountinfo").unlink()
    with pytest.raises(gate.Refused, match="mounts cannot be read"):
        system.detach()


def test_detach_refuses_a_reviewed_source_holding_a_provider_key(tmp_path, portable):
    paths = _creds(tmp_path / "c")
    Path(paths["stripe_secret_key"]).write_text("OPENAI_API_KEY=sk-other\n")      # a key file copied over it
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths)
    with pytest.raises(gate.Refused, match="holds a provider key"):
        system.detach()


def test_detach_accepts_the_reviewed_sources_on_any_platform(tmp_path, portable):
    paths = _creds(tmp_path / "c")
    system = FakeSystem(tmp_path, C1, props=_load_creds(paths), credentials=paths, mounts=["/boot", "/run"])
    assert system.detach().startswith("PROVIDER_KEYS_DETACHED")


def test_a_registration_credential_under_another_id_or_source_is_refused(tmp_path, portable):
    paths = _creds(tmp_path / "c")
    for props in (_load_creds(paths, kalillac_registration_db_password=paths["kalillac_db_password"]),
                  {"LoadCredential": [["kalillac_registration_password", paths["kalillac_registration_db_password"]]]}):
        system = FakeSystem(tmp_path / str(len(props["LoadCredential"])), C1, props=props, credentials=paths)
        with pytest.raises(gate.Refused, match="credential"):
            system.detach()


# ------------------------------------------- the one declared mount: the credential directory on its own LUKS volume
LUKS_DEV = "253:0"
LUKS_UUID = "CRYPT-LUKS2-" + "0123456789abcdef" * 2 + "-kalillac_private"


def _luks(tmp_path, monkeypatch, mounts=None, uuid=LUKS_UUID, extra=()):
    """reviewed_credentials over real credential files whose directory systemd's mountinfo shows as `mounts`
    (default: the declared volume alone, ext4 on the dm-crypt device LUKS_DEV); the files live on LUKS_DEV and the
    device's dm UUID is `uuid`. Returns the gate's answer (or raises its refusal)."""
    paths = _creds(tmp_path / "c")
    point = os.path.dirname(paths["stripe_secret_key"])
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    escape = lambda p: str(p).replace("\\", "\\134").replace(" ", "\\040")      # noqa: E731  (mountinfo)
    rows = [("8:1", "/", "/", "ext4")] + (mounts(point, paths) if mounts else [(LUKS_DEV, "/", point, "ext4")])
    (proc / "1" / "mountinfo").write_bytes("".join(
        f"{n} 1 {dev} {escape(root)} {escape(at)} rw shared:{n} - {fstype} /dev/mapper/x rw\n"
        for n, (dev, root, at, fstype) in enumerate([*rows, *extra], 20)).encode())
    monkeypatch.setattr(gate, "_devno", lambda st_dev: LUKS_DEV)            # the credential files' device
    monkeypatch.setattr(gate, "_dm_uuid", lambda sysfs, devno: uuid if devno == LUKS_DEV else None)
    entries = [[name, path] for name, path in paths.items()]
    return gate.reviewed_credentials(entries, credentials=paths, owner=OWNER, keys=str(tmp_path / "no-keys"),
                                     proc=str(proc), mount=point, sysfs=str(tmp_path / "sys"))


def test_the_declared_luks_credential_mount_is_admitted(tmp_path, monkeypatch, portable):
    assert sorted(_luks(tmp_path, monkeypatch)) == sorted(CRED_IDS)


def test_the_declared_mount_admits_luks1_and_xfs_too(tmp_path, monkeypatch, portable):
    seen = _luks(tmp_path, monkeypatch, mounts=lambda point, paths: [(LUKS_DEV, "/", point, "xfs")],
                 uuid="CRYPT-LUKS1-" + "f" * 32 + "-private")
    assert sorted(seen) == sorted(CRED_IDS)


@pytest.mark.parametrize("mounts,uuid,extra", [
    (None, None, ()),                                                       # not a device-mapper device at all
    (None, "CRYPT-PLAIN-kalillac_private", ()),                             # dm-crypt, but not LUKS
    (None, "LVM-" + "a" * 64, ()),                                          # an LVM volume
    (None, LUKS_UUID + "\nCRYPT-LUKS2", ()),                                # not exactly one LUKS UUID
    (None, "CRYPT-LUKS2-" + "0" * 31 + "-x", ()),                           # malformed
    (lambda point, paths: [(LUKS_DEV, "/secrets", point, "ext4")], LUKS_UUID, ()),   # a bind of a subtree
    (lambda point, paths: [(LUKS_DEV, "/", point, "tmpfs")], LUKS_UUID, ()),         # not a disk file system
    (lambda point, paths: [(LUKS_DEV, "/", point, "fuse.sshfs")], LUKS_UUID, ()),
    (lambda point, paths: [("253:1", "/", point, "ext4")], LUKS_UUID, ()),          # not the files' device
    (lambda point, paths: [(LUKS_DEV, "/", point, "ext4"), (LUKS_DEV, "/", point, "ext4")], LUKS_UUID, ()),
    (lambda point, paths: [(LUKS_DEV, "/", point, "ext4"), ("0:55", "/", point, "tmpfs")], LUKS_UUID, ()),
    (None, LUKS_UUID, [(LUKS_DEV, "/", "/mnt/copy", "ext4")]),              # the same files reachable elsewhere
    (lambda point, paths: [(LUKS_DEV, "/", point, "ext4"),                  # a bind over one file inside it
                           ("8:1", "/x", paths["stripe_secret_key"], "ext4")], LUKS_UUID, ()),
    (lambda point, paths: [("8:2", "/", os.path.dirname(point), "ext4"),    # a mount above the declared one
                           (LUKS_DEV, "/", point, "ext4")], LUKS_UUID, ()),
], ids=["no-dm-uuid", "plain-dm-crypt", "lvm", "two-lines", "malformed-uuid", "bind-of-subtree", "tmpfs", "fuse",
        "other-device", "stacked-twice", "stacked-tmpfs", "mounted-twice", "bind-over-a-file", "mount-above"])
def test_every_other_mount_at_or_above_a_credential_is_still_refused(tmp_path, monkeypatch, portable, mounts, uuid,
                                                                    extra):
    with pytest.raises(gate.Refused, match="mount point"):
        _luks(tmp_path, monkeypatch, mounts=mounts, uuid=uuid, extra=extra)


def test_the_declared_mount_is_only_the_credential_directory(tmp_path, monkeypatch, portable):
    """A genuine LUKS mount anywhere but the declared directory is refused: the exception names one place."""
    paths = _creds(tmp_path / "c")
    proc = tmp_path / "proc"
    (proc / "1").mkdir(parents=True)
    point = os.path.dirname(paths["stripe_secret_key"])
    escape = lambda p: str(p).replace("\\", "\\134").replace(" ", "\\040")      # noqa: E731
    (proc / "1" / "mountinfo").write_bytes(f"20 1 8:1 / / rw - ext4 /dev/vda1 rw\n"
                                           f"21 20 {LUKS_DEV} / {escape(point)} rw - ext4 /dev/mapper/x rw\n".encode())
    monkeypatch.setattr(gate, "_devno", lambda st_dev: LUKS_DEV)
    monkeypatch.setattr(gate, "_dm_uuid", lambda sysfs, devno: LUKS_UUID)
    entries = [[name, path] for name, path in paths.items()]
    with pytest.raises(gate.Refused, match="mount point"):
        gate.reviewed_credentials(entries, credentials=paths, owner=OWNER, keys=str(tmp_path / "no-keys"),
                                  proc=str(proc), mount=str(tmp_path / "elsewhere"))


def test_the_declared_mount_is_the_directory_of_every_reviewed_credential():
    assert gate.CREDENTIAL_MOUNT == "/etc/kalillac-rehearsal/private"
    assert {os.path.dirname(source) for source in gate.ALLOWED_CREDENTIALS.values()} == {gate.CREDENTIAL_MOUNT}
    assert "/etc/kalillac-rehearsal/private/provider-keys.env" == gate.KEYS_FILE    # same volume, never a credential
    assert gate.reviewed_credentials.__defaults__[-2:] == (gate.CREDENTIAL_MOUNT, "/sys")   # what detach uses


def test_the_dm_uuid_is_read_from_sysfs(tmp_path):
    folder = tmp_path / "dev" / "block" / "devno" / "dm"
    folder.mkdir(parents=True)
    (folder / "uuid").write_text(LUKS_UUID + "\n", encoding="ascii")
    assert gate._dm_uuid(str(tmp_path), "devno") == LUKS_UUID
    assert gate._dm_uuid(str(tmp_path), "missing") is None


@linux_only
def test_the_device_number_is_major_colon_minor():
    assert gate._devno(os.makedev(253, 7)) == "253:7"


# ======================================================== admin: rename(2) of two names for one inode does nothing
def _linux_rename(monkeypatch):
    """os.replace as Linux performs it: when both names already refer to the same inode, rename(2) does nothing
    and succeeds (man 2 rename), so the source name remains."""
    real = os.replace

    def replace(src, dst):
        if os.path.exists(src) and os.path.exists(dst) and os.path.samefile(src, dst):
            return
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)


def test_restore_previous_removes_the_redundant_name_and_rotation_works_again(admin, monkeypatch):
    pg = FakePostgres(OLD)
    url, _ = _rotation_files(admin)
    _interrupt(monkeypatch, "_promote")                  # .previous is a second name of the current file
    with pytest.raises(Interrupted):
        db.rotate(url, pg.run, OWNER)
    monkeypatch.undo()
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(db, "_private_ok", lambda st, owner: True)
    _linux_rename(monkeypatch)
    assert os.path.samefile(url, url + ".previous")
    assert db.restore_previous(url, pg.run, OWNER).startswith("ADMIN_LOGIN_PREVIOUS_RESTORED")
    assert not os.path.exists(url + ".previous") and Path(url).read_text() == _url(OLD) and pg.accepts(OLD)
    assert db.rotate(url, pg.run, OWNER).startswith("ADMIN_LOGIN_ROTATED")        # the next rotation still works
    assert _files(url) == FINAL and pg.accepts(NEW) and not pg.accepts(OLD)


def test_restore_previous_keeps_the_redundant_name_when_authentication_fails(admin, monkeypatch):
    pg = FakePostgres(OLD)
    url, _ = _rotation_files(admin)
    _interrupt(monkeypatch, "_promote")
    with pytest.raises(Interrupted):
        db.rotate(url, pg.run, OWNER)
    monkeypatch.undo()
    if not hasattr(os, "getuid"):
        monkeypatch.setattr(db, "_private_ok", lambda st, owner: True)
    _linux_rename(monkeypatch)
    pg.down = True
    with pytest.raises(db.RestoreFailed):
        db.restore_previous(url, pg.run, OWNER)
    assert os.path.samefile(url, url + ".previous")      # nothing removed before authentication


def test_hosted_verification_runs_the_guard_drop_in_against_real_systemd_and_these_tests_on_linux():
    workflow = (ROOT / ".github/workflows/deploy-tooling-verification.yml").read_text(encoding="utf-8")
    job = workflow[workflow.index("  disposable-systemd:"):workflow.index("  preflight-real-application:")]
    assert "sudo python3 -I deploy/staging/digitalocean/tests/real_systemd_guards.py" in job
    assert "deploy/staging/digitalocean/tests/test_rehearsal_guards.py" in workflow      # incl. the admin tests
    script = (KIT / "tests/real_systemd_guards.py").read_text(encoding="utf-8")
    assert "10-staging-guards.conf" in script and "REAL_SYSTEMD_GUARDS_OK" in script
