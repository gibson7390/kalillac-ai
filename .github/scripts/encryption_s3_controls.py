"""Negative controls for the dedicated stage-S3 CI job (.github/workflows/encryption-s3-verification.yml).

    python -I -B .github/scripts/encryption_s3_controls.py --work DIR --junit S3_JUNIT [--python PY] [--report OUT]

Run from the repository root, after the S3 tests and their gate. Standard library only. Every control works on a
disposable copy of candidate/ under DIR (outside the checkout), never on the checkout:

* the unmutated copy must pass exactly the pinned S3 identities plus the six S1 isolation identities;
* each mechanism control weakens one protection of the authority (an exact, counted source replacement), and each
  guard control adds a file or widens the C-1 exemption; the named intended tests must FAIL (a failure, not an
  error), the run must exit 1, and every pinned identity must still have run (a collection loss never counts);
* the S3 JUnit gate must accept the job's real report and reject a missing, unexpected, skipped, failed or
  duplicated case and a changed inventory.

A control whose replacement no longer matches the source exactly fails the job: a control can only be changed by a
reviewed change to this file, never skipped. Prints a JSON report (and writes it with --report); exits 1 unless the
unmutated copy passes, every control is detected and every gate case behaves as expected.

The foundation package's name is read from the authority's own import (``import ... as _ef``) instead of being
spelled here, so the accepted S1 isolation guard keeps applying to this file unchanged.
"""
from __future__ import annotations

import argparse
import ast
import copy
import json
import pathlib
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

AUTHORITY = pathlib.Path("candidate/kalillac_epoch_authority/__init__.py")
S3_INVENTORY = pathlib.Path(".github/encryption-s3/expected-tests.txt")
S1_INVENTORY = pathlib.Path(".github/encryption-foundation/expected-tests.txt")
S3_GATE = pathlib.Path(".github/scripts/encryption_s3_ci.py")
TEST_FILES = ["tests/test_epoch_authority_tickets.py", "tests/test_epoch_authority_concurrency.py",
              "tests/test_epoch_authority_probes.py", "tests/test_epoch_authority_isolation.py",
              "tests/test_encryption_foundation_isolation.py"]
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist", ".pytest_cache"}
T, C, P, ISO = ("tests.test_epoch_authority_tickets::", "tests.test_epoch_authority_concurrency::",
              "tests.test_epoch_authority_probes::", "tests.test_epoch_authority_isolation::")
F = "tests.test_encryption_foundation_isolation::"
FROZEN = T + "test_an_input_changed_during_reservation_is_used_exactly_as_it_was_counted"
NATIVE_ACCESSOR = C + "test_a_native_fork_is_refused_by_the_process_accessor_before_its_lock"
NATIVE_PATHS = C + "test_a_native_fork_refuses_every_admission_path_before_any_inherited_lock"
SHAPE = ISO + "test_the_authority_imports_only_the_standard_library_and_the_foundation_and_does_no_io"
ALLOW_LIST = ISO + "test_the_foundation_isolation_allow_list_names_exactly_this_stage"
S1_GUARD = F + "test_nothing_outside_the_package_and_its_tests_references_it"

REVIEWED_RECORD = (
    "        _ef.derive_record_key(dek, deployment_id, account_id, dek_version, _ZERO_EPOCH)   # validate\n"
    "        identity = (\"record\", _uuid16(deployment_id), _uuid16(account_id), dek_version)\n"
    "        epoch, sequence = self._consume(identity)\n"
    "        key = _ef.derive_record_key(dek, deployment_id, account_id, dek_version, epoch)\n")
REVIEWED_WRAP = (
    "        _ef.derive_wrap_key(kek, deployment_id, kek_version, _ZERO_EPOCH)                 # validate\n"
    "        identity = (\"wrap\", _uuid16(deployment_id), kek_version)\n"
    "        epoch, sequence = self._consume(identity)\n"
    "        key = _ef.derive_wrap_key(kek, deployment_id, kek_version, epoch)\n")
RECORD_FROZEN = (
    "        dek, dep, acct = _frozen_material(dek), _frozen_uuid(deployment_id), _frozen_uuid(account_id)\n"
    "        _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)       # validate; consumes nothing\n"
    "        identity = (\"record\", dep, acct, dek_version)\n"
    "        epoch, sequence = self._consume(identity)\n"
    "        key = _ef.derive_record_key(dek, dep, acct, dek_version, epoch)       # the same frozen values that were"
    " counted\n")
WRAP_FROZEN = (
    "        kek, dep, version = _frozen_material(kek), _frozen_uuid(deployment_id), _frozen_text(kek_version)\n"
    "        _ef.derive_wrap_key(kek, dep, version, _ZERO_EPOCH)                   # validate; consumes nothing\n"
    "        identity = (\"wrap\", dep, version)\n"
    "        epoch, sequence = self._consume(identity)\n"
    "        key = _ef.derive_wrap_key(kek, dep, version, epoch)                   # the same frozen values that were"
    " counted\n")
ACCESSOR = ("    _require_process(_STATE_PID)\n    with _PROCESS_LOCK:\n        if _PROCESS is None:\n"
            "            _PROCESS = EpochAuthority()\n")
REVIEWED_ACCESSOR = ("    with _PROCESS_LOCK:\n        if _PROCESS is None or _PROCESS._pid != os.getpid():\n"
                     "            _PROCESS = EpochAuthority()\n")
NEW_AUTHORITY_CHECK = "        _require_process(_STATE_PID)              # no new authority in a process forked without the hook\n"

# (id, what it weakens, [(old, new, expected count)], intended failing tests)
MECHANISMS = [
    ("fork_hook_removed", "EP-1/EP-5: no fork hook",
     [("    os.register_at_fork(after_in_child=_after_fork_in_child)", "    pass", 1)],
     [C + "test_a_forked_child_gets_a_fresh_epoch_and_empty_counters", P + "test_corrected_fork_with_hook_fresh_epoch"]),
    ("lock_removed", "EP-4: counter without its lock",
     [("        with self._lock:\n            self._admit_locked()\n            used",
       "        if True:\n            self._admit_locked()\n            used", 1)],
     [C + "test_a_deterministic_race_at_the_cap_cannot_issue_an_extra_ticket"]),
    ("count_not_consumed", "EP-4: the counter is never incremented",
     [("self._counts[identity] = used + 1", "self._counts[identity] = used", 1)],
     [T + "test_a_ticket_is_counted_when_issued_even_if_never_used", T + "test_the_cap_rolls_the_process_over_to_a_new_epoch"]),
    ("ticket_refund", "EP-4: a failed seal returns the ticket (refund)",
     [("        return _ef.seal_record(self._spend(), purpose_code, context, value)",
       "        secret = self._spend()\n        try:\n            return _ef.seal_record(secret, purpose_code, context, value)\n"
       "        except Exception:\n            object.__setattr__(self, \"_spent\", False)\n            raise", 1)],
     [T + "test_a_failed_seal_spends_the_ticket_and_refunds_nothing",
      T + "test_an_interruption_after_sealing_consumes_the_use_and_the_ticket"]),
    ("single_use_removed", "EP-6: a ticket can be used twice",
     [("            if self._spent:\n                raise TicketRefused(\"spent\")\n", "", 1)],
     [T + "test_a_ticket_is_single_use"]),
    ("spend_lock_removed", "EP-6: two threads can spend one ticket",
     [("        with self._lock:\n            if self._spent:", "        if True:\n            if self._spent:", 1)],
     [C + "test_one_ticket_seals_once_even_when_two_threads_race_to_spend_it"]),
    ("roll_over_removed", "EP-1/EP-3: no roll-over at the cap",
     [("            if used >= self._cap:", "            if False:", 1)],
     [T + "test_the_cap_rolls_the_process_over_to_a_new_epoch", P + "test_corrected_cap_rolls_new_epoch_in_process",
      T + "test_at_cap_one_every_use_has_its_own_epoch_on_the_actual_outputs[record]",
      T + "test_at_cap_one_every_use_has_its_own_epoch_on_the_actual_outputs[wrap]"]),
    ("rng_fallback", "EP-8: a failed RNG falls back to a fixed epoch",
     [("    except Exception:\n        value = None\n    if type(value)",
       "    except Exception:\n        value = bytes(EPOCH_BYTES)\n    if type(value)", 1)],
     [T + "test_no_authority_without_an_epoch[_failing]"]),
    ("ticket_copyable", "EP-4/EP-6: tickets can be copied or pickled",
     [("raise TypeError(\"ticket_not_copyable\")", "return NotImplemented", 3)],
     [T + "test_tickets_are_immutable_and_cannot_be_copied"]),
    ("authority_copyable", "EP-4: the authority (and its counters) can be copied",
     [("raise TypeError(\"authority_not_copyable\")", "return NotImplemented", 3)],
     [T + "test_the_authority_cannot_be_copied"]),
    ("ticket_pid_check_removed", "EP-5: a parent ticket is usable in the child",
     [("        if os.getpid() != self._pid:\n            raise TicketRefused(\"foreign_process\")\n", "", 1)],
     [C + "test_a_parent_ticket_is_refused_in_the_child_even_while_its_lock_is_held", NATIVE_PATHS + "[free]"]),
    ("child_keeps_parent_lock", "EP-5: the child reuses the parent's lock",
     [("        self._lock = threading.Lock()\n        self._pid = os.getpid()\n        self._counts = {}",
       "        self._pid = os.getpid()\n        self._counts = {}", 1)],
     [C + "test_a_lock_held_in_the_parent_at_fork_time_is_not_inherited"]),
    ("child_keeps_counters", "EP-5: the child inherits the parent's counters",
     [("        self._pid = os.getpid()\n        self._counts = {}\n        self._generation += 1",
       "        self._pid = os.getpid()\n        self._generation += 1", 1)],
     [C + "test_a_forked_child_gets_a_fresh_epoch_and_empty_counters"]),
    ("child_keeps_epoch", "EP-1/EP-5: the child keeps the parent's epoch",
     [("        try:\n            self._epoch = _draw_epoch(self._random)\n        except BudgetUnavailable:\n"
       "            self._epoch = None", "        pass", 1)],
     [C + "test_a_forked_child_gets_a_fresh_epoch_and_empty_counters", C + "test_concurrent_processes_have_disjoint_epochs"]),
    ("module_lock_inherited", "EP-5: the fork hook keeps the parent's module lock",
     [("    _PROCESS_LOCK = threading.Lock()\n    for authority", "    for authority", 1)],
     [C + "test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority"]),
    ("hook_leaves_process_unmarked", "EP-5: after a supported fork the child is treated as unsupported",
     [("        authority._reset_in_child()\n    _STATE_PID = os.getpid()\n", "        authority._reset_in_child()\n", 1)],
     [C + "test_the_process_authority_is_reset_in_the_child",
      C + "test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority"]),
    ("authorities_not_registered", "EP-5: the fork hook resets no authority",
     [("        _LIVE.add(self)\n", "", 1)],
     [C + "test_a_forked_child_gets_a_fresh_epoch_and_empty_counters", C + "test_the_process_authority_is_reset_in_the_child"]),
    ("validation_after_consumption", "EP-4: invalid requests consume budget",
     [("        _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)       # validate; consumes nothing\n", "", 1)],
     [T + "test_invalid_requests_consume_nothing"]),
    ("epoch_not_bound", "EP-2: record keys derived without the epoch",
     [("key = _ef.derive_record_key(dek, dep, acct, dek_version, epoch)",
       "key = _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)", 1)],
     [T + "test_record_ticket_seals_with_the_current_epoch_and_history_opens_without_a_ticket",
      P + "test_corrected_no_key_exceeds_cap_across_restores"]),
    ("wrap_epoch_not_bound", "EP-2: wrap keys derived without the epoch",
     [("key = _ef.derive_wrap_key(kek, dep, version, epoch)", "key = _ef.derive_wrap_key(kek, dep, version, _ZERO_EPOCH)", 1)],
     [T + "test_wrap_ticket_writes_its_epoch_into_wrap_epoch_and_unwraps", P + "test_corrected_no_key_exceeds_cap_across_restores"]),
    ("record_inputs_from_caller", "S3-1: record keys derived from the caller's objects after counting (the reviewed code)",
     [(RECORD_FROZEN, REVIEWED_RECORD, 1)],
     [FROZEN + "[record-deployment]", FROZEN + "[record-account]", FROZEN + "[record-dek]"]),
    ("wrap_inputs_from_caller", "S3-1: wrap keys derived from the caller's objects after counting (the reviewed code)",
     [(WRAP_FROZEN, REVIEWED_WRAP, 1)],
     [FROZEN + "[wrap-deployment]", FROZEN + "[wrap-kek]"]),
    ("record_parent_key_from_caller", "S3-1: the record parent key is not frozen",
     [("        dek, dep, acct = _frozen_material(dek), _frozen_uuid(deployment_id), _frozen_uuid(account_id)\n"
       "        _ef.derive_record_key(",
       "        dep, acct = _frozen_uuid(deployment_id), _frozen_uuid(account_id)\n        _ef.derive_record_key(", 1)],
     [FROZEN + "[record-dek]"]),
    ("wrap_parent_key_from_caller", "S3-1: the wrap parent key is not frozen",
     [("        kek, dep, version = _frozen_material(kek), _frozen_uuid(deployment_id), _frozen_text(kek_version)\n",
       "        dep, version = _frozen_uuid(deployment_id), _frozen_text(kek_version)\n", 1)],
     [FROZEN + "[wrap-kek]"]),
    ("hookless_fork_accepted", "EP-8: a process forked without the hook keeps issuing",
     [("        _require_process(self._pid)\n        with self._lock:\n            self._admit_locked()\n            used",
       "        with self._lock:\n            self._admit_locked()\n            used", 1)],
     [T + "test_a_process_forked_without_the_hook_is_refused", NATIVE_PATHS + "[held]"]),
    ("accessor_reviewed_behaviour", "S3-2: the accessor takes the inherited lock first and re-creates the authority",
     [(ACCESSOR, REVIEWED_ACCESSOR, 1), (NEW_AUTHORITY_CHECK, "", 1)],
     [NATIVE_ACCESSOR + "[held]", NATIVE_ACCESSOR + "[free]"]),
    ("new_authority_in_unhooked_child", "S3-2: an authority can be created after a hookless fork",
     [(NEW_AUTHORITY_CHECK, "", 1)],
     [NATIVE_PATHS + "[held]", NATIVE_PATHS + "[free]"]),
    ("epoch_diagnostic_lock_first", "S3-2: the epoch diagnostic takes an inherited lock first",
     [("    def current_epoch(self) -> bytes | None:\n        _require_process(self._pid)\n",
       "    def current_epoch(self) -> bytes | None:\n", 1)],
     [NATIVE_PATHS + "[held]", NATIVE_PATHS + "[free]"]),
    ("file_admitted_without_epoch", "S3-3: a KF2 file ticket is issued while no epoch exists (the reviewed code)",
     [("        _require_process(self._pid)\n        with self._lock:\n            self._admit_locked()\n"
       "        return FileTicket", "        _require_process(self._pid)\n        return FileTicket", 1)],
     [T + "test_no_ticket_of_any_kind_is_issued_while_no_epoch_can_be_drawn",
      C + "test_a_failed_child_epoch_draw_refuses_records_wraps_and_files_until_an_epoch_is_drawn"]),
]

C1_EXEMPTION = "        if path in DORMANT_CONSUMER_FILES:\n"
C1_DIRECTORY = ("        if path in DORMANT_CONSUMER_FILES or (path.suffix == \".py\" and path.parent == "
                "CANDIDATE / \"kalillac_epoch_authority\"):\n")


def guards(foundation: str):
    """(id, what it tests, [(relative path, content)], [(test file, old, new)], intended failing tests)."""
    imports_it = f"import {foundation}  # control\n"
    return [
        ("stray_foundation_consumer", "A new module outside the allow-list names the foundation",
         [("kalillac_stray_consumer.py", imports_it)], [], [S1_GUARD]),
        ("nested_module_in_authority_dir", "A nested file inside the authority directory",
         [("kalillac_epoch_authority/extra/stray.py", imports_it)], [], [S1_GUARD]),
        ("unlisted_sibling_naming_foundation", "C-1: an unlisted sibling of the authority names the foundation",
         [("kalillac_epoch_authority/review_unlisted.py", imports_it)], [], [S1_GUARD, SHAPE]),
        ("unlisted_inert_sibling", "The S3 package-shape guard alone: a sibling that names nothing",
         [("kalillac_epoch_authority/helper.py", "VALUE = 1\n")], [], [SHAPE]),
        ("application_imports_authority", "An application module imports the authority",
         [("kalillac_files/stray_ticket_user.py", "import kalillac_epoch_authority  # control\n")], [],
         [ISO + "test_no_application_module_imports_the_authority"]),
        ("direct_seal_outside_authority", "An application module seals without a ticket",
         [("kalillac_spaces/stray_sealer.py", "from foundation_alias import seal_record  # control\n")], [],
         [ISO + "test_only_this_package_uses_the_foundations_new_encryption_entry_points"]),
        ("c1_directory_exemption_restored", "C-1: the S1 exemption widened back to the authority's directory",
         [], [("tests/test_encryption_foundation_isolation.py", C1_EXEMPTION, C1_DIRECTORY)], [ALLOW_LIST]),
        ("c1_directory_exemption_with_sibling", "C-1 widened and a sibling planted: the S3 checks still refuse",
         [("kalillac_epoch_authority/review_unlisted.py", imports_it)],
         [("tests/test_encryption_foundation_isolation.py", C1_EXEMPTION, C1_DIRECTORY)], [ALLOW_LIST, SHAPE]),
    ]


def foundation_name() -> str:
    tree = ast.parse(AUTHORITY.read_text(encoding="utf-8"))
    names = [a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names if a.asname == "_ef"]
    if len(names) != 1 or not (AUTHORITY.parents[1] / names[0]).is_dir():
        raise SystemExit("cannot identify the foundation package from the authority's import")
    return names[0]


def expected_identities() -> list[str]:
    s3 = S3_INVENTORY.read_text(encoding="utf-8").splitlines()
    s1 = [i for i in S1_INVENTORY.read_text(encoding="utf-8").splitlines() if i.startswith(F)]
    if len(s1) != 6:
        raise SystemExit("the S1 inventory does not hold exactly six isolation identities")
    return s3 + s1


class Runner:
    def __init__(self, work: pathlib.Path, python: str, expected: list[str]):
        self.work, self.python, self.expected = work, python, set(expected)

    def tree(self, name: str) -> pathlib.Path:
        base = self.work / name
        candidate = base / "tree" / "candidate"
        shutil.copytree("candidate", candidate, ignore=shutil.ignore_patterns(*SKIP_DIRS))
        (base / "home").mkdir()
        return candidate

    def run(self, name: str, candidate: pathlib.Path) -> dict:
        base = candidate.parents[1]
        junit = base / "junit.xml"
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(base / "home"),
               "TMPDIR": str(base), "TMP": str(base), "TEMP": str(base),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        proc = subprocess.run([self.python, "-I", "-B", "-m", "pytest", "-c", "/dev/null", "--rootdir=.",
                               "--confcutdir=.", "-p", "no:cacheprovider", "-q", f"--basetemp={base / 'pytest'}",
                               f"--junitxml={junit}", *TEST_FILES], cwd=candidate, env=env, capture_output=True,
                              text=True, timeout=900)
        failed, errored, executed = set(), set(), set()
        if junit.exists():
            for case in ET.parse(junit).getroot().iter("testcase"):
                identity = f"{case.get('classname')}::{case.get('name')}"
                executed.add(identity)
                tags = {child.tag for child in case}
                if "failure" in tags:
                    failed.add(identity)
                if "error" in tags:
                    errored.add(identity)
        lines = proc.stdout.strip().splitlines()
        shutil.rmtree(base)
        return {"exit": proc.returncode, "failed": sorted(failed), "errors": sorted(errored),
                "all_pinned_identities_ran": self.expected <= executed, "last_line": lines[-1] if lines else ""}


def apply_edits(path: pathlib.Path, edits) -> str | None:
    text = path.read_text(encoding="utf-8")
    for old, new, count in edits:
        if text.count(old) != count:
            return f"replacement matched {text.count(old)} times, expected {count}: {old[:60]!r}"
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")
    return None


def judge(result: dict, intended: list[str]) -> bool:
    return (result["exit"] == 1 and result["all_pinned_identities_ran"]
            and all(t in result["failed"] for t in intended))


def gate_controls(work: pathlib.Path, junit: pathlib.Path, python: str) -> list[dict]:
    gate = work / "gate"
    (gate / S3_GATE.parent).mkdir(parents=True)
    (gate / S3_INVENTORY.parent).mkdir(parents=True)
    shutil.copy2(S3_GATE, gate / S3_GATE)
    shutil.copy2(S3_INVENTORY, gate / S3_INVENTORY)
    base = ET.parse(junit)

    def variant(name, edit):
        tree = copy.deepcopy(base)
        root = tree.getroot()
        suite = root if root.tag == "testsuite" else root.find("testsuite")
        edit(suite)
        path = gate / f"{name}.xml"
        tree.write(path)
        return path

    def drop_first(s):
        s.remove(s.find("testcase"))
        s.set("tests", str(int(s.get("tests")) - 1))

    def add_case(s):
        s.append(ET.Element("testcase", classname="tests.test_epoch_authority_tickets", name="test_unexpected"))
        s.set("tests", str(int(s.get("tests")) + 1))

    def skip_first(s):
        ET.SubElement(s.find("testcase"), "skipped", message="skip")
        s.set("skipped", "1")

    def fail_first(s):
        ET.SubElement(s.find("testcase"), "failure", message="fail")
        s.set("failures", "1")

    def duplicate_first(s):
        s.append(copy.deepcopy(s.find("testcase")))
        s.remove(s.findall("testcase")[1])

    cases = [("real_junit", junit, 0), ("missing_case", variant("missing", drop_first), 1),
             ("unexpected_case", variant("added", add_case), 1), ("skipped_case", variant("skipped", skip_first), 1),
             ("failed_case", variant("failed", fail_first), 1),
             ("duplicated_case", variant("duplicated", duplicate_first), 1)]
    results = []

    def gate_run(name, path, expected):
        proc = subprocess.run([python, "-I", "-B", str(S3_GATE), "junit", str(path.resolve())], cwd=gate,
                              capture_output=True, text=True, timeout=120)
        try:
            failed_checks = sorted(k for k, v in json.loads(proc.stdout)["checks"].items() if not v)
        except (ValueError, KeyError):
            failed_checks = ["unreadable_gate_output"]
        results.append({"case": name, "exit": proc.returncode, "expected_exit": expected,
                        "failed_checks": failed_checks, "as_expected": proc.returncode == expected})

    for name, path, expected in cases:
        gate_run(name, path, expected)
    inventory = gate / S3_INVENTORY
    inventory.write_bytes(inventory.read_bytes() + b"tests.test_epoch_authority_tickets::test_added\n")
    gate_run("changed_inventory", junit, 1)
    shutil.rmtree(gate)
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True)
    parser.add_argument("--junit", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--report")
    args = parser.parse_args(argv)
    work = pathlib.Path(args.work).resolve()
    if pathlib.Path.cwd().resolve() in work.parents or work == pathlib.Path.cwd().resolve():
        raise SystemExit("the work directory must be outside the checkout")
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit("the work directory must be empty")
    foundation = foundation_name()
    runner = Runner(work, args.python, expected_identities())
    report = {"python": args.python, "controls": []}

    baseline = runner.run("unmutated", runner.tree("unmutated"))
    baseline["passed"] = (baseline["exit"] == 0 and baseline["all_pinned_identities_ran"]
                          and not baseline["failed"] and not baseline["errors"])
    report["unmutated"] = baseline

    for cid, weakens, edits, intended in MECHANISMS:
        candidate = runner.tree(cid)
        problem = apply_edits(candidate / "kalillac_epoch_authority" / "__init__.py", edits)
        result = runner.run(cid, candidate) if problem is None else (shutil.rmtree(candidate.parents[1]) or {})
        report["controls"].append({"id": cid, "kind": "mechanism", "weakens": weakens, "intended": intended,
                                   "not_applicable": problem, **result,
                                   "detected": problem is None and judge(result, intended)})

    for cid, weakens, files, edits, intended in guards(foundation):
        candidate = runner.tree(cid)
        problem = None
        for rel, content in files:
            (candidate / rel).parent.mkdir(parents=True, exist_ok=True)
            (candidate / rel).write_text(content, encoding="utf-8")
        for rel, old, new in edits:
            problem = problem or apply_edits(candidate / rel, [(old, new, 1)])
        result = runner.run(cid, candidate) if problem is None else (shutil.rmtree(candidate.parents[1]) or {})
        report["controls"].append({"id": cid, "kind": "guard", "weakens": weakens, "intended": intended,
                                   "not_applicable": problem, **result,
                                   "detected": problem is None and judge(result, intended)})

    report["gate"] = gate_controls(work, pathlib.Path(args.junit), args.python)
    undetected = [c["id"] for c in report["controls"] if not c["detected"]]
    report["summary"] = {
        "unmutated_passed": baseline["passed"], "controls": len(report["controls"]),
        "mechanism": len(MECHANISMS), "guard": len(report["controls"]) - len(MECHANISMS),
        "detected": len(report["controls"]) - len(undetected), "undetected": undetected,
        "gate_cases": len(report["gate"]), "gate_as_expected": sum(g["as_expected"] for g in report["gate"])}
    report["passed"] = (baseline["passed"] and not undetected
                        and report["summary"]["gate_as_expected"] == report["summary"]["gate_cases"] == 7)
    text = json.dumps(report, indent=1, sort_keys=True)
    if args.report:
        pathlib.Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], sort_keys=True))
    for c in report["controls"]:
        print(("DETECTED  " if c["detected"] else "UNDETECTED"), c["id"], "::", c.get("last_line", c["not_applicable"]))
    for g in report["gate"]:
        print("gate", g["case"], g["exit"], "as expected" if g["as_expected"] else "NOT AS EXPECTED", g["failed_checks"])
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
