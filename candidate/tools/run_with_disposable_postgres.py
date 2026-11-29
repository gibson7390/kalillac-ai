"""Run a command against a fresh disposable PostgreSQL 16 cluster, then stop and remove it (tests only).

The cluster is created by initdb from KALILLAC_GOVERNED_PGBIN under /tmp (prefix kalillac-e0x-s2-), bound to 127.0.0.1
on a free port with statement logging; TCP connections use SCRAM (a random disposable superuser password), except the
governed suites' synthetic nd5 database, and the private socket uses trust. The command receives
KALILLAC_REGISTRATION_TEST_POSTGRES_URL (the admin URL the application's PostgreSQL fixtures expect) and
KALILLAC_GOVERNED_SERVER_LOG. No existing database is touched. Exit status is the command's.

Usage: python tools/run_with_disposable_postgres.py [--keep-log PATH] [--record PATH] -- <command> [args...]
--record writes the endpoint and its sanitized configuration (never the generated password) as JSON, and
rewrites it after teardown with `removed` verified on disk.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from governed_pg_support import Cluster  # noqa: E402


def main(argv: list[str]) -> int:
    keep_log = record = None
    while argv[:1] in (["--keep-log"], ["--record"]):
        if argv[0] == "--keep-log":
            keep_log = argv[1]
        else:
            record = argv[1]
        argv = argv[2:]
    if argv[:1] != ["--"] or len(argv) < 2:
        print(__doc__)
        return 2
    pgbin = os.environ.get("KALILLAC_GOVERNED_PGBIN")
    if not pgbin:
        print("KALILLAC_GOVERNED_PGBIN is required", file=sys.stderr)
        return 2
    cluster = Cluster(pgbin)
    if record:
        cluster.write_record(record)
    try:
        env = dict(os.environ, KALILLAC_REGISTRATION_TEST_POSTGRES_URL=cluster.admin_url,
                   KALILLAC_GOVERNED_SERVER_LOG=cluster.log)
        print(f"disposable cluster: {cluster.dir} port {cluster.port}", flush=True)
        return subprocess.run(argv[1:], env=env).returncode
    finally:
        try:
            cluster.stop()
        finally:
            if keep_log and os.path.exists(cluster.log):
                shutil.copy(cluster.log, keep_log)
            cluster.remove()
            if record:
                cluster.write_teardown_record(record)           # `removed` verified after teardown
            print(f"disposable cluster removed: {not os.path.exists(cluster.dir)}", flush=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
