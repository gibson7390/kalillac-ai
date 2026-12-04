# Commercial backend verification (CI helpers)

Helpers for `.github/workflows/commercial-backend-verification.yml`. Python 3.12 standard library only.

| file | role |
|---|---|
| `shard.py` | suite catalogue (every selection the workflow runs), deterministic PostgreSQL sharding, partition check |
| `run_suite.py` | runs one suite: initial pytest run (optionally inside a disposable PostgreSQL 16 cluster), then at most one diagnostic rerun |
| `rerun_policy.py` | the rerun decision and the allowlist parser/validator |
| `infra-rerun-allowlist.txt` | test ids that may get one diagnostic rerun, each with a written infrastructure reason |
| `sanitize.py` | builds the redacted, uploadable copy of a job's evidence and re-scans it |
| `summarize.py` | complete accounting over every job's artifact; the workflow's final verdict |
| `_junit.py` | shared JUnit reading (node ids, outcomes, counts) |

## Dispatching

The workflow never runs on a push of the feature branch or on a pull request. It runs by hand:

```
gh workflow run commercial-backend-verification.yml --ref feat/commercial-backend-20261202 \
  -f commit_sha=<full lowercase 40-character SHA>
```

`--ref` selects the branch whose copy of the workflow file runs; `commit_sha` selects the code under test. A
workflow can only be dispatched by hand once its file exists on the default branch; until then, push the exact
commit to a dedicated branch, which runs it once at `github.sha`:

```
git push origin <full SHA>:refs/heads/verify/commercial-backend/<SHA>
```

(Pushing requires the owner's authorization.) Every job validates the SHA, checks out exactly that commit with
`persist-credentials: false`, verifies `git rev-parse HEAD`, and every artifact carries `commit.txt`.

No repository secret, Stripe key or provider is used. Database passwords are generated per run (the disposable
clusters use a random password from `run_with_disposable_postgres.py`; the provider job uses `openssl rand -hex 24`,
masked with `::add-mask::`).

## Jobs

Each job runs on its own hosted runner (ubuntu-24.04). Within a job every pytest invocation that needs PostgreSQL
runs inside `candidate/tools/run_with_disposable_postgres.py`, which creates a fresh cluster from
`/usr/lib/postgresql/16/bin` on a free loopback port and removes it afterwards; the diagnostic rerun gets its own.

| job | selection | PostgreSQL | estimated run (setup included) | timeout |
|---|---|---|---|---|
| `commercial-unit` | `tests -k "<UNIT_FILTER>"`, ignoring `test_*_postgres.py` and `test_governed_*.py` | none | 10-20 min | 65 |
| `closure-wiring` | `FIXED["closure-wiring"]` (10 files) | disposable | 8-15 min | 60 |
| `admin-privileges` | owner admin + owner admin privileges | disposable | 4-10 min | 45 |
| `migration-recovery` | commercial recovery, release preflight, account migration, V1 transition | disposable | 5-12 min | 45 |
| `postgres-shard-1..4` | every other `tests/test_*_postgres.py`, sorted, round-robin | disposable | 15-35 min each | 75 |
| `provider-ceilings` | `tests/test_provider_controls_postgres.py` | `postgres:16` container on 127.0.0.1:5432 | 5-15 min | 40 |
| `governed` | `tests/test_governed_*.py` with `KALILLAC_GOVERNED_TEST_CONTROLS=1`, `KALILLAC_GOVERNED_TRACE=1` | disposable (+ the suites' own clusters) | 10-20 min | 55 |
| `source-trust` | `tests/test_source_trust_behavior.py`, Node 22, no skip allowed | none | 3-8 min | 30 |
| `summary` | accounting over all of the above | none | 1-2 min | 15 |

Estimates are extrapolated from local timings on an overloaded laptop (unit selection about 20 min; all
`*_postgres.py` sequentially about 130 min; provider 3-13 min; governed about 15 min; source-trust 1-6 min;
closure set 10-15 min) and have not been observed on a runner yet. Each run deadline inside `run_suite.py` is
shorter than the job timeout, so a hang still leaves a JUnit-less record and the logs to upload.

`python ci/commercial/shard.py plan` prints the current assignment; `shard.py verify` proves that every
`tests/test_*_postgres.py` at the commit is in exactly one job (a shard, a fixed job, the provider job or the
governed job). The shard jobs and the summary both run that check. A path listed in a fixed job that does not
exist at the commit is reported and fails that job; the present files still run.

## Diagnostic rerun policy

After the initial run, `run_suite.py` asks `rerun_policy.py`:

* no rerun if the initial run passed, timed out, left no readable JUnit, or exited non-zero without a failing test;
* no rerun if any failing or erroring id is not matched by `infra-rerun-allowlist.txt`, or more than 10 would be;
* otherwise exactly those ids are rerun once, in a new process (and a new disposable cluster), into
  `<suite>-rerun.xml` / `<suite>-rerun.log`. The initial JUnit and log are kept unchanged.

A rerun never makes anything green: the job keeps the initial exit status, and the summary lists such a test as
**initial failure — diagnostic rerun passed — requires human classification** and fails the workflow.

Allowlist entries are `<node id> | <reason>`; `*` is the only wildcard and brackets are literal. Add an entry only
for a documented infrastructure cause (see `docs/KNOWN-INTERMITTENT-TESTS.md`), never for a product assertion.

A GitHub "Re-run jobs" attempt (`run_attempt > 1`) is also a rerun: the summary fails it as diagnostic only.
Dispatch a fresh run for the same commit to obtain a verdict.

## Evidence and sanitization

Raw output is written only to `$RUNNER_TEMP/commercial-raw` (mode 0700), never uploaded and never printed whole;
the step log shows counts, the rerun decision and a redacted tail. `sanitize.py` then copies only the exact names
`<suite>.xml`, `<suite>.log`, `<suite>-rerun.xml`, `<suite>-rerun.log`, `job.json` (and `summary.md` /
`summary.json` in the summary job), and writes `commit.txt`. PostgreSQL server logs, cluster records, data
directories and environment dumps are never created there (`--keep-log` / `--record` are not used) and any other
name is refused.

Redactions: URL credentials (`scheme://user:***@`), `PASSWORD '***'`, `password=` / `PGPASSWORD=` style settings,
Stripe-style keys (`sk_live_`, `sk_test_`, `rk_live_`, `rk_test_`, `whsec_`), `Bearer <redacted>`, hex tokens of 32+
characters (the commit SHA under test excepted), `[parameters: <redacted>]`, string literals inside `[SQL: ...]`,
email addresses (`<email>`) and the literal values of the per-run passwords. JUnit is parsed, redacted value by
value and re-serialized by ElementTree, so escaping stays correct. Every copy is then read back from disk, XML and
JSON are parsed again, and every detector is re-run; any residue fails the step and nothing is uploaded (the
summary then reports that job as having no JUnit).

Artifacts: `commercial-<suite>` per job and `commercial-summary`, `retention-days: 14`, uploaded on failure too.

## Summary verdict

`summarize.py` reports, per job and in total, tests / passed / failures / errors / skipped from the initial JUnit,
lists every failing, erroring and skipped test id, and writes Markdown to `$GITHUB_STEP_SUMMARY`. It fails when
any job has no artifact or JUnit, a wrong `commit.txt`, zero tests, any failure or error, a missing listed path, a
partition violation, a non-zero exit without a failing test, skips in `source-trust`, or an initial failure that
only passed on the diagnostic rerun.
