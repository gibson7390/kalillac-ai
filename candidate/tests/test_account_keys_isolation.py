"""Stage S4: the adoption boundary is exact, and what was adopted is used only in the reviewed way.

S4 is the stage that activates the cryptographic authority, starts the helper broker and reads stored key material,
so exactly three files outside the accepted mechanisms may name them. This test pins that list in both accepted
isolation guards (C-1's own five-file list is separate and unchanged), and pins what each admitted file may do:

* kalillac_keys/process.py: the start-up order and wrap tickets. It imports the authority and the broker, and
  nothing of the foundation.
* kalillac_keys/service.py: account keys. It imports the foundation and uses only its read side (unwrap, the key
  check value, the self-test, the stored-wrap container and its error type). Its one new-encryption call is a
  ticket's `wrap_dek`; it never derives a key or seals anything itself, and never imports the authority or broker.
* this test.

Nothing else in the application names kalillac_encryption_foundation, kalillac_epoch_authority or
kalillac_process_broker; the entry points reach them only through kalillac_keys; and with the feature off, none of
them is even imported.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]
REPO = CANDIDATE.parent
TESTS = CANDIDATE / "tests"
FOUNDATION, AUTHORITY, BROKER = "kalillac_encryption_foundation", "kalillac_epoch_authority", "kalillac_process_broker"
ADOPTION = {CANDIDATE / "kalillac_keys" / "process.py", CANDIDATE / "kalillac_keys" / "service.py",
            TESTS / "test_account_keys_isolation.py"}
C1 = {CANDIDATE / AUTHORITY / "__init__.py", TESTS / "test_epoch_authority_tickets.py",
      TESTS / "test_epoch_authority_concurrency.py", TESTS / "test_epoch_authority_probes.py",
      TESTS / "test_epoch_authority_isolation.py"}
FOUNDATION_OWN = {"test_encryption_foundation_vectors.py", "test_encryption_foundation_formats.py",
                  "test_encryption_foundation_isolation.py", "test_encryption_foundation_key_boundaries.py",
                  "encryption_foundation_reference.py", "encryption_foundation_generate_vectors.py"}
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist"}
READ_SIDE = {"unwrap_dek", "WrappedDek", "key_check_value", "self_test", "FoundationError"}
NEW_ENCRYPTION = {"seal_record", "seal_file", "derive_record_key", "derive_wrap_key", "derive_file_master",
                  "derive_file_key", "_seal_record_for_vectors", "_seal_file_for_vectors", "_wrap_dek_for_vectors"}


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"))


def _assigned_set(path, name):
    tree = _tree(path)
    found = [node.value for node in tree.body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)]
    assert len(found) == 1 and isinstance(found[0], ast.Set)
    return sorted(ast.unparse(element) for element in found[0].elts)


def _relative(paths):
    return sorted("CANDIDATE / " + " / ".join(repr(part) for part in path.relative_to(CANDIDATE).parts) for path in paths)


def test_both_accepted_guards_admit_exactly_the_reviewed_adoption_files():
    foundation_guard = TESTS / "test_encryption_foundation_isolation.py"
    authority_guard = TESTS / "test_epoch_authority_isolation.py"
    # The foundation's guard: the one module that reads key material, and this test. Each by full path.
    assert _assigned_set(foundation_guard, "S4_ADOPTION_FILES") == _relative(
        {CANDIDATE / "kalillac_keys" / "service.py", TESTS / "test_account_keys_isolation.py"})
    # The authority's guard: the start-up module, the key module (a ticket's wrap_dek), and this test.
    assert _assigned_set(authority_guard, "S4_ADOPTION_FILES") == _relative(ADOPTION)
    # C-1 is still exactly its five files, in its own list.
    assert _assigned_set(foundation_guard, "DORMANT_CONSUMER_FILES") == _relative(C1)
    # Each guard admits the list by membership only: no directory, prefix or pattern rule names this stage.
    for guard, function, entries in ((foundation_guard, "_sources", 1), (authority_guard, "_excluded", 2)):
        tree = _tree(guard)
        body = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function)
        uses = [ast.unparse(node) for node in ast.walk(body) if isinstance(node, ast.Compare)
                and "S4_ADOPTION_FILES" in ast.unparse(node)]
        assert uses == ["path in S4_ADOPTION_FILES"]
        # The package's name appears only inside the list's own entries (one per admitted module), so no other
        # rule (a directory, a prefix, a pattern) can admit anything of this stage.
        mentions = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                    and isinstance(node.value, str) and "kalillac_keys" in node.value]
        assert mentions == ["kalillac_keys"] * entries
        assert "kalillac_keys" not in ast.unparse(body) and "account_keys" not in ast.unparse(body)
    assert all(path.is_file() for path in ADOPTION)


def _text_sources():
    for path in REPO.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts) or not path.is_file():
            continue
        if path.suffix not in {".py", ".ts", ".tsx", ".js", ".yml", ".yaml", ".toml", ".cfg", ".ini", ".txt", ".sh"}:
            continue
        yield path


def test_nothing_else_names_the_three_accepted_mechanisms():
    own = {CANDIDATE / FOUNDATION, CANDIDATE / AUTHORITY, CANDIDATE / BROKER}
    users = []
    for path in _text_sources():
        if any(package in path.parents for package in own) or path in ADOPTION or path in C1:
            continue
        if path.parent == TESTS and path.name in FOUNDATION_OWN:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        named = sorted(name for name in (FOUNDATION, AUTHORITY, BROKER) if name in text)
        # The accepted CI gates and requirement files of stages S1 and S3 name their own packages.
        if named and not (REPO / ".github" in path.parents or path.name.startswith("requirements-")):
            users.append((str(path.relative_to(REPO)), named))
    assert users == []


def _imports(path):
    names = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return names


def test_the_start_up_module_uses_the_authority_and_the_broker_and_nothing_of_the_foundation():
    path = CANDIDATE / "kalillac_keys" / "process.py"
    assert _imports(path) == {"__future__", "sys", "threading", AUTHORITY, BROKER, ".errors", "kalillac_files"}
    text = path.read_text(encoding="utf-8")
    assert FOUNDATION not in text
    tree = _tree(path)
    # Of the authority it calls exactly: the process authority, the boundary check, and a wrap ticket.
    used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name) and node.value.id == "_authority"}
    assert used == {"lifecycle_established", "process_authority", "BudgetUnavailable"}
    used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name) and node.value.id == "_broker"}
    assert used == {"start", "BrokerUnavailable"}
    # The broker is started before the authority is activated, in one function.
    start = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "start_encrypting_process")
    source = ast.unparse(start)
    assert source.index("_broker.start()") < source.index("_authority.process_authority()")
    assert source.index("_authority.process_authority()") < source.rindex("_authority.lifecycle_established()")


def test_the_key_module_reads_through_the_foundation_and_encrypts_only_through_a_ticket():
    path = CANDIDATE / "kalillac_keys" / "service.py"
    text = path.read_text(encoding="utf-8")
    assert AUTHORITY not in text and BROKER not in text
    tree = _tree(path)
    imports = [node for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
               and FOUNDATION in ast.unparse(node)]
    assert [ast.unparse(node) for node in imports] == [f"import {FOUNDATION} as _foundation"]
    used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name) and node.value.id == "_foundation"}
    assert used == READ_SIDE
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} | {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not names & NEW_ENCRYPTION
    # The one new wrap: a ticket's method, on the ticket this process's authority just issued.
    wraps = [ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "wrap_dek"]
    assert wraps == ["ticket.wrap_dek"]
    service = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AccountKeys")
    functions = {node.name: ast.unparse(node) for node in service.body if isinstance(node, ast.FunctionDef)}
    # That one call is in `wrap`, on the ticket this process's authority has just issued.
    assert functions["wrap"].index("self._process.wrap_ticket(") < functions["wrap"].index("ticket.wrap_dek(")
    assert [name for name, source in functions.items() if "wrap_ticket(" in source] == ["wrap"]
    # The first key is wrapped (its ticket spent) before the provisioning transaction that asks the database begins,
    # and the only path that wraps a new key is `provision` (ensure is its alias, with no wrap of its own).
    assert functions["provision"].index("self.wrap(") < functions["provision"].index("self._run(provision")
    assert [name for name, source in functions.items() if "self.wrap(" in source] == ["provision"]


def test_the_entry_points_reach_the_mechanisms_only_through_the_key_package():
    for entry in (CANDIDATE / "kalillac_server.py", CANDIDATE / "app_fastapi_candidate.py"):
        names = _imports(entry)
        assert not any(name.startswith((FOUNDATION, AUTHORITY, BROKER)) for name in names)
    # The launcher starts the service (and names its topology attestation); the application only asks whether it is
    # on and, if so, refuses readiness unless the launcher installed it in this process.
    assert {name for name in _imports(CANDIDATE / "kalillac_server.py") if name.startswith("kalillac_keys")} == {
        "kalillac_keys.errors", "kalillac_keys.launcher", "kalillac_keys.runtime"}
    assert {name for name in _imports(CANDIDATE / "app_fastapi_candidate.py") if name.startswith("kalillac_keys")} == {
        "kalillac_keys", "kalillac_keys.runtime"}
    # Inside the package, only process.py and service.py load them; every other module is free of them, so importing
    # the package, its errors, its launcher or its runtime holder loads none of the three.
    for path in (CANDIDATE / "kalillac_keys").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert any(name in text for name in (FOUNDATION, AUTHORITY, BROKER)) == (path in ADOPTION), path.name
    assert sorted(path.name for path in (CANDIDATE / "kalillac_keys").iterdir() if path.is_file()) == [
        "__init__.py", "errors.py", "keyring.py", "launcher.py", "owned.py", "process.py", "runtime.py", "schema.py",
        "service.py"]


def test_with_the_feature_off_nothing_is_activated_started_or_even_imported():
    program = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import kalillac_server, kalillac_keys\n"
        "from kalillac_keys import launcher, runtime\n"
        "assert kalillac_keys.account_keys_enabled({}) is False\n"
        "for value in ('', '0', 'false', 'off', 'no', 'enabled', ' '):\n"
        "    assert kalillac_keys.account_keys_enabled({kalillac_keys.FLAG: value}) is False, value\n"
        "for value in ('1', 'true', 'TRUE', 'yes', 'on'):\n"
        "    assert kalillac_keys.account_keys_enabled({kalillac_keys.FLAG: value}) is True, value\n"
        "assert launcher.prepare({}) is None and runtime.installed() is None\n"
        "loaded = sorted(name for name in sys.modules if name.split('.')[0] in sys.argv[2:])\n"
        "print('LOADED', loaded)\n")
    done = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(CANDIDATE), FOUNDATION, AUTHORITY, BROKER],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "LOADED []"


def test_request_code_never_starts_the_service():
    from kalillac_keys import KeyUnavailable, runtime
    assert runtime.installed() is None
    with pytest.raises(KeyUnavailable) as refused:
        runtime.current()
    assert refused.value.code == "not_started"
    # The holder has no constructor path: it only ever returns what the launcher installed.
    tree = _tree(CANDIDATE / "kalillac_keys" / "runtime.py")
    # It reads the process's authority state (.process, lazily, in ready()) and the feature flag ("."), nothing else.
    assert _imports(CANDIDATE / "kalillac_keys" / "runtime.py") == {
        "__future__", "os", "threading", ".errors", ".process", "."}
    from_process = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "process"
                    for alias in node.names}
    assert from_process == {"lifecycle_established"}
    calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert calls == {"threading.Lock", "KeyStartupRefused", "KeyUnavailable", "RuntimeError", "ready", "bool",
                     "os.getpid", "str", "str(len(body)).encode", "len", "scope.get", "print", "account_keys_enabled",
                     "lifecycle_established", "self.app", "send"}


def test_the_document_worker_binding_refuses_an_incomplete_launcher():
    from kalillac_files import worker
    original = worker.subprocess

    class Partial:
        Popen = PIPE = DEVNULL = None
    try:
        with pytest.raises(TypeError):
            worker.bind_process_launcher(Partial())
        assert worker.subprocess is original

        class Whole(Partial):
            TimeoutExpired = TimeoutError
        whole = Whole()
        worker.bind_process_launcher(whole)
        assert worker.subprocess is whole
    finally:
        worker.subprocess = original
