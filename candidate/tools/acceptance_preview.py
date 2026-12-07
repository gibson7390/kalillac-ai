"""The customer acceptance preview: the whole application, isolated on this machine, for the product owner's
own browser testing. Local development only: nothing here is used in production.

    python3 -B tools/acceptance_preview.py setup        provision it (database, accounts, web root); once
    python3 -B tools/acceptance_preview.py start        start it, supervised, in the background
    python3 -B tools/acceptance_preview.py status       what runs, its health, the last exits and their causes
    python3 -B tools/acceptance_preview.py restart      stop, then start (also clears a "failed" state)
    python3 -B tools/acceptance_preview.py stop         stop the application, the front server and PostgreSQL
    python3 -B tools/acceptance_preview.py credentials  print the synthetic Free and Premium accounts (terminal only)
    python3 -B tools/acceptance_preview.py reset        delete it entirely (after stop)
    python3 -B tools/acceptance_preview.py real-model-on   real GPT-6 Luna, for an owner-authorized test only ($3 cap)
    python3 -B tools/acceptance_preview.py real-model-off  back to the simulator (the default)

Run as root in WSL (wsl -u root ...) from this candidate/ directory, as tools/dev_preview.py is.

Separate from everything else: its own root (/var/lib/kalillac-local-staging-acceptance), PostgreSQL cluster
(127.0.0.1:55437), database, roles, credentials, file store and accounts. Open it at http://127.0.0.1:8040: the
front server (8040) serves the site and the chat and forwards /api to the application (127.0.0.1:8041). Its host is
127.0.0.1, not localhost, on purpose: browsers keep cookies per host, not per port, so the preview's session
(__Host-kalillac_account) can never replace or read a localhost session of local staging (8010) or the development
preview (8020). Every process runs inside the preview network fence (tools/preview_fenced.py), which refuses
local staging's ports and, added here, the development preview's.

Providers are simulated (tools/local_staging_sim.py): no OpenAI, Brave, Tavily, Stripe or email traffic leaves the
machine, and every answer says it is simulated. Premium comes from the simulated Stripe test-mode checkout. Only
`real-model-on` (below) lets the real GPT-6 Luna answer, under a $3 spending ceiling; `real-model-off` undoes it.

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
    mode = refuse_unsafe_real_model()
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
    record(f"supervisor started (pid {os.getpid()}): {ORIGIN}; model: "
           + ("REAL GPT-6 Luna (ceiling $%s)" % REAL_MODEL_CAP_USD if mode == "real" else "simulated"))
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


# --- real GPT-6 Luna, for an owner-authorized test only (off by default) --------------------------------------
#
# The preview simulates every provider. `real-model-on` lets the real GPT-6 Luna answer, and nothing else: Brave,
# Tavily, Stripe and email stay simulated. It never runs by itself, and it needs, in this one terminal:
#   * the prices OpenAI publishes for gpt-6-luna, typed by the owner (the preview's prices are synthetic, and the
#     ceiling below is only as good as the prices it reserves at: a price set too low under-reserves);
#   * the OpenAI key, read without echo, kept in this preview's own root only (secrets/, root-only) and never printed.
# It sets the preview's spending ceilings to REAL_MODEL_PLAN (at most $3.00 in all, of which at most $2.70 for OpenAI;
# a FREE scope of $0.05 with a $0.05 request ceiling, below what any single chat reserves, so anonymous and Free
# requests are refused and only Premium can reach the real model; the four per-account ceilings, which the staging
# settings require, no higher than their scope's), checked by the application's own loader before
# anything is written. The ceilings are enforced by the application's database ledger (kalillac_db finance ledger):
# an attempt is admitted only if its worst-case cost fits, under row locks, before it is sent.
# `real-model-off` removes the key and restores the simulator's settings. A preview that holds an OpenAI key with
# ceilings above the plan, or a Brave or Tavily key at all, refuses to start (real_model_problems).

REAL_MODEL_CAP_USD = "3.00"
REAL_MODEL_PLAN = {
    **{f"KALILLAC_FINANCE_{period}_GLOBAL_LIMIT_USD": "3.00" for period in ("DAY", "MONTH")},
    **{f"KALILLAC_FINANCE_{period}_PAID_LIMIT_USD": "2.65" for period in ("DAY", "MONTH")},
    **{f"KALILLAC_FINANCE_{period}_FREE_LIMIT_USD": "0.05" for period in ("DAY", "MONTH")},
    # Per signed-in account (all four, or the loader refuses): never above the scope's own ceiling.
    **{f"KALILLAC_FINANCE_ACCOUNT_{period}_PAID_LIMIT_USD": "2.65" for period in ("DAY", "MONTH")},
    **{f"KALILLAC_FINANCE_ACCOUNT_{period}_FREE_LIMIT_USD": "0.05" for period in ("DAY", "MONTH")},
    **{f"KALILLAC_FINANCE_{period}_OPENAI_LIMIT_USD": "2.70" for period in ("DAY", "MONTH")},
    **{f"KALILLAC_FINANCE_{period}_{provider}_LIMIT_USD": "0.10" for period in ("DAY", "MONTH")
       for provider in ("BRAVE", "TAVILY")},
    "KALILLAC_FINANCE_MAX_REQUEST_PAID_USD": "1.00",
    "KALILLAC_FINANCE_MAX_REQUEST_FREE_USD": "0.05",
}
PRICE_PROMPTS = (
    ("KALILLAC_PRICE_OPENAI_INPUT_USD_PER_MTOK", "input, USD per 1M tokens"),
    ("KALILLAC_PRICE_OPENAI_CACHED_INPUT_USD_PER_MTOK", "cached input, USD per 1M tokens"),
    ("KALILLAC_PRICE_OPENAI_CACHE_WRITE_USD_PER_MTOK", "cache write, USD per 1M tokens (the input price if none)"),
    ("KALILLAC_PRICE_OPENAI_OUTPUT_USD_PER_MTOK", "output (reasoning included), USD per 1M tokens"),
    ("KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS",
     "input tokens above which a long-context price applies ('none' if gpt-6-luna has none)"),
)
KEY_FILE, MARK_FILE, SIMULATOR_SETTINGS = "provider-keys.env", "real-model.json", "settings.env.simulator"


def _usd(text):
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(str(text))
    except (InvalidOperation, TypeError):
        return None


def real_model_problems(settings: dict, keys: dict) -> list:
    """Why this preview must not start with these settings and provider keys (empty: it may)."""
    problems = []
    for name in ("BRAVE_API_KEY", "TAVILY_API_KEY", "KALILLAC_RESEND_API_KEY"):
        if keys.get(name):
            problems.append(f"{name} is set: only the model may be real in this preview")
    if not keys.get("OPENAI_API_KEY"):
        return problems
    for name, limit in REAL_MODEL_PLAN.items():
        value = _usd(settings.get(name))
        if value is None or value > _usd(limit):
            problems.append(f"an OpenAI key is present but {name} is not at most {limit}")
    if settings.get("OPENAI_MODEL") != "gpt-6-luna" or settings.get("KALILLAC_PRICE_OPENAI_MODEL") != "gpt-6-luna":
        problems.append("the model must be gpt-6-luna")
    return problems


def real_model_state():
    """('simulated' | 'real', problems) for this preview's root."""
    settings = ls.read_env(ls.ROOT / "settings.env")
    keys = ls.read_env(ls.ROOT / "secrets" / KEY_FILE)
    return ("real" if keys.get("OPENAI_API_KEY") else "simulated"), real_model_problems(settings, keys)


def refuse_unsafe_real_model():
    mode, problems = real_model_state()
    if problems:
        ls.fail("refusing to start: " + "; ".join(problems) + ". Run `real-model-off` to return to the simulator.")
    return mode


def plan_settings(settings: dict, prices: dict) -> dict:
    """The settings with the test ceilings and the owner's prices, validated by the application's own loader."""
    from kalillac_finance.config import load_financial_config
    from kalillac_finance.pricing import PricingConfigError
    merged = {**settings, **REAL_MODEL_PLAN, **prices}
    try:
        load_financial_config(merged)
    except PricingConfigError as refused:
        ls.fail(f"the test settings were refused, nothing was changed: {refused}")
    return merged


def _write_settings(path: Path, merged: dict):
    lines, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        key = line.split("=", 1)[0] if "=" in line and not line.startswith("#") else None
        if key in merged:
            lines.append(f"{key}={merged[key]}")
            seen.add(key)
        else:
            lines.append(line)
    lines += [f"{key}={value}" for key, value in merged.items() if key not in seen and key.startswith(("KALILLAC_PRICE_", "KALILLAC_FINANCE_"))]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def real_model_on(args):
    import getpass
    configure()
    if real_model_state()[0] == "real":
        ls.fail("real GPT-6 Luna is already on (`real-model-off` returns to the simulator)")
    if not sys.stdin.isatty():
        ls.fail("run this in a terminal: it asks for the prices and the key itself")
    settings = ls.read_env(ls.ROOT / "settings.env")
    print("Real GPT-6 Luna for this preview only, with at most $%s of spending in all (OpenAI at most $%s)." % (
        REAL_MODEL_CAP_USD, REAL_MODEL_PLAN["KALILLAC_FINANCE_DAY_OPENAI_LIMIT_USD"]))
    print("Type the prices OpenAI publishes for gpt-6-luna. The values shown are this preview's SYNTHETIC ones.")
    prices = {}
    for name, label in PRICE_PROMPTS:
        value = input(f"  {label} [synthetic: {settings.get(name, '?')}]: ").strip()
        if not value:
            ls.fail("every price must be typed; nothing was changed")
        prices[name] = value
    merged = plan_settings(settings, prices)
    key = getpass.getpass("  OpenAI API key (not shown): ").strip()
    if not key.startswith("sk-") or len(key) < 20 or any(c.isspace() for c in key):
        ls.fail("that does not look like an OpenAI API key; nothing was changed")
    if input("Enable real GPT-6 Luna now? Type 'yes': ").strip() != "yes":
        ls.fail("not enabled; nothing was changed")
    running = supervisor_pid() is not None
    if running:
        stop(None)
    backup = ls.ROOT / SIMULATOR_SETTINGS
    if not backup.exists():
        backup.write_text((ls.ROOT / "settings.env").read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(backup, 0o600)
    _write_settings(ls.ROOT / "settings.env", merged)
    secrets_dir = ls.ROOT / "secrets"
    secrets_dir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(secrets_dir, 0o700)
    fd = os.open(secrets_dir / KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(f"OPENAI_API_KEY={key}\n")
    (secrets_dir / MARK_FILE).write_text(json.dumps({"cap_usd": REAL_MODEL_CAP_USD, "enabled": time.strftime("%Y-%m-%d %H:%M:%S"),
                                                    "prices": prices}, indent=1) + "\n")
    ls.say(f"real GPT-6 Luna enabled for {ORIGIN} with a ${REAL_MODEL_CAP_USD} ceiling; Brave, Tavily, Stripe and "
           "email stay simulated")
    if running:
        start(None)


def real_model_off(args):
    configure()
    running = supervisor_pid() is not None
    if running:
        stop(None)
    (ls.ROOT / "secrets" / KEY_FILE).unlink(missing_ok=True)
    (ls.ROOT / "secrets" / MARK_FILE).unlink(missing_ok=True)
    backup = ls.ROOT / SIMULATOR_SETTINGS
    if backup.exists():
        os.replace(backup, ls.ROOT / "settings.env")
        os.chmod(ls.ROOT / "settings.env", 0o644)
    ls.say("real GPT-6 Luna off: the preview simulates every provider again")
    if running:
        start(None)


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
    refuse_unsafe_real_model()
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
    mode, problems = real_model_state()
    ls.say("  model: " + ("REAL GPT-6 Luna, spending ceiling $%s (OpenAI at most $%s)" % (
        REAL_MODEL_CAP_USD, REAL_MODEL_PLAN["KALILLAC_FINANCE_DAY_OPENAI_LIMIT_USD"]) if mode == "real"
        else "simulated (the default)") + ("; REFUSED: " + "; ".join(problems) if problems else ""))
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
            "credentials": credentials, "reset": reset, "supervise": supervise,
            "real-model-on": real_model_on, "real-model-off": real_model_off}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not ls._running_as_root():
        ls.fail("run as root in WSL (wsl -u root ...)")
    if len(argv) != 1 or argv[0] not in COMMANDS:
        ls.fail("usage: acceptance_preview.py " + "|".join(c for c in COMMANDS if c != "supervise"))
    COMMANDS[argv[0]](None)


if __name__ == "__main__":
    main()
