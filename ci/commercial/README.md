# Commercial backend verification (acceptance infrastructure)

Helpers for `.github/workflows/commercial-backend-verification.yml`. Python 3.12 standard library only (except
`provision_subscription_pg.py`, which imports psycopg inside its job, as the subscription-foundation step it mirrors).

| file | role |
|---|---|
| `catalogue.py` | every suite (explicit file lists, job, required environment, skip policy), PostgreSQL sharding and partition, tool expectations, placement checks |
| `manifest.py` | AST generator and drift check of the mandatory-test manifests |
| `manifests/<suite>.txt` | committed, generated: every mandatory test of a suite and its minimum number of cases |
| `run_suite.py` | runs one suite (initial run, at most one diagnostic rerun); raw output stays private |
| `run_tool.py` | runs one non-pytest check and records whether its committed expectation was met |
| `evidence.py` | builds the job's only uploaded file, `evidence.json`; the shared acceptance rules (`verify_suite`) |
| `summarize.py` | recomputes every verdict from all evidence and the committed manifests; the run's accounting |
| `sanitize.py` | redaction, fail-closed free text (`safe_text`), document scan |
| `_junit.py` | JUnit reading (node ids, outcomes, durations, consistency) |
| `rerun_policy.py`, `infra-rerun-allowlist.txt` | diagnostic rerun decision (never a pass) |
| `skip-allowlist.txt` | the only skips that may pass, each with a justification (empty) |
| `pg5432.py`, `provision_subscription_pg.py` | disposable PostgreSQL 16 on 127.0.0.1:5432; subscription-foundation provisioning |
| `tests/` | stdlib `unittest` regression tests of all of the above (`python -m unittest discover -s ci/commercial/tests -t ci/commercial/tests`, < 1 s) |

## Dispatching

The workflow never runs on a push of the feature branch or a pull request:

```
gh workflow run commercial-backend-verification.yml --ref <branch> -f commit_sha=<full lowercase 40-character SHA>
```

Before the file is on the default branch, push the exact commit to a dedicated branch instead (owner's
authorization required): `git push origin <SHA>:refs/heads/verify/commercial-backend/<SHA>`.

Only one run of this workflow is active at a time, across all commits (`concurrency: commercial-backend-verification`,
queued, never cancelled; GitHub keeps one pending run per group, so a third request replaces the pending one). A
GitHub "Re-run jobs" attempt (`run_attempt > 1`) is diagnostic only and is always REJECTED: dispatch a fresh run.

## Mandatory coverage (B1)

**No keyword selection remains.** Every suite is an explicit file list in `catalogue.py`; `manifests/<suite>.txt` lists
every test pytest collects from those files (by its default rules: `test*` functions, `Test*` classes without
`__init__`, nested and in-module inherited classes, `unittest.TestCase` methods, imported `test*` names) and a minimum
case count per test (the product of literal `@pytest.mark.parametrize` lengths on the function, its classes and
`pytestmark`; 1 for a non-literal argvalues, a lower bound). Deselected ids are left out.

A suite is accepted only when its JUnit contains every manifest test with at least its minimum cases, **no** test
outside the manifest, no collection error, no failure or error, pytest exit 0 (2/3/4/5 and a deadline are named
failures), a readable JUnit whose declared counts equal its cases, the selection and deselection of the manifest, and
the suite's required environment. Skips fail unless listed individually in `skip-allowlist.txt`; they always fail in
no-skip suites and in `catalogue.NO_SKIP_FILES` (the four new acceptance files, billing core, closure, concurrency,
provider controls, owner admin, finance controls, usage enforcement, source trust), whose entries the gate refuses.

**Regenerating (one command, stdlib, about 3 s):**

```
python ci/commercial/manifest.py generate          # rewrites ci/commercial/manifests/*.txt; then commit them
python ci/commercial/manifest.py check             # what the manifest-gate job runs: exit 1 on any difference
python ci/commercial/manifest.py skip-sites        # informational: skip/skipif/importorskip sites in suite files
```

`manifest-gate` (first job; every other job needs it) fails when any committed manifest differs from the generator's
output at the commit: a new, renamed or removed test function, a changed literal parametrization, a file added to a
suite, a new `tests/test_*_postgres.py` (it joins the shard pool and moves the round-robin), a new governed file not
placed, or a new test file whose module name matches the old commercial keywords (billing, finance, provider_controls,
deletion, owner_admin, support, closure, entitle, paid, usage, quota, allowance, request_budget, ...) that is in no
suite and not in `KEYWORD_EXCLUSIONS` with a reason. To add a non-PostgreSQL test file, add it to the right list in
`catalogue.py`, run `generate`, commit both. A scanner blind spot cannot pass silently either: an id pytest collects that
the manifest lacks fails as unexpected, and a listed test pytest does not collect fails as missing.

Optional: after a hosted run has shown the exact collected totals, they can be pinned per suite in
`catalogue.EXPECTED_TOTALS` (exact equality on top of the minimums).

### Mandatory suites (manifests generated at this commit; regenerate before committing)

| job | suite | files | tests | min cases | skips |
|---|---|---:|---:|---:|---|
| commercial-unit | commercial-unit (billing, checkout resolution, deadlines, concurrency, reconciliation, finance, pricing, provider controls and usage observation, owner admin/report, support, deletion, entitlements, paid access, usage, quotas, allowances, request budget, unsafe-request guard, V1 schema) | 35 | ~1020 | ~1880 | allowlist |
| closure-wiring | closure-wiring (closure, terminal closure, account routes, premium journey, lifecycle, recovery credential, issuance) | 10 | ~185 | ~345 | never |
| admin-privileges | admin-privileges (owner admin, privileges and extensions) | 2 | ~13 | ~13 | never |
| migration-recovery | migration-recovery | 4 | ~64 | ~99 | allowlist |
| postgres-shard-1..4 | every other `tests/test_*_postgres.py` (28 files, round-robin) | 7 each | ~290 | ~490 | allowlist |
| provider-ceilings | provider-ceilings (`test_provider_controls_postgres.py`, 127.0.0.1:5432) | 1 | 47 | 53 | never |
| governed | governed-static, governed (controls + trace), spaces-ungoverned, spaces-governed | 3/17/3/3 | 71/132/15/15 | 117/166/17/17 | never |
| source-trust | source-trust (Node 22, browser) | 1 | 90 | 730 | never |
| subscription-suites | sf-suites, sf-slice2, sf-slice3 + tool sf-protected-files | 40/4/3 | 939/63/96 | 1708/113/259 | never |
| subscription-postgres | sf-registration-postgres, sf-v1-01, sf-v1-02a/b/c, sf-v1-02d, sf-local-reset-root + 9 tools | 2/2/2/2/2/49/2 | 41/38/47/49/65/448/35 | 53/96/127/53/75/812/66 | never |

Every `tests/test_*_postgres.py` (42) is in exactly one partition suite (shards, closure-wiring, admin-privileges,
migration-recovery, provider-ceilings, governed); `catalogue.py verify` proves it. The governed and subscription
suites re-run some of those files under their own configured environments, as the workflows they mirror do.

Mirrored configurations: `governed*`/`spaces-*` = `encryption-s2-governed-verification.yml` (same file lists,
`python -I`, `KALILLAC_GOVERNED_TEST_CONTROLS=1`, `KALILLAC_GOVERNED_TRACE=1`, `KALILLAC_TEST_GOVERNED_SPACES=1`,
`KALILLAC_REGISTRATION_REQUIRE_POSTGRES=true`, observations kept private). `sf-*` = both jobs of
`subscription-foundation-verification.yml` (same lists, deselections, root steps, tools, expectations and job
environment); deviations: Python 3.12.15 instead of floating 3.12, the runner image's PostgreSQL 16 on
127.0.0.1:5432 with per-run passwords (`SF_PG_*`) instead of a `postgres:16` service container with committed ones,
and pytest run from `candidate/` with `--rootdir=.` (also for the root step).

## Evidence integrity (B2)

Each job uploads exactly one file, `evidence.json` (artifact `commercial-<job>`, 14 days), holding: the source
commit and checked-out HEAD; the workflow file's Git blob at that commit (`git hash-object`), `GITHUB_WORKFLOW_REF`
and `GITHUB_WORKFLOW_SHA`; run id, run attempt, job, runner image, Python version; the sha256 of `ci/commercial` and of
every manifest; per suite the manifest's sha256 and Git blob, the run (exit status and category, timing, required
environment), every collected test id with outcome and duration, failures and errors (category and sanitized first
line), skips with their allowlist status, the diagnostic rerun **apart from** the initial result, the verification
and the suite's acceptance; per tool its expectation and result; the job's acceptance.

The `summary` job recomputes every suite's verdict from that evidence and the committed manifests (never trusting a
job's own verdict, and flagging any disagreement), requires every job's evidence to name this commit, run id, run
attempt 1, workflow SHA, workflow blob, ci digest and manifest digest, requires every job result `success`, and
checks out the running workflow file at `GITHUB_WORKFLOW_SHA` to require it byte-identical to the commit's own copy.
It uploads `summary.json` / `summary.md` (`commercial-summary`). Its last step writes the final verdict to the step
summary and exits with it: ACCEPTED only if the accounting accepted and the summary was uploaded, so the reported
verdict always equals the workflow outcome. A rerun never helps: an initial failure that passed on rerun is listed
as "initial failure - diagnostic rerun passed - requires human classification" and the run is REJECTED.

## Evidence confidentiality (B3)

Not uploaded, ever: JUnit XML, pytest or tool output, system-out/system-err (also disabled with
`junit_logging=no`), PostgreSQL server logs, cluster records, data directories (`$RUNNER_TEMP/commercial-pg5432`,
the disposable clusters under `/tmp`), governed observations, environment dumps. Raw material stays in
`$RUNNER_TEMP/commercial-raw` (0700) and is never printed; the console shows the same structured, redacted values as
the evidence. Free text (test parameters, failure and skip first lines, workflow ref) goes through
`sanitize.safe_text`: first line, printable ASCII, 200 characters, every redaction rule (PEM, DSNs, URL credentials,
JWT, Stripe `sk_/rk_/pk_/whsec_`, other API key formats, Bearer/Basic, SQL passwords, secret-named settings, SQL
parameters and literals, emails, long hex, per-run literal secrets), then a generic opaque-token rule for unknown
formats, then a re-scan that withholds the whole value (`<withheld>`) if anything secret-like remains. The finished
document is scanned again; any residue means nothing is written and the job fails. Regression tests:
`tests/test_confidentiality.py`.

## Workflow security and cost (B4)

Every action is pinned to a commit SHA (`manifest-gate` fails otherwise): `actions/checkout` v4.4.0, `setup-python`
v5.6.0 and `upload-artifact` v4.6.2 (SHAs already reviewed in this repository), `actions/setup-node`
`49933ea5288caeca8642d1e84afbd3f7d6820020` (v4.4.0) and `actions/download-artifact`
`d3f86a106a0bac45b974a628896c90dbdf5c8093` (v4.3.0), both read from the tags on github.com (lightweight tags
pointing at those commits). No container image is used. `permissions: contents: read`; every checkout has
`persist-credentials: false`.

Runner minutes (ubuntu-24.04, 15 jobs per run including the 4 shards):

| job | timeout (worst case) | expected |
|---|---:|---:|
| manifest-gate | 10 | 2 |
| commercial-unit | 50 | 15 |
| closure-wiring | 60 | 12 |
| admin-privileges | 30 | 6 |
| migration-recovery | 40 | 8 |
| postgres-shard x4 | 4 x 75 = 300 | 4 x 15 = 60 |
| provider-ceilings | 40 | 8 |
| governed | 80 | 20 |
| source-trust | 30 | 6 |
| subscription-suites | 60 | 20 |
| subscription-postgres | 100 | 40 |
| summary | 15 | 2 |
| **total** | **815** | **about 200** |

Expected values are extrapolations from local timings (not yet observed on a runner); wall-clock is about 45 minutes
(manifest-gate, then the jobs in parallel, then the summary). Each suite's deadline in `run_suite.py` is shorter than
its job timeout so a hang still leaves a run record and evidence. If `manifest-gate` fails, nothing else runs.
