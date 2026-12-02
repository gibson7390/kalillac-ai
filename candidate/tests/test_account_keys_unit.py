"""Stage S4 without a database: the keyring's strict format, how it is read, the key cache's bounds, transaction
ownership, and the launcher's fatal refusal. Every key here is synthetic random material that protects nothing."""
from __future__ import annotations

import base64
import json
import os
import sys
import uuid

import pytest

import kalillac_keys
from kalillac_keys import KeyStartupRefused, KeyUnavailable, keyring as keyring_module, launcher
from kalillac_keys.keyring import load_keyring, parse_keyring
from kalillac_keys.service import CACHE_ENTRIES, CACHE_IDLE_SECONDS, AccountKeys, _Cache


def _key():
    return base64.b64encode(os.urandom(32)).decode()


def document(**changes):
    base = {"format_version": 2, "deployment_id": str(uuid.uuid4()), "database_instance_id": str(uuid.uuid4()),
            "active_kek": "kek-v1", "keks": [{"version": "kek-v1", "key_b64": _key()}],
            "telemetry_pepper_b64": _key(), "search_cursor_key_b64": _key()}
    base.update(changes)
    return base


def raw(value):
    return json.dumps(value).encode()


def refusal(value):
    with pytest.raises(KeyStartupRefused) as refused:
        parse_keyring(value if isinstance(value, bytes) else raw(value))
    return refused.value.code


def test_a_well_formed_keyring_parses_and_never_shows_material():
    one, two = _key(), _key()
    parsed = parse_keyring(raw(document(active_kek="kek-v2", keks=[{"version": "kek-v1", "key_b64": one},
                                                                 {"version": "kek-v2", "key_b64": two}])))
    assert parsed.active_kek == "kek-v2" and set(parsed.keks) == {"kek-v1", "kek-v2"}
    assert parsed.kek("kek-v1") == base64.b64decode(one) and len(parsed.telemetry_pepper) == 32
    assert repr(parsed) == "Keyring()" and one not in repr(parsed) and one not in str(vars(parsed).keys())
    with pytest.raises(KeyStartupRefused) as refused:
        parsed.kek("kek-v3")
    assert refused.value.code == "kek_missing"


def test_every_malformed_keyring_is_refused_with_a_fixed_code():
    good = document()
    key = good["keks"][0]["key_b64"]
    assert refusal(b"") == "keyring_unreadable" and refusal(b"x" * (16 * 1024 + 1)) == "keyring_unreadable"
    assert refusal(b"{not json") == "keyring_format" and refusal(b"[]") == "keyring_format"
    assert refusal(b'\xff\xfe') == "keyring_format"
    duplicate = raw(good)[:-1] + b', "active_kek": "kek-v1"}'
    assert refusal(duplicate) == "keyring_format"                               # a duplicate key
    assert refusal(raw(good).replace(b'"format_version": 2', b'"format_version": NaN')) == "keyring_format"
    for changed in ({**good, "format_version": 1}, {**good, "format_version": "2"}, {**good, "format_version": True},
                    {**good, "extra": 1}, {k: v for k, v in good.items() if k != "telemetry_pepper_b64"},
                    {**good, "keks": []}, {**good, "keks": {"kek-v1": key}},
                    {**good, "keks": [{"version": "kek-v1", "key_b64": key, "note": "x"}]},
                    {**good, "keks": [{"version": "kek-1", "key_b64": key}]},
                    {**good, "keks": [{"version": "kek-v0", "key_b64": key}]},
                    {**good, "keks": [{"version": "kek-v1", "key_b64": key}, {"version": "kek-v1", "key_b64": _key()}]}):
        assert refusal(changed) == "keyring_format", changed.keys()
    for bad in (key[:-1], key + "A", base64.b64encode(os.urandom(31)).decode(), base64.b64encode(os.urandom(33)).decode(),
                base64.urlsafe_b64encode(b"\xfb\xff" + os.urandom(30)).decode(), key.rstrip("=") + " ", 7, None):
        assert refusal({**good, "keks": [{"version": "kek-v1", "key_b64": bad}]}) == "keyring_key", bad
        assert refusal({**good, "telemetry_pepper_b64": bad}) == "keyring_key"
    # Distinct keys: a KEK reused as the pepper or the cursor key, or twice under two versions.
    assert refusal({**good, "telemetry_pepper_b64": key}) == "keyring_keys_not_distinct"
    assert refusal({**good, "search_cursor_key_b64": good["telemetry_pepper_b64"]}) == "keyring_keys_not_distinct"
    assert refusal({**good, "keks": [{"version": "kek-v1", "key_b64": key},
                                     {"version": "kek-v2", "key_b64": key}]}) == "keyring_keys_not_distinct"
    # Exactly one active KEK, and it is one of the keyring's.
    for active in ("kek-v2", "", None, ["kek-v1"]):
        assert refusal({**good, "active_kek": active}) == "keyring_active_kek"
    for identity in ("not-a-uuid", good["deployment_id"].upper(), good["deployment_id"].replace("-", ""), 5, None):
        assert refusal({**good, "deployment_id": identity}) == "keyring_identity"
        assert refusal({**good, "database_instance_id": identity}) == "keyring_identity"
    with pytest.raises(KeyStartupRefused):
        parse_keyring("not bytes")


def test_the_keyring_path_has_no_default_and_the_protected_loader_is_the_default_reader():
    with pytest.raises(KeyStartupRefused) as refused:
        load_keyring({})
    assert refused.value.code == "keyring_unconfigured"
    good = raw(document())
    seen = []

    def reader(path, ceiling):
        seen.append((path, ceiling))
        return good
    parsed, synthetic = load_keyring({keyring_module.FILE_ENV: "/run/kalillac/keys/content-keyring.json"},
                                     read_protected=reader)
    assert synthetic is False and seen == [("/run/kalillac/keys/content-keyring.json", 16 * 1024)]
    assert parsed.active_kek == "kek-v1"

    def failing(path, ceiling):
        raise RuntimeError("the loader's reason never leaves it")
    with pytest.raises(KeyStartupRefused) as refused:
        load_keyring({keyring_module.FILE_ENV: "/run/x"}, read_protected=failing)
    assert refused.value.code == "keyring_unreadable" and "reason" not in str(refused.value)
    # Only exactly "1" selects the ordinary read; any other value means the protected loader.
    for value in ("true", "yes", "0", "", " 1"):
        seen.clear()
        load_keyring({keyring_module.FILE_ENV: "/run/x", keyring_module.SYNTHETIC_ENV: value}, read_protected=reader)
        assert seen


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes and symlinks")
def test_the_synthetic_read_takes_only_a_private_ordinary_file(tmp_path):
    path = tmp_path / "keyring.json"
    path.write_bytes(raw(document()))
    path.chmod(0o600)
    env = {keyring_module.FILE_ENV: str(path), keyring_module.SYNTHETIC_ENV: "1"}
    parsed, synthetic = load_keyring(env)
    assert synthetic is True and parsed.active_kek == "kek-v1"
    link = tmp_path / "link.json"
    link.symlink_to(path)

    def code(target):
        with pytest.raises(KeyStartupRefused) as refused:
            load_keyring({**env, keyring_module.FILE_ENV: str(target)})
        return refused.value.code
    assert code(link) == "keyring_unreadable"                       # no symlink
    assert code(tmp_path / "absent.json") == "keyring_unreadable"
    assert code(tmp_path) == "keyring_unreadable"                   # not a regular file
    for mode in (0o620, 0o602, 0o666):
        path.chmod(mode)
        assert code(path) == "keyring_unreadable", oct(mode)       # writable by group or others
    path.chmod(0o600)
    path.write_bytes(b"x" * (16 * 1024 + 1))
    assert code(path) == "keyring_unreadable"


def test_the_cache_is_bounded_bound_to_the_stored_wrap_and_forgets_idle_or_evicted_keys():
    now = [0.0]
    cache = _Cache(lambda: now[0])
    account, other = uuid.uuid4(), uuid.uuid4()
    cache.put((account, 1), b"binding-a", b"k" * 32)
    assert cache.get((account, 1), b"binding-a") == b"k" * 32
    # Another stored wrap for the same version: not served, and forgotten.
    assert cache.get((account, 1), b"binding-b") is None and len(cache) == 0, "S4-CACHE-BOUND-TO-WRAP"
    cache.put((account, 1), b"binding-a", b"k" * 32)
    now[0] = CACHE_IDLE_SECONDS + 1
    assert cache.get((account, 1), b"binding-a") is None and len(cache) == 0          # idle for too long
    for version in range(1, 4):
        cache.put((account, version), b"b", b"k" * 32)
    cache.put((other, 1), b"b", b"o" * 32)
    cache.evict(account)
    assert len(cache) == 1 and cache.get((other, 1), b"b") == b"o" * 32
    cache.evict()
    assert len(cache) == 0
    for index in range(CACHE_ENTRIES + 40):
        cache.put((uuid.uuid4(), 1), b"b", b"k" * 32)
    assert len(cache) == CACHE_ENTRIES                              # the oldest entries were dropped
    assert CACHE_ENTRIES * 512 <= 1024 * 1024


class _Session:
    def __init__(self, in_transaction=False):
        self._in, self.new, self.dirty, self.deleted = in_transaction, [], [], []
        self.closed = self.invalidated = False

    def in_transaction(self):
        return self._in

    def invalidate(self):
        self.invalidated = True

    def close(self):
        self.closed = True


def test_the_service_refuses_a_wrong_account_before_any_work_and_never_wraps_without_an_authority():
    parsed = parse_keyring(raw(document()))

    class NoEngine:
        """Any use of the database here is a failure of the test: every refusal below comes first."""
        def __getattr__(self, name):
            raise AssertionError("the database was asked")
    service = AccountKeys(parsed, None, NoEngine(), login="kalillac_runtime_probe")
    for wrong in ("b3f1c0de-0000-4000-8000-000000000000", b"x" * 16, None, 5):
        for call in (service.state, service.ensure, service.write_key, lambda account: service.read_key(account, 1)):
            with pytest.raises(KeyUnavailable) as refused:
                call(wrong)
            assert refused.value.code == "invalid_account"
    for version in (0, -1, "1", None, 1.0, True):
        with pytest.raises(KeyUnavailable) as refused:
            service.read_key(uuid.uuid4(), version)
        assert refused.value.code == "invalid_version"
    # Without an authority no wrap can be made: refused, retryable, never a plaintext fallback.
    with pytest.raises(KeyUnavailable) as refused:
        service.wrap(uuid.uuid4(), 1, b"\x01" * 32)
    assert refused.value.code == "wrap_unavailable" and refused.value.retryable
    assert repr(service) == "AccountKeys()"


def test_outcomes_are_classified_by_evidence_never_by_message(monkeypatch):
    """kalillac_keys.owned: only the governed engine's own evidence decides; a work's own exception passes through."""
    from sqlalchemy.exc import OperationalError
    import kalillac_db.governed as governed
    from kalillac_keys import KeyOutcomeUnknown
    from kalillac_keys import owned

    class State(Exception):
        def __init__(self, sqlstate):
            self.sqlstate = sqlstate

    def raising(error):
        def fake(engine, work, **kwargs):
            raise error
        return fake
    cases = [(governed.UnknownCommit("x"), KeyOutcomeUnknown, "commit_unknown", None),
             (governed.DeadlineExceeded("x"), KeyUnavailable, "deadline_exceeded", True),
             (governed.Cancelled("x"), KeyUnavailable, "cancelled", True),
             (governed.Refused("x"), KeyUnavailable, "database_refused", True),
             (OperationalError("s", {}, State("55P03")), KeyUnavailable, "rolled_back", True),
             (OperationalError("s", {}, State("57014")), KeyUnavailable, "rolled_back", True),
             (OperationalError("s", {}, State("KL050")), KeyUnavailable, "refused_kl050", False),
             (OperationalError("s", {}, State("08006")), KeyUnavailable, "database_unavailable", True)]
    for error, kind, code, retryable in cases:
        monkeypatch.setattr(governed, "run_owned_transaction", raising(error))
        with pytest.raises(kind) as raised:
            owned.run(object(), lambda s: None, deadline=1.0)
        assert raised.value.code == code
        if retryable is not None:
            assert raised.value.retryable is retryable
    own = ValueError("the work's own refusal")
    monkeypatch.setattr(governed, "run_owned_transaction", raising(own))
    with pytest.raises(ValueError) as raised:
        owned.run(object(), lambda s: None, deadline=1.0)
    assert raised.value is own
    # Policy refusals are terminal (a decision about the account); others are not.
    assert KeyUnavailable("deletion_pending").terminal and not KeyUnavailable("rolled_back", retryable=True).terminal


def test_the_flag_is_off_by_default_and_on_only_for_its_exact_spellings():
    assert kalillac_keys.FLAG == "KALILLAC_ACCOUNT_KEYS" and kalillac_keys.account_keys_enabled({}) is False
    for value in ("", "0", "false", "no", "off", "enabled", "2", "y"):
        assert kalillac_keys.account_keys_enabled({kalillac_keys.FLAG: value}) is False
    for value in ("1", "true", "True", " yes ", "ON"):
        assert kalillac_keys.account_keys_enabled({kalillac_keys.FLAG: value}) is True
    assert launcher.prepare({}) is None and launcher.prepare({kalillac_keys.FLAG: "off"}) is None


def test_start_up_refuses_before_any_activation_when_a_prerequisite_is_missing(monkeypatch):
    on = {kalillac_keys.FLAG: "1"}
    monkeypatch.delenv("KALILLAC_DB_ENABLED", raising=False)
    with pytest.raises(KeyStartupRefused) as refused:
        launcher.prepare(on)
    assert refused.value.code == "database_disabled"
    params = {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": "5432", "dbname": "absent", "user": "absent",
              "password": "", "sslmode": "disable", "target_session_attrs": "any", "load_balance_hosts": "disable",
              "gssencmode": "disable", "application_name": "kalillac-unit"}
    with pytest.raises(KeyStartupRefused) as refused:
        launcher.prepare(on, application="kalillac_no_such_application", params=params)
    assert refused.value.code == "application_import_failed"
    with pytest.raises(KeyStartupRefused) as refused:
        launcher.prepare(on, application=None, params=params)
    assert refused.value.code == "keyring_unconfigured"
    # An ungovernable target is refused as such: a host name instead of one literal address, a missing sslmode, or
    # no component settings at all.
    for wrong in ({**params, "host": "db.internal", "hostaddr": ""}, {**params, "sslmode": ""}):
        with pytest.raises(KeyStartupRefused) as refused:
            launcher.key_engine(on, wrong)
        assert refused.value.code == "database_ungovernable"
    with pytest.raises(KeyStartupRefused) as refused:
        launcher.key_engine({}, None)
    assert refused.value.code == "database_ungovernable"
    # Nothing was installed for request code.
    from kalillac_keys import runtime
    assert runtime.installed() is None


def test_the_launcher_exits_non_zero_with_a_fixed_line_when_the_key_start_up_is_refused(monkeypatch, tmp_path, capsys):
    import kalillac_server
    monkeypatch.setenv(kalillac_keys.FLAG, "1")
    monkeypatch.delenv("KALILLAC_DB_ENABLED", raising=False)
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_CMD_ARGS", "UVICORN_RELOAD"):
        monkeypatch.delenv(name, raising=False)
    result = kalillac_server.main(["--deployment-id", "s4-unit", "--port", "8099", "--lock-directory", str(tmp_path)])
    lines = capsys.readouterr().out.splitlines()
    # Fatal: non-zero, one fixed line with a code, and the server was never created or announced.
    assert result == 1 and lines == ["ACCOUNT_KEYS_START_REFUSED code=database_disabled"]
    # The topology refusals still come first, before anything of the key start-up.
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    assert kalillac_server.main(["--deployment-id", "s4-unit", "--lock-directory", str(tmp_path)]) == 2
    assert capsys.readouterr().out.splitlines() == ["LAUNCHER_CONFIG_INVALID"]
