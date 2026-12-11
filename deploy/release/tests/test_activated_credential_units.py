"""The D2 -> D3 service transition against the packaged credential preflight (lib.sh runtime_credentials_ok and
runtime_credential_loaders, unchanged), on the unit files and environments activated-restore-fixture.py generates.

runtime_credentials_ok refuses any installed unit other than the service (or a writer unit) that loads a runtime
credential file, running or not: D2's stopped unit, left installed beside D3's, would halt the D3 handoff in its
preflight (Codex Website, r10). The fixture retires it first; an additional never-started unit stays refused.

Only the typed systemd D-Bus reads (credential_probe.py unit and db-user) are replaced, by reading the same unit
files, since no systemd manages these temporary units. KALILLAC_TEST_PACKAGE may name a delivered package
directory (its lib.sh and release.env); otherwise the repository's lib.sh and committed release descriptor are used."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
RELEASE = HERE.parent
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() != 0,
                                reason="root-owned credential files, as the preflight requires")
spec = importlib.util.spec_from_file_location("activated_restore_fixture_probe", HERE / "activated-restore-fixture.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
APPLICATION = "cc15862fbbbf670bc4f3dee488013ccc4dd897a0"
D2, D3, DECOY = ("kalillac-deploytest-0a1b2c3d4e.service", "kalillac-deploytest-0a1b2c3d4e-d3.service",
                 "kalillac-deploytest-0a1b2c3d4e-retired.service")
STUB = r'''
credential_probe() {   # the typed D-Bus reads, from the same unit files
    case $1 in
        db-user) printf '%s\n' 'kalillac_app enabled' ;;
        unit) sed -n "s|^LoadCredential=\([A-Za-z0-9_.-]*\):$3\$|\1|p" "$UNIT_DIRS/$2" | head -n 1 | grep . ;;
        *) return 1 ;;
    esac
}
'''


@pytest.fixture()
def fixture(tmp_path):
    package = Path(os.environ.get("KALILLAC_TEST_PACKAGE", ""))
    kd = tmp_path / "package"
    kd.mkdir()
    if package.name:
        for name in ("lib.sh", "release.env", "profile-C2R-registration.env.template", "credential_probe.py"):
            shutil.copy2(package / name, kd / name)
    else:
        for name in ("lib.sh", "credential_probe.py"):
            shutil.copy2(RELEASE / name, kd / name)
        shutil.copy2(RELEASE / "profiles" / "C2R-registration.env.template", kd / "profile-C2R-registration.env.template")
        shutil.copy2(RELEASE / "releases" / f"{APPLICATION[:8]}.env", kd / "release.env")
    for path in ("private", "rollbacks/profile", "releases/app/candidate", "units", "venv/bin"):
        (tmp_path / path).mkdir(parents=True)
    for name in ("app-password", "registration-password"):
        (tmp_path / "private" / name).write_text("synthetic\n")
        os.chmod(tmp_path / "private" / name, 0o600)
    common = (str(tmp_path / "releases/app"), str(tmp_path / "venv"), APPLICATION)
    rest = ("55383", "55384", "khapp", "khrec", "khdb", "khedge")
    previous = os.umask(0o077)   # as activated-restore-fixture.sh generates them
    try:
        probe.runtime(str(tmp_path), *common, "hosted-activated-recovery", "kalillac_dr_aaaaaaaaaaaaaaaa", "55382", *rest,
                      D2)
        probe.runtime(str(tmp_path), *common, "hosted-activated-recovery-d3", "kalillac_dr_bbbbbbbbbbbbbbbb", "55385",
                      *rest, D3, "3")
    finally:
        os.umask(previous)
    return tmp_path


def _packaged(fixture: Path, installed: dict[str, str], action: str):
    units = fixture / "units"
    for unit in units.iterdir():
        unit.unlink()
    for unit, source in installed.items():
        shutil.copy2(fixture / "private" / source, units / unit)
    script = (f"set -euo pipefail\nexport KALILLAC_DEPLOY_ENV={fixture}/disposable3.env\n"
              f"source {fixture}/package/lib.sh\nload_all_conf\nUNIT_DIRS={units}\n" + STUB +
              {"loaders": "runtime_credential_loaders\n",
               "preflight": "runtime_credentials_ok && printf '%s\\n' RUNTIME_CREDENTIALS_PREFLIGHT_PASS\n"}[action])
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)


def test_d2s_installed_unit_beside_d3s_is_refused_by_the_preflight(fixture):
    result = _packaged(fixture, {D2: "app.service", D3: "app3.service"}, "preflight")
    assert result.returncode != 0
    assert (f"ERROR: {D2} loads the runtime credential {fixture}/private/app-password but is neither {D3} "
            "nor a writer unit") in result.stderr


def test_after_d2_is_retired_only_d3_loads_the_credentials_and_the_preflight_passes(fixture):
    loaders = _packaged(fixture, {D3: "app3.service"}, "loaders")
    assert loaders.returncode == 0, loaders.stderr
    assert loaders.stdout.split() == [D3]
    preflight = _packaged(fixture, {D3: "app3.service"}, "preflight")
    assert preflight.returncode == 0, preflight.stderr
    assert preflight.stdout.split() == ["RUNTIME_CREDENTIALS_PREFLIGHT_PASS"]


def test_an_additional_never_started_unit_loading_the_credentials_stays_refused(fixture):
    result = _packaged(fixture, {D3: "app3.service", DECOY: "app.service"}, "preflight")
    assert result.returncode != 0
    assert (f"ERROR: {DECOY} loads the runtime credential {fixture}/private/app-password but is neither {D3} "
            "nor a writer unit") in result.stderr


def test_the_fixture_retires_d2_before_installing_d3_and_runs_the_packaged_preflight():
    text = (HERE / "activated-restore-fixture.sh").read_text()
    needles = ("ACTIVATED_HANDOFF_COLD_CLONE_REFUSED", "fixture_step d2-service-stop", "d2-service-inactive",
               'rm -f -- "/run/systemd/system/$service"', "fixture_step d2-service-retire-reload",
               "d2-service-retired", "ACTIVATED_D2_SERVICE_RETIRED", "mark second-recovery-target",
               'install -m 0644 "$private/app3.service" "/run/systemd/system/$service3"',
               "fixture_step second-credential-loaders", "fixture_step second-credential-preflight packaged",
               'install -m 0644 "$private/app.service" "/run/systemd/system/$retired_decoy"',
               "credential-decoy-refused.log", 'rm -f -- "/run/systemd/system/$retired_decoy"',
               "fixture_step second-credential-preflight-final", "ACTIVATED_SECOND_RECOVERY_CREDENTIAL_PREFLIGHT_PASS",
               "fixture_step second-recovery-handoff")
    positions = [text.index(needle) for needle in needles]
    assert positions == sorted(positions)
    assert "source \"$package/lib.sh\"" in text and "runtime_credentials_ok" in text
