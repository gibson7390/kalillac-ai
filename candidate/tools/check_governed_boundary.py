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
   allow-list. Names are resolved by a terminating, scope-aware, flow-insensitive analysis (_Analysis): every
   Python scope maps each name to the *set* of kinds it may hold; sets only grow (a monotone lattice over finitely
   many names and seven kinds), so the fixed point always terminates, and an explicit iteration bound reports
   `analysis-incomplete` instead of ever hanging. Bindings: import and from-import (with `as`), assignment, annotated
   assignment, the walrus operator, tuple unpacking, conditional expressions, getattr with a literal name,
   importlib.import_module and __import__ with a literal module, functools.partial, and global/nonlocal; every
   other local binding shadows. A registration is a call or decorator whose callee may be listen or listens_for,
   any `.listens_for(...)`, or a `.listen(...)` shaped like a registration. A registration whose event cannot be
   read statically is a finding (`<dynamic>`), so it fails closed. `.dispatch.<event>` and `_listen` count too.
   Inside the permitted files, an event-API value the analysis cannot follow (passed as an argument, returned,
   yielded, put in a container or stored in an attribute or item) is an explicit `event-api-escape` violation.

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
EVENT_MODULE, SQLALCHEMY, REGISTRATION, IMPORTLIB, FUNCTOOLS, PARTIAL, IMPORT_MODULE = (
    "event-module", "sqlalchemy", "registration", "importlib", "functools", "partial", "import_module")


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


class _Scope:
    __slots__ = ("kind", "parent", "kinds", "locals", "globals", "nonlocals")

    def __init__(self, kind, parent):
        self.kind = kind                         # "module" | "function" | "class"
        self.parent = parent
        self.kinds = {}                          # name -> frozenset of possible kinds (only ever grows)
        self.locals = set()                      # every name bound in this scope, tracked or not (shadowing)
        self.globals = set()
        self.nonlocals = set()


ALL_KINDS = (EVENT_MODULE, SQLALCHEMY, REGISTRATION, IMPORTLIB, FUNCTOOLS, PARTIAL, IMPORT_MODULE)
EVENT_KINDS = frozenset({EVENT_MODULE, REGISTRATION})
_EMPTY = frozenset()


class _Analysis:
    """A terminating, scope-aware, flow-insensitive binding analysis.

    Every Python scope (module, function, lambda, class) maps each name to the *set* of kinds it may hold. Sets
    only grow (a monotone lattice over finitely many names and the seven kinds), so the fixed point terminates:
    each iteration either adds at least one (scope, name, kind) or stops. An explicit bound on iterations turns the
    impossible case into an explicit, reported `analysis-incomplete` result instead of a hang. Lookups follow
    Python's scoping (local, enclosing function, module; class scopes are not visible to nested functions; global
    and nonlocal declarations), and every local binding shadows, whether or not it is tracked. Comprehension
    variables are treated as bindings of the enclosing scope (an over-approximation that only adds shadowing)."""

    def __init__(self, tree):
        self.module = _Scope("module", None)
        self.node_scope = {}                     # id(node) -> the scope the node is evaluated in
        self.bindings = []                       # (scope, name, value, value_scope)
        self.incomplete = False
        self._collect(tree, self.module)
        self._solve()

    # --- collection -----------------------------------------------------------------------------------------------
    def _bind_name(self, scope, name):
        scope.locals.add(name)

    def _bind_target(self, scope, target, value, value_scope):
        if isinstance(target, ast.Name):
            self._bind_name(scope, target.id)
            if value is not None:
                self.bindings.append((scope, target.id, value, value_scope))
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) \
                    and not any(isinstance(v, ast.Starred) for v in value.elts):
                for t, v in zip(target.elts, value.elts):
                    self._bind_target(scope, t, v, value_scope)
            else:
                for t in target.elts:
                    self._bind_target(scope, t, None, value_scope)
        elif isinstance(target, ast.Starred):
            self._bind_target(scope, target.value, None, value_scope)

    def _import(self, scope, node):
        for alias in node.names:
            if isinstance(node, ast.Import):
                bound = alias.asname or alias.name.split(".")[0]
                kind = _module_kind(alias.name) if alias.asname else _module_kind(alias.name.split(".")[0])
            else:
                if node.level:
                    bound, kind = alias.asname or alias.name, None
                else:
                    module = node.module or ""
                    bound = alias.asname or alias.name
                    kind = None
                    if _module_kind(module) == EVENT_MODULE:
                        if alias.name in REGISTRATION_FUNCTIONS:
                            kind = REGISTRATION
                        elif alias.name in EVENT_SUBMODULES:
                            kind = EVENT_MODULE
                    elif module == "sqlalchemy" and alias.name == "event":
                        kind = EVENT_MODULE
                    elif module == "functools" and alias.name == "partial":
                        kind = PARTIAL
                    elif module == "importlib" and alias.name == "import_module":
                        kind = IMPORT_MODULE
                    elif _module_kind(f"{module}.{alias.name}") == EVENT_MODULE:
                        kind = EVENT_MODULE
            if alias.name == "*":
                continue
            self._bind_name(scope, bound)
            if kind:
                scope.kinds[bound] = scope.kinds.get(bound, _EMPTY) | {kind}

    def _args(self, scope, args):
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            self._bind_name(scope, a.arg)
        for a in (args.vararg, args.kwarg):
            if a is not None:
                self._bind_name(scope, a.arg)

    def _collect(self, node, scope):
        self.node_scope[id(node)] = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._bind_name(scope, node.name)
            for d in node.decorator_list:
                self._collect(d, scope)
            for d in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                self._collect(d, scope)
            if node.returns is not None:
                self._collect(node.returns, scope)
            inner = _Scope("function", scope)
            self._args(inner, node.args)
            for stmt in node.body:
                self._collect(stmt, inner)
            return
        if isinstance(node, ast.Lambda):
            for d in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                self._collect(d, scope)
            inner = _Scope("function", scope)
            self._args(inner, node.args)
            self._collect(node.body, inner)
            return
        if isinstance(node, ast.ClassDef):
            self._bind_name(scope, node.name)
            for d in node.decorator_list + node.bases + [k.value for k in node.keywords]:
                self._collect(d, scope)
            inner = _Scope("class", scope)
            for stmt in node.body:
                self._collect(stmt, inner)
            return
        if isinstance(node, ast.Global):
            scope.globals.update(node.names)
        elif isinstance(node, ast.Nonlocal):
            scope.nonlocals.update(node.names)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            self._import(scope, node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind_target(scope, target, node.value, scope)
        elif isinstance(node, ast.AnnAssign):
            self._bind_target(scope, node.target, node.value, scope)
        elif isinstance(node, ast.AugAssign):
            self._bind_target(scope, node.target, None, scope)
        elif isinstance(node, ast.NamedExpr):
            self._bind_target(scope, node.target, node.value, scope)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._bind_target(scope, node.target, None, scope)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    self._bind_target(scope, item.optional_vars, None, scope)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._bind_name(scope, node.name)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                self._bind_target(scope, target, None, scope)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and getattr(node, "name", None):
            self._bind_name(scope, node.name)
        for child in ast.iter_child_nodes(node):
            self._collect(child, scope)

    # --- resolution -----------------------------------------------------------------------------------------------
    def _target_scope(self, scope, name):
        if name in scope.globals:
            return self.module
        if name in scope.nonlocals:
            p = scope.parent
            while p is not None and not (p.kind == "function" and name in p.locals):
                p = p.parent
            return p or self.module
        return scope

    def lookup(self, scope, name):
        if name in scope.globals:
            return self.module.kinds.get(name, _EMPTY)
        if name in scope.nonlocals:
            return self._target_scope(scope, name).kinds.get(name, _EMPTY)
        if name in scope.locals:
            return scope.kinds.get(name, _EMPTY)
        p = scope.parent
        while p is not None:
            if p.kind == "class":
                p = p.parent
                continue
            if name in p.globals:
                return self.module.kinds.get(name, _EMPTY)
            if name in p.locals:
                return p.kinds.get(name, _EMPTY)
            p = p.parent
        return _EMPTY

    def resolve(self, node, scope=None):
        scope = scope if scope is not None else self.node_scope.get(id(node), self.module)
        if isinstance(node, ast.Name):
            return self.lookup(scope, node.id)
        if isinstance(node, ast.NamedExpr):
            return self.resolve(node.value, scope)
        if isinstance(node, ast.IfExp):
            return self.resolve(node.body, scope) | self.resolve(node.orelse, scope)
        if isinstance(node, ast.BoolOp):
            out = _EMPTY
            for v in node.values:
                out |= self.resolve(v, scope)
            return out
        if isinstance(node, ast.Attribute):
            return self._attribute(self.resolve(node.value, scope), node.attr)
        if isinstance(node, ast.Call):
            func = self.resolve(node.func, scope)
            literal = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
            out = set()
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2 \
                    and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                out |= self._attribute(self.resolve(node.args[0], scope), node.args[1].value)
            if (IMPORT_MODULE in func or (isinstance(node.func, ast.Name) and node.func.id == "__import__")) \
                    and isinstance(literal, str):
                kind = _module_kind(literal) or (SQLALCHEMY if literal.split(".")[0] == "sqlalchemy" else None)
                if kind:
                    out.add(kind)
            if PARTIAL in func and node.args and REGISTRATION in self.resolve(node.args[0], scope):
                out.add(REGISTRATION)
            return frozenset(out)
        return _EMPTY

    @staticmethod
    def _attribute(base, attr):
        out = set()
        if SQLALCHEMY in base and attr == "event":
            out.add(EVENT_MODULE)
        if EVENT_MODULE in base and attr in EVENT_SUBMODULES:
            out.add(EVENT_MODULE)
        if EVENT_MODULE in base and attr in REGISTRATION_FUNCTIONS:
            out.add(REGISTRATION)
        if IMPORTLIB in base and attr == "import_module":
            out.add(IMPORT_MODULE)
        if FUNCTOOLS in base and attr == "partial":
            out.add(PARTIAL)
        return frozenset(out)

    def _solve(self):
        bound = len(self.bindings) * len(ALL_KINDS) + 2       # each productive pass adds >= one (binding, kind)
        for _ in range(bound):
            changed = False
            for scope, name, value, value_scope in self.bindings:
                target = self._target_scope(scope, name)
                old = target.kinds.get(name, _EMPTY)
                new = old | self.resolve(value, value_scope)
                if new != old:
                    target.kinds[name] = new
                    changed = True
            if not changed:
                return
        self.incomplete = True                                # unreachable for a monotone lattice; never a hang


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel, analysis):
        self.rel = rel
        self.an = analysis
        self.found = []                  # (rule, symbol, line): counted against the allow-list
        self.boundary = []               # (line, what): event-API references outside the permitted files
        self.escapes = []                # (line, what): inside the permitted files, event-API values the analysis
                                         # cannot follow (passed, returned, stored): an explicit, bounded result
        self.unpacking_sources = set()   # ids of tuple/list values whose elements are bound to names
        self.psycopg_aliases = set()
        self.governed_aliases = set()
        self.permitted = rel in PERMITTED_EVENT_API_FILES

    def add(self, rule, symbol, node):
        self.found.append((rule, symbol, getattr(node, "lineno", 0)))

    def event_api(self, node, what):
        if not self.permitted:
            self.boundary.append((getattr(node, "lineno", 0), what))

    def _event_value(self, node) -> bool:
        return bool(node is not None and self.an.resolve(node) & EVENT_KINDS)

    def escape(self, node, what):
        if self.permitted:
            self.escapes.append((getattr(node, "lineno", 0), what))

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
        if isinstance(node.value, (ast.Tuple, ast.List)) and all(
                isinstance(t, (ast.Tuple, ast.List)) and len(t.elts) == len(node.value.elts) for t in node.targets):
            self.unpacking_sources.add(id(node.value))
        for target in node.targets:
            self._check_assignment_target(target, node)
            if isinstance(target, (ast.Attribute, ast.Subscript)) and self._event_value(node.value):
                self.escape(node, "stored in an attribute or item")
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self._check_assignment_target(node.target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self._check_assignment_target(node.target, node)
        if isinstance(node.target, (ast.Attribute, ast.Subscript)) and self._event_value(node.value):
            self.escape(node, "stored in an attribute or item")
        self.generic_visit(node)

    def visit_Return(self, node):
        if self._event_value(node.value):
            self.escape(node, "returned")
        self.generic_visit(node)

    def visit_Yield(self, node):
        if self._event_value(node.value):
            self.escape(node, "yielded")
        self.generic_visit(node)

    def visit_YieldFrom(self, node):
        if self._event_value(node.value):
            self.escape(node, "yielded")
        self.generic_visit(node)

    def visit_Lambda(self, node):
        if self._event_value(node.body):
            self.escape(node, "returned by a lambda")
        self.generic_visit(node)

    def _container(self, node, elements):
        if id(node) not in self.unpacking_sources and any(self._event_value(e) for e in elements):
            self.escape(node, "placed in a container")
        self.generic_visit(node)

    def visit_Tuple(self, node):
        self._container(node, node.elts)

    def visit_List(self, node):
        self._container(node, node.elts)

    def visit_Set(self, node):
        self._container(node, node.elts)

    def visit_Dict(self, node):
        self._container(node, [v for v in node.values if v is not None])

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
        if SQLALCHEMY in self.an.resolve(node.value) and node.attr == "event":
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
        if isinstance(node.ctx, ast.Load) and self.an.resolve(node) & EVENT_KINDS:
            self.event_api(node, "a name bound to the SQLAlchemy event API")
        self.generic_visit(node)

    # --- calls ---------------------------------------------------------------------------------------------------
    def _is_registration_call(self, node) -> bool:
        if REGISTRATION in self.an.resolve(node.func):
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
        if self.an.resolve(node) & EVENT_KINDS:
            self.event_api(node, "the SQLAlchemy event API reached through a call")
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        helper = name in ("getattr", "partial", "import_module", "__import__") or bool(
            self.an.resolve(func) & {PARTIAL, IMPORT_MODULE})
        if not helper:
            arguments = [a.value if isinstance(a, ast.Starred) else a for a in node.args]
            arguments += [k.value for k in node.keywords]
            if any(self._event_value(a) for a in arguments):
                self.escape(node, "passed as an argument")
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
        analysis = _Analysis(tree)
        v = _Visitor(rel, analysis)
        v.visit(tree)
        if analysis.incomplete:
            violations.append(f"{rel}: analysis-incomplete (the binding analysis reached its bound; refused)")
        if v.escapes:
            where = ",".join(str(line) for line, _ in sorted(set(v.escapes)))
            violations.append(f"{rel}:{where}: event-api-escape: an event API value the analysis cannot follow "
                              f"({len(v.escapes)} found, 0 allowed)")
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
