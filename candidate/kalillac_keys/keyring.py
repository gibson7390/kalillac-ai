"""The content keyring: strict format and the checks that need nothing but the file (specification 4.2, 1 to 3).

    {"format_version": 2, "deployment_id": "<uuid>", "database_instance_id": "<uuid>", "active_kek": "kek-v1",
     "keks": [{"version": "kek-v1", "key_b64": "<44>"}], "telemetry_pepper_b64": "<44>",
     "search_cursor_key_b64": "<44>"}

Strict JSON: no duplicate key, no unknown or missing field, no non-finite number. Every key is exactly 32 bytes in
canonical base64, all keys are distinct, versions are unique and `active_kek` names exactly one of them.

At this stage only a synthetic development keyring exists. In production form the file is read through the strict
protected-file loader (root-owned, group the service, mode 0440, no ACL, no symlink). The ordinary bounded read below
is used only when KALILLAC_CONTENT_KEYRING_SYNTHETIC is exactly "1".
"""
from __future__ import annotations

import base64
import os
import re
import stat
import uuid
from dataclasses import dataclass, field

from .errors import KeyStartupRefused

FILE_ENV = "KALILLAC_CONTENT_KEYRING_FILE"
SYNTHETIC_ENV = "KALILLAC_CONTENT_KEYRING_SYNTHETIC"
MAX_BYTES = 16 * 1024
KEY_BYTES = 32
_VERSION = re.compile(r"kek-v[1-9][0-9]{0,8}")
_FIELDS = {"format_version", "deployment_id", "database_instance_id", "active_kek", "keks", "telemetry_pepper_b64",
           "search_cursor_key_b64"}


@dataclass(frozen=True)
class Keyring:
    deployment_id: uuid.UUID
    database_instance_id: uuid.UUID
    active_kek: str
    keks: dict = field(repr=False)                 # version -> 32 bytes
    telemetry_pepper: bytes = field(repr=False)
    search_cursor_key: bytes = field(repr=False)

    def __repr__(self) -> str:                      # never material
        return "Keyring()"

    def kek(self, version: str) -> bytes:
        try:
            return self.keks[version]
        except KeyError:
            raise KeyStartupRefused("kek_missing") from None


def _key(value) -> bytes:
    if type(value) is not str or len(value) != 44:
        raise KeyStartupRefused("keyring_key")
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        raise KeyStartupRefused("keyring_key") from None
    if len(decoded) != KEY_BYTES or base64.b64encode(decoded).decode() != value:
        raise KeyStartupRefused("keyring_key")
    return decoded


def _uuid(value) -> uuid.UUID:
    try:
        if type(value) is str and str(uuid.UUID(value)) == value:
            return uuid.UUID(value)
    except ValueError:
        pass
    raise KeyStartupRefused("keyring_identity")


def parse_keyring(raw: bytes) -> Keyring:
    """Checks 1 to 3: it parses strictly; keys are distinct and 32 bytes; exactly one active KEK."""
    from kalillac_accounts.registration_crypto import strict_json
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_BYTES:
        raise KeyStartupRefused("keyring_unreadable")
    try:
        document = strict_json(raw)
    except Exception:
        raise KeyStartupRefused("keyring_format") from None
    if (type(document) is not dict or set(document) != _FIELDS or type(document["format_version"]) is not int
            or document["format_version"] != 2 or type(document["keks"]) is not list or not document["keks"]):
        raise KeyStartupRefused("keyring_format")
    keks = {}
    for entry in document["keks"]:
        if (type(entry) is not dict or set(entry) != {"version", "key_b64"} or type(entry["version"]) is not str
                or not _VERSION.fullmatch(entry["version"]) or entry["version"] in keks):
            raise KeyStartupRefused("keyring_format")
        keks[entry["version"]] = _key(entry["key_b64"])
    pepper, cursor = _key(document["telemetry_pepper_b64"]), _key(document["search_cursor_key_b64"])
    material = [*keks.values(), pepper, cursor]
    if len(set(material)) != len(material):
        raise KeyStartupRefused("keyring_keys_not_distinct")
    active = document["active_kek"]
    if type(active) is not str or active not in keks:
        raise KeyStartupRefused("keyring_active_kek")
    return Keyring(_uuid(document["deployment_id"]), _uuid(document["database_instance_id"]), active, keks, pepper,
                   cursor)


def _synthetic_read(path: str) -> bytes:
    """A bounded read of an ordinary file the service's own user owns: no symlink, not writable by group or others."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        status = os.fstat(fd)
        if (not stat.S_ISREG(status.st_mode) or not 0 < status.st_size <= MAX_BYTES
                or (os.name != "nt" and stat.S_IMODE(status.st_mode) & 0o022)
                or (hasattr(os, "geteuid") and status.st_uid != os.geteuid())):
            raise KeyStartupRefused("keyring_unreadable")
        raw = os.read(fd, MAX_BYTES + 1)
        if len(raw) != status.st_size:
            raise KeyStartupRefused("keyring_unreadable")
        return raw
    finally:
        os.close(fd)


def load_keyring(environ, *, read_protected=None) -> tuple[Keyring, bool]:
    """(keyring, synthetic). The path comes from KALILLAC_CONTENT_KEYRING_FILE; there is no default path."""
    path = environ.get(FILE_ENV, "")
    synthetic = environ.get(SYNTHETIC_ENV, "") == "1"
    if type(path) is not str or not path:
        raise KeyStartupRefused("keyring_unconfigured")
    try:
        if synthetic:
            raw = _synthetic_read(path)
        else:
            if read_protected is None:
                from kalillac_accounts.registration_files import read_protected
            raw = read_protected(path, MAX_BYTES)
    except KeyStartupRefused:
        raise
    except Exception:
        raise KeyStartupRefused("keyring_unreadable") from None
    return parse_keyring(raw), synthetic
