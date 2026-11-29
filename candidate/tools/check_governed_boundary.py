"""Phase 4C.3B S2: the mandatory static driver-access boundary (ND-5F section 3).

Runtime code outside kalillac_db/governed.py must not reach the driver connection, import psycopg internals or
unsupported driver entry points, register SQLAlchemy event listeners, intercept execution, or touch the governed
module's internals. The check is an AST scan (imports and their aliases, names, attributes, calls in every argument
form, decorators, assignments and string getattr/setattr/hasattr), not a text search.

Every SQLAlchemy event registration counts, whatever the event and however it is written: `event.listen(...)`,
`@event.listens_for(...)`, a qualified `sqlalchemy.event.listen(...)`, an imported alias (`from sqlalchemy.event
import listen as register`), a re-bound name (`register = event.listen`), keyword arguments (`identifier=...`),
`**{...}` or `*args` unpacking, and access through `.dispatch.<event>`. A registration whose event cannot be read
statically is a finding (`<dynamic>`), so it fails closed. Execution interception (assigning or overriding the
driver and dialect execution hooks) is a finding too.

This enforces the trusted interface for ordinary, non-hostile code. It does not claim protection against hostile
code running inside the same process (reflection such as vars(), __dict__, importlib or string-built names).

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
EVENT_MODULES = {"sqlalchemy.event", "sqlalchemy.event.api", "sqlalchemy.event.base", "sqlalchemy.event.registry"}
REGISTRATION_FUNCTIONS = {"listen", "listens_for"}
# The driver and dialect execution hooks: assigning one (monkeypatching), setattr on one, or overriding one in a
# class is interception of execution.
INTERCEPTION_HOOKS = {"do_execute", "do_execute_no_params", "do_executemany", "do_commit", "do_rollback",
                      "do_begin", "do_ping", "do_connect", "do_close", "_execute_send", "_exec_command",
                      "_execute_context", "_execute_clauseelement", "_pipeline_nolock", "_start_query",
                      "_convert_query", "_do_get", "_do_return_conn"}
ASSIGNMENT_HOOKS = INTERCEPTION_HOOKS | {"execute", "executemany", "commit", "rollback", "cursor", "connect",
                                         "pipeline", "creator", "_creator", "_invoke_creator"}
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


def _dotted(node) -> str | None:
    """`a.b.c` for a Name/Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel):
        self.rel = rel
        self.found = []                  # (rule, symbol, line)
        self.psycopg_aliases = set()
        self.governed_aliases = set()
        self.event_modules = set()       # names bound to the sqlalchemy.event module
        self.sqlalchemy_names = set()    # names bound to the sqlalchemy package
        self.registration_names = set()  # names bound to sqlalchemy.event.listen / listens_for

    def add(self, rule, symbol, node):
        self.found.append((rule, symbol, getattr(node, "lineno", 0)))

    # --- imports -----------------------------------------------------------------------------------------------
    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "psycopg" or alias.name.startswith("psycopg.") or alias.name.startswith("psycopg_"):
                self.add("psycopg-import", "psycopg", node)
                self.psycopg_aliases.add(alias.asname or alias.name.split(".")[0])
            if alias.name == "kalillac_db.governed":
                self.governed_aliases.add(alias.asname or "kalillac_db")
            if alias.name in EVENT_MODULES:
                if alias.asname:
                    self.event_modules.add(alias.asname)
                else:
                    self.sqlalchemy_names.add("sqlalchemy")
            if alias.name == "sqlalchemy":
                self.sqlalchemy_names.add(alias.asname or "sqlalchemy")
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
        if module == "sqlalchemy":
            for alias in node.names:
                if alias.name == "event":
                    self.event_modules.add(alias.asname or "event")
        if module in EVENT_MODULES:
            for alias in node.names:
                if alias.name == "*":
                    self.add("listener", "<dynamic>", node)            # star import of the registration API
                elif alias.name in REGISTRATION_FUNCTIONS:
                    self.registration_names.add(alias.asname or alias.name)
        for alias in node.names:
            if alias.name in DRIVER_NAMES:
                self.add("driver-entry", alias.name, node)
        self.generic_visit(node)

    # --- re-binding: register = event.listen ---------------------------------------------------------------------
    def _is_registration_ref(self, node) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.registration_names
        if isinstance(node, ast.Attribute) and node.attr in REGISTRATION_FUNCTIONS:
            return self._is_event_module(node.value)
        return False

    def _is_event_module(self, node) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.event_modules
        dotted = _dotted(node)
        return dotted is not None and any(dotted == f"{n}.event" for n in self.sqlalchemy_names)

    def visit_Assign(self, node):
        if self._is_registration_ref(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.registration_names.add(target.id)
        if self._is_event_module(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.event_modules.add(target.id)
        for target in node.targets:
            self._check_assignment_target(target, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self._check_assignment_target(node.target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self._check_assignment_target(node.target, node)
        self.generic_visit(node)

    def _check_assignment_target(self, target, node):
        if isinstance(target, ast.Attribute) and target.attr in ASSIGNMENT_HOOKS:
            self.add("interception", target.attr, node)
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._check_assignment_target(element, node)

    # --- method overrides of execution hooks ---------------------------------------------------------------------
    def visit_ClassDef(self, node):
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in INTERCEPTION_HOOKS:
                self.add("interception", item.name, item)
        self.generic_visit(node)

    # --- attributes and names ------------------------------------------------------------------------------------
    def visit_Attribute(self, node):
        if node.attr in DRIVER_ATTRIBUTES:
            self.add("driver-attribute", node.attr, node)
        if node.attr == "connection" and isinstance(node.value, ast.Attribute) and node.value.attr == "connection":
            self.add("connection-chain", ".connection.connection", node)
        if node.attr in DRIVER_NAMES:
            self.add("driver-entry", node.attr, node)
        if isinstance(node.value, ast.Attribute) and node.value.attr == "dispatch":
            self.add("listener", "<dynamic>", node)                     # <target>.dispatch.<event>
        if node.attr in ("_listen", "_clslevel"):
            self.add("listener", "<dynamic>", node)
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

    # --- calls ---------------------------------------------------------------------------------------------------
    def _is_registration_call(self, node) -> bool:
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in self.registration_names
        if isinstance(func, ast.Attribute):
            if func.attr == "listens_for":
                return True                                            # SQLAlchemy's decorator form, any base
            if func.attr == "listen":
                if self._is_event_module(func.value):
                    return True
                # Any other `.listen(...)` that looks like a registration (a target and an event, by position,
                # keyword or unpacking) also counts, so a module alias the scan cannot resolve still fails closed.
                return (len(node.args) >= 2 or any(isinstance(a, ast.Starred) for a in node.args)
                        or any(k.arg in ("target", "identifier", "fn") or k.arg is None for k in node.keywords))
        return False

    @staticmethod
    def _registration_event(node) -> str:
        """The registered event's name when it is a literal, else <dynamic>."""
        identifier = None
        positional = []
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                return "<dynamic>"
            positional.append(arg)
        if len(positional) >= 2:
            identifier = positional[1]
        for keyword in node.keywords:
            if keyword.arg == "identifier":
                identifier = keyword.value
            elif keyword.arg is None:                                  # **{...}
                if not isinstance(keyword.value, ast.Dict):
                    return "<dynamic>"
                for key, value in zip(keyword.value.keys, keyword.value.values):
                    if key is None:
                        return "<dynamic>"
                    if isinstance(key, ast.Constant) and key.value == "identifier":
                        identifier = value
        if isinstance(identifier, ast.Constant) and isinstance(identifier.value, str):
            return identifier.value
        return "<dynamic>"

    def visit_Call(self, node):
        if self._is_registration_call(node):
            self.add("listener", self._registration_event(node), node)
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name in ("getattr", "setattr", "hasattr") and len(node.args) >= 2:
            attr = node.args[1]
            if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                if attr.value in DRIVER_ATTRIBUTES:
                    self.add("driver-attribute", attr.value, node)
                if attr.value in REGISTRATION_FUNCTIONS:
                    self.add("listener", "<dynamic>", node)
                if name == "setattr" and attr.value in ASSIGNMENT_HOOKS:
                    self.add("interception", attr.value, node)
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
