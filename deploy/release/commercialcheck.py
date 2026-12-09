"""The production commercial preflight for reconfigure.sh (profiles C1 and C2). Standard library outside the child.

deploy/commercial/preflight.py is the ISOLATED development profile's preflight: it refuses port 5432, real Stripe
and production paths by design, so it can never vouch for production. This program checks the same release facts
against the production deployment itself, read-only, in three parts, each printing one line that starts with
COMMERCIAL_CHECK_OK or COMMERCIAL_CHECK_FAILED (never a value, a URL or exception text: fixed check names and,
on an unexpected error, the exception class):

  imports <venv python> <candidate dir> <module>...
      Run as the service user. The release's runtime dependencies for the profile import in the release's own
      environment (for example argon2 for accounts, stripe for billing). Nothing is configured or connected.

  catalog <venv python> <candidate dir>
      Run as the migration login (reconfigure.sh: a transient unit as MIGRATION_OS_USER with MIGRATION_ENV_FILE,
      the URL resolved as candidate/migrations/env.py resolves it; a READ ONLY, REPEATABLE READ transaction). The
      database is at this release's head; the closure-guard and spending-hold routines and the whole commercial
      catalog are exactly this release's (kalillac_db.commercial_catalog, classification `head`). The schema
      belongs to the NOLOGIN owner role: the login (never a superuser, never the owner itself) assumes the
      configured owner (KALILLAC_MIGRATION_OWNER_ROLE, validated) with SET LOCAL ROLE through its explicit
      membership, inside the read-only transaction, and the session and effective roles are read back. It
      prints the database's name, oid, port and postmaster start time and both roles, which reconfigure.sh
      compares with what it reads as the database OS user and with MIGRATION_DB_ROLE / MIGRATION_OWNER_ROLE: the
      check is of the production database, as the intended roles, not of whatever the settings name.
      Once the owner role is assumed, the revision, both routines and the fingerprint are all judged, and a refusal
      names every one that failed in the same line (the first one's message, then `failed=`, `routines=` and
      commercial_catalog.diagnostic(): the classification, each component's state, every reason and every
      mismatch, all fixed identifiers from the release's own vocabulary, never a name or value the database holds).
      Only the classification `head` is accepted, exactly as before.
      (The V1 latch is read by reconfigure.sh itself; application startup and the E2 transition enforce its full
      classification.)

  app <pid> <venv python> <candidate dir> <release sha> <deployment id>
      Run as the service user, with the environment of the RUNNING process <pid> (a restart under the profile,
      still behind the traffic fence): KALILLAC_RELEASE_SHA and KALILLAC_DEPLOYMENT_ID are exactly the release and
      deployment; the Financial Safeguards configuration, the account limits and, with billing on, the billing
      configuration load; and the file assistant (a protected AI-behaviour change) is off unless the profile
      turned it on with its separate owner supervision (then its FileStore must be a private directory).
"""
import os
import subprocess
import sys

TIMEOUT = 300

IMPORTS = r'''
import importlib, os, sys
# The child runs isolated (-I: no PYTHON* variables, no user site, no script or working directory on sys.path), so
# the verified release directory it runs in (its working directory, the candidate dir) is put first on sys.path
# explicitly, exactly as the catalog and app children do: the release-local modules (kalillac_*) import from it.
sys.path.insert(0, os.getcwd())
missing = []
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except Exception:
        missing.append(name)
print(("COMMERCIAL_CHECK_FAILED imports missing: " + " ".join(missing)) if missing
      else "COMMERCIAL_CHECK_OK imports " + " ".join(sys.argv[1:]), flush=True)
raise SystemExit(3 if missing else 0)
'''

CATALOG = r'''
import hashlib, os, sys
sys.path.insert(0, os.getcwd())
step = "import"
problems = []                          # (check, message) of every check that failed, in order
def fail(what, code=3):
    print("COMMERCIAL_CHECK_FAILED catalog " + what, flush=True)
    raise SystemExit(code)
try:
    from sqlalchemy import URL, create_engine, pool
    from kalillac_billing.closure import GUARD_SIGNATURE, GUARD_SOURCE_SHA256
    from kalillac_db import commercial_catalog
    from kalillac_db.admin_privileges import HOLD_FUNCTION, HOLD_SOURCE_SHA256
    from kalillac_db.config import load_database_config, load_database_url
    from kalillac_db.migration_roles import migration_owner_role
    step = "settings"
    owner = migration_owner_role()     # a validated plain identifier
    url = load_database_url()          # as candidate/migrations/env.py resolves it
    if not url:
        settings = load_database_config()
        if settings is None:
            fail("no database settings")
        url = URL.create(drivername="postgresql+psycopg", username=settings.user, password=settings.password,
                         host=settings.host, port=settings.port, database=settings.database)
    step = "connect"
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True, connect_args={
        "options": "-c default_transaction_read_only=on -c statement_timeout=30000 -c lock_timeout=3000"})
    raw = engine.raw_connection()
    try:
        db = raw.driver_connection
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        step = "role"
        login, superuser = db.execute(
            "SELECT session_user::text, (SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = session_user)"
        ).fetchone()
        if superuser or login == owner:
            fail("the login is a superuser or the owner role itself")
        db.execute("SET LOCAL ROLE " + owner)
        if tuple(db.execute("SELECT session_user::text, current_user::text").fetchone()) != (login, owner):
            fail("the effective role is not the migration owner")
        step = "identity"
        identity = db.execute(
            "SELECT pg_catalog.current_database()::text,"
            " (SELECT d.oid::text FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()),"
            " pg_catalog.current_setting('port'),"
            " extract(epoch FROM pg_catalog.pg_postmaster_start_time())::bigint::text").fetchone()
        step = "revision"
        revisions = [r for (r,) in db.execute("SELECT version_num FROM kalillac.alembic_version").fetchall()]
        if revisions != [commercial_catalog.HEAD_REVISION]:
            problems.append(("revision", "the database is not at this release's head"))
        step = "routines"
        routines = []
        for name, signature, digest in (("closure_guard", GUARD_SIGNATURE, GUARD_SOURCE_SHA256),
                                        ("spending_hold", HOLD_FUNCTION, HOLD_SOURCE_SHA256)):
            row = db.execute("SELECT prosrc FROM pg_catalog.pg_proc WHERE oid = pg_catalog.to_regprocedure(%s)",
                             (signature,)).fetchone()
            if row is None:
                routines.append(name + ".missing")
            elif hashlib.sha256(row[0].encode()).hexdigest() != digest:
                routines.append(name + ".body")
        if routines:
            problems.append(("routines", "a closure or spending-hold routine differs from this release"))
        step = "fingerprint"
        found = commercial_catalog.fingerprint(db, revisions)
        if found.classification != commercial_catalog.HEAD:
            problems.append(("fingerprint", "the commercial catalog is not exactly this release's head"))
        db.rollback()
        if problems:
            fail(problems[0][1] + " failed=" + ",".join(check for check, _message in problems)
                 + " routines=" + (",".join(routines) or "reviewed") + " " + commercial_catalog.diagnostic(found))
    finally:
        raw.close()
        engine.dispose()
except SystemExit:
    raise
except BaseException as exc:
    fail(step + ": " + type(exc).__name__
         + (" failed=" + ",".join(check for check, _message in problems) if problems else ""), 4)
print("COMMERCIAL_CHECK_OK catalog identity=" + ":".join(identity) + " head=" + commercial_catalog.HEAD_REVISION
      + " commercial_catalog=head routines=reviewed session_user=" + login + " effective_role=" + owner, flush=True)
'''

APP = r'''
import os, re, stat, sys
release, deployment = sys.argv[1:3]
sys.path.insert(0, os.getcwd())
TRUE = {"1", "true", "yes", "on"}
step = "binding"
def fail(what, code=3):
    print("COMMERCIAL_CHECK_FAILED app " + what, flush=True)
    raise SystemExit(code)
def on(name):
    return os.environ.get(name, "").strip().lower() in TRUE
try:
    if os.environ.get("KALILLAC_RELEASE_SHA", "") != release or not re.fullmatch(r"[0-9a-f]{40}", release):
        fail("KALILLAC_RELEASE_SHA is not this release")
    if not deployment or os.environ.get("KALILLAC_DEPLOYMENT_ID", "") != deployment:
        fail("KALILLAC_DEPLOYMENT_ID is not this deployment")
    step = "finance"
    from kalillac_finance.config import load_financial_config
    if not on("KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED") or load_financial_config(dict(os.environ)) is None:
        fail("Financial Safeguards are not configured")
    if not on("KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"):
        fail("account spending limits are not required (KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS)")
    if on("KALILLAC_BILLING_ENABLED"):
        step = "billing"
        from kalillac_billing.config import load_billing_config
        load_billing_config()
    step = "files"
    if on("KALILLAC_FILES_ENABLED"):
        root = os.environ.get("KALILLAC_FILES_ROOT", "")
        info = os.lstat(root) if os.path.isabs(root) else None
        if info is None or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            fail("the FileStore is not a private directory of the service user")
except SystemExit:
    raise
except BaseException as exc:
    fail(step + ": " + type(exc).__name__, 4)
print("COMMERCIAL_CHECK_OK app release and deployment bound; safeguards, account limits"
      + (", billing" if on("KALILLAC_BILLING_ENABLED") else "") + " configured; file assistant "
      + ("on (owner-supervised)" if on("KALILLAC_FILES_ENABLED") else "off"), flush=True)
'''


def live_environment(pid):
    with open("/proc/%d/environ" % int(pid), "rb") as handle:
        raw = handle.read()
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            name, value = item.split(b"=", 1)
            env[os.fsdecode(name)] = os.fsdecode(value)
    return env


def run(python, cwd, child, args, env):
    env = dict(env, PYTHONDONTWRITEBYTECODE="1")
    try:
        done = subprocess.run([python, "-I", "-c", child, *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return 1, "COMMERCIAL_CHECK_FAILED timeout after %ds" % TIMEOUT
    lines = [line for line in done.stdout.splitlines() if line.startswith("COMMERCIAL_CHECK_")]
    last = lines[-1] if lines else "COMMERCIAL_CHECK_FAILED no result (exit %d)" % done.returncode
    return (0 if done.returncode == 0 and last.startswith("COMMERCIAL_CHECK_OK") else 1), last


def main(argv):
    try:
        mode = argv[0] if argv else ""
        if mode == "imports" and len(argv) >= 3:
            code, line = run(argv[1], argv[2], IMPORTS, argv[3:], {"PATH": os.defpath})
        elif mode == "catalog" and len(argv) == 3:
            code, line = run(argv[1], argv[2], CATALOG, [], dict(os.environ))
        elif mode == "app" and len(argv) == 6:
            code, line = run(argv[2], argv[3], APP, argv[4:], live_environment(argv[1]))
        else:
            code, line = 2, "COMMERCIAL_CHECK_FAILED usage"
    except (OSError, ValueError) as error:
        code, line = 1, "COMMERCIAL_CHECK_FAILED " + type(error).__name__
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
