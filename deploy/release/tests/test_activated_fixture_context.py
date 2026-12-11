"""The activated restore fixture's isolated identities start in a directory they can traverse.

Hosted run 48707361898 stopped at recovery-checkout-clone (exit 128, permission denied). The workflow runs the fixture
from the checkout beneath /home/runner (0750), runuser keeps the caller's working directory, and git resolves that
directory while it discovers a repository. The fixture now starts at / before its first isolated command, and proves
the context of the later recovery commands (each identity at /, the recovery identity's git reading the bundle) before
it builds anything.

The executable test needs root on Linux and the system's `nobody` account; it changes nothing outside its own
temporary directory.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parent / "activated-restore-fixture.sh"
TEXT = FIXTURE.read_text(encoding="utf-8")
AS = re.search(r"^as\(\) \{.*\}$", TEXT, re.M).group(0)


def test_the_fixture_starts_at_root_before_any_isolated_command():
    lines = TEXT.splitlines()
    start = lines.index("cd /")
    isolated = [i for i, line in enumerate(lines)
                if not line.lstrip().startswith(("#", "as()")) and re.search(r'(^|\s)(as "\$|runuser )', line)]
    assert isolated and start < isolated[0]
    assert lines.index('script=$(dirname "$(realpath -e -- "$0")")') < start      # $0 resolved before the cd
    assert "runner_venv=$(realpath -e -- \"$2\")" in TEXT and "package=$(realpath -e -- \"$1\")" in TEXT


def test_the_later_recovery_context_is_proven_before_the_build():
    probes = TEXT.index("identity-${identity%%:*}-working-directory")
    git = TEXT.index('fixture_step identity-recovery-git-bundle as "$rec" git ls-remote --heads "$bundle" "$ref"')
    assert probes < git < TEXT.index("fixture_step postgres-init-source") < TEXT.index("fixture_step recovery-checkout-clone")


def _bash(script):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0 or shutil.which("git") is None,
                    reason="needs root on Linux and git")
def test_the_hosted_boundary_and_its_correction_with_the_fixtures_own_helper():
    base = Path(tempfile.mkdtemp(prefix="kalillac-fixture-context."))
    try:
        base.chmod(0o755)
        home = base / "home-runner"                       # /home/runner: 0750, not the isolated identity's
        workspace = home / "work" / "kalillac-ai"
        workspace.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        home.chmod(0o750)
        (home / "work").chmod(0o755)
        workspace.chmod(0o755)
        package, src, vault = base / "package", base / "src", base / "vault"
        package.mkdir(mode=0o755)
        subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
        subprocess.run(["git", "-C", str(src), "-c", "user.email=f@x", "-c", "user.name=f", "commit", "-q",
                        "--allow-empty", "-m", "one"], check=True)
        subprocess.run(["git", "-C", str(src), "branch", "-q", "kalillac-package-test"], check=True)
        sha = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"], check=True, capture_output=True,
                             text=True).stdout.strip()
        bundle = package / "source.bundle"
        subprocess.run(["git", "-C", str(src), "bundle", "create", "-q", str(bundle),
                        "refs/heads/kalillac-package-test"], check=True)
        bundle.chmod(0o644)
        vault.mkdir(mode=0o700)
        shutil.chown(vault, "nobody")
        common = f'fixture={base}\n{AS}\ncd {workspace}\n'
        probe = 'as nobody /bin/sh -c \'test "$(pwd -P)" = /\''
        cwd_stat = "as nobody /usr/bin/python3 -I -c 'import os; os.stat(os.getcwd())'"

        # The success marker must come from the switched process after it observes EACCES.
        before = _bash(common + """as nobody /usr/bin/python3 -I -B - <<'PY'
import errno
import os
import pwd

identity = pwd.getpwnam("nobody")
if not (os.getuid() == os.geteuid() == identity.pw_uid != 0
        and os.getgid() == os.getegid() == identity.pw_gid):
    raise SystemExit("Working-directory probe did not run as nobody")
cwd = os.getcwd()
if cwd == "/":
    raise SystemExit("Negative probe lost the inherited working directory")
try:
    os.stat(cwd)
except OSError as exc:
    if exc.errno != errno.EACCES:
        raise
else:
    raise SystemExit("Inherited working directory was accessible")
print("NOBODY_WORKDIR_EACCES")
PY
""")
        assert before.returncode == 0 and before.stdout.splitlines() == ["NOBODY_WORKDIR_EACCES"], before

        # After: the fixture's own `cd /`, then the commands of recovery-checkout-clone and -pin and the new probes.
        after = _bash(common + "cd /\n" + "set -e\n" + f"{cwd_stat}\n{probe}\n"
                      f"as nobody git ls-remote --heads {bundle} refs/heads/kalillac-package-test >/dev/null\n"
                      f"as nobody git clone --quiet --branch kalillac-package-test {bundle} {vault}/release\n"
                      f"as nobody git -C {vault}/release -c advice.detachedHead=false checkout --quiet --detach {sha}\n"
                      f"as nobody ssh-keygen -q -t ed25519 -N '' -f {vault}/signing\n"
                      "echo CONTEXT_OK")
        assert after.returncode == 0 and after.stdout.strip().endswith("CONTEXT_OK"), after
        assert (vault / "release" / ".git").is_dir() and (vault / "release").stat().st_uid != 0
    finally:
        if re.fullmatch(r"/tmp/kalillac-fixture-context\.[A-Za-z0-9_]+", str(base)):
            shutil.rmtree(base)
