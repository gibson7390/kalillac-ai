"""Final accounting of one commercial-backend-verification run (stdlib only).

    python ci/commercial/summarize.py --artifacts DIR --commit SHA --needs-json JSON
           --workflow-blob-at-workflow-sha BLOB [--root candidate] --markdown FILE --json FILE

Reads every job's uploaded evidence (DIR/commercial-<job>/evidence.json) and RECOMPUTES each suite's verification
from its collected test list against the committed manifests of this checkout (evidence.verify_suite); a job's own
verdict is never trusted alone. ACCEPTED only when all of these hold:
  * every job of the catalogue uploaded readable evidence of this schema, for this commit, this run id and run
    attempt 1, from the same workflow SHA, with the workflow file blob, ci/commercial digest and manifest digest of
    this checkout; and every job result in `needs` (manifest-gate included) is `success`;
  * the workflow file that ran (its blob at GITHUB_WORKFLOW_SHA) is byte-identical to the one at the commit;
  * every manifest equals the generator's output at the commit, the catalogue's placement checks hold and both
    allowlists are valid;
  * every suite: run record present, pytest exit 0, readable and consistent JUnit, the selection equals the
    manifest, the required environment, no missing / under-count / unexpected test, no collection error, no failure
    or error, no unexpected skip - and the job's recorded verdict agrees with the recomputation;
  * every tool check met.
A diagnostic rerun never helps: an initial failure that passed on rerun is listed as "initial failure - diagnostic
rerun passed - requires human classification" and the run is REJECTED.

Writes summary.json and summary.md (the Markdown renders only values of the scanned summary). Exit 0 only when
ACCEPTED. The workflow's last step combines this exit status with the upload of the summary into the run's final
verdict, writes that verdict (then summary.md) to the step summary and exits with it, so the reported verdict always
equals the workflow outcome.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalogue  # noqa: E402
import evidence  # noqa: E402
import manifest  # noqa: E402
import rerun_policy  # noqa: E402
import sanitize  # noqa: E402

WORKFLOW_JOBS = ("manifest-gate", "commercial-unit", "closure-wiring", "admin-privileges", "migration-recovery",
                 "postgres-shard", "provider-ceilings", "governed", "source-trust", "subscription-suites",
                 "subscription-postgres")
KEYS = ("tests", "passed", "failed", "errors", "skipped")


def account_job(job: str, directory: Path, expect: dict) -> dict:
    entry = {"job": job, "problems": [], "suites": [], "tools": [], "reruns": []}
    doc = evidence._load_json(directory / "evidence.json")
    if doc is None:
        entry["problems"].append("no readable evidence (job crashed, timed out, was cancelled or skipped, or its "
                                 "evidence was refused)")
        return entry
    if doc.get("schema") != evidence.SCHEMA:
        entry["problems"].append("evidence of an unknown schema")
        return entry
    prov = doc.get("provenance") or {}
    for key, label in (("commit", "commit"), ("head", "checked-out HEAD"), ("run_id", "run id"),
                       ("workflow_sha", "workflow SHA"), ("workflow_blob", "workflow file blob"),
                       ("ci_digest", "ci/commercial digest"), ("manifest_digest", "manifest digest")):
        if prov.get(key) != expect[key]:
            entry["problems"].append(f"evidence {label} differs from this run's")
    if prov.get("run_attempt") != "1":
        entry["problems"].append(f"run attempt {prov.get('run_attempt')}: re-run attempts are diagnostic only")
    if prov.get("job") != job:
        entry["problems"].append("evidence names another job")
    try:
        skips_allowed = evidence.load_skip_allowlist()
    except (OSError, ValueError):
        skips_allowed = {}
    by_name = {s.get("suite"): s for s in doc.get("suites") or [] if isinstance(s, dict)}
    for suite in catalogue.job_suites(job):
        s = by_name.get(suite.name)
        if s is None:
            entry["problems"].append(f"suite {suite.name}: no evidence")
            entry["suites"].append({"suite": suite.name, "accepted": False, "counts": None,
                                    "problems": ["no evidence"]})
            continue
        try:
            parsed, dig = manifest.load(suite.name)
        except (OSError, ValueError):
            parsed, dig = None, {}
        cases = [c for c in s.get("cases") or [] if isinstance(c, list) and len(c) == 4]
        v = evidence.verify_suite(suite.name, parsed, cases, s.get("run"), s.get("junit"), skips_allowed)
        problems = list(v["problems"])
        if (s.get("manifest") or {}).get("sha256") != dig.get("sha256"):
            problems.append("the manifest used differs from the committed one")
        if bool(s.get("accepted")) != v["accepted"]:
            problems.append("the job's recorded verdict disagrees with the recomputation")
        rerun = s.get("diagnostic_rerun") or {}
        for item in rerun.get("classification") or []:
            entry["reruns"].append({"suite": suite.name, **item})
        if any(i.get("rerun") == "passed" for i in rerun.get("classification") or []):
            problems.append("an initial failure passed only on the diagnostic rerun (requires human classification)")
        entry["suites"].append({"suite": suite.name, "accepted": not problems, "counts": v["counts"],
                                "manifest_tests": len(parsed["cases"]) if parsed else 0,
                                "problems": problems,
                                "failures": [{k: f.get(k) for k in ("test", "params", "outcome", "category",
                                                                       "first_line")}
                                             for f in (s.get("failures") or [])[:100]],
                                "missing": v["missing"][:100], "under_count": v["under_count"][:100],
                                "unexpected": v["unexpected"][:100], "unexpected_skips": v["unexpected_skips"][:100],
                                "collection_errors": v["collection_errors"][:100]})
        entry["problems"] += [f"suite {suite.name}: {p}" for p in problems]
    tools = {t.get("tool"): t for t in doc.get("tools") or [] if isinstance(t, dict)}
    for name in catalogue.job_tools(job):
        t = tools.get(name)
        met = bool(t and t.get("met") is True and t.get("expectation") == catalogue.TOOLS[name])
        entry["tools"].append({"tool": name, "met": met, "exit_category": (t or {}).get("exit_category")})
        if not met:
            entry["problems"].append(f"tool {name}: expectation not met or not recorded")
    return entry


def run_checks(root: Path, workflow_blob_at_sha: str, expect: dict, needs: dict) -> list[str]:
    problems = []
    problems += [f"manifest: {p}" for p in catalogue.verify(root) + manifest.check(root)]
    problems += evidence.check_allowlists(root)
    try:
        rerun_policy.load_allowlist()
    except (OSError, ValueError):
        problems.append("rerun allowlist invalid")
    if not expect["workflow_blob"]:
        problems.append("the workflow file's blob at the commit could not be computed")
    elif workflow_blob_at_sha != expect["workflow_blob"]:
        problems.append("the workflow file that ran (at GITHUB_WORKFLOW_SHA) differs from the one at the commit; "
                        "the run does not verify this commit's own workflow")
    if expect["run_attempt"] != "1":
        problems.append(f"run attempt {expect['run_attempt']}: re-run attempts are diagnostic only; dispatch a fresh "
                        "run for a verdict")
    for job in WORKFLOW_JOBS:
        result = (needs.get(job) or {}).get("result")
        if result != "success":
            problems.append(f"job {job} result: {result or 'absent'}")
    return problems


def markdown(summary: dict) -> str:
    lines = [f"## Accounting verdict: {summary['verdict']}", "",
             f"Commit `{summary['commit']}`; workflow `{summary['workflow']['file']}` blob "
             f"`{summary['workflow']['workflow_blob']}` (at workflow SHA `{summary['workflow']['workflow_sha']}`: "
             f"`{summary['workflow']['workflow_blob_at_workflow_sha']}`); run {summary['run']['id']} attempt "
             f"{summary['run']['attempt']}; manifest digest `{summary['manifest_digest']}`; ci digest "
             f"`{summary['ci_digest']}`.", "",
             "| job | suite / tool | tests | passed | failed | errors | skipped | verdict |",
             "|---|---|---:|---:|---:|---:|---:|---|"]
    for job in summary["jobs"]:
        for s in job["suites"]:
            c = s["counts"] or {}
            lines.append(f"| {job['job']} | {s['suite']} | " + " | ".join(str(c.get(k, "-")) for k in KEYS)
                         + f" | {'pass' if s['accepted'] else 'FAIL'} |")
        for t in job["tools"]:
            lines.append(f"| {job['job']} | tool {t['tool']} | | | | | | {'pass' if t['met'] else 'FAIL'} |")
    totals = summary["totals"]
    lines.append("| **total** | | " + " | ".join(f"**{totals[k]}**" for k in KEYS) + f" | **{summary['verdict']}** |")
    lines += ["", "## Problems", ""] + ([f"- {p}" for p in summary["problems"][:300]] or ["- none"])
    lines += ["", "## Failing and erroring tests (initial run)", ""]
    failing = [f"- {j['job']}/{s['suite']}: `{f['test']}{f['params']}` {f['outcome']} [{f['category']}] "
               f"{f['first_line']}" for j in summary["jobs"] for s in j["suites"] for f in s.get("failures", [])]
    lines += failing[:300] or ["- none"]
    lines += ["", "## Diagnostic reruns (never a pass)", ""]
    lines += [f"- {r['job']}/{r['suite']}: `{r['test']}{r['params']}` initial {r['initial']}, rerun {r['rerun']}: "
              f"{r['verdict']}" for r in summary["reruns"]] or ["- none"]
    return "\n".join(line.replace("`", "'") if line.count("`") % 2 else line for line in lines) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    parser.add_argument("--needs-json", default="{}")
    parser.add_argument("--workflow-blob-at-workflow-sha", default="")
    parser.add_argument("--markdown", type=Path, required=True)
    parser.add_argument("--json", type=Path, required=True)
    args = parser.parse_args(argv)
    if not evidence.SHA.fullmatch(args.commit):
        print("::error::--commit must be a full lowercase 40-character SHA")
        return 1
    root = args.root.resolve()
    try:
        needs = json.loads(args.needs_json)
    except json.JSONDecodeError:
        needs = {}
    workflow_sha = os.environ.get("GITHUB_WORKFLOW_SHA", "")
    ctx = sanitize.context(args.commit, allowed_hex=[workflow_sha])
    expect = {"commit": args.commit, "head": args.commit, "run_id": os.environ.get("GITHUB_RUN_ID", ""),
              "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
              "workflow_sha": workflow_sha if evidence.SHA.fullmatch(workflow_sha) else "",
              "workflow_blob": evidence._git("hash-object", evidence.WORKFLOW), "ci_digest": evidence.ci_digest(),
              "manifest_digest": manifest.combined_digest()}
    if evidence._git("rev-parse", "HEAD") != args.commit:
        expect["head"] = "<checkout differs>"
    blob_at_sha = args.workflow_blob_at_workflow_sha if evidence.SHA.fullmatch(
        args.workflow_blob_at_workflow_sha) else ""
    problems = run_checks(root, blob_at_sha, expect, needs)
    if expect["head"] != args.commit:
        problems.append("the summary's checkout is not the commit under verification")
    jobs = [account_job(job, args.artifacts / f"commercial-{job}", expect) for job in catalogue.JOBS]
    for job in jobs:
        problems += [f"{job['job']}: {p}" for p in job["problems"]]
    totals = {k: sum((s["counts"] or {}).get(k, 0) for j in jobs for s in j["suites"]) for k in KEYS}
    summary = {"schema": "kalillac-commercial-summary/1", "verdict": "REJECTED" if problems else "ACCEPTED",
               "commit": args.commit,
               "workflow": {"file": evidence.WORKFLOW, "workflow_blob": expect["workflow_blob"],
                            "workflow_sha": expect["workflow_sha"], "workflow_blob_at_workflow_sha": blob_at_sha,
                            "ref": sanitize.safe_text(os.environ.get("GITHUB_WORKFLOW_REF", ""), ctx)},
               "run": {"id": expect["run_id"], "attempt": expect["run_attempt"]},
               "manifest_digest": expect["manifest_digest"], "ci_digest": expect["ci_digest"],
               "manifests": {name: {"sha256": manifest.digest(manifest.path_for(name).read_bytes())["sha256"]
                                    if manifest.path_for(name).is_file() else ""} for name in sorted(catalogue.SUITES)},
               "totals": totals, "problems": problems,
               "reruns": [{"job": j["job"], **r} for j in jobs for r in j["reruns"]],
               "jobs": [{k: v for k, v in j.items() if k != "reruns"} for j in jobs]}
    # The Markdown is a rendering of the scanned summary's values only (ids, counts, sanitized first lines).
    text = markdown(summary)
    residue = sanitize.scan_document(summary, ctx)
    if residue:
        for where in residue[:50]:
            print(f"::error::summary: residue at {where.split(':', 1)[0]}; nothing is written")
        return 1
    args.json.write_bytes((json.dumps(summary, indent=1) + "\n").encode("utf-8"))
    args.markdown.write_bytes(text.encode("utf-8"))
    for p in problems[:200]:
        print(f"::error::{p}")
    print(f"accounting verdict: {summary['verdict']} ({len(problems)} problem(s)); totals {totals}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
