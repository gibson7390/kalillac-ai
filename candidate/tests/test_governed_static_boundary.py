"""Phase 4C.3B S2: the static driver-access boundary (tools/check_governed_boundary.py).

The real runtime tree complies; every planted violation is caught (negative controls); the allow-list is exact in both
directions. The check enforces the trusted interface for ordinary code; it is not a claim against hostile code.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]
TOOL = CANDIDATE / "tools" / "check_governed_boundary.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_governed_boundary", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


boundary = _load()


def _copy_runtime(dst: Path):
    for path, rel in boundary.runtime_files(CANDIDATE):
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    governed = dst / boundary.GOVERNED_MODULE
    governed.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CANDIDATE / boundary.GOVERNED_MODULE, governed)


def test_the_real_runtime_tree_complies():
    result = subprocess.run([sys.executable, str(TOOL)], capture_output=True, text=True, cwd=CANDIDATE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 violations" in result.stdout
    violations, counts = boundary.scan(CANDIDATE)
    assert violations == []
    assert dict(counts) == boundary.ALLOWED       # every finding is an allow-listed, justified use; nothing else


def test_the_governed_module_itself_is_not_scanned_and_tests_tools_migrations_are_excluded():
    rels = {rel for _, rel in boundary.runtime_files(CANDIDATE)}
    assert boundary.GOVERNED_MODULE not in rels
    assert not any(part in rel.split("/") for rel in rels for part in ("tests", "tools", "migrations"))
    assert "kalillac_spaces/router.py" in rels and "kalillac_db/engine.py" in rels


PLANTED = {
    "psycopg-import": "import psycopg\n",
    "psycopg-submodule-alias": "import psycopg.pq as pq\n",
    "psycopg-from-import": "from psycopg import pq\n",
    "psycopg-binary": "import psycopg_binary\n",
    "pgconn-attribute": "def f(c):\n    return c.pgconn\n",
    "pgconn-getattr": "def f(c):\n    return getattr(c, 'pgconn')\n",
    "pgconn-setattr": "def f(c):\n    setattr(c, 'pgconn', None)\n",
    "driver-connection": "def f(c):\n    return c.connection.driver_connection\n",
    "dbapi-connection": "def f(c):\n    return c.connection.dbapi_connection\n",
    "connection-chain": "def f(c):\n    return c.connection.connection\n",
    "client-cursor-import": "from somewhere import ClientCursor\n",
    "pipeline-attribute": "def f(c):\n    return c.Pipeline\n",
    "raw-cursor-name": "def f():\n    return RawCursor\n",
    "listener-before-cursor-execute": "from sqlalchemy import event\ndef f(e):\n"
                                      "    event.listen(e, 'before_cursor_execute', lambda *a: None)\n",
    "listener-do-execute": "from sqlalchemy import event\ndef f(e):\n"
                           "    @event.listens_for(e, 'do_execute')\n    def g(*a):\n        return None\n",
    "listener-commit": "from sqlalchemy import event\ndef f(e):\n    event.listen(e, 'commit', print)\n",
    "listener-checkout": "from sqlalchemy import event\ndef f(e):\n    event.listen(e, 'checkout', print)\n",
    "listener-do-connect": "from sqlalchemy import event\ndef f(e):\n    event.listen(e, 'do_connect', print)\n",
    "governed-controls-import": "from kalillac_db.governed import CONTROLS\n",
    "governed-internal-attribute": "from kalillac_db import governed\ndef f():\n    return governed._owned_transaction\n",
    "governed-aliased-attribute": "from kalillac_db import governed as g\ndef f():\n    return g.TEST_HOOKS\n",
    "governed-module-attribute": "import kalillac_db.governed\ndef f():\n    return kalillac_db.governed.CONTROLS\n",
    "governed-relative-import": "from . import governed\ndef f():\n    return governed.GovernedEngine\n",
    # S2 correction (S2-2): every ordinary registration form, and execution interception.
    "listener-imported-alias": "from sqlalchemy.event import listen as register\ndef f(e, h):\n"
                               "    register(e, 'do_execute', h)\n",
    "listener-keywords": "from sqlalchemy import event\ndef f(e, h):\n"
                         "    event.listen(target=e, identifier='checkout', fn=h)\n",
    "listener-keywords-unresolved-module": "def f(ev, e, h):\n    ev.listen(target=e, identifier='checkout', fn=h)\n",
    "listener-dict-unpacking": "from sqlalchemy import event\ndef f(e, h):\n"
                               "    event.listen(**{'target': e, 'identifier': 'checkout', 'fn': h})\n",
    "listener-star-unpacking": "from sqlalchemy import event\ndef f(args):\n    event.listen(*args)\n",
    "listener-qualified": "import sqlalchemy.event\ndef f(e, h):\n"
                          "    sqlalchemy.event.listen(e, 'before_cursor_execute', h)\n",
    "listener-module-alias": "import sqlalchemy.event as sae\ndef f(e, h):\n    sae.listen(e, 'commit', h)\n",
    "listener-event-alias": "from sqlalchemy import event as ev\ndef f(e, h):\n    ev.listen(e, 'connect', h)\n",
    "listener-rebound-name": "from sqlalchemy import event\nregister = event.listen\ndef f(e, h):\n"
                             "    register(e, 'do_executemany', h)\n",
    "listener-aliased-decorator": "from sqlalchemy.event import listens_for as on\ndef f(e):\n"
                                  "    @on(e, identifier='checkout')\n    def g(*a):\n        return None\n",
    "listener-dynamic-event": "from sqlalchemy import event\ndef f(e, name, h):\n    event.listen(e, name, h)\n",
    "listener-orm-execution-event": "from sqlalchemy import event\ndef f(s, h):\n    event.listen(s, 'do_orm_execute', h)\n",
    "listener-getattr": "from sqlalchemy import event\ndef f():\n    return getattr(event, 'listen')\n",
    "listener-dispatch": "def f(e, h):\n    e.dispatch.before_cursor_execute.append(h)\n",
    "listener-star-import": "from sqlalchemy.event import *\n",
    "interception-assignment": "from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg\ndef f(h):\n"
                               "    PGDialect_psycopg.do_execute = h\n",
    "interception-setattr": "def f(d, h):\n    setattr(d, 'do_commit', h)\n",
    "interception-override": "class D:\n    def do_execute(self, cursor, statement, parameters, context=None):\n"
                             "        return None\n",
    "interception-cursor-execute": "def f(c, h):\n    c.execute = h\n",
    # S2 final correction: the reviewer's annotated and API-alias forms, and the other ordinary binding forms the
    # one symbol table resolves.
    "listener-annotated-callable-alias": "from typing import Callable\nfrom sqlalchemy import event\n"
                                         "register: Callable = event.listen\ndef f(e, h):\n"
                                         "    register(e, 'checkout', h)\n",
    "listener-annotated-module-alias": "from typing import Any\nfrom sqlalchemy import event\nev: Any = event\n"
                                       "register = ev.listen\ndef f(e, h):\n    register(e, 'checkout', h)\n",
    "listener-event-api-import-alias-rebound": "from sqlalchemy.event import api as event_api\n"
                                               "register = event_api.listen\ndef f(e, h):\n"
                                               "    register(e, 'do_execute', h)\n",
    "listener-walrus": "from sqlalchemy import event\ndef f(e, h):\n    (r := event.listen)(e, 'commit', h)\n",
    "listener-tuple-unpacking": "from sqlalchemy import event\nr, n = event.listen, 1\ndef f(e, h):\n"
                                "    r(e, 'commit', h)\n",
    "listener-importlib": "import importlib\nev = importlib.import_module('sqlalchemy.event')\ndef f(e, h):\n"
                          "    reg = ev.listen\n    reg(e, 'commit', h)\n",
    "listener-partial": "import functools\nfrom sqlalchemy import event\nreg = functools.partial(event.listen)\n"
                        "def f(e, h):\n    reg(e, 'commit', h)\n",
    "listener-binding-after-use": "from sqlalchemy import event\ndef f(e, h):\n    later(e, 'commit', h)\n"
                                  "later = event.listen\n",
    "event-api-import-only": "from sqlalchemy import event\n",
    "event-api-qualified-reference": "import sqlalchemy\ndef f():\n    return sqlalchemy.event\n",
    "event-api-dunder-import": "def f():\n    return __import__('sqlalchemy.event')\n",
    # S2 mechanism closure: the terminating, scope-aware, set-valued binding analysis.
    "listener-module-then-callable-rebinding": "from sqlalchemy import event\nr = event\nr = event.listen\n"
                                               "def f(e, h):\n    r(e, 'checkout', h)\n",
    "listener-self-referential-rebinding": "from sqlalchemy import event\nx = event\nx = x.listen\n"
                                           "def f(e, h):\n    x(e, 'checkout', h)\n",
    "listener-repeated-assignment": "from sqlalchemy import event\nr = print\nr = event.listen\nr = print\n"
                                    "def f(e, h):\n    r(e, 'checkout', h)\n",
    "listener-chained-aliases": "from sqlalchemy import event\na = event\nb = a\nc = b.listen\nd = c\n"
                                "def f(e, h):\n    d(e, 'checkout', h)\n",
    "listener-cyclic-assignments": "from sqlalchemy import event\na = None\nb = a\na = b\na = event.listen\n"
                                   "def f(e, h):\n    b(e, 'checkout', h)\n",
    "listener-conditional-binding": "from sqlalchemy import event\nimport os\nif os.environ.get('X'):\n"
                                    "    reg = event.listen\nelse:\n    reg = print\ndef f(e, h):\n"
                                    "    reg(e, 'checkout', h)\n",
    "listener-conditional-expression": "from sqlalchemy import event\nimport os\n"
                                       "reg = event.listen if os.environ.get('X') else print\ndef f(e, h):\n"
                                       "    reg(e, 'checkout', h)\n",
    "listener-global-from-function": "from sqlalchemy import event\nreg = print\ndef setup():\n    global reg\n"
                                     "    reg = event.listen\ndef f(e, h):\n    reg(e, 'checkout', h)\n",
    "listener-nonlocal-closure": "from sqlalchemy import event\ndef outer(e, h):\n    reg = print\n"
                                 "    def bind():\n        nonlocal reg\n        reg = event.listen\n    bind()\n"
                                 "    reg(e, 'checkout', h)\n",
}

_EXPECTED_RULE = {
    "psycopg-": "psycopg-import", "pgconn-": "driver-attribute", "driver-connection": "driver-attribute",
    "dbapi-connection": "driver-attribute", "connection-chain": "connection-chain",
    "client-cursor-import": "driver-entry", "pipeline-attribute": "driver-entry", "raw-cursor-name": "driver-entry",
    "listener-": "listener", "governed-": "governed-internal", "interception-": "interception",
    "event-api-": "event-api",
}


INSIDE_BOUNDARY = {
    # Appended to the permitted registration_startup.py (which already imports `event`): the alias is tracked and
    # the extra registration is counted against the exact allowance there too.
    "annotated-callable-alias": "\n\nfrom typing import Callable as _C\n_register: _C = event.listen\n"
                                "def _planted(e, h):\n    _register(e, 'checkout', h)\n",
    "annotated-module-alias": "\n\nfrom typing import Any as _A\n_ev: _A = event\n_reg = _ev.listen\n"
                              "def _planted(e, h):\n    _reg(e, 'checkout', h)\n",
    "event-api-import-alias-rebound": "\n\nfrom sqlalchemy.event import api as _event_api\n"
                                      "_reg = _event_api.listen\ndef _planted(e, h):\n    _reg(e, 'checkout', h)\n",
}


@pytest.mark.parametrize("name", sorted(INSIDE_BOUNDARY))
def test_negative_control_an_aliased_registration_inside_the_boundary_is_counted(tmp_path, name):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") + INSIDE_BOUNDARY[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    # The alias is resolved and its registration counted against the exact allowance; since the S2 admission
    # correction the alias itself is also refused by the canonical-form rule inside the permitted files.
    assert len(violations) == 2, violations
    assert all(v.startswith("kalillac_accounts/registration_startup.py:") for v in violations)
    assert sum(v.endswith("listener checkout (2 found, 1 allowed)") for v in violations) == 1
    assert sum(": event-api-noncanonical: " in v for v in violations) == 1


def test_the_permitted_registration_boundary_is_exactly_the_approved_registration_files():
    assert boundary.PERMITTED_EVENT_API_FILES == {"kalillac_accounts/registration_startup.py",
                                                  "kalillac_accounts/v1_authority.py"}


@pytest.mark.parametrize("name", sorted(PLANTED))
def test_negative_control_each_planted_violation_fails(tmp_path, name):
    _copy_runtime(tmp_path)
    planted = tmp_path / "kalillac_db" / "planted_violation.py"
    planted.write_text(PLANTED[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    hits = [v for v in violations if v.startswith("kalillac_db/planted_violation.py")]
    assert hits, (name, violations)
    rule = next(r for prefix, r in _EXPECTED_RULE.items() if name.startswith(prefix))
    assert any(f": {rule} " in h for h in hits), (name, hits)
    if name.startswith(("listener-", "event-api-")) and "sqlalchemy" in PLANTED[name]:
        # Outside the permitted files, merely naming the SQLAlchemy event API is a violation of its own.
        assert any(": event-api reference outside the permitted registration boundary" in h for h in hits), hits
    assert [v for v in violations if v not in hits] == []          # the rest of the copied tree still complies
    result = subprocess.run([sys.executable, str(TOOL), str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 1 and "planted_violation.py" in result.stdout


def test_negative_control_one_more_use_in_an_allow_listed_file_fails(tmp_path):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "v1_security.py"
    target.write_text(target.read_text(encoding="utf-8-sig") +
                      "\n\ndef _planted(c):\n    return c.connection.driver_connection\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == ["kalillac_accounts/v1_security.py:" + violations[0].split(":", 2)[1] +
                          ": driver-attribute driver_connection (2 found, 1 allowed)"]


def test_negative_control_a_stale_allow_list_entry_fails(tmp_path):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    text = target.read_text(encoding="utf-8-sig")
    registration = '@event.listens_for(engine,"checkout")'
    assert text.count(registration) == 1
    # Remove the registration itself (any registration counts, whatever its event, so renaming would not do).
    target.write_text(text.replace(registration, "@(lambda function: function)"), encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == ["kalillac_accounts/registration_startup.py: allow-list entry listener checkout no longer "
                          "matches (0 found, 1 allowed): tighten the allow-list"]


def test_negative_control_public_governed_names_are_allowed(tmp_path):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_ok.py").write_text(
        "from kalillac_db.governed import GovernedSessionFactory, run_space_transaction\n"
        "from kalillac_db import governed\n"
        "def f():\n    return governed.get_governed_engine, governed.dispose_governed_engine, "
        "governed.load_governed_params\n"
        "def g(sock, emitter, d):\n    sock.listen(5)\n    emitter.dispatch()\n    d.remove(1)\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == []


def test_an_unparsable_runtime_file_fails_closed(tmp_path):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_broken.py").write_text("def f(:\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert len(violations) == 1 and violations[0].startswith("kalillac_db/planted_broken.py:")
    assert "unparsable" in violations[0]


# --- CI trigger coverage (S2-2): an edit anywhere in the scanned tree or the verification inputs runs the gate ----
REPO = CANDIDATE.parent
WORKFLOW = REPO / ".github" / "workflows" / "encryption-s2-governed-verification.yml"
VERIFICATION_INPUTS = ("requirements-production-lock.txt", "requirements-dev.txt", "requirements-database.txt",
                       "requirements-files.txt",
                       ".github/workflows/encryption-s2-governed-verification.yml",
                       ".github/encryption-s2/expected-tests.txt", ".github/scripts/encryption_s2_ci.py")


def _github_glob(pattern: str):
    import re
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


def _trigger_paths():
    import yaml
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = data.get("on", data.get(True))                       # YAML 1.1 reads a bare `on` key as True
    # A push trigger carries no path filter (a verify branch whose commit is already on the remote pushes no new
    # files, and a filter would skip it silently): it runs on every push of its branches, so it covers the tree.
    return {event: on[event]["paths"] for event in ("pull_request",)}, on


def _inputs():
    files = sorted(p.relative_to(REPO).as_posix() for p in CANDIDATE.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts)
    return files + [f for f in VERIFICATION_INPUTS if (REPO / f).exists()]


def _uncovered(paths, files):
    regexes = [_github_glob(p) for p in paths]
    return [f for f in files if not any(r.fullmatch(f) for r in regexes)]


def test_ci_triggers_cover_the_whole_scanned_tree_and_every_verification_input():
    filters, on = _trigger_paths()
    files = _inputs()
    scanned = {f"candidate/{rel}" for _, rel in boundary.runtime_files(CANDIDATE)}
    assert scanned <= set(files) and len(scanned) >= 168
    assert set(VERIFICATION_INPUTS) <= set(files)                # every named input exists in the tree
    for event, paths in filters.items():
        assert _uncovered(paths, files) == [], event
    assert not {"paths", "paths-ignore", "branches-ignore"} & set(on["push"])   # no push filter can skip a file
    assert on["push"]["branches"] == ["feat/**", "verify/encryption-s2/**"] and "workflow_dispatch" in on


def test_negative_control_the_original_narrow_triggers_leave_scanned_files_uncovered():
    original = ["candidate/kalillac_db/**", "candidate/kalillac_spaces/**", "candidate/kalillac_routing/request_budget.py",
                "candidate/app_fastapi_candidate.py", "candidate/tools/check_governed_boundary.py",
                "candidate/tools/run_with_disposable_postgres.py", "candidate/tests/test_governed_*.py",
                "candidate/tests/governed_pg_support.py", "candidate/tests/registration_test_support.py",
                "candidate/tests/space_files_pg_support.py", "requirements-database.txt",
                ".github/workflows/encryption-s2-governed-verification.yml"]
    missing = _uncovered(original, _inputs())
    assert "candidate/kalillac_accounts/v1_security.py" in missing           # scanned, but not a trigger
    assert "candidate/kalillac_files/package.py" in missing
    assert "requirements-production-lock.txt" in missing


# --- S2 mechanism closure: termination, scope precision and explicit bounded results ------------------------------
def test_scope_shadowing_and_unrelated_names_produce_no_finding(tmp_path):
    """Precision: a parameter or a class attribute named `event`, and calls named listen with one argument, in a
    file that never imports SQLAlchemy's event API, are not findings."""
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_ok_scopes.py").write_text(
        "def handler(event):\n    return event.listen(1)\n"
        "class C:\n    event = 1\n    def m(self, listen):\n        return listen\n"
        "def outer():\n    event = object()\n    def inner():\n        return event\n    return inner\n",
        encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == []


def test_a_function_local_shadow_inside_the_boundary_is_not_counted(tmp_path):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") +
                      "\n\ndef _planted_f():\n    reg = event.listen\n    reg = None\n"
                      "def _planted_g(e, h):\n    reg = print\n    reg(e, 'checkout', h)\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    # _planted_g's reg is print: scopes are not merged, so no second checkout registration is counted. The alias
    # in _planted_f is refused by the canonical-form rule (S2 admission correction), and only that.
    assert len(violations) == 1 and ": event-api-noncanonical: " in violations[0], violations
    import ast as _ast
    source = target.read_text(encoding="utf-8")
    analysis = boundary._Analysis(_ast.parse(source), source)
    planted_g = next(s for s in analysis.scopes if getattr(s.node, "name", None) == "_planted_g")
    assert analysis.lookup(planted_g, "reg") == frozenset() and not analysis.scope_errors


def test_an_event_api_value_the_analysis_cannot_follow_is_an_explicit_violation(tmp_path):
    """Inside the permitted files, an event-API value passed out (argument, return, container, attribute) cannot be
    followed by a static analysis: it is reported explicitly rather than silently passed."""
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") +
                      "\n\ndef _planted_helper(f):\n    return f\n_planted_helper(event.listen)\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert sum("event-api-escape" in v for v in violations) == 1, violations
    assert all(v.startswith("kalillac_accounts/registration_startup.py:") for v in violations)
    # The same value outside a canonical registration call is also refused by the canonical-form rule.
    assert len(violations) == 2 and sum(": event-api-noncanonical: " in v for v in violations) == 1


def test_the_reviewers_non_converging_rebinding_terminates_quickly(tmp_path):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_rebinding.py").write_text(
        "from sqlalchemy import event\nx = event\nx = event.listen\nx = event\n"
        "def f(e, h):\n    x(e, 'checkout', h)\n", encoding="utf-8")
    t0 = __import__("time").monotonic()
    result = subprocess.run([sys.executable, str(TOOL), str(tmp_path)], capture_output=True, text=True, timeout=60)
    elapsed = __import__("time").monotonic() - t0
    assert result.returncode == 1 and elapsed < 30
    assert "planted_rebinding.py" in result.stdout and "listener checkout" in result.stdout


def test_a_large_alternating_binding_cycle_terminates(tmp_path):
    """Stress: 300 names, each rebound alternately to the module and to its registration callable, in a cycle."""
    lines = ["from sqlalchemy import event", "a0 = event"]
    for i in range(1, 300):
        lines.append(f"a{i} = a{i - 1}.listen if {i} % 2 else a{i - 1}")
        lines.append(f"a{i - 1} = a{i}")
    lines.append("a0 = a299")
    lines.append("def f(e, h):\n    a299(e, 'checkout', h)")
    source = "\n".join(lines) + "\n"
    import ast
    import time as _time
    t0 = _time.monotonic()
    analysis = boundary._Analysis(ast.parse(source))
    elapsed = _time.monotonic() - t0
    assert not analysis.incomplete and elapsed < 20
    assert boundary.REGISTRATION in analysis.module.kinds["a299"]
    assert {boundary.EVENT_MODULE, boundary.REGISTRATION} <= analysis.module.kinds["a0"]   # both, monotonically


def test_an_exhausted_iteration_bound_is_an_explicit_refusal_not_a_hang(tmp_path, monkeypatch):
    """The bound is unreachable for the monotone lattice; forcing it smaller shows the explicit result."""
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_chain.py").write_text(
        "from sqlalchemy import event\nc = b\nb = a\na = event.listen\n", encoding="utf-8")
    monkeypatch.setattr(boundary, "ALL_KINDS", ())                      # bound = 0 * bindings + 2 passes
    violations, _ = boundary.scan(tmp_path)
    assert any(v.startswith("kalillac_db/planted_chain.py: analysis-incomplete") for v in violations)


# --- S2 admission and evidence correction: complete lexical scope resolution ------------------------------------
# Ordinary Python: every binding form, including imports, follows global/nonlocal declarations; comprehension
# targets are local to their comprehension; class bodies are invisible to nested scopes. Each form registers one
# extra `before_cursor_execute` listener that Python itself would install.
SCOPE_FORMS = {
    "global-import": "def install(e, h):\n    global reg\n    from sqlalchemy.event import listen as reg\n"
                     "    reg(e, 'before_cursor_execute', h)\n",
    "global-import-used-elsewhere": "def setup():\n    global reg\n    from sqlalchemy.event import listen as reg\n"
                                    "def install(e, h):\n    reg(e, 'before_cursor_execute', h)\n",
    "nonlocal-import": "def make(e, h):\n    reg = None\n    def install():\n        nonlocal reg\n"
                       "        from sqlalchemy.event import listen as reg\n"
                       "        reg(e, 'before_cursor_execute', h)\n    install()\n",
    "nonlocal-import-used-by-outer": "def make(e, h):\n    reg = None\n    def setup():\n        nonlocal reg\n"
                                     "        from sqlalchemy.event import listen as reg\n    setup()\n"
                                     "    reg(e, 'before_cursor_execute', h)\n",
    "comprehension-target-does-not-shadow": "from sqlalchemy.event import listen as reg\ndef install(e, h):\n"
                                            "    safe = [reg for reg in ['x']]\n"
                                            "    reg(e, 'before_cursor_execute', h)\n",
    "set-dict-generator-targets": "from sqlalchemy.event import listen as reg\ndef install(e, h):\n"
                                  "    a = {reg for reg in ()}\n    b = {reg: 1 for reg in ()}\n"
                                  "    c = list(reg for reg in ())\n    reg(e, 'before_cursor_execute', h)\n",
    "nested-comprehension": "from sqlalchemy.event import listen as reg\ndef install(e, h):\n"
                            "    x = [[reg for reg in r] for r in [()]]\n    reg(e, 'before_cursor_execute', h)\n",
    "walrus-in-comprehension-binds-outside": "from sqlalchemy.event import listen\ndef install(e, h):\n"
                                             "    [(reg := listen) for _ in (1,)]\n"
                                             "    reg(e, 'before_cursor_execute', h)\n",
    "closure-over-alias": "from sqlalchemy import event\ndef make(e, h):\n    reg = event.listen\n"
                          "    def install():\n        reg(e, 'before_cursor_execute', h)\n    return install\n",
    "class-scope-is-skipped": "from sqlalchemy.event import listen as reg\nclass C:\n    reg = print\n"
                              "    def install(self, e, h):\n        reg(e, 'before_cursor_execute', h)\n",
    "annotated-import-alias": "from typing import Any\nimport sqlalchemy.event as sae\ndef install(e, h):\n"
                              "    reg: Any = sae.listen\n    reg(e, 'before_cursor_execute', h)\n",
    "reassignment-after-shadow": "from sqlalchemy import event\ndef install(e, h):\n    reg = print\n"
                                 "    reg = event.listen\n    reg(e, 'before_cursor_execute', h)\n",
}


@pytest.mark.parametrize("name", sorted(SCOPE_FORMS))
def test_s2a_ordinary_scope_forms_are_resolved_outside_the_boundary(tmp_path, name):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_scope.py").write_text(SCOPE_FORMS[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    hits = [v for v in violations if v.startswith("kalillac_db/planted_scope.py")]
    assert any(v.endswith("listener before_cursor_execute (1 found, 0 allowed)") for v in hits), (name, hits)
    assert not any("scope-unresolved" in v for v in hits), hits
    assert [v for v in violations if v not in hits] == []


@pytest.mark.parametrize("name", sorted(SCOPE_FORMS))
def test_s2a_ordinary_scope_forms_inside_the_boundary_are_counted_and_refused(tmp_path, name):
    """Inside a permitted file the extra listener is counted by the scope analysis (an unapproved event) and,
    independently, refused by the canonical-form rule."""
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") + "\n\n" + SCOPE_FORMS[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert any(v.endswith("listener before_cursor_execute (1 found, 0 allowed)") for v in violations), violations
    assert any(": event-api-noncanonical: " in v for v in violations), violations
    assert not any("scope-unresolved" in v for v in violations), violations


def test_s2a_scope_resolution_agrees_with_the_standard_library_symtable():
    """One corpus of ordinary scoping: the resolution and CPython's symtable classify every name of every scope
    alike (local, free, global), and selected bindings land where Python puts them."""
    import ast as _ast
    source = (
        "import os\nfrom sqlalchemy.event import listen as reg\nx = 1\n"
        "def f(a, *args, b=x, **kw):\n    global g\n    from sqlalchemy.event import listen as g\n"
        "    y = [reg for reg in args if reg]\n    z = {k: v for k, v in kw.items()}\n"
        "    w = (q for q in args)\n    [(n := 1) for _ in args]\n"
        "    def inner():\n        nonlocal y\n        y = lambda t: t + x + n\n        return y\n"
        "    class C:\n        c = 1\n        d = [c for _ in ()] if False else None\n"
        "        def m(self):\n            return c, super().__init__\n"
        "    try:\n        pass\n    except Exception as err:\n        del err\n"
        "    match a:\n        case {'k': 1, **rest}:\n            pass\n        case [first, *others]:\n"
        "            pass\n    for i, (j, k2) in enumerate([]):\n        pass\n    with open(os.devnull) as fh:\n"
        "        pass\n    return inner, reg, g, i, fh\n")
    analysis = boundary._Analysis(_ast.parse(source), source)
    assert analysis.scope_errors == [] and not analysis.incomplete
    f = next(s for s in analysis.scopes if getattr(s.node, "name", None) == "f")
    inner = next(s for s in analysis.scopes if getattr(s.node, "name", None) == "inner")
    assert analysis.binding_scope(f, "g") is analysis.module                       # global + import
    assert analysis.binding_scope(inner, "y") is f                                 # nonlocal
    assert analysis.binding_scope(f, "reg") is analysis.module                     # comprehension target local
    assert analysis.binding_scope(f, "n") is f                                     # walrus binds outside
    assert boundary.REGISTRATION in analysis.module.kinds["g"]
    assert boundary.REGISTRATION in analysis.lookup(f, "reg")


@pytest.mark.parametrize("name,source", [
    ("nonlocal-without-binding", "def f():\n    nonlocal x\n    x = 1\n"),
    ("pep695-type-parameters", "def f[T](x: T) -> T:\n    return x\n"),
    ("pep695-type-alias", "type Alias = int\n"),
])
def test_s2a_unsupported_or_invalid_scoping_is_an_explicit_refusal(tmp_path, name, source):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_scope.py").write_text(source, encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert any(v.startswith("kalillac_db/planted_scope.py") and ": scope-unresolved: " in v
               for v in violations), (name, violations)


def test_s2a_a_symtable_disagreement_is_an_explicit_refusal(tmp_path, monkeypatch):
    """If the resolution and symtable ever disagree, the file is refused, never scanned on a guess."""
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_scope.py").write_text("def f():\n    y = 1\n    return y\n",
                                                                encoding="utf-8")
    monkeypatch.setattr(boundary._Analysis, "_classify", lambda self, scope, name: "free")
    violations, _ = boundary.scan(tmp_path)
    assert any(v.startswith("kalillac_db/planted_scope.py") and ": scope-unresolved: " in v for v in violations)


CANONICAL_FORMS = {
    # appended to registration_startup.py: each is an event-API form other than the canonical one
    "aliased-module-import": "def _p(e, h):\n    from sqlalchemy import event as ev\n    return ev\n",
    "event-as-a-parameter": "def _p(event):\n    return event\n",
    "global-declaration-of-event": "def _p():\n    global event\n    return None\n",
    "rebinding-event": "def _p():\n    event = None\n    return event\n",
    "other-module-attribute": "def _p(e, h):\n    return event.contains(e, 'checkout', h)\n",
    "getattr-of-the-module": "def _p(e, h):\n    return getattr(event, 'listen')(e, 'checkout', h)\n",
    "star-import": "from sqlalchemy import *\n",
}


@pytest.mark.parametrize("name", sorted(CANONICAL_FORMS))
def test_s2a_only_the_canonical_registration_form_is_accepted_inside_the_boundary(tmp_path, name):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") + "\n\n" + CANONICAL_FORMS[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert any(v.startswith("kalillac_accounts/registration_startup.py:") and ": event-api-noncanonical: " in v
               for v in violations), (name, violations)


def test_s2a_a_canonical_extra_registration_is_counted_not_called_noncanonical(tmp_path):
    _copy_runtime(tmp_path)
    target = tmp_path / "kalillac_accounts" / "registration_startup.py"
    target.write_text(target.read_text(encoding="utf-8-sig") +
                      "\n\ndef _p(engine, h):\n    event.listen(engine, 'checkout', h)\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert len(violations) == 1 and violations[0].endswith("listener checkout (2 found, 1 allowed)"), violations
