"""What monitoring may read and who may write its state (findings F-1 and F-3), checked without a database.

* F-3: kalillac_ops.finance_view, the only finance code monitoring runs, never names `account_id`, and the
  column allowlist it documents is exactly what deploy/ops/monitor-role.sql.template grants (the PostgreSQL
  test tests/test_ops_monitor_role_pg.py proves the grants themselves).
* F-1: state files are 0600 unless they are the application's outputs for a separate monitoring user (0640),
  and no other mode can be asked for; the unit templates run monitoring as its own user.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import stat

import pytest

from kalillac_ops import storefile

CANDIDATE = Path(__file__).resolve().parents[1]
ROOT = CANDIDATE.parent
FINANCE_VIEW = CANDIDATE / "kalillac_ops" / "finance_view.py"
GRANTS = ROOT / "deploy" / "ops" / "monitor-role.sql.template"
UNITS = ROOT / "deploy" / "ops"


def _allowlist():
    tree = ast.parse(FINANCE_VIEW.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in ("RESERVATION_COLUMNS", "ACCOUNT_BUCKET_COLUMNS"):
            found[node.targets[0].id] = tuple(ast.literal_eval(node.value))
    return found


def test_the_finance_view_never_names_the_account_identifier():
    tree = ast.parse(FINANCE_VIEW.read_text(encoding="utf-8"))
    docstrings = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)
                  and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr != "account_id"
        if isinstance(node, ast.Name):
            assert node.id != "account_id"
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            assert "account_id" not in node.value, node.value
    allowed = _allowlist()
    assert "account_id" not in allowed["RESERVATION_COLUMNS"] + allowed["ACCOUNT_BUCKET_COLUMNS"]


@pytest.mark.parametrize("table,name", [("finance_reservations", "RESERVATION_COLUMNS"),
                                        ("finance_account_buckets", "ACCOUNT_BUCKET_COLUMNS")])
def test_the_grant_template_grants_exactly_the_allowlist(table, name):
    text = GRANTS.read_text(encoding="utf-8")
    for statement in text.split(";"):
        body = "\n".join(line for line in statement.splitlines() if not line.lstrip().startswith("--"))
        if re.search(r"GRANT\s+SELECT\s+ON\b", body, re.I):
            assert not re.search(rf"\b{table}\b", body), "table-level grant on " + table
    match = re.search(rf"GRANT\s+SELECT\s*\(([^)]*)\)\s+ON\s+TABLE\s+(kalillac\.)?{table}\b", text, re.I)
    assert match, table
    granted = tuple(column.strip() for column in match.group(1).split(","))
    assert set(granted) == set(_allowlist()[name]) and "account_id" not in granted


@pytest.mark.skipif(os.name != "posix", reason="file modes")
@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_state_files_have_only_the_two_modes(tmp_path, mode):
    storefile.write_json(tmp_path / "s.json", {"a": 1}, mode=mode)
    assert stat.S_IMODE((tmp_path / "s.json").stat().st_mode) == mode


@pytest.mark.parametrize("mode", [0o644, 0o666, 0o660, 0o700])
def test_no_wider_mode_can_be_asked_for(tmp_path, mode):
    with pytest.raises(ValueError):
        storefile.write_json(tmp_path / "s.json", {"a": 1}, mode=mode)
    assert not (tmp_path / "s.json").exists()


def _directives(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values.setdefault(key.strip(), []).append(value.strip())
    return values


@pytest.mark.parametrize("unit", ["kalillac-ops-check.service.template", "kalillac-ops-api.service.template"])
def test_monitoring_units_run_as_their_own_user_with_their_own_state(unit):
    values = _directives(UNITS / unit)
    assert values["User"] == ["<OPS_USER>"] and values["Group"] == ["<OPS_GROUP>"]
    assert "<SERVICE_USER>" not in (UNITS / unit).read_text(encoding="utf-8").split("[Service]", 1)[1]
    state = [v for v in values.get("Environment", []) if v.startswith("KALILLAC_OPS_STATE_DIR=")]
    assert state == ["KALILLAC_OPS_STATE_DIR=/var/lib/<UNIT_NAME>-ops"]


def test_the_check_unit_reads_the_application_directory_and_writes_only_its_own():
    values = _directives(UNITS / "kalillac-ops-check.service.template")
    assert "KALILLAC_OPS_APP_SNAPSHOT_DIR=<STATE_DIR>/ops" in values["Environment"]
    assert values["ReadWritePaths"] == ["/var/lib/<UNIT_NAME>-ops"]
    assert values["ReadOnlyPaths"] == ["<STATE_DIR>/ops"]
    assert values["StateDirectoryMode"] == ["0700"]
