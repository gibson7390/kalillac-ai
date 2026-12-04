"""Suite catalogue and deterministic PostgreSQL sharding for commercial-backend-verification (stdlib only).

Every test selection the workflow runs is defined here, so the workflow, the coverage check and the summary agree.
Paths are relative to the pytest rootdir `candidate/`.

* commercial-unit: the keyword selection below, without PostgreSQL (`_postgres.py` and governed files ignored).
* closure-wiring, admin-privileges, migration-recovery: fixed file lists. A listed path that does not exist at the
  commit is reported as missing (the job runs the present files and then fails) - never silently skipped.
* postgres-shard-K (K = 1..SHARDS): every tests/test_*_postgres.py except the provider-ceiling file, the governed
  files and the files of the three fixed PostgreSQL jobs, sorted by name and assigned round-robin by index.
* provider-ceilings, governed, source-trust: fixed selections.

`verify` proves the partition: every tests/test_*_postgres.py at the commit is in exactly one place (a shard, a
fixed job, the provider job or the governed job); nothing is dropped and nothing runs twice among the shards.

Usage:
  python ci/commercial/shard.py list SUITE [--root candidate]   # selection args, one per line; exit 3 if missing
  python ci/commercial/shard.py verify [--root candidate]       # partition check; exit 1 on any violation
  python ci/commercial/shard.py plan [--root candidate]         # human-readable plan
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SHARDS = 4
PROVIDER_FILE = "tests/test_provider_controls_postgres.py"
GOVERNED_GLOB = "test_governed_*.py"

UNIT_FILTER = (
    "billing or finance or financial or provider_controls or deletion or v1_schema or owner_report or "
    "account_support or entitle or paid or usage or quota or allowance or request_budget or owner_admin or support "
    "or unsafe_request_guard or closure or account_migration or commercial or "
    "test_account_schema_holds_identity_only or test_account_creation_creates_no_conversation_state or "
    "test_only_approved_account_tables_exist"
)

FIXED = {
    "closure-wiring": [
        "tests/test_billing_closure.py",
        "tests/test_billing_closure_postgres.py",
        "tests/test_billing_closure_terminal_postgres.py",
        "tests/test_v1_account_routes.py",
        "tests/test_expected_account_postgres.py",
        "tests/test_v1_account_routes_postgres.py",
        "tests/test_v1_premium_journey_postgres.py",
        "tests/test_v1_lifecycle_postgres.py",
        "tests/test_v1_recovery_credential_postgres.py",
        "tests/test_v1_issuance_postgres.py",
    ],
    "admin-privileges": [
        "tests/test_owner_admin_postgres.py",
        "tests/test_owner_admin_privileges_postgres.py",
    ],
    "migration-recovery": [
        "tests/test_commercial_recovery_postgres.py",
        "tests/test_commercial_release_preflight.py",
        "tests/test_account_migration.py",
        "tests/test_v1_transition_postgres.py",
    ],
    "provider-ceilings": [PROVIDER_FILE],
    "source-trust": ["tests/test_source_trust_behavior.py"],
}


SUITES = (["commercial-unit", "closure-wiring", "admin-privileges", "migration-recovery"]
          + [f"postgres-shard-{k}" for k in range(1, SHARDS + 1)]
          + ["provider-ceilings", "governed", "source-trust"])


def all_postgres(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").glob("test_*_postgres.py"))


def governed_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").glob(GOVERNED_GLOB))


def dedicated_postgres() -> set[str]:
    return {p for name in ("closure-wiring", "admin-privileges", "migration-recovery") for p in FIXED[name]
            if p.endswith("_postgres.py")}


def shard_pool(root: Path) -> list[str]:
    governed = set(governed_files(root))
    excluded = dedicated_postgres() | {PROVIDER_FILE} | governed
    return [p for p in all_postgres(root) if p not in excluded]


def shard_files(root: Path, k: int, n: int = SHARDS) -> list[str]:
    if n != SHARDS or not 1 <= k <= n:
        raise ValueError(f"shard {k}/{n} is not one of 1..{SHARDS}/{SHARDS}")
    return [p for i, p in enumerate(shard_pool(root)) if i % n == k - 1]


def suite_args(name: str, root: Path) -> tuple[list[str], list[str]]:
    """(pytest selection args, missing listed paths) for a suite."""
    if name == "commercial-unit":
        return ["tests", "-k", UNIT_FILTER, "--ignore-glob=tests/test_*_postgres.py",
                "--ignore-glob=tests/test_governed_*.py"], []
    if name == "governed":
        files = governed_files(root)
        return files, ([] if files else ["tests/" + GOVERNED_GLOB])
    if name.startswith("postgres-shard-"):
        files = shard_files(root, int(name.rsplit("-", 1)[1]))
        return files, []
    if name in FIXED:
        present = [p for p in FIXED[name] if (root / p).is_file()]
        missing = [p for p in FIXED[name] if not (root / p).is_file()]
        return present, missing
    raise KeyError(f"unknown suite {name!r}")


def verify(root: Path) -> list[str]:
    """Partition violations (empty when every tests/test_*_postgres.py is accounted for exactly once)."""
    problems = []
    full = set(all_postgres(root))
    if not full:
        problems.append("no tests/test_*_postgres.py found (wrong --root?)")
    placed: dict[str, list[str]] = {}
    for k in range(1, SHARDS + 1):
        for p in shard_files(root, k):
            placed.setdefault(p, []).append(f"postgres-shard-{k}")
    for name in ("closure-wiring", "admin-privileges", "migration-recovery", "provider-ceilings"):
        for p in FIXED[name]:
            if p in full:
                placed.setdefault(p, []).append(name)
    for p in governed_files(root):
        if p in full:
            placed.setdefault(p, []).append("governed")
    for p in sorted(full):
        where = placed.get(p, [])
        if len(where) != 1:
            problems.append(f"{p}: placed in {where or 'no job'} (must be exactly one)")
    for p in sorted(set(placed) - full):
        problems.append(f"{p}: placed but not a PostgreSQL test file at this commit")
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("list", "verify", "plan"))
    parser.add_argument("suite", nargs="?")
    parser.add_argument("--root", default="candidate", type=Path)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "list":
        selection, missing = suite_args(args.suite, root)
        print("\n".join(selection))
        for p in missing:
            print(f"::error::listed test path is missing at this commit: {p}", file=sys.stderr)
        return 3 if missing else 0
    if args.command == "verify":
        problems = verify(root)
        for line in problems:
            print(f"::error::shard coverage: {line}")
        print(f"postgres files: {len(all_postgres(root))}; shard pool: {len(shard_pool(root))}; "
              f"violations: {len(problems)}")
        return 1 if problems else 0
    for name in ("closure-wiring", "admin-privileges", "migration-recovery"):
        present, missing = suite_args(name, root)
        print(f"{name}: {len(present)} present, missing: {missing or 'none'}")
    for k in range(1, SHARDS + 1):
        print(f"postgres-shard-{k}: " + " ".join(shard_files(root, k)))
    print(f"governed: {len(governed_files(root))} files; provider: {PROVIDER_FILE}")
    return 1 if verify(root) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
