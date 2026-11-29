"""Phase 4C.3B S2: governed Spaces are off by default, and the governed module's safety switches cannot be weakened
outside a test-controls process. No database is needed: every case runs in a fresh interpreter with a controlled
environment (no KALILLAC_* or PG* variable is inherited), so module-level state is exactly what a deployment sees.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]

# The class-level methods the governed module wraps (G2 and the shared pipeline entry); everything else it governs
# lives on its own subclasses, so only these can affect a non-governed connection.
_WRAPPED = textwrap.dedent("""
    from psycopg import _cursor_base, _pipeline_base, client_cursor
    def wrapped():
        return {
            "BaseCursor._execute_send": _cursor_base.BaseCursor._execute_send.__module__,
            "ClientCursorMixin._execute_send": client_cursor.ClientCursorMixin._execute_send.__module__,
            "BasePipeline.__init__": _pipeline_base.BasePipeline.__init__.__module__,
            "BasePipeline._enter_gen": _pipeline_base.BasePipeline._enter_gen.__module__,
        }
""")


def _run(code: str, **env_overrides):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KALILLAC_", "PG"))}
    env.update(env_overrides)
    env["PYTHONPATH"] = os.pathsep.join([str(CANDIDATE), str(CANDIDATE / "tests")])
    script = _WRAPPED + "\nimport json, sys\n" + textwrap.dedent(code)
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=CANDIDATE, env=env,
                            timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


_DB = {"KALILLAC_DB_ENABLED": "true", "KALILLAC_DB_PASSWORD": "synthetic-not-a-secret",
       "KALILLAC_DB_HOST": "db.invalid", "KALILLAC_DB_PORT": "5432", "KALILLAC_DB_NAME": "kalillac",
       "KALILLAC_DB_USER": "kalillac_app"}


def test_flag_off_the_space_factory_is_exactly_p1_and_the_governed_module_is_never_imported():
    out = _run("""
        import sys
        before = wrapped()
        from kalillac_db import engine
        from kalillac_db.config import governed_spaces_enabled
        import kalillac_spaces.router as router
        import inspect
        default = inspect.signature(router.build_spaces_router).parameters["session_factory"].default
        p1 = engine.get_session_factory()
        spaces = engine.get_spaces_session_factory()
        print(json.dumps({"enabled": governed_spaces_enabled(), "same": spaces is p1,
                          "is_factory": type(spaces).__name__,
                          "default": default.__name__,
                          "imported": "kalillac_db.governed" in sys.modules,
                          "before": before, "after": wrapped()}))
    """, **_DB)
    assert out["enabled"] is False
    assert out["same"] is True and out["is_factory"] == "sessionmaker"
    assert out["default"] == "get_spaces_session_factory"
    assert out["imported"] is False
    assert out["before"] == out["after"] and "kalillac_db.governed" not in out["after"].values()


def test_flag_off_importing_the_whole_application_does_not_import_the_governed_module():
    out = _run("""
        import sys
        import app_fastapi_candidate
        print(json.dumps({"imported": "kalillac_db.governed" in sys.modules, "after": wrapped()}))
    """)
    assert out["imported"] is False
    assert "kalillac_db.governed" not in out["after"].values()


def test_a_stand_in_factory_answering_every_attribute_takes_the_baseline_path():
    out = _run("""
        import sys
        from unittest.mock import MagicMock
        from kalillac_spaces.router import run_transaction
        factory = MagicMock()
        seen = []
        result = run_transaction(lambda: factory, lambda session: seen.append(session) or "baseline", None, 1.0)
        print(json.dumps({"result": result, "opened": factory.call_count,
                          "imported": "kalillac_db.governed" in sys.modules}))
    """)
    assert out == {"result": "baseline", "opened": 1, "imported": False}


def test_flag_off_values_that_are_not_on_stay_off():
    out = _run("""
        import os
        from kalillac_db.config import governed_spaces_enabled
        r = {}
        for value in ("", "0", "false", "no", "off", "enabled", " "):
            os.environ["KALILLAC_GOVERNED_SPACES"] = value
            r[repr(value)] = governed_spaces_enabled()
        for value in ("1", "true", "TRUE", " on ", "yes"):
            os.environ["KALILLAC_GOVERNED_SPACES"] = value
            r[repr(value)] = governed_spaces_enabled()
        print(json.dumps(r))
    """)
    assert [k for k, v in out.items() if v] == ["'1'", "'true'", "'TRUE'", "' on '", "'yes'"]


def test_flag_on_without_a_database_the_space_factory_stays_none():
    out = _run("""
        import sys
        from kalillac_db import engine
        print(json.dumps({"spaces": engine.get_spaces_session_factory() is None,
                          "imported": "kalillac_db.governed" in sys.modules}))
    """, KALILLAC_GOVERNED_SPACES="1")
    assert out == {"spaces": True, "imported": False}


_PARAMS = """
    from kalillac_db.config import DatabaseConfigError
    from kalillac_db.governed import load_governed_params
    try:
        p = load_governed_params()
        print(json.dumps({"ok": {k: v for k, v in p.items() if k != "password"}}))
    except DatabaseConfigError as e:
        print(json.dumps({"error": str(e)}))
"""


@pytest.mark.parametrize("case,env,needle", [
    ("url-config", {"KALILLAC_DATABASE_URL": "postgresql+psycopg://u:synthetic-pw@db.invalid/kalillac",
                    "KALILLAC_DB_HOSTADDR": "192.0.2.10", "KALILLAC_DB_SSLMODE": "verify-full"},
     "not KALILLAC_DATABASE_URL"),
    ("db-disabled", {"KALILLAC_DB_ENABLED": "false"}, "requires KALILLAC_DB_ENABLED"),
    ("missing-sslmode", {"KALILLAC_DB_HOSTADDR": "192.0.2.10"}, "requires KALILLAC_DB_SSLMODE"),
    ("missing-hostaddr", {"KALILLAC_DB_SSLMODE": "verify-full"}, "requires KALILLAC_DB_HOSTADDR"),
    ("sslmode-prefer", {"KALILLAC_DB_HOSTADDR": "192.0.2.10", "KALILLAC_DB_SSLMODE": "prefer"},
     "no fallback leg"),
    ("sslmode-allow", {"KALILLAC_DB_HOSTADDR": "192.0.2.10", "KALILLAC_DB_SSLMODE": "allow"}, "no fallback leg"),
    ("hostaddr-not-ip", {"KALILLAC_DB_HOSTADDR": "db.invalid", "KALILLAC_DB_SSLMODE": "verify-full"},
     "one literal IP"),
    ("two-hostaddrs", {"KALILLAC_DB_HOSTADDR": "192.0.2.10,192.0.2.11", "KALILLAC_DB_SSLMODE": "verify-full"},
     "one literal IP"),
    ("two-hosts", {"KALILLAC_DB_HOST": "a.invalid,b.invalid", "KALILLAC_DB_HOSTADDR": "192.0.2.10",
                   "KALILLAC_DB_SSLMODE": "verify-full"}, "host must be one explicit value"),
    ("pgservice", {"PGSERVICE": "kalillac", "KALILLAC_DB_HOSTADDR": "192.0.2.10",
                   "KALILLAC_DB_SSLMODE": "verify-full"}, "connection service"),
    ("socket-with-tls", {"KALILLAC_DB_HOST": "/var/run/postgresql", "KALILLAC_DB_SSLMODE": "require"},
     "socket target must set sslmode=disable"),
])
def test_startup_configuration_refusals_name_the_setting_never_its_value(case, env, needle):
    out = _run(_PARAMS, **{**_DB, **env})
    assert "error" in out, (case, out)
    assert needle in out["error"], (case, out)
    for secret in ("synthetic-not-a-secret", "synthetic-pw", "192.0.2.10", "db.invalid", "a.invalid"):
        assert secret not in out["error"], (case, out)


@pytest.mark.parametrize("env,expected", [
    ({"KALILLAC_DB_HOSTADDR": "192.0.2.10", "KALILLAC_DB_SSLMODE": "verify-full",
      "KALILLAC_DB_SSLROOTCERT": "/etc/kalillac/root.crt"},
     {"host": "db.invalid", "hostaddr": "192.0.2.10", "sslmode": "verify-full", "sslrootcert": "/etc/kalillac/root.crt"}),
    ({"KALILLAC_DB_HOST": "/var/run/postgresql", "KALILLAC_DB_SSLMODE": "disable"},
     {"host": "/var/run/postgresql", "hostaddr": "", "sslmode": "disable"}),
])
def test_startup_configuration_accepted_targets(env, expected):
    out = _run(_PARAMS, **{**_DB, **env})
    assert "ok" in out, out
    params = out["ok"]
    for key, value in expected.items():
        assert params[key] == value
    assert params["target_session_attrs"] == "any" and params["load_balance_hosts"] == "disable"
    assert params["gssencmode"] == "disable" and params["application_name"] == "kalillac-spaces-governed"


def test_flag_on_with_spaces_off_the_application_imports_nothing_governed():
    # The startup validation (load_governed_params, refusals above) runs inside the KALILLAC_SPACES_ENABLED block of
    # app_fastapi_candidate.py; with Spaces off there is no Space router, so the flag has no effect at all.
    out = _run("""
        import sys
        import app_fastapi_candidate
        print(json.dumps({"imported": "kalillac_db.governed" in sys.modules, "after": wrapped()}))
    """, **{**_DB, "KALILLAC_GOVERNED_SPACES": "1", "KALILLAC_DB_SSLMODE": "prefer",
            "KALILLAC_DB_HOSTADDR": "192.0.2.10"})
    assert out["imported"] is False
    assert "kalillac_db.governed" not in out["after"].values()


def test_the_application_validates_the_governed_target_at_startup_inside_the_spaces_block():
    source = (CANDIDATE / "app_fastapi_candidate.py").read_text(encoding="utf-8-sig")
    spaces = source.index('if os.getenv("KALILLAC_SPACES_ENABLED"')
    validate = source.index("_load_governed_params()")
    router = source.index("build_spaces_router(\n", validate)
    startup = source.index('api.add_event_handler("startup", _begin_governed_lifecycle)')
    shutdown = source.index('api.add_event_handler("shutdown", _dispose_governed_engine)')
    # Validated before the Space router exists; the lifecycle begins at startup and the engine is fenced and
    # closed at shutdown (nothing recreates it in between).
    assert spaces < validate < startup < shutdown < router


def test_outside_a_test_controls_process_controls_and_hooks_are_read_only_and_trace_is_off():
    out = _run("""
        from kalillac_db import governed
        r = {"pins_ok": governed.PINS_OK, "trace": governed.TRACE, "test_mode": governed._TEST_MODE,
             "all_on": all(governed.CONTROLS.values()), "after": wrapped()}
        for name, mapping, key, value in (("controls", governed.CONTROLS, "owner_token", False),
                                          ("hooks", governed.TEST_HOOKS, "on_queue_get", print)):
            try:
                mapping[key] = value
                r[name] = "writable"
            except TypeError:
                r[name] = "read-only"
        try:
            governed.reset_test_controls()
            r["reset"] = "allowed"
        except RuntimeError:
            r["reset"] = "refused"
        try:
            governed.CONTROLS.clear()
            r["clear"] = "allowed"
        except AttributeError:
            r["clear"] = "refused"
        print(json.dumps(r))
    """)
    assert out["pins_ok"] is True and out["trace"] is False and out["test_mode"] is False and out["all_on"] is True
    assert out["controls"] == out["hooks"] == "read-only"
    assert out["reset"] == "refused" and out["clear"] == "refused"
    assert set(out["after"].values()) == {"kalillac_db.governed"}     # installed: the pins hold in this environment


def test_a_test_controls_value_other_than_1_does_not_enable_test_mode():
    out = _run("""
        from kalillac_db import governed
        print(json.dumps({"test_mode": governed._TEST_MODE, "type": type(governed.CONTROLS).__name__}))
    """, KALILLAC_GOVERNED_TEST_CONTROLS="true", KALILLAC_GOVERNED_TRACE="yes")
    assert out == {"test_mode": False, "type": "mappingproxy"}


_TAMPER = {
    "psycopg-version": "import psycopg; psycopg.__version__ = '3.3.7'",
    "sqlalchemy-version": "import sqlalchemy; sqlalchemy.__version__ = '2.0.55'",
    "signature": ("from psycopg import _cursor_base\n"
                  "_orig = _cursor_base.BaseCursor._start_query\n"
                  "def _start_query(self, query=None, extra=None):\n"
                  "    return _orig(self, query)\n"
                  "_cursor_base.BaseCursor._start_query = _start_query"),
    # S2 correction (S2-3): the distributions, the active backend and its module identity.
    "psycopg-binary-distribution": ("import importlib.metadata as m\n_v = m.version\n"
                                    "m.version = lambda n: '3.3.5' if n == 'psycopg-binary' else _v(n)"),
    "psycopg-binary-missing": ("import importlib.metadata as m\n_v = m.version\n"
                               "def version(n):\n"
                               "    if n == 'psycopg-binary':\n"
                               "        raise m.PackageNotFoundError(n)\n"
                               "    return _v(n)\n"
                               "m.version = version"),
    "sqlalchemy-distribution": ("import importlib.metadata as m\n_v = m.version\n"
                                "m.version = lambda n: '2.0.53' if n == 'SQLAlchemy' else _v(n)"),
    "implementation-name": "import psycopg; psycopg.pq.__impl__ = 'python'",
    "backend-module": ("import psycopg\n"
                       "class PGconn: pass\n"
                       "PGconn.__module__ = 'psycopg.pq.pq_ctypes'\n"
                       "psycopg.pq.PGconn = PGconn"),
    "binary-module-version": "import psycopg, psycopg_binary; psycopg_binary.__version__ = '3.3.5'",
}

_PROBE = """
before = wrapped()
from kalillac_db import governed
from kalillac_db.config import DatabaseConfigError
r = {"pins_ok": governed.PINS_OK, "problems": list(governed.PIN_PROBLEMS), "same": before == wrapped()}
try:
    governed.GovernedEngine({"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": "5432", "dbname": "x",
                             "user": "x", "target_session_attrs": "any", "load_balance_hosts": "disable",
                             "gssencmode": "disable", "sslmode": "disable"})
    r["engine"] = "constructed"
except governed.GovernedError as e:
    r["engine"] = type(e).__name__
try:
    governed.load_governed_params()
    r["startup"] = "accepted"
except DatabaseConfigError as e:
    r["startup"] = str(e)
print(json.dumps(r))
"""

_STARTUP_ENV = {**_DB, "KALILLAC_DB_HOSTADDR": "192.0.2.10", "KALILLAC_DB_SSLMODE": "verify-full"}


@pytest.mark.parametrize("mismatch", sorted(_TAMPER))
def test_a_pin_mismatch_installs_no_wrapper_and_every_governed_engine_refuses(mismatch):
    out = _run(_TAMPER[mismatch] + _PROBE, **_STARTUP_ENV)
    assert out["pins_ok"] is False and len(out["problems"]) == 1, out["problems"]
    assert out["same"] is True                       # not one class-level method was replaced
    assert out["engine"] != "constructed"
    # Start-up with the flag on refuses before anything governed starts, naming the problem, never a secret.
    assert out["startup"].startswith("KALILLAC_GOVERNED_SPACES requires the pinned database runtime")
    assert out["problems"][0] in out["startup"]
    assert "synthetic-not-a-secret" not in out["startup"] and "192.0.2.10" not in out["startup"]


def test_the_exact_installed_stack_satisfies_every_pin():
    out = _run("""
        import importlib.metadata as m, psycopg, psycopg_binary, sqlalchemy
        before = wrapped()
        from kalillac_db import governed
        print(json.dumps({"pins_ok": governed.PINS_OK, "problems": list(governed.PIN_PROBLEMS),
                          "impl": psycopg.pq.__impl__, "module": psycopg.pq.PGconn.__module__,
                          "dists": {d: m.version(d) for d in governed.PINNED_DISTRIBUTIONS},
                          "binary": psycopg_binary.__version__, "libpq": psycopg.pq.version(),
                          "installed": set(wrapped().values()) == {"kalillac_db.governed"}}))
    """)
    assert out["pins_ok"] is True and out["problems"] == []
    assert out["impl"] == "binary" and out["module"] == "psycopg_binary.pq" and out["binary"] == "3.3.6"
    assert out["dists"] == {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "SQLAlchemy": "2.0.54"}
    assert out["installed"] is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the substituted backend uses the Linux wheel's libpq")
def test_a_real_substituted_backend_is_refused_with_no_wrapper_installed(tmp_path):
    """The real alternative: psycopg's pure-Python ctypes backend (PSYCOPG_IMPL=python), loaded against the
    psycopg-binary wheel's own bundled libpq through a temporary symlink. Nothing is installed."""
    import glob
    import importlib.util
    spec = importlib.util.find_spec("psycopg_binary")             # located, not imported
    libs = os.path.join(os.path.dirname(os.path.dirname(spec.origin)), "psycopg_binary.libs")
    libpq = sorted(glob.glob(os.path.join(libs, "libpq*.so*")))
    assert libpq, "the psycopg-binary wheel bundles libpq"
    os.symlink(libpq[0], tmp_path / "libpq.so")
    out = _run(textwrap.dedent("""
        import psycopg
        loaded = {"impl": psycopg.pq.__impl__, "module": psycopg.pq.PGconn.__module__}
    """) + _PROBE.replace('r = {"pins_ok"', 'r = {**loaded, "pins_ok"'),
               PSYCOPG_IMPL="python", LD_LIBRARY_PATH=f"{tmp_path}{os.pathsep}{libs}", **_STARTUP_ENV)
    assert out["impl"] == "python" and out["module"] == "psycopg.pq.pq_ctypes"   # really the other backend
    assert out["pins_ok"] is False
    assert any("implementation 'python'" in p for p in out["problems"])
    assert any("backend module" in p for p in out["problems"])
    assert out["same"] is True and out["engine"] == "Ungovernable"
    assert out["startup"].startswith("KALILLAC_GOVERNED_SPACES requires the pinned database runtime")
