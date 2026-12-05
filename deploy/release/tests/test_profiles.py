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


def test_billing_is_on_only_from_c3_and_never_without_account_recovery():
    # B5: account recovery (C2) comes before payments (C3); every profile with billing on keeps recovery on.
    on = {p.name: keys(p)["FLAGS_ON"].split() for p in TEMPLATES}
    assert [name for name, flags in on.items() if "KALILLAC_BILLING_ENABLED" in flags] == [
        "C3-billing.env.template", "F1-files.env.template"]
    for name, flags in on.items():
        if "KALILLAC_BILLING_ENABLED" in flags:
            assert "KALILLAC_ACCOUNT_RECOVERY_ENABLED" in flags, name


PROTECTED_AI = {"KALILLAC_FILES_ENABLED", "KALILLAC_FILES_IMAGES_ENABLED", "KALILLAC_REASONING_MODES_ENABLED"}


@pytest.mark.parametrize("name", ["C1-commercial.env.template", "C2-recovery.env.template", "C3-billing.env.template"])
def test_the_commercial_activation_never_turns_on_protected_ai_behaviour(name):
    profile = keys(HERE / "profiles" / name)
    assert PROTECTED_AI <= set(profile["FLAGS_OFF"].split())
    assert not PROTECTED_AI & set(profile["FLAGS_ON"].split())
    assert not any(n.startswith("KALILLAC_FILES_") for n in profile["PROFILE_CHANGES"].split())
    assert profile.get("PROFILE_AI_BEHAVIOUR", "") == ""
    # Bound to the release and deployment application startup requires (added by C1; reconfigure.sh expects
    # both values for every V1 profile), with the V1 latch active.
    if name.startswith("C1"):
        assert {"KALILLAC_RELEASE_SHA", "KALILLAC_DEPLOYMENT_ID"} <= set(profile["PROFILE_CHANGES"].split())
    assert profile["PROFILE_V1_LATCH"] == "active"
    assert {"argon2", "psycopg", "sqlalchemy"} <= set(profile["PROFILE_IMPORTS"].split())


def test_account_recovery_is_its_own_profile_on_top_of_c1_with_billing_still_off():
    # B5: C2 adds only the V1 reset route (verified email required by v1_issue_reset_token, one-time tokens, every
    # session ended by the reset) and its email settings, with billing still off; C3 then adds only billing.
    c1, c2, c3 = (keys(HERE / "profiles" / name) for name in (
        "C1-commercial.env.template", "C2-recovery.env.template", "C3-billing.env.template"))
    assert set(c2["FLAGS_ON"].split()) - set(c1["FLAGS_ON"].split()) == {"KALILLAC_ACCOUNT_RECOVERY_ENABLED"}
    assert set(c1["FLAGS_ON"].split()) <= set(c2["FLAGS_ON"].split())
    assert set(c1["FLAGS_OFF"].split()) - set(c2["FLAGS_OFF"].split()) == {"KALILLAC_ACCOUNT_RECOVERY_ENABLED"}
    assert "KALILLAC_BILLING_ENABLED" in c2["FLAGS_OFF"].split()
    assert {"KALILLAC_V1_ACCOUNT_SECURITY_ENABLED", "KALILLAC_ACCOUNTS_ENABLED"} <= set(c2["FLAGS_ON"].split())
    assert {"KALILLAC_ACCOUNT_EMAIL_VERIFICATION_ENABLED", "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED"} <= set(
        c2["FLAGS_OFF"].split())
    assert set(c2["PROFILE_CHANGES"].split()) == {"KALILLAC_ACCOUNT_RECOVERY_URL", "KALILLAC_EMAIL_PROVIDER",
                                                  "KALILLAC_RESEND_API_KEY", "KALILLAC_EMAIL_FROM"}
    assert {"kalillac_accounts.recovery_router", "kalillac_accounts.email_provider"} <= set(c2["PROFILE_IMPORTS"].split())
    assert set(c1["PROFILE_IMPORTS"].split()) <= set(c2["PROFILE_IMPORTS"].split())
    assert "stripe" not in c2["PROFILE_IMPORTS"].split()
    assert (c2["EMPTY_TABLES"], c2["INACTIVE_GET"], c2["INACTIVE_POST"], c2["INACTIVE_PREFIXES"]) == (
        c1["EMPTY_TABLES"], c1["INACTIVE_GET"], c1["INACTIVE_POST"], c1["INACTIVE_PREFIXES"])
    assert c2.get("PROFILE_AI_BEHAVIOUR", "") == "" and c2["PROFILE_V1_LATCH"] == "active"
    # C3: billing on top of C2, recovery kept on.
    assert set(c3["FLAGS_ON"].split()) - set(c2["FLAGS_ON"].split()) == {"KALILLAC_BILLING_ENABLED"}
    assert set(c2["FLAGS_ON"].split()) <= set(c3["FLAGS_ON"].split())
    assert set(c2["PROFILE_IMPORTS"].split()) <= set(c3["PROFILE_IMPORTS"].split())
    assert "stripe" in c3["PROFILE_IMPORTS"].split()
    assert "KALILLAC_ACCOUNT_RECOVERY_ENABLED" in c1["FLAGS_OFF"].split()
    package = (HERE / "package.sh").read_text(encoding="utf-8")
    packaged = package.split("readonly PROFILES=(", 1)[1].split(")", 1)[0].split()
    assert packaged.index("C2-recovery.env.template") < packaged.index("C3-billing.env.template")


def test_the_file_assistant_is_its_own_owner_supervised_profile_on_top_of_c3():
    f1, c3 = keys(HERE / "profiles" / "F1-files.env.template"), keys(HERE / "profiles" / "C3-billing.env.template")
    assert f1["PROFILE_AI_BEHAVIOUR"] == "owner-supervised"
    assert set(f1["FLAGS_ON"].split()) - set(c3["FLAGS_ON"].split()) == {"KALILLAC_FILES_ENABLED"}
    assert set(c3["FLAGS_OFF"].split()) - set(f1["FLAGS_OFF"].split()) == {"KALILLAC_FILES_ENABLED"}
    assert "stripe" in c3["PROFILE_IMPORTS"].split()


def test_the_reconfiguration_refuses_unsupervised_ai_behaviour_and_turning_billing_off():
    script = (HERE / "reconfigure.sh").read_text(encoding="utf-8")
    assert 'readonly PROTECTED_AI_FLAGS="KALILLAC_FILES_ENABLED KALILLAC_FILES_IMAGES_ENABLED KALILLAC_REASONING_MODES_ENABLED"' in script
    assert "kalillac-ai-behaviour v1 $RELEASE_COMMIT $PROFILE_NAME" in script
    assert '[[ "$CHANGED_NOW" == "$AI_CHANGES" ]] || die' in script
    assert 'die "the profile turns billing off' in script


@pytest.mark.parametrize("changes,reason", [
    ({"PROFILE_RELEASE": "abc"}, "PROFILE_RELEASE"),
    ({"PROFILE_NAME": "c1"}, "PROFILE_NAME"),
    ({"FLAGS_ON": "KALILLAC_DB_ENABLED KALILLAC_ACCOUNTS_ENABLED"}, "KALILLAC_PROVIDER_CEILINGS_ENABLED"),
    ({"FLAGS_ON": "KALILLAC_PROVIDER_CEILINGS_ENABLED KALILLAC_DB_ENABLED OPENAI_MODEL"}, "OPENAI_MODEL"),
    ({"FLAG_VALUES": "KALILLAC_ANONYMOUS_DAILY_LIMIT=10;x"}, "KALILLAC_ANONYMOUS_DAILY_LIMIT"),
    ({"PROFILE_CHANGES": "KALILLAC_BILLING_ENABLED"}, "PROFILE_CHANGES"),
    ({"FLAGS_OFF": "KALILLAC_DB_ENABLED"}, "both on and off"),
    ({"PROFILE_V1_LATCH": ""}, "PROFILE_V1_LATCH=active"),
    ({"PROFILE_V1_LATCH": "prepared"}, "PROFILE_V1_LATCH=active"),
    ({"PROFILE_IMPORTS": "argon2 os;rm"}, "PROFILE_IMPORTS"),
    ({"PROFILE_IMPORTS": "../x"}, "PROFILE_IMPORTS"),
])
def test_an_unsafe_profile_is_refused(tmp_path, changes, reason):
    code, out = read(filled(tmp_path, TEMPLATES[0], **changes))
    assert code != 0 and reason in out, out


def test_a_latch_or_ai_behaviour_declaration_outside_its_profile_is_refused(tmp_path):
    no_v1 = filled(tmp_path, TEMPLATES[0], FLAGS_ON=keys(TEMPLATES[0])["FLAGS_ON"].replace(
        " KALILLAC_V1_ACCOUNT_SECURITY_ENABLED", ""), FLAGS_OFF=keys(TEMPLATES[0])["FLAGS_OFF"]
        + " KALILLAC_V1_ACCOUNT_SECURITY_ENABLED")
    code, out = read(no_v1)
    assert code != 0 and "PROFILE_V1_LATCH is only for a profile with V1" in out
    path = filled(tmp_path, TEMPLATES[0])
    path.write_bytes(path.read_bytes() + b"PROFILE_AI_BEHAVIOUR=yes\n")
    code, out = read(path)
    assert code != 0 and "PROFILE_AI_BEHAVIOUR must be empty or owner-supervised" in out


def test_a_profile_with_an_unknown_key_is_refused(tmp_path):
    path = filled(tmp_path, TEMPLATES[0])
    path.write_bytes(path.read_bytes() + b"OPENAI_MODEL=other\n")
    code, out = read(path)
    assert code != 0 and "unknown key OPENAI_MODEL" in out
