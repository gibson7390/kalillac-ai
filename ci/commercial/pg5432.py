"""A disposable PostgreSQL 16 server on 127.0.0.1:5432 from the runner image's binaries (stdlib only).

Used by the provider-ceilings job (tests/test_provider_controls_postgres.py requires exactly 127.0.0.1:5432) and the
subscription-postgres job (the subscription-foundation tools and suites expect a server there), instead of a
`postgres:16` container: no image is pulled (nothing unpinned), the password is generated per run, and the server
is the same PostgreSQL 16 build every other job uses.

    python ci/commercial/pg5432.py start --dir DIR --password-env NAME
    python ci/commercial/pg5432.py stop  --dir DIR

DIR must not exist (created with mode 0700, outside the workspace; never uploaded). The superuser is `postgres`;
TCP and the private socket require SCRAM with the password from environment variable NAME (written to a 0600 file
only for initdb, then deleted). The server listens on 127.0.0.1 only; nothing is printed but the version, the
endpoint and readiness. `stop` stops the server and removes DIR.
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

PORT = 5432
HOST = "127.0.0.1"


def _pgbin() -> Path:
    pgbin = Path(os.environ.get("KALILLAC_GOVERNED_PGBIN", "/usr/lib/postgresql/16/bin"))
    for tool in ("initdb", "pg_ctl", "postgres", "pg_isready"):
        if not os.access(pgbin / tool, os.X_OK):
            raise SystemExit(f"{tool} missing in {pgbin}")
    return pgbin


def _port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex((HOST, PORT)) == 0


def start(directory: Path, password_env: str) -> int:
    password = os.environ.get(password_env, "")
    if len(password) < 24:
        print(f"{password_env} must hold a generated password of at least 24 characters")
        return 1
    if any(k.startswith("PG") for k in os.environ):
        print("ambient libpq (PG*) variables are set")
        return 1
    if _port_in_use():
        print(f"{HOST}:{PORT} is already in use")
        return 1
    pgbin = _pgbin()
    old = os.umask(0o077)
    try:
        directory.mkdir(mode=0o700)
        (directory / "socket").mkdir(mode=0o700)
        pwfile = directory / "pwfile"
        fd = os.open(pwfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(password + "\n")
        try:
            subprocess.run([str(pgbin / "initdb"), "-D", str(directory / "data"), "-U", "postgres",
                            "--auth-host=scram-sha-256", "--auth-local=scram-sha-256", f"--pwfile={pwfile}",
                            "--encoding=UTF8", "--locale=C.UTF-8"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            pwfile.unlink()
        options = (f"-c listen_addresses={HOST} -c port={PORT} -c unix_socket_directories={directory / 'socket'} "
                   "-c ssl=off")
        subprocess.run([str(pgbin / "pg_ctl"), "-D", str(directory / "data"), "-l", str(directory / "server.log"),
                        "-o", options, "-w", "-t", "60", "start"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        os.umask(old)
    for _ in range(60):
        if subprocess.run([str(pgbin / "pg_isready"), "-h", HOST, "-p", str(PORT)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            version = subprocess.run([str(pgbin / "postgres"), "--version"], capture_output=True, text=True).stdout
            print(f"{version.strip()} ready on {HOST}:{PORT}")
            return 0
        time.sleep(1)
    print("the server did not become ready")
    return 1


def stop(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    pgbin = _pgbin()
    if (directory / "data" / "postmaster.pid").exists():
        subprocess.run([str(pgbin / "pg_ctl"), "-D", str(directory / "data"), "-m", "immediate", "-w", "stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(directory, ignore_errors=True)
    print(f"disposable server removed: {not directory.exists()}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("start", "stop"))
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--password-env")
    args = parser.parse_args(argv)
    if args.command == "start":
        if not args.password_env:
            parser.error("start needs --password-env")
        return start(args.dir, args.password_env)
    return stop(args.dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
