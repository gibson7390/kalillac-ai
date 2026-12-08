"""lib.sh's schema digest canonicalization and system-interpreter check (M1 staging, 2026-12-08).

    python -m pytest deploy/release/tests/test_schema_digest.py -v

The canonicalization itself runs in PostgreSQL: schema-digest-roundtrip.sh proves it on a real PostgreSQL 16 dump
and restore, and launch-schema-rehearsal.sh step 7a on the real 0015 -> 0039 schema. Here: the exact rendered SQL
(only CHECK constraints, only the demonstrated form, only on the evidence of the stored expression) and the
interpreter path check, which needs POSIX ownership.
"""
import os
import re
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


DIGEST = lib_functions("sql_literal", "check_rewrite_sql", "check_canonical_sql", "schema_digest_sql")
INTERPRETER = lib_functions("root_parents_ok", "root_interpreter_ok")


@needs_bash
def test_only_check_constraints_are_canonicalized_and_only_the_restored_in_list_form():
    sql = run(DIGEST + "\nDB_SCHEMA=kalillac schema_digest_sql").stdout
    assert sql.count("CASE WHEN k.contype = 'c' THEN CASE WHEN") == 1
    assert sql.count("regexp_replace") == 3 and sql.count("regexp_count") == 4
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
def test_the_stored_coercion_is_the_evidence_not_the_printed_definition():
    sql = run(DIGEST + "\nDB_SCHEMA=kalillac schema_digest_sql").stdout
    assert "CROSS JOIN LATERAL (SELECT pg_catalog.pg_get_constraintdef(k.oid) AS def, k.conbin::text AS tree) g" in sql
    num = "-?[0-9]+"
    const = (rf"\{{CONST :consttype 1043 :consttypmod -1 :constcollid {num} :constlen -1 :constbyval false "
             rf":constisnull false :location {num} :constvalue [0-9]+ \[[ 0-9-]*\]\}}")
    literals = (rf"\{{ARRAYEXPR :array_typeid 1015 :array_collid {num} :element_typeid 1043 :elements "
                rf"\({const}(?: {const})*\) :multidims false :location {num}\}}")
    created = (rf"\{{ARRAYCOERCEEXPR :arg {literals} :elemexpr \{{RELABELTYPE :arg \{{CASETESTEXPR :typeId 1043 "
               rf":typeMod -1 :collation {num}\}} :resulttype 25 :resulttypmod -1 :resultcollid {num} :relabelformat {num} "
               rf":location {num}\}} :resulttype 1009 :resulttypmod -1 :resultcollid {num} :coerceformat {num} :location {num}\}}")
    relabel = (rf"\{{RELABELTYPE :arg {const} :resulttype 25 :resulttypmod -1 :resultcollid {num} :relabelformat 1 "
               rf":location {num}\}}")
    restored = (rf"\{{ARRAYEXPR :array_typeid 1009 :array_collid {num} :element_typeid 25 :elements "
                rf"\({relabel}(?: {relabel})*\) :multidims false :location {num}\}}")
    lit = "''[A-Za-z0-9_ .-]*''"
    elem = rf"\({lit}::character varying\)::text"
    # First, whatever the definition prints: an array of character varying literals that is not the argument of the
    # ordinary per-element cast to text[] (a function-backed cast prints identically) gets a suffix no canonicalized
    # definition can hold. A tree with an escaped token is never evidence.
    assert (f"CASE WHEN pg_catalog.regexp_count(g.tree, '{literals}') <> pg_catalog.regexp_count(g.tree, '{created}')\n"
            "              OR (pg_catalog.strpos(g.tree, '\\') > 0 AND pg_catalog.strpos(g.tree, '{ARRAYEXPR :array_typeid 1015 ') > 0)\n"
            "           THEN g.def || pg_catalog.chr(1) || 'character varying[] literals not stored under the ordinary cast to text[]'\n") in sql
    # Then the restored form is rewritten only when as many arrays are stored as explicit per-element relabels of
    # character varying literals as are printed in that form; otherwise the definition is digested as printed.
    assert ("         WHEN pg_catalog.strpos(g.tree, '\\') > 0\n"
            f"              OR pg_catalog.regexp_count(g.tree, '{restored}') <> pg_catalog.regexp_count(g.def, 'ARRAY\\[{elem}(?:, {elem})*\\]') THEN g.def\n"
            "         ELSE CASE WHEN pg_catalog.strpos(g.def, pg_catalog.chr(1)) > 0") in sql
    # The stored patterns match PostgreSQL 16's output for the ordinary constraint, created and restored, and not a
    # function-backed cast (trees recorded from PostgreSQL 16.x; schema-digest-roundtrip.sh proves it on a server).
    def c(location, *value):
        return ("{CONST :consttype 1043 :consttypmod -1 :constcollid 100 :constlen -1 :constbyval false :constisnull false "
                f":location {location} :constvalue {len(value)} [ {' '.join(map(str, value))} ]}}")
    free, paid = c(64, 32, 0, 0, 0, 102, 114, 101, 101), c(72, 32, 0, 0, 0, 112, 97, 105, 100)
    array = ("{ARRAYEXPR :array_typeid 1015 :array_collid 100 :element_typeid 1043 :elements (" + free + " " + paid
             + ") :multidims false :location -1}")
    as_created = ("{ARRAYCOERCEEXPR :arg " + array + " :elemexpr {RELABELTYPE :arg {CASETESTEXPR :typeId 1043 :typeMod -1 "
                  ":collation 0} :resulttype 25 :resulttypmod -1 :resultcollid 100 :relabelformat 2 :location -1} "
                  ":resulttype 1009 :resulttypmod -1 :resultcollid 100 :coerceformat 2 :location -1}")
    function_backed = ("{FUNCEXPR :funcid 16395 :funcresulttype 1009 :funcretset false :funcvariadic false :funcformat 2 "
                       ":funccollid 100 :inputcollid 100 :args (" + array + ") :location -1}")
    def r(const):
        return "{RELABELTYPE :arg " + const + " :resulttype 25 :resulttypmod -1 :resultcollid 100 :relabelformat 1 :location -1}"
    as_restored = ("{ARRAYEXPR :array_typeid 1009 :array_collid 100 :element_typeid 25 :elements (" + r(free) + " " + r(paid)
                   + ") :multidims false :location 103}")
    count = lambda pattern, tree: len(re.findall(pattern, tree))
    assert (count(literals, as_created), count(created, as_created)) == (1, 1)
    assert (count(literals, function_backed), count(created, function_backed)) == (1, 0)
    assert (count(literals, as_restored), count(created, as_restored), count(restored, as_restored)) == (0, 0, 1)
    assert count(restored, as_restored.replace(":relabelformat 1", ":relabelformat 2")) == 0   # only an explicit relabel


@needs_bash
def test_sql_literal_doubles_quotes():
    assert run(lib_functions("sql_literal") + "\nsql_literal \"$1\"", "it's ''x''").stdout == "'it''s ''''x'''''"


def interpreter(path):
    return run(INTERPRETER + '\nroot_interpreter_ok "$1"', path)


@needs_bash
@linux_only
@pytest.mark.parametrize("path", ["/usr/bin/python3", os.path.realpath("/usr/bin/python3")])
def test_the_distribution_interpreter_is_accepted_through_its_symlink(path):
    if not Path(path).exists() or os.lstat(path).st_uid != 0 or os.stat(path).st_uid != 0:
        pytest.skip("no root-owned /usr/bin/python3 here")
    result = interpreter(path)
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
        result = interpreter(path)
        assert result.returncode == 1 and reason in result.stderr, (path, result.stderr)


@needs_bash
@linux_only
@pytest.mark.parametrize("path", ["/usr/bin/../bin/python3", "/usr/./bin/python3", "/usr//bin/python3", "/usr/bin/..",
                                  "/usr/bin/python3/", "/"])
def test_an_interpreter_path_that_is_not_written_plainly_is_refused(path):
    result = interpreter(path)
    assert result.returncode == 1 and "has an empty, '.' or '..' component" in result.stderr, (path, result.stderr)


@needs_bash
@linux_only
def test_a_symlinked_directory_in_the_interpreter_path_is_refused_before_it_is_resolved():
    # Merged-/usr distributions (Ubuntu 24.04): /bin -> usr/bin, root's own link, and /bin/python3 is the very same
    # interpreter. It is refused all the same: only the last component may be a link.
    if not (os.path.islink("/bin") and os.path.exists("/bin/python3")):
        pytest.skip("/bin is not a symbolic link to a directory holding python3 here")
    result = interpreter("/bin/python3")
    assert result.returncode == 1 and "/bin is a symbolic link (a directory of /bin/python3)" in result.stderr, result.stderr


@needs_bash
@linux_only
def test_link_targets_are_held_to_the_same_rule_with_root_owned_links():
    """Links that only root can make, in a root-only directory: sudo on a hosted runner (where it must work, so that
    this is never skipped there), root itself elsewhere."""
    hosted = os.environ.get("GITHUB_ACTIONS") == "true"
    sudo = [] if os.getuid() == 0 else ["sudo", "-n"]
    if sudo and not hosted:
        pytest.skip("needs root to make root-owned links (run on the hosted runner, or as root)")
    real = os.path.realpath("/usr/bin/python3")
    if not (os.path.islink("/bin") and real.startswith("/usr/bin/") and os.stat("/usr/bin/python3").st_uid == 0):
        pytest.skip("needs a root-owned /usr/bin/python3 and a merged /usr (/bin -> usr/bin)")
    as_root = lambda *argv: subprocess.run([*sudo, *argv], check=True, capture_output=True, text=True, timeout=30)
    base = as_root("mktemp", "-d", "/usr/lib/kalillac-interpreter-test.XXXXXXXX").stdout.strip()
    assert base.startswith("/usr/lib/kalillac-interpreter-test.")
    try:
        as_root("chmod", "755", base)
        name = os.path.basename(real)
        for link, target in (("absolute", "/usr/bin/python3"), ("relative", "absolute"), ("second", f"{base}/relative"),
                             ("through-bin", f"/bin/{name}"), ("bindir", "/usr/bin"),
                             ("through-bindir", f"{base}/bindir/{name}"), ("relative-through-bindir", f"bindir/{name}"),
                             ("dotdot", f"../../bin/{name}"), ("loop", "loop")):
            as_root("ln", "-s", target, f"{base}/{link}")
        # Accepted: a chain of root's own links through real root-only directories (4 links to the interpreter).
        for link in ("absolute", "relative", "second"):
            result = interpreter(f"{base}/{link}")
            assert result.returncode == 0, (link, result.stderr)
        # Refused: a directory link met in a link's target (absolute or relative), in the path itself, '..' in a
        # target, and a loop.
        for path, reason in ((f"{base}/through-bin", f"/bin is a symbolic link (a directory of /bin/{name})"),
                             (f"{base}/through-bindir", f"{base}/bindir is a symbolic link (a directory of {base}/bindir/{name})"),
                             (f"{base}/relative-through-bindir", f"{base}/bindir is a symbolic link (a directory of {base}/bindir/{name})"),
                             (f"{base}/bindir/{name}", f"{base}/bindir is a symbolic link (a directory of {base}/bindir/{name})"),
                             (f"{base}/dotdot", "has an empty, '.' or '..' component"),
                             (f"{base}/loop", "more than 8 links")):
            result = interpreter(path)
            assert result.returncode == 1 and reason in result.stderr, (path, result.stderr)
        # The ownership rule still holds below a checked path: a directory others can write is refused.
        as_root("mkdir", "-m", "775", f"{base}/shared")
        as_root("ln", "-s", "/usr/bin/python3", f"{base}/shared/python3")
        result = interpreter(f"{base}/shared/python3")
        assert result.returncode == 1 and f"{base}/shared (a directory of {base}/shared/python3) is not root's alone" in result.stderr
    finally:
        as_root("rm", "-rf", "--one-file-system", "--", base)


def test_the_recovery_preflight_uses_the_interpreter_check_and_no_longer_refuses_a_symlink():
    text = LIB.read_text(encoding="utf-8")
    assert 'root_interpreter_ok "$SYSTEM_PYTHON" || die' in text
    assert 'expect_file "$SYSTEM_PYTHON"' not in text
    assert "readonly SYSTEM_PYTHON=/usr/bin/python3" in text
    assert "readlink -e" not in lib_functions("root_parents_ok", "root_interpreter_ok")   # nothing resolves a directory
