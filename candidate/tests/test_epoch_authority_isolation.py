"""S3 epoch authority: dormancy, imports, no I/O, and the single path to new-encryption keys (EP-6).

* No application module imports the authority: S3 activates nothing. (From stage S4, the stage that activates, the
  reviewed adoption files listed below are the one exception, each by its full path.)
* The authority imports only the standard library and the accepted foundation, and performs no file, network,
  database, environment or subprocess access.
* Outside the foundation package (and its own tests), this package and its tests, no source in candidate/ uses the
  foundation's new-encryption entry points, so every future seal must go through a ticket.
"""
from __future__ import annotations

import ast
import warnings
from pathlib import Path

import kalillac_epoch_authority as ea

CANDIDATE = Path(__file__).resolve().parents[1]
PACKAGE = CANDIDATE / "kalillac_epoch_authority"
NAME = "kalillac_epoch_authority"
FOUNDATION = CANDIDATE / "kalillac_encryption_foundation"
S3_TESTS = {"test_epoch_authority_tickets.py", "test_epoch_authority_concurrency.py",
            "test_epoch_authority_probes.py", "test_epoch_authority_isolation.py"}
FOUNDATION_TESTS = {"test_encryption_foundation_vectors.py", "test_encryption_foundation_formats.py",
                    "test_encryption_foundation_isolation.py", "test_encryption_foundation_key_boundaries.py",
                    "encryption_foundation_reference.py", "encryption_foundation_generate_vectors.py"}
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist"}
ENTRY_POINTS = {"seal_record", "wrap_dek", "seal_file", "derive_record_key", "derive_wrap_key",
                "_seal_record_for_vectors", "_seal_file_for_vectors", "_wrap_dek_for_vectors"}
# Reviewed adoption (Phase 4C.3B stage S4): the stage that activates. Exactly these files, each by its full path,
# may name the authority and the broker (process.py: the start-up order and wrap tickets) or call a ticket's
# wrap_dek (service.py: the first key). No directory is exempt, and nothing else in the application may:
# test_account_keys_isolation pins this list, what each file may import and that every new wrap is a ticket's.
S4_ADOPTION_FILES = {
    CANDIDATE / "kalillac_keys" / "process.py",
    CANDIDATE / "kalillac_keys" / "service.py",
    CANDIDATE / "tests" / "test_account_keys_isolation.py",
}


def _python_sources():
    for path in CANDIDATE.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        yield path


def _excluded(path, *, allow_s3_tests=True):
    tests = CANDIDATE / "tests"
    return (PACKAGE in path.parents or FOUNDATION in path.parents
            or (path.parent == tests and path.name in FOUNDATION_TESTS)
            or (allow_s3_tests and path.parent == tests and path.name in S3_TESTS)
            or path in S4_ADOPTION_FILES)


def test_no_application_module_imports_the_authority():
    users = sorted(str(p.relative_to(CANDIDATE)) for p in _python_sources()
                   if not _excluded(p) and NAME in p.read_text(encoding="utf-8", errors="replace"))
    assert users == []
    for entry in (CANDIDATE / "app_fastapi_candidate.py", CANDIDATE / "kalillac_server.py"):
        tree = ast.parse(entry.read_text(encoding="utf-8"))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any(name.startswith(NAME) for name in names)


BROKER = CANDIDATE / "kalillac_process_broker"
BROKER_NAME = "kalillac_process_broker"
BROKER_IMPORTS = {"__future__", "collections", "ctypes", "io", "json", "math", "os", "pathlib", "select", "socket",
                  "subprocess", "sys", "threading", "time"}
REVIEWED_ABANDONMENT_SITES = {("test_epoch_authority_concurrency", "_bounded"),
                              ("test_epoch_authority_tickets", "_synthetic.<locals>.body")}
ABANDONMENT_CALL_SITES = REVIEWED_ABANDONMENT_SITES | {("test_epoch_authority_tickets", "_unreviewed_abandonment")}


def _call_sites(tree, name):
    """(qualified name of the enclosing function, ...) of every call of `name` in a module."""
    sites = []

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = scope + [child.name] + (["<locals>"] if not isinstance(child, ast.ClassDef) else [])
                visit(child, inner)
                continue
            if isinstance(child, ast.Call) and (getattr(child.func, "id", None) == name
                                                or getattr(child.func, "attr", None) == name):
                sites.append(".".join(s for s in scope[:-1] if s) if scope and scope[-1] == "<locals>"
                             else ".".join(scope))
            visit(child, scope)
    visit(tree, [])
    return sites


def test_thread_abandonment_is_limited_to_the_reviewed_lock_probes():
    """The runner's exemption for deliberately abandoned threads cannot spread: abandon_thread accepts exactly the
    two reviewed sites (the bounded lock probe and the runner's synthetic self-check), its only callers anywhere in
    candidate/ are those two and the synthetic negative case that proves a third caller is refused, and no file
    outside the S3 tests names it."""
    import test_epoch_authority_tickets as tickets
    assert set(tickets.ABANDONMENT_SITES) == REVIEWED_ABANDONMENT_SITES
    sites = set()
    for name in sorted(S3_TESTS):
        tree = ast.parse((CANDIDATE / "tests" / name).read_text(encoding="utf-8"))
        sites |= {(name[:-3], site) for site in _call_sites(tree, "abandon_thread")}
    assert sites == ABANDONMENT_CALL_SITES
    others = sorted(str(p.relative_to(CANDIDATE)) for p in _python_sources()
                    if not (p.parent == CANDIDATE / "tests" and p.name in S3_TESTS)
                    and "abandon_thread" in p.read_text(encoding="utf-8", errors="replace"))
    assert others == []


def test_the_process_broker_is_dormant_and_independent_of_the_authority_and_the_foundation():
    """S3-L's helper broker: no application module imports it (S3 activates nothing), and it imports only the
    standard library - never the authority, the foundation or any application module - so a broker process holds
    no key material and no encryption code. Its interpreter boot imports nothing but the broker itself."""
    users = sorted(str(p.relative_to(CANDIDATE)) for p in _python_sources()
                   if not _excluded(p) and BROKER not in p.parents
                   and BROKER_NAME in p.read_text(encoding="utf-8", errors="replace"))
    assert users == []
    sources = sorted(BROKER.rglob("*.py"))
    assert [p.name for p in sources] == ["__init__.py"]
    text = sources[0].read_text(encoding="utf-8")
    tree = ast.parse(text)
    imported = {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
        a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported == BROKER_IMPORTS
    assert NAME not in text and "kalillac_encryption_foundation" not in text
    import kalillac_process_broker as pb
    assert pb._BOOT.count("import ") == 2 and "import sys" in pb._BOOT and f"import {BROKER_NAME} as" in pb._BOOT


def test_only_this_package_uses_the_foundations_new_encryption_entry_points():
    users = {}
    for path in _python_sources():
        # Stage S4: an adoption file is still scanned here. The one entry-point name it may contain is wrap_dek,
        # as a wrap ticket's method (test_account_keys_isolation pins that its receiver is a ticket); deriving a
        # key or sealing anything is refused there exactly as everywhere else.
        adopted = path in S4_ADOPTION_FILES
        if _excluded(path) and not adopted:
            continue
        # utf-8-sig: a file that starts with a byte-order mark is still parsed and scanned, never skipped. Baseline
        # files' own syntax warnings (for example an invalid escape sequence) are not this guard's concern.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
        found = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        found = (found & ENTRY_POINTS) - ({"wrap_dek"} if adopted else set())
        if found:
            users[str(path.relative_to(CANDIDATE))] = sorted(found)
    assert users == {}


ALLOWED_IMPORTS = {"__future__", "ctypes", "os", "threading", "uuid", "kalillac_encryption_foundation"}
FORBIDDEN_CALLS = {"open", "eval", "exec", "compile", "__import__", "input", "print"}
# getpid / register_at_fork / _exit: process identity and the fork hook; name / uname: the platform the lifecycle
# boundary (S3-L) is established on.
ALLOWED_OS_ATTRIBUTES = {"urandom", "getpid", "register_at_fork", "_exit", "name", "uname"}
# S3-L uses ctypes for exactly two calls into the C library the interpreter already loaded (prctl and syscall:
# no-new-privileges, the seccomp filter and its verification) - no other library, file or device.
ALLOWED_CTYPES_ATTRIBUTES = {"CDLL", "Structure", "POINTER", "byref", "set_errno", "get_errno", "c_int", "c_long",
                             "c_ulong", "c_ushort", "c_uint8", "c_uint16", "c_uint32"}
ALLOWED_LIBC_ATTRIBUTES = {"prctl", "syscall"}


def test_the_authority_imports_only_the_standard_library_and_the_foundation_and_does_no_io():
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    libraries = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert {a.name.split(".")[0] for a in node.names} <= ALLOWED_IMPORTS
        elif isinstance(node, ast.ImportFrom) and not node.level:
            assert node.module.split(".")[0] in ALLOWED_IMPORTS, node.module
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALLS, node.func.id
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os":
            assert node.attr in ALLOWED_OS_ATTRIBUTES, node.attr
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ctypes":
            assert node.attr in ALLOWED_CTYPES_ATTRIBUTES, node.attr
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "libc":
            assert node.attr in ALLOWED_LIBC_ATTRIBUTES, node.attr
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "ctypes.CDLL":
            libraries.append(ast.unparse(node))
    assert libraries == ["ctypes.CDLL(None, use_errno=True)"]          # the already loaded program, never a path
    assert sorted(p.name for p in PACKAGE.iterdir() if p.is_file()) == ["__init__.py"]


def test_exactly_one_fork_hook_is_registered_at_import():
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    # At module level, guarded only by the platform's support for fork hooks.
    guards = [n for n in tree.body if isinstance(n, ast.If) and ast.unparse(n.test) == "hasattr(os, 'register_at_fork')"]
    assert len(guards) == 1 and not guards[0].orelse
    hooks = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "register_at_fork"]
    assert len(hooks) == 1 and hooks[0] in {c for c in ast.walk(guards[0])}
    assert [(k.arg, k.value.id) for k in hooks[0].keywords] == [("after_in_child", "_after_fork_in_child")]


def test_production_defaults_are_os_urandom_and_the_full_cap():
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EpochAuthority")
    init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")
    defaults = {a.arg: ast.unparse(d) for a, d in zip(init.args.kwonlyargs, init.args.kw_defaults)}
    assert defaults == {"cap": "CAP", "random": "os.urandom"}
    factory = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "process_authority")
    calls = [n for n in ast.walk(factory) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "EpochAuthority"]
    assert len(calls) == 1 and not calls[0].args and not calls[0].keywords
    assert ea.CAP == 2 ** 32


REVIEWED_CONSUMERS = sorted(["CANDIDATE / 'kalillac_epoch_authority' / '__init__.py'"]
                            + [f"CANDIDATE / 'tests' / '{name}'" for name in S3_TESTS])


def test_the_foundation_isolation_allow_list_names_exactly_this_stage():
    """C-1: the accepted S1 guard admits exactly the five reviewed files, each by its full path, and no directory.
    (Its behaviour with an unlisted sibling planted is shown by the stage's guard controls.)"""
    tree = ast.parse((CANDIDATE / "tests" / "test_encryption_foundation_isolation.py").read_text(encoding="utf-8"))
    assigned = {target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
                for target in node.targets if isinstance(target, ast.Name)}
    assert sorted(name for name in assigned if name.startswith("DORMANT")) == ["DORMANT_CONSUMER_FILES"]
    allowed = assigned["DORMANT_CONSUMER_FILES"]
    assert isinstance(allowed, ast.Set) and sorted(ast.unparse(e) for e in allowed.elts) == REVIEWED_CONSUMERS
    sources = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_sources")
    exemptions = [ast.unparse(n.test) for n in ast.walk(sources) if isinstance(n, ast.If)
                  and ("DORMANT" in ast.unparse(n.test) or "epoch_authority" in ast.unparse(n.test))]
    assert exemptions == ["path in DORMANT_CONSUMER_FILES"]
    # This stage's names appear only as those five entries, so no other rule can admit its directory.
    names = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and "epoch_authority" in n.value]
    assert sorted(names) == sorted(["kalillac_epoch_authority", *S3_TESTS])
    assert all(p.is_file() for p in [PACKAGE / "__init__.py", *(CANDIDATE / "tests" / n for n in S3_TESTS)])
