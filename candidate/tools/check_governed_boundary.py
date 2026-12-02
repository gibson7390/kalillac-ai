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
   allow-list. Names are resolved over Python's own lexical scopes (_Analysis): module, function, lambda, class and
   comprehension scopes, every binding form (imports included) following global/nonlocal declarations, comprehension
   targets local to their comprehension, class bodies invisible to nested scopes. The standard library's symtable
   must classify every name of every scope identically (PEP 709's inlined comprehensions are the one stated
   tolerance); any disagreement, unmatched scope or unsupported form is an explicit `scope-unresolved` refusal.
   Each name maps to the *set* of kinds it may hold; sets only grow (a monotone lattice), so the fixed point
   always terminates, and an explicit iteration bound reports `analysis-incomplete` instead of ever hanging.
   Tracked values: imports, assignment, annotated assignment, the walrus operator, tuple unpacking, conditional
   expressions, getattr with a literal name, importlib.import_module and __import__ with a literal module, and
   functools.partial; every other binding shadows. A registration is a call or decorator whose callee may be listen
   or listens_for, any `.listens_for(...)`, or a `.listen(...)` shaped like a registration. A registration whose
   event cannot be read statically is a finding (`<dynamic>`), so it fails closed. `.dispatch.<event>` and
   `_listen` count too. Inside the permitted files, an event-API value the analysis cannot follow (passed as an
   argument, returned, yielded, put in a container or stored in an attribute or item) is an explicit
   `event-api-escape` violation.
3. **The canonical form inside the boundary.** In the permitted files the event API is accepted only as the name
   `event` bound by `from sqlalchemy import event` and used as the callee base of `event.listen(...)` or
   `event.listens_for(...)`. Any other event-API binding or reference there is an `event-api-noncanonical`
   violation, so enforcement inside the boundary does not depend on alias resolution at all.

Execution interception (assigning, setattr on, or overriding the driver and dialect execution hooks) is a finding.

This enforces the trusted interface for ordinary, non-hostile code. It does not claim protection against hostile
code running inside the same process (reflection such as vars(), __dict__, exec, eval or string-built names).

Usage: python tools/check_governed_boundary.py [ROOT]   (ROOT defaults to the candidate directory)
Exit 0 when the tree complies, 1 with one line per violation otherwise.
"""
from __future__ import annotations

import ast
import symtable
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
                   "dispose_governed_engine", "load_governed_params", "begin_governed_lifecycle",
                   # Stage S4 adoption (the account-key service and the V1 account authority, enabled mode only): the
                   # owned-transaction entry point, its engine and target, and the exceptions that classify outcomes.
                   "load_owned_params", "create_owned_engine", "run_owned_transaction", "GovernedError", "Refused",
                   "DeadlineExceeded", "Cancelled", "UnknownCommit"}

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
    __slots__ = ("kind", "parent", "node", "kinds", "bound", "globals", "nonlocals", "table", "inlined_bound")

    def __init__(self, kind, parent, node=None):
        self.kind = kind                         # "module" | "function" | "class" | "comprehension"
        self.parent = parent
        self.node = node                         # the AST node that opens the scope (None for the module)
        self.kinds = {}                          # name -> frozenset of possible kinds (only ever grows)
        self.bound = set()                       # every name bound in this scope by any binding form
        self.globals = set()                     # names declared global here
        self.nonlocals = set()                   # names declared nonlocal here
        self.table = None                        # the matching symtable table, if CPython reports one
        self.inlined_bound = set()               # names bound by inlined comprehensions directly inside


ALL_KINDS = (EVENT_MODULE, SQLALCHEMY, REGISTRATION, IMPORTLIB, FUNCTOOLS, PARTIAL, IMPORT_MODULE)
EVENT_KINDS = frozenset({EVENT_MODULE, REGISTRATION})
_EMPTY = frozenset()
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_TABLE_NAMES = {ast.ListComp: "listcomp", ast.SetComp: "setcomp", ast.DictComp: "dictcomp",
                ast.GeneratorExp: "genexpr", ast.Lambda: "lambda"}
# Names the compiler creates implicitly (the zero-argument super() cell and the class namespace): never bound by
# ordinary code, never an event-API value, and not part of the lexical-scope comparison.
_IMPLICIT_NAMES = frozenset({"__class__", "__classdict__", "__classcell__", "__conditional_annotations__"})


class _Analysis:
    """A terminating binding analysis over Python's own lexical scopes.

    Scopes and name resolution follow the language's rules (the ones CPython's compiler implements in symtable.c):
    module, function, lambda, class and comprehension scopes (list, set and dict comprehensions and generator
    expressions; the first iterable is evaluated in the enclosing scope); every binding form binds in its own scope
    (assignment, augmented and annotated assignment, import, def, class, parameters, for/with/except targets, del,
    match captures, comprehension targets), except that a `global` or `nonlocal` declaration redirects every
    binding and lookup of that name, and an assignment expression inside a comprehension binds in the nearest
    enclosing non-comprehension scope. Lookups go local, enclosing function scopes (class scopes are not visible to
    nested scopes), module.

    Two independent checks make an unreliable result an explicit refusal (`scope_errors`), never a silent pass:
    * the standard library's symtable for the same source must classify every name of every scope it reports
      (local, free or global) exactly as this resolution does; the one stated tolerance is PEP 709, where CPython
      3.12 inlines list, set and dict comprehensions and reports their targets as locals of the enclosing table;
    * every AST scope must match one symtable table and vice versa (except those inlined comprehensions), and the
      source must contain nothing outside the supported forms (PEP 695 type parameters and `type` aliases).

    Over those scopes each name maps to the *set* of kinds it may hold; sets only grow (a monotone lattice over
    finitely many names and seven kinds), so the fixed point terminates, and an explicit bound turns the
    impossible case into an `analysis-incomplete` result instead of a hang."""

    def __init__(self, tree, source=None):
        self.module = _Scope("module", None)
        self.scopes = [self.module]
        self.node_scope = {}                     # id(node) -> the scope the node is evaluated in
        self.bindings = []                       # (scope, name, value node or constant kind set, value scope)
        self.sites = []                          # (scope, name, how, node): every binding site, for the boundary
        self.incomplete = False
        self.scope_errors = []                   # explicit refusals: (line, reason)
        self._collect(tree, self.module)
        if source is not None:
            self._cross_check(source)
        self._solve()

    # --- collection -----------------------------------------------------------------------------------------------
    def _bind(self, scope, name, how, node, value=None, value_scope=None):
        scope.bound.add(name)
        self.sites.append((scope, name, how, node))
        if value is not None:
            self.bindings.append((scope, name, value, value_scope))

    def _bind_target(self, scope, target, value, value_scope, how):
        if isinstance(target, ast.Name):
            self._bind(scope, target.id, how, target, value, value_scope)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) \
                    and not any(isinstance(v, ast.Starred) for v in value.elts):
                for t, v in zip(target.elts, value.elts):
                    self._bind_target(scope, t, v, value_scope, how)
            else:
                for t in target.elts:
                    self._bind_target(scope, t, None, value_scope, how)
        elif isinstance(target, ast.Starred):
            self._bind_target(scope, target.value, None, value_scope, how)

    def _import(self, scope, node):
        for alias in node.names:
            if alias.name == "*":
                continue
            if isinstance(node, ast.Import):
                bound = alias.asname or alias.name.split(".")[0]
                kind = _module_kind(alias.name) if alias.asname else _module_kind(alias.name.split(".")[0])
            else:
                bound, kind = alias.asname or alias.name, None
                if not node.level:
                    module = node.module or ""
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
            canonical = (isinstance(node, ast.ImportFrom) and not node.level and node.module == "sqlalchemy"
                         and alias.name == "event" and alias.asname is None)
            # An import is a binding like any other: it goes through the same global/nonlocal redirection.
            how = "canonical-import" if canonical else "event-import" if kind in EVENT_KINDS else "import"
            self._bind(scope, bound, how, node, frozenset({kind}) if kind else None, scope)

    def _args(self, scope, args, node):
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            self._bind(scope, a.arg, "parameter", node)
        for a in (args.vararg, args.kwarg):
            if a is not None:
                self._bind(scope, a.arg, "parameter", node)

    def _annotations(self, args, scope):
        for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs) + [args.vararg, args.kwarg]:
            if a is not None:
                self.node_scope[id(a)] = scope
                if a.annotation is not None:
                    self._collect(a.annotation, scope)

    def _defaults(self, args, scope):
        for d in args.defaults + [d for d in args.kw_defaults if d is not None]:
            self._collect(d, scope)

    def _open(self, kind, parent, node):
        inner = _Scope(kind, parent, node)
        self.scopes.append(inner)
        return inner

    def _collect(self, node, scope):
        self.node_scope[id(node)] = scope
        if getattr(node, "type_params", None) or type(node).__name__ == "TypeAlias":
            self.scope_errors.append((getattr(node, "lineno", 0), "PEP 695 type parameters are not supported"))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._bind(scope, node.name, "def", node)
            for d in node.decorator_list:
                self._collect(d, scope)
            self._defaults(node.args, scope)
            self._annotations(node.args, scope)
            if node.returns is not None:
                self._collect(node.returns, scope)
            inner = self._open("function", scope, node)
            self._args(inner, node.args, node)
            for stmt in node.body:
                self._collect(stmt, inner)
            return
        if isinstance(node, ast.Lambda):
            self._defaults(node.args, scope)
            inner = self._open("function", scope, node)
            self._annotations(node.args, inner)
            self._args(inner, node.args, node)
            self._collect(node.body, inner)
            return
        if isinstance(node, ast.ClassDef):
            self._bind(scope, node.name, "class", node)
            for d in node.decorator_list + node.bases + [k.value for k in node.keywords]:
                self._collect(d, scope)
            for k in node.keywords:
                self.node_scope[id(k)] = scope
            inner = self._open("class", scope, node)
            for stmt in node.body:
                self._collect(stmt, inner)
            return
        if isinstance(node, _COMPREHENSIONS):
            generators = node.generators
            self._collect(generators[0].iter, scope)            # the first iterable: the enclosing scope
            inner = self._open("comprehension", scope, node)
            for i, g in enumerate(generators):
                self.node_scope[id(g)] = inner
                self._bind_target(inner, g.target, None, inner, "comprehension-target")
                self._collect(g.target, inner)
                if i:
                    self._collect(g.iter, inner)
                for condition in g.ifs:
                    self._collect(condition, inner)
            for element in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                self._collect(element, inner)
            return
        if isinstance(node, ast.Global):
            scope.globals.update(node.names)
            for name in node.names:
                self.sites.append((scope, name, "global", node))
        elif isinstance(node, ast.Nonlocal):
            scope.nonlocals.update(node.names)
            for name in node.names:
                self.sites.append((scope, name, "nonlocal", node))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            self._import(scope, node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind_target(scope, target, node.value, scope, "assignment")
        elif isinstance(node, ast.AnnAssign):
            self._bind_target(scope, node.target, node.value, scope, "assignment")
        elif isinstance(node, ast.AugAssign):
            self._bind_target(scope, node.target, None, scope, "assignment")
        elif isinstance(node, ast.NamedExpr):
            target = scope
            while target.kind == "comprehension":
                target = target.parent
            if target.kind == "class" and scope.kind == "comprehension":
                self.scope_errors.append((node.lineno, "assignment expression in a class-level comprehension"))
            self._bind_target(target, node.target, node.value, scope, "assignment")
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._bind_target(scope, node.target, None, scope, "loop-target")
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    self._bind_target(scope, item.optional_vars, None, scope, "with-target")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            self._bind(scope, node.name, "except-target", node)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                self._bind_target(scope, target, None, scope, "del")
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and getattr(node, "name", None):
            self._bind(scope, node.name, "match-capture", node)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind(scope, node.rest, "match-capture", node)
        for child in ast.iter_child_nodes(node):
            self._collect(child, scope)

    # --- resolution (the same rule for every binding and every lookup) ----------------------------------------------
    def binding_scope(self, scope, name):
        """The scope whose binding of `name` a use (or binding) in `scope` refers to; the module for globals and
        builtins. A declaration that Python itself rejects (nonlocal without an enclosing binding) resolves to None."""
        if name in scope.globals:
            return self.module
        if name in scope.nonlocals:
            return self._nonlocal_target(scope, name)
        if name in scope.bound:
            return scope
        p = scope.parent
        while p is not None and p.kind != "module":
            if p.kind == "class":                    # class bodies are not visible to nested scopes
                p = p.parent
                continue
            if name in p.globals:
                return self.module
            if name in p.nonlocals:
                return self._nonlocal_target(p, name)
            if name in p.bound:
                return p
            p = p.parent
        return self.module

    def _nonlocal_target(self, scope, name):
        p = scope.parent
        while p is not None and p.kind != "module":
            if p.kind != "class":
                if name in p.globals:
                    return None
                if name in p.nonlocals:
                    return self._nonlocal_target(p, name)
                if name in p.bound:
                    return p
            p = p.parent
        return None

    def lookup(self, scope, name):
        target = self.binding_scope(scope, name)
        return target.kinds.get(name, _EMPTY) if target is not None else _EMPTY

    def scope_of(self, node):
        scope = self.node_scope.get(id(node))
        if scope is None:
            self.scope_errors.append((getattr(node, "lineno", 0), "a node outside every collected scope"))
            return self.module
        return scope

    def resolve(self, node, scope=None):
        scope = scope if scope is not None else self.scope_of(node)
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

    # --- the independent comparison with the standard library's symtable ---------------------------------------------
    def _classify(self, scope, name):
        target = self.binding_scope(scope, name)
        if target is None:
            return "invalid"
        if target is self.module:
            return "global"
        return "local" if target is scope else "free"

    @staticmethod
    def _table_class(symbol):
        if symbol.is_global():
            return "global"
        if symbol.is_free() or symbol.is_nonlocal():
            return "free"
        if symbol.is_local():
            return "local"
        return "unclassified"

    def _cross_check(self, source):
        try:
            top = symtable.symtable(source, "<scanned>", "exec")
        except SyntaxError as err:
            self.scope_errors.append((err.lineno or 0, "rejected by the compiler's scope analysis"))
            return
        self.module.table = top
        remaining = {id(top): list(top.get_children())}
        for scope in self.scopes[1:]:
            anchor = scope.parent
            while anchor.table is None:                  # a scope inside an inlined comprehension
                anchor = anchor.parent
            children = remaining.setdefault(id(anchor.table), list(anchor.table.get_children()))
            name = getattr(scope.node, "name", None) or _TABLE_NAMES[type(scope.node)]
            kind = "class" if scope.kind == "class" else "function"
            match = next((t for t in children if t.get_type() == kind and t.get_name() == name
                          and t.get_lineno() == scope.node.lineno), None)
            if match is None:
                if isinstance(scope.node, (ast.ListComp, ast.SetComp, ast.DictComp)):
                    anchor_scope = scope.parent
                    while anchor_scope.table is None:
                        anchor_scope = anchor_scope.parent
                    anchor_scope.inlined_bound |= scope.bound      # PEP 709: inlined into the enclosing table
                    continue
                self.scope_errors.append((scope.node.lineno, f"no symtable scope for {name}"))
                continue
            children.remove(match)
            scope.table = match
            remaining.setdefault(id(match), list(match.get_children()))
        for table_id, left in remaining.items():
            for t in left:
                self.scope_errors.append((t.get_lineno(), f"symtable scope {t.get_name()} has no AST scope"))
        for scope in self.scopes:
            if scope.table is None:
                continue
            for symbol in scope.table.get_symbols():
                name = symbol.get_name()
                if name.startswith(".") or name in _IMPLICIT_NAMES:
                    continue
                theirs, ours = self._table_class(symbol), self._classify(scope, name)
                if scope is self.module and theirs in ("local", "global") and ours == "global":
                    continue
                if theirs == ours:
                    continue
                if name in scope.inlined_bound and theirs == "local":
                    continue                              # the PEP 709 report of an inlined comprehension target
                line = getattr(scope.node, "lineno", 0)
                self.scope_errors.append((line, f"scope of {name!r} disagrees with symtable ({ours} vs {theirs})"))

    def _solve(self):
        bound = len(self.bindings) * len(ALL_KINDS) + 2       # each productive pass adds >= one (binding, kind)
        for _ in range(bound):
            changed = False
            for scope, name, value, value_scope in self.bindings:
                target = self.binding_scope(scope, name)
                if target is None:
                    continue                                  # reported by the symtable comparison
                old = target.kinds.get(name, _EMPTY)
                new = old | (value if isinstance(value, frozenset) else self.resolve(value, value_scope))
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
        self.noncanonical = []           # (line, what): inside the permitted files, any other event-API form
        self.canonical = set()           # ids of the `event` / `event.listen(s_for)` nodes of canonical calls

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

    # --- the canonical registration form inside the permitted files ------------------------------------------------
    # Inside the two permitted files the event API is accepted in exactly one shape: the name `event`, bound only by
    # `from sqlalchemy import event` (module or function level, no alias), used only as the callee base of a
    # registration call, `event.listens_for(...)` (decorator) or `event.listen(...)`. Every other event-API binding
    # or reference there (an alias, another import form, a rebinding or declaration of `event`, `getattr`, a star
    # import, any other attribute of the module) is an explicit violation, independent of alias resolution.
    def prepare_canonical(self, tree):
        if not self.permitted:
            return
        for scope, name, how, node in self.an.sites:
            if name == "event" and how != "canonical-import":
                self.noncanonical.append((getattr(node, "lineno", 0), f"`event` bound or declared by {how}"))
            elif how == "event-import":
                self.noncanonical.append((getattr(node, "lineno", 0), "an event-API import other than "
                                                                      "`from sqlalchemy import event`"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in REGISTRATION_FUNCTIONS and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == "event" and self.an.resolve(node.func.value) == {EVENT_MODULE}:
                self.canonical.update({id(node.func), id(node.func.value)})

    def check_canonical(self, node, what):
        if self.permitted and id(node) not in self.canonical and self.an.resolve(node) & EVENT_KINDS:
            self.noncanonical.append((getattr(node, "lineno", 0), what))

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
        if self.permitted and not node.level and (module == "sqlalchemy" or _module_kind(module) == EVENT_MODULE) \
                and any(a.name == "*" for a in node.names):
            self.noncanonical.append((node.lineno, "a star import from SQLAlchemy"))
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
        self.check_canonical(node, "an event-API attribute outside a canonical registration call")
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
        if isinstance(node.ctx, ast.Load):
            self.check_canonical(node, "an event-API name outside a canonical registration call")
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
        self.check_canonical(node, "the event API reached through a call")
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
        source = path.read_text(encoding="utf-8-sig")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as err:
            violations.append(f"{rel}:{err.lineno}: unparsable ({err.msg})")
            continue
        analysis = _Analysis(tree, source)
        v = _Visitor(rel, analysis)
        v.prepare_canonical(tree)
        v.visit(tree)
        if analysis.incomplete:
            violations.append(f"{rel}: analysis-incomplete (the binding analysis reached its bound; refused)")
        if analysis.scope_errors:
            where = ",".join(str(line) for line in sorted({line for line, _ in analysis.scope_errors}))
            violations.append(f"{rel}:{where}: scope-unresolved: the lexical scope analysis is not reliable here "
                              f"({len(analysis.scope_errors)} found, 0 allowed; refused)")
        if v.noncanonical:
            where = ",".join(str(line) for line in sorted({line for line, _ in v.noncanonical}))
            violations.append(f"{rel}:{where}: event-api-noncanonical: inside the permitted registration boundary "
                              f"only `from sqlalchemy import event` with event.listen/listens_for calls is accepted "
                              f"({len(v.noncanonical)} found, 0 allowed)")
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
