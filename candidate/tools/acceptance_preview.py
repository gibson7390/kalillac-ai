"""The customer acceptance preview: the whole application, isolated on this machine, for the product owner's
own browser testing. Local development only: nothing here is used in production.

    python3 -B tools/acceptance_preview.py setup        provision it (database, accounts, web root); once
    python3 -B tools/acceptance_preview.py start        start it, supervised, in the background
    python3 -B tools/acceptance_preview.py status       what runs, its health, the last exits and their causes
    python3 -B tools/acceptance_preview.py restart      stop, then start (also clears a "failed" state)
    python3 -B tools/acceptance_preview.py stop         stop the application, the front server and PostgreSQL
    python3 -B tools/acceptance_preview.py credentials  print the synthetic Free and Premium accounts (terminal only)
    python3 -B tools/acceptance_preview.py reset        delete it entirely (after stop)

Run as root in WSL (wsl -u root ...) from this candidate/ directory, as tools/dev_preview.py is.

Separate from everything else: its own root (/var/lib/kalillac-local-staging-acceptance), PostgreSQL cluster
(127.0.0.1:55437), database, roles, credentials, file store and accounts. Open it at http://127.0.0.1:8040: the
front server (8040) serves the site and the chat and forwards /api to the application (127.0.0.1:8041). Its host is
127.0.0.1, not localhost, on purpose: browsers keep cookies per host, not per port, so the preview's session
(__Host-kalillac_account) can never replace or read a localhost session of local staging (8010) or the development
preview (8020). Every process runs inside the preview network fence (tools/preview_fenced.py), which refuses
local staging's ports and, added here, the development preview's.

Providers are simulated (tools/local_staging_sim.py): no OpenAI, Brave, Tavily, Stripe or email traffic leaves the
machine, and every answer says it is simulated. Premium comes from the simulated Stripe test-mode checkout.

`start` leaves a supervisor running (tools/preview_supervisor.py): when the application ends (for instance on
SINGLETON_LOCK_LOST, which it does on purpose when its lock's database session is gone), it is started again after
a short, growing wait, and takes its own lock or refuses to run. The supervisor writes state/supervisor.log and
state/supervisor-status.json; `status` reads them.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.request

TOOLS = Path(__file__).resolve().parent
sys.path[:0] = [str(TOOLS.parent), str(TOOLS)]

# Protected besides preview_guard's own local staging ports: the development preview and its database, and the
# other disposable cluster on this machine. Set before the guard is imported, for this process and its children.
EXTRA_PROTECTED = "8020,8021,8022,55432,55434"
os.environ["KALILLAC_PREVIEW_FENCE_EXTRA_PORTS"] = EXTRA_PROTECTED

import local_staging as ls  # noqa: E402
import preview_guard  # noqa: E402
import preview_supervisor  # noqa: E402

ROOT = Path("/var/lib/kalillac-local-staging-acceptance")
WEB_PORT, APP_PORT, PG_PORT = 8040, 8041, 55437
HOST = "127.0.0.1"
ORIGIN = f"http://{HOST}:{WEB_PORT}"
DEPLOYMENT = "kalillac-local-acceptance"
PROTECTED_ROOTS = (Path("/var/lib/kalillac-local-staging"), Path("/var/lib/kalillac-local-staging-dev"))
CHILDREN = ("local_staging_app.py", "local_staging_web.py")
FENCED_LAUNCHER = (str(TOOLS / "preview_fenced.py"),)
POLL_SECONDS = 1.0
STATUS_FILE, SUPERVISOR_LOG, PID_FILE = "supervisor-status.json", "supervisor.log", "acceptance-supervisor.pid"


def protected_ports():
    return set(preview_guard.PROTECTED_PORTS) | {int(p) for p in EXTRA_PROTECTED.split(",")}


def child_environment(env):
    """The application's and front server's environment: checked before either starts (no setting names a
    protected port, and the database is this preview's own, on this machine, at PG_PORT)."""
    env = {**env, "KALILLAC_PREVIEW_DATABASE_PORT": str(PG_PORT), "KALILLAC_PREVIEW_FENCE_EXTRA_PORTS": EXTRA_PROTECTED}
    try:
        preview_guard.check_environment(env, database_port=PG_PORT)
    except preview_guard.PreviewFenceError as refused:
        ls.fail(f"refusing to start the acceptance preview: {refused}")
    return env


def quiet_status(args):
    """Local staging's status, without the demo accounts' passwords: they are read only with `credentials`."""
    p = ls.paths()
    if not (ls.ROOT / "local.json").exists():
        ls.say("not set up")
        return
    info = json.loads((ls.ROOT / "local.json").read_text())
    ls.say(f"acceptance preview, release {info['release_sha'][:12]}: {ORIGIN}  (accounts: `credentials`)")


def configure(create=False):
    """Point local staging's tooling at the acceptance preview: its root, ports, names, accounts and fence."""
    if protected_ports() & {WEB_PORT, APP_PORT, PG_PORT}:
        ls.fail("the acceptance preview's ports overlap a protected environment's")
    preview_guard.install()
    # Names first: the root's ownership marker records the deployment, so it must already be this preview's when
    # the root is created and whenever it is checked (reset checks it again before deleting anything).
    ls.DEPLOYMENT = DEPLOYMENT
    ls.DATABASE = "kalillac_acceptance"
    ls.ROLES = {key: name.replace("kalillac_local_", "kalillac_acc_") for key, name in ls.ROLES.items()}
    ls.DEMO = {"free": "owner.free@kalillac-acceptance.test", "premium": "owner.premium@kalillac-acceptance.test"}
    ls.DEFAULT_ROOT = ROOT
    try:
        root = ls.owned_root(str(ROOT), create=create)
    except ls.UnsafeRoot as error:
        ls.fail(f"{error}. Nothing was changed.")
    if root is None:
        ls.fail(f"no acceptance preview yet at {ROOT}: run setup first")
    if root in PROTECTED_ROOTS:
        ls.fail("refusing a protected root")
    ls.ROOT = root
    ls.WEB_PORT, ls.APP_PORT, ls.PG_PORT = WEB_PORT, APP_PORT, PG_PORT
    ls.ORIGIN = ORIGIN
    ls._http.__defaults__ = ls._http.__defaults__[:-1] + (ORIGIN,)
    ls.LAUNCHER = FENCED_LAUNCHER
    ls.CHILD_ENVIRONMENT = child_environment
    ls.status = quiet_status
    ls.HEADER = ("# KALILLAC CUSTOMER ACCEPTANCE PREVIEW: local, isolated, synthetic. Every allowance, budget, price\n"
                 "# and attempt ceiling below is a SYNTHETIC TEST INPUT. Generated by tools/acceptance_preview.py.\n")
    return root


# --- the supervisor (a background process) -----------------------------------------------------------------


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def supervisor_pid():
    """The running supervisor's pid, or None. Its record is believed only for a live process running this tool."""
    try:
        pid = int((ls.ROOT / "run" / PID_FILE).read_text().strip())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return None
    if _alive(pid) and any(part.endswith(b"acceptance_preview.py") for part in cmdline) and b"supervise" in cmdline:
        return pid
    return None


def _get(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as reply:
            return reply.status
    except Exception:
        return None


def supervise(args):
    configure()
    uid, gid, _group, home = ls.identity()
    p = ls.paths()
    if not (ls.ROOT / "local.json").exists():
        ls.fail("the acceptance preview is not set up: run setup first")
    if supervisor_pid() not in (None, os.getpid()):
        ls.fail("a supervisor is already running")
    (p["run"] / PID_FILE).write_text(str(os.getpid()))
    log = open(p["state"] / SUPERVISOR_LOG, "a", buffering=1)

    def record(text):
        log.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")

    bindir = ls.pg_bin(home)
    ls.pg_start(p, bindir, uid, gid)
    env = child_environment(ls.service_env(p, home))
    drop = {"user": uid, "group": gid, "extra_groups": []}

    def spawner(script, logname, *extra):
        def spawn():
            out = open(p["state"] / logname, "ab")
            os.chown(p["state"] / logname, uid, gid)
            try:
                return subprocess.Popen([sys.executable, "-B", *FENCED_LAUNCHER, str(TOOLS / script), *extra],
                                        cwd=str(TOOLS.parent), env=env, stdout=out, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True, **drop)
            finally:
                out.close()
        return spawn

    def database_up():
        """Before each start of the application: its database must run. If it does not, start it (logged)."""
        try:
            if ls.pg_running(p, bindir, uid, gid):
                return
        except ls.PgStatusUnknown as error:
            raise RuntimeError(f"PostgreSQL's state is unknown ({error})") from None
        record("database: not running; starting it")
        ls.pg_start(p, bindir, uid, gid)

    app = preview_supervisor.Supervised(
        "application", spawner("local_staging_app.py", "app.log", "--host", HOST, "--port", str(APP_PORT)),
        p["state"] / "app.log", record=record, before_start=database_up)
    web = preview_supervisor.Supervised(
        "front server", spawner("local_staging_web.py", "web.log", "--webroot", str(p["webroot"]), "--upstream",
                                f"http://{HOST}:{APP_PORT}", "--port", str(WEB_PORT)),
        p["state"] / "web.log", record=record)
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(True))
    record(f"supervisor started (pid {os.getpid()}): {ORIGIN}")
    last_health = 0.0
    health = {"application": None, "front_server": None}

    def terminate(child):
        try:
            os.killpg(child.pid, signal.SIGTERM)       # Our own child: its pid and group are ours.
        except ProcessLookupError:
            return
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()

    try:
        while not stopping:
            app.step()
            web.step()
            if time.monotonic() - last_health >= 5:
                last_health = time.monotonic()
                health = {"application": _get(f"http://{HOST}:{APP_PORT}/api/health"),
                          "front_server": _get(f"http://{HOST}:{WEB_PORT}/")}
            preview_supervisor.write_status(p["state"] / STATUS_FILE, {
                "supervisor": {"pid": os.getpid(), "state": "running"}, "origin": ORIGIN,
                "application": app.status(), "front_server": web.status(), "health": health,
                "updated": time.strftime("%Y-%m-%d %H:%M:%S")})
            time.sleep(POLL_SECONDS)
    finally:
        record("supervisor stopping")
        web.stop(terminate)
        app.stop(terminate)
        try:
            if ls.pg_running(p, bindir, uid, gid):
                ls.as_user([f"{bindir}/pg_ctl", "-D", str(p["pg"]), "stop", "-m", "fast"], uid, gid, capture_output=True)
        except ls.PgStatusUnknown:
            record("database: state unknown at stop")
        preview_supervisor.write_status(p["state"] / STATUS_FILE, {
            "supervisor": {"pid": None, "state": "stopped"}, "origin": ORIGIN, "application": app.status(),
            "front_server": web.status(), "health": {"application": None, "front_server": None},
            "updated": time.strftime("%Y-%m-%d %H:%M:%S")})
        (p["run"] / PID_FILE).unlink(missing_ok=True)
        record("supervisor stopped")


# --- commands ------------------------------------------------------------------------------------------------


def setup(args):
    configure(create=True)
    if (ls.ROOT / "local.json").exists():
        ls.fail(f"already set up ({ls.ROOT}); `reset` first to start again")
    ls.setup(args)                 # Provision, activate, build the web root, start, seed the demo accounts.
    ls.stop(None)                  # `start` runs it again, supervised.
    ls.say(f"acceptance preview ready: `start` it, then open {ORIGIN}; `credentials` prints the test accounts")


def start(args):
    configure()
    if not (ls.ROOT / "local.json").exists():
        ls.fail("not set up: run setup first")
    if supervisor_pid() is not None:
        ls.say(f"already running (supervisor {supervisor_pid()}): {ORIGIN}")
        return
    for name in ("app", "web"):                        # Anything local staging's own start left behind.
        if ls._running(ls.paths(), name):
            ls.fail(f"a {name} process from an unsupervised start is running: `stop` first")
    state = ls.ROOT / "state"
    out = open(state / SUPERVISOR_LOG, "ab")
    subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "supervise"], cwd=str(TOOLS.parent),
                     stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    out.close()
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if _get(f"http://{HOST}:{APP_PORT}/api/health") == 200 and _get(f"http://{HOST}:{WEB_PORT}/") == 200:
            ls.say(f"running, supervised: {ORIGIN}")
            return
        time.sleep(1)
    ls.fail(f"did not become ready in time; see `status` and {state / SUPERVISOR_LOG}")


def stop(args):
    configure()
    pid = supervisor_pid()
    if pid is None:
        ls.stop(None)              # Nothing supervised: stop whatever local staging's own commands started.
        return
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.5)
    if _alive(pid):
        ls.fail(f"the supervisor (pid {pid}) did not stop; see {ls.ROOT / 'state' / SUPERVISOR_LOG}")
    ls.say("stopped")


def restart(args):
    stop(args)
    start(args)


def status(args):
    configure()
    quiet_status(args)
    pid = supervisor_pid()
    ls.say(f"  supervisor: {'running (pid %d)' % pid if pid else 'not running'}")
    try:
        data = json.loads((ls.ROOT / "state" / STATUS_FILE).read_text())
    except (OSError, ValueError):
        data = {}
    for key, label in (("application", "application"), ("front_server", "front server")):
        item = data.get(key) or {}
        line = f"  {label}: {item.get('state', 'unknown')}"
        if item.get("reason"):
            line += f" ({item['reason']})"
        last = item.get("last_exit")
        if last:
            line += f"; last exit {last.get('code')} {last.get('marker') or ''}".rstrip()
        ls.say(line + f"; starts {item.get('starts', 0)}")
    ls.say(f"  health now: application {_get(f'http://{HOST}:{APP_PORT}/api/health') or 'unreachable'}, "
           f"front server {_get(f'http://{HOST}:{WEB_PORT}/') or 'unreachable'}")
    ls.say(f"  logs: {ls.ROOT / 'state'} (supervisor.log, app.log, web.log, postgres.log)")


def credentials(args):
    configure()
    demo = ls.ROOT / "demo-accounts.txt"
    if not demo.is_file():
        ls.fail("no test accounts yet: run setup first")
    print(f"Synthetic test accounts for {ORIGIN} (local preview only):")
    print(demo.read_text(), end="")


def reset(args):
    configure()
    if supervisor_pid() is not None:
        ls.fail("running: `stop` first")
    class Yes:
        yes = True
    ls.reset(Yes())


COMMANDS = {"setup": setup, "start": start, "status": status, "restart": restart, "stop": stop,
            "credentials": credentials, "reset": reset, "supervise": supervise}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not ls._running_as_root():
        ls.fail("run as root in WSL (wsl -u root ...)")
    if len(argv) != 1 or argv[0] not in COMMANDS:
        ls.fail("usage: acceptance_preview.py " + "|".join(c for c in COMMANDS if c != "supervise"))
    COMMANDS[argv[0]](None)


if __name__ == "__main__":
    main()
