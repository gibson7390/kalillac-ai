#!/usr/bin/env python3
"""Install one staging credential into a root-only file. The value is typed at a hidden prompt: never echoed,
never in argv, the shell history, the environment or the terminal log (`script -f` records only the prompt).

    sudo python3 -I install_credential.py <kind> <absolute destination>

Kinds (deploy/staging/digitalocean/README.md, phases B and C):

    production-origins  /etc/staging-isolation/production-origins  production's public addresses, one per prompt,
                        from the protected operator record (an empty answer ends the list)
    tunnel-token        /etc/cloudflared/tunnel-token               the tunnel's token (eyJ...), read by
                                                                    cloudflared-staging.service from a file
    edge-access         EDGE_ACCESS_CREDENTIAL                      the Access service token: Client ID, then secret
    stripe-key          DIR/private/stripe_secret_key               rk_test_... or sk_test_... (never live)
    stripe-webhook      DIR/private/stripe_webhook_secret           whsec_...
    provider-keys       DIR/private/provider-keys.env               OpenAI, Brave, Tavily (billable); attached to the
                                                                    service only by provider_gate.py attach
    email-key           DIR/private/email-key.env                   Resend (profile C2's KALILLAC_RESEND_API_KEY)
    secret-line         any                                         one line without spaces (a database URL)
    postgres-login      the database URL file                       no prompt: the password is generated here and
                        login=<role> port=<n> database=<name>       never shown. Writes the URL file and, beside it,
                                                                    <file>.scram.sql (ALTER ROLE with the SCRAM
                                                                    verifier only, never the password) for psql

Interruption: publication is one link(); SIGINT, SIGTERM and SIGHUP are held from just before it until the
temporary name is gone, then delivered. The final line always says whether the destination was installed.

Publication: every directory from / to the destination's parent must be a real directory (no symlink), owned by
root and writable by nobody else; the parent stays open, so it cannot be swapped while the file is written. The
value goes to a new temporary file in that parent (O_EXCL, root:root 0600, fsync), which is then hard-linked to the
exact destination name. link() never follows and never replaces: an existing file, directory, symlink or dangling
symlink at the destination refuses, and nothing is replaced. The temporary name is removed on every exit,
including Ctrl-C, SIGTERM and SIGHUP. Output: the path, owner, mode and length only.
"""
import getpass
import ipaddress
import os
import re
import secrets
import signal
import stat
import sys
import warnings


class Refused(Exception):
    pass


class Interrupted(BaseException):
    pass


def _field(label, pattern, prefix=""):
    return (label, re.compile(pattern), prefix)


# Each pattern is the provider's own format, and a subset of what the consumer accepts: the Access lines also
# satisfy deploy/release/lib.sh edge_credential_ok and recovery_staging.py ACCESS_ID/ACCESS_SECRET.
KINDS = {
    "stripe-key": [_field("Stripe test-mode key", r"(?:rk|sk)_test_[0-9A-Za-z]{8,200}")],
    "stripe-webhook": [_field("Stripe webhook signing secret", r"whsec_[0-9A-Za-z+/=]{16,200}")],
    "tunnel-token": [_field("Cloudflare tunnel token", r"eyJ[0-9A-Za-z+/_=-]{97,4000}")],
    "edge-access": [
        _field("Access service token Client ID", r"[0-9a-f]{32}\.access", "CF-Access-Client-Id: "),
        # Client Secrets created on or after 2026-08-26 are cfast_ + 40 alphanumerics + an 8-hex checksum; older
        # ones are 64 hex characters and stay valid (Cloudflare Access changelog, 2026-08-26 and 2026-11-11).
        _field("Access service token Client Secret", r"[0-9a-f]{64}|cfast_[A-Za-z0-9]{40}[a-f0-9]{8}",
               "CF-Access-Client-Secret: ")],
    "provider-keys": [
        _field("OpenAI staging key", r"sk-[0-9A-Za-z_-]{20,300}", "OPENAI_API_KEY="),
        _field("Brave staging key", r"[0-9A-Za-z_-]{16,200}", "BRAVE_API_KEY="),
        _field("Tavily staging key", r"tvly-[0-9A-Za-z_-]{16,200}", "TAVILY_API_KEY=")],
    "email-key": [_field("Resend staging key", r"re_[0-9A-Za-z_]{16,200}", "KALILLAC_RESEND_API_KEY=")],
    "secret-line": [_field("value", r"[!-~]{8,4000}")],
}
ORIGINS = "production-origins"
POSTGRES_LOGIN = "postgres-login"
MAX_ORIGINS = 8
TEMP_PREFIX = ".install-credential."
HELD = tuple(getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n))   # all three on Linux
PARAMS = {"login": re.compile(r"[a-z_][a-z0-9_]{0,62}"), "port": re.compile(r"[1-9][0-9]{0,4}"),
          "database": re.compile(r"[a-z_][a-z0-9_]{0,62}")}


def scram_verifier(password, salt=None, iterations=4096):
    """PostgreSQL's SCRAM-SHA-256 verifier (RFC 5803 form): what psql's \\password sends, never the password."""
    import base64
    import hashlib
    import hmac
    salt = salt or secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    server = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(hashlib.sha256(client).digest())}:{b64(server)}"


def postgres_login(params):
    """(URL file text, SQL file text) for a generated password that is never displayed."""
    if set(params) != set(PARAMS) or not all(PARAMS[k].fullmatch(v) for k, v in params.items()):
        raise Refused("postgres-login needs login=<role> port=<n> database=<name> (lower-case names)")
    password = secrets.token_hex(32)
    url = f"postgresql+psycopg://{params['login']}:{password}@127.0.0.1:{params['port']}/{params['database']}\n"
    sql = f"ALTER ROLE \"{params['login']}\" PASSWORD '{scram_verifier(password)}';\n"
    return url, sql


def ask(label, pattern, read):
    value = read(f"{label} (hidden): ")
    if not pattern.fullmatch(value):
        raise Refused(f"that is not a valid {label} (nothing written)")
    return value


def ask_origins(read):
    addresses = []
    while True:
        value = read(f"production origin address {len(addresses) + 1} (hidden; empty to finish): ")
        if not value:
            break
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            raise Refused("that is not an IP address (nothing written)") from None
        if not address.is_global:
            raise Refused("that is not a public address (nothing written)")
        if str(address) in addresses:
            raise Refused("that address was already given (nothing written)")
        addresses.append(str(address))
        if len(addresses) > MAX_ORIGINS:
            raise Refused(f"more than {MAX_ORIGINS} addresses (nothing written)")
    if not addresses:
        raise Refused("no address given (nothing written)")
    return addresses


def content_for(kind, read):
    """The file's text for one kind, from hidden prompts; (text, length shown to the operator)."""
    if kind == ORIGINS:
        addresses = ask_origins(read)
        return "\n".join(addresses) + "\n", f"{len(addresses)} address(es)"
    fields = KINDS.get(kind)
    if fields is None:
        raise Refused(f"unknown kind {kind!r}")
    lines = [prefix + ask(label, pattern, read) for label, pattern, prefix in fields]
    text = "\n".join(lines) + "\n"
    return text, f"{len(text) - 1} characters"


def _trusted(fd, name, owner):
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
        raise Refused(f"{name} is not a directory that only root can change")


def open_trusted_parent(dest, owner=0, anchor="/"):
    """An O_DIRECTORY descriptor of dest's parent, opened component by component from `anchor` without following
    any symlink, every component a directory owned by `owner` and writable by nobody else; and dest's last name."""
    if not dest.startswith("/") or dest.endswith("/"):
        raise Refused("the destination must be an absolute path to a file")
    if not dest.startswith(anchor.rstrip("/") + "/"):
        raise Refused("the destination is outside the trusted tree")
    parts = [p for p in dest[len(anchor.rstrip("/")):].split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise Refused("the destination must name a file, without . or ..")
    *dirs, name = parts
    fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _trusted(fd, anchor, owner)
        for part in dirs:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                raise Refused(f"{part} is missing, not a directory, or a symlink") from None
            os.close(fd)
            fd = child
            _trusted(fd, part, owner)
        return fd, name
    except BaseException:
        os.close(fd)
        raise


def _hold():
    """Hold SIGINT, SIGTERM and SIGHUP (delivered when released), so publication and cleanup are not split."""
    return signal.pthread_sigmask(signal.SIG_BLOCK, HELD) if hasattr(signal, "pthread_sigmask") else None


def _release(previous):
    if previous is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def publish(dirfd, name, text, owner=0, group=0, state=None, path=None):
    """Write text to a new temporary file in dirfd and link it to `name`; never replaces anything. On success, and
    from the instant of the link even if an exception follows, `path` is listed in state["published"]."""
    state = {} if state is None else state
    temp = TEMP_PREFIX + secrets.token_hex(8)
    fd = -1
    held = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
        os.fchown(fd, owner, group)
        os.fchmod(fd, 0o600)
        data = text.encode("ascii")
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        held = _hold()
        try:
            os.link(temp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
        except FileExistsError:
            raise Refused(f"{name} already exists (a file, directory or link): remove it deliberately first") from None
        state.setdefault("published", []).append(path or name)
        st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or stat.S_IMODE(st.st_mode) != 0o600:
            raise Refused(f"{name} is not the root-only file just written")
    finally:
        try:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(temp, dir_fd=dirfd)
            except FileNotFoundError:
                pass
            os.fsync(dirfd)
        finally:
            _release(held)      # a held signal is delivered here: after publication is recorded and cleaned up


def install(kind, dest, read, owner=0, group=0, anchor="/", state=None, params=None):
    state = {} if state is None else state
    dirfd, name = open_trusted_parent(dest, owner, anchor)
    try:
        if kind not in KINDS and kind not in (ORIGINS, POSTGRES_LOGIN):
            raise Refused(f"unknown kind {kind!r}")
        if params and kind != POSTGRES_LOGIN:
            raise Refused(f"{kind} takes no parameters")
        names = [name, name + ".scram.sql"] if kind == POSTGRES_LOGIN else [name]
        for each in names:
            try:
                os.stat(each, dir_fd=dirfd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise Refused(f"{dest.rsplit('/', 1)[0]}/{each} already exists: remove it deliberately first")
        if kind == POSTGRES_LOGIN:
            url, sql = postgres_login(params or {})
            publish(dirfd, names[1], sql, owner, group, state, dest + ".scram.sql")
            publish(dirfd, name, url, owner, group, state, dest)
            return "a generated password, never shown; apply the verifier with psql, then delete the .scram.sql file"
        text, shown = content_for(kind, read)
        publish(dirfd, name, text, owner, group, state, dest)
        return shown
    finally:
        os.close(dirfd)


def outcome(problem, state):
    """The final line for a run that did not finish: it always says whether anything was installed."""
    published = state.get("published", [])
    if not published:
        return f"REFUSED: {problem}; nothing was written", 2
    return (f"INCOMPLETE: {problem}, but {' and '.join(published)} WAS INSTALLED (root-only). Inspect it with "
            "ls -l; keep it, or remove it deliberately", 3)


def _interrupted(signum, frame):
    raise Interrupted(signum)


def run(argv, read, is_root, has_terminal, state):
    """(final line, exit code). Parameters (name=value) are accepted only for postgres-login; none is secret."""
    if len(argv) < 3 or any("=" not in a for a in argv[3:]):
        return "usage: install_credential.py <kind> <absolute destination> [name=value ...]", 2
    params = dict(a.split("=", 1) for a in argv[3:])
    try:
        if not is_root:
            raise Refused("run it with sudo")
        if argv[1] != POSTGRES_LOGIN and not has_terminal:
            raise Refused("needs an interactive terminal (a value is typed, never piped)")
        shown = install(argv[1], argv[2], read, state=state, params=params)
    except Refused as error:
        return outcome(str(error), state)
    except (Interrupted, KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        return outcome("interrupted", state)
    return f"INSTALLED {argv[2]} (root:root 600, {shown})", 0


def main(argv):
    for signum in HELD:
        signal.signal(signum, _interrupted)
    # getpass falls back to an echoing prompt without a terminal: that fallback is an error here.
    warnings.simplefilter("error", getpass.GetPassWarning)
    state = {}
    try:
        line, code = run(argv, getpass.getpass, os.geteuid() == 0,
                         sys.stdin.isatty() and os.path.exists("/dev/tty"), state)
    except Interrupted:         # delivered after run() returned: whatever it published stays published
        line, code = outcome("interrupted", state)
    print(("\n" if code else "") + line)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
