"""Stage S4 launcher evidence (lifecycle L-7): the real controlled launcher, in its own process.

Usage: python -B key_launcher_child.py <port> '<json arguments>'

It calls the unchanged `kalillac_server.main()` with the real application, exactly as the deployment does. A daemon
thread started beforehand waits until the server answers on its port, then looks at the serving process from inside
it and prints one JSON line (`{"probe": ...}`), and finally asks the server to stop (SIGINT, an orderly shutdown).
The thread only observes and calls public entry points; it replaces nothing in the launcher or the application.

`arguments["fault"]` selects a start-up fault, applied before the launcher runs, for the refusal tests.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CANDIDATE), str(Path(__file__).resolve().parent)]

PORT = int(sys.argv[1])
ARGUMENTS = json.loads(sys.argv[2])
MAGIC = {"pdf": b"%PDF", "docx": b"PK", "xlsx": b"PK", "pptx": b"PK"}
BASELINE_HELPERS = None


def refused(call):
    """How an attempt to create a process ended: 'created' would be a failure of the boundary."""
    try:
        call()
    except PermissionError:
        return "EPERM"
    except BaseException as error:  # noqa: BLE001
        return type(error).__name__ + ":" + str(getattr(error, "errno", ""))
    return "created"


def _nothing():
    pass


def creation_attempts():
    def fork():
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)

    def spawn():
        pid = os.posix_spawn("/bin/true", ["/bin/true"], {})
        os.waitpid(pid, 0)

    def multi(method):
        def start():
            process = multiprocessing.get_context(method).Process(target=_nothing)
            process.start()
            process.join(10)
        return start
    return {"os.fork": refused(fork), "subprocess": refused(lambda: subprocess.run(["/bin/true"], check=False)),
            "os.posix_spawn": refused(spawn), "os.system": os.system("/bin/true") != 0,
            "multiprocessing.fork": refused(multi("fork")), "multiprocessing.spawn": refused(multi("spawn")),
            "multiprocessing.forkserver": refused(multi("forkserver"))}


def specifications():
    from test_file_generation import DOCUMENT, WORKBOOK
    from test_deck_design import EXECUTIVE_DECK
    return {"document": DOCUMENT, "workbook": WORKBOOK, "deck": EXECUTIVE_DECK}


def specification(name):
    """The synthetic specification for one format (CSV takes a workbook of exactly one sheet)."""
    from kalillac_files.generation import FORMATS
    spec = copy.deepcopy(specifications()[FORMATS[name][0]])
    if name == "csv":
        spec["sheets"] = spec["sheets"][:1]
    return spec


def worker_formats():
    """Every supported format through the bound worker, two at a time (the worker's own concurrency cap), each
    compared with the same specification generated before activation."""
    from kalillac_files import worker
    from kalillac_files.generation import FORMATS
    specs = specifications()
    order = sorted(FORMATS) * 2
    results, lock, errors = {}, threading.Lock(), []

    def run():
        while True:
            with lock:
                if not order:
                    return
                name = order.pop()
            try:
                made = worker.run_generate(specification(name), name, timeout_seconds=60)
                with lock:
                    results.setdefault(name, []).append(hashlib.sha256(made.data).hexdigest()
                                                        if made.data.startswith(MAGIC.get(name, b"")) else "bad-magic")
            except worker.WorkerError as error:
                with lock:
                    errors.append(name + ":" + error.code)
    threads = [threading.Thread(target=run) for _ in range(worker.MAX_CONCURRENT)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)
    return {"formats": {name: len(digests) for name, digests in sorted(results.items())}, "errors": errors,
            "digests": {name: sorted(set(digests)) for name, digests in results.items()}}


MARK = "KALILLACSYNTHETICMARK"


def _image():
    import io
    from PIL import Image
    buffer = io.BytesIO()
    image = Image.new("RGB", (12, 8), (10, 20, 30))
    image.putpixel((3, 4), (200, 100, 50))
    image.save(buffer, "PNG")
    return buffer.getvalue()


def helper_results(baseline):
    """The worker's other tasks, each reduced to a comparable functional result (never only its type): inspection
    (kind, text, truncation, units) of every format, the Word outline, a real edit (a word replaced, then the edited
    file inspected), a spreadsheet cell edit, and an image sanitized (kind, size, content digest). Run once before
    activation with the standard launcher and once through the broker: the two must be equal."""
    from kalillac_files import worker
    out = {}

    def safely(call):
        try:
            return call()
        except worker.WorkerError as error:
            return "code:" + error.code
    for name in ("pdf", "docx", "xlsx", "pptx", "md", "txt", "csv", "json"):
        out["inspect." + name] = safely(lambda: _inspected(worker.run_inspect(baseline[name], "file." + name)))
    out["outline.docx"] = safely(lambda: _outline(worker.run_outline(baseline["docx"], "file.docx")))
    text = worker.run_inspect(baseline["docx"], "file.docx").text
    word = next(token for token in text.split() if token.isalpha() and len(token) >= 5)
    out["edit.word"] = word

    def edited_docx():
        made = worker.run_edit(baseline["docx"], "file.docx", [{"op": "replace_text", "find": word, "replace": MARK}])
        again = worker.run_inspect(made.data, made.filename)
        return {"filename": made.filename, "mark_present": MARK in again.text,
                "replaced": text.count(word) - again.text.count(word)}
    out["edit.docx"] = safely(edited_docx)

    def edited_xlsx():
        # The synthetic workbook's "Inputs" sheet (test_file_generation.WORKBOOK): its principal set to a marker value.
        made = worker.run_edit(baseline["xlsx"], "file.xlsx", [{"op": "set_cell", "at": "Inputs!B2", "value": 314159}])
        before = worker.run_inspect(baseline["xlsx"], "file.xlsx").text
        return {"filename": made.filename, "mark_present": "314159" in worker.run_inspect(made.data, made.filename).text
                and "314159" not in before}
    out["edit.xlsx"] = safely(edited_xlsx)
    out["image.png"] = safely(lambda: _image_result(worker.run_image(_image(), "image.png")))
    return out


def _inspected(result):
    return {"kind": result.kind, "text_sha256": hashlib.sha256(result.text.encode()).hexdigest(),
            "truncated": result.truncated, "units": result.units}


def _outline(result):
    return {"kind": result.kind, "units": json.loads(json.dumps(result.units, default=str)),
            "truncated": result.truncated}


def _image_result(result):
    return {"kind": result.kind, "width": result.width, "height": result.height,
            "data_sha256": hashlib.sha256(result.data).hexdigest()}


def brokered_cancellation(process):
    """Explicit cancellation of a helper through the broker: the worker's own child, started through the broker's
    interface and waiting for its request, is killed through that interface; the broker reaps it and holds nothing."""
    from kalillac_files import worker
    interface = process.broker.subprocess_interface()
    child = interface.Popen(worker._command(), stdin=interface.PIPE, stdout=interface.PIPE,
                            stderr=interface.DEVNULL, env=worker._environment(), cwd=worker._PACKAGE_PARENT,
                            close_fds=True)
    time.sleep(0.3)
    during = process.broker.resources()
    running = child.poll() is None
    child.kill()
    code = child.wait(timeout=10)
    for stream in (child.stdin, child.stdout):
        try:
            stream.close()
        except OSError:
            pass
    deadline = time.monotonic() + 5
    after = process.broker.resources()
    while (after["children"] or after["requests"] or after["held_descriptors"]) and time.monotonic() < deadline:
        time.sleep(0.05)
        after = process.broker.resources()
    return {"running_before_cancel": running, "children_during": during["children"], "returncode": code,
            "resources_after": after}


def probe(baseline):
    from kalillac_files import worker
    from kalillac_keys import runtime
    from kalillac_keys.process import lifecycle_established
    out = {}
    service = runtime.installed()
    out["installed"] = service is not None
    out["established"] = lifecycle_established()
    process = service._process
    out["epoch"] = process.current_epoch().hex()
    out["broker_pid"] = process.broker.pid
    out["broker_is_child"] = Path(f"/proc/{process.broker.pid}/stat").read_text().split()[3] == str(os.getpid())
    out["broker_cmdline"] = Path(f"/proc/{process.broker.pid}/cmdline").read_text().split("\0")[1:3]
    out["no_new_privileges"] = [line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                                if line.startswith("NoNewPrivs")]
    out["seccomp"] = [line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                      if line.startswith("Seccomp:")]
    out["creation"] = creation_attempts()
    thread = threading.Thread(target=_nothing)
    thread.start()
    thread.join(5)
    out["threads_still_start"] = not thread.is_alive()
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=10) as response:
        out["health"] = response.status
    out["worker_bound"] = worker.subprocess is not subprocess
    generated = worker_formats()
    out["worker"] = {"formats": generated["formats"], "errors": generated["errors"]}
    out["worker_matches_pre_activation"] = {
        name: digests == [hashlib.sha256(baseline[name]).hexdigest()] for name, digests in generated["digests"].items()}
    out["helpers"] = helper_results(baseline)
    out["helpers_match_pre_activation"] = out["helpers"] == BASELINE_HELPERS
    out["cancellation"] = brokered_cancellation(process)
    out["after_cancellation"] = worker.run_generate(copy.deepcopy(specifications()["document"]), "txt").data == \
        baseline["txt"]
    # A deadline: the child is killed through the broker and reported as a timeout; the next call works.
    specs = specifications()
    try:
        worker.run_generate(copy.deepcopy(specs["document"]), "pdf", timeout_seconds=0.001)
        out["deadline"] = "completed"
    except worker.WorkerError as error:
        out["deadline"] = error.code
    out["after_deadline"] = worker.run_generate(copy.deepcopy(specs["document"]), "txt").data == baseline["txt"]
    # Beyond the concurrency cap a call is refused, not queued (unchanged behaviour through the broker).
    out["resources_after"] = process.broker.resources()
    # Unbound: the standard library's launcher in this process. It fails closed; nothing runs here.
    bound = worker.subprocess
    worker.subprocess = subprocess
    try:
        worker.run_generate(copy.deepcopy(specs["document"]), "txt")
        out["unbound"] = "generated"
    except worker.WorkerError as error:
        out["unbound"] = error.code
    worker.subprocess = bound
    out["rebound"] = worker.run_generate(copy.deepcopy(specs["document"]), "md").data == baseline["md"]
    # The account-key service of this serving process, for one synthetic account.
    if ARGUMENTS.get("account"):
        account = uuid.UUID(ARGUMENTS["account"])
        state = service.ensure(account)
        out["key_state"] = [state.write_dek_version, state.key_state_generation]
        out["key_tag"] = hmac.new(service.write_key(account)[1], b"kalillac s4 test probe", hashlib.sha256).hexdigest()[:16]
    # Broker loss: every further launch refuses; the broker is not replaced.
    if ARGUMENTS.get("kill_broker"):
        os.kill(process.broker.pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not process.broker.lost and time.monotonic() < deadline:
            time.sleep(0.05)
        out["broker_lost"] = process.broker.lost
        try:
            worker.run_generate(copy.deepcopy(specs["document"]), "txt")
            out["after_broker_loss"] = "generated"
        except worker.WorkerError as error:
            out["after_broker_loss"] = error.code
        out["broker_pid_after_loss"] = process.broker.pid == out["broker_pid"]
        out["service_still_answers"] = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=10).status
    return out


def probe_off(baseline):
    """With account keys off: nothing of this stage is loaded, and the process behaves as it always did."""
    from kalillac_files import worker
    from kalillac_keys import runtime
    # Every top-level kalillac package this process has loaded: the test compares it with the fenced ones.
    out = {"installed": runtime.installed() is not None,
           "packages_loaded": sorted({name.split(".")[0] for name in sys.modules if name.startswith("kalillac_")}),
           "key_process_loaded": "kalillac_keys.process" in sys.modules}

    def fork():
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
    out["os.fork"] = refused(fork)
    out["seccomp"] = [line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                      if line.startswith("Seccomp:")]
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=10) as response:
        out["health"] = response.status
    out["worker_uses_the_standard_launcher"] = worker.subprocess is subprocess
    out["worker_generates"] = worker.run_generate(copy.deepcopy(specifications()["document"]), "txt").data == baseline["txt"]
    return out


def watch(baseline):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    try:
        result = {"probe": probe_off(baseline) if ARGUMENTS.get("probe") == "off" else probe(baseline)}
    except BaseException as error:  # noqa: BLE001
        result = {"probe_error": type(error).__name__ + ":" + str(error)[:300]}
    print(json.dumps(result), flush=True)
    stop_server()


def stop_server():
    # An orderly stop, exactly what the server does when its supervisor asks it to end: the launcher then drains,
    # releases its singleton, closes the broker and returns its exit status.
    import gc
    import uvicorn
    for candidate in gc.get_objects():
        if isinstance(candidate, uvicorn.Server):
            candidate.should_exit = True


def watch_unexpected():
    """No probe was asked for: this launch is expected to end by itself (a refusal). If it serves instead, say so
    and stop it, so the caller sees a served launch at once and not a timeout."""
    while True:
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    print(json.dumps({"served_unexpectedly": True}), flush=True)
    stop_server()


def baseline_documents():
    """Every format generated in this process before activation (the reference the brokered output must equal)."""
    from kalillac_files.generation import FORMATS, generate
    specs = specifications()
    return {name: generate(specification(name), name).data for name in FORMATS}


def apply_fault(fault):
    if fault == "activated_first":
        # Something activated the authority before the launcher's sequence: the order cannot be shown.
        import kalillac_keys.process as process
        process._authority.process_authority()
    elif fault == "broker_interpreter_missing":
        # The broker is a fresh interpreter of this installation; here there is none to start.
        sys.executable = "/nonexistent/kalillac-s4/python"
    elif fault == "unsupported_platform":
        import kalillac_keys.process as process

        class Platform:
            platform = "win32"
        process.sys = Platform()
    elif fault == "boundary_refused":
        import kalillac_keys.process as process
        real = process._authority

        class Refusing:
            BudgetUnavailable = real.BudgetUnavailable
            lifecycle_established = staticmethod(real.lifecycle_established)

            @staticmethod
            def process_authority():
                raise real.BudgetUnavailable("lifecycle_unenforced")
        process._authority = Refusing()
    elif fault:
        raise SystemExit("unknown fault")


if __name__ == "__main__":
    import kalillac_server
    apply_fault(ARGUMENTS.get("fault"))
    if ARGUMENTS.get("probe"):
        documents = baseline_documents()
        if ARGUMENTS.get("probe") is True:
            # The helper tasks before activation, through the standard launcher (process creation is still allowed).
            BASELINE_HELPERS = helper_results(documents)
        threading.Thread(target=watch, args=(documents,), daemon=True).start()
    else:
        threading.Thread(target=watch_unexpected, daemon=True).start()
    code = kalillac_server.main(["--deployment-id", ARGUMENTS.get("deployment", "s4-launcher"), "--port", str(PORT),
                                 *ARGUMENTS.get("argv", [])])
    if "kalillac_keys.process" in sys.modules:
        from kalillac_keys.process import lifecycle_established
        established = lifecycle_established()
    else:
        established = False                      # the key start-up never ran: nothing was loaded or activated
    print(json.dumps({"exit": code, "established_at_exit": established}), flush=True)
    sys.exit(code)
