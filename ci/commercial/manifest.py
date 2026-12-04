"""Mandatory-test manifests for commercial-backend-verification (stdlib only, no pytest, no imports of test code).

    python ci/commercial/manifest.py generate [--root candidate]   # (re)write ci/commercial/manifests/*.txt
    python ci/commercial/manifest.py check    [--root candidate]   # exit 1 when any committed manifest differs
    python ci/commercial/manifest.py show SUITE                    # print one manifest's entries
    python ci/commercial/manifest.py skip-sites [--root candidate] # informational: skip/skipif/importorskip sites

For every suite in catalogue.py, the generator parses each listed test file with `ast` and records every test pytest
collects from it under its default rules (no ini file overrides them in candidate/):
  * module-level functions named test* (also inside module-level if/try/with blocks, except `if __name__ ...`),
    not decorated as fixtures; a later definition of the same name replaces an earlier one, as at import;
  * names imported as test* (`from x import test_y`), which pytest collects from the importing module too;
  * methods named test* of classes named Test* without __init__/__new__ and without `__test__ = False`, nested Test*
    classes, methods inherited from classes defined in the same module; and every test* method of a
    unittest.TestCase subclass whatever its name;
  * for each test, a MINIMUM number of collected cases: the product of the literal lengths of its
    @pytest.mark.parametrize argvalues (on the function, every enclosing class and module/class `pytestmark`),
    resolving a module-level name bound to a literal list/tuple/set. A non-literal argvalues counts as 1 (a lower
    bound: fixture parametrization and pytest_generate_tests only multiply). An empty literal counts as 1 (pytest
    reports that one case as skipped).
Deselected ids (catalogue.py) are left out. A class whose base cannot be resolved in its own module is an error:
its inherited tests cannot be listed statically, so a human must restructure or extend this generator.

At runtime the JUnit pytest produced must contain, for every manifest entry, at least its minimum number of
cases (missing and under-count fail), and nothing else (a collected id whose base is not in the manifest fails as
unexpected), so neither a silently dropped test nor a blind spot of this scanner can pass.

Manifest format (LF, no timestamps, deterministic):
    # comment lines
    file <path>            every selected file, in selection order
    deselect <node id>
    case <base node id> <minimum cases>
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalogue  # noqa: E402

HERE = Path(__file__).resolve().parent
MANIFESTS = HERE / "manifests"
REPO = HERE.parents[1]


class ScanError(Exception):
    pass


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ""


def _literal_len(node, consts: dict, depth: int = 0) -> int | None:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if any(isinstance(e, ast.Starred) for e in node.elts):
            return None
        return len(node.elts)
    if isinstance(node, ast.Name) and node.id in consts and depth < 3:
        return _literal_len(consts[node.id], consts, depth + 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal_len(node.left, consts, depth + 1), _literal_len(node.right, consts, depth + 1)
        return None if left is None or right is None else left + right
    return None


def _parametrize_factor(decorators, consts: dict) -> int:
    factor = 1
    for dec in decorators:
        if not isinstance(dec, ast.Call) or not _dotted(dec.func).endswith("parametrize"):
            continue
        values = dec.args[1] if len(dec.args) >= 2 else next(
            (k.value for k in dec.keywords if k.arg == "argvalues"), None)
        n = _literal_len(values, consts) if values is not None else None
        factor *= max(n or 1, 1)
    return factor


def _pytestmark(body, consts: dict) -> int:
    for stmt in body:
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                                for t in stmt.targets):
            marks = stmt.value.elts if isinstance(stmt.value, (ast.List, ast.Tuple)) else [stmt.value]
            return _parametrize_factor(marks, consts)
    return 1


def _is_fixture(fn) -> bool:
    return any(_dotted(d).split(".")[-1] in ("fixture", "yield_fixture") for d in fn.decorator_list)


def _flatten(body):
    """Module- or class-level statements, descending into if/try/with blocks (not `if __name__ == ...`)."""
    for stmt in body:
        if isinstance(stmt, ast.If):
            test = stmt.test
            if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "__name__":
                continue
            yield from _flatten(stmt.body)
            yield from _flatten(stmt.orelse)
        elif isinstance(stmt, ast.Try):
            for part in (stmt.body, *(h.body for h in stmt.handlers), stmt.orelse, stmt.finalbody):
                yield from _flatten(part)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _flatten(stmt.body)
        else:
            yield stmt


def _sets_test_false(body) -> bool:
    for stmt in _flatten(body):
        if isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__test__" for t in stmt.targets):
            return isinstance(stmt.value, ast.Constant) and stmt.value.value is False
    return False


_UNITTEST_BASES = {"TestCase", "IsolatedAsyncioTestCase", "unittest.TestCase", "unittest.IsolatedAsyncioTestCase"}
_NEUTRAL_BASES = {"object"}


def _class_methods(cls: ast.ClassDef, classes: dict, consts: dict, rel: str, seen=()) -> dict[str, int]:
    """{method name: parametrize factor} for test* methods of `cls`, including in-module inherited ones."""
    if cls.name in seen:
        raise ScanError(f"{rel}: class {cls.name}: inheritance cycle")
    methods: dict[str, int] = {}
    for base in cls.bases:
        name = _dotted(base)
        if name in _NEUTRAL_BASES or name in _UNITTEST_BASES:
            continue
        if name in classes:
            methods.update(_class_methods(classes[name], classes, consts, rel, (*seen, cls.name)))
            continue
        raise ScanError(f"{rel}: class {cls.name} inherits from {name or '<expression>'}, which is not defined in "
                        "this module; its inherited tests cannot be listed statically")
    class_factor = _pytestmark(cls.body, consts)
    for stmt in _flatten(cls.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name.startswith("test") and not _is_fixture(stmt):
                methods[stmt.name] = _parametrize_factor(stmt.decorator_list, consts) * class_factor
            else:
                methods.pop(stmt.name, None)                    # an override that is not a test hides the base's
    return methods


def _is_unittest(cls: ast.ClassDef, classes: dict, depth: int = 0) -> bool:
    for base in cls.bases:
        name = _dotted(base)
        if name in _UNITTEST_BASES:
            return True
        if name in classes and depth < 10 and _is_unittest(classes[name], classes, depth + 1):
            return True
    return False


def _collect_class(cls: ast.ClassDef, prefix: str, factor: int, classes: dict, consts: dict, rel: str,
                   out: dict[str, int]) -> None:
    unittest_class = _is_unittest(cls, classes)
    if not unittest_class and not cls.name.startswith("Test"):
        return
    if _sets_test_false(cls.body):
        return
    defines = {s.name for s in _flatten(cls.body) if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}
    if not unittest_class and defines & {"__init__", "__new__"}:
        return                                                  # pytest refuses to collect it (with a warning)
    own = factor * _class_factor(cls, consts)
    node = f"{prefix}::{cls.name}"
    for name, n in _class_methods(cls, classes, consts, rel).items():
        out[f"{node}::{name}"] = 1 if unittest_class else n * own
    for stmt in _flatten(cls.body):
        if isinstance(stmt, ast.ClassDef):
            _collect_class(stmt, node, own, {**classes, **_classes(cls.body)}, consts, rel, out)


def _class_factor(cls: ast.ClassDef, consts: dict) -> int:
    return _parametrize_factor(cls.decorator_list, consts)


def _classes(body) -> dict:
    return {s.name: s for s in _flatten(body) if isinstance(s, ast.ClassDef)}


def scan_source(source: str, rel: str) -> dict[str, int]:
    """{base node id: minimum cases} for one test module's source."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            raise ScanError(f"{rel}: does not parse ({exc.msg} at line {exc.lineno})") from None
    if _sets_test_false(tree.body):
        return {}
    consts = {}
    for stmt in _flatten(tree.body):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            consts[stmt.targets[0].id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            consts[stmt.target.id] = stmt.value
    module_factor = _pytestmark(tree.body, consts)
    classes = _classes(tree.body)
    out: dict[str, int] = {}
    for stmt in _flatten(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            key = f"{rel}::{stmt.name}"
            if stmt.name.startswith("test") and not _is_fixture(stmt):
                out.pop(key, None)
                out[key] = _parametrize_factor(stmt.decorator_list, consts) * module_factor
            else:
                out.pop(key, None)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                name = alias.asname or alias.name
                if name.startswith("test"):
                    out[f"{rel}::{name}"] = module_factor
        elif isinstance(stmt, ast.ClassDef):
            for key in [k for k in out if k.startswith(f"{rel}::{stmt.name}::")]:
                del out[key]
            _collect_class(stmt, rel, module_factor, classes, consts, rel, out)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id.startswith("test") and f"{rel}::{target.id}" in out:
                    raise ScanError(f"{rel}: {target.id} is rebound by assignment; list it by hand")
    return out


def scan_file(root: Path, rel: str) -> dict[str, int]:
    path = root / rel
    if not path.is_file():
        raise ScanError(f"{rel}: missing")
    return scan_source(path.read_bytes().decode("utf-8-sig"), rel)


def render(suite_name: str, root: Path) -> str:
    suite = catalogue.SUITES[suite_name]
    files = catalogue.suite_files(suite_name, root)
    cases: dict[str, int] = {}
    for rel in files:
        cases.update(scan_file(root, rel))
    for nid in suite.deselect:
        if nid not in cases:
            raise ScanError(f"{suite_name}: deselected id {nid} does not exist")
        del cases[nid]
    if not cases:
        raise ScanError(f"{suite_name}: no test found in its files")
    lines = [f"# Mandatory tests of suite {suite_name} (job {suite.job}) of commercial-backend-verification.",
             "# GENERATED by `python ci/commercial/manifest.py generate`; do not edit by hand. The workflow fails when",
             "# this file differs from the generator's output at the commit under test.",
             f"# files: {len(files)}  tests: {len(cases)}  minimum cases: {sum(cases.values())}",
             f"# skips: {'never allowed' if suite.no_skip else 'only those listed in skip-allowlist.txt'}"]
    lines += [f"file {rel}" for rel in files]
    lines += [f"deselect {nid}" for nid in suite.deselect]
    lines += [f"case {nid} {n}" for nid, n in cases.items()]
    return "\n".join(lines) + "\n"


def parse(text: str) -> dict:
    """{files: [...], deselect: [...], cases: {base id: minimum}} from a manifest's text; ValueError if malformed."""
    files, deselect, cases = [], [], {}
    for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        if not line or line.startswith("#"):
            continue
        kind, _, rest = line.partition(" ")
        if kind == "file" and rest:
            files.append(rest)
        elif kind == "deselect" and rest:
            deselect.append(rest)
        elif kind == "case":
            nid, _, count = rest.rpartition(" ")
            if not nid or not count.isdecimal() or int(count) < 1 or nid in cases:
                raise ValueError(f"line {number}: malformed case entry")
            cases[nid] = int(count)
        else:
            raise ValueError(f"line {number}: unknown entry")
    if not files or not cases:
        raise ValueError("manifest lists no file or no case")
    return {"files": files, "deselect": deselect, "cases": cases}


def path_for(suite_name: str) -> Path:
    return MANIFESTS / f"{suite_name}.txt"


def digest(data: bytes) -> dict:
    """sha256 and Git blob id of a manifest's bytes (CRLF normalized to LF, as committed)."""
    data = data.replace(b"\r\n", b"\n")
    return {"sha256": hashlib.sha256(data).hexdigest(),
            "git_blob": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()}


def load(suite_name: str) -> tuple[dict, dict]:
    """(parsed manifest, digest) of the committed manifest; raises OSError/ValueError."""
    data = path_for(suite_name).read_bytes()
    return parse(data.decode("utf-8")), digest(data)


def combined_digest() -> str:
    """One sha256 over every committed manifest (name and sha256, sorted): the run's manifest digest."""
    h = hashlib.sha256()
    for name in sorted(catalogue.SUITES):
        h.update(f"{name} {digest(path_for(name).read_bytes())['sha256']}\n".encode())
    return h.hexdigest()


def check(root: Path) -> list[str]:
    problems = []
    expected_names = {f"{n}.txt" for n in catalogue.SUITES}
    present = {p.name for p in MANIFESTS.glob("*.txt")} if MANIFESTS.is_dir() else set()
    for extra in sorted(present - expected_names):
        problems.append(f"manifests/{extra}: no such suite in catalogue.py (stale manifest)")
    for name in catalogue.SUITES:
        try:
            want = render(name, root)
        except ScanError as exc:
            problems.append(f"{name}: generator error: {exc}")
            continue
        path = path_for(name)
        if not path.is_file():
            problems.append(f"manifests/{name}.txt: missing")
            continue
        have = path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        if have != want:
            old, new = set(have.splitlines()), set(want.splitlines())
            gone = sorted(l for l in old - new if not l.startswith("#"))
            added = sorted(l for l in new - old if not l.startswith("#"))
            detail = "; ".join([f"-{l}" for l in gone[:5]] + [f"+{l}" for l in added[:5]])
            problems.append(f"manifests/{name}.txt differs from the generator ({len(gone)} removed, {len(added)} "
                            f"added): {detail}")
    return problems


def skip_sites(root: Path) -> list[str]:
    out = []
    files = sorted({p for s in catalogue.SUITES for p in catalogue.suite_files(s, root)})
    for rel in files:
        path = root / rel
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_bytes().decode("utf-8-sig").splitlines(), 1):
            if any(tok in line for tok in ("pytest.skip(", "skipif(", "importorskip(", "mark.skip(", "mark.xfail")):
                out.append(f"{rel}:{number}: {line.strip()[:140]}")
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("generate", "check", "show", "skip-sites"))
    parser.add_argument("suite", nargs="?")
    parser.add_argument("--root", type=Path, default=REPO / "candidate")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "generate":
        problems = catalogue.verify(root)
        for line in problems:
            print(f"catalogue: {line}")
        MANIFESTS.mkdir(exist_ok=True)
        rendered = {}
        for name in catalogue.SUITES:
            try:
                rendered[name] = render(name, root)
            except ScanError as exc:
                problems.append(str(exc))
                print(f"error: {exc}")
        if problems:
            print("nothing written")
            return 1
        for stale in MANIFESTS.glob("*.txt"):
            if stale.stem not in catalogue.SUITES:
                stale.unlink()
        for name, text in rendered.items():
            path_for(name).write_bytes(text.encode("utf-8"))
            parsed = parse(text)
            print(f"{name}: {len(parsed['files'])} files, {len(parsed['cases'])} tests, "
                  f"{sum(parsed['cases'].values())} minimum cases")
        print(f"manifest digest: {combined_digest()}")
        return 0
    if args.command == "check":
        problems = catalogue.verify(root) + check(root)
        for line in problems:
            print(f"::error::manifest: {line}")
        if not problems:
            print(f"every manifest equals the generator's output; manifest digest {combined_digest()}")
        return 1 if problems else 0
    if args.command == "show":
        manifest, dig = load(args.suite)
        print(f"{args.suite}: sha256 {dig['sha256']} git blob {dig['git_blob']}")
        for nid, n in manifest["cases"].items():
            print(f"{nid} >= {n}")
        return 0
    for line in skip_sites(root):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
