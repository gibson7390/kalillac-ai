"""Phase 4C.3B S2: the mandatory static driver-access boundary (ND-5F section 3).

Runtime code outside kalillac_db/governed.py must not reach the driver connection, import psycopg internals or
unsupported driver entry points, register competing execution, commit or pool listeners, or touch the governed
module's internals. The check is an AST scan (imports, names, attributes, string getattr), not a text search.

This enforces the trusted interface for ordinary, non-hostile code. It does not claim protection against hostile
code running inside the same process.

Usage: python tools/check_governed_boundary.py [ROOT]   (ROOT defaults to the candidate directory)
Exit 0 when the tree complies, 1 with one line per violation otherwise.
"""
from __future__ import annotations

import ast
import sys
from collections import Counter
from pathlib import Path

GOVERNED_MODULE = "kalillac_db/governed.py"
RUNTIME_GLOBS = ("kalillac_*/**/*.py", "app_fastapi_candidate.py", "kalillac_server.py")
EXCLUDED_PARTS = {"tests", "tools", "migrations", "__pycache__"}

DRIVER_ATTRIBUTES = {"pgconn", "dbapi_connection", "driver_connection"}
DRIVER_NAMES = {"ClientCursor", "RawCursor", "ServerCursor", "AsyncClientCursor", "AsyncRawCursor",
                "AsyncServerCursor", "Pipeline", "AsyncPipeline", "BasePipeline"}
LISTENER_EVENTS = {"do_execute", "do_execute_no_params", "do_executemany", "do_connect", "do_ping",
                   "before_cursor_execute", "after_cursor_execute", "before_execute", "after_execute",
                   "commit", "rollback", "begin", "savepoint", "release_savepoint", "rollback_savepoint",
                   "connect", "first_connect", "checkout", "checkin", "reset", "invalidate", "soft_invalidate",
                   "close", "close_detached", "detach"}
GOVERNED_PUBLIC = {"GovernedSessionFactory", "run_space_transaction", "get_governed_engine",
                   "dispose_governed_engine", "load_governed_params"}

# Pre-existing runtime uses, each justified. The count is exact: a new use of the same kind in the same file fails.
ALLOWED = {
    # P3 registration: tracks its own operation connections' driver objects to close them on cancellation.
    ("kalillac_accounts/registration_authority.py", "driver-attribute", "driver_connection"): 1,
    # V1 (P2/P1 callers): reads the driver connection's autocommit flag only; sends nothing.
    ("kalillac_accounts/v1_security.py", "driver-attribute", "driver_connection"): 1,
    ("kalillac_db/repositories/accounts.py", "driver-attribute", "driver_connection"): 1,
    # P2 and P3 role checks: their own engines' checkout listeners (never the governed engine).
    ("kalillac_accounts/registration_startup.py", "listener", "checkout"): 1,
    ("kalillac_accounts/v1_authority.py", "listener", "checkout"): 1,
    # The app imports psycopg only to prove the driver is installed before enabling V1 (no driver use).
    ("app_fastapi_candidate.py", "psycopg-import", "psycopg"): 1,
}


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def runtime_files(root: Path):
    seen = set()
    for pattern in RUNTIME_GLOBS:
        for path in sorted(root.glob(pattern)):
            rel = _rel(path, root)
            if rel == GOVERNED_MODULE or rel in seen or EXCLUDED_PARTS & set(path.relative_to(root).parts):
                continue
            seen.add(rel)
            yield path, rel


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel):
        self.rel = rel
        self.found = []          # (rule, symbol, line)
        self.psycopg_aliases = set()
        self.governed_aliases = set()

    def add(self, rule, symbol, node):
        self.found.append((rule, symbol, getattr(node, "lineno", 0)))

    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "psycopg" or alias.name.startswith("psycopg.") or alias.name.startswith("psycopg_"):
                self.add("psycopg-import", "psycopg", node)
                self.psycopg_aliases.add(alias.asname or alias.name.split(".")[0])
            if alias.name == "kalillac_db.governed":
                self.governed_aliases.add(alias.asname or "kalillac_db")
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        module = node.module or ""
        if module == "psycopg" or module.startswith("psycopg.") or module.startswith("psycopg_"):
            self.add("psycopg-import", "psycopg", node)
        if module in ("kalillac_db.governed", "governed") or (node.level and module == "governed"):
            for alias in node.names:
                if alias.name not in GOVERNED_PUBLIC:
                    self.add("governed-internal", alias.name, node)
        if (module == "kalillac_db" or (node.level and module == "")) and \
                any(a.name == "governed" for a in node.names):
            self.governed_aliases.add(next(a.asname or a.name for a in node.names if a.name == "governed"))
        for alias in node.names:
            if alias.name in DRIVER_NAMES:
                self.add("driver-entry", alias.name, node)
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr in DRIVER_ATTRIBUTES:
            self.add("driver-attribute", node.attr, node)
        if node.attr == "connection" and isinstance(node.value, ast.Attribute) and node.value.attr == "connection":
            self.add("connection-chain", ".connection.connection", node)
        if node.attr in DRIVER_NAMES:
            self.add("driver-entry", node.attr, node)
        base = node.value
        if isinstance(base, ast.Name) and base.id in self.governed_aliases and node.attr not in GOVERNED_PUBLIC \
                and node.attr != "governed":
            self.add("governed-internal", node.attr, node)
        if isinstance(base, ast.Attribute) and base.attr == "governed" and node.attr not in GOVERNED_PUBLIC:
            self.add("governed-internal", node.attr, node)
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in DRIVER_NAMES:
            self.add("driver-entry", node.id, node)
        self.generic_visit(node)

    def visit_Call(self, node):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name in ("listen", "listens_for") and len(node.args) >= 2:
            ident = node.args[1]
            if isinstance(ident, ast.Constant) and isinstance(ident.value, str) and ident.value in LISTENER_EVENTS:
                self.add("listener", ident.value, node)
        if name in ("getattr", "setattr", "hasattr") and len(node.args) >= 2:
            attr = node.args[1]
            if isinstance(attr, ast.Constant) and isinstance(attr.value, str) and attr.value in DRIVER_ATTRIBUTES:
                self.add("driver-attribute", attr.value, node)
        self.generic_visit(node)


def scan(root: Path):
    violations = []
    counts = Counter()
    lines = {}
    for path, rel in runtime_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
        except SyntaxError as err:
            violations.append(f"{rel}:{err.lineno}: unparsable ({err.msg})")
            continue
        v = _Visitor(rel)
        v.visit(tree)
        for rule, symbol, line in v.found:
            counts[(rel, rule, symbol)] += 1
            lines.setdefault((rel, rule, symbol), []).append(line)
    for key, n in sorted(counts.items()):
        allowed = ALLOWED.get(key, 0)
        if n > allowed:
            rel, rule, symbol = key
            violations.append(f"{rel}:{','.join(map(str, lines[key]))}: {rule} {symbol} "
                              f"({n} found, {allowed} allowed)")
    for key, allowed in sorted(ALLOWED.items()):
        if counts.get(key, 0) < allowed:
            violations.append(f"{key[0]}: allow-list entry {key[1]} {key[2]} no longer matches "
                              f"({counts.get(key, 0)} found, {allowed} allowed): tighten the allow-list")
    return violations, counts


def main(argv):
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parents[1]
    violations, counts = scan(root)
    files = sum(1 for _ in runtime_files(root))
    for line in violations:
        print(line)
    print(f"governed boundary: {files} runtime files, {sum(counts.values())} findings, "
          f"{len(violations)} violations")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
