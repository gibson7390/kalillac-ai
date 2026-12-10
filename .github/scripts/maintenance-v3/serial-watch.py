"""Run a bounded guest command and stream only allowlisted serial records."""

import re
import signal
import subprocess
import sys
import time
from pathlib import Path


RECORD = re.compile(rb"MAINT_CI (CHECK|DIAG|STAGE|RESULT|TOOL) [a-zA-Z0-9 ._:+~=-]{1,150}")
MAX_RECORDS = 200


def run(console, observed, stderr, command):
    offset = 0
    pending = b""
    clipped = False
    count = 0

    def drain():
        nonlocal offset, pending, clipped, count
        if not console.exists():
            return
        with console.open("rb") as source:
            source.seek(offset)
            while chunk := source.read(8192):
                offset += len(chunk)
                lines = chunk.split(b"\n")
                lines[0] = pending + lines[0]
                for idx, line in enumerate(lines[:-1]):
                    if (idx != 0 or not clipped) and RECORD.fullmatch(line.rstrip(b"\r")):
                        count += 1
                        if count <= MAX_RECORDS:
                            record = line.rstrip(b"\r").decode("ascii")
                            print(record, flush=True)
                            print(record, file=observed, flush=True)
                clipped = (clipped and len(lines) == 1) or len(lines[-1]) > 256
                pending = b"" if clipped else lines[-1]

    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stderr, stderr=stderr) as guest:
        try:
            while guest.poll() is None:
                drain()
                time.sleep(0.25)
            drain()
        finally:
            if guest.poll() is None:
                guest.terminate()
                guest.wait()
        if count > MAX_RECORDS:
            print("MAINT_CI DIAG host serial-record-limit-exceeded", flush=True)
            return 125
        return guest.returncode if guest.returncode >= 0 else 128 - guest.returncode


def stopped(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)
    try:
        with Path(sys.argv[2]).open("w", encoding="ascii") as observed, Path(sys.argv[3]).open("wb") as stderr:
            raise SystemExit(run(Path(sys.argv[1]), observed, stderr, sys.argv[4:]))
    except OSError as error:
        print(f"MAINT_CI DIAG host serial-supervision-io-failed errno={error.errno or 0}", flush=True)
        raise SystemExit(125) from None
