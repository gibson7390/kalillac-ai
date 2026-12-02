"""Stage-S4 negative controls: every S4 protection named below is shown to be load-bearing by a test that fails for it.

    python -I -B .github/scripts/encryption_s4_controls.py --work DIR [--python PY] [--report OUT] [--only NAME ...]

Run from the repository root. Standard library only. DIR must not exist, or be an empty directory, outside the
checkout; it is created private (0700). Every execution works on a disposable copy of candidate/ and of the S4 oracle
under DIR, removed after each run and at the end, whatever happens; the checkout is never written.

* Each selection (a fixed list of S4 test node ids) first runs unmutated. Its run must satisfy the oracle's
  baseline rule (encryption_s4_ci.baseline_ok: valid report, exit 0, exactly the selection's identities, all passed).
  The selection's identities are the ones the unmutated report holds; they must be exactly the declared selection.
* Each control applies exact source replacements, each counted (a replacement whose text does not occur exactly the
  declared number of times fails the control: a control can only be changed by a reviewed change to this file).
* A control is DETECTED only under the oracle's attribution rule (encryption_s4_ci.attribute): valid report, exit
  code 1, exactly the baseline identities, every non-intended identity passed, and every intended identity with its
  declared outcome and its declared marker in that failure's own text. Anything else is not detection.
* Selections on PostgreSQL run under tools/run_with_disposable_postgres.py inside the copy: a fresh disposable cluster
  per run, created and removed by that harness (its cleanup refuses anything it did not create).

Prints a sanitized JSON summary (control names, checks, declared and observed outcomes of the intended identities, the
identities that did not pass, never a failure message or captured output) and writes it with --report. Exits 0 only if
every selected baseline holds and every selected control is detected; 1 otherwise; 2 for a usage error.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[2]
ORACLE = pathlib.Path(__file__).resolve().with_name("encryption_s4_ci.py")
_SPEC = importlib.util.spec_from_file_location("encryption_s4_ci", ORACLE)
ci = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci)

SKIP_DIRS = {"node_modules", ".venv", "__pycache__", ".git", "dist", ".pytest_cache"}
RUN_TIMEOUT = 1500
MARKER_FILE = ".kalillac-s4-controls-run"
# --tb=line: a failure's report text is only its own crash (message and failing line). With pytest's long traceback the
# text would hold the test's source up to the failure, so a marker written earlier in the test would wrongly match.
PYTEST = ["-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=line", "-o", "junit_logging=no",
          "-o", "junit_log_passing_tests=false"]

# --- the selections ---------------------------------------------------------------------------------------------------
# name -> (needs PostgreSQL, [node ids relative to candidate/]). Identities are "tests.<module>::<name>".

KP = "tests/test_account_keys_postgres.py::"
KS = "tests/test_account_keys_service_postgres.py::"
KC = "tests/test_account_keys_catalog_postgres.py::"
KT = "tests/test_account_keys_transactions_postgres.py::"
DO = "tests/test_account_deletion_outcomes_postgres.py::"
KU = "tests/test_account_keys_unit.py::"
KR = "tests/test_account_keys_readiness.py::"
CI = "tests/test_encryption_s4_ci.py::"
VS = "tests/test_v1_schema.py::"

SELECTIONS = {
    "deletion": (True, [
        DO + "test_a_lost_commit_acknowledgement_is_answered_unknown_and_resolved_by_the_same_request[before]",
        DO + "test_a_lost_commit_acknowledgement_is_answered_unknown_and_resolved_by_the_same_request[after]",
        DO + "test_the_five_answers_through_http",
        DO + "test_who_may_ask_for_the_status",
        DO + "test_the_status_writes_nothing_and_admits_nothing",
    ]),
    "gate": (True, [
        KP + "test_an_admission_waits_at_the_gate_holding_no_lower_class_lock[current-session]",
        KP + "test_an_admitted_request_below_the_gate_makes_a_closure_wait[current-session]",
        KP + "test_an_admission_waits_at_the_gate_holding_no_lower_class_lock[sign-in]",
    ]),
    "transactions": (True, [
        KT + "test_committed_rollback_refusal_and_unknown_are_told_apart",
        KT + "test_nothing_is_sent_after_a_cancellation_or_the_deadline",
    ]),
    "keys": (True, [
        KS + "test_the_first_key_is_wrapped_under_a_ticket_and_read_back_authenticated",
        KS + "test_every_use_asks_the_database_so_a_cached_key_never_outlives_its_authority",
        KS + "test_every_path_to_an_existing_key_decides_the_lifecycle_and_a_refusal_evicts",
        KS + "test_the_backfill_never_moves_past_unfinished_work_and_binds_its_checkpoint",
        KS + "test_one_deadline_and_cancellation_govern_every_admission",
    ]),
    "first-key": (True, [
        KP + "test_concurrent_callers_converge_on_one_key",
        KP + "test_the_first_key_is_created_once_and_every_refusal_writes_nothing",
        KP + "test_every_branch_of_the_first_key_decides_the_account_lifecycle",
    ]),
    "generation": (True, [
        KP + "test_a_switch_commits_with_its_audit_record_or_not_at_all",
        KP + "test_the_switch_is_a_compare_and_set_and_stale_callers_are_refused",
        KP + "test_concurrent_switches_have_exactly_one_winner",
    ]),
    "catalog": (True, [
        KC + "test_startup_accepts_the_canonical_catalog_as_the_runtime_login",
        KC + "test_startup_refuses_each_misconfiguration_and_starts_again_once_reverted[public-execute]",
        KC + "test_startup_refuses_each_misconfiguration_and_starts_again_once_reverted[function-owner]",
        KC + "test_startup_refuses_a_session_that_is_not_the_runtime_login",
    ]),
    "static": (False, [
        KU + "test_the_cache_is_bounded_bound_to_the_stored_wrap_and_forgets_idle_or_evicted_keys",
        KU + "test_outcomes_are_classified_by_evidence_never_by_message",
        KR + "test_readiness_needs_the_launchers_installation_in_this_process_and_an_established_boundary",
        KR + "test_a_server_without_the_lifespan_answers_every_request_503",
        CI + "test_codex_false_successes_are_rejected",
        CI + "test_every_other_way_a_run_can_be_wrong_is_rejected",
        CI + "test_malformed_reports_are_invalid_never_a_pass",
        CI + "test_a_genuine_detection_and_a_clean_baseline_are_accepted",
    ]),
    "v1-schema": (False, [
        VS + "test_database_failure_writes_only_the_fixed_diagnostic[55P03-55P03]",
        VS + "test_reported_failure_keeps_the_exact_unavailable_response[me]",
    ]),
}

# --- the controls -----------------------------------------------------------------------------------------------------
# Each: finding, selection, [(file relative to the copy root, old, new, count)], {node id: (outcome, marker)}.
# Files under candidate/ are relative to the copy's root, like the oracle at .github/scripts/encryption_s4_ci.py.

C = "candidate/"
CONTROLS = {}


def control(name, finding, selection, replacements, intended):
    assert name not in CONTROLS
    CONTROLS[name] = {"finding": finding, "selection": selection, "replacements": replacements,
                      "intended": intended}



V1S = C + "kalillac_accounts/v1_security.py"
ROUTER = C + "kalillac_accounts/router.py"
OWNED = C + "kalillac_keys/owned.py"
SERVICE = C + "kalillac_keys/service.py"
RUNTIME = C + "kalillac_keys/runtime.py"
SCHEMA = C + "kalillac_keys/schema.py"
M30 = C + "migrations/versions/0030_service_gate_and_key_state.py"
M31 = C + "migrations/versions/0031_v1_service_gate_admission.py"
BACKFILL = C + "tools/provision_account_keys.py"
REGISTER = C + "tools/provision_content_keys.py"
ORACLE_COPY = ".github/scripts/encryption_s4_ci.py"

# F1: deletion outcomes, durable identity, restricted status authority, session fencing.
control("f1-request-identity-random", "F1", "deletion",
        [(ROUTER, '"operation_id": deletion_request_id(identity.session_id) if deleting else uuid.uuid4(),',
          '"operation_id": uuid.uuid4(),', 1)],
        {DO + "test_the_five_answers_through_http": ("failed", "S4-STABLE-IDENTITY-RECORDED")})
control("f1-earlier-request-answered-as-this-one", "F1", "deletion",
        [(ROUTER, 'content = {"ok": True, "deletion": "pending" if status.this_session_requested else "already_pending",',
          'content = {"ok": True, "deletion": "pending",', 1)],
        {DO + "test_the_five_answers_through_http": ("failed", "S4-ANSWER-ALREADY-PENDING")})
# The status authority's session fencing (kalillac.v1_deletion_status) is SQL pinned by digest at three layers (the
# migration, the V1 classifier, the key catalog): any change to it refuses the authority before a test runs, which the
# attribution rule rightly does not count as detection. Its behaviour is asserted by test_who_may_ask_for_the_status.

# F2: the shared gate at admission; authoritative outcome classes.
control("f2-current-session-ungated", "F2", "gate",
        [(V1S, '        session.execute(text("SELECT kalillac.service_gate_shared()"))\n',
          '        pass\n', 1)],
        {KP + "test_an_admission_waits_at_the_gate_holding_no_lower_class_lock[current-session]":
         ("failed", "service_gate_shared never waited for a lock"),
         KP + "test_an_admitted_request_below_the_gate_makes_a_closure_wait[current-session]":
         ("failed", "DID NOT RAISE")})
control("f2-unknown-commit-reported-as-rollback", "F2", "transactions",
        [(OWNED, '    except UnknownCommit:\n        raise KeyOutcomeUnknown("commit_unknown") from None\n',
          '    except UnknownCommit:\n        raise KeyUnavailable("rolled_back", retryable=True) from None\n', 1)],
        {KT + "test_committed_rollback_refusal_and_unknown_are_told_apart": ("failed", "S4-OWNED-UNKNOWN-CLASS KeyUnavailable:rolled_back")})

control("f2-provisioning-takes-a-fresh-deadline", "F2", "keys",
        [(SERVICE, "        outcome, state, row = self._run(provision, deadline=deadline, cancelled=cancelled)",
          "        outcome, state, row = self._run(provision, deadline=None, cancelled=cancelled)", 1)],
        {KS + "test_one_deadline_and_cancellation_govern_every_admission": ("failed", "S4-NO-LATE-COMMIT")})

# F3: lifecycle revalidation, authenticated readback, cache invalidation, recoverable checkpoints.
control("f3-cache-ignores-stored-wrap", "F3", "static",
        [(SERVICE, "            if bound != binding or self._clock() - used > CACHE_IDLE_SECONDS:",
          "            if self._clock() - used > CACHE_IDLE_SECONDS:", 1)],
        {KU + "test_the_cache_is_bounded_bound_to_the_stored_wrap_and_forgets_idle_or_evicted_keys":
         ("failed", "S4-CACHE-BOUND-TO-WRAP")})
control("f3-refusal-keeps-cached-key", "F3", "keys",
        [(SERVICE, "        if outcome in POLICY_REFUSALS:\n            self._cache.evict(user_id)\n"
                   "            raise KeyUnavailable(outcome)\n        return outcome, state, row\n",
          "        if outcome in POLICY_REFUSALS:\n            raise KeyUnavailable(outcome)\n"
          "        return outcome, state, row\n", 1)],
        {KS + "test_every_path_to_an_existing_key_decides_the_lifecycle_and_a_refusal_evicts":
         ("failed", "S4-REFUSAL-EVICTS")})
control("f3-checkpoint-not-bound-to-target", "F3", "keys",
        [(BACKFILL, '    if document["target"] != target:\n        raise Refused("checkpoint_target_mismatch")\n',
          '    pass\n', 1)],
        {KS + "test_the_backfill_never_moves_past_unfinished_work_and_binds_its_checkpoint":
         ("failed", "S4-CHECKPOINT-TARGET")})

# F4: fail-closed readiness; target verification before any write.
control("f4-readiness-ignores-process-and-topology", "F4", "static",
        [(RUNTIME, "    if pid != os.getpid() or topology != LAUNCHER_TOPOLOGY or process is None:",
          "    if process is None:", 1)],
        {KR + "test_readiness_needs_the_launchers_installation_in_this_process_and_an_established_boundary":
         ("failed", "S4-READY-NEEDS-LAUNCHER")})

# F5: exact catalog, session identity.
control("f5-session-identity-unchecked", "F5", "catalog",
        [(SCHEMA, "        if login is not None:\n            _identity(session, login, roles)\n",
          "        pass\n", 1)],
        {KC + "test_startup_refuses_a_session_that_is_not_the_runtime_login": ("failed", "S4-SESSION-IDENTITY")})

# F6: the oracle itself.
control("f6-oracle-accepts-any-exit-code", "F6", "static",
        [(ORACLE_COPY, '        "exit_code_one": exit_code == 1,', '        "exit_code_one": True,', 1)],
        {CI + "test_every_other_way_a_run_can_be_wrong_is_rejected": ("failed", "S4-ORACLE-EXIT")})
control("f6-oracle-ignores-missing-identities", "F6", "static",
        [(ORACLE_COPY, '        "identities_exactly_baseline": seen == baseline and not duplicates and len(report["cases"]) '
                       '== len(baseline),',
          '        "identities_exactly_baseline": True,', 1)],
        {CI + "test_every_other_way_a_run_can_be_wrong_is_rejected": ("failed", "test_unexpected")})

# F7: the generation transition and its audit commit together.
control("f7-switch-without-audit", "F7", "generation",
        [(M30, " GET DIAGNOSTICS v_rows = ROW_COUNT;\n IF v_rows <> 1 THEN\n"
               "  RAISE EXCEPTION USING ERRCODE = 'KL054', MESSAGE = 'KL054';\n END IF;\n",
          "", 1)],
        {KP + "test_a_switch_commits_with_its_audit_record_or_not_at_all": ("failed", "S4-SWITCH-NEEDS-ROTATION")})
control("f7-audit-generation-not-bound", "F7", "generation",
        [(M30, "      AND s.write_dek_version = NEW.to_version AND s.key_state_generation = NEW.switched_generation) THEN",
          "      AND s.write_dek_version = NEW.to_version) THEN", 1)],
        {KP + "test_a_switch_commits_with_its_audit_record_or_not_at_all": ("failed", "S4-FORGED-GENERATION")})

# --- disposable copies ------------------------------------------------------------------------------------------------

def _identity(node: str) -> str:
    path, name = node.split("::", 1)
    return "tests." + pathlib.PurePosixPath(path).stem + "::" + name


def _module(node: str) -> str:
    return _identity(node).split("::", 1)[0]


def _private_new_dir(path: pathlib.Path) -> None:
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)


def _prepare_work(work: pathlib.Path) -> pathlib.Path:
    """Checked before anything is created: the place must be outside the checkout and not a root."""
    work = pathlib.Path(os.path.abspath(work))
    intended = pathlib.Path(os.path.realpath(work.parent)) / work.name
    if (intended == REPO or REPO in intended.parents or intended in REPO.parents
            or str(intended) in ("/", "/tmp") or not work.name):
        raise SystemExit("--work must be outside the checkout and not a root")
    if os.path.lexists(work):
        if work.is_symlink() or not work.is_dir() or any(work.iterdir()):
            raise SystemExit("--work must not exist or be an empty, real directory")
    else:
        _private_new_dir(work)
    real = pathlib.Path(os.path.realpath(work))
    if real != intended or os.lstat(real).st_uid != os.getuid() or stat.S_IMODE(os.lstat(real).st_mode) & 0o077:
        raise SystemExit("--work must be owned by this user and private")
    return real


def _copy_tree(source: pathlib.Path, destination: pathlib.Path) -> None:
    def ignore(directory, names):
        return {n for n in names if n in SKIP_DIRS or n.endswith(".pyc")}
    shutil.copytree(source, destination, symlinks=True, ignore=ignore)


def _new_run(work: pathlib.Path, label: str) -> pathlib.Path:
    run = work / label
    _private_new_dir(run)
    (run / MARKER_FILE).write_text(label, encoding="utf-8")
    _copy_tree(REPO / "candidate", run / "candidate")
    (run / ".github" / "scripts").mkdir(parents=True)
    shutil.copy2(ORACLE, run / ".github" / "scripts" / "encryption_s4_ci.py")
    return run


def _remove_run(work: pathlib.Path, run: pathlib.Path) -> None:
    """Remove a run directory only if it is a direct, marked, private child of the work directory."""
    marker = run / MARKER_FILE
    if (run.parent != work or run.is_symlink() or os.path.ismount(run) or marker.is_symlink()
            or not marker.is_file()):
        raise RuntimeError("refusing to remove a directory this runner did not create")
    if marker.read_text(encoding="utf-8") != run.name:
        raise RuntimeError("refusing to remove a directory whose marker does not match")
    shutil.rmtree(run)


def _apply(run: pathlib.Path, replacements) -> list[str]:
    problems = []
    for relative, old, new, count in replacements:
        path = run / relative
        text = path.read_text(encoding="utf-8")
        found = text.count(old)
        if found != count:
            problems.append(f"{relative}: replacement expected {count}, found {found}")
            continue
        path.write_text(text.replace(old, new), encoding="utf-8")
    return problems


def _execute(run: pathlib.Path, selection: str, python: str) -> tuple[dict, int, float]:
    postgres, nodes = SELECTIONS[selection]
    junit = run / "report.xml"
    command = [python, *PYTEST, *nodes, f"--junitxml={junit}"]
    if postgres:
        command = [python, "-B", "tools/run_with_disposable_postgres.py", "--", *command]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if postgres:
        env["KALILLAC_REGISTRATION_REQUIRE_POSTGRES"] = "true"
    started = time.monotonic()
    try:
        exit_code = subprocess.run(command, cwd=run / "candidate", env=env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=RUN_TIMEOUT).returncode
    except subprocess.TimeoutExpired:
        exit_code = -1
    owns = sorted({_module(n) for n in nodes})
    return ci.read(junit, owns), exit_code, round(time.monotonic() - started, 1)


def _shown(identities, known):
    return sorted(i if i in known else "digest:" + ci.digest(i) for i in identities)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Stage-S4 negative controls")
    parser.add_argument("--work", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--report")
    parser.add_argument("--only", nargs="*")
    arguments = parser.parse_args(argv)
    if not os.environ.get("KALILLAC_GOVERNED_PGBIN"):
        parser.error("KALILLAC_GOVERNED_PGBIN is required")
    names = arguments.only or sorted(CONTROLS)
    unknown = [n for n in names if n not in CONTROLS]
    if unknown:
        parser.error("unknown control: " + ", ".join(unknown))
    work = _prepare_work(pathlib.Path(arguments.work))
    known = {_identity(n) for _pg, nodes in SELECTIONS.values() for n in nodes}
    summary = {"baselines": {}, "controls": {}}
    try:
        baselines = {}
        for selection in sorted({CONTROLS[n]["selection"] for n in names}):
            expected = {_identity(n) for n in SELECTIONS[selection][1]}
            run = _new_run(work, "baseline-" + selection)
            try:
                report, exit_code, seconds = _execute(run, selection, arguments.python)
            finally:
                _remove_run(work, run)
            seen = {c["identity"] for c in report["cases"]}
            verdict = ci.baseline_ok(report, exit_code, expected)
            verdict["checks"]["selection_exactly_declared"] = seen == expected
            verdict["ok"] = all(verdict["checks"].values())
            baselines[selection] = expected if verdict["ok"] else None
            summary["baselines"][selection] = dict(verdict, seconds=seconds, exit_code=exit_code,
                                                   not_passed=_shown({c["identity"] for c in report["cases"]
                                                                      if c["outcome"] != "passed"}, known))
        for name in names:
            spec = CONTROLS[name]
            entry = {"finding": spec["finding"], "selection": spec["selection"], "detected": False}
            summary["controls"][name] = entry
            baseline = baselines[spec["selection"]]
            if baseline is None:
                entry["problems"] = ["baseline_failed"]
                continue
            intended = {_identity(node): value for node, value in spec["intended"].items()}
            run = _new_run(work, "control-" + name)
            try:
                problems = _apply(run, spec["replacements"])
                if problems:
                    entry["problems"] = problems
                    continue
                report, exit_code, seconds = _execute(run, spec["selection"], arguments.python)
            finally:
                _remove_run(work, run)
            verdict = ci.attribute(report, exit_code, baseline, intended)
            entry.update(detected=verdict["detected"], checks=verdict["checks"], intended=verdict["intended"],
                         exit_code=exit_code, seconds=seconds,
                         not_passed=[(i if i in known else "digest:" + ci.digest(i), o)
                                     for i, o in verdict["outcomes"]["not_passed"]])
    finally:
        for child in list(work.iterdir()):
            if child.is_dir() and (child / MARKER_FILE).is_file():
                _remove_run(work, child)
    summary["all_baselines_ok"] = all(b["ok"] for b in summary["baselines"].values())
    summary["all_detected"] = bool(summary["controls"]) and all(c["detected"] for c in summary["controls"].values())
    summary["passed"] = summary["all_baselines_ok"] and summary["all_detected"]
    text = json.dumps(summary, indent=1, sort_keys=True)
    print(text)
    if arguments.report:
        pathlib.Path(arguments.report).write_text(text + "\n", encoding="utf-8")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
