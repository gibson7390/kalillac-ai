"""Checks for the dedicated encryption-foundation CI job (.github/workflows/encryption-foundation-verification.yml).

    python -I -B .github/scripts/encryption_foundation_ci.py bootstrap [--image] [--report OUT]
    python -I -B .github/scripts/encryption_foundation_ci.py installer --stage seed|obtained|final [--wheel-dir DIR] [--report OUT]
    python -I -B .github/scripts/encryption_foundation_ci.py environment --requirements FILE [--exact] [--report OUT]
    python -I -B .github/scripts/encryption_foundation_ci.py vectors [--require-git-tree] [--report OUT]
    python -I -B .github/scripts/encryption_foundation_ci.py junit FILE [--report OUT]
    python -I -B .github/scripts/encryption_foundation_ci.py metadata [--report OUT]

Run from the repository root. Standard library only, except `environment`, which also asks the installed
cryptography library which OpenSSL it uses and whether AES-GCM-SIV is available. Each command prints a JSON report
(and writes it with --report) and exits 1 on any failed check; `metadata` only records.

* bootstrap (the image's interpreter, before the virtual environment exists): CPython 3.12.15; its ensurepip seed is
  pip 25.0.1, the only bundled wheel, with the SHA-256 PyPI publishes for it; the installer requirements file pins
  exactly pip 26.2.2 by its PyPI SHA-256. With --image, also the pinned image's userspace: Debian 12 (bookworm),
  glibc 2.36, x86_64.
* installer (inside the virtual environment). The seed and the installer are different versions on purpose:
  - seed: a fresh virtual environment holding only the bundled seed, pip 25.0.1;
  - obtained: the --wheel-dir holds exactly the pinned installer wheel, pip-26.2.2-py3-none-any.whl, with its pinned
    SHA-256 and matching internal metadata, and nothing else is installed yet;
  - final: the environment holds only pip 26.2.2, installed from that wheel (WHEEL tag py3-none-any).
* environment (inside the virtual environment): exact Python; every pinned distribution at exactly its pin and
  installed from exactly the selected wheel (its WHEEL tags); the OpenSSL that cryptography uses; AES-GCM-SIV present.
  With --exact, also: nothing installed but the pinned distributions and pip 26.2.2; a virtual environment that
  excludes system and user site-packages, with no import path outside itself and the standard library.
* vectors: the SHA-256 and the Git blob ID of the five vector files' bytes equal the values the independent foundation
  acceptance recorded; no other file in the folder; golden counts 14 / 3 / 2 / 2. With --require-git-tree, also the
  blob IDs in the checked-out commit's tree (git ls-tree HEAD).
* junit: the pytest JUnit report holds exactly the 618 test identities listed in
  .github/encryption-foundation/expected-tests.txt (whose SHA-256 and blob ID are pinned below), each executed once
  and passed: no failure, error or skip, nothing missing, nothing unexpected, per-file counts 69 / 360 / 6 / 183.
* metadata: records the execution identity (image, OS, interpreter, installer, selected wheels, commit, temporary
  directory, run identifiers). Content-free; never fails the job.

Changing any expected value here is a reviewed change to the accepted foundation's verification, never a fix for a
failing run.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import itertools
import json
import os
import pathlib
import platform
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

PYTHON_VERSION = (3, 12, 15)
OPENSSL_VERSION_TEXT = "OpenSSL 4.0.3 29 Sep 2026"   # bundled in the pinned cryptography 50.0.2 wheel
# The seed: the pip wheel CPython 3.12.15's ensurepip bundles (_PIP_VERSION in Lib/ensurepip/__init__.py at tag
# v3.12.15). Its SHA-256 equals PyPI's published digest, the v3.12.15 tag's file and the file in the pinned image's
# CPython layer (sha256:9ee7ac9b7521ae913f0bec5c38380b39941ed804c424af0e5aa1813c88436bc0). It only seeds the venv.
PIP_SEED_VERSION = "25.0.1"
PIP_SEED_WHEEL = "pip-25.0.1-py3-none-any.whl"
PIP_SEED_SHA256 = "c46efd13b6aa8279f33f2864459c8ce587ea6a1a59ee20de055868d8f7688f7f"
# The installer: pip 26.2.2 installs the pinned wheels. It is not bundled; it is downloaded by hash, re-hashed here,
# and installed from that local file only, before any dependency is installed.
PIP_VERSION = "26.2.2"
PIP_INSTALLER_WHEEL = "pip-26.2.2-py3-none-any.whl"
PIP_INSTALLER_SHA256 = "fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70"   # = PyPI's published digest
INSTALLER_REQUIREMENTS = pathlib.Path("requirements-encryption-foundation-installer.txt")
IMAGE_OS = {"ID": "debian", "VERSION_ID": "12", "VERSION_CODENAME": "bookworm"}
IMAGE_GLIBC = "2.36"
IMAGE_MACHINE = "x86_64"

VECTOR_DIR = pathlib.Path("candidate/tests/vectors/encryption_foundation")
VECTORS = {   # file: (SHA-256, Git blob ID), as recorded by the independent foundation acceptance
    "kalillac_golden_vectors.json": ("fc4d764015ca32fcf53eb101b57ad9593bd517e84847d39db4df7ae521433d79",
                                     "81015ef3c665fd3a055d0e22e320f46d74a8bb42"),
    "rfc4231_hmac_sha256.json": ("30af50d5b5bcb2ab116fb43807fa771b59fb06dd931224df661bdcd28ebb4e6d",
                                 "ed57a5551198ff22c44da5057ad27eea3f8010f4"),
    "rfc5869_hkdf_sha256.json": ("86afbdf8a86c52c96b0b8d40dd4f6085dda090af21b535c26ef082cf1aef8b3b",
                                 "287edbfce4136af8e04bffa38a2ff73c2e8e1d91"),
    "rfc8452_aes256_gcm_siv.json": ("cd7c9a6b7ccef29138cdd98c5d32c380d2c16f48cdad6f531d9dc499a9ffd725",
                                    "25a87d58676866eab7d653876d6e06ce36bb8806"),
    "wycheproof_aes256_gcm_siv.json": ("031f854c0f1c6d0f6f25c2e056361e5b0581a147449019eb01e7811985ee0067",
                                       "b0b016069eee2dc4b40aa89066985fe2a5b5d7d9"),
}
VECTOR_SHA256 = {name: digest for name, (digest, _) in VECTORS.items()}
GOLDEN_COUNTS = {"records": 14, "files": 3, "wraps": 2, "kcvs": 2}

EXPECTED_TESTS = pathlib.Path(".github/encryption-foundation/expected-tests.txt")
EXPECTED_TESTS_SHA256 = "de5169896528e3060ac8d4ea854c0e5cfd2c330fb35a303ed9b7f9eed0f4a17a"
EXPECTED_TESTS_BLOB = "37cdd6aedf8d84a598e27ea2917922d5c9bd0d07"
EXPECTED_PER_FILE = {
    "tests.test_encryption_foundation_vectors": 69,
    "tests.test_encryption_foundation_formats": 360,
    "tests.test_encryption_foundation_isolation": 6,
    "tests.test_encryption_foundation_key_boundaries": 183,
}
EXPECTED_TOTAL = 618

# The one wheel per distribution that pip selects on the pinned image (and whose hash alone is admitted).
SELECTED_WHEELS = {
    "pytest": "pytest-8.4.2-py3-none-any.whl",
    "pluggy": "pluggy-1.7.0-py3-none-any.whl",
    "iniconfig": "iniconfig-2.3.1-py3-none-any.whl",
    "packaging": "packaging-25.0-py3-none-any.whl",
    "pygments": "pygments-2.20.0-py3-none-any.whl",
    "cryptography": "cryptography-50.0.2-cp311-abi3-manylinux_2_34_x86_64.whl",
    "cffi": "cffi-2.1.1-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
    "pycparser": "pycparser-3.0-py3-none-any.whl",
    "requests": "requests-2.34.2-py3-none-any.whl",
    "urllib3": "urllib3-2.7.0-py3-none-any.whl",
    "idna": "idna-3.18-py3-none-any.whl",
    "charset-normalizer": "charset_normalizer-3.4.9-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
    "certifi": "certifi-2026.6.17-py3-none-any.whl",
    "httpx": "httpx-0.28.1-py3-none-any.whl",
    "httpcore": "httpcore-1.0.9-py3-none-any.whl",
    "h11": "h11-0.16.0-py3-none-any.whl",
    "anyio": "anyio-4.14.2-py3-none-any.whl",
    "typing-extensions": "typing_extensions-4.16.0-py3-none-any.whl",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_blob(data: bytes) -> str:
    """The Git blob ID of raw bytes (SHA-1 object format), computed without Git."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _wheel_tags(filename: str) -> set[str]:
    parts = filename[:-len(".whl")].split("-")
    py, abi, plat = parts[-3], parts[-2], parts[-1]
    return {"-".join(t) for t in itertools.product(py.split("."), abi.split("."), plat.split("."))}


def _pins(requirements: pathlib.Path) -> dict[str, str]:
    pins = {}
    for line in requirements.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)", line)
        if match:
            pins[_canonical(match.group(1))] = match.group(2)
    return pins


def _os_release() -> dict:
    values = {}
    try:
        for line in pathlib.Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value.strip().strip('"')
    except OSError:
        pass
    return values


def _installer_pin(requirements: pathlib.Path) -> dict | None:
    """The installer requirements file, parsed: exactly one requirement and its hashes, or None if unreadable."""
    try:
        text = requirements.read_text(encoding="utf-8")
    except OSError:
        return None
    logical, current = [], ""
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        current += line
        if current.strip():
            logical.append(current.split())
        current = ""
    if current.strip():
        logical.append(current.split())
    parsed = {"requirements": [], "hashes": [], "other_options": []}
    for words in logical:
        parsed["requirements"].append(words[0])
        for word in words[1:]:
            (parsed["hashes"] if word.startswith("--hash=") else parsed["other_options"]).append(word)
    return parsed


def gather_bootstrap(args) -> dict:
    """The observed facts for `bootstrap` (separate from their evaluation, so the evaluation can be audited)."""
    import ensurepip

    bundled_dir = pathlib.Path(ensurepip.__file__).parent / "_bundled"
    facts = {"python_version": list(sys.version_info[:3]), "implementation": sys.implementation.name,
             "python": sys.version, "ensurepip_version": ensurepip.version(),
             "bundled": {p.name: _sha256(p.read_bytes()) for p in sorted(bundled_dir.iterdir()) if p.is_file()}
             if bundled_dir.is_dir() else {},
             "installer_requirements": _installer_pin(INSTALLER_REQUIREMENTS)}
    if args.image:
        osr = _os_release()
        facts.update(os_release={k: osr.get(k) for k in IMAGE_OS}, libc=list(platform.libc_ver()),
                     machine=platform.machine())
    return facts


def evaluate_bootstrap(facts: dict, image: bool) -> dict:
    checks = {
        "python_version": tuple(facts["python_version"]) == PYTHON_VERSION,
        "cpython": facts["implementation"] == "cpython",
        "ensurepip_seed_version": facts["ensurepip_version"] == PIP_SEED_VERSION,
        "bundled_seed_is_the_only_wheel": sorted(facts["bundled"]) == [PIP_SEED_WHEEL],
        "bundled_seed_sha256": facts["bundled"].get(PIP_SEED_WHEEL) == PIP_SEED_SHA256,
        "installer_requirements_pinned": facts["installer_requirements"] == {
            "requirements": [f"pip=={PIP_VERSION}"], "hashes": [f"--hash=sha256:{PIP_INSTALLER_SHA256}"],
            "other_options": []},
    }
    if image:
        checks["image_os"] = facts.get("os_release") == IMAGE_OS
        checks["image_glibc"] = facts.get("libc") == ["glibc", IMAGE_GLIBC]
        checks["image_machine"] = facts.get("machine") == IMAGE_MACHINE
    return checks


def check_bootstrap(args) -> dict:
    facts = gather_bootstrap(args)
    return {"checks": evaluate_bootstrap(facts, args.image), "details": facts}


def gather_installer(args) -> dict:
    import importlib.metadata as metadata
    import importlib.util

    prefix, base = pathlib.Path(sys.prefix).resolve(), pathlib.Path(sys.base_prefix).resolve()
    dists = {}
    for dist in metadata.distributions():
        text = dist.read_text("WHEEL") or ""
        dists[_canonical(dist.metadata["Name"])] = {
            "version": dist.version,
            "tags": sorted(line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("Tag:"))}
    spec = importlib.util.find_spec("pip")
    pip_file = pathlib.Path(spec.origin).resolve() if spec and spec.origin else None
    facts = {"prefix": str(prefix), "base_prefix": str(base), "pyvenv_cfg": (prefix / "pyvenv.cfg").is_file(),
             "distributions": dists, "pip_module": str(pip_file) if pip_file else None,
             "pip_module_in_environment": bool(pip_file) and prefix != base and prefix in pip_file.parents}
    if args.wheel_dir:
        wheel_dir = pathlib.Path(args.wheel_dir)
        files = sorted(p for p in wheel_dir.iterdir()) if wheel_dir.is_dir() else []
        facts["wheel_dir"] = {p.name: (_sha256(p.read_bytes()) if p.is_file() else "not-a-file") for p in files}
        wheel = wheel_dir / PIP_INSTALLER_WHEEL
        facts["wheel_metadata"] = _wheel_metadata(wheel) if wheel.is_file() else None
    return facts


def _wheel_metadata(wheel: pathlib.Path) -> dict | None:
    """Version and tags declared inside a wheel (read as a zip archive; nothing in it is executed)."""
    import zipfile

    try:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            info = [n for n in names if re.fullmatch(r"[^/]+\.dist-info/(METADATA|WHEEL)", n)]
            read = {n.rsplit("/", 1)[1]: (n.split("/", 1)[0], archive.read(n).decode("utf-8")) for n in info}
    except (OSError, zipfile.BadZipFile, KeyError, UnicodeDecodeError):
        return None
    meta, tags = read.get("METADATA"), read.get("WHEEL")
    version = re.search(r"^Version: (.+)$", meta[1], re.M) if meta else None
    return {"dist_info": sorted({v[0] for v in read.values()}),
            "version": version.group(1).strip() if version else None,
            "tags": sorted(line.split(":", 1)[1].strip() for line in tags[1].splitlines()
                           if line.startswith("Tag:")) if tags else []}


def evaluate_installer(stage: str, facts: dict) -> dict:
    dists = facts["distributions"]
    in_env = facts["pyvenv_cfg"] and facts["prefix"] != facts["base_prefix"]
    checks = {"virtual_environment": in_env}
    if stage in ("seed", "obtained"):
        checks["only_the_seed_installed"] = {n: d["version"] for n, d in dists.items()} == {"pip": PIP_SEED_VERSION}
        checks["pip_imported_from_environment"] = facts["pip_module_in_environment"]
    if stage == "obtained":
        checks["only_the_pinned_installer_wheel_obtained"] = facts.get("wheel_dir") == {
            PIP_INSTALLER_WHEEL: PIP_INSTALLER_SHA256}
        checks["installer_wheel_declares_pinned_version"] = facts.get("wheel_metadata") == {
            "dist_info": [f"pip-{PIP_VERSION}.dist-info"], "version": PIP_VERSION, "tags": ["py3-none-any"]}
    if stage == "final":
        checks["only_the_pinned_installer_installed"] = dists == {"pip": {"version": PIP_VERSION,
                                                                         "tags": ["py3-none-any"]}}
        checks["pip_imported_from_environment"] = facts["pip_module_in_environment"]
    return checks


def check_installer(args) -> dict:
    if args.stage == "obtained" and not args.wheel_dir:
        return {"checks": {"wheel_dir_given": False}, "details": {}}
    facts = gather_installer(args)
    return {"checks": evaluate_installer(args.stage, facts), "details": facts}


def check_environment(args) -> dict:
    import importlib.metadata as metadata

    checks, details = {}, {}
    checks["python_version"] = tuple(sys.version_info[:3]) == PYTHON_VERSION
    details["python_version"] = ".".join(map(str, sys.version_info[:3]))
    checks["cpython"] = sys.implementation.name == "cpython"
    pins = _pins(pathlib.Path(args.requirements))
    dists = {_canonical(d.metadata["Name"]): d for d in metadata.distributions()}
    installed = {name: d.version for name, d in dists.items()}
    mismatched = {n: {"pinned": v, "installed": installed.get(n)} for n, v in pins.items() if installed.get(n) != v}
    extra = sorted(n for n in installed if n not in pins and n != "pip")
    checks["pinned_distributions_exact"] = bool(pins) and not mismatched
    checks["pins_equal_selected_wheels"] = set(pins) == set(SELECTED_WHEELS)
    details.update(pinned=len(pins), mismatched=mismatched, extra_distributions=extra)
    wheels = {}
    for name, filename in SELECTED_WHEELS.items():
        dist = dists.get(name)
        text = (dist.read_text("WHEEL") or "") if dist else ""
        tags = {line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("Tag:")}
        wheels[name] = {"expected": sorted(_wheel_tags(filename)), "installed": sorted(tags)}
    wrong_wheels = sorted(n for n, w in wheels.items() if w["expected"] != w["installed"])
    checks["installed_wheels_match_selection"] = not wrong_wheels
    details["wrong_wheels"] = {n: wheels[n] for n in wrong_wheels}
    if args.exact:
        checks["no_unpinned_distributions"] = not extra
        details["pip"] = installed.get("pip")
        checks["pip_version"] = installed.get("pip") == PIP_VERSION   # the installer, not the seed
        prefix, base = pathlib.Path(sys.prefix).resolve(), pathlib.Path(sys.base_prefix).resolve()
        cfg = {}
        try:
            for line in (prefix / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    cfg[key.strip()] = value.strip()
        except OSError:
            pass
        details["pyvenv_cfg"] = cfg
        checks["virtual_environment"] = prefix != base and bool(cfg)
        checks["system_site_packages_excluded"] = cfg.get("include-system-site-packages") == "false"
        import site
        checks["user_site_excluded"] = not site.ENABLE_USER_SITE
        import sysconfig
        # Allowed: the virtual environment itself, and exactly the base interpreter's standard library (its stdlib
        # and platstdlib directories, lib-dynload inside them, and its zip). Any site-packages or dist-packages
        # directory outside the environment is not standard library.
        stdlib_roots = {pathlib.Path(sysconfig.get_path(k)).resolve() for k in ("stdlib", "platstdlib")}
        stdlib_zip = base / "lib" / f"python{sys.version_info[0]}{sys.version_info[1]}.zip"
        outside = []
        for entry in sys.path:
            if not entry:
                outside.append(entry)
                continue
            p = pathlib.Path(entry).resolve()
            in_env = prefix != base and (p == prefix or prefix in p.parents)   # only a real virtual environment
            in_stdlib = (any(p == r or r in p.parents for r in stdlib_roots)
                         and not {"site-packages", "dist-packages"} & set(p.parts)) or p == stdlib_zip.resolve()
            if not (in_env or in_stdlib):
                outside.append(entry)
        details["sys_path_outside"] = outside
        checks["import_path_isolated"] = not outside
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.backends.openssl import backend
    from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV
    details["openssl"] = backend.openssl_version_text()
    checks["openssl_version"] = details["openssl"] == OPENSSL_VERSION_TEXT
    try:
        AESGCMSIV(bytes(32))
        checks["aes_gcm_siv_available"] = True
    except UnsupportedAlgorithm:
        checks["aes_gcm_siv_available"] = False
    return {"checks": checks, "details": details}


def _tree_blobs(paths: list[str]) -> dict:
    repo = pathlib.Path.cwd().resolve().as_posix()
    out = subprocess.run(["git", "-c", f"safe.directory={repo}", "--no-optional-locks", "ls-tree", "HEAD", "--", *paths],
                         capture_output=True, text=True, check=True).stdout
    found = {}
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, blob = meta.split()
        found[path] = {"mode": mode, "type": kind, "blob": blob}
    return found


def check_vectors(args) -> dict:
    checks, details = {}, {}
    for name, (sha, blob) in VECTORS.items():
        path = VECTOR_DIR / name
        data = path.read_bytes() if path.is_file() else None
        details[name] = {"sha256": _sha256(data) if data is not None else None,
                         "blob": _git_blob(data) if data is not None else None,
                         "cr_bytes": data.count(b"\r") if data is not None else None}
        checks[f"sha256:{name}"] = details[name]["sha256"] == sha
        checks[f"blob:{name}"] = details[name]["blob"] == blob
    present = sorted(p.name for p in VECTOR_DIR.iterdir() if p.is_file()) if VECTOR_DIR.is_dir() else []
    checks["no_unexpected_vector_files"] = present == sorted(VECTORS)
    details["vector_files_present"] = present
    if args.require_git_tree:
        try:
            tree = _tree_blobs([(VECTOR_DIR / n).as_posix() for n in VECTORS])
        except (OSError, subprocess.CalledProcessError) as failure:
            tree = {}
            details["git_error"] = type(failure).__name__
        details["tree"] = tree
        for name, (_, blob) in VECTORS.items():
            entry = tree.get((VECTOR_DIR / name).as_posix(), {})
            checks[f"tree_blob:{name}"] = entry.get("blob") == blob and entry.get("mode") == "100644"
    golden = json.loads((VECTOR_DIR / "kalillac_golden_vectors.json").read_text(encoding="utf-8"))
    counts = {k: len(golden.get(k, ())) for k in GOLDEN_COUNTS}
    details["golden_counts"] = counts
    checks["golden_counts"] = counts == GOLDEN_COUNTS
    return {"checks": checks, "details": details}


def check_junit(args) -> dict:
    checks, details = {}, {}
    expected_bytes = EXPECTED_TESTS.read_bytes()
    checks["expected_list_pinned"] = _sha256(expected_bytes) == EXPECTED_TESTS_SHA256
    checks["expected_list_blob"] = _git_blob(expected_bytes) == EXPECTED_TESTS_BLOB
    expected = expected_bytes.decode("utf-8").splitlines()
    checks["expected_list_size"] = len(expected) == len(set(expected)) == EXPECTED_TOTAL

    root = ET.parse(args.file).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    totals = collections.Counter()
    for suite in suites:
        for key in ("tests", "failures", "errors", "skipped"):
            totals[key] += int(suite.get(key, "0"))
    details["suite_totals"] = dict(totals)
    executed, outcomes = [], collections.Counter()
    for case in root.iter("testcase"):
        identity = f"{case.get('classname')}::{case.get('name')}"
        executed.append(identity)
        kinds = {child.tag for child in case} & {"failure", "error", "skipped"}
        outcomes["passed" if not kinds else "+".join(sorted(kinds))] += 1
    details["case_outcomes"] = dict(outcomes)
    duplicates = sorted(i for i, n in collections.Counter(executed).items() if n > 1)
    missing = sorted(set(expected) - set(executed))
    unexpected = sorted(set(executed) - set(expected))
    per_file = collections.Counter(i.split("::", 1)[0] for i in executed)
    details.update(executed=len(executed), duplicates=duplicates, missing=missing, unexpected=unexpected,
                   per_file=dict(per_file))
    checks["suite_tests_total"] = totals["tests"] == EXPECTED_TOTAL
    checks["no_failures"] = totals["failures"] == 0 and "failure" not in "".join(outcomes)
    checks["no_errors"] = totals["errors"] == 0 and "error" not in "".join(outcomes)
    checks["no_skips"] = totals["skipped"] == 0 and "skipped" not in "".join(outcomes)
    checks["every_case_passed"] = outcomes.get("passed", 0) == EXPECTED_TOTAL == len(executed)
    checks["no_duplicates"] = not duplicates
    checks["no_missing_tests"] = not missing
    checks["no_unexpected_tests"] = not unexpected
    checks["per_file_counts"] = dict(per_file) == EXPECTED_PER_FILE
    return {"checks": checks, "details": details}


def record_metadata(args) -> dict:
    import importlib.metadata as metadata

    details = {
        "image": os.environ.get("FOUNDATION_CI_IMAGE"),
        "os_release": {k: _os_release().get(k) for k in ("ID", "VERSION_ID", "VERSION_CODENAME", "PRETTY_NAME")},
        "libc": list(platform.libc_ver()), "machine": platform.machine(), "kernel": platform.release(),
        "python": sys.version, "executable": sys.executable, "prefix": sys.prefix, "base_prefix": sys.base_prefix,
        "temporary_root": os.environ.get("FOUNDATION_TMP"),
        "pip_seed_expected": {"version": PIP_SEED_VERSION, "wheel": PIP_SEED_WHEEL, "sha256": PIP_SEED_SHA256},
        "pip_installer_expected": {"version": PIP_VERSION, "wheel": PIP_INSTALLER_WHEEL,
                                   "sha256": PIP_INSTALLER_SHA256},
        "github": {k: os.environ.get(k) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_EVENT_NAME",
                                                  "GITHUB_SHA", "GITHUB_REF", "RUNNER_OS", "RUNNER_ARCH",
                                                  "ImageOS", "ImageVersion")},
    }
    try:
        details["distributions"] = sorted(f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions())
    except Exception as failure:   # recording only
        details["distributions"] = type(failure).__name__
    try:
        repo = pathlib.Path.cwd().resolve().as_posix()
        details["head"] = subprocess.run(["git", "-c", f"safe.directory={repo}", "--no-optional-locks", "rev-parse",
                                          "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as failure:
        details["head"] = type(failure).__name__
    return {"checks": {}, "details": details}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    boot = sub.add_parser("bootstrap")
    boot.add_argument("--image", action="store_true")
    inst = sub.add_parser("installer")
    inst.add_argument("--stage", required=True, choices=("seed", "obtained", "final"))
    inst.add_argument("--wheel-dir")
    env = sub.add_parser("environment")
    env.add_argument("--requirements", required=True)
    env.add_argument("--exact", action="store_true")
    vec = sub.add_parser("vectors")
    vec.add_argument("--require-git-tree", action="store_true")
    junit = sub.add_parser("junit")
    junit.add_argument("file")
    meta = sub.add_parser("metadata")
    for p in (boot, inst, env, vec, junit, meta):
        p.add_argument("--report")
    args = parser.parse_args(argv)
    handler = {"bootstrap": check_bootstrap, "installer": check_installer, "environment": check_environment,
               "vectors": check_vectors,
               "junit": check_junit, "metadata": record_metadata}[args.command]
    result = handler(args)
    result["command"] = args.command
    result["passed"] = all(result["checks"].values())
    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.report:
        pathlib.Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
