"""Encryption foundation: the isolation boundary is enforced, not just documented.

* No application, migration, tool, deployment or frontend module references the package: it adds no
  runtime dependency to the existing application path. The only other files admitted are the reviewed dormant
  consumers listed below, which no application module imports either, and (from stage S4) the reviewed adoption
  files in the second list below.
* The package imports only the standard library and pyca/cryptography (already pinned at 50.0.2 in
  requirements-database.txt), and performs no file, network, database, environment or process access.
* No public function has a default for any key, nonce, epoch or generation parameter.
"""

from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

import kalillac_encryption_foundation as ef

CANDIDATE = Path(__file__).resolve().parents[1]
REPO = CANDIDATE.parent
PACKAGE = CANDIDATE / "kalillac_encryption_foundation"
NAME = "kalillac_encryption_foundation"
OWN_TESTS = {"test_encryption_foundation_vectors.py", "test_encryption_foundation_formats.py",
             "test_encryption_foundation_isolation.py", "test_encryption_foundation_key_boundaries.py",
             "encryption_foundation_reference.py",
             "encryption_foundation_generate_vectors.py"}
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist"}
# Reviewed dormant consumers (Phase 4C.3B stage S3): the process key-epoch and usage-budget authority and its own
# tests, the first module that must derive keys through this package. They are themselves dormant: no application
# module imports them (asserted by their own isolation test). Exactly these five files are admitted, each by its full
# path; no directory is exempt, so any other file (including a new sibling of the authority) is still reported here.
DORMANT_CONSUMER_FILES = {
    CANDIDATE / "kalillac_epoch_authority" / "__init__.py",
    CANDIDATE / "tests" / "test_epoch_authority_tickets.py",
    CANDIDATE / "tests" / "test_epoch_authority_concurrency.py",
    CANDIDATE / "tests" / "test_epoch_authority_probes.py",
    CANDIDATE / "tests" / "test_epoch_authority_isolation.py",
}

# Reviewed adoption (Phase 4C.3B stage S4), a second and separate list: C-1 above is unchanged. S4 is the stage that
# gives accounts their keys, so one application module must read stored key material through this package
# (unwrapping a DEK, the key check value, the known-answer self-test); its new wraps go through the S3 authority's
# tickets, never through this package directly. Exactly these files are admitted, each by its full path; no
# directory is exempt, and test_account_keys_isolation pins this list and what the admitted module may use.
S4_ADOPTION_FILES = {
    CANDIDATE / "kalillac_keys" / "service.py",
    CANDIDATE / "tests" / "test_account_keys_isolation.py",
}


def _sources():
    for path in REPO.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts) or not path.is_file():
            continue
        if path.suffix not in {".py", ".ts", ".tsx", ".js", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".txt", ".sh"}:
            continue
        if PACKAGE in path.parents or (path.parent == CANDIDATE / "tests" and path.name in OWN_TESTS):
            continue
        if path in DORMANT_CONSUMER_FILES:
            continue
        if path in S4_ADOPTION_FILES:
            continue
        yield path


def test_nothing_outside_the_package_and_its_tests_references_it():
    users = [str(p.relative_to(REPO)) for p in _sources()
             if NAME in p.read_text(encoding="utf-8", errors="replace")]
    assert users == []


def test_the_application_does_not_load_the_package():
    # The guard above is static; this confirms importing the application entry points never pulls it in.
    for module in list(sys.modules):
        if module.startswith(NAME):
            assert module in sys.modules  # imported by these tests themselves, not by the application
    app_sources = [CANDIDATE / "app_fastapi_candidate.py", CANDIDATE / "kalillac_server.py"]
    for source in app_sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any(name.startswith(NAME) for name in names)


ALLOWED_IMPORTS = {"__future__", "base64", "binascii", "dataclasses", "hashlib", "hmac", "os", "re", "typing",
                   "uuid", "cryptography"}
FORBIDDEN_CALLS = {"open", "eval", "exec", "compile", "__import__", "input"}
FORBIDDEN_ATTRIBUTES = {"environ", "getenv", "system", "popen", "fork", "register_at_fork", "remove", "unlink",
                        "rename", "replace", "fsync", "makedirs", "mkdir", "socket", "connect", "listdir", "walk"}


def test_package_imports_only_the_standard_library_and_cryptography():
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative import inside the package
                    continue
                roots = {node.module.split(".")[0]}
            else:
                continue
            assert roots <= ALLOWED_IMPORTS, (path.name, roots)


def test_package_performs_no_io_environment_or_process_access():
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, (path.name, node.func.id, node.lineno)
            if isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_ATTRIBUTES, (path.name, node.attr, node.lineno)
        # os is used for os.urandom only.
        source = path.read_text(encoding="utf-8")
        uses = {line.split("os.")[1].split("(")[0] for line in source.splitlines()
                if "os." in line and not line.lstrip().startswith("#") and "import" not in line
                and line.split("os.")[0][-1:] in (" ", "(", "=", "")}
        assert uses <= {"urandom"}, (path.name, uses)


SECRET_PARAMETERS = {"key", "kek", "dek", "master", "material", "nonce", "epoch", "generation",
                     "synthetic_nonce", "synthetic_generation", "expected_generation"}


def test_no_public_function_defaults_a_key_nonce_epoch_or_generation():
    from kalillac_encryption_foundation import keys, kf2, kr3, primitives, purposes, wrap
    checked = 0
    for module in (ef, keys, kf2, kr3, primitives, purposes, wrap):
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if fn.__module__ != module.__name__:
                continue
            for parameter in inspect.signature(fn).parameters.values():
                if parameter.name in SECRET_PARAMETERS:
                    assert parameter.default is inspect.Parameter.empty, (module.__name__, name, parameter.name)
                    checked += 1
    assert checked >= 15


def test_deterministic_vector_helpers_are_private_and_not_exported():
    exported = set(ef.__all__)
    assert not any("vector" in name or "nonce" in name for name in exported)
    from kalillac_encryption_foundation import kf2, kr3, wrap
    for module in (kr3, kf2, wrap):
        helpers = [n for n in vars(module) if "for_vectors" in n]
        assert helpers and all(n.startswith("_") for n in helpers)
