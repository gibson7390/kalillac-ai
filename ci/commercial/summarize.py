"""Complete accounting for one commercial-backend-verification run (stdlib only).

Reads the sanitized artifacts the summary job downloaded (one directory per job, `commercial-<suite>/`), and writes
a Markdown summary (to --markdown and $GITHUB_STEP_SUMMARY) and summary.json: per job and in total the number of
tests, passed, failures, errors and skipped from the initial JUnit; every non-passing test id; and every diagnostic
rerun with its classification.

The run FAILS (exit 1) when any expected job:
  * has no artifact, no commit.txt equal to --commit, no readable initial JUnit, or zero tests (crash, timeout,
    cancellation, sanitization refusal);
  * has any failure or error in its initial JUnit - including one whose diagnostic rerun passed, which is listed as
    "initial failure — diagnostic rerun passed — requires human classification";
  * recorded a missing listed path, a shard-partition violation or a non-zero initial exit (job.json);
  * has skips although it must have none (source-trust).
Skips elsewhere are listed but do not fail the run.

Usage: python ci/commercial/summarize.py --artifacts DIR --commit SHA [--root candidate] [--markdown FILE]
           [--json FILE] [--needs-json JSON]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _junit  # noqa: E402
import shard  # noqa: E402

JOBS = shard.SUITES
NO_SKIPS = {"source-trust"}
RERUN_PASSED = "initial failure — diagnostic rerun passed — requires human classification"
STEP_SUMMARY_LIMIT = 900_000
KEYS = ("tests", "passed", "failures", "errors", "skipped")


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - absent or malformed record
        return {}


def account(job: str, directory: Path, commit: str, root: Path | None) -> dict:
    """Everything the summary knows about one job, with `problems` listing every reason it cannot pass."""
    entry = {"job": job, "problems": [], "counts": None, "failing": [], "skipped": [], "reruns": {}}
    if not directory.is_dir():
        entry["problems"].append("no artifact (job crashed, timed out, was cancelled or sanitization refused)")
        return entry
    sha = (directory / "commit.txt").read_text(encoding="utf-8").strip() if (directory / "commit.txt").is_file() \
        else ""
    if sha != commit:
        entry["problems"].append(f"commit.txt is {sha or 'missing'}, expected the run's commit")
    try:
        results = _junit.read(directory / f"{job}.xml", root)
    except Exception:  # noqa: BLE001
        entry["problems"].append("no readable initial JUnit (crash or timeout)")
        results = None
    record = _load_json(directory / "job.json")
    if not record:
        entry["problems"].append("no job.json run record")
    for p in record.get("missing_paths", []):
        entry["problems"].append(f"listed test path missing: {p}")
    for p in record.get("coverage_problems", []):
        entry["problems"].append(f"shard coverage: {p}")
    initial = record.get("initial", {})
    if initial.get("timed_out"):
        entry["problems"].append("initial run hit its deadline")
    if results is None:
        return entry
    entry["counts"] = counts = _junit.counts(results)
    entry["failing"] = _junit.non_passing(results)
    entry["skipped"] = _junit.non_passing(results, ("skipped",))
    if counts["tests"] == 0:
        entry["problems"].append("JUnit contains no tests")
    if counts["failures"] or counts["errors"]:
        entry["problems"].append(f"{counts['failures']} failure(s), {counts['errors']} error(s) in the initial run")
    if record and initial.get("exit") not in (0, None) and not entry["failing"]:
        entry["problems"].append(f"initial pytest exit {initial.get('exit')} without a failing test")
    if job in NO_SKIPS and counts["skipped"]:
        entry["problems"].append(f"{counts['skipped']} skipped test(s); this job must skip none")
    decision = record.get("rerun", {})
    rerun_results = None
    if decision.get("rerun"):
        try:
            rerun_results = _junit.read(directory / f"{job}-rerun.xml", root)
        except Exception:  # noqa: BLE001
            rerun_results = {}
    for nid in entry["failing"]:
        if rerun_results is None:
            entry["reruns"][nid] = f"initial {results[nid]} - no diagnostic rerun ({decision.get('reason', 'n/a')})"
        elif rerun_results.get(nid) == "passed":
            entry["reruns"][nid] = RERUN_PASSED
        else:
            entry["reruns"][nid] = (f"initial {results[nid]} - diagnostic rerun "
                                    f"{rerun_results.get(nid, 'produced no result')}")
    if any(v == RERUN_PASSED for v in entry["reruns"].values()):
        entry["problems"].append("an initial failure passed only on the diagnostic rerun (not a pass)")
    if record.get("job_failed") and not entry["problems"]:
        entry["problems"].append("run_suite.py reported the job as failed")
    return entry


def _code(nid: str) -> str:
    return "`" + nid.replace("`", "'") + "`"


def markdown(entries: list[dict], commit: str, needs: dict, failed: bool) -> str:
    totals = {k: sum((e["counts"] or {}).get(k, 0) for e in entries) for k in KEYS}
    lines = [f"# Commercial backend verification: {'FAILED' if failed else 'passed'}", "",
             f"Commit `{commit}`.", "",
             "| job | runner result | tests | passed | failures | errors | skipped | verdict |",
             "|---|---|---:|---:|---:|---:|---:|---|"]
    for e in entries:
        c = e["counts"] or {}
        result = needs.get(e["job"].rsplit("-", 1)[0] if e["job"].startswith("postgres-shard-") else e["job"], {})
        lines.append(f"| {e['job']} | {result.get('result', 'n/a')} | "
                     + " | ".join(str(c.get(k, "-")) for k in KEYS)
                     + f" | {'FAIL' if e['problems'] else 'pass'} |")
    lines.append("| **total** | | " + " | ".join(f"**{totals[k]}**" for k in KEYS)
                 + f" | **{'FAIL' if failed else 'pass'}** |")
    problems = [(e["job"], p) for e in entries for p in e["problems"]]
    lines += ["", "## Problems", ""] + ([f"- **{j}**: {p}" for j, p in problems] or ["- none"])
    lines += ["", "## Failing and erroring tests (initial run)", ""]
    failing = [(e["job"], nid, e["reruns"].get(nid, "")) for e in entries for nid in e["failing"]]
    lines += [f"- {j}: {_code(nid)} - {why}" for j, nid, why in failing] or ["- none"]
    skipped = [(e["job"], nid) for e in entries for nid in e["skipped"]]
    lines += ["", f"## Skipped tests ({len(skipped)})", "", "<details><summary>show</summary>", ""]
    lines += [f"- {j}: {_code(nid)}" for j, nid in skipped] or ["- none"]
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--needs-json", default="{}")
    args = parser.parse_args(argv)
    root = args.root.resolve() if args.root.is_dir() else None
    try:
        needs = json.loads(args.needs_json)
    except json.JSONDecodeError:
        needs = {}
    entries = [account(job, args.artifacts / f"commercial-{job}", args.commit, root) for job in JOBS]
    failed = any(e["problems"] for e in entries)
    text = markdown(entries, args.commit, needs, failed)
    if args.markdown:
        args.markdown.write_text(text, encoding="utf-8", newline="\n")
    if args.json:
        args.json.write_text(json.dumps({"commit": args.commit, "failed": failed, "jobs": entries}, indent=2) + "\n",
                             encoding="utf-8", newline="\n")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        if len(text) > STEP_SUMMARY_LIMIT:
            text = text[:STEP_SUMMARY_LIMIT] + "\n\n(truncated; the full summary is in the summary artifact)\n"
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(text)
    for e in entries:
        for p in e["problems"]:
            print(f"::error::{e['job']}: {p}")
    print(f"jobs: {len(entries)}; failing jobs: {sum(bool(e['problems']) for e in entries)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
