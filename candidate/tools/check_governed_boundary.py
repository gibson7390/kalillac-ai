"""Phase 4C.3B S2: the mandatory static driver-access boundary (ND-5F section 3).

Runtime code outside kalillac_db/governed.py must not reach the driver connection, import psycopg internals or
unsupported driver entry points, register SQLAlchemy event listeners, intercept execution, or touch the governed
module's internals. The check is an AST scan, not a text search.

SQLAlchemy events are enforced in two layers:

1. **A narrow permitted registration boundary.** The SQLAlchemy event API may be referenced only in the runtime
   files that hold an approved registration (PERMITTED_EVENT_API_FILES: the P2 and P3 role checks). Anywhere else,
   any reference to it is a violation: importing it, aliasing it, reaching it as `sqlalchemy.event`, or resolving it
   through getattr, importlib.import_module or __import__. Code that cannot name the API cannot register through it.
2. **Exact counting inside the boundary.** Every registration counts, however it is written, against the exact
   allow-list. Names are resolved by one flow-insensitive symbol table, computed to a fixed point over every binding
   form: import and from-import (with `as`), assignment, annotated assignment, the walrus operator, tuple unpacking,
   getattr with a literal name, importlib.import_module and __import__ with a literal module, and
   functools.partial. A registration is a call or decorator whose callee resolves to listen or listens_for, any
   `.listens_for(...)`, or a `.listen(...)` shaped like a registration. A registration whose event cannot be read
   statically is a finding (`<dynamic>`), so it fails closed. `.dispatch.<event>` and `_listen` count too.

Execution interception (assigning, setattr on, or overriding the driver and dialect execution hooks) is a finding.

This enforces the trusted interface for ordinary, non-hostile code. It does not claim protection against hostile
code running inside the same process (reflection such as vars(), __dict__, exec, eval or string-built names).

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
EVENT_SUBMODULES = {"api", "base", "registry", "attr", "legacy"}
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
                   "dispose_governed_engine", "load_governed_params", "begin_governed_lifecycle"}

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
# The permitted registration boundary: exactly the files that hold an approved registration.
PERMITTED_EVENT_API_FILES = frozenset(rel for (rel, rule, _), _n in ALLOWED.items() if rule == "listener")

# Symbol kinds
EVENT_MODULE, SQLALCHEMY, REGISTRATION, IMPORTLIB, FUNCTOOLS, PARTIAL = (
    "event-module", "sqlalchemy", "registration", "importlib", "functools", "partial")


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


def _module_kind(name: str):
    if name == "sqlalchemy":
        return SQLALCHEMY
    if name == "sqlalchemy.event" or name.startswith("sqlalchemy.event."):
        return EVENT_MODULE
    if name == "importlib":
        return IMPORTLIB
    if name == "functools":
        return FUNCTOOLS
    return None


class _Symbols:
    """Flow-insensitive symbol table: every name bound anywhere in the file to the SQLAlchemy event API (or to the
    helpers that can reach it), computed to a fixed point so a binding may appear before or after its source."""

    def __init__(self, tree):
        self.kinds = {}
        self.bindings = []                       # (target names, value expression) pairs to resolve repeatedly
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    kind = _module_kind(alias.name)
                    if alias.asname:
                        if kind:
                            self.kinds[alias.asname] = kind
                    else:
                        top = alias.name.split(".")[0]
                        top_kind = _module_kind(top)
                        if top_kind:
                            self.kinds[top] = top_kind
            elif isinstance(node, ast.ImportFrom) and not node.level:
                module = node.module or ""
                for alias in node.names:
                    bound = alias.asname or alias.name
                    full = f"{module}.{alias.name}"
                    if _module_kind(module) == EVENT_MODULE:
                        if alias.name in REGISTRATION_FUNCTIONS:
                            self.kinds[bound] = REGISTRATION
                        elif alias.name in EVENT_SUBMODULES:
                            self.kinds[bound] = EVENT_MODULE
                    elif module == "sqlalchemy" and alias.name == "event":
                        self.kinds[bound] = EVENT_MODULE
                    elif module == "functools" and alias.name == "partial":
                        self.kinds[bound] = PARTIAL
                    elif module == "importlib" and alias.name == "import_module":
                        self.kinds[bound] = "import_module"
                    elif _module_kind(full) == EVENT_MODULE:
                        self.kinds[bound] = EVENT_MODULE
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(target, node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                self._bind(node.target, node.value)
            elif isinstance(node, ast.NamedExpr):
                self._bind(node.target, node.value)
        changed = True
        while changed:
            changed = False
            for names, value in self.bindings:
                kind = self.resolve(value)
                for name in names:
                    if kind and self.kinds.get(name) != kind:
                        self.kinds[name] = kind
                        changed = True

    def _bind(self, target, value):
        if isinstance(target, ast.Name):
            self.bindings.append(([target.id], value))
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) \
                and len(target.elts) == len(value.elts):
            for t, v in zip(target.elts, value.elts):
                self._bind(t, v)

    def resolve(self, node):
        if isinstance(node, ast.Name):
            return self.kinds.get(node.id)
        if isinstance(node, ast.NamedExpr):                           # (r := event.listen)(...)
            return self.resolve(node.value)
        if isinstance(node, ast.Attribute):
            base = self.resolve(node.value)
            if base == SQLALCHEMY and node.attr == "event":
                return EVENT_MODULE
            if base == EVENT_MODULE and node.attr in EVENT_SUBMODULES:
                return EVENT_MODULE
            if base == EVENT_MODULE and node.attr in REGISTRATION_FUNCTIONS:
                return REGISTRATION
            if base == IMPORTLIB and node.attr == "import_module":
                return "import_module"
            if base == FUNCTOOLS and node.attr == "partial":
                return PARTIAL
            return None
        if isinstance(node, ast.Call):
            func = self.resolve(node.func)
            literal = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
                base = self.resolve(node.args[0])
                name = node.args[1].value if isinstance(node.args[1], ast.Constant) else None
                if base == EVENT_MODULE and name in REGISTRATION_FUNCTIONS:
                    return REGISTRATION
                if base == SQLALCHEMY and name == "event":
                    return EVENT_MODULE
                if base == EVENT_MODULE and name in EVENT_SUBMODULES:
                    return EVENT_MODULE
            if (func == "import_module" or (isinstance(node.func, ast.Name) and node.func.id == "__import__")) \
                    and isinstance(literal, str):
                return _module_kind(literal) or (SQLALCHEMY if literal.split(".")[0] == "sqlalchemy" else None)
            if func == PARTIAL and node.args and self.resolve(node.args[0]) == REGISTRATION:
                return REGISTRATION
        return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel, symbols):
        self.rel = rel
        self.symbols = symbols
        self.found = []                  # (rule, symbol, line): counted against the allow-list
        self.boundary = []               # (line, what): event-API references outside the permitted files
        self.psycopg_aliases = set()
        self.governed_aliases = set()
        self.permitted = rel in PERMITTED_EVENT_API_FILES

    def add(self, rule, symbol, node):
        self.found.append((rule, symbol, getattr(node, "lineno", 0)))

    def event_api(self, node, what):
        if not self.permitted:
            self.boundary.append((getattr(node, "lineno", 0), what))

    # --- imports -----------------------------------------------------------------------------------------------
    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "psycopg" or alias.name.startswith("psycopg.") or alias.name.startswith("psycopg_"):
                self.add("psycopg-import", "psycopg", node)
                self.psycopg_aliases.add(alias.asname or alias.name.split(".")[0])
            if alias.name == "kalillac_db.governed":
                self.governed_aliases.add(alias.asname or "kalillac_db")
            if _module_kind(alias.name) == EVENT_MODULE:
                self.event_api(node, "import of the SQLAlchemy event API")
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
        if not node.level and _module_kind(module) == EVENT_MODULE:
            self.event_api(node, "import from the SQLAlchemy event API")
            if any(a.name == "*" for a in node.names):
                self.add("listener", "<dynamic>", node)            # star import of the registration API
        if not node.level and module == "sqlalchemy" and any(a.name in ("event", "*") for a in node.names):
            self.event_api(node, "import of the SQLAlchemy event API")
        for alias in node.names:
            if alias.name in DRIVER_NAMES:
                self.add("driver-entry", alias.name, node)
        self.generic_visit(node)

    # --- assignments: interception ---------------------------------------------------------------------------------
    def visit_Assign(self, node):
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
        if self.symbols.resolve(node.value) == SQLALCHEMY and node.attr == "event":
            self.event_api(node, "sqlalchemy.event")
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
        if isinstance(node.ctx, ast.Load) and self.symbols.kinds.get(node.id) in (EVENT_MODULE, REGISTRATION):
            self.event_api(node, "a name bound to the SQLAlchemy event API")
        self.generic_visit(node)

    # --- calls ---------------------------------------------------------------------------------------------------
    def _is_registration_call(self, node) -> bool:
        if self.symbols.resolve(node.func) == REGISTRATION:
            return True
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr == "listens_for":
                return True                                            # SQLAlchemy's decorator form, any base
            if func.attr == "listen":
                # Any `.listen(...)` shaped like a registration (a target and an event, by position, keyword or
                # unpacking) counts, so a module alias the table cannot resolve still fails closed.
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
        kind = self.symbols.resolve(node)
        if kind in (EVENT_MODULE, REGISTRATION):
            self.event_api(node, "the SQLAlchemy event API reached through a call")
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
        v = _Visitor(rel, _Symbols(tree))
        v.visit(tree)
        for rule, symbol, line in v.found:
            counts[(rel, rule, symbol)] += 1
            lines.setdefault((rel, rule, symbol), []).append(line)
        if v.boundary:
            where = ",".join(str(line) for line, _ in sorted(set(v.boundary)))
            violations.append(f"{rel}:{where}: event-api reference outside the permitted registration boundary "
                              f"({len(v.boundary)} found, 0 allowed)")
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
    return sorted(violations), counts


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
