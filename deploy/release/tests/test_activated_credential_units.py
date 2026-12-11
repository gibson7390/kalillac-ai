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
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURE = (HERE / "activated-restore-fixture.sh").read_text()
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
    text = FIXTURE
    needles = ("ACTIVATED_HANDOFF_COLD_CLONE_REFUSED", "fixture_step d2-service-stop", "d2-service-inactive",
               'rm -f -- "/run/systemd/system/$service"', "fixture_step d2-service-retire-reload",
               "d2-service-retired", "ACTIVATED_D2_SERVICE_RETIRED", "mark second-recovery-target",
               'install -m 0644 "$private/app3.service" "/run/systemd/system/$service3"',
               "credential_step second-credential-residue credential_residue",
               "credential_step second-credential-loaders credential_loaders d3",
               "fixture_step second-credential-preflight packaged_credentials preflight",
               '[[ $(<"$private/second-credential-preflight.log") == RUNTIME_CREDENTIALS_PREFLIGHT_PASS ]]',
               'install -m 0644 "$private/app.service" "/run/systemd/system/$retired_decoy"',
               "credential_step credential-decoy-loaders credential_loaders d3,decoy",
               "credential-decoy-refused.log", 'rm -f -- "/run/systemd/system/$retired_decoy"',
               "credential_step second-credential-residue-final credential_residue",
               "credential_step second-credential-loaders-final credential_loaders d3",
               "fixture_step second-credential-preflight-final packaged_credentials preflight",
               '[[ $(<"$private/second-credential-preflight-final.log") == RUNTIME_CREDENTIALS_PREFLIGHT_PASS ]]',
               "ACTIVATED_SECOND_RECOVERY_CREDENTIAL_PREFLIGHT_PASS", "fixture_step second-recovery-handoff")
    positions = [text.index(needle) for needle in needles]
    assert positions == sorted(positions)
    wrapper = text[text.index("packaged_credentials() {"):text.index("credential_residue() {")]
    # A fresh process, as production runs the guard: no inherited trap, option or variable; the guard's plain call.
    assert "/usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin" in wrapper and "/bin/bash -c '" in wrapper
    assert "runtime_credentials_ok; printf" in wrapper and "runtime_credentials_ok &&" not in wrapper
    assert '[[ $(<"$private/second-credential-loaders.log") == "$service3" ]]' not in text


# The complete credential section of the fixture, verbatim, in the fixture's own shell context (set -Eeuo pipefail, its
# ERR trap that prints to stdout, fixture_step), against the packaged lib.sh and its real UNIT_DIRS, inside a private
# mount namespace: tmpfs over /run/systemd/system and /etc/systemd/system, and /usr/local/lib/systemd/system absent
# (as on the hosted runner, where the guard's grep over it fails inside a command substitution).
R12_WRAPPER = r"""packaged_credentials() (   # the r12 form: a subshell of the fixture, inheriting its ERR trap
    set -euo pipefail
    export KALILLAC_DEPLOY_ENV="$fixture/disposable3.env"
    source "$package/lib.sh"
    load_all_conf
    case $1 in
        loaders) runtime_credential_loaders ;;
        preflight) runtime_credentials_ok && printf '%s\n' RUNTIME_CREDENTIALS_PREFLIGHT_PASS ;;
    esac
)
"""
EDGE = "kalillac-deploytest-0a1b2c3d4e-nginx.service"
STEPS = re.findall(r"^credential_step .*\n", FIXTURE, re.M)
DECOY_IN = 'install -m 0644 "$private/app.service" "/run/systemd/system/$retired_decoy"\n'
DECOY_OUT = 'rm -f -- "/run/systemd/system/$retired_decoy"\n'


def _block(start, end):
    i = FIXTURE.index(start)
    return FIXTURE[i:re.compile(end, re.M).search(FIXTURE, i).end()]


def _in_fixture_context(fx: Path, units: str, steps: str, override: str = ""):
    helpers = (_block("fixture_error() {", r"^trap 'fixture_error.*\n") + _block("mark() {", r"\n")
               + _block("fixture_step() {", r"^}\n"))
    credential = FIXTURE[FIXTURE.index("packaged_credentials() {"):FIXTURE.index(STEPS[0])]
    script = "\n".join(("set -Eeuo pipefail", "umask 077", "export LC_ALL=C", f"fixture={fx}", f"private={fx}/private",
                        f"package={fx}/package", "id=0a1b2c3d4e", f"service={D2}", f"service3={D3}",
                        f"retired_decoy={DECOY}", f"edge_service={EDGE}", f"probe={HERE}/activated-restore-fixture.py",
                        "stage=start", helpers, credential, override, steps, "echo CREDENTIAL_SECTION_DONE"))
    (fx / "section.sh").write_text(script)
    namespace = ("set -e; mount -t tmpfs tmpfs /run/systemd/system; mount -t tmpfs tmpfs /etc/systemd/system; "
                 "if [[ -d /usr/local/lib/systemd ]]; then mount -t tmpfs tmpfs /usr/local/lib/systemd; fi; "
                 f"install -m 0644 {fx}/private/app3.service /run/systemd/system/{D3}; "
                 f"install -m 0644 {fx}/private/edge.service /run/systemd/system/{EDGE}; "
                 f"{units} bash {fx}/section.sh")
    result = subprocess.run(["unshare", "--mount", "--propagation", "private", "bash", "-c", namespace],
                            capture_output=True, text=True, timeout=120, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    assert str(fx) not in result.stdout          # only sanitized classifications are printed, never a path
    return result, [line for line in result.stdout.splitlines() if line.startswith("ACTIVATED_CREDENTIAL_")]


def test_the_fixtures_credential_section_lists_exactly_d3_and_the_decoy_while_installed(fixture):
    os.chmod(fixture, 0o755)
    result, verdicts = _in_fixture_context(
        fixture, "", STEPS[0] + STEPS[1] + DECOY_IN + STEPS[2] + DECOY_OUT + STEPS[3] + STEPS[4])
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.rstrip().endswith("CREDENTIAL_SECTION_DONE")
    residue = ("ACTIVATED_CREDENTIAL_UNIT_RESIDUE dirs=5 missing_dirs=1 fixture_entries=d3:unit;edge:unit "
               "fixture_symlinks=0 credential_references=d3 verdict=pass")
    only_d3 = ("ACTIVATED_CREDENTIAL_LOADERS expected=d3 exit=0 count=1 units=d3 unexpected=none stderr_lines=0 "
               "stderr=none verdict=pass")
    assert verdicts == [residue, only_d3,
                        "ACTIVATED_CREDENTIAL_LOADERS expected=d3,decoy exit=0 count=2 units=d3,decoy unexpected=none "
                        "stderr_lines=0 stderr=none verdict=pass", residue, only_d3]
    assert "ACTIVATED_FIXTURE_ERROR" not in result.stdout


def test_the_r12_wrapper_lists_the_fixtures_own_error_trap_output_and_is_refused(fixture):
    os.chmod(fixture, 0o755)
    result, verdicts = _in_fixture_context(fixture, "", STEPS[1], R12_WRAPPER)
    assert result.returncode != 0
    assert verdicts == ["ACTIVATED_CREDENTIAL_LOADERS expected=d3 exit=0 count=5 units=d3,fixture-diagnostic,"
                        "fixture-diagnostic,fixture-diagnostic,fixture-diagnostic unexpected=fixture-diagnostic "
                        "stderr_lines=0 stderr=none verdict=fail"]


@pytest.mark.parametrize("units, residue, loaders", [
    (f"install -m 0644 {{fx}}/private/app.service /run/systemd/system/{D2};",
     "fixture_entries=d2:unit;d3:unit;edge:unit fixture_symlinks=0 credential_references=d2,d3 verdict=fail",
     "count=2 units=d2,d3 unexpected=d2"),
    ("printf '[Service]\\nEnvironment=READER={fx}/private/app-password\\n' >/etc/systemd/system/stray-reader.service;",
     "fixture_entries=d3:unit;edge:unit fixture_symlinks=0 credential_references=d3,system verdict=fail",
     "count=2 units=d3,other-unit unexpected=other-unit"),
], ids=["d2-left-installed", "foreign-unit-naming-a-credential"])
def test_an_unexpected_loader_fails_the_residue_and_loader_checks_by_class(fixture, units, residue, loaders):
    os.chmod(fixture, 0o755)
    steps = STEPS[0].rstrip("\n") + " || true\n" + STEPS[1].rstrip("\n") + " || true\n"
    result, verdicts = _in_fixture_context(fixture, units.format(fx=fixture), steps)
    assert result.returncode == 0, result.stderr
    assert verdicts == ["ACTIVATED_CREDENTIAL_UNIT_RESIDUE dirs=5 missing_dirs=1 " + residue,
                        f"ACTIVATED_CREDENTIAL_LOADERS expected=d3 exit=0 {loaders} stderr_lines=0 stderr=none "
                        "verdict=fail"]
