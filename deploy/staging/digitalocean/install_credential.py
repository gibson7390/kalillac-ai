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
    provider-keys       DIR/private/provider-keys.env               OpenAI, Brave, Tavily, Resend; attached to the
                                                                    service only by provider_gate.py enable
    secret-line         any                                         one line without spaces (a database URL)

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
        _field("Access service token Client Secret", r"[0-9a-f]{64}", "CF-Access-Client-Secret: ")],
    "provider-keys": [
        _field("OpenAI staging key", r"sk-[0-9A-Za-z_-]{20,300}", "OPENAI_API_KEY="),
        _field("Brave staging key", r"[0-9A-Za-z_-]{16,200}", "BRAVE_API_KEY="),
        _field("Tavily staging key", r"tvly-[0-9A-Za-z_-]{16,200}", "TAVILY_API_KEY="),
        _field("Resend staging key", r"re_[0-9A-Za-z_]{16,200}", "KALILLAC_RESEND_API_KEY=")],
    "secret-line": [_field("value", r"[!-~]{8,4000}")],
}
ORIGINS = "production-origins"
MAX_ORIGINS = 8
TEMP_PREFIX = ".install-credential."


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


def publish(dirfd, name, text, owner=0, group=0):
    """Write text to a new temporary file in dirfd and link it to `name`; never replaces anything."""
    temp = TEMP_PREFIX + secrets.token_hex(8)
    fd = -1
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
        try:
            os.link(temp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
        except FileExistsError:
            raise Refused(f"{name} already exists (a file, directory or link): remove it deliberately first; "
                          "nothing was replaced") from None
        st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or stat.S_IMODE(st.st_mode) != 0o600:
            raise Refused(f"{name} is not the root-only file just written")
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temp, dir_fd=dirfd)
        except FileNotFoundError:
            pass
        os.fsync(dirfd)


def install(kind, dest, read, owner=0, group=0, anchor="/"):
    dirfd, name = open_trusted_parent(dest, owner, anchor)
    try:
        if kind not in KINDS and kind != ORIGINS:
            raise Refused(f"unknown kind {kind!r}")
        try:
            os.stat(name, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise Refused(f"{dest} already exists: remove it deliberately first")
        text, shown = content_for(kind, read)
        publish(dirfd, name, text, owner, group)
        return shown
    finally:
        os.close(dirfd)


def _interrupted(signum, frame):
    raise Interrupted(signum)


def main(argv):
    if len(argv) != 3:
        print("usage: install_credential.py <kind> <absolute destination>")
        return 2
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _interrupted)
    # getpass falls back to an echoing prompt without a terminal: that fallback is an error here.
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        if os.geteuid() != 0:
            raise Refused("run it with sudo")
        if not (sys.stdin.isatty() and os.path.exists("/dev/tty")):
            raise Refused("needs an interactive terminal (a value is typed, never piped)")
        shown = install(argv[1], argv[2], getpass.getpass)
    except Refused as error:
        print(f"REFUSED: {error}")
        return 2
    except (Interrupted, KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("\nREFUSED: interrupted; nothing was written")
        return 2
    print(f"INSTALLED {argv[2]} (root:root 600, {shown})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
