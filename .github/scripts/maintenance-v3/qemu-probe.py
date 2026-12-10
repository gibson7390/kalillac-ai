"""Verify QEMU created a paused VM with the intended CPUs and block devices."""

import json
import subprocess
import sys


def run_probe(process):
    def receive():
        line = process.stdout.readline(32768)
        if not line:
            raise RuntimeError("QEMU closed QMP before completing startup")
        return json.loads(line)

    def send(command):
        process.stdin.write(json.dumps({"execute": command}) + "\n")
        process.stdin.flush()

    def execute(command):
        send(command)
        while True:
            reply = receive()
            if "return" in reply:
                return reply["return"]
            if "event" not in reply:
                raise RuntimeError(f"QMP rejected {command}")

    if "QMP" not in receive():
        raise RuntimeError("QEMU did not provide a QMP greeting")
    execute("qmp_capabilities")
    status = execute("query-status")
    if status["status"] != "prelaunch" or status["running"]:
        raise RuntimeError("QEMU did not start paused")
    if len(execute("query-cpus-fast")) != 2:
        raise RuntimeError("QEMU did not create two vCPUs")
    disks = sorted((item["inserted"]["drv"], item["inserted"]["ro"])
                   for item in execute("query-block") if "inserted" in item)
    if disks != [("qcow2", False), ("raw", True)]:
        raise RuntimeError("QEMU disk format or read-only media check failed")
    send("quit")
    if process.wait(timeout=3):
        raise RuntimeError("QEMU did not exit cleanly after the probe")


with subprocess.Popen(sys.argv[1:] + ["-S", "-qmp", "stdio"],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as qemu:
    try:
        run_probe(qemu)
    except RuntimeError as exc:
        raise SystemExit(f"QMP: {exc}") from None
    except (ValueError, KeyError, BrokenPipeError, subprocess.TimeoutExpired):
        raise SystemExit("QMP: invalid response or shutdown timeout") from None
    finally:
        if qemu.poll() is None:
            qemu.kill()
