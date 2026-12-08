"""lib.sh's schema digest canonicalization and system-interpreter check (M1 staging, 2026-12-08).

    python -m pytest deploy/release/tests/test_schema_digest.py -v

The canonicalization itself runs in PostgreSQL: schema-digest-roundtrip.sh proves it on a real PostgreSQL 16 dump
and restore, and launch-schema-rehearsal.sh step 7a on the real 0015 -> 0039 schema. Here: the exact rendered SQL
(only CHECK constraints, only the demonstrated form) and the interpreter path check, which needs POSIX ownership.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "lib.sh"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="bash")
linux_only = pytest.mark.skipif(not hasattr(os, "getuid") or not Path("/usr/bin/stat").exists() or os.name != "posix",
                                reason="POSIX ownership and GNU stat (Linux)")


def lib_functions(*names):
    """The named top-level function definitions of lib.sh, as bash source (lib.sh itself sets errexit and readonlys)."""
    text = LIB.read_text(encoding="utf-8").splitlines()
    out = []
    for name in names:
        start = next(i for i, line in enumerate(text) if line.startswith(name + "() {"))
        if text[start].rstrip().endswith("}"):
            out.append(text[start])
            continue
        end = next(i for i in range(start + 1, len(text)) if text[i] == "}")
        out.extend(text[start:end + 1])
    return "\n".join(out)


def run(script, *args):
    return subprocess.run([BASH, "-c", script, "_", *args], capture_output=True, text=True, timeout=30)


DIGEST = lib_functions("sql_literal", "check_canonical_sql", "schema_digest_sql")
INTERPRETER = lib_functions("root_owned_dirs", "root_interpreter_ok")


@needs_bash
def test_only_check_constraints_are_canonicalized_and_only_the_restored_in_list_form():
    sql = run(DIGEST + "\nDB_SCHEMA=kalillac schema_digest_sql").stdout
    assert sql.count("CASE WHEN k.contype = 'c' THEN CASE WHEN") == 1
    assert sql.count("regexp_replace") == 3
    # Every other item is digested exactly as PostgreSQL prints it.
    for item in ("pg_catalog.pg_get_indexdef(i.indexrelid)", "pg_catalog.pg_get_triggerdef(t.oid)",
                 "pg_catalog.md5(pg_catalog.pg_get_viewdef(c.oid))", "pg_catalog.pg_get_expr(ad.adbin, ad.adrelid)"):
        assert sql.count(item) == 1
    # The exact patterns: an array directly under ANY whose every element is a plain literal cast to character
    # varying and then to text; nothing broader (no bare parentheses, casts or operators).
    lit = "''[A-Za-z0-9_ .-]*''"
    elem = rf"\({lit}::character varying\)::text"
    assert f"'ANY \\(ARRAY\\[{elem}(?:, {elem})*\\]\\)'" in sql
    assert rf"'\(({lit})::character varying\)::text'" in sql
    assert "'\\1::character varying'" in sql and "'\\&'" in sql
    assert "'ANY ((ARRAY['" in sql and "'])::text[])'" in sql
    # Never rewritten: a definition holding a marker character, a double quote (a quoted identifier), a doubled
    # quote (a quote inside a literal, an empty literal) or any literal that is not plain. Then every quote delimits a
    # plain literal and the pattern cannot be matched across a literal's boundary.
    guard = ("CASE WHEN pg_catalog.strpos(g.def, pg_catalog.chr(1)) > 0 OR pg_catalog.strpos(g.def, pg_catalog.chr(2)) > 0\n"
             "              OR pg_catalog.strpos(g.def, '\"') > 0 OR pg_catalog.strpos(g.def, '''''') > 0\n"
             f"              OR pg_catalog.strpos(pg_catalog.regexp_replace(g.def, '{lit}', '', 'g'), '''') > 0 THEN g.def\n")
    assert guard in sql


@needs_bash
def test_sql_literal_doubles_quotes():
    assert run(lib_functions("sql_literal") + "\nsql_literal \"$1\"", "it's ''x''").stdout == "'it''s ''''x'''''"


@needs_bash
@linux_only
@pytest.mark.parametrize("path", ["/usr/bin/python3", os.path.realpath("/usr/bin/python3")])
def test_the_distribution_interpreter_is_accepted_through_its_symlink(path):
    if not Path(path).exists() or os.lstat(path).st_uid != 0 or os.stat(path).st_uid != 0:
        pytest.skip("no root-owned /usr/bin/python3 here")
    result = run(INTERPRETER + '\nroot_interpreter_ok "$1"', path)
    assert result.returncode == 0, result.stderr


@needs_bash
@linux_only
def test_an_interpreter_path_that_is_not_roots_alone_is_refused(tmp_path):
    if os.getuid() == 0:
        pytest.skip("the refusals need files that root does not own")
    link = tmp_path / "python3"
    link.symlink_to("/usr/bin/python3")
    copy = tmp_path / "copy"
    copy.write_bytes(b"#!/bin/sh\n")
    copy.chmod(0o755)
    for path, reason in ((str(link), "is not root's alone"), (str(copy), "is not root's alone"),
                         ("usr/bin/python3", "not an absolute path"), ("/usr/bin/kalillac-missing", "missing")):
        result = run(INTERPRETER + '\nroot_interpreter_ok "$1"', path)
        assert result.returncode == 1 and reason in result.stderr, (path, result.stderr)


def test_the_recovery_preflight_uses_the_interpreter_check_and_no_longer_refuses_a_symlink():
    text = LIB.read_text(encoding="utf-8")
    assert 'root_interpreter_ok "$SYSTEM_PYTHON" || die' in text
    assert 'expect_file "$SYSTEM_PYTHON"' not in text
    assert "readonly SYSTEM_PYTHON=/usr/bin/python3" in text
