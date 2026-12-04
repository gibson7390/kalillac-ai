"""The workflow file, the catalogue and the summary agree; the summary recomputes verdicts (stdlib unittest)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import catalogue  # noqa: E402
import evidence  # noqa: E402
import manifest  # noqa: E402
import summarize  # noqa: E402

REPO = HERE.parents[2]
WORKFLOW = (REPO / evidence.WORKFLOW).read_text(encoding="utf-8")


class WorkflowTest(unittest.TestCase):
    def test_jobs_match_the_summary_and_every_job_has_a_timeout(self):
        body = WORKFLOW.split("\njobs:\n", 1)[1]
        jobs = re.findall(r"^  ([a-z0-9-]+):$", body, re.M)
        self.assertEqual(set(jobs), set(summarize.WORKFLOW_JOBS) | {"summary"})
        blocks = re.split(r"^  [a-z0-9-]+:$", body, flags=re.M)[1:]
        for name, block in zip(jobs, blocks):
            self.assertRegex(block, r"\n    timeout-minutes: \d+\n", name)
        needs = body.split("\n  summary:\n", 1)[1].split("if:", 1)[0]
        for job in summarize.WORKFLOW_JOBS:
            self.assertIn(f"      - {job}\n", needs)

    def test_every_suite_tool_and_job_artifact_is_wired(self):
        for name in catalogue.SUITES:
            if not name.startswith("postgres-shard-"):
                self.assertRegex(WORKFLOW, rf"--suite {re.escape(name)}\s", name)
        for name in catalogue.TOOLS:
            self.assertRegex(WORKFLOW, rf"--tool {re.escape(name)}\s", name)
        for job in catalogue.JOBS:
            if not job.startswith("postgres-shard-"):
                self.assertIn(f"name: commercial-{job}\n", WORKFLOW, job)
                self.assertIn(f"evidence.py build --job {job} ", WORKFLOW, job)
        self.assertIn(f"shard: [{', '.join(str(k) for k in range(1, catalogue.SHARDS + 1))}]", WORKFLOW)

    def test_actions_are_pinned_credentials_dropped_and_runs_serialized(self):
        for line in re.findall(r"^\s*(?:-\s+)?uses:.*$", WORKFLOW, re.M):
            self.assertRegex(line, r"uses:\s+[\w.-]+/[\w./-]+@[0-9a-f]{40}(\s|$)")
        self.assertEqual(WORKFLOW.count("actions/checkout@"), WORKFLOW.count("persist-credentials: false"))
        self.assertIn("permissions:\n  contents: read\n", WORKFLOW)
        self.assertIn("concurrency:\n  group: commercial-backend-verification\n  cancel-in-progress: false\n",
                      WORKFLOW)
        self.assertNotIn("pull_request", WORKFLOW)
        self.assertNotIn("secrets.", WORKFLOW)
        self.assertNotIn("docker", WORKFLOW)

    def test_only_evidence_and_summary_files_are_uploaded(self):
        paths = re.findall(r"uses: actions/upload-artifact@\S+.*?\n\s+with:\n(.*?)(?:\n\n|\n  [a-z]|\Z)",
                           WORKFLOW, re.S)
        uploaded = set(re.findall(r"commercial-publish/([\w.]+)", "".join(paths)))
        self.assertEqual(uploaded, {"evidence.json", "summary.json", "summary.md"})
        self.assertNotIn("--keep-log", WORKFLOW)
        self.assertNotIn("--record", WORKFLOW)


def _head() -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPO).stdout.strip()


class SummaryRecomputationTest(unittest.TestCase):
    """A passing admin-privileges evidence is accepted; tampering with its cases is caught by the recomputation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self.tmp.name) / "raw"
        self.raw.mkdir()
        self.saved = {k: os.environ.get(k) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_WORKFLOW_SHA")}
        os.environ.update(GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="1", GITHUB_WORKFLOW_SHA="ab" * 20)
        parsed, _ = manifest.load("admin-privileges")
        cases = "".join(
            f'<testcase classname="{b.split("::")[0][:-3].replace("/", ".")}" name="{b.split("::")[-1]}" time="1"/>'
            for b in parsed["cases"])
        (self.raw / "admin-privileges.xml").write_text(
            f'<testsuites><testsuite tests="{len(parsed["cases"])}" failures="0" errors="0" skipped="0">{cases}'
            "</testsuite></testsuites>", encoding="utf-8")
        run = {"files": parsed["files"], "deselect": [], "missing_paths": [], "environment_problems": [],
               "environment": dict(catalogue.SUITES["admin-privileges"].env),
               "initial": {"exit": 0, "exit_category": "all-passed", "timed_out": False, "seconds": 3.0},
               "rerun": {"rerun": False, "ids": [], "reason": "initial run passed"}}
        (self.raw / "admin-privileges.run.json").write_text(json.dumps(run), encoding="utf-8")

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _account(self, doc):
        directory = Path(self.tmp.name) / "artifact"
        directory.mkdir(exist_ok=True)
        (directory / "evidence.json").write_text(json.dumps(doc), encoding="utf-8")
        prov = doc["provenance"]
        expect = {k: prov[k] for k in ("commit", "head", "run_id", "workflow_sha", "workflow_blob", "ci_digest",
                                       "manifest_digest")}
        return summarize.account_job("admin-privileges", directory, expect)

    def test_accepted_then_tampering_is_detected(self):
        head = _head()
        doc, _ = evidence.build("admin-privileges", self.raw, REPO / "candidate", head, [])
        self.assertTrue(doc["accepted"], doc["problems"])
        self.assertEqual(self._account(doc)["problems"], [])
        doc["suites"][0]["cases"].pop()                       # a passing subset, still claiming acceptance
        problems = self._account(doc)["problems"]
        self.assertTrue(any("mandatory test(s) not collected" in p for p in problems), problems)
        self.assertTrue(any("disagrees with the recomputation" in p for p in problems), problems)
        doc["provenance"]["run_attempt"] = "2"
        self.assertTrue(any("re-run attempts" in p for p in self._account(doc)["problems"]))

    def test_missing_evidence_is_a_rejection(self):
        entry = summarize.account_job("admin-privileges", Path(self.tmp.name) / "absent", {})
        self.assertTrue(entry["problems"])


if __name__ == "__main__":
    unittest.main()
