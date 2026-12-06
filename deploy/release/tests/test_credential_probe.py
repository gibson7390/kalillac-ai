"""credential_probe.py: runtime credential evidence from typed sources (busctl --json), never from systemctl text.

busctl is replaced by a table of typed replies, /proc by a temporary directory, and psycopg by a fake server that
accepts exactly one password; the application's own configuration code (candidate/kalillac_db/config.py) is the
real one. The real systemd units are exercised in disposable-systemd.sh (section 14).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
CANDIDATE = HERE.parents[1] / "candidate"
spec = importlib.util.spec_from_file_location("credential_probe", HERE / "credential_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

UNIT = "kalillac-ai-fastapi-staging.service"
OBJECT = "/org/freedesktop/systemd1/unit/kalillac_2dai_2dfastapi_2dstaging_2eservice"
PATH = "/etc/kalillac/private/kalillac_db_password"


def systemd(monkeypatch, *, load=((probe.APP_CREDENTIAL, PATH),), load_encrypted=(), set_=(), set_encrypted=(),
            imports=(), environment=(), files=(), passed=(), reload=False, state="loaded", missing=()):
    props = {
        "LoadState": ("s", state), "NeedDaemonReload": ("b", reload),
        "LoadCredential": ("a(ss)", [list(e) for e in load]),
        "LoadCredentialEncrypted": ("a(ss)", [list(e) for e in load_encrypted]),
        "SetCredential": ("a(say)", [[n, [1, 2]] for n in set_]),
        "SetCredentialEncrypted": ("a(say)", [[n, [1, 2]] for n in set_encrypted]),
        "ImportCredential": ("as", list(imports)),
        "Environment": ("as", list(environment)),
        "EnvironmentFiles": ("a(sb)", [list(e) for e in files]),
        "PassEnvironment": ("as", list(passed)),
    }

    def busctl(*args):
        if args[0] == "call":
            assert args[1:] == (probe.DESTINATION, "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                                "LoadUnit", "s", UNIT)
            return {"type": "o", "data": [OBJECT]}
        assert args[0] == "get-property" and args[2] == OBJECT
        if args[4] in missing:
            raise probe.Refused("busctl get-property failed: Failed to get property: Unknown property or interface.")
        kind, value = props[args[4]]
        return {"type": kind, "data": value}

    monkeypatch.setattr(probe, "busctl", busctl)


def refused(command, *args):
    with pytest.raises(probe.Refused) as error:
        probe.COMMANDS[command](list(args))
    return str(error.value)


# --- the effective configuration, typed ------------------------------------------------------------------------


def test_the_one_loaded_name_is_reported(monkeypatch):
    systemd(monkeypatch)
    assert probe.cmd_unit([UNIT, PATH, "--name", probe.APP_CREDENTIAL, "--role", "kalillac_app"]) == probe.APP_CREDENTIAL


def test_a_path_with_spaces_is_read_exactly(monkeypatch):
    """The text parser split on whitespace; the typed reply carries the path as one string."""
    spaced = "/etc/kalillac/private dir/kalillac_db_password"
    systemd(monkeypatch, load=[(probe.APP_CREDENTIAL, spaced)])
    assert probe.cmd_unit([UNIT, spaced]) == probe.APP_CREDENTIAL
    assert "0 LoadCredential= entries" in refused("unit", UNIT, "/etc/kalillac/private")


@pytest.mark.parametrize("load", [[], [("a", PATH), ("b", PATH)]])
def test_not_exactly_one_entry_refuses(monkeypatch, load):
    systemd(monkeypatch, load=load)
    assert "expected exactly one" in refused("unit", UNIT, PATH)


def test_another_name_than_the_application_reads_refuses(monkeypatch):
    systemd(monkeypatch, load=[("db", PATH)])
    assert "the application reads" in refused("unit", UNIT, PATH, "--name", probe.APP_CREDENTIAL)


@pytest.mark.parametrize("other", [
    dict(load=[(probe.APP_CREDENTIAL, PATH), (probe.APP_CREDENTIAL, "/etc/other")]),
    dict(load_encrypted=[(probe.APP_CREDENTIAL, "/etc/other.cred")]),
    dict(set_=[probe.APP_CREDENTIAL]),
    dict(set_encrypted=[probe.APP_CREDENTIAL]),
    dict(imports=["kalillac_*"]),
])
def test_any_other_source_of_the_name_refuses(monkeypatch, other):
    systemd(monkeypatch, **other)
    assert "other source" in refused("unit", UNIT, PATH)


def test_the_same_path_loaded_encrypted_refuses(monkeypatch):
    systemd(monkeypatch, load_encrypted=[("x", PATH)])
    assert "LoadCredentialEncrypted" in refused("unit", UNIT, PATH)


def test_a_pending_daemon_reload_refuses(monkeypatch):
    systemd(monkeypatch, reload=True)
    assert "daemon-reload pending" in refused("unit", UNIT, PATH)


def test_a_reload_that_becomes_pending_while_the_sources_are_read_refuses(monkeypatch):
    systemd(monkeypatch)
    real, asked = probe.busctl, []

    def busctl(*args):
        reply = real(*args)
        if args[0] == "get-property" and args[4] == "NeedDaemonReload":
            asked.append(reply["data"])
            return {"type": "b", "data": len(asked) > 1}   # the file changes after the first question
        return reply

    monkeypatch.setattr(probe, "busctl", busctl)
    assert "daemon-reload pending" in refused("unit", UNIT, PATH)
    assert len(asked) == 2


def test_an_unloaded_unit_refuses(monkeypatch):
    systemd(monkeypatch, state="not-found")
    assert "not loaded" in refused("unit", UNIT, PATH)


def test_properties_an_older_systemd_lacks_count_as_unset(monkeypatch):
    systemd(monkeypatch, missing=("ImportCredential", "LoadCredentialEncrypted", "SetCredentialEncrypted"))
    assert probe.cmd_unit([UNIT, PATH]) == probe.APP_CREDENTIAL


def test_an_unreadable_load_credential_refuses(monkeypatch):
    systemd(monkeypatch, missing=("LoadCredential",))
    assert "Unknown property" in refused("unit", UNIT, PATH)


def test_a_mistyped_reply_refuses(monkeypatch):
    systemd(monkeypatch)
    real = probe.busctl
    monkeypatch.setattr(probe, "busctl", lambda *a: {"type": "as", "data": []} if a[-1] == "LoadCredential" else real(*a))
    assert "expected a(ss)" in refused("unit", UNIT, PATH)


# --- configuration overrides that bypass the rotated file --------------------------------------------------------


@pytest.mark.parametrize("variable", probe.BYPASS)
def test_an_environment_bypass_refuses(monkeypatch, variable):
    systemd(monkeypatch, environment=[f"{variable}=x"])
    assert variable in refused("unit", UNIT, PATH, "--role", "kalillac_app")


def test_an_environment_file_bypass_refuses(monkeypatch, tmp_path):
    env = tmp_path / "service.env"
    env.write_text("# comment\nKALILLAC_FLAG=1\nPGPASSWORD='old'\n")
    systemd(monkeypatch, files=[(str(env), False)])
    assert "PGPASSWORD" in refused("unit", UNIT, PATH, "--role", "kalillac_app")


def test_a_passed_bypass_refuses(monkeypatch):
    systemd(monkeypatch, passed=["KALILLAC_DATABASE_URL"])
    assert "KALILLAC_DATABASE_URL" in refused("unit", UNIT, PATH, "--role", "kalillac_app")


def test_an_empty_bypass_variable_is_not_a_bypass(monkeypatch):
    systemd(monkeypatch, environment=["KALILLAC_DB_PASSWORD="])
    assert probe.cmd_unit([UNIT, PATH, "--role", "kalillac_app"]) == probe.APP_CREDENTIAL


def test_the_database_user_must_be_the_role_and_files_override_environment(monkeypatch, tmp_path):
    env = tmp_path / "service.env"
    env.write_text("KALILLAC_DB_USER=kalillac_other\nKALILLAC_DB_ENABLED=true\n")
    systemd(monkeypatch, environment=["KALILLAC_DB_USER=kalillac_app"], files=[(str(env), False)])
    assert "logs in as kalillac_other" in refused("unit", UNIT, PATH, "--role", "kalillac_app")
    assert probe.cmd_db_user([UNIT]) == "kalillac_other enabled"


def test_a_missing_required_environment_file_refuses_and_an_optional_one_does_not(monkeypatch, tmp_path):
    systemd(monkeypatch, files=[(str(tmp_path / "absent.env"), True)])
    assert probe.cmd_db_user([UNIT]) == "kalillac_app disabled"
    systemd(monkeypatch, files=[(str(tmp_path / "absent.env"), False)])
    assert "missing" in refused("db-user", UNIT)


def test_load_credentials_hands_on_the_typed_entries(monkeypatch):
    systemd(monkeypatch, load=[(probe.APP_CREDENTIAL, PATH), ("stripe_secret_key", "/etc/kalillac/private/s")])
    assert probe.cmd_load_credentials([UNIT]).splitlines() == [
        f"{probe.APP_CREDENTIAL}:{PATH}", "stripe_secret_key:/etc/kalillac/private/s"]
    systemd(monkeypatch, load=[("x", "/etc/a b")])
    assert "cannot be handed on" in refused("load-credentials", UNIT)


# --- the server's verifier -------------------------------------------------------------------------------------


def verifier(password: str) -> str:   # as lib.sh scram_verifier computes it
    salt, rounds = os.urandom(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    client = hmac.new(salted, b"Client Key", "sha256").digest()
    server = hmac.new(salted, b"Server Key", "sha256").digest()
    b64 = lambda raw: base64.b64encode(raw).decode()   # noqa: E731
    return f"SCRAM-SHA-256${rounds}:{b64(salt)}${b64(hashlib.sha256(client).digest())}:{b64(server)}"


def test_scram_matches_only_its_password(monkeypatch, tmp_path, capsys):
    stored = verifier("a" * 64)
    assert probe.scram_matches(stored, "a" * 64) and not probe.scram_matches(stored, "b" * 64)
    with pytest.raises(probe.Refused):
        probe.scram_matches("md5" + "0" * 32, "a" * 64)
    secret = tmp_path / "p"
    secret.write_text("a" * 64)
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(read=lambda: stored + "\n"))
    assert probe.cmd_scram([str(secret)]) == "match"


# --- the running process, and the application's own authentication --------------------------------------------


def proc(monkeypatch, tmp_path, env, *, cgroup=f"0::/system.slice/{UNIT}", copy="new-password"):
    root = tmp_path / "proc"
    pid = root / "4242"
    (pid / "root" / "run" / "credentials" / UNIT).mkdir(parents=True)
    (pid / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
    (pid / "cgroup").write_text(cgroup + "\n")
    if copy is not None:
        (pid / "root" / "run" / "credentials" / UNIT / probe.APP_CREDENTIAL).write_text(copy + "\n")
    monkeypatch.setattr(probe, "PROC", root)
    monkeypatch.setattr(probe, "RUN_CREDENTIALS", tmp_path / "run-credentials")
    return "4242"


APP_ENV = {"KALILLAC_DB_ENABLED": "true", "KALILLAC_DB_USER": "kalillac_app", "KALILLAC_DB_HOST": "127.0.0.1",
           "KALILLAC_DB_PORT": "5432", "KALILLAC_DB_NAME": "kalillac", "CREDENTIALS_DIRECTORY": f"/run/credentials/{UNIT}"}


def test_the_process_check(monkeypatch, tmp_path):
    pid = proc(monkeypatch, tmp_path, APP_ENV)
    assert "no bypass" in probe.cmd_process([UNIT, pid, "kalillac_app"])


@pytest.mark.parametrize("change,reason", [
    ({"KALILLAC_DATABASE_URL": "postgresql+psycopg://kalillac_app:old@h/kalillac"}, "KALILLAC_DATABASE_URL"),
    ({"PGPASSWORD": "old"}, "PGPASSWORD"),
    ({"CREDENTIALS_DIRECTORY": "/tmp/copied"}, "systemd's directory"),
    ({"KALILLAC_DB_ENABLED": "false"}, "database disabled"),
    ({"KALILLAC_DB_USER": "kalillac_registration"}, "logs in as kalillac_registration"),
])
def test_the_process_check_refuses(monkeypatch, tmp_path, change, reason):
    pid = proc(monkeypatch, tmp_path, {**APP_ENV, **change})
    assert reason in refused("process", UNIT, pid, "kalillac_app")


def test_a_process_of_another_unit_refuses(monkeypatch, tmp_path):
    pid = proc(monkeypatch, tmp_path, APP_ENV, cgroup="0::/system.slice/other.service")
    assert "does not run in" in refused("process", UNIT, pid, "kalillac_app")


class FakeServer:
    """psycopg as a server that accepts exactly one password for kalillac_app."""

    class Error(Exception):
        pass

    class OperationalError(Error):
        sqlstate = "28P01"

    def __init__(self, password, older=0):
        self.password, self.older, self.calls = password, older, []

    def connect(self, *, password, **params):
        self.calls.append(params)
        if password != self.password:
            raise self.OperationalError('FATAL:  password authentication failed for user "kalillac_app"')
        server = self

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                row = ("kalillac_app", "kalillac_app") if "session_user, current_user" in sql else (server.older,)
                return types.SimpleNamespace(fetchone=lambda: row)
        return Connection()


@pytest.fixture
def app(monkeypatch):
    """The real application configuration module; os.environ restored afterwards."""
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.syspath_prepend(str(CANDIDATE))
    for name in [m for m in sys.modules if m == "kalillac_db" or m.startswith("kalillac_db.")]:
        monkeypatch.delitem(sys.modules, name)

    def install(server):
        monkeypatch.setitem(sys.modules, "psycopg", server)
        return server
    return install


def obsolete_file(tmp_path, value="old-password"):
    path = tmp_path / "obsolete"
    path.write_text(value)
    return str(path)


def test_the_application_authenticates_with_the_copy_it_was_handed(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV)
    server = app(FakeServer("new-password"))
    line = probe.cmd_authenticate([UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL, str(CANDIDATE),
                                   "--obsolete", obsolete_file(tmp_path), "--not-before", "1700000000"])
    assert line.startswith("RUNTIME_AUTHENTICATED") and "obsolete=refused" in line
    assert server.calls[0] == dict(host="127.0.0.1", port=5432, dbname="kalillac", user="kalillac_app",
                                   connect_timeout=5, application_name="kalillac-credential-probe")


def test_a_mounted_copy_the_server_does_not_accept_is_no_evidence(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV, copy="stale-password")
    app(FakeServer("new-password"))
    assert "does not authenticate" in refused("authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL,
                                              str(CANDIDATE))


def test_an_obsolete_password_that_still_logs_in_refuses(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV)
    server = app(FakeServer("new-password"))
    real = server.connect
    monkeypatch.setattr(server, "connect", lambda *, password, **p: real(password="new-password", **p))
    assert "still logs in" in refused("authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL,
                                      str(CANDIDATE), "--obsolete", obsolete_file(tmp_path))


def test_an_unrotated_password_refuses(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV)
    app(FakeServer("new-password"))
    assert "nothing was rotated" in refused("authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL,
                                            str(CANDIDATE), "--obsolete", obsolete_file(tmp_path, "new-password"))


def test_a_session_older_than_the_rotation_refuses(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV)
    app(FakeServer("new-password", older=1))
    assert "began before the rotation" in refused("authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL,
                                                  str(CANDIDATE), "--not-before", "1700000000")


def test_no_copy_handed_to_the_process_refuses(monkeypatch, tmp_path, app):
    pid = proc(monkeypatch, tmp_path, APP_ENV, copy=None)
    app(FakeServer("new-password"))
    assert "no credential" in refused("authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL, str(CANDIDATE))


def test_main_reports_one_refusal_line_and_never_a_password(monkeypatch, tmp_path, app, capsys):
    pid = proc(monkeypatch, tmp_path, {**APP_ENV, "KALILLAC_DB_PASSWORD": "the-old-secret"})
    assert probe.main(["authenticate", UNIT, pid, "kalillac_app", probe.APP_CREDENTIAL, str(CANDIDATE)]) == 1
    out = capsys.readouterr()
    assert out.err.startswith("CREDENTIAL_REFUSED") and "the-old-secret" not in out.err + out.out
    assert probe.main(["nonsense"]) == 2


# --- Stripe's secrets: systemd credentials only, the restarted process's copies, Stripe's own test-mode answer ----

TOOLS = HERE.parents[1] / "candidate" / "tools"
_spec = importlib.util.spec_from_file_location("stripe_probes_for_fingerprint", TOOLS / "stripe_probes.py")
stripe_probes = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = stripe_probes
_spec.loader.exec_module(stripe_probes)
LIVE_KEY = "sk_" + "live_LIVEsecretNEVERprinted0123"
TEST_KEY = "sk_" + "test_TESTsecretNEVERprinted0123"
HOOK = "whsec_" + "HOOKsecretNEVERprinted0123"


def root_is_the_test_user(monkeypatch):
    """The tests run unprivileged (the hosted runner is not root): the root-only checks are exercised against the
    test user's uid, and test_a_secret_file_of_another_owner_is_refused shows the owner is still compared."""
    if os.name == "posix":
        monkeypatch.setattr(probe, "ROOT_UID", os.getuid())


def stripe_world(monkeypatch, tmp_path, *, key=LIVE_KEY, hook=HOOK, copy_key=None, copy_hook=None, env=None,
                 load=None, **unit):
    root_is_the_test_user(monkeypatch)
    sources = tmp_path / "etc"
    sources.mkdir()
    (sources / "stripe_secret_key").write_text(key + "\n")
    (sources / "stripe_webhook_secret").write_text(hook + "\n")
    entries = load if load is not None else [("stripe_secret_key", str(sources / "stripe_secret_key")),
                                             ("stripe_webhook_secret", str(sources / "stripe_webhook_secret"))]
    systemd(monkeypatch, load=entries, **unit)
    mode = "live" if key.startswith(("sk_live_", "rk_live_")) else "test"
    pid = proc(monkeypatch, tmp_path, {"CREDENTIALS_DIRECTORY": f"/run/credentials/{UNIT}", "KALILLAC_STRIPE_MODE": mode,
                                       **(env or {})}, copy=None)
    mounted = tmp_path / "proc" / pid / "root" / "run" / "credentials" / UNIT
    for name, value in (("stripe_secret_key", key if copy_key is None else copy_key),
                        ("stripe_webhook_secret", hook if copy_hook is None else copy_hook)):
        if value != "absent":
            (mounted / name).write_text(value + "\n")
    return pid


def confirmation(tmp_path, key=TEST_KEY, **change):
    evidence = {"schema": "kalillac-stripe-probes v1", "expect_mode": "test", "test_mode_identified": True,
                "abort": None, "key": {"prefix": "sk_test_", "fingerprint": stripe_probes.key_fingerprint(key)}}
    evidence.update(change)
    path = tmp_path / "stripe-test-mode.json"
    path.write_text(json.dumps(evidence))
    if os.name == "posix":
        path.chmod(0o600)
    return str(path)


def test_the_probe_and_the_tooling_fingerprint_a_key_alike():
    assert probe.stripe_fingerprint(TEST_KEY) == stripe_probes.key_fingerprint(TEST_KEY)
    assert TEST_KEY not in probe.stripe_fingerprint(TEST_KEY)


def test_the_effective_stripe_sources_are_one_load_credential_each(monkeypatch, tmp_path):
    stripe_world(monkeypatch, tmp_path)
    lines = probe.cmd_stripe_unit([UNIT]).splitlines()
    assert [line.split(":", 1)[0] for line in lines] == ["stripe_secret_key", "stripe_webhook_secret"]


@pytest.mark.parametrize("unit, reason", [
    ({"load": [("stripe_webhook_secret", "/etc/kalillac/private/hook")]}, "stripe_secret_key through 0"),
    ({"load": [("stripe_secret_key", "/a"), ("stripe_secret_key", "/b"), ("stripe_webhook_secret", "/c")]},
     "stripe_secret_key through 2"),
    ({"load_encrypted": [("stripe_secret_key", "/etc/credstore.encrypted/k")]}, "competing source"),
    ({"set_": ["stripe_webhook_secret"]}, "competing source"),
    ({"imports": ["stripe_*"]}, "competing source"),
    ({"environment": ["KALILLAC_STRIPE_SECRET_KEY=sk_test_x"]}, "environment fallback"),
    ({"environment": ["KALILLAC_STRIPE_WEBHOOK_SECRET="]}, "environment fallback"),
    ({"passed": ["KALILLAC_STRIPE_SECRET_KEY"]}, "environment fallback"),
], ids=["missing", "twice", "encrypted-too", "set-credential", "import-credential", "environment",
        "empty-environment", "pass-environment"])
def test_a_competing_or_missing_stripe_source_refuses(monkeypatch, tmp_path, unit, reason):
    load = unit.pop("load", None)
    stripe_world(monkeypatch, tmp_path, load=load, **unit)
    assert reason in refused("stripe-unit", UNIT)


def test_a_stripe_fallback_in_an_environment_file_refuses(monkeypatch, tmp_path):
    env_file = tmp_path / "app.env"
    env_file.write_text("KALILLAC_STRIPE_MODE=live" + chr(10) + "export KALILLAC_STRIPE_SECRET_KEY = x" + chr(10))
    stripe_world(monkeypatch, tmp_path, files=[(str(env_file), False)])
    assert "environment fallback" in refused("stripe-unit", UNIT)
    env_file.write_text("KALILLAC_STRIPE_WEBHOOK_SECRET=whsec_x" + chr(10))
    assert "environment fallback" in refused("stripe-unit", UNIT)


def test_the_restarted_process_runs_on_its_own_copies_of_the_live_secrets(monkeypatch, tmp_path):
    pid = stripe_world(monkeypatch, tmp_path)
    out = probe.cmd_stripe_process([UNIT, pid, "--expect-mode", "live"])
    assert out.startswith(f"STRIPE_CREDENTIALS_CONSUMED unit={UNIT} pid={pid} mode=live")
    assert LIVE_KEY not in out and HOOK not in out


def test_test_mode_is_exposed_only_with_stripes_confirmation_for_this_exact_key(monkeypatch, tmp_path):
    pid = stripe_world(monkeypatch, tmp_path, key=TEST_KEY)
    assert "--confirmation" in refused("stripe-process", UNIT, pid, "--expect-mode", "test")
    out = probe.cmd_stripe_process([UNIT, pid, "--expect-mode", "test", "--confirmation", confirmation(tmp_path)])
    assert "mode=test, confirmed by Stripe for this key" in out and TEST_KEY not in out


@pytest.mark.parametrize("change, reason", [
    ({"key": TEST_KEY.replace("TEST", "OTHR")}, "for another key"),
    ({"test_mode_identified": False}, "did not identify the key as a test-mode key"),
    ({"abort": "livemode_not_false"}, "did not identify"),
    ({"expect_mode": "live"}, "not stripe_probes.py evidence"),
    ({"schema": "something else"}, "not stripe_probes.py evidence"),
], ids=["another-key", "not-identified", "a-live-object-seen", "not-a-test-run", "not-probe-evidence"])
def test_a_confirmation_that_does_not_establish_test_mode_for_this_key_refuses(monkeypatch, tmp_path, change, reason):
    pid = stripe_world(monkeypatch, tmp_path, key=TEST_KEY)
    key = change.pop("key", TEST_KEY)
    assert reason in refused("stripe-process", UNIT, pid, "--expect-mode", "test", "--confirmation",
                             confirmation(tmp_path, key=key, **change))


@pytest.mark.parametrize("world, args, reason", [
    ({"env": {"KALILLAC_STRIPE_SECRET_KEY": LIVE_KEY}}, ["--expect-mode", "live"], "in its environment"),
    ({"env": {"KALILLAC_STRIPE_WEBHOOK_SECRET": ""}}, ["--expect-mode", "live"], "in its environment"),
    ({"copy_key": "sk_" + "live_ANOTHERkeyFROMbefore0123"}, ["--expect-mode", "live"], "is not its source file"),
    ({"copy_hook": "whsec_" + "RETIREDhookSECRET0123"}, ["--expect-mode", "live"], "is not its source file"),
    ({"copy_key": "absent"}, ["--expect-mode", "live"], "is not a regular file"),
    ({"env": {"CREDENTIALS_DIRECTORY": "/tmp/copied"}}, ["--expect-mode", "live"], "systemd's directory"),
    ({"env": {"KALILLAC_STRIPE_MODE": "test"}}, ["--expect-mode", "live"], "KALILLAC_STRIPE_MODE=live"),
    ({"key": TEST_KEY, "env": {"KALILLAC_STRIPE_MODE": "live"}}, ["--expect-mode", "live"], "not a live-mode key"),
    ({}, [], "--expect-mode test|live is required"),
], ids=["secret-in-environment", "empty-fallback-in-environment", "stale-key-copy", "retired-webhook-copy",
        "no-copy", "copied-credentials", "process-mode", "key-mode", "no-mode"])
def test_the_process_check_refuses_anything_but_its_own_systemd_copies(monkeypatch, tmp_path, world, args, reason):
    pid = stripe_world(monkeypatch, tmp_path, **world)
    assert reason in refused("stripe-process", UNIT, pid, *args)


def test_a_process_of_another_unit_is_no_stripe_evidence(monkeypatch, tmp_path):
    pid = stripe_world(monkeypatch, tmp_path)
    (tmp_path / "proc" / pid / "cgroup").write_text("0::/system.slice/other.service" + chr(10))
    assert "does not run in" in refused("stripe-process", UNIT, pid, "--expect-mode", "live")


def test_main_never_prints_a_stripe_secret(monkeypatch, tmp_path, capsys):
    pid = stripe_world(monkeypatch, tmp_path, copy_key="sk_" + "live_ANOTHERkeyFROMbefore0123")
    assert probe.main(["stripe-process", UNIT, pid, "--expect-mode", "live"]) == 1
    out = capsys.readouterr()
    assert "CREDENTIAL_REFUSED" in out.err
    for secret in (LIVE_KEY, HOOK, "ANOTHERkey"):
        assert secret not in out.out + out.err


# --- the Resend key: an environment secret, from root-only EnvironmentFiles only --------------------------------

RESEND = "re_" + "RESENDkeyNEVERprinted0123"


def resend_world(monkeypatch, tmp_path, line="KALILLAC_RESEND_API_KEY=" + RESEND, **unit):
    root_is_the_test_user(monkeypatch)
    env_file = tmp_path / "service.env"
    env_file.write_text("KALILLAC_EMAIL_PROVIDER=resend" + chr(10) + line + chr(10))
    if os.name == "posix":
        env_file.chmod(0o600)
    unit.setdefault("files", [(str(env_file), False), (str(tmp_path / "absent.env"), True)])
    systemd(monkeypatch, **unit)
    return env_file


def test_the_resend_key_from_a_root_only_environment_file_is_protected(monkeypatch, tmp_path):
    resend_world(monkeypatch, tmp_path)
    out = probe.cmd_env_secret([UNIT, "KALILLAC_RESEND_API_KEY"])
    assert out.startswith(f"ENV_SECRET_PROTECTED unit={UNIT} name=KALILLAC_RESEND_API_KEY files=1") and RESEND not in out


@pytest.mark.parametrize("change, reason", [
    ({"environment": ["KALILLAC_RESEND_API_KEY=" + RESEND]}, "in Environment=, which any local user reads"),
    ({"passed": ["KALILLAC_RESEND_API_KEY"]}, "PassEnvironment="),
    ({"line": "# KALILLAC_RESEND_API_KEY= (commented out)"}, "in no EnvironmentFile"),
], ids=["environment-is-world-readable", "manager-environment", "not-set"])
def test_the_resend_key_anywhere_else_is_refused(monkeypatch, tmp_path, change, reason):
    resend_world(monkeypatch, tmp_path, **change)
    message = refused("env-secret", UNIT, "KALILLAC_RESEND_API_KEY")
    assert reason in message and RESEND not in message


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_an_environment_file_readable_by_others_is_refused(monkeypatch, tmp_path):
    env_file = resend_world(monkeypatch, tmp_path)
    env_file.chmod(0o644)
    assert "must be owned by root with mode 600 or 400" in refused("env-secret", UNIT, "KALILLAC_RESEND_API_KEY")


@pytest.mark.skipif(os.name != "posix", reason="POSIX owners")
def test_an_environment_file_of_another_owner_is_refused(monkeypatch, tmp_path):
    resend_world(monkeypatch, tmp_path)
    monkeypatch.setattr(probe, "ROOT_UID", os.getuid() + 1)
    assert "must be owned by root with mode 600 or 400" in refused("env-secret", UNIT, "KALILLAC_RESEND_API_KEY")


@pytest.mark.skipif(os.name != "posix", reason="POSIX owners")
def test_a_confirmation_of_another_owner_is_refused(monkeypatch, tmp_path):
    pid = stripe_world(monkeypatch, tmp_path, key=TEST_KEY)
    evidence = confirmation(tmp_path)
    monkeypatch.setattr(probe, "ROOT_UID", os.getuid() + 1)
    assert "must be owned by root with mode 600 or 400" in refused(
        "stripe-process", UNIT, pid, "--expect-mode", "test", "--confirmation", evidence)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_a_confirmation_readable_by_others_is_refused(monkeypatch, tmp_path, mode):
    pid = stripe_world(monkeypatch, tmp_path, key=TEST_KEY)
    evidence = confirmation(tmp_path)
    Path(evidence).chmod(mode)
    assert "must be owned by root with mode 600 or 400" in refused(
        "stripe-process", UNIT, pid, "--expect-mode", "test", "--confirmation", evidence)


def test_only_known_environment_secrets_are_probed(monkeypatch, tmp_path):
    resend_world(monkeypatch, tmp_path)
    assert "not an environment secret" in refused("env-secret", UNIT, "PATH")
