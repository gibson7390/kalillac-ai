"""Configuration profiles for reconfigure.sh (lib.sh read_profile) and the shipped templates.

    python -m pytest deploy/release/tests/test_profiles.py -v

Runs lib.sh's own parser through bash; nothing is started, restarted or written outside tmp_path.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
LIB = HERE / "lib.sh"
TEMPLATES = sorted((HERE / "profiles").glob("*.env.template"))
N1 = HERE / "releases" / "N1-0034.env.template"
COMMIT = "a" * 40
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash")


def keys(path):
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    return values


def read(path):
    script = 'source "$1"; read_profile "$2"; echo "OK $PROFILE_NAME $PROFILE_POLICY_FLAGS_ON|$FLAGS_ON"'
    done = subprocess.run([BASH, "-c", script, "x", LIB.as_posix(), Path(path).as_posix()], capture_output=True,
                          text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


def filled(tmp_path, template, **changes):
    text = template.read_text(encoding="utf-8").replace("<40-hex RELEASE_COMMIT of N1>", COMMIT)
    for key, value in changes.items():
        text = re.sub(rf"^{key}=.*$", f"{key}={value}", text, flags=re.M)
    path = tmp_path / template.name.replace(".template", "")
    path.write_bytes(text.encode("utf-8"))
    return path


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_every_template_parses_once_its_commit_is_set(tmp_path, template):
    code, out = read(filled(tmp_path, template))
    assert code == 0 and out.startswith("OK "), out
    # The policy in force is untouched by reading a profile.
    assert out.rstrip().endswith("|")


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_a_template_states_every_flag_n1_pins_and_keeps_the_ceilings(template):
    profile, release = keys(template), keys(N1)
    stated = set(profile["FLAGS_ON"].split()) | set(profile["FLAGS_OFF"].split())
    assert set(release["FLAGS_ON"].split()) | set(release["FLAGS_OFF"].split()) <= stated
    assert {"KALILLAC_PROVIDER_CEILINGS_ENABLED", "KALILLAC_DB_ENABLED"} <= set(profile["FLAGS_ON"].split())
    assert "KALILLAC_ANONYMOUS_ABUSE_ENABLED" in profile["FLAGS_OFF"].split()      # a ceiling: never changed here
    assert "KALILLAC_REASONING_MODES_ENABLED" in profile["FLAGS_OFF"].split()      # protected AI behaviour
    assert set(profile["FLAG_VALUES"].split()) == set(release["FLAG_VALUES"].split())
    assert not any(name.endswith("_ENABLED") for name in profile.get("PROFILE_CHANGES", "").split())


def test_billing_is_on_only_in_c2():
    on = {p.name: keys(p)["FLAGS_ON"].split() for p in TEMPLATES}
    assert [name for name, flags in on.items() if "KALILLAC_BILLING_ENABLED" in flags] == ["C2-billing.env.template"]


@pytest.mark.parametrize("changes,reason", [
    ({"PROFILE_RELEASE": "abc"}, "PROFILE_RELEASE"),
    ({"PROFILE_NAME": "c1"}, "PROFILE_NAME"),
    ({"FLAGS_ON": "KALILLAC_DB_ENABLED KALILLAC_ACCOUNTS_ENABLED"}, "KALILLAC_PROVIDER_CEILINGS_ENABLED"),
    ({"FLAGS_ON": "KALILLAC_PROVIDER_CEILINGS_ENABLED KALILLAC_DB_ENABLED OPENAI_MODEL"}, "OPENAI_MODEL"),
    ({"FLAG_VALUES": "KALILLAC_ANONYMOUS_DAILY_LIMIT=10;x"}, "KALILLAC_ANONYMOUS_DAILY_LIMIT"),
    ({"PROFILE_CHANGES": "KALILLAC_BILLING_ENABLED"}, "PROFILE_CHANGES"),
    ({"FLAGS_OFF": "KALILLAC_DB_ENABLED"}, "both on and off"),
])
def test_an_unsafe_profile_is_refused(tmp_path, changes, reason):
    code, out = read(filled(tmp_path, TEMPLATES[0], **changes))
    assert code != 0 and reason in out, out


def test_a_profile_with_an_unknown_key_is_refused(tmp_path):
    path = filled(tmp_path, TEMPLATES[0])
    path.write_bytes(path.read_bytes() + b"OPENAI_MODEL=other\n")
    code, out = read(path)
    assert code != 0 and "unknown key OPENAI_MODEL" in out
