"""Negative controls for the dedicated stage-S3 CI job (.github/workflows/encryption-s3-verification.yml).

    python -I -B .github/scripts/encryption_s3_controls.py --work DIR --junit S3_JUNIT [--python PY] [--report OUT]

Run from the repository root, only after the bootstrap steps and the exact S3 run and gate have succeeded. Standard
library only. Every execution works on a disposable copy of candidate/ under DIR (outside the checkout, removed after
each run and at the end, whatever happens):

* precondition: the S3 JUnit gate must accept the job's real report through a readable result;
* the unmutated copy must produce exactly one result per pinned identity (the S3 inventory plus the six S1
  isolation identities): none missing, none unexpected, no duplicate, every one passed (no skip, failure or error);
* each mechanism control weakens one protection (an exact, counted source replacement) of the authority, of the
  helper-process broker or of the isolated test runner every S3 test uses, and each guard control adds a file or
  widens the C-1 exemption. A control is detected only if its run has exactly the
  pinned identities, each once, no skip and no error anywhere, exit code 1, and every intended test has a genuine
  call-phase failure (a JUnit <failure>, not an error or skip);
* every S3 gate case must give its expected exit code AND a readable report whose failed checks are exactly the
  intended ones (a missing, unexpected, skipped, errored, failed or duplicated case, and a changed inventory);
* integrity controls of this runner itself must be rejected: a real baseline with a pinned skip, a real mutant with
  a pinned setup error, and reports with duplicate, unexpected or missing identities, unreadable or missing reports,
  and gate results that are unreadable or fail an unrelated check.

A control whose replacement no longer matches the source exactly fails the job: a control can only be changed by a
reviewed change to this file, never skipped. Prints a JSON summary (and writes the full sanitized report with
--report: identities, outcomes, check results and short test summary lines only); exits 1 unless everything holds.

The foundation package's name is read from the authority's own import (``import ... as _ef``) instead of being
spelled here, so the accepted S1 isolation guard keeps applying to this file unchanged.
"""
from __future__ import annotations

import argparse
import ast
import collections
import copy
import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

# The JUnit reader and its consistency rules are shared with the S3 gate (one implementation of the requirement).
_SPEC = importlib.util.spec_from_file_location("encryption_s3_junit",
                                               pathlib.Path(__file__).resolve().with_name("encryption_s3_junit.py"))
_junit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_junit)

AUTHORITY = pathlib.Path("candidate/kalillac_epoch_authority/__init__.py")
S3_INVENTORY = pathlib.Path(".github/encryption-s3/expected-tests.txt")
S1_INVENTORY = pathlib.Path(".github/encryption-foundation/expected-tests.txt")
S3_GATE = pathlib.Path(".github/scripts/encryption_s3_ci.py")
S3_JUNIT = pathlib.Path(".github/scripts/encryption_s3_junit.py")
TEST_FILES = ["tests/test_epoch_authority_tickets.py", "tests/test_epoch_authority_concurrency.py",
              "tests/test_epoch_authority_probes.py", "tests/test_epoch_authority_isolation.py",
              "tests/test_encryption_foundation_isolation.py"]
SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist", ".pytest_cache"}
RUN_TIMEOUT = 900
T, C, P, ISO = ("tests.test_epoch_authority_tickets::", "tests.test_epoch_authority_concurrency::",
                "tests.test_epoch_authority_probes::", "tests.test_epoch_authority_isolation::")
F = "tests.test_encryption_foundation_isolation::"
FROZEN = T + "test_an_input_changed_during_reservation_is_used_exactly_as_it_was_counted"
UNSUPPORTED = T + "test_unsupported_input_forms_are_refused_before_anything_is_counted"
SUPPORTED = T + "test_supported_input_forms_are_frozen_and_their_outputs_authenticate"
FOREIGN_BUDGET = T + "test_a_budget_drawn_in_another_process_is_never_used"
NATIVE_ACCESSOR = C + "test_a_native_fork_is_refused_by_the_process_accessor_before_its_lock"
NATIVE_PATHS = C + "test_a_native_fork_refuses_every_admission_path_before_any_inherited_lock"
SWEEP = C + "test_an_interruption_at_any_point_of_the_child_reset_never_makes_inherited_state_usable"
PUBLICATION_SIMULATED = T + "test_a_result_is_published_only_in_the_process_that_reserved_it"
FORK_SEALING = C + "test_a_fork_during_sealing_never_publishes_a_second_encryption"
FORK_SOURCE = C + "test_a_fork_inside_the_epoch_source_never_publishes_a_usable_budget"
SHAPE = ISO + "test_the_authority_imports_only_the_standard_library_and_the_foundation_and_does_no_io"
ALLOW_LIST = ISO + "test_the_foundation_isolation_allow_list_names_exactly_this_stage"
S1_GUARD = F + "test_nothing_outside_the_package_and_its_tests_references_it"

# The derivations of the reviewed commit 6ff73ea (caller objects used after counting): S3-1 with the correction removed.
REVIEWED_RECORD = (
    "        _ef.derive_record_key(dek, deployment_id, account_id, dek_version, _ZERO_EPOCH)   # validate\n"
    "        identity = (\"record\", _uuid16(deployment_id), _uuid16(account_id), dek_version)\n"
    "        epoch, sequence = self._consume(identity, origin)\n"
    "        key = _ef.derive_record_key(dek, deployment_id, account_id, dek_version, epoch)\n")
REVIEWED_WRAP = (
    "        _ef.derive_wrap_key(kek, deployment_id, kek_version, _ZERO_EPOCH)                 # validate\n"
    "        identity = (\"wrap\", _uuid16(deployment_id), kek_version)\n"
    "        epoch, sequence = self._consume(identity, origin)\n"
    "        key = _ef.derive_wrap_key(kek, deployment_id, kek_version, epoch)\n")
RECORD_FROZEN = (
    "        dep, acct = _frozen_uuid(deployment_id), _frozen_uuid(account_id)\n"
    "        _check_dek_version(dek_version)\n"
    "        dek = _frozen_material(dek)\n"
    "        _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)       # validate; consumes nothing\n"
    "        identity = (\"record\", dep, acct, dek_version)\n"
    "        epoch, sequence = self._consume(identity, origin)\n"
    "        key = _ef.derive_record_key(dek, dep, acct, dek_version, epoch)       # the same frozen values that were"
    " counted\n")
WRAP_FROZEN = (
    "        dep = _frozen_uuid(deployment_id)\n"
    "        kek = _frozen_material(kek)\n"
    "        version = _frozen_text(kek_version)\n"
    "        _ef.derive_wrap_key(kek, dep, version, _ZERO_EPOCH)                   # validate; consumes nothing\n"
    "        identity = (\"wrap\", dep, version)\n"
    "        epoch, sequence = self._consume(identity, origin)\n"
    "        key = _ef.derive_wrap_key(kek, dep, version, epoch)                   # the same frozen values that were"
    " counted\n")
ACCESSOR = ("    _require_process(_STATE_PID)\n    with _PROCESS_LOCK:\n        if _PROCESS is None:\n"
            "            _PROCESS = EpochAuthority()\n")
REVIEWED_ACCESSOR = ("    with _PROCESS_LOCK:\n        if _PROCESS is None or _PROCESS._pid != os.getpid():\n"
                     "            _PROCESS = EpochAuthority()\n")
NEW_AUTHORITY_CHECK = "        _require_process(_STATE_PID)              # no new authority in a process forked without the hook\n"
HOOK_PUBLISH = "    _PROCESS_LOCK = threading.Lock()\n    _STATE_PID = os.getpid()\n"
# S3-L, the process lifecycle boundary (each string occurs exactly once in the authority).
ACTIVATE_IN_INIT = "        _activate(origin)                         # the lifecycle boundary, before any epoch is drawn (S3-L)\n"
THREAD_RULE = ("    emit(jset, _CLONE_THREAD, \"allow\", \"deny\")              # a thread of this process; any other "
               "clone: refused")
BROKER = "kalillac_process_broker/__init__.py"
RUNNER_FILE = "tests/test_epoch_authority_tickets.py"
RUNNER_CASES = T + "test_the_isolated_test_runner_reports_every_outcome_faithfully"
PROGRAM = C + "test_the_boundary_program_allows_threads_and_refuses_every_other_process_creation"
WORKER = C + "test_the_actual_file_worker_generates_through_the_broker_after_activation"
TRANSITION = C + "test_every_request_transition_ends_with_one_outcome_and_nothing_owned"
FAILURE = C + "test_a_failure_during_submission_or_waiting_leaves_nothing_owned"
STARTUP = C + "test_every_startup_failure_releases_what_it_acquired"
LIFECYCLE = C + "test_after_activation_every_process_duplication_is_refused_in_the_caller"
FRESH_STARTS = C + "test_after_activation_threads_and_fresh_program_images_still_start"
SCHEDULES = C + "test_the_three_reproduced_schedules_are_refused_before_any_child_exists"
FAILS_CLOSED = C + "test_activation_fails_closed_before_any_draw_where_the_boundary_cannot_be_established"
FROZEN_MATERIAL = ("    if type(value) is bytes:\n        return value\n    if type(value) is bytearray:\n"
                   "        return bytes(value)                         # one copy; the foundation checks its length\n"
                   "    raise _ef.InvalidInput(\"key_length\")\n")
FROZEN_UUID = ("    if type(value) is uuid.UUID:\n        return value.bytes\n"
               "    if type(value) is bytes or type(value) is bytearray:\n"
               "        return _uuid16(value)                       # the foundation's own length rule; a copy of a bytearray\n"
               "    raise _ef.InvalidInput(\"uuid\")\n")
FROZEN_TEXT = "    if type(value) is str:\n        return value\n    raise _ef.InvalidInput(\"kek_version\")\n"

# (id, what it weakens, [(old, new, expected count)], intended failing tests)
MECHANISMS = [
    ("fork_hook_removed", "EP-1/EP-5: no fork hook",
     [("    os.register_at_fork(after_in_child=_after_fork_in_child)", "    pass", 1)],
     [C + "test_a_forked_child_gets_a_fresh_epoch_and_empty_counters", P + "test_corrected_fork_with_hook_fresh_epoch"]),
    ("lock_removed", "EP-4: counter without its lock",
     [("        with self._lock:\n            budget = self._admit_locked(origin)\n            used",
       "        if True:\n            budget = self._admit_locked(origin)\n            used", 1)],
     [C + "test_a_deterministic_race_at_the_cap_cannot_issue_an_extra_ticket"]),
    ("count_not_consumed", "EP-4: the counter is never incremented",
     [("budget.counts[identity] = used + 1", "budget.counts[identity] = used", 1)],
     [T + "test_a_ticket_is_counted_when_issued_even_if_never_used", T + "test_the_cap_rolls_the_process_over_to_a_new_epoch"]),
    ("ticket_refund", "EP-4: a failed seal returns the ticket (refund)",
     [("        return self._published(_ef.seal_record(self._spend(), purpose_code, context, value))",
       "        secret = self._spend()\n        try:\n            return self._published(_ef.seal_record(secret, purpose_code, context, value))\n"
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
    ("ticket_pid_check_removed", "EP-5: a parent ticket's lock is touched in the child (no check before the lock)",
     [("        # never released there, and must be refused without touching it.\n"
       "        if os.getpid() != self._pid:\n            raise TicketRefused(\"foreign_process\")\n",
       "        # never released there, and must be refused without touching it.\n", 1)],
     [C + "test_a_parent_ticket_is_refused_in_the_child_even_while_its_lock_is_held", NATIVE_PATHS + "[held]"]),
    ("inherited_budget_admitted", "B1: an epoch drawn by another process is used",
     [("        elif budget.pid != origin:\n            raise BudgetUnavailable(\"process_changed\")\n", "", 1)],
     [FOREIGN_BUDGET]),
    ("state_published_before_module_lock", "B1: the module state is published before its lock is replaced",
     [(HOOK_PUBLISH, "    _STATE_PID = os.getpid()\n    _PROCESS_LOCK = threading.Lock()\n", 1)],
     [SWEEP]),
    ("module_lock_inherited", "EP-5: the fork hook keeps the parent's module lock",
     [(HOOK_PUBLISH, "    _STATE_PID = os.getpid()\n", 1)],
     [C + "test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority"]),
    ("hook_leaves_process_unmarked", "EP-5: after a supported fork the child is treated as unsupported",
     [(HOOK_PUBLISH, "    _PROCESS_LOCK = threading.Lock()\n", 1)],
     [C + "test_the_process_authority_is_reset_in_the_child",
      C + "test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority"]),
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
    ("record_inputs_from_caller", "S3-1: record keys derived from the caller's objects after counting (the 6ff73ea code)",
     [(RECORD_FROZEN, REVIEWED_RECORD, 1)],
     [FROZEN + "[record-deployment]", FROZEN + "[record-account]", FROZEN + "[record-dek]"]),
    ("wrap_inputs_from_caller", "S3-1: wrap keys derived from the caller's objects after counting (the 6ff73ea code)",
     [(WRAP_FROZEN, REVIEWED_WRAP, 1)],
     [FROZEN + "[wrap-deployment]", FROZEN + "[wrap-kek]"]),
    ("record_parent_key_from_caller", "S3-1: the record parent key is not frozen",
     [("        dek = _frozen_material(dek)\n        _ef.derive_record_key(", "        _ef.derive_record_key(", 1)],
     [FROZEN + "[record-dek]"]),
    ("wrap_parent_key_from_caller", "S3-1: the wrap parent key is not frozen",
     [("        kek = _frozen_material(kek)\n", "", 1)],
     [FROZEN + "[wrap-kek]"]),
    ("material_converted_before_admission", "B2: parent key material converted with bytes() before admission (the 1407680 code)",
     [(FROZEN_MATERIAL, "    return bytes(value) if isinstance(value, (bytes, bytearray)) else value\n", 1)],
     [UNSUPPORTED + "[record-dek-short_subclass_converting]", UNSUPPORTED + "[wrap-kek-short_subclass_converting]",
      UNSUPPORTED + "[file-dek-short_subclass_converting]"]),
    ("uuid_converted_before_admission", "B2: identifiers converted with bytes() before admission (the 1407680 code)",
     [(FROZEN_UUID, "    return bytes(_uuid16(value))\n", 1)],
     [UNSUPPORTED + "[record-deployment-bytes_subclass_converting]", UNSUPPORTED + "[record-account-uuid_subclass]",
      UNSUPPORTED + "[file-account-bytes_subclass_converting]"]),
    ("kek_version_converted_before_admission", "B2: a str subclass converted before admission (the 1407680 code)",
     [(FROZEN_TEXT, "    return str.__str__(value) if isinstance(value, str) else value\n", 1)],
     [UNSUPPORTED + "[wrap-kek_version-text_subclass]"]),
    ("bytearray_refused", "B2 positive: a caller's exact bytearray is no longer frozen (refused)",
     [("    if type(value) is bytearray:\n        return bytes(value)                         # one copy; the foundation"
       " checks its length\n", "", 1)],
     [SUPPORTED + "[exact_bytearray]", SUPPORTED + "[mixed]"]),
    ("uuid_object_refused", "B2 positive: an exact uuid.UUID is no longer accepted",
     [("    if type(value) is uuid.UUID:\n        return value.bytes\n", "", 1)],
     [SUPPORTED + "[exact_uuid]", SUPPORTED + "[mixed]"]),
    ("hookless_fork_accepted", "EP-8: a process forked without the hook keeps issuing",
     [("        self._require_origin(origin)\n        with self._lock:\n            budget = self._admit_locked(origin)",
       "        with self._lock:\n            budget = self._admit_locked(origin)", 1)],
     [T + "test_a_process_forked_without_the_hook_is_refused", NATIVE_PATHS + "[held]"]),
    ("accessor_reviewed_behaviour", "S3-2: the accessor takes the inherited lock first and re-creates the authority",
     [(ACCESSOR, REVIEWED_ACCESSOR, 1), (NEW_AUTHORITY_CHECK, "", 1)],
     [NATIVE_ACCESSOR + "[held]", NATIVE_ACCESSOR + "[free]"]),
    ("new_authority_in_unhooked_child", "S3-2: an authority can be created after a hookless fork",
     [(NEW_AUTHORITY_CHECK, "", 1)],
     # [free] still refuses through activation's own process check (a second layer); with the locks held, or with
     # the fork hook interrupted, the construction waits on an inherited lock.
     [NATIVE_PATHS + "[held]", SWEEP]),
    ("epoch_diagnostic_lock_first", "S3-2: the epoch diagnostic takes an inherited lock first",
     [("        _require_process(self._pid)\n        with self._lock:\n            budget = self._budget\n",
       "        with self._lock:\n            budget = self._budget\n", 1)],
     [NATIVE_PATHS + "[held]", NATIVE_PATHS + "[free]"]),
    ("file_admitted_without_epoch", "S3-3: a KF2 file ticket is issued while no epoch exists (the 6ff73ea code)",
     [("        self._require_origin(origin)\n        with self._lock:\n            self._admit_locked(origin)\n"
       "        return FileTicket", "        self._require_origin(origin)\n        return FileTicket", 1)],
     [T + "test_no_ticket_of_any_kind_is_issued_while_no_epoch_can_be_drawn",
      C + "test_a_failed_child_epoch_draw_refuses_records_wraps_and_files_until_an_epoch_is_drawn"]),
    ("publication_check_removed", "Lifecycle: a sealed result is returned in any process",
     [("        if os.getpid() != self._pid:\n            raise TicketRefused(\"foreign_process\")\n        return output\n",
       "        return output\n", 1)],
     [PUBLICATION_SIMULATED + "[record]", PUBLICATION_SIMULATED + "[wrap]", PUBLICATION_SIMULATED + "[file]",
      FORK_SEALING + "[record]", FORK_SEALING + "[wrap]", FORK_SEALING + "[file]"]),
    ("spend_recheck_removed", "Lifecycle: a fork while spending hands the child the secret",
     [("        if os.getpid() != self._pid:\n            raise TicketRefused(\"foreign_process\")\n        return self._secret\n",
       "        return self._secret\n", 1)],
     [FORK_SEALING + "[record]", FORK_SEALING + "[wrap]", FORK_SEALING + "[file]"]),
    ("drawn_budget_tagged_with_current_pid", "Lifecycle: a draw that returns in a child publishes a budget the child uses",
     [("        budget = _Budget(_draw_epoch(self._random), origin)\n        if os.getpid() != origin:\n"
       "            raise BudgetUnavailable(\"process_changed\")\n        return budget\n",
       "        return _Budget(_draw_epoch(self._random), os.getpid())\n", 1)],
     [FORK_SOURCE + "[record]", FORK_SOURCE + "[wrap]"]),
    ("drawn_budget_published_across_fork", "Lifecycle: a draw that returns in a child publishes the parent's budget there",
     [("        budget = _Budget(_draw_epoch(self._random), origin)\n        if os.getpid() != origin:\n"
       "            raise BudgetUnavailable(\"process_changed\")\n        return budget\n",
       "        return _Budget(_draw_epoch(self._random), origin)\n", 1)],
     [FORK_SOURCE + "[record]", FORK_SOURCE + "[wrap]"]),
    # S3-L: the process lifecycle boundary.
    ("lifecycle_boundary_not_established", "S3-L: activation establishes no boundary (a child can continue an operation)",
     [("            _establish_boundary()\n", "            pass\n", 1)],
     [LIFECYCLE + "[os_fork]", SCHEDULES + "[before_primitive-record]", SCHEDULES + "[before_return-record]",
      SCHEDULES + "[after_draw_check-record]"]),
    ("epoch_drawn_before_activation", "S3-L: the first epoch is drawn before the boundary is established",
     [(ACTIVATE_IN_INIT, "", 1), ("        self._pid = origin\n", "        self._pid = origin\n        _activate(origin)\n", 1)],
     [C + "test_activation_establishes_the_boundary_before_the_first_epoch_is_drawn"]),
    ("unsupported_platform_accepted", "S3-L: a platform without the boundary activates (no fail-closed refusal)",
     [("    if abi is None:\n        raise BudgetUnavailable(\"lifecycle_unenforced\")\n", "    if abi is None:\n        return\n", 1)],
     [FAILS_CLOSED + "[other_system]", FAILS_CLOSED + "[other_machine]"]),
    ("boundary_not_verified", "S3-L: an installed boundary is not verified to be in effect",
     [("\n                       and _duplication_refused(libc, abi))", ")", 1)],
     [FAILS_CLOSED + "[not_in_effect]"]),
    ("fork_call_allowed", "S3-L: the fork system call is not refused",
     [("        emit(jeq, fork, \"deny\", None)", "        emit(jeq, fork, \"allow\", None)", 1)],
     [LIFECYCLE + "[raw_fork]", PROGRAM + "[x86_64]"]),
    ("x32_numbers_allowed", "S3-L: process creation through the x32 ABI's numbering is not refused",
     [("        emit(jge, 0x40000000, \"deny\", None)", "        emit(jge, 0x40000000, \"allow\", None)", 1)],
     [LIFECYCLE + "[x32_fork]", PROGRAM + "[x86_64]"]),
    ("process_clone_allowed", "S3-L: a process-creating clone (the fork form) is allowed",
     [(THREAD_RULE, THREAD_RULE.replace("_CLONE_THREAD,", "_CLONE_THREAD | 17,"), 1)],     # 17: SIGCHLD
     [LIFECYCLE + "[os_fork]", LIFECYCLE + "[libc_fork]", LIFECYCLE + "[raw_clone]", PROGRAM + "[x86_64]",
      PROGRAM + "[aarch64]"]),
    # The two static program checks must fail: they evaluate the generated filter's own clone3 verdict under each ABI,
    # independently of any surrounding policy. The behavioural LIFECYCLE[raw_clone3] case stays in the pinned
    # inventory (it must pass unmutated) but is not required to fail here. In the hosted job container, Docker's
    # default seccomp profile already returns the same ENOSYS for clone3 (no CAP_SYS_ADMIN), so under this mutation
    # that case cannot attribute the refusal to S3's filter (hosted run 46563663281: it passed). Where no outer
    # filter exists it does fail under this mutation (accepted local campaign of 2b6c528, WSL2).
    ("clone3_allowed", "S3-L: clone3 (whose flags cannot be inspected) is allowed",
     [("    emit(jeq, clone3, \"enosys\", None)", "    emit(jeq, clone3, \"allow\", None)", 1)],
     [PROGRAM + "[x86_64]", PROGRAM + "[aarch64]"]),
    ("threads_refused", "S3-L positive: threads can no longer be started after activation",
     [(THREAD_RULE, THREAD_RULE.replace("\"allow\", \"deny\"", "\"deny\", \"deny\""), 1)],
     [FRESH_STARTS + "[thread]", PROGRAM + "[x86_64]", PROGRAM + "[aarch64]"]),
    ("vfork_call_allowed", "S3-L: the vfork system call is allowed (CPython's subprocess path creates a child)",
     [("        emit(jeq, vfork, \"deny\", None)", "        emit(jeq, vfork, \"allow\", None)", 1)],
     [LIFECYCLE + "[subprocess]", LIFECYCLE + "[multiprocessing_spawn]", PROGRAM + "[x86_64]",
      WORKER + "[md]", WORKER + "[txt]"]),
    ("vfork_form_allowed", "S3-L: the vfork form of clone is allowed again (the 0965194 gap: posix_spawn)",
     [(THREAD_RULE, "    emit(jeq, 0x4111, \"allow\", None)                       # control: the vfork form\n"
       + THREAD_RULE, 1)],
     [LIFECYCLE + "[posix_spawn]", LIFECYCLE + "[raw_vfork_form]", PROGRAM + "[x86_64]", PROGRAM + "[aarch64]"]),
    ("other_threads_unrestricted", "S3-L: threads that already exist are not placed under the boundary (no TSYNC)",
     [("ctypes.c_ulong(_SECCOMP_FILTER_FLAG_TSYNC)", "ctypes.c_ulong(0)", 1)],
     [C + "test_a_thread_started_before_activation_cannot_duplicate_the_process_after_it"]),
    ("no_new_privileges_not_set", "S3-L: the process's no-new-privileges flag is not set",
     [("libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1),",
       "libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(0),", 1)],
     [C + "test_activation_establishes_the_boundary_before_the_first_epoch_is_drawn"]),
    ("inherited_child_continues", "S3-L defence in depth: a child of an activated process is not ended by the hook",
     [("    if _ACTIVE_PID is not None:\n        os._exit(_INHERITED_EXIT)\n", "", 1)],
     [C + "test_a_child_of_an_activated_process_never_continues"]),
    ("activation_lock_inherited", "S3-L: the fork hook keeps the parent's activation lock",
     [("    _ACTIVATION_LOCK = threading.Lock()\n    _PROCESS_LOCK = threading.Lock()\n", "    _PROCESS_LOCK = threading.Lock()\n", 1)],
     [C + "test_a_lock_held_in_the_parent_at_fork_time_is_not_inherited"]),
    # S3-L: the helper-process broker (target: the broker module).
    ("broker_privileges_not_required", "Broker: no-new-privileges is neither set nor required (ready anyway)",
     [("            privileged = not _no_new_privileges()\n", "            privileged = False\n", 1)],
     [C + "test_the_broker_and_its_helpers_hold_no_privileges_and_nothing_of_this_process"], BROKER),
    ("broker_readiness_not_verified", "Broker: a broker that never confirms readiness is used",
     [("        if not isinstance(reply, dict) or reply.get(\"ready\") is not True or reply.get(\"no_new_privileges\") "
       "is not True:\n", "        if False:\n", 1)],
     [C + "test_a_broker_that_cannot_start_or_confirm_readiness_fails_closed"], BROKER),
    ("lost_broker_not_fail_closed", "Broker: a lost broker leaves its helpers' status pending (no failure status)",
     [("        for child in children:\n            child._finish(_LOST)\n", "", 1)],
     [C + "test_a_lost_broker_fails_closed"], BROKER),
    ("broker_helpers_outlive_it", "Broker: helpers are not ended when the encrypting process goes away",
     [("        for process in owned:                             # whatever ended the service: end every helper "
       "still owned\n            if process.poll() is None:\n                try:\n                    process.kill()\n"
       "                except OSError:\n                    pass\n", "", 1)],
     [C + "test_closing_the_broker_ends_every_helper_it_started"], BROKER),
    ("helper_inherits_broker_descriptors", "Broker: helpers inherit the broker's descriptors (its socket)",
     [("env=request[\"env\"], cwd=request[\"cwd\"], close_fds=True)\n",
       "env=request[\"env\"], cwd=request[\"cwd\"], close_fds=False)\n", 1)],
     [C + "test_the_broker_and_its_helpers_hold_no_privileges_and_nothing_of_this_process"], BROKER),
    ("broker_accepts_unsupported_requests", "Broker: requests outside the documented subset are approximated",
     [("stdin not in streams or stdout not in streams or stderr != subprocess.DEVNULL \\\n"
       "                or close_fds is not True or ", "stdin not in streams or stdout not in streams or ", 1)],
     [C + "test_the_broker_refuses_every_request_outside_the_documented_subset"], BROKER),
    # Broker request and helper ownership (this correction).
    ("replies_not_retired", "Broker ownership: answered request records are never retired (they accumulate)",
     [("                    self._requests.pop(request.ident, None)\n                    reply, fds = request.reply, request.fds\n",
       "                    reply, fds = request.reply, request.fds\n", 1)],
     [C + "test_repeated_brokered_requests_retire_every_record_and_descriptor"], BROKER),
    ("late_reply_descriptors_kept", "Broker ownership: a late reply's descriptors are counted but never closed",
     [("        self.stats[\"late_descriptors_closed\"] += _close_all(fds)\n",
       "        self.stats[\"late_descriptors_closed\"] += len(fds)\n", 1)],
     [C + "test_a_late_reply_is_accounted_for_and_never_leaves_a_helper_or_a_descriptor"], BROKER),
    ("send_without_deadline", "Broker ownership: a launch is sent by a blocking send (no deadline on submission)",
     [("                    self._sock.send(data, socket.MSG_DONTWAIT)\n", "                    self._sock.send(data)\n", 1)],
     [C + "test_blocked_communication_never_holds_a_caller_past_its_deadline"], BROKER),
    ("close_admits_new_launches", "Broker ownership: launches are still admitted after shutdown has begun",
     [("            if self._closing:\n                raise BrokerUnavailable(\"closed\")\n", "", 1)],
     [C + "test_closing_with_a_launch_pending_cancels_it_and_ends_every_helper",
      C + "test_concurrent_and_repeated_close_are_safe"], BROKER),
    ("helper_registered_after_reply", "Broker ownership: a helper is registered only after its reply was sent",
     [("                with self.lock:\n                    self.children[ident] = process         # owned before any "
       "reply names it\n", "", 1),
      ("                self._start_reaper(ident, process)\n",
       "                with self.lock:\n                    self.children[ident] = process\n"
       "                self._start_reaper(ident, process)\n", 1)],
     [C + "test_the_broker_ends_and_reaps_a_helper_whose_reply_cannot_be_sent"], BROKER),
    # Broker state transitions (this correction).
    ("late_reply_accepted", "Broker transitions: a reply observed after its deadline is still accepted and handed off",
     [("            elif request.state == _PENDING and time.monotonic() <= request.deadline and not self._closing:\n",
       "            elif request.state == _PENDING and not self._closing:\n", 1)],
     [TRANSITION + "[observed_after_deadline]"], BROKER),
    ("partial_handoff_leaks", "Broker transitions: a failed handoff keeps its unwrapped descriptors and its helper",
     [("            _close_all([fd for _name, fd in remaining])\n            child.kill()\n", "", 1)],
     [TRANSITION + "[handoff_failure]"], BROKER),
    ("accepted_reply_survives_close", "Broker transitions: close() leaves an accepted, untaken reply to be handed off",
     [("                    elif request.state == _ANSWERED:\n"
       "                        released += self._retire(request, \"closed\")         # its helper ends at the shutdown\n",
       "", 1)],
     [TRANSITION + "[cancelled_after_acceptance]"], BROKER),
    ("reapers_retained", "Broker transitions: completed reapers stay in the service until it ends",
     [("                self.reapers.pop(ident, None)              # ... and so is this reaper\n", "", 1)],
     [C + "test_completed_reapers_and_helpers_are_retired_during_service"], BROKER),
    ("close_wait_unset", "Broker transitions: a close() whose wait expires returns the unset status",
     [("            if not self._closed.wait(timeout):\n                raise TimeoutError(\"the broker is still closing\")\n",
       "            self._closed.wait(timeout)\n", 1)],
     [C + "test_a_close_caller_whose_wait_ends_first_gets_a_timeout_and_completion_is_shared"], BROKER),
    # Admission, shutdown completion and handoff ownership (this correction).
    ("unusable_timeout_admitted", "Broker admission: a non-finite or out-of-range timeout reaches admission",
     [("    return type(timeout) is float and math.isfinite(timeout) and 0 < timeout <= _MAX_TIMEOUT\n",
       "    return type(timeout) is float and timeout > 0\n", 1)],
     [C + "test_unusable_timeouts_are_refused_before_anything_is_registered"], BROKER),
    ("oversized_int_timeout_overflows", "Broker admission: an integer timeout is converted to float (oversized -> "
     "OverflowError, not ValueError)",
     [("        return 0 < timeout <= _MAX_TIMEOUT\n",
       "        return math.isfinite(timeout) and 0 < timeout <= _MAX_TIMEOUT\n", 1)],
     [C + "test_unusable_timeouts_are_refused_before_anything_is_registered"], BROKER),
    ("reader_failure_leaks_broker", "Broker startup: a reader-start failure leaves the channel and the process",
     [("        _dispose(ours, process)\n        if isinstance(error, Exception):\n",
       "        if isinstance(error, Exception):\n", 1)],
     [STARTUP + "[reader_not_started]"], BROKER),
    ("interrupted_start_leaks_broker", "Broker startup: an interrupted readiness wait leaves the broker running",
     [("    except BaseException:\n        broker.close(timeout=5.0)\n        raise\n",
       "    except BaseException:\n        raise\n", 1)],
     [STARTUP + "[interrupted_before_ready]"], BROKER),
    ("submission_failure_keeps_records", "Broker admission: an unexpected failure while submitting keeps its records",
     [("        except BaseException:                               # an unexpected failure while submitting: not sent\n"
       "            self._unsent(request, ident, \"interrupted\")\n            raise\n", "", 1)],
     [FAILURE + "[submission_failure]"], BROKER),
    ("interrupted_wait_keeps_records", "Broker admission: an interrupted wait leaves its request pending or accepted",
     [("            self._interrupted(request, ident)\n            raise\n", "            raise\n", 1)],
     [FAILURE + "[interrupted_while_pending]", FAILURE + "[interrupted_after_acceptance]"], BROKER),
    ("exit_report_dropped_at_shutdown", "Broker shutdown: a reaped helper is retired before its exit report is sent",
     [("        returncode = process.wait()\n        try:\n",
       "        returncode = process.wait()\n        with self.lock:\n            self.children.pop(ident, None)\n"
       "            self.reapers.pop(ident, None)\n        try:\n", 1)],
     [C + "test_shutdown_delivers_the_exit_report_of_a_helper_reaped_just_before_it"], BROKER),
    ("raw_released_by_number", "Broker handoff: a raw file that owns its descriptor is released by number (twice)",
     [("                    raw.close()                             # closes its descriptor, once\n",
       "                    os.close(raw.fileno())\n", 1)],
     [TRANSITION + "[handoff_wrapper_failure]"], BROKER),
    # Verification integrity: the isolated runner every S3 test uses (target: its module).
    ("runner_ignores_exit_status", "Runner: a pass frame followed by an abnormal end still passes (finding 2)",
     [("        clean = os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0\n", "        clean = True\n", 1)],
     [RUNNER_CASES + "[abnormal_exit]"], RUNNER_FILE),
    ("runner_drops_thread_exceptions", "Runner: uncaught helper-thread and unraisable exceptions are dropped (finding 2)",
     [("                if uncaught and outcome != \"failed\":\n", "                if False:\n", 1)],
     [RUNNER_CASES + "[thread_exception]", RUNNER_CASES + "[unraisable]"], RUNNER_FILE),
    ("runner_without_deadline", "Runner: a test process is waited for without a deadline",
     [("                if remaining <= 0 or not select.select([read], [], [], remaining)[0]:\n",
       "                if False:\n", 1),
      ("            status, in_time = (None, False) if expired else _wait_for_exit(pid, deadline)\n",
       "            status, in_time = (None, False) if expired else (os.waitpid(pid, 0)[1], True)\n", 1)],
     [RUNNER_CASES + "[deadline]"], RUNNER_FILE),
    ("runner_skip_before_clean_end", "Runner: a skip is honoured although the test process did not end cleanly",
     [("        if not clean:\n", "        if not clean and frame[\"outcome\"] != \"skipped\":\n", 1)],
     [RUNNER_CASES + "[skipped_abnormal_exit]"], RUNNER_FILE),
    ("runner_accepts_late_exit", "Runner completion: the child's termination is awaited without the deadline",
     [("            status, in_time = (None, False) if expired else _wait_for_exit(pid, deadline)\n",
       "            status, in_time = (None, False) if expired else (os.waitpid(pid, 0)[1], True)\n", 1)],
     [RUNNER_CASES + "[late_exit]"], RUNNER_FILE),
    ("runner_ignores_final_reporting_failure", "Runner completion: a failure during final reporting still exits 0",
     [("                if not unfinished and len(uncaught) == seen:\n                    status = 0\n",
       "                status = 0\n", 1)],
     [RUNNER_CASES + "[helper_failure_during_reporting]"], RUNNER_FILE),
    ("runner_late_observation_accepted", "Runner completion: an end observed after the deadline still counts",
     [("            return status, observed <= deadline\n", "            return status, True\n", 1)],
     [RUNNER_CASES + "[late_observation]"], RUNNER_FILE),
    ("runner_final_check_order", "Runner completion: exceptions compared before threads, and one settle pass trusted "
     "(both layers that catch a helper failing during the final check removed)",
     [("                unfinished = ledger.settle(before, 0.0)\n"
       "                if not unfinished and len(uncaught) == seen:\n",
       "                if len(uncaught) == seen and not ledger.settle(before, 0.0):\n", 1),
      ("            if len(self.started) == seen and not known() - pending:\n                return []\n",
       "            return []\n", 1)],
     [RUNNER_CASES + "[helper_failure_at_final_check]"], RUNNER_FILE),
    ("abandonment_unrestricted", "Runner completion: thread abandonment accepted from any caller",
     [("    if site not in ABANDONMENT_SITES:\n", "    if False:\n", 1)],
     [RUNNER_CASES + "[unauthorized_abandonment]"], RUNNER_FILE),
    ("runner_ignores_unfinished_helpers", "Runner completion: test-owned threads are not awaited before the result",
     [("                unfinished = ledger.settle(before, deadline - margin) if outcome != \"failed\" else []\n",
       "                unfinished = []\n", 1)],
     [RUNNER_CASES + "[unfinished_helper]"], RUNNER_FILE),
    ("final_check_single_snapshot", "Runner finalization: one pass is trusted though threads were started during it",
     [("            if len(self.started) == seen and not known() - pending:\n                return []\n",
       "            return []\n", 1)],
     [RUNNER_CASES + "[descendant_at_final_check]", RUNNER_CASES + "[descendant_at_final_check_skipped]"],
     RUNNER_FILE),
    ("ledger_admits_failed_starts", "Runner registration: a thread is recorded before its start (a refused start then "
     "stays in the ledger as unresolved work)",
     [("            real_start(thread, *args, **kwargs)                  # a failed start raises here: nothing recorded\n"
       "            started.append(thread)                               # recorded before its starter can finish\n",
       "            started.append(thread)\n            real_start(thread, *args, **kwargs)\n", 1)],
     [RUNNER_CASES + "[handled_start_failure]"], RUNNER_FILE),
    ("settle_ignores_starting_threads", "Runner completion: a thread still in startup without an identity is ignored",
     [("                    if t not in before and t is not current and t not in _ABANDONED}\n",
       "                    if t not in before and t is not current and t not in _ABANDONED and t.ident is not None}\n",
       1)],
     [RUNNER_CASES + "[start_before_identity]", RUNNER_CASES + "[start_before_identity_skipped]"], RUNNER_FILE),
    ("settle_joins_before_joinable", "Runner completion: a thread is joined before it is joinable (no startup wait)",
     [("            while not thread._started.is_set():\n", "            while False:\n", 1)],
     [RUNNER_CASES + "[identity_before_joinable]"], RUNNER_FILE),
    ("settle_keeps_refused_starts", "Runner completion: a refused start seen in a snapshot is held as unfinished work",
     [("                if thread not in self.started and thread not in threading.enumerate():\n"
       "                    return True                                  # refused: CPython removed the attempt; nothing ran\n",
       "", 1)],
     [RUNNER_CASES + "[refused_start_during_snapshot]"], RUNNER_FILE),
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


# S3 gate cases: (case, expected exit, exactly the checks that must fail).
GATE_CASES = [
    ("real_junit", 0, set()),
    ("missing_case", 1, {"every_case_passed", "no_missing_tests", "per_file_counts", "suite_tests_total"}),
    ("unexpected_case", 1, {"every_case_passed", "no_unexpected_tests", "per_file_counts", "suite_tests_total"}),
    ("skipped_case", 1, {"every_case_passed", "no_skips"}),
    ("errored_case", 1, {"every_case_passed", "no_errors"}),
    ("failed_case", 1, {"every_case_passed", "no_failures"}),
    ("duplicated_case", 1, {"no_duplicates", "no_missing_tests"}),
    ("inconsistent_suite_counts", 1, {"no_errors", "report_consistent"}),
    ("non_integer_suite_count", 1, {"report_consistent", "suite_tests_total"}),
    ("unreadable_report", 1, {"report_consistent", "suite_tests_total", "no_failures", "no_errors", "no_skips",
                              "every_case_passed", "no_missing_tests", "per_file_counts"}),
    ("changed_inventory", 1, {"expected_list_blob", "expected_list_pinned", "expected_list_size", "no_missing_tests"}),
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
    if len(s1) != 6 or len(set(s3)) != len(s3) or not s3:
        raise SystemExit("the pinned inventories are not as expected (six S1 isolation identities, unique S3 identities)")
    return s3 + s1


# ---------------------------------------------------------------- reports and their evaluation

def read_report(path: pathlib.Path) -> dict:
    """Every <testcase> of a JUnit file (in order, duplicates kept) with its outcome, plus the report's declared and
    observed counts and whether they agree: the shared reader of encryption_s3_junit.py."""
    return _junit.read(path)


def _identity_checks(run: dict, expected: set) -> dict:
    ids = [i for i, _ in run["report"]["cases"]]
    counts = collections.Counter(ids)
    return {"report_readable": run["report"]["readable"] and not run.get("timed_out"),
            "report_consistent": run["report"].get("consistent") is True,
            "no_missing_identities": expected <= set(ids), "no_unexpected_identities": set(ids) <= expected,
            "one_result_per_identity": all(n == 1 for n in counts.values())}


def _unsuccessful(outcomes) -> bool:
    return any("failure" in o or "error" in o for o in outcomes)


def evaluate_baseline(run: dict, expected: set) -> dict:
    outcomes = [o for _, o in run["report"]["cases"]]
    checks = _identity_checks(run, expected)
    checks.update(exit_zero=run["exit"] == 0, every_case_passed=bool(outcomes) and all(o == "passed" for o in outcomes),
                  status_matches_outcomes=(run["exit"] == 0) == (not _unsuccessful(outcomes)))
    return {"checks": checks, "accepted": all(checks.values())}


def evaluate_mutant(run: dict, expected: set, intended: list) -> dict:
    outcome = dict(run["report"]["cases"])
    outcomes = [o for _, o in run["report"]["cases"]]       # every result, duplicates included
    checks = _identity_checks(run, expected)
    checks.update(exit_one=run["exit"] == 1, intended_are_pinned=set(intended) <= expected,
                  status_matches_outcomes=(run["exit"] == 1) == _unsuccessful(outcomes),
                  no_skips=not any("skipped" in o for o in outcomes),
                  no_errors=not any("error" in o for o in outcomes),
                  intended_failed=all(outcome.get(t) == "failure" for t in intended))
    return {"checks": checks, "accepted": all(checks.values()),
            "intended_outcomes": {t: outcome.get(t, "absent") for t in intended}}


def evaluate_gate(exit_code, stdout: str, expected_exit: int, expected_failed: set) -> dict:
    try:
        report = json.loads(stdout)
        checks = report["checks"]
        readable = isinstance(checks, dict) and bool(checks) and all(isinstance(v, bool) for v in checks.values())
    except (ValueError, KeyError, TypeError):
        readable, checks = False, {}
    failed = sorted(k for k, v in checks.items() if v is False) if readable else []
    as_expected = readable and exit_code == expected_exit and set(failed) == expected_failed
    return {"exit": exit_code, "readable": readable, "failed_checks": failed,
            "expected_failed_checks": sorted(expected_failed), "as_expected": as_expected}


# ---------------------------------------------------------------- execution on disposable copies

class Runner:
    def __init__(self, work: pathlib.Path, python: str):
        self.work, self.python = work, python

    def tree(self, name: str) -> pathlib.Path:
        base = self.work / name
        candidate = base / "tree" / "candidate"
        shutil.copytree("candidate", candidate, ignore=shutil.ignore_patterns(*SKIP_DIRS))
        (base / "home").mkdir()
        return candidate

    def run(self, candidate: pathlib.Path) -> dict:
        """Run the pinned files in the job's isolated invocation; the copy is removed whatever happens."""
        base = candidate.parents[1]
        junit = base / "junit.xml"
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(base / "home"),
               "TMPDIR": str(base), "TMP": str(base), "TEMP": str(base),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        started = time.monotonic()
        try:
            try:
                proc = subprocess.run([self.python, "-I", "-B", "-m", "pytest", "-c", "/dev/null", "--rootdir=.",
                                       "--confcutdir=.", "-p", "no:cacheprovider", "-q", "-rfEs",
                                       f"--basetemp={base / 'pytest'}", f"--junitxml={junit}", *TEST_FILES],
                                      cwd=candidate, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT)
                exit_code, timed_out, stdout = proc.returncode, False, proc.stdout
            except subprocess.TimeoutExpired:
                exit_code, timed_out, stdout = None, True, ""
            report = read_report(junit)
            raw = junit.read_text(encoding="utf-8", errors="replace") if junit.is_file() else None
        finally:
            shutil.rmtree(base, ignore_errors=True)
        lines = stdout.strip().splitlines()
        summary = [line[:240] for line in lines if line.startswith(("FAILED ", "ERROR ", "SKIPPED "))][:60]
        return {"exit": exit_code, "timed_out": timed_out, "report": report, "seconds": round(time.monotonic() - started, 1),
                "last_line": lines[-1][:240] if lines else "", "summary": summary, "xml": raw}


def apply_edits(path: pathlib.Path, edits) -> str | None:
    text = path.read_text(encoding="utf-8")
    for old, new, count in edits:
        if text.count(old) != count:
            return f"replacement matched {text.count(old)} times, expected {count}: {old[:60]!r}"
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")
    return None


def sanitized(run: dict, keep_summary: bool) -> dict:
    cases = run["report"]["cases"]
    return {"exit": run["exit"], "timed_out": run["timed_out"], "seconds": run.get("seconds"),
            "report_problem": run["report"]["problem"],
            "results": len(cases), "outcomes": dict(collections.Counter(o for _, o in cases)),
            "failed": sorted(i for i, o in cases if o != "passed"), "last_line": run["last_line"],
            **({"summary": run["summary"]} if keep_summary else {})}


# ---------------------------------------------------------------- the S3 gate cases

class Gate:
    def __init__(self, work: pathlib.Path, junit: pathlib.Path, python: str):
        self.dir, self.junit, self.python = work / "gate", junit, python
        (self.dir / S3_GATE.parent).mkdir(parents=True)
        (self.dir / S3_INVENTORY.parent).mkdir(parents=True)
        shutil.copy2(S3_GATE, self.dir / S3_GATE)
        shutil.copy2(S3_JUNIT, self.dir / S3_JUNIT)
        shutil.copy2(S3_INVENTORY, self.dir / S3_INVENTORY)

    def call(self, path: pathlib.Path) -> tuple:
        try:
            proc = subprocess.run([self.python, "-I", "-B", str(S3_GATE), "junit", str(path.resolve())],
                                  cwd=self.dir, capture_output=True, text=True, timeout=120)
            return proc.returncode, proc.stdout
        except subprocess.TimeoutExpired:
            return None, ""

    def variant(self, name, edit) -> pathlib.Path:
        tree = ET.parse(self.junit)
        root = tree.getroot()
        edit(root if root.tag == "testsuite" else root.find("testsuite"))
        path = self.dir / f"{name}.xml"
        tree.write(path)
        return path

    def cases(self) -> list[dict]:
        """The real report first; the altered reports are only built and checked once it is genuinely accepted."""
        code, out = self.call(self.junit)
        real = {"case": "real_junit", **evaluate_gate(code, out, *GATE_CASES[0][1:])}
        if not real["as_expected"]:
            return [real]

        def drop_first(s):
            s.remove(s.find("testcase"))
            s.set("tests", str(int(s.get("tests")) - 1))

        def add_case(s):
            s.append(ET.Element("testcase", classname="tests.test_epoch_authority_tickets", name="test_unexpected"))
            s.set("tests", str(int(s.get("tests")) + 1))

        def mark_first(tag, counter):
            def edit(s):
                ET.SubElement(s.find("testcase"), tag, message=f"control {tag}")
                s.set(counter, str(int(s.get(counter, "0")) + 1))
            return edit

        def duplicate_first(s):
            s.append(copy.deepcopy(s.find("testcase")))
            s.remove(s.findall("testcase")[1])

        def contradict_errors(s):                         # the independently found case: a count no testcase shows
            s.set("errors", str(int(s.get("errors")) + 1))

        def non_integer_tests(s):
            s.set("tests", "many")

        unreadable = self.dir / "unreadable.xml"
        unreadable.write_text("<testsuites><testsuite", encoding="utf-8")
        files = {"missing_case": self.variant("missing", drop_first),
                 "unexpected_case": self.variant("added", add_case),
                 "skipped_case": self.variant("skipped", mark_first("skipped", "skipped")),
                 "errored_case": self.variant("errored", mark_first("error", "errors")),
                 "failed_case": self.variant("failed", mark_first("failure", "failures")),
                 "duplicated_case": self.variant("duplicated", duplicate_first),
                 "inconsistent_suite_counts": self.variant("inconsistent", contradict_errors),
                 "non_integer_suite_count": self.variant("non-integer", non_integer_tests),
                 "unreadable_report": unreadable}
        results = [real]
        for case, expected_exit, expected_failed in GATE_CASES[1:]:
            if case == "changed_inventory":
                inventory = self.dir / S3_INVENTORY
                original = inventory.read_bytes()
                inventory.write_bytes(original + b"tests.test_epoch_authority_tickets::test_added\n")
                code, out = self.call(self.junit)
                inventory.write_bytes(original)
            else:
                code, out = self.call(files[case])
            results.append({"case": case, **evaluate_gate(code, out, expected_exit, expected_failed)})
        return results


# ---------------------------------------------------------------- integrity controls of this runner

def integrity_controls(runner: Runner, expected: set, baseline: dict, problem_reports: dict) -> list[dict]:
    """Each control states whether this runner's evaluation must accept or reject it; every one must behave so."""
    out = []

    def control(cid, kind, must, observed_accepted, detail=None):
        observed = "accepted" if observed_accepted else "rejected"
        out.append({"id": cid, "kind": kind, "must_be": must, "observed": observed, "as_expected": observed == must,
                    **({"detail": detail} if detail else {})})

    def replace_once(path, old, new):
        text = path.read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise SystemExit(f"integrity control fixture does not match: {old[:60]!r}")
        path.write_text(text.replace(old, new), encoding="utf-8")

    # Executed for real on disposable copies.
    case = runner.tree("integrity-baseline-skip")
    replace_once(case / "tests/test_epoch_authority_tickets.py", "def test_the_production_cap_is_two_to_the_32():\n",
                 "def test_the_production_cap_is_two_to_the_32():\n    pytest.skip(\"integrity control: pinned skip\")\n")
    run = runner.run(case)
    verdict = evaluate_baseline(run, expected)
    control("baseline_with_pinned_skip", "executed", "rejected", verdict["accepted"], verdict["checks"])

    case = runner.tree("integrity-mutant-setup-error")
    replace_once(case / "tests/test_epoch_authority_tickets.py", "def test_tickets_never_expose_their_key():\n",
                 "@pytest.fixture\ndef planted_setup_error():\n    raise RuntimeError(\"integrity control: setup error\")\n\n\n"
                 "def test_tickets_never_expose_their_key(planted_setup_error):\n")
    _, _, edits, intended = next(m for m in MECHANISMS if m[0] == "count_not_consumed")
    if apply_edits(case / "kalillac_epoch_authority/__init__.py", edits) is not None:
        raise SystemExit("integrity control mutation does not apply")
    run = runner.run(case)
    verdict = evaluate_mutant(run, expected, intended)
    control("mutant_with_pinned_setup_error", "executed", "rejected", verdict["accepted"], verdict["checks"])

    # Synthetic reports derived from the genuine baseline report (the evaluation code is the same).
    cases = baseline["report"]["cases"]

    def with_cases(new_cases, exit_code):
        # In-memory reports whose metadata agrees with their cases; the metadata itself is exercised below on files.
        return {"exit": exit_code, "timed_out": False,
                "report": {"readable": True, "problem": None, "cases": new_cases, "consistent": True}}

    control("baseline_genuine", "synthetic", "accepted", evaluate_baseline(with_cases(cases, 0), expected)["accepted"])
    control("baseline_duplicate_identity", "synthetic", "rejected",
            evaluate_baseline(with_cases(cases + [cases[0]], 0), expected)["accepted"])
    control("baseline_unexpected_identity", "synthetic", "rejected",
            evaluate_baseline(with_cases(cases + [[T + "test_not_pinned", "passed"]], 0), expected)["accepted"])
    control("baseline_missing_identity", "synthetic", "rejected",
            evaluate_baseline(with_cases(cases[1:], 0), expected)["accepted"])
    control("baseline_errored_case", "synthetic", "rejected",
            evaluate_baseline(with_cases([[cases[0][0], "error"]] + cases[1:], 1), expected)["accepted"])
    control("baseline_nonzero_exit", "synthetic", "rejected",
            evaluate_baseline(with_cases(cases, 1), expected)["accepted"])
    control("baseline_timed_out", "synthetic", "rejected",
            evaluate_baseline({**with_cases(cases, None), "timed_out": True}, expected)["accepted"])
    for problem_name, report in (("report_missing", problem_reports["missing"]),
                                 ("report_unreadable", problem_reports["unreadable"]),
                                 ("report_without_cases", problem_reports["empty"])):
        control(f"baseline_{problem_name}", "synthetic", "rejected",
                evaluate_baseline({"exit": 0, "timed_out": False, "report": report}, expected)["accepted"],
                {"problem": report["problem"]})
        control(f"mutant_{problem_name}", "synthetic", "rejected",
                evaluate_mutant({"exit": 1, "timed_out": False, "report": report}, expected, [cases[0][0]])["accepted"])

    target = cases[0][0]
    failing = [[i, "failure" if i == target else o] for i, o in cases]
    control("mutant_genuine", "synthetic", "accepted", evaluate_mutant(with_cases(failing, 1), expected, [target])["accepted"])
    control("mutant_duplicate_identity", "synthetic", "rejected",
            evaluate_mutant(with_cases(failing + [failing[1]], 1), expected, [target])["accepted"])
    control("mutant_unexpected_identity", "synthetic", "rejected",
            evaluate_mutant(with_cases(failing + [[T + "test_not_pinned", "passed"]], 1), expected, [target])["accepted"])
    control("mutant_missing_identity", "synthetic", "rejected",
            evaluate_mutant(with_cases(failing[:-1], 1), expected, [target])["accepted"])
    control("mutant_skip_elsewhere", "synthetic", "rejected",
            evaluate_mutant(with_cases(failing[:-1] + [[failing[-1][0], "skipped"]], 1), expected, [target])["accepted"])
    control("mutant_intended_errored_not_failed", "synthetic", "rejected",
            evaluate_mutant(with_cases([[i, "error" if i == target else o] for i, o in cases], 1), expected,
                            [target])["accepted"])
    control("mutant_intended_passed", "synthetic", "rejected",
            evaluate_mutant(with_cases(cases, 1), expected, [target])["accepted"])
    control("mutant_exit_zero", "synthetic", "rejected", evaluate_mutant(with_cases(failing, 0), expected, [target])["accepted"])
    control("mutant_intended_not_pinned", "synthetic", "rejected",
            evaluate_mutant(with_cases(failing, 1), expected, [target, T + "test_not_pinned"])["accepted"])

    expected_skip = {"every_case_passed", "no_skips"}
    good = json.dumps({"checks": {"every_case_passed": False, "no_skips": False, "no_failures": True}})
    control("gate_genuine", "synthetic", "accepted", evaluate_gate(1, good, 1, expected_skip)["as_expected"])
    control("gate_unreadable_output", "synthetic", "rejected",
            evaluate_gate(1, "not the gate's JSON", 1, expected_skip)["as_expected"])
    control("gate_unrelated_failed_check", "synthetic", "rejected", evaluate_gate(
        1, json.dumps({"checks": {"every_case_passed": False, "no_failures": False, "no_skips": True}}), 1,
        expected_skip)["as_expected"])
    control("gate_intended_plus_unrelated", "synthetic", "rejected", evaluate_gate(
        1, json.dumps({"checks": {"every_case_passed": False, "no_skips": False, "no_failures": False}}), 1,
        expected_skip)["as_expected"])
    control("gate_wrong_exit", "synthetic", "rejected", evaluate_gate(0, good, 1, expected_skip)["as_expected"])
    control("gate_no_result", "synthetic", "rejected", evaluate_gate(None, "", 1, expected_skip)["as_expected"])
    out.extend(_consistency_controls(runner, expected, baseline))
    return out


def _consistency_controls(runner: Runner, expected: set, baseline: dict) -> list[dict]:
    """Report metadata against its own testcases: documents derived from the genuine baseline XML and read with the
    shared reader, so suite totals, nested suites, a root total and malformed counts are all exercised for real."""
    raw = baseline.get("xml")
    if not raw:
        raise SystemExit("the genuine baseline report text is unavailable for the consistency controls")
    scratch = runner.work / "integrity-consistency"
    scratch.mkdir()
    out = []

    def suite(root):
        return root if root.tag == "testsuite" else root.find("testsuite")

    def document(name, *edits):
        root = ET.fromstring(raw)
        for edit in edits:
            edit(root)
        path = scratch / f"{name}.xml"
        path.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
        return read_report(path)

    def bump(attr, delta=1):
        def edit(root):
            suite(root).set(attr, str(int(suite(root).get(attr)) + delta))
        return edit

    def put(attr, value):
        def edit(root):
            suite(root).set(attr, value)
        return edit

    def drop(attr):
        def edit(root):
            del suite(root).attrib[attr]
        return edit

    def root_totals(errors):
        def edit(root):                                  # a <testsuites> total over all cases (all of them pass)
            root.set("tests", str(len(list(root.iter("testcase")))))
            root.set("failures", "0")
            root.set("errors", str(errors))
            root.set("skipped", "0")
        return edit

    def second_suite(errors):
        # Split the cases over two suites with correct counts, then let the second claim `errors` errors.
        def edit(root):
            first = suite(root)
            cases = first.findall("testcase")
            moved = cases[len(cases) // 2:]
            second = ET.SubElement(root, "testsuite", name="pytest-second", tests=str(len(moved)), failures="0",
                                   errors=str(errors), skipped="0")
            for case in moved:
                first.remove(case)
                second.append(case)
            first.set("tests", str(len(cases) - len(moved)))
        return edit

    def fail_first(count_it):
        def edit(root):
            ET.SubElement(suite(root).find("testcase"), "failure", message="control failure")
            if count_it:
                suite(root).set("failures", str(int(suite(root).get("failures")) + 1))
        return edit

    def control(cid, must, verdict):
        observed = "accepted" if verdict["accepted"] else "rejected"
        out.append({"id": cid, "kind": "synthetic-report", "must_be": must, "observed": observed,
                    "as_expected": observed == must,
                    "detail": sorted(k for k, v in verdict["checks"].items() if not v)})

    def baseline_run(report):
        return {"exit": 0, "timed_out": False, "report": report}

    first = suite(ET.fromstring(raw)).find("testcase")
    target = [f"{first.get('classname')}::{first.get('name')}"]
    try:
        control("report_genuine_xml", "accepted", evaluate_baseline(baseline_run(document("genuine")), expected))
        for cid, edits in (("suite_errors_without_error_case", [bump("errors")]),
                           ("suite_failures_without_failure_case", [bump("failures")]),
                           ("suite_skipped_without_skipped_case", [bump("skipped")]),
                           ("suite_tests_understated", [bump("tests", -1)]),
                           ("suite_tests_overstated", [bump("tests", 1)]),
                           ("root_total_contradicts_cases", [root_totals(1)]),
                           ("second_suite_contradicts_its_cases", [second_suite(1)]),
                           ("non_integer_count", [put("tests", "many")]),
                           ("count_attribute_missing", [drop("skipped")])):
            control(f"baseline_{cid}", "rejected", evaluate_baseline(baseline_run(document(cid, *edits)), expected))
        control("baseline_consistent_root_total_and_two_suites", "accepted", evaluate_baseline(
            baseline_run(document("two-suites", second_suite(0), root_totals(0))), expected))
        mutant = {"exit": 1, "timed_out": False}
        control("mutant_consistent_xml", "accepted",
                evaluate_mutant({**mutant, "report": document("m-ok", fail_first(True))}, expected, target))
        control("mutant_failure_not_counted_by_suite", "rejected",
                evaluate_mutant({**mutant, "report": document("m-uncounted", fail_first(False))}, expected, target))
        control("mutant_suite_errors_without_error_case", "rejected", evaluate_mutant(
            {**mutant, "report": document("m-errors", fail_first(True), bump("errors"))}, expected, target))
        control("mutant_exit_two_with_failures", "rejected",
                evaluate_mutant({"exit": 2, "timed_out": False, "report": document("m-exit2", fail_first(True))},
                                expected, target))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return out


def unreadable_reports(work: pathlib.Path) -> dict:
    scratch = work / "integrity-reports"
    scratch.mkdir()
    try:
        (scratch / "garbage.xml").write_text("<testsuites><testsuite", encoding="utf-8")
        (scratch / "empty.xml").write_text("<testsuites><testsuite tests=\"0\"/></testsuites>", encoding="utf-8")
        return {"missing": read_report(scratch / "absent.xml"), "unreadable": read_report(scratch / "garbage.xml"),
                "empty": read_report(scratch / "empty.xml")}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------- main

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
    report = {"python": args.python, "controls": []}
    try:
        report.update(_matrix(work, args, report))
    except (Exception, SystemExit) as error:              # the evidence so far is kept and the job fails
        report["error"] = f"{type(error).__name__}: {error}"[:500]
        report["passed"] = False
    finally:
        for child in list(work.iterdir()):
            shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink()
    report["work_emptied"] = not any(work.iterdir())
    text = json.dumps(report, indent=1, sort_keys=True)
    if args.report:
        pathlib.Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(json.dumps(report.get("summary", {}), sort_keys=True))
    for c in report["controls"]:
        print(("DETECTED  " if c["detected"] else "UNDETECTED"), c["id"], "::", c.get("last_line") or c.get("not_applicable"))
    for g in report.get("gate", []):
        print("gate", g["case"], g["exit"], "as expected" if g["as_expected"] else "NOT AS EXPECTED", g["failed_checks"])
    for i in report.get("integrity", []):
        print("integrity", i["id"], i["observed"], "as expected" if i["as_expected"] else "NOT AS EXPECTED")
    return 0 if report.get("passed") and report["work_emptied"] else 1


def _matrix(work: pathlib.Path, args, report: dict) -> dict:
    expected = set(expected_identities())
    foundation = foundation_name()
    gate = Gate(work, pathlib.Path(args.junit), args.python)
    result = {}
    # Precondition: the job's own S3 report must be genuinely accepted by its gate before anything else runs.
    real = gate.cases()
    result["gate"] = real
    if not real[0]["as_expected"]:
        result["summary"] = {"precondition": "the S3 gate did not accept the job's report; no control was run"}
        result["passed"] = False
        return result

    runner = Runner(work, args.python)
    baseline_run = runner.run(runner.tree("unmutated"))
    verdict = evaluate_baseline(baseline_run, expected)
    result["unmutated"] = {**sanitized(baseline_run, not verdict["accepted"]), **verdict}
    if not verdict["accepted"]:
        result["summary"] = {"precondition": "the unmutated copy did not pass the exact pinned inventory"}
        result["passed"] = False
        return result
    result["integrity"] = integrity_controls(runner, expected, baseline_run, unreadable_reports(work))

    def judged(cid, kind, weakens, intended, problem, run):
        verdict = evaluate_mutant(run, expected, intended) if problem is None else {"accepted": False, "checks": {}}
        detected = problem is None and verdict["accepted"]
        entry = {"id": cid, "kind": kind, "weakens": weakens, "intended": intended, "not_applicable": problem,
                 "detected": detected, **({**sanitized(run, not detected), **verdict} if run else {})}
        report["controls"].append(entry)

    for cid, weakens, edits, intended, *target in MECHANISMS:
        candidate = runner.tree(cid)
        problem = apply_edits(candidate / (target[0] if target else "kalillac_epoch_authority/__init__.py"), edits)
        if problem is None:
            judged(cid, "mechanism", weakens, intended, None, runner.run(candidate))
        else:
            shutil.rmtree(candidate.parents[1], ignore_errors=True)
            judged(cid, "mechanism", weakens, intended, problem, None)
    for cid, weakens, files, edits, intended in guards(foundation):
        candidate = runner.tree(cid)
        problem = None
        for rel, content in files:
            (candidate / rel).parent.mkdir(parents=True, exist_ok=True)
            (candidate / rel).write_text(content, encoding="utf-8")
        for rel, old, new in edits:
            problem = problem or apply_edits(candidate / rel, [(old, new, 1)])
        if problem is None:
            judged(cid, "guard", weakens, intended, None, runner.run(candidate))
        else:
            shutil.rmtree(candidate.parents[1], ignore_errors=True)
            judged(cid, "guard", weakens, intended, problem, None)

    undetected = [c["id"] for c in report["controls"] if not c["detected"]]
    integrity_failures = [i["id"] for i in result["integrity"] if not i["as_expected"]]
    gate_failures = [g["case"] for g in real if not g["as_expected"]]
    result["summary"] = {
        "unmutated_accepted": True, "unmutated_results": len(baseline_run["report"]["cases"]),
        "controls": len(report["controls"]), "mechanism": len(MECHANISMS),
        "guard": len(report["controls"]) - len(MECHANISMS),
        "detected": len(report["controls"]) - len(undetected), "undetected": undetected,
        "gate_cases": len(real), "gate_as_expected": len(real) - len(gate_failures), "gate_failures": gate_failures,
        "integrity_controls": len(result["integrity"]), "integrity_as_expected": len(result["integrity"]) - len(integrity_failures),
        "integrity_failures": integrity_failures}
    result["passed"] = (not undetected and not gate_failures and not integrity_failures
                        and len(real) == len(GATE_CASES) and len(report["controls"]) == len(MECHANISMS) + 8)
    return result


if __name__ == "__main__":
    sys.exit(main())
