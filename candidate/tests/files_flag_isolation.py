"""Where the application may reach kalillac_files, read from its syntax tree.

Shared by the flag-isolation checks of the file tests. A reference to kalillac_files (an import, a name or a
string naming it; comments are not code) is allowed only:

* inside `if os.getenv("KALILLAC_FILES_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:`, the
  application's own test, which is true only when files are enabled. Only that exact value expression and exactly
  those enabled values are recognized: any other membership test (disabled values, a value added or missing,
  `not in`, another variable, the raw value) is not a guard. The `else` of the enabled block is outside it; or
* inside `if _file_chat_handoff is not None:`, provided `_file_chat_handoff` is bound once to None at module
  level and to anything else only inside the files-enabled block, and nothing rebinds it from a function.

With files disabled neither guard is ever true, so none of those references can run.
"""
from __future__ import annotations

import ast

FLAG = "KALILLAC_FILES_ENABLED"
HANDOFF = "_file_chat_handoff"
BOM = "﻿"   # A source file may begin with one; Python ignores it, ast.parse of decoded text does not.
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
# The application's enabled semantics (app_fastapi_candidate.py): the value, stripped and lower-cased, is one of these.
FLAG_VALUE = f"os.getenv({FLAG!r}, '').strip().lower()"
ENABLED_VALUES = frozenset({"1", "true", "yes", "on"})


def _files_enabled(test) -> bool:
    """True only for `<FLAG_VALUE> in <a literal set, tuple or list of exactly ENABLED_VALUES>`."""
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.In)):
        return False
    values = test.comparators[0]
    if ast.unparse(test.left) != FLAG_VALUE or not isinstance(values, (ast.Set, ast.Tuple, ast.List)):
        return False
    if not all(isinstance(value, ast.Constant) and isinstance(value.value, str) for value in values.elts):
        return False
    return {value.value for value in values.elts} == ENABLED_VALUES


def _handoff_set(test) -> bool:
    return ast.unparse(test) == f"{HANDOFF} is not None"


def _reference(node) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name.split(".")[0] == "kalillac_files" for alias in node.names)
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] == "kalillac_files"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return "kalillac_files" in node.value
    return isinstance(node, ast.Name) and node.id == "kalillac_files"


def _binds_locally(function) -> bool:
    """Whether a function has its own _file_chat_handoff (an argument, assignment or nested definition)."""
    if isinstance(function, ast.ClassDef):
        return False
    arguments = function.args
    if any(a.arg == HANDOFF for a in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs,
                                       *([arguments.vararg] if arguments.vararg else []),
                                       *([arguments.kwarg] if arguments.kwarg else []))):
        return True
    for node in ast.walk(function):
        if (node is not function and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == HANDOFF):
            return True
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == HANDOFF:
            return True
    return False


def references(source: str) -> list[tuple[int, str | None]]:
    """(line, guard) of every reference to kalillac_files; guard is "flag", "handoff" or None (unguarded).
    The handoff guard counts only where _file_chat_handoff is the module's own (no function binds its own)."""
    found = []

    def visit(node, guard, module_handoff):
        if isinstance(node, FUNCTIONS):
            module_handoff = module_handoff and not _binds_locally(node)
        if isinstance(node, ast.If):
            inner = ("flag" if _files_enabled(node.test)
                     else "handoff" if module_handoff and _handoff_set(node.test) else None)
            visit(node.test, guard, module_handoff)
            for child in node.body:
                visit(child, inner or guard, module_handoff)
            for child in node.orelse:
                visit(child, guard, module_handoff)
            return
        if _reference(node):
            found.append((node.lineno, guard))
        for child in ast.iter_child_nodes(node):
            visit(child, guard, module_handoff)

    visit(ast.parse(source.removeprefix(BOM)), None, True)
    return found


def _bound_here(statement) -> list[str]:
    """The names a statement itself binds, not those of the statements or functions nested in it."""
    names = []

    def walk(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ExceptHandler):
                names.extend([child.name] if child.name else [])
            elif isinstance(child, ast.alias):
                names.append((child.asname or child.name).split(".")[0])
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                names.append(child.id)
            if not isinstance(child, (ast.stmt, ast.ExceptHandler, *FUNCTIONS)):
                walk(child)

    walk(statement)
    return names


def handoff_bindings(source: str) -> list[tuple[int, str | None, bool]]:
    """(line, guard, bound to None) of every module-level binding of _file_chat_handoff; guard is "flag" inside
    the files-enabled block, else None. A function declaring it global or nonlocal counts as an unguarded binding
    to something other than None."""
    found = []

    def visit(statements, guard):
        for node in statements:
            if isinstance(node, FUNCTIONS):
                found.extend((inner.lineno, None, False) for inner in ast.walk(node)
                             if isinstance(inner, (ast.Global, ast.Nonlocal)) and HANDOFF in inner.names)
                continue
            if HANDOFF in _bound_here(node):
                value = node.value if isinstance(node, ast.Assign) else None
                found.append((node.lineno, guard, isinstance(value, ast.Constant) and value.value is None))
            if isinstance(node, ast.If):
                visit(node.body, "flag" if _files_enabled(node.test) else guard)
                visit(node.orelse, guard)
                continue
            for field in ("body", "orelse", "finalbody"):
                visit(getattr(node, field, None) or [], guard)
            for handler in getattr(node, "handlers", None) or []:
                visit(handler.body, guard)

    visit(ast.parse(source.removeprefix(BOM)).body, None)
    return found


def violations(source: str) -> list[str]:
    """Everything that would let kalillac_files be reached with files disabled; empty when isolated."""
    problems = [f"line {line}: kalillac_files outside the files-enabled guards"
                for line, guard in references(source) if guard is None]
    bindings = handoff_bindings(source)
    unguarded = [(line, none) for line, guard, none in bindings if guard is None]
    if [none for _line, none in unguarded] != [True]:
        problems.append(f"{HANDOFF} must be bound exactly once to None outside the files-enabled block: {unguarded}")
    if not any(guard == "flag" and not none for _line, guard, none in bindings):
        problems.append(f"{HANDOFF} is never set inside the files-enabled block")
    if not any(guard == "flag" for _line, guard in references(source)):
        problems.append("no kalillac_files reference inside the files-enabled block")
    return problems


def reaches(source: str) -> list[int]:
    """Lines where a module's code names kalillac_files: an import, a name or a string it uses. Comments and bare
    string statements (docstrings), which no code can execute or pass on, are documentation."""
    tree = ast.parse(source.removeprefix(BOM))
    bare = {id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    return sorted({node.lineno for node in ast.walk(tree) if _reference(node) and id(node) not in bare})
