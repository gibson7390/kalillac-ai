"""Run file generation and upload intake in a separate, limited process.

Not reachable from the application. run_generate(), run_inspect(), run_outline()
and run_edit() do the work of generate(), intake.inspect(), editing.outline()
and editing.edit() in a child Python process so that a
slow or hostile document can never hold a chat worker, exhaust the server's
memory or crash the API process:

  * hard wall-clock limit: the child is killed when it expires;
  * memory and CPU limits set by the child on itself before it touches any
    input, after which it also forbids itself any new process or thread
    (POSIX only: on Windows there is no equivalent here, so the time limit
    is the only bound; production runs on Linux);
  * a concurrency cap: beyond MAX_CONCURRENT the call is refused, not queued;
  * a minimal environment: the child receives no variable of the parent's
    except what Python needs to start, so no provider key, database
    credential or other secret is ever present in the process that parses
    customer files;
  * bounded output: the parent stops reading and kills the child past the cap;
  * nothing but a stable code crosses back on failure; the child's stderr is
    discarded.

Every failure is a WorkerError with a stable code. A refusal by the core
itself (a SpecError or IntakeError code) is passed through unchanged.
"""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading

from .generation import FORMATS, MAX_FILE_BYTES, GeneratedFile
from .intake import MAX_TEXT_CHARS, MAX_UPLOAD_BYTES, Inspected

MAX_CONCURRENT = 2
DEFAULT_TIMEOUT_SECONDS = 20
MAX_MEMORY_BYTES = 768 * 1024 * 1024
MAX_SPEC_BYTES = 4 * 1024 * 1024
# Header plus the largest payload either task can return (UTF-8 text is at
# most four bytes a character).
MAX_OUTPUT_BYTES = 64 * 1024 + max(MAX_FILE_BYTES, 4 * MAX_TEXT_CHARS)
_PACKAGE_PARENT = str(Path(__file__).resolve().parents[1])
_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
# The few variables Python needs to start on each platform. Nothing else is inherited.
_INHERITED = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")


def bind_process_launcher(interface):
    """Start every child of this module through `interface` from now on (Phase 4C.3B stage S4, lifecycle L-4).

    A process whose cryptographic authority is active cannot create a process at all, so its launcher binds this
    module to the helper broker's subprocess interface at startup, before the first request. `interface` must offer
    exactly what this module uses (Popen, PIPE, DEVNULL, TimeoutExpired). Unbound in such a process, every launch
    fails in the kernel and is reported as `worker_failed`: nothing is ever generated in the serving process."""
    global subprocess
    if any(not hasattr(interface, name) for name in ("Popen", "PIPE", "DEVNULL", "TimeoutExpired")):
        raise TypeError("process_launcher")
    subprocess = interface


class WorkerError(RuntimeError):
    """The isolated run failed or was refused. `code` is stable."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Reply:
    header: dict
    data: bytes = field(repr=False)


def _command():
    """The child: an isolated interpreter (-I: no environment variables, user
    site or current directory on its path) that can import only this
    package's parent directory and the installed libraries."""
    bootstrap = ("import sys; sys.path.insert(0, sys.argv[1]); "
                 "from kalillac_files import worker; worker.main()")
    return [sys.executable, "-I", "-c", bootstrap, _PACKAGE_PARENT]


def _environment():
    environment = {name: os.environ[name] for name in _INHERITED if name in os.environ}
    environment["RAYON_NUM_THREADS"] = "2"  # The typesetter's thread pool: small and fixed.
    # glibc reserves 64 MB of address space per malloc arena; under an address-space limit,
    # a few arenas on a many-core machine would exhaust it before any real work.
    environment["MALLOC_ARENA_MAX"] = "2"
    return environment


def _frame(header, payload=b""):
    encoded = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(encoded)) + encoded + payload


def _unframe(blob):
    if len(blob) < 4:
        raise WorkerError("worker_failed")
    (length,) = struct.unpack(">I", blob[:4])
    if not 2 <= length <= 64 * 1024 or len(blob) < 4 + length:
        raise WorkerError("worker_failed")
    try:
        header = json.loads(blob[4:4 + length].decode("utf-8"))
    except ValueError:
        raise WorkerError("worker_failed") from None
    if type(header) is not dict:
        raise WorkerError("worker_failed")
    return _Reply(header, blob[4 + length:])


def _run(header, payload, timeout_seconds, max_memory_bytes):
    if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 120:
        raise WorkerError("invalid_limits")
    if type(max_memory_bytes) is not int or not 64 * 1024 * 1024 <= max_memory_bytes <= 4 * 1024**3:
        raise WorkerError("invalid_limits")
    if not _SLOTS.acquire(blocking=False):
        raise WorkerError("busy")
    try:
        request = _frame({**header, "memory": max_memory_bytes, "cpu": int(timeout_seconds) + 2}, payload)
        try:
            process = subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, env=_environment(), cwd=_PACKAGE_PARENT,
                                       close_fds=True)
        except OSError:
            raise WorkerError("worker_failed") from None
        chunks, state = [], {"size": 0, "overflow": False}

        def feed():
            try:
                process.stdin.write(request)
                process.stdin.close()
            except OSError:
                pass  # The child ended early; its exit is reported below.

        def collect():
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    return
                state["size"] += len(chunk)
                if state["size"] > MAX_OUTPUT_BYTES:
                    state["overflow"] = True
                    process.kill()
                    return
                chunks.append(chunk)

        # From here on the child is always killed and reaped, and both pipes closed, whatever fails:
        # a thread that cannot start (either position), the wait, or an interruption (Codex audit D2).
        threads, timed_out, unstarted = [], False, False
        try:
            try:
                for target in (feed, collect):
                    thread = threading.Thread(target=target, daemon=True)
                    thread.start()
                    threads.append(thread)
            except RuntimeError:
                unstarted = True                   # "can't start new thread": nothing was waited for.
            else:
                try:
                    process.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            _reap(process, threads)
        if unstarted:
            raise WorkerError("worker_failed")
        if timed_out:
            raise WorkerError("timeout")
        if state["overflow"]:
            raise WorkerError("output_too_large")
        if process.returncode != 0:
            raise WorkerError("worker_failed")
        reply = _unframe(b"".join(chunks))
        if reply.header.get("ok") is not True:
            code = reply.header.get("code")
            raise WorkerError(code if type(code) is str and code.isascii() and 0 < len(code) <= 64 else "worker_failed")
        return reply
    finally:
        _SLOTS.release()


def _reap(process, threads):
    """Kill the child if it still runs, reap it, then release its threads and pipes. Never raises."""
    try:
        if process.poll() is None:
            process.kill()
    except OSError:
        pass
    process.wait()
    for thread in threads:
        thread.join(timeout=5)
    for stream in (process.stdin, process.stdout):
        try:
            stream.close()
        except OSError:
            pass


def run_generate(spec, format, timeout_seconds=DEFAULT_TIMEOUT_SECONDS, max_memory_bytes=MAX_MEMORY_BYTES):
    """generate(spec, format) in an isolated process: a GeneratedFile, or WorkerError."""
    if type(format) is not str or format not in FORMATS:
        raise WorkerError("unsupported_format")
    try:
        payload = json.dumps(spec, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise WorkerError("invalid_structure") from None
    if len(payload) > MAX_SPEC_BYTES:
        raise WorkerError("document_too_large")
    reply = _run({"task": "generate", "format": format}, payload, timeout_seconds, max_memory_bytes)
    filename, media_type = reply.header.get("filename"), reply.header.get("media_type")
    if type(filename) is not str or media_type != FORMATS[format][3] or not reply.data \
            or len(reply.data) > MAX_FILE_BYTES or not filename.endswith("." + FORMATS[format][2]):
        raise WorkerError("worker_failed")
    return GeneratedFile(filename, media_type, reply.data)


def run_inspect(data, declared_name=None, timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
                max_memory_bytes=MAX_MEMORY_BYTES):
    """intake.inspect(data, declared_name) in an isolated process: Inspected, or WorkerError."""
    _upload_checks(data, declared_name)
    reply = _run({"task": "inspect", "name": declared_name}, data, timeout_seconds, max_memory_bytes)
    kind, truncated, units = reply.header.get("kind"), reply.header.get("truncated"), reply.header.get("units")
    try:
        text = reply.data.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkerError("worker_failed") from None
    if type(kind) is not str or type(truncated) is not bool or type(units) is not int or len(text) > MAX_TEXT_CHARS:
        raise WorkerError("worker_failed")
    return Inspected(kind, text, truncated, units)


def run_image(data, declared_name=None, timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
              max_memory_bytes=MAX_MEMORY_BYTES):
    """images.sanitize(data, declared_name) in an isolated process: SanitizedImage, or WorkerError."""
    from .images import MAX_OUTPUT_BYTES, MAX_OUTPUT_SIDE, SanitizedImage
    _upload_checks(data, declared_name)
    reply = _run({"task": "image", "name": declared_name}, data, timeout_seconds, max_memory_bytes)
    kind, width, height = reply.header.get("kind"), reply.header.get("width"), reply.header.get("height")
    signature = {"png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff"}.get(kind)
    if signature is None or type(width) is not int or type(height) is not int \
            or not (1 <= width <= MAX_OUTPUT_SIDE and 1 <= height <= MAX_OUTPUT_SIDE) \
            or not reply.data.startswith(signature) or len(reply.data) > MAX_OUTPUT_BYTES:
        raise WorkerError("worker_failed")
    return SanitizedImage(kind, reply.data, width, height)


def _upload_checks(data, declared_name):
    if type(data) is not bytes:
        raise WorkerError("invalid_upload")
    if not data:
        raise WorkerError("empty_file")
    if len(data) > MAX_UPLOAD_BYTES:
        raise WorkerError("file_too_large")
    if declared_name is not None and (type(declared_name) is not str or len(declared_name) > 255):
        raise WorkerError("unsupported_type")


def run_outline(data, declared_name=None, timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
                max_memory_bytes=MAX_MEMORY_BYTES):
    """editing.outline(data, declared_name) in an isolated process: Outline, or WorkerError."""
    from .editing import MAX_OUTLINE_UNITS, Outline, Unit
    _upload_checks(data, declared_name)
    reply = _run({"task": "outline", "name": declared_name}, data, timeout_seconds, max_memory_bytes)
    try:
        body = json.loads(reply.data.decode("utf-8"))
        units = tuple(Unit(*unit) for unit in body["units"])
        kind, truncated = body["kind"], body["truncated"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise WorkerError("worker_failed") from None
    if kind not in ("docx", "pptx", "xlsx") or type(truncated) is not bool or len(units) > MAX_OUTLINE_UNITS \
            or not all(type(field) is str for unit in units for field in (unit.address, unit.kind, unit.text,
                                                                          unit.detail)):
        raise WorkerError("worker_failed")
    return Outline(kind, units, truncated)


def run_edit(data, declared_name, operations, track_changes=False, revision_date=None,
             timeout_seconds=DEFAULT_TIMEOUT_SECONDS, max_memory_bytes=MAX_MEMORY_BYTES, exact=False):
    """editing.edit(...) in an isolated process: a GeneratedFile (the edited copy), or WorkerError."""
    from .editing import MEDIA
    _upload_checks(data, declared_name)
    try:
        encoded = json.dumps(operations, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise WorkerError("invalid_edit") from None
    if len(encoded) > MAX_SPEC_BYTES:
        raise WorkerError("invalid_edit")
    if type(track_changes) is not bool or type(exact) is not bool or (
            revision_date is not None and (type(revision_date) is not str or len(revision_date) > 40)):
        raise WorkerError("invalid_edit")
    # The operations travel ahead of the file in the payload; the header only says where they end.
    reply = _run({"task": "edit", "name": declared_name, "operations": len(encoded), "track": track_changes,
                  "date": revision_date, "exact": exact}, encoded + data, timeout_seconds, max_memory_bytes)
    filename, media_type = reply.header.get("filename"), reply.header.get("media_type")
    extension = {media: kind for kind, media in MEDIA.items()}.get(media_type)
    if extension is None or type(filename) is not str or not filename.endswith("-edited." + extension) \
            or not reply.data or len(reply.data) > MAX_FILE_BYTES:
        raise WorkerError("worker_failed")
    return GeneratedFile(filename, media_type, reply.data)


# --- the child ------------------------------------------------------------------------------


def _limit_self(memory, cpu_seconds):
    try:
        import resource
    except ImportError:
        return  # Windows: the parent's wall-clock limit is the bound.
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _forbid_new_tasks():
    """From here on the child can start no process and no thread."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except (ImportError, ValueError, OSError):
        pass


def main():
    """Child entry point: one request on stdin, one reply on stdout."""
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    try:
        (length,) = struct.unpack(">I", stdin.read(4))
        header = json.loads(stdin.read(length).decode("utf-8"))
        _limit_self(int(header["memory"]), int(header["cpu"]))
        # openpyxl imports numpy when it is installed, and numpy starts
        # threads on import, which is forbidden below (it hangs or aborts).
        # Nothing here needs numpy: make the import fail cleanly.
        sys.modules["numpy"] = None
        if header.get("task") == "generate" and header.get("format") in ("pdf", "docx", "pptx"):
            # The typesetter (documents, and the cover artwork of Word files and decks) runs on a
            # small thread pool. It is started here, on
            # nothing but a constant, before any customer data is read; after
            # that no further thread or process can be created.
            from .typeset import warm_up
            warm_up()
        _forbid_new_tasks()
        payload = stdin.read(MAX_SPEC_BYTES + MAX_UPLOAD_BYTES + 1)
        from .intake import IntakeError, inspect
        from .images import ImageError
        from .generation import generate
        from .spec import SpecError
        try:
            if header["task"] == "generate":
                result = generate(json.loads(payload.decode("utf-8")), header["format"])
                reply = _frame({"ok": True, "filename": result.filename, "media_type": result.media_type}, result.data)
            elif header["task"] == "inspect":
                found = inspect(payload, header.get("name"))
                reply = _frame({"ok": True, "kind": found.kind, "truncated": found.truncated, "units": found.units},
                               found.text.encode("utf-8", "replace"))
            elif header["task"] == "image":
                from .images import sanitize
                found = sanitize(payload, header.get("name"))
                reply = _frame({"ok": True, "kind": found.kind, "width": found.width, "height": found.height},
                               found.data)
            elif header["task"] == "outline":
                from .editing import outline
                found = outline(payload, header.get("name"))
                body = {"kind": found.kind, "truncated": found.truncated,
                        "units": [[u.address, u.kind, u.text, u.detail] for u in found.units]}
                reply = _frame({"ok": True}, json.dumps(body, ensure_ascii=False).encode("utf-8"))
            elif header["task"] == "edit":
                from .editing import edit
                split = int(header["operations"])
                operations = json.loads(payload[:split].decode("utf-8"))
                result = edit(payload[split:], header.get("name"), operations, header.get("track") is True,
                              header.get("date"), exact=header.get("exact") is True)
                reply = _frame({"ok": True, "filename": result.filename, "media_type": result.media_type}, result.data)
            else:
                reply = _frame({"ok": False, "code": "worker_failed"})
        except (SpecError, IntakeError, ImageError) as refused:
            reply = _frame({"ok": False, "code": refused.code})
        except MemoryError:
            reply = _frame({"ok": False, "code": "out_of_memory"})
        except RecursionError:
            reply = _frame({"ok": False, "code": "unreadable_document"})
    except BaseException:
        # Never a traceback: it could carry document content.
        os._exit(3)
    stdout.write(reply)
    stdout.flush()
