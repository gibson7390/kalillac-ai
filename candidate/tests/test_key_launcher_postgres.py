"""Stage S4, lifecycle L-1 to L-7: the real controlled launcher, the real application and the real document worker.

Each case starts `kalillac_server.main()` in its own process (tests/key_launcher_child.py) with account keys on,
against a disposable PostgreSQL 16 database as the runtime login, and looks at the serving process from inside it:

* the start-up order (keyring, broker before activation, boundary verified, checks, worker bound) and readiness only
  afterwards;
* every way of creating a process refused in the serving process, while threads still start;
* every supported document format, and the worker's other tasks, generated through the broker, concurrently, with
  output equal to the same specification generated before activation;
* a deadline, an unbound worker, and the loss of the broker each failing closed;
* a restart giving a new broker and a new epoch with the earlier key still readable;
* every misconfiguration refused before activation, with a non-zero exit and nothing left running.

"Target" here is this development host's launcher and interpreter (WSL2, the application's own virtual environment).
The production image is verified the same way when it exists; that is a remaining requirement, not claimed here.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from test_account_keys_isolation import AUTHORITY, BROKER, FOUNDATION
from test_account_keys_postgres import key_rows
from test_account_keys_service_postgres import (keyed, keyring_document, register, run, world, wraps,  # noqa: F401
                                                 write_keyring)
from test_v1_login_postgres import customer

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the process boundary exists on Linux only")

CANDIDATE = Path(__file__).resolve().parents[1]
CHILD = Path(__file__).with_name("key_launcher_child.py")
pytest.importorskip("typst")
pytest.importorskip("docx")
pytest.importorskip("openpyxl")
pytest.importorskip("pptx")
FORMATS = {"csv": 2, "docx": 2, "json": 2, "md": 2, "pdf": 2, "pptx": 2, "txt": 2, "xlsx": 2}
CREATION = {"os.fork": "EPERM", "subprocess": "EPERM", "os.posix_spawn": "EPERM", "os.system": True,
            "multiprocessing.fork": "EPERM", "multiprocessing.spawn": "EPERM", "multiprocessing.forkserver": "EPERM"}


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def launch(w, path, tmp_path, arguments, **extra):
    """Run the launcher child to its end; returns (exit status, stdout lines, parsed JSON lines)."""
    env = {name: value for name, value in os.environ.items()
           if name not in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_CMD_ARGS", "UVICORN_RELOAD")}
    env.pop("KALILLAC_DATABASE_URL", None)
    url = w.runtime_engine.url
    # Enabled mode uses the governed engine: the component settings of one literal address and an explicit sslmode.
    env.update(KALILLAC_ACCOUNT_KEYS="1", KALILLAC_DB_ENABLED="true", KALILLAC_DB_HOST="127.0.0.1",
               KALILLAC_DB_HOSTADDR="127.0.0.1", KALILLAC_DB_PORT=str(url.port), KALILLAC_DB_NAME=url.database,
               KALILLAC_DB_USER=url.username, KALILLAC_DB_PASSWORD=url.password, KALILLAC_DB_SSLMODE="disable",
               KALILLAC_CONTENT_KEYRING_FILE=str(path), KALILLAC_CONTENT_KEYRING_SYNTHETIC="1",
               KALILLAC_SINGLETON_LOCK_DIRECTORY=str(tmp_path / "locks"), PYTHONDONTWRITEBYTECODE="1")
    env.update(extra)
    done = subprocess.run([sys.executable, "-B", str(CHILD), str(free_port()), json.dumps(arguments)], env=env,
                          capture_output=True, text=True, timeout=600, cwd=str(CANDIDATE))
    lines = done.stdout.splitlines()
    parsed = [json.loads(line) for line in lines if line.startswith("{")]
    # The launcher's own lines. The application prints one banner line when it is imported (before activation), and
    # the server logs requests; neither belongs to the launcher.
    own = [line for line in lines if not line.startswith(("{", "INFO:")) and line != "Loading Kalillac AI..."]
    return done.returncode, own, parsed, done.stderr


def brokers():
    """Broker interpreters of this test's launcher children that are still running."""
    found = subprocess.run(["pgrep", "-f", BROKER], capture_output=True, text=True)
    return [pid for pid in found.stdout.split() if pid]


def test_the_serving_process_starts_in_order_and_generates_every_format_through_the_broker(keyed, tmp_path):  # noqa: F811
    w, path, _document = keyed
    user, _ = customer(w)
    before = brokers()
    status, lines, parsed, stderr = launch(w, path, tmp_path, {"probe": True, "account": str(user)})
    assert status == 0, (lines, stderr[-3000:])
    # The key start-up is announced before the singleton is announced and before the server exists.
    assert lines.index("ACCOUNT_KEYS_STARTED keyring=synthetic") < lines.index("SINGLETON_LOCK_ACQUIRED")
    probe = next(item["probe"] for item in parsed if "probe" in item)
    assert probe["installed"] and probe["established"] and probe["health"] == 200
    assert probe["no_new_privileges"] == ["1"] and probe["seccomp"] == ["2"]
    assert probe["broker_is_child"] and probe["broker_cmdline"] == ["-I", "-B"]
    # No process of any kind can be created by the serving process; threads still start.
    assert probe["creation"] == CREATION and probe["threads_still_start"]
    # Every supported format twice, two at a time, through the bound worker, equal to the pre-activation output.
    assert probe["worker_bound"] and probe["worker"] == {"formats": FORMATS, "errors": []}
    assert set(probe["worker_matches_pre_activation"]) == set(FORMATS)
    assert all(probe["worker_matches_pre_activation"][name] for name in ("md", "txt", "csv", "json"))
    # The other tasks give exactly the functional results they give before activation, and real ones: every format
    # inspected, a Word outline, a word replaced in a Word file and a cell set in a workbook (each found again by
    # inspecting the edited file), and a sanitized image of the right size.
    helpers = probe["helpers"]
    assert probe["helpers_match_pre_activation"], "S4-WORKER-HELPERS"
    assert not [k for k, v in helpers.items() if isinstance(v, str) and v.startswith("code:")], helpers
    assert all(helpers["inspect." + name]["kind"] and helpers["inspect." + name]["units"] is not None
               for name in FORMATS)
    assert helpers["outline.docx"]["units"] and helpers["edit.docx"]["mark_present"] is True
    assert helpers["edit.docx"]["replaced"] >= 1 and helpers["edit.xlsx"]["mark_present"] is True
    assert helpers["image.png"]["width"] == 12 and helpers["image.png"]["height"] == 8
    # An explicit cancellation through the broker: the running helper is killed and reaped; nothing is left held.
    cancellation = probe["cancellation"]
    assert cancellation["running_before_cancel"] and cancellation["children_during"] == 1, "S4-BROKER-CANCEL"
    assert cancellation["returncode"] == -9
    assert cancellation["resources_after"] == {"requests": 0, "children": 0, "held_descriptors": 0, "lost": False,
                                               "closing": False, "broker_running": True}
    assert probe["after_cancellation"] is True
    # A deadline kills the child and is reported as a timeout; the worker then works again and nothing leaked.
    assert probe["deadline"] == "timeout" and probe["after_deadline"] is True
    assert probe["resources_after"] == {"requests": 0, "children": 0, "held_descriptors": 0, "lost": False,
                                        "closing": False, "broker_running": True}
    # Unbound, the worker fails closed; rebound, it works.
    assert probe["unbound"] == "worker_failed" and probe["rebound"] is True
    # The serving process gave the account its first key through its own authority.
    assert probe["key_state"] == [1, 1] and wraps(w, user) == [(1, "kek-v1", probe["epoch"], 12, 48)]
    assert parsed[-1] == {"exit": 0, "established_at_exit": True}
    assert brokers() == before                                     # the broker ended with the service


def test_a_lost_broker_refuses_every_further_launch_and_is_never_replaced(keyed, tmp_path):  # noqa: F811
    w, path, _document = keyed
    before = brokers()
    status, lines, parsed, stderr = launch(w, path, tmp_path, {"probe": True, "kill_broker": True})
    assert status == 0, (lines, stderr[-3000:])
    probe = next(item["probe"] for item in parsed if "probe" in item)
    assert probe["broker_lost"] is True and probe["after_broker_loss"] == "worker_failed"
    assert probe["broker_pid_after_loss"] is True                  # the same lost broker: no silent replacement
    assert probe["service_still_answers"] == 200                   # the service itself stays up, without documents
    assert brokers() == before


def test_a_restart_has_a_new_broker_and_epoch_and_reads_the_earlier_key(keyed, tmp_path):  # noqa: F811
    w, path, _document = keyed
    user, _ = customer(w)
    runs = []
    for _ in range(2):
        status, lines, parsed, stderr = launch(w, path, tmp_path, {"probe": True, "account": str(user)})
        assert status == 0, (lines, stderr[-3000:])
        runs.append(next(item["probe"] for item in parsed if "probe" in item))
    first, second = runs
    assert first["epoch"] != second["epoch"] and first["broker_pid"] != second["broker_pid"]
    # The second process found the first one's key, authenticated it and wrapped nothing new.
    assert first["key_state"] == second["key_state"] == [1, 1] and first["key_tag"] == second["key_tag"]
    assert wraps(w, user) == [(1, "kek-v1", first["epoch"], 12, 48)]
    assert key_rows(w, user)[0] == [(1, 1)]


@pytest.mark.parametrize("environment,argv", [({"WEB_CONCURRENCY": "2"}, []), ({"UVICORN_WORKERS": "4"}, []),
                                              ({"UVICORN_RELOAD": "true"}, []), ({"GUNICORN_CMD_ARGS": "--workers=2"}, []),
                                              ({"GUNICORN_CMD_ARGS": "-w 3"}, []), ({}, ["--workers", "2"]),
                                              ({}, ["--reload"])])
def test_an_unsupported_process_topology_is_refused_before_anything_is_activated(keyed, tmp_path, environment, argv):  # noqa: F811
    w, path, _document = keyed
    before = brokers()
    status, lines, parsed, _stderr = launch(w, path, tmp_path, {"argv": argv}, **environment)
    assert status == 2 and lines == ["LAUNCHER_CONFIG_INVALID"]
    assert parsed == [{"exit": 2, "established_at_exit": False}] and brokers() == before


@pytest.mark.parametrize("fault,code", [("broker_interpreter_missing", "broker_not_started"),
                                        ("activated_first", "activated_out_of_order"),
                                        ("unsupported_platform", "unsupported_platform"),
                                        ("boundary_refused", "lifecycle_unenforced")])
def test_a_boundary_that_cannot_be_established_is_fatal(keyed, tmp_path, fault, code):  # noqa: F811
    w, path, _document = keyed
    before = brokers()
    status, lines, parsed, _stderr = launch(w, path, tmp_path, {"fault": fault})
    assert status == 1 and lines == ["ACCOUNT_KEYS_START_REFUSED code=" + code]
    # It never announced the singleton, never served, and left no broker behind.
    assert parsed[-1]["exit"] == 1 and brokers() == before
    if fault in ("broker_interpreter_missing", "unsupported_platform"):
        assert parsed[-1]["established_at_exit"] is False          # refused before activation


def test_a_keyring_or_key_state_that_fails_a_check_is_fatal(keyed, world, tmp_path):  # noqa: F811
    w, path, document = keyed
    before = brokers()
    # A malformed keyring is refused before the broker and before activation.
    bad = write_keyring(tmp_path / "bad.json", {**document, "format_version": 3})
    status, lines, parsed, _stderr = launch(w, bad, tmp_path, {})
    assert (status, lines) == (1, ["ACCOUNT_KEYS_START_REFUSED code=keyring_format"])
    assert parsed[-1] == {"exit": 1, "established_at_exit": False}
    status, lines, parsed, _stderr = launch(w, tmp_path / "absent.json", tmp_path, {})
    assert (status, lines) == (1, ["ACCOUNT_KEYS_START_REFUSED code=keyring_unreadable"])
    # Another deployment's keyring passes the file checks and is refused by the database check, after
    # activation: the process still exits non-zero, never serves, and its broker is shut down.
    other = write_keyring(tmp_path / "other.json", keyring_document(uuid.uuid4(), w.instance))
    status, lines, parsed, _stderr = launch(w, other, tmp_path, {})
    assert (status, lines) == (1, ["ACCOUNT_KEYS_START_REFUSED code=deployment_mismatch"])
    assert parsed[-1] == {"exit": 1, "established_at_exit": True} and brokers() == before
    # With the feature off the same launcher starts as it always did, activating nothing.
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_key_state")) == 0


def test_with_account_keys_off_the_launcher_serves_exactly_as_before(keyed, tmp_path):  # noqa: F811
    w, path, _document = keyed
    before = brokers()
    status, lines, parsed, stderr = launch(w, path, tmp_path, {"probe": "off"}, KALILLAC_ACCOUNT_KEYS="")
    assert status == 0, (lines, stderr[-3000:])
    assert "SINGLETON_LOCK_ACQUIRED" in lines and not [line for line in lines if line.startswith("ACCOUNT_KEYS")]
    probe = next(item["probe"] for item in parsed if "probe" in item)
    # Nothing of this stage was loaded or installed; the process can still create processes; the worker uses the
    # standard launcher and generates as before.
    loaded = set(probe.pop("packages_loaded"))
    assert "kalillac_keys" in loaded and not loaded & {FOUNDATION, AUTHORITY, BROKER}
    assert probe == {"installed": False, "key_process_loaded": False, "os.fork": "created", "seccomp": ["0"],
                     "health": 200, "worker_uses_the_standard_launcher": True, "worker_generates": True}
    assert parsed[-1] == {"exit": 0, "established_at_exit": False} and brokers() == before
