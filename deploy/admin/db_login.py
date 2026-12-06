#!/usr/bin/env python3
"""Puts the owner-admin database login's generated password into PostgreSQL and proves it, from an ordinary operator
shell through sudo: every privileged file is read by this process as root, never by a shell redirect.

    sudo python3 -I db_login.py apply <url-file>
        Sets the login's SCRAM-SHA-256 verifier from the password in <url-file> (root:root 0600, written by
        install_credential.py postgres-login), as the postgres superuser over its local socket (runuser, SQL on
        stdin). Then the login must authenticate over 127.0.0.1 with that password, as the service connects, and must
        be refused with a random wrong one (password authentication is really in force). Only then is
        <url-file>.scram.sql removed. On any failure nothing is removed; fix the cause and run apply again.

    sudo python3 -I db_login.py rotate <url-file>
        Replaces the password with the one in <url-file>.next (install_credential.py postgres-login <url-file>.next
        with the same login, port and database). The current password must authenticate first (that is the recovery
        path). After the new verifier is set, the new password must authenticate and the current one must be
        refused. If not, the current verifier is set again and must authenticate: ROTATION_FAILED_PREVIOUS_RESTORED,
        every file unchanged. Only after success: <url-file> is kept as <url-file>.previous (never overwritten), the
        new file takes its name, and <url-file>.next.scram.sql is removed. Resumable: if it was interrupted after the
        new verifier was set, running it again finds the new password authenticating and finishes.

    sudo python3 -I db_login.py restore-previous <url-file>
        Recovery, while <url-file>.previous exists: sets its verifier again, proves it authenticates, then puts it
        back under <url-file>. Restart the service afterwards.

    sudo python3 -I db_login.py discard-previous <url-file>
        Only after the restarted service is verified with the new password: proves <url-file> authenticates, then
        removes <url-file>.previous.

No password, URL or verifier is printed, put in argv or in the environment: the test connection reads a pgpass file
in a private temporary directory (0700, file 0600), removed afterwards. Exit 0 done, 1 refused or failed with the
working credential intact, 3 restore failed (stop the service; the files still hold both passwords).
"""
import importlib.util
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

URL = re.compile(r"postgresql\+psycopg://([a-z_][a-z0-9_]{0,62}):([0-9a-f]{64})@127\.0\.0\.1:([1-9][0-9]{0,4})"
                 r"/([a-z_][a-z0-9_]{0,62})\n?")
PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
HELD = tuple(getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n))


class Refused(Exception):
    pass


class RestoreFailed(Exception):
    pass


def _installer():
    """install_credential.py (unchanged) for its SCRAM-SHA-256 verifier."""
    path = Path(__file__).resolve().parent.parent / "staging" / "digitalocean" / "install_credential.py"
    spec = importlib.util.spec_from_file_location("install_credential", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _private_ok(st, owner):
    return stat.S_ISREG(st.st_mode) and st.st_uid == owner and not st.st_mode & 0o077


def read_login(path, owner=0):
    """(login, password, port, database) from a root-only URL file; never shown."""
    try:
        st = os.lstat(path)
        with open(path) as handle:
            text = handle.read(512)
    except OSError:
        raise Refused(f"{os.path.basename(path)} is missing or unreadable") from None
    if not _private_ok(st, owner):
        raise Refused(f"{os.path.basename(path)} is not a root-only regular file (root, mode 0600)")
    match = URL.fullmatch(text)
    if not match:
        raise Refused(f"{os.path.basename(path)} is not a URL written by install_credential.py postgres-login")
    return match.groups()


def set_verifier(login, password, run, scram):
    """ALTER ROLE as postgres over the local socket; the SQL goes on stdin, never through a shell or argv."""
    name, _, port, database = login
    sql = f"ALTER ROLE \"{name}\" PASSWORD '{scram(password)}';\n"
    try:
        out = run(["runuser", "-u", "postgres", "--", "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-p", port,
                   "-d", database], input=sql, capture_output=True, text=True, timeout=60, cwd="/",
                  env={"PATH": PATH, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def authenticates(login, password, run):
    """Connects as the service does (127.0.0.1, password required) and checks current_user."""
    name, _, port, database = login
    private = tempfile.mkdtemp(prefix="db-login.")
    try:
        passfile = os.path.join(private, "pgpass")
        fd = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(f"127.0.0.1:{port}:{database}:{name}:{password}\n")
        out = run(["psql", "-X", "-w", "-A", "-t", "-h", "127.0.0.1", "-p", port, "-d", database, "-U", name,
                   "-c", "SELECT current_user"], capture_output=True, text=True, timeout=30, cwd="/",
                  env={"PATH": PATH, "LC_ALL": "C", "PGPASSFILE": passfile, "PGCONNECT_TIMEOUT": "10"})
        return out.returncode == 0 and out.stdout.strip() == name
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        shutil.rmtree(private, ignore_errors=True)


def _proven(login, password, run, refused=None):
    """The password authenticates, and a wrong one (or the replaced one) is refused."""
    if not authenticates(login, password, run):
        return False
    return not authenticates(login, refused or secrets.token_hex(32), run)


def _hold():
    if hasattr(signal, "pthread_sigmask") and HELD:
        signal.pthread_sigmask(signal.SIG_BLOCK, HELD)


def apply(path, run=subprocess.run, owner=0, scram=None):
    scram = scram or _installer().scram_verifier
    login = read_login(path, owner)
    if not set_verifier(login, login[1], run, scram):
        raise Refused("PostgreSQL did not accept the verifier (is the role created and the cluster up?); nothing "
                      "was removed")
    if not _proven(login, login[1], run):
        raise Refused("the login does not authenticate with the stored password over 127.0.0.1, or authenticates "
                      "without it (check pg_hba.conf); nothing was removed")
    try:
        os.unlink(path + ".scram.sql")
    except FileNotFoundError:
        pass
    return ("ADMIN_LOGIN_APPLIED: verifier installed; the login authenticates with the stored password and is "
            "refused without it; the .scram.sql file is removed")


def rotate(path, run=subprocess.run, owner=0, scram=None):
    scram = scram or _installer().scram_verifier
    current, new = read_login(path, owner), read_login(path + ".next", owner)
    if current[0::2] != new[0::2]:
        raise Refused("the .next file is for a different login, port or database")
    if current[1] == new[1]:
        raise Refused("the .next file holds the current password")
    if os.path.lexists(path + ".previous"):
        raise Refused("a .previous file exists: finish the last rotation (discard-previous or restore-previous)")
    if authenticates(current, current[1], run):
        changed = set_verifier(new, new[1], run, scram)
        if not (changed and _proven(new, new[1], run, refused=current[1])):
            if not (set_verifier(current, current[1], run, scram) and authenticates(current, current[1], run)):
                raise RestoreFailed("the new password was not proven and the current one could not be restored")
            raise Refused("ROTATION_FAILED_PREVIOUS_RESTORED: the new password was not proven; the current one is "
                          "set again and authenticates; every file is unchanged")
    elif not _proven(new, new[1], run, refused=current[1]):
        raise Refused("the current password does not authenticate (and no interrupted rotation was found): "
                      "nothing was changed; run apply on the current file first")
    os.link(path, path + ".previous")
    os.replace(path + ".next", path)
    try:
        os.unlink(path + ".next.scram.sql")
    except FileNotFoundError:
        pass
    return ("ADMIN_LOGIN_ROTATED: the new password authenticates and the replaced one is refused; the replaced file "
            "is kept as .previous. Restart the service, verify it, then discard-previous")


def restore_previous(path, run=subprocess.run, owner=0, scram=None):
    scram = scram or _installer().scram_verifier
    previous = read_login(path + ".previous", owner)
    if not (set_verifier(previous, previous[1], run, scram) and authenticates(previous, previous[1], run)):
        raise RestoreFailed("the previous password could not be set again; both files are unchanged")
    os.replace(path + ".previous", path)
    return "ADMIN_LOGIN_PREVIOUS_RESTORED: the previous password is set, authenticates and is back in place; restart"


def discard_previous(path, run=subprocess.run, owner=0):
    current = read_login(path, owner)
    read_login(path + ".previous", owner)
    if not authenticates(current, current[1], run):
        raise Refused("the current password does not authenticate: keep .previous (restore-previous)")
    os.unlink(path + ".previous")
    return "ADMIN_LOGIN_PREVIOUS_DISCARDED"


def main(argv, run=subprocess.run):
    commands = {"apply": apply, "rotate": rotate, "restore-previous": restore_previous,
                "discard-previous": discard_previous}
    if len(argv) != 3 or argv[1] not in commands or not os.path.isabs(argv[2]):
        print("usage: db_login.py apply|rotate|restore-previous|discard-previous <absolute url-file>")
        return 2
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("DB_LOGIN_REFUSED: run it through sudo (it reads root-only files and runs psql as postgres)")
        return 2
    if argv[1] in ("rotate", "restore-previous"):
        _hold()                     # an interruption cannot split the verifier change from the file change
    try:
        print(commands[argv[1]](argv[2], run))
    except RestoreFailed as error:
        print(f"DB_LOGIN_RESTORE_FAILED: {error}. Stop the service; recover with restore-previous or apply")
        return 3
    except Refused as error:
        text = str(error)
        print(text if text.startswith("ROTATION_FAILED") else f"DB_LOGIN_REFUSED: {text}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
