"""Expression contexts in the GitHub Actions workflows, where GitHub provides them.

A workflow that uses a context where GitHub does not provide it is rejected before any job starts ("This run
likely failed because of a workflow file issue"): no runner, no test, no evidence. That happened once to the
launch-schema rehearsal (`${{ runner.temp }}` in the job's env). This guard reads every workflow and checks each
expression against GitHub's context-availability table, for the keys where a mistake costs a whole run.

It is a narrow regression guard, NOT a validation of the workflows: it does not replace actionlint or GitHub's own
semantic check (types, functions, action inputs, needs graphs, shell scripts). Run actionlint before a hosted run.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

# https://docs.github.com/en/actions/learn-github-actions/contexts#context-availability
WORKFLOW_LEVEL = frozenset({"github", "inputs", "vars"})
WORKFLOW_ENV = frozenset({"github", "secrets", "inputs", "vars"})
JOB_IF = frozenset({"github", "needs", "vars", "inputs"})
JOB_PLAIN = frozenset({"github", "needs", "strategy", "matrix", "vars", "inputs"})      # runs-on, timeout, ...
JOB_ENV = JOB_PLAIN | {"secrets"}
JOB_DEFAULTS = JOB_PLAIN | {"env"}
STEP = frozenset({"github", "needs", "strategy", "matrix", "job", "runner", "env", "vars", "secrets", "steps",
                  "inputs"})

_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
_STRING = re.compile(r"'(?:[^']|'')*'")
_CONTEXT = re.compile(r"(?<![\w.\-])([A-Za-z_][A-Za-z0-9_-]*)\s*(?=[.\[])")


def _contexts(value, *, bare=False):
    """The contexts every expression in value names. bare: value is itself an expression (an `if:`)."""
    found = set()
    if isinstance(value, dict):
        for item in value.values():
            found |= _contexts(item)
        return found
    if isinstance(value, list):
        for item in value:
            found |= _contexts(item)
        return found
    if not isinstance(value, str):
        return found
    expressions = _EXPRESSION.findall(value)
    if bare and not expressions:
        expressions = [value]
    for expression in expressions:
        found |= {name for name in _CONTEXT.findall(_STRING.sub("''", expression))}
    return found


def violations(document):
    """[(where, context)] for every context used where GitHub does not provide it."""
    out = []

    def check(where, value, allowed, *, bare=False):
        out.extend((where, name) for name in sorted(_contexts(value, bare=bare) - allowed))

    check("run-name", document.get("run-name"), WORKFLOW_LEVEL)
    check("concurrency", document.get("concurrency"), WORKFLOW_LEVEL)
    check("env", document.get("env"), WORKFLOW_ENV)
    for job_id, job in (document.get("jobs") or {}).items():
        at = f"jobs.{job_id}"
        check(f"{at}.if", job.get("if"), JOB_IF, bare=True)
        for key in ("name", "runs-on", "timeout-minutes", "concurrency", "continue-on-error", "environment",
                    "strategy"):
            check(f"{at}.{key}", job.get(key), JOB_PLAIN)
        check(f"{at}.env", job.get("env"), JOB_ENV)
        check(f"{at}.defaults", job.get("defaults"), JOB_DEFAULTS)
        for index, step in enumerate(job.get("steps") or []):
            check(f"{at}.steps[{index}].if", step.get("if"), STEP, bare=True)
            for key, value in step.items():
                if key != "if":
                    check(f"{at}.steps[{index}].{key}", value, STEP)
    return out


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


ALL = sorted(WORKFLOWS.glob("*.yml"))


def test_the_workflows_are_found():
    assert len(ALL) >= 15 and (WORKFLOWS / "launch-schema-rehearsal.yml") in ALL


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
def test_every_workflow_uses_contexts_only_where_github_provides_them(path):
    assert violations(_load(path)) == []


def test_the_guard_catches_the_defect_that_stopped_the_launch_schema_run():
    defective = yaml.safe_load("""
jobs:
  rehearsal:
    runs-on: ubuntu-24.04
    env:
      EVIDENCE: ${{ runner.temp }}/kalillac-launch-evidence
    steps:
      - run: echo "$EVIDENCE"
        env:
          ALLOWED_HERE: ${{ runner.temp }}
""")
    assert violations(defective) == [("jobs.rehearsal.env", "runner")]
    for where, snippet in (("jobs.j.if", "if: steps.a.outcome == 'success'"),
                           ("jobs.j.runs-on", "runs-on: ${{ env.RUNNER }}"),
                           ("jobs.j.timeout-minutes", "timeout-minutes: ${{ job.status }}")):
        job = yaml.safe_load(f"jobs:\n  j:\n    {snippet}\n    steps: []\n")
        assert [v[0] for v in violations(job)] == [where], snippet
    # A quoted string that merely looks like a context is not one.
    assert violations(yaml.safe_load("jobs:\n  j:\n    if: github.ref == 'runner.temp'\n    steps: []\n")) == []


def test_the_launch_schema_rehearsal_names_its_evidence_first_and_stays_capped():
    path = WORKFLOWS / "launch-schema-rehearsal.yml"
    document = _load(path)
    assert document[True] == {"workflow_dispatch": None, "push": {"branches": ["verify/launch-schema/**"]}}
    job = document["jobs"]["rehearsal"]
    assert job["timeout-minutes"] == 30 and "EVIDENCE" not in job["env"]
    steps = job["steps"]
    # The evidence directory is named first, through GITHUB_ENV from RUNNER_TEMP, before the checkout can fail.
    assert steps[0]["id"] == "evidence"
    assert 'evidence=$RUNNER_TEMP/kalillac-launch-evidence' in steps[0]["run"]
    assert '>>"$GITHUB_ENV"' in steps[0]["run"]
    by_id = {step.get("id"): step for step in steps}
    assert [step.get("id") for step in steps].index("checkout") == 1
    # A failing unit test keeps its sanitized output and exit status.
    units = by_id["units"]["run"]
    assert 'sed -E "$REDACT" | tee "$EVIDENCE/setup/unit-tests.txt" || status=$?' in units
    assert units.rstrip().endswith('exit "$status"')
    rehearsal = by_id["rehearsal"]
    assert rehearsal["timeout-minutes"] == 23 and "timeout --signal=TERM --kill-after=60s 20m" in rehearsal["run"]
    record, upload = steps[-2], steps[-1]
    assert record["if"] == "always()" and "EVIDENCE=${EVIDENCE:-$RUNNER_TEMP/kalillac-launch-evidence}" in record["run"]
    assert upload["if"] == "always()" and upload["uses"] == "actions/upload-artifact@v4"
    assert upload["with"]["path"] == "${{ runner.temp }}/kalillac-launch-evidence/"
    assert upload["with"]["if-no-files-found"] == "error"
