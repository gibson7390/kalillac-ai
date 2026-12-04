"""Build and check the structured evidence of one commercial-backend-verification job (stdlib only).

    python ci/commercial/evidence.py build --job JOB --raw RAW --out DIR --commit SHA [--root candidate]
           [--secret-env NAME ...]
    python ci/commercial/evidence.py check-allowlists [--root candidate]

`build` reads the job's raw material in RAW (never uploaded): for each suite of the job, <suite>.run.json (run_suite)
and the JUnit <suite>.xml / <suite>-rerun.xml; for each tool, tool-<name>.json (run_tool). It writes exactly one file,
DIR/evidence.json, holding only structured values:

  provenance   source commit and checked-out HEAD, the workflow file's Git blob at that commit, GITHUB_WORKFLOW_REF
               (redacted) and GITHUB_WORKFLOW_SHA, run id, run attempt, job, runner image, Python version, the digest
               of ci/commercial and of every manifest
  suites       per suite: the manifest digest, the run (exit status and category, timing, required environment),
               every collected test as [test id, parameters, outcome, seconds], failures and errors as
               [id, category, sanitized first line], skips with their allowlist status, the diagnostic rerun kept
               apart from the initial result, the verification (missing, under-count, unexpected, collection errors,
               unexpected skips) and the suite's acceptance
  tools        per tool check: expectation, exit category, met
  accepted     the job's acceptance: every suite and tool of the job present and accepted

Free text (parameter parts of test ids, failure and skip first lines, workflow ref) passes through
sanitize.safe_text; the whole document is then scanned (sanitize.scan_document). Any residue means nothing is
written and the step fails. No JUnit XML, pytest output, system-out/err or tool output is ever copied.

The exit status is the job's acceptance (0 only when accepted and written).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _junit  # noqa: E402
import catalogue  # noqa: E402
import manifest  # noqa: E402
import sanitize  # noqa: E402

SCHEMA = "kalillac-commercial-evidence/1"
HERE = Path(__file__).resolve().parent
WORKFLOW = ".github/workflows/commercial-backend-verification.yml"
SKIP_ALLOWLIST = HERE / "skip-allowlist.txt"
MIN_JUSTIFICATION = 30
MAX_LISTED = 500
_CATEGORY = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,80}")
SHA = re.compile(r"[0-9a-f]{40}")


# --- skip allowlist ------------------------------------------------------------------------------------------------

def load_skip_allowlist(path: Path = SKIP_ALLOWLIST) -> dict[str, str]:
    """{exact node id (with or without parameters): justification}. ValueError names the first invalid line."""
    entries: dict[str, str] = {}
    for number, raw in enumerate(path.read_bytes().decode("utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        nid, sep, reason = (part.strip() for part in line.partition(" | "))
        if not sep or len(reason) < MIN_JUSTIFICATION:
            raise ValueError(f"{path.name}:{number}: expected '<node id> | <justification of "
                             f"{MIN_JUSTIFICATION}+ characters>'")
        if "*" in nid or not sanitize.TEST_BASE.fullmatch(_junit.base_id(nid)) or "::" not in nid:
            raise ValueError(f"{path.name}:{number}: an exact test node id is required (no wildcard)")
        if nid.split("::", 1)[0] in catalogue.NO_SKIP_FILES:
            raise ValueError(f"{path.name}:{number}: {nid.split('::', 1)[0]} is a mandatory acceptance requirement; "
                             "its cases may never be skipped")
        if nid in entries:
            raise ValueError(f"{path.name}:{number}: duplicate entry")
        entries[nid] = reason
    return entries


def check_allowlists(root: Path) -> list[str]:
    """Skip-allowlist entries that are invalid, stale (in no manifest) or only in suites that allow no skip."""
    try:
        entries = load_skip_allowlist()
    except (OSError, ValueError) as exc:
        return [f"skip allowlist invalid: {exc}"]
    problems = []
    for nid in entries:
        suites = []
        for name in catalogue.SUITES:
            try:
                parsed, _ = manifest.load(name)
            except (OSError, ValueError):
                continue
            if _junit.base_id(nid) in parsed["cases"]:
                suites.append(name)
        if not suites:
            problems.append(f"skip allowlist entry {nid} is in no manifest (stale)")
        elif all(catalogue.SUITES[s].no_skip for s in suites):
            problems.append(f"skip allowlist entry {nid} is only in suites that allow no skip")
    return problems


# --- verification (shared with summarize.py, which recomputes it from the uploaded evidence) -----------------------

def verify_suite(name: str, parsed_manifest: dict | None, cases: list, run: dict | None, junit: dict | None,
                 skips_allowed: dict[str, str]) -> dict:
    """The acceptance of one suite from structured values only. `cases` is [[base, params, outcome, seconds], ...]
    (one entry per distinct collected id). Returns {accepted, problems, counts, missing, under_count, unexpected,
    collection_errors, unexpected_skips}."""
    suite = catalogue.SUITES[name]
    problems: list[str] = []
    result = {"missing": [], "under_count": [], "unexpected": [], "collection_errors": [], "unexpected_skips": []}
    if parsed_manifest is None:
        problems.append("no readable committed manifest")
    if run is None:
        problems.append("no run record (the suite did not run, crashed or timed out)")
    else:
        initial = run.get("initial") or {}
        if initial.get("exit") != 0:
            problems.append(f"pytest exit {initial.get('exit')} ({initial.get('exit_category', 'unknown')})")
        if initial.get("timed_out"):
            problems.append("the run hit its deadline")
        for p in run.get("missing_paths") or []:
            problems.append(f"listed test file missing: {p}")
        for p in run.get("environment_problems") or []:
            problems.append(p)
        if parsed_manifest is not None:
            if list(run.get("files") or []) != parsed_manifest["files"]:
                problems.append("the selection run differs from the manifest's files")
            if list(run.get("deselect") or []) != parsed_manifest["deselect"]:
                problems.append("the deselection differs from the manifest")
        for key, want in suite.env.items():
            if (run.get("environment") or {}).get(key) != want:
                problems.append(f"required environment {key} was not {want!r}")
    if junit is None or not junit.get("readable"):
        problems.append(f"no readable JUnit ({(junit or {}).get('problem') or 'missing'})")
    elif not junit.get("consistent"):
        problems.append("the JUnit's declared counts disagree with its test cases")
    counts = Counter(outcome for _base, _params, outcome, _t in cases)
    if not cases:
        problems.append("no test case collected (empty selection or collection failure)")
    per_base = Counter(base for base, _params, _outcome, _t in cases)
    if parsed_manifest is not None:
        required = parsed_manifest["cases"]
        result["missing"] = sorted(b for b in required if per_base[b] == 0)
        result["under_count"] = sorted([b, per_base[b], n] for b, n in required.items() if 0 < per_base[b] < n)
        result["unexpected"] = sorted({b for b in per_base if b not in required and "::" in b})
    result["collection_errors"] = sorted({b for b in per_base if "::" not in b})
    for base, params, outcome, _t in cases:
        if outcome != "skipped":
            continue
        file = base.split("::", 1)[0]
        if suite.no_skip or file in catalogue.NO_SKIP_FILES:
            result["unexpected_skips"].append([base, params, "never-allowed-here"])
        elif base + params not in skips_allowed and base not in skips_allowed:
            result["unexpected_skips"].append([base, params, "not-in-skip-allowlist"])
    for key, label in (("missing", "mandatory test(s) not collected"), ("under_count", "test(s) with fewer cases "
                       "than the manifest's minimum"), ("unexpected", "collected test(s) not in the manifest"),
                       ("collection_errors", "collection error(s)"), ("unexpected_skips", "unexpected skip(s)")):
        if result[key]:
            problems.append(f"{len(result[key])} {label}")
    if counts["failed"]:
        problems.append(f"{counts['failed']} failed test(s)")
    if counts["error"]:
        problems.append(f"{counts['error']} erroring test(s)")
    expected_total = catalogue.EXPECTED_TOTALS.get(name)
    if expected_total is not None and len(cases) != expected_total:
        problems.append(f"{len(cases)} cases collected, the catalogue pins exactly {expected_total}")
    for key in result:
        result[key] = result[key][:MAX_LISTED]
    result.update(accepted=not problems, problems=problems,
                  counts={"tests": len(cases), "passed": counts["passed"], "failed": counts["failed"],
                          "errors": counts["error"], "skipped": counts["skipped"]})
    return result


# --- building --------------------------------------------------------------------------------------------------------

def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def ci_digest() -> str:
    """sha256 over ci/commercial's scripts, allowlists and manifests (paths and LF-normalized bytes, sorted)."""
    h = hashlib.sha256()
    for path in sorted(p for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts
                       and p.suffix in (".py", ".txt", ".md")):
        h.update(path.relative_to(HERE).as_posix().encode() + b"\0")
        h.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def provenance(job: str, commit: str, ctx: dict) -> dict:
    env = os.environ
    workflow_sha = env.get("GITHUB_WORKFLOW_SHA", "")
    return {
        "commit": commit,
        "head": _git("rev-parse", "HEAD"),
        "workflow_file": WORKFLOW,
        "workflow_blob": _git("hash-object", WORKFLOW),
        "workflow_ref": sanitize.safe_text(env.get("GITHUB_WORKFLOW_REF", ""), ctx),
        "workflow_sha": workflow_sha if SHA.fullmatch(workflow_sha) else "",
        "event": sanitize.safe_text(env.get("GITHUB_EVENT_NAME", ""), ctx),
        "run_id": env.get("GITHUB_RUN_ID", "") if env.get("GITHUB_RUN_ID", "").isdecimal() else "",
        "run_attempt": env.get("GITHUB_RUN_ATTEMPT", "") if env.get("GITHUB_RUN_ATTEMPT", "").isdecimal() else "",
        "job": job,
        "runner_image": sanitize.safe_text(f"{env.get('ImageOS', '')} {env.get('ImageVersion', '')}".strip(), ctx),
        "python": platform.python_version(),
        "ci_digest": ci_digest(),
        "manifest_digest": manifest.combined_digest(),
    }


def _case_entry(nid: str, case: dict, ctx: dict, stats: dict) -> list:
    base, params = _junit.base_id(nid), _junit.param_part(nid)
    if not sanitize.TEST_BASE.fullmatch(base):
        base, params = "<withheld-id>", ""
        stats["withheld-id"] = stats.get("withheld-id", 0) + 1
    elif params:
        params = sanitize.safe_text(params, ctx, limit=160, stats=stats)
    return [base, params, case["outcome"], case["time"]]


def _detail_entry(entry: list, case: dict, ctx: dict, stats: dict) -> dict:
    kind = case.get("type") or ""
    category = kind if _CATEGORY.fullmatch(kind) else ("unclassified" if kind else "none")
    if "::" not in entry[0]:
        category = "collection-error"
    return {"test": entry[0], "params": entry[1], "outcome": entry[2], "category": category,
            "first_line": sanitize.safe_text(case.get("message") or "", ctx, stats=stats)}


def _load_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def suite_evidence(name: str, raw: Path, root: Path, ctx: dict, skips_allowed: dict, stats: dict) -> dict:
    try:
        parsed, dig = manifest.load(name)
    except (OSError, ValueError):
        parsed, dig = None, {"sha256": "", "git_blob": ""}
    run = _load_json(raw / f"{name}.run.json")
    report = _junit.parse(raw / f"{name}.xml", root) if run is not None else None
    cases, failures, skips = [], [], []
    for nid, case in sorted((report or {}).get("cases", {}).items()):
        entry = _case_entry(nid, case, ctx, stats)
        cases.append(entry)
        if case["outcome"] in ("failed", "error"):
            failures.append(_detail_entry(entry, case, ctx, stats))
        elif case["outcome"] == "skipped":
            detail = _detail_entry(entry, case, ctx, stats)
            detail["allowlisted"] = entry[0] + entry[1] in skips_allowed or entry[0] in skips_allowed
            skips.append(detail)
    junit_meta = None if report is None else {"readable": report["readable"], "problem": report["problem"],
                                              "consistent": report["consistent"], "raw_cases": report["raw_cases"],
                                              "duplicates": report["duplicates"]}
    run_summary = None
    rerun = None
    if run is not None:
        run_summary = {k: run.get(k) for k in ("files", "deselect", "missing_paths", "environment",
                                               "environment_problems", "pg", "sudo", "isolated", "started")}
        run_summary["initial"] = run.get("initial")
        run_summary = json.loads(json.dumps(run_summary))
        decision = run.get("rerun") or {}
        rerun = {"rerun": bool(decision.get("rerun")),
                 "reason": sanitize.safe_text(decision.get("reason", ""), ctx, stats=stats),
                 "ids": [_case_entry(i, {"outcome": "", "time": None}, ctx, stats)[:2]
                         for i in decision.get("ids", [])][:MAX_LISTED],
                 "result": decision.get("rerun_result"), "outcomes": []}
        if decision.get("rerun"):
            r_report = _junit.parse(raw / f"{name}-rerun.xml", root)
            for nid, case in sorted(r_report.get("cases", {}).items()):
                rerun["outcomes"].append(_case_entry(nid, case, ctx, stats)[:3])
            initial = {(c[0], c[1]): c[2] for c in cases}
            again = {(c[0], c[1]): c[2] for c in rerun["outcomes"]}
            rerun["classification"] = [
                {"test": b, "params": p, "initial": initial.get((b, p), "absent"), "rerun": again.get((b, p), "absent"),
                 "verdict": ("initial failure - diagnostic rerun passed - requires human classification"
                             if again.get((b, p)) == "passed" else "initial failure confirmed")}
                for b, p in rerun["ids"]]
    verification = verify_suite(name, parsed, cases, run_summary, junit_meta, skips_allowed)
    return {"suite": name, "job": catalogue.SUITES[name].job, "no_skip": catalogue.SUITES[name].no_skip,
            "manifest": {"path": f"ci/commercial/manifests/{name}.txt", "sha256": dig["sha256"],
                         "git_blob": dig["git_blob"], "tests": len(parsed["cases"]) if parsed else 0,
                         "minimum_cases": sum(parsed["cases"].values()) if parsed else 0},
            "run": run_summary, "junit": junit_meta, "cases": cases,
            "failures": failures[:MAX_LISTED], "failures_total": len(failures),
            "skips": skips[:MAX_LISTED], "skips_total": len(skips),
            "diagnostic_rerun": rerun, "verification": verification, "accepted": verification["accepted"]}


def tool_evidence(name: str, raw: Path) -> dict:
    record = _load_json(raw / f"tool-{name}.json")
    if record is None:
        return {"tool": name, "present": False, "met": False, "problems": ["no tool record (not run or crashed)"]}
    met = record.get("met") is True and record.get("tool") == name
    return {"tool": name, "present": True, "met": met, "expectation": catalogue.TOOLS[name],
            "exit_category": record.get("exit_category"), "timed_out": record.get("timed_out"),
            "seconds": record.get("seconds"), "observed": record.get("observed"),
            "problems": [] if met else ["expectation not met"]}


def build(job: str, raw: Path, root: Path, commit: str, secrets: list[str]) -> tuple[dict, dict]:
    ctx = sanitize.context(commit, allowed_hex=[os.environ.get("GITHUB_WORKFLOW_SHA", "")], secrets=secrets)
    stats: dict[str, int] = {}
    problems = []
    try:
        skips_allowed = load_skip_allowlist()
    except (OSError, ValueError) as exc:
        skips_allowed = {}
        problems.append(f"skip allowlist invalid: {sanitize.safe_text(str(exc), ctx)}")
    doc = {"schema": SCHEMA, "provenance": provenance(job, commit, ctx),
           "suites": [suite_evidence(s.name, raw, root, ctx, skips_allowed, stats)
                      for s in catalogue.job_suites(job)],
           "tools": [tool_evidence(t, raw) for t in catalogue.job_tools(job)]}
    prov = doc["provenance"]
    if prov["head"] != commit:
        problems.append("checked-out HEAD differs from the commit under verification")
    if not prov["workflow_blob"]:
        problems.append("the workflow file's Git blob could not be computed at the commit")
    if not prov["run_id"] or not prov["run_attempt"]:
        problems.append("run id or run attempt missing")
    problems += [f"suite {s['suite']} not accepted" for s in doc["suites"] if not s["accepted"]]
    problems += [f"tool {t['tool']} not met" for t in doc["tools"] if not t["met"]]
    if not doc["suites"] and not doc["tools"]:
        problems.append(f"unknown job {job}")
    doc["problems"] = problems
    doc["accepted"] = not problems
    doc["redactions"] = dict(sorted(stats.items()))
    return doc, ctx


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("build", "check-allowlists"))
    parser.add_argument("--job", choices=catalogue.JOBS)
    parser.add_argument("--raw", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--commit", default="")
    parser.add_argument("--root", type=Path, default=Path("candidate"))
    parser.add_argument("--secret-env", action="append", default=[])
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "check-allowlists":
        problems = check_allowlists(root)
        for p in problems:
            print(f"::error::{p}")
        return 1 if problems else 0
    if not (args.job and args.raw and args.out and SHA.fullmatch(args.commit)):
        parser.error("build needs --job, --raw, --out and a full lowercase 40-character --commit")
    secrets = [os.environ[n] for n in args.secret_env if os.environ.get(n)]
    doc, ctx = build(args.job, args.raw.resolve(), root, args.commit, secrets)
    residue = sanitize.scan_document(doc, ctx)
    if residue:
        for where in residue[:50]:
            print(f"::error::evidence: residue at {where.split(':', 1)[0]}; nothing is written")
        return 1
    text = json.dumps(doc, indent=1, sort_keys=False) + "\n"
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "evidence.json").write_bytes(text.encode("utf-8"))
    for s in doc["suites"]:
        v = s["verification"]
        print(f"{s['suite']}: {'ACCEPTED' if s['accepted'] else 'REJECTED'} {v['counts']}")
        for p in v["problems"]:
            print(f"::error::{s['suite']}: {p}")
        for key in ("missing", "under_count", "unexpected", "collection_errors", "unexpected_skips"):
            for item in v[key][:20]:
                print(f"  {key}: {item if isinstance(item, str) else ' '.join(map(str, item))}")
        for f in s["failures"][:50]:
            print(f"  {f['outcome']}: {f['test']}{f['params']} [{f['category']}] {f['first_line']}")
    for t in doc["tools"]:
        print(f"tool {t['tool']}: {'met' if t['met'] else 'NOT met'}")
    print(f"job {args.job}: {'ACCEPTED' if doc['accepted'] else 'REJECTED'}; redactions {doc['redactions']}")
    return 0 if doc["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
