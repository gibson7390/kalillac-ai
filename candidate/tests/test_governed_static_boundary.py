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
}


@pytest.mark.parametrize("name", sorted(PLANTED))
def test_negative_control_each_planted_violation_fails(tmp_path, name):
    _copy_runtime(tmp_path)
    planted = tmp_path / "kalillac_db" / "planted_violation.py"
    planted.write_text(PLANTED[name], encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    hits = [v for v in violations if v.startswith("kalillac_db/planted_violation.py")]
    assert len(hits) == 1, (name, violations)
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
    assert "\"checkout\"" in text or "'checkout'" in text
    target.write_text(text.replace("\"checkout\"", "\"pool_checkout_removed\"")
                      .replace("'checkout'", "'pool_checkout_removed'"), encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == ["kalillac_accounts/registration_startup.py: allow-list entry listener checkout no longer "
                          "matches (0 found, 1 allowed): tighten the allow-list"]


def test_negative_control_public_governed_names_are_allowed(tmp_path):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_ok.py").write_text(
        "from kalillac_db.governed import GovernedSessionFactory, run_space_transaction\n"
        "from kalillac_db import governed\n"
        "def f():\n    return governed.get_governed_engine, governed.dispose_governed_engine, "
        "governed.load_governed_params\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert violations == []


def test_an_unparsable_runtime_file_fails_closed(tmp_path):
    _copy_runtime(tmp_path)
    (tmp_path / "kalillac_db" / "planted_broken.py").write_text("def f(:\n", encoding="utf-8")
    violations, _ = boundary.scan(tmp_path)
    assert len(violations) == 1 and violations[0].startswith("kalillac_db/planted_broken.py:")
    assert "unparsable" in violations[0]
