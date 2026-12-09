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
    values, pinned = set(profile["FLAG_VALUES"].split()), set(release["FLAG_VALUES"].split())
    assert pinned <= values
    # Beyond the release's pinned values, only the dependent finance value (with the safeguards on) and the Spaces
    # admission mode (with Spaces on; owner decision S1).
    assert values - pinned == {"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true", "KALILLAC_SPACES_ACCESS=verified"}
    assert {"KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED", "KALILLAC_SPACES_ENABLED"} <= set(profile["FLAGS_ON"].split())
    assert not any(name.endswith("_ENABLED") for name in profile.get("PROFILE_CHANGES", "").split())
    for name in ("KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS", "KALILLAC_SPACES_ACCESS"):
        assert name not in profile.get("PROFILE_CHANGES", "").split()


def test_billing_is_on_only_from_c3_and_never_without_account_recovery():
    # B5: account recovery (C2) comes before payments (C3); every profile with billing on keeps recovery on.
    on = {p.name: keys(p)["FLAGS_ON"].split() for p in TEMPLATES}
    assert [name for name, flags in on.items() if "KALILLAC_BILLING_ENABLED" in flags] == [
        "C3-billing.env.template", "C3R-billing.env.template", "F1-files.env.template", "F1R-files.env.template"]
    for name, flags in on.items():
        if "KALILLAC_BILLING_ENABLED" in flags:
            assert "KALILLAC_ACCOUNT_RECOVERY_ENABLED" in flags, name


PROTECTED_AI = {"KALILLAC_FILES_ENABLED", "KALILLAC_FILES_IMAGES_ENABLED", "KALILLAC_REASONING_MODES_ENABLED"}


@pytest.mark.parametrize("name", ["C1-commercial.env.template", "C2-recovery.env.template", "C3-billing.env.template",
                                  "C2R-registration.env.template", "C3R-billing.env.template"])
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


# ---------------------------------------------------------------- C1's financial settings (M1 finding, 2026-12-09)
# The approved pricing bills a request above 272,000 input tokens at four long-context rates. The release's own
# pricing loader requires all four with a numeric threshold, so C1 must allow their names; it must still allow no
# ceiling, no flag and no name the finance configuration does not know.
def _load(path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pricing():
    import sys
    candidate = str(HERE.parents[1] / "candidate")
    if candidate not in sys.path:
        sys.path.insert(0, candidate)
    from kalillac_finance import pricing
    return pricing


# The approved prices (candidate/tests/finance_test_support.py OFFICIAL_PRICES), used here only to load them through
# the release's loader; the template carries names only.
APPROVED_PRICES = {
    "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED": "true",
    "KALILLAC_PRICE_OPENAI_MODEL": "gpt-6-luna",
    "KALILLAC_PRICE_OPENAI_INPUT_USD_PER_MTOK": "0.10", "KALILLAC_PRICE_OPENAI_CACHED_INPUT_USD_PER_MTOK": "0.01",
    "KALILLAC_PRICE_OPENAI_CACHE_WRITE_USD_PER_MTOK": "0.125", "KALILLAC_PRICE_OPENAI_OUTPUT_USD_PER_MTOK": "0.50",
    "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS": "272000",
    "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_INPUT_USD_PER_MTOK": "0.20",
    "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_CACHED_INPUT_USD_PER_MTOK": "0.02",
    "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_CACHE_WRITE_USD_PER_MTOK": "0.25",
    "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_OUTPUT_USD_PER_MTOK": "0.75",
    "KALILLAC_FINANCE_OPENAI_INPUT_OVERHEAD_TOKENS": "8192",
    "KALILLAC_PRICE_BRAVE_USD_PER_REQUEST": "0.005", "KALILLAC_PRICE_TAVILY_USD_PER_CREDIT": "0.008",
    "KALILLAC_FINANCE_TAVILY_MAX_CREDITS_SEARCH_BASIC": "1", "KALILLAC_FINANCE_TAVILY_MAX_CREDITS_SEARCH_ADVANCED": "2",
    "KALILLAC_FINANCE_TAVILY_MAX_CREDITS_EXTRACT_BASIC": "1", "KALILLAC_FINANCE_TAVILY_MAX_CREDITS_EXTRACT_ADVANCED": "2",
}
# The provider ceilings lib.sh fingerprints (CEILING_VARS): a profile never changes them.
CEILINGS = re.compile(r"^KALILLAC_(PROVIDER_CEILINGS_ENABLED|ANONYMOUS_ABUSE_ENABLED|ANONYMOUS_SESSION_[A-Z_]+|"
                      r"(OPENAI|BRAVE|TAVILY)_(TOTAL_ATTEMPTS|ANONYMOUS_ATTEMPTS|PERIOD_SECONDS))$")


def c1_changes():
    return set(keys(HERE / "profiles" / "C1-commercial.env.template")["PROFILE_CHANGES"].split())


def test_c1_allows_the_approved_long_context_pricing_and_nothing_beyond_the_finance_configuration():
    pricing = _pricing()
    changes = c1_changes()
    assert {pricing.LONG_CONTEXT_ABOVE, *pricing.LONG_CONTEXT_RATES.values()} <= changes
    financial = {n for n in changes if n.startswith(("KALILLAC_PRICE_", "KALILLAC_FINANCE_"))}
    assert financial <= pricing.KNOWN, financial - pricing.KNOWN
    assert not any(CEILINGS.match(n) for n in changes)
    # The approved prices load through the release's own loader: the threshold and its four rates.
    table = pricing.load_pricing(APPROVED_PRICES)
    assert table.openai.long_context is not None and table.openai.long_context.above_input_tokens == 272000


def test_envcheck_admits_the_approved_pricing_under_c1_and_refuses_what_c1_does_not_allow():
    envcheck = _load(HERE / "envcheck.py", "envcheck_for_profiles")
    changes = c1_changes()
    running = {"KALILLAC_PROVIDER_CEILINGS_ENABLED": "true", "KALILLAC_OPENAI_TOTAL_ATTEMPTS": "100",
               "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED": "false"}
    flags = {"KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED"}          # a flag changes through the profile's flag lists
    nxt = {**running, **APPROVED_PRICES}
    assert envcheck.compare(nxt, running, set(), changes | flags) == []
    # Negative control: the profile as it was (no long-context rates) refuses the approved pricing, naming them.
    before = changes - set(_pricing().LONG_CONTEXT_RATES.values())
    with pytest.raises(envcheck.Refuse, match="KALILLAC_PRICE_OPENAI_LONG_CONTEXT_INPUT_USD_PER_MTOK"):
        envcheck.compare(nxt, running, set(), before | flags)
    # A ceiling, and a price name the finance configuration does not know, are still refused.
    with pytest.raises(envcheck.Refuse, match="KALILLAC_OPENAI_TOTAL_ATTEMPTS"):
        envcheck.compare({**nxt, "KALILLAC_OPENAI_TOTAL_ATTEMPTS": "1000"}, running, set(), changes | flags)
    with pytest.raises(envcheck.Refuse, match="KALILLAC_PRICE_OPENAI_LONG_CONTEXT_REASONING_USD_PER_MTOK"):
        envcheck.compare({**nxt, "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_REASONING_USD_PER_MTOK": "0"}, running, set(),
                         changes | flags)


def test_the_long_context_rates_are_still_refused_without_a_threshold_or_in_part():
    # The settlement protections stay the loader's: rates without a threshold, or a threshold without all four
    # rates, are refused by the application whatever the profile allows.
    pricing = _pricing()
    with pytest.raises(pricing.PricingConfigError, match="requires"):
        pricing.load_pricing({**APPROVED_PRICES, "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_ABOVE_INPUT_TOKENS": "none"})
    partial = {k: v for k, v in APPROVED_PRICES.items() if k != "KALILLAC_PRICE_OPENAI_LONG_CONTEXT_OUTPUT_USD_PER_MTOK"}
    with pytest.raises(pricing.PricingConfigError):
        pricing.load_pricing(partial)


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


# ---------------------------------------------------------------- D2: the dependent finance setting (M1, 2026-12-09)
# KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true is refused by the application's finance loader while the Financial
# Safeguards are off. It was a PROFILE_CHANGES name (the operator's EnvironmentFile), which a rollback never touches:
# the previous policy (safeguards off) then failed to load and a failed C1 could not roll back to a running service.
# It is now a FLAG_VALUES entry, written to the profile's drop-in and restored with it. The next-start environments
# below are composed as systemd composes them (the unit's Environment=, the profile drop-in's Environment= lines from
# reconfigure.sh's REAL flag_lines, then the EnvironmentFile, which overrides both) and loaded with the REAL
# kalillac_finance.config.load_financial_config.
RECONFIGURE = HERE / "reconfigure.sh"
CHAIN = ["C1-commercial.env.template", "C2-recovery.env.template", "C3-billing.env.template"]
OPERATOR_VALUES = {
    **{k: v for k, v in APPROVED_PRICES.items() if k != "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED"},
    "KALILLAC_FINANCE_OPENAI_IMAGE_INPUT_TOKENS": "1500",
    "KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD": "1.00", "KALILLAC_FINANCE_DAY_FREE_LIMIT_USD": "0.40",
    "KALILLAC_FINANCE_DAY_PAID_LIMIT_USD": "0.40", "KALILLAC_FINANCE_MONTH_GLOBAL_LIMIT_USD": "31.00",
    "KALILLAC_FINANCE_MONTH_FREE_LIMIT_USD": "12.40", "KALILLAC_FINANCE_MONTH_PAID_LIMIT_USD": "12.40",
    "KALILLAC_FINANCE_MIN_HEADROOM_PERCENT": "10",
    **{f"KALILLAC_FINANCE_{p}_{v}_LIMIT_USD": ("1.00" if p == "DAY" else "31.00")
       for p in ("DAY", "MONTH") for v in ("OPENAI", "BRAVE", "TAVILY")},
    "KALILLAC_FINANCE_MAX_REQUEST_FREE_USD": "0.40", "KALILLAC_FINANCE_MAX_REQUEST_PAID_USD": "0.40",
    "KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD": "0.05", "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD": "0.20",
    "KALILLAC_FINANCE_ACCOUNT_MONTH_FREE_LIMIT_USD": "0.50", "KALILLAC_FINANCE_ACCOUNT_MONTH_PAID_LIMIT_USD": "2.00",
}


def _script_function(path, name):
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{") + 1
    return text[start:text.index("\n}\n", start) + 3]


def _policy(path):
    p = keys(path)
    return {key: p.get(key, "") for key in ("FLAGS_ON", "FLAGS_OFF", "FLAG_VALUES")}


def _dropin(profile):
    """reconfigure.sh's REAL flag_lines RELEASE_POLICY_: the drop-in's NAME=value lines for <profile> (None: N1)."""
    if profile is None:
        return {}
    env = {f"RELEASE_POLICY_{k}": v for k, v in _policy(N1).items()}
    env.update({f"PROFILE_POLICY_{k}": v for k, v in _policy(HERE / "profiles" / profile).items()})
    script = _script_function(RECONFIGURE, "flag_lines") + "flag_lines RELEASE_POLICY_\n"
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**__import__("os").environ, **env})
    assert done.returncode == 0, done.stderr
    return dict(line.split("=", 1) for line in done.stdout.split())


def _release_policy_env():
    p = _policy(N1)
    return {**{n: "true" for n in p["FLAGS_ON"].split()}, **{n: "false" for n in p["FLAGS_OFF"].split()},
            **dict(pair.split("=", 1) for pair in p["FLAG_VALUES"].split())}


def _envfile(upto, legacy=False):
    """The operator's EnvironmentFile after adding the PROFILE_CHANGES of every profile up to <upto> (they stay
    after a rollback). legacy: the M1 layout, KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true in it as well."""
    env = {}
    for profile in CHAIN[:CHAIN.index(upto) + 1]:
        for name in keys(HERE / "profiles" / profile).get("PROFILE_CHANGES", "").split():
            env[name] = OPERATOR_VALUES.get(name, "synthetic")
    if legacy:
        env["KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"] = "true"
    return env


def _next_start(dropin_profile, envfile):
    return {**_release_policy_env(), **_dropin(dropin_profile), **envfile}


def _finance():
    _pricing()
    from kalillac_finance.config import load_financial_config
    from kalillac_finance.pricing import PricingConfigError
    return load_financial_config, PricingConfigError


@pytest.mark.parametrize("step", range(len(CHAIN)), ids=["N1-to-C1", "C1-to-C2", "C2-to-C3"])
def test_activation_and_rollback_each_start_a_configuration_the_application_loads(step):
    load, _error = _finance()
    target, previous = CHAIN[step], (CHAIN[step - 1] if step else None)
    envfile = _envfile(target)                      # the operator added the target's settings before apply
    # Activation: the target's drop-in. Safeguards on, the account ceilings required and loaded.
    active = _next_start(target, envfile)
    assert active["KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"] == "true"
    config = load(active)
    assert config is not None and config.limits.account_exposure is not None
    assert config.prices.openai.long_context.above_input_tokens == 272000
    # Rollback: exactly the previous drop-in again (none before C1), the EnvironmentFile unchanged.
    restored = _next_start(previous, envfile)
    if previous is None:
        assert "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS" not in restored
        assert load(restored) is None                # N1: safeguards off, and it starts
    else:
        rolled = load(restored)                      # C1/C2: still safeguarded, ceilings still required
        assert rolled is not None and rolled.limits.account_exposure is not None


def test_the_m1_layout_is_the_negative_control_it_cannot_roll_back():
    load, error = _finance()
    envfile = _envfile(CHAIN[0], legacy=True)
    assert load(_next_start(CHAIN[0], envfile)) is not None          # activation looked fine
    with pytest.raises(error, match="Account financial ceilings require Financial Safeguards"):
        load(_next_start(None, envfile))                              # the rollback could not start N1


@pytest.mark.parametrize("profile", CHAIN)
def test_an_interrupted_recovery_starts_a_loadable_configuration_from_either_drop_in(profile):
    # restore_profile_dropin replaces the drop-in atomically (mv -T, or rm), so an interruption leaves exactly the
    # profile's drop-in or exactly the previous one; a rerun of the rollback or of apply starts from either. Both load.
    load, _error = _finance()
    previous = CHAIN[CHAIN.index(profile) - 1] if profile != CHAIN[0] else None
    envfile = _envfile(profile)
    for dropin in (profile, previous):
        started = _next_start(dropin, envfile)
        config = load(started)
        assert (config is None) == (dropin is None)
        if config is not None:
            assert config.limits.account_exposure is not None and started["KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"] == "true"


def _bash_with(functions, body, **env):
    done = subprocess.run([BASH, "-c", functions + body], capture_output=True, text=True, timeout=60,
                          env={**__import__("os").environ, **{k: str(v) for k, v in env.items()}})
    return done.returncode, done.stdout + done.stderr


@pytest.mark.parametrize("content, refused", [
    ("KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true\n", True),
    ("export KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=false\n", True),
    ("  KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS = true\n", True),
    ("KALILLAC_SEARCH_PRIMARY=brave\nKALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD=1.00\n", False),   # release-pinned, settings
    ("# KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true\n", False),                              # a comment
], ids=["set", "exported-false", "spaced", "release-pinned-and-settings", "comment"])
def test_the_preflight_refuses_the_dependent_value_in_an_environment_file(tmp_path, content, refused):
    envfile = tmp_path / "settings.env"
    envfile.write_text(content, encoding="utf-8")
    c1, n1 = _policy(HERE / "profiles" / CHAIN[0]), _policy(N1)
    body = ('log() { echo "LOG $*"; }\nSERVICE_CONTEXT=(-p User=svc -p "EnvironmentFile=-$KD_ENVFILE")\n'
            'profile_values_dropin_only && echo PASSED\n')
    code, out = _bash_with(_script_function(RECONFIGURE, "profile_values_dropin_only"), body,
                           KD_ENVFILE=envfile.as_posix(), PROFILE_POLICY_FLAG_VALUES=c1["FLAG_VALUES"],
                           FLAG_VALUES=n1["FLAG_VALUES"], RELEASE_POLICY_FLAG_VALUES=n1["FLAG_VALUES"])
    assert ("PASSED" not in out) == refused, out
    if refused:
        assert "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS is set in" in out


def test_the_rollback_of_a_later_profile_still_guards_the_value_in_force():
    # Applying C2 with C1 in force: the policy in force carries the value too, so it is checked from both.
    body = _script_function(RECONFIGURE, "profile_values_dropin_only")
    assert "for pair in $PROFILE_POLICY_FLAG_VALUES $FLAG_VALUES; do" in body
    source = RECONFIGURE.read_text(encoding="utf-8")
    assert source.index('service_context || die') < source.index("profile_values_dropin_only || die") \
        < source.index("PHASE=backup\nROLLBACK_DIR=")


@pytest.mark.parametrize("value, ok", [("true", True), ("false", False), (None, False)],
                         ids=["required", "turned-off", "absent"])
def test_financial_enforcement_is_verified_in_the_running_process(tmp_path, value, ok):
    # lib.sh's REAL verify_flags under C1's policy: the process must hold the value exactly (it is no longer a
    # setting the tooling merely allows; it is verified like the flags, before the edge is opened).
    c1 = _policy(HERE / "profiles" / CHAIN[0])
    env = {**_release_policy_env(), **_dropin(CHAIN[0])}
    if value is None:
        env.pop("KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS")
    else:
        env["KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS"] = value
    (tmp_path / "environ").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    lib = LIB.read_text(encoding="utf-8")
    functions = (re.search(r"^truthy\(\) \{.*\}$", lib, re.M).group(0) + "\n"
                 + "die() { echo \"ERROR: $*\"; exit 1; }\n"
                 + 'proc_env() { sed -n "s/^$2=//p" "$KD_ENVIRON" | head -n 1; }\n'
                 + 'proc_has_env() { grep -q "^$2=" "$KD_ENVIRON"; }\n'
                 + _script_function(LIB, "verify_flags"))
    code, out = _bash_with(functions, "verify_flags 4242 && echo VERIFIED\n", KD_ENVIRON=(tmp_path / "environ").as_posix(),
                           FLAGS_ON=c1["FLAGS_ON"], FLAGS_OFF=c1["FLAGS_OFF"], FLAG_VALUES=c1["FLAG_VALUES"])
    assert ("VERIFIED" in out) == ok, out
    if not ok:
        assert "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS is not true" in out


# ---------------------------------------------------------------- S1: Spaces for every verified account (2026-12-09)
# Owner decision S1: KALILLAC_SPACES_ACCESS=verified admits every signed-in account with a verified e-mail address to
# Spaces (the release's kalillac_spaces.config; "allowlist", the default, admits only KALILLAC_SPACES_BETA_ACCOUNT_IDS).
# It is read only while KALILLAC_SPACES_ENABLED is on, so, like the dependent finance value (D2), it is a FLAG_VALUES
# entry: written to the profile's drop-in, verified in the running process and rolled back with the flags. The
# environments below are composed exactly as for D2 and loaded with the REAL kalillac_spaces.config.load_spaces_config
# of the release under this tooling.
STAGING_C1 = HERE.parents[1] / "deploy" / "staging" / "digitalocean" / "profiles" / "C1-staging-providers.env.template"
LATER = CHAIN + ["F1-files.env.template", "C2R-registration.env.template", "C3R-billing.env.template",
                 "F1R-files.env.template"]


def _spaces():
    _pricing()
    from kalillac_spaces import config
    # The release must know the setting: an older release (d93b5f99) would ignore it and keep the allowlist.
    assert getattr(config, "ACCESS_ENV", None) == "KALILLAC_SPACES_ACCESS", "this release does not implement S1"
    return config


def _admission(env):
    config = _spaces()
    if not config.spaces_enabled(env):
        return None
    return config.load_spaces_config({**env, "KALILLAC_SITE_ORIGIN": "https://kalillac.ai"}).access


@pytest.mark.parametrize("profile", LATER)
def test_every_profile_with_spaces_states_verified_access(profile):
    values = dict(pair.split("=", 1) for pair in keys(HERE / "profiles" / profile)["FLAG_VALUES"].split())
    assert values["KALILLAC_SPACES_ACCESS"] == "verified"


def test_the_staging_c1_profile_states_the_same_admission_as_c1():
    staging, c1 = keys(STAGING_C1), keys(HERE / "profiles" / CHAIN[0])
    assert set(staging["FLAG_VALUES"].split()) == set(c1["FLAG_VALUES"].split())


@pytest.mark.parametrize("step", range(len(CHAIN)), ids=["N1-to-C1", "C1-to-C2", "C2-to-C3"])
def test_activation_and_rollback_carry_verified_spaces_access(step):
    target, previous = CHAIN[step], (CHAIN[step - 1] if step else None)
    envfile = _envfile(target)
    assert _admission(_next_start(target, envfile)) == "verified"
    restored = _next_start(previous, envfile)
    if previous is None:
        # N1: Spaces off and the value gone with the drop-in; nothing Spaces-related is read.
        assert "KALILLAC_SPACES_ACCESS" not in restored and _admission(restored) is None
    else:
        assert _admission(restored) == "verified"


@pytest.mark.parametrize("profile", CHAIN)
def test_an_interrupted_recovery_keeps_spaces_access_consistent(profile):
    previous = CHAIN[CHAIN.index(profile) - 1] if profile != CHAIN[0] else None
    for dropin in (profile, previous):
        assert _admission(_next_start(dropin, _envfile(profile))) == (None if dropin is None else "verified")


def test_the_release_loader_refuses_an_unknown_admission_value():
    # The tooling writes only "verified"; the release fails closed on anything else (a typo never broadens access).
    config = _spaces()
    env = {**_next_start(CHAIN[0], _envfile(CHAIN[0])), "KALILLAC_SPACES_ACCESS": "Verified"}
    with pytest.raises(config.SpacesConfigError):
        _admission(env)


def test_a_later_profile_that_drops_the_admission_is_refused():
    # reconfigure.sh's REAL "the profile does not state" check, with C1 in force and a C2 that leaves it out.
    source = RECONFIGURE.read_text(encoding="utf-8")
    start = source.index("for pair in $FLAG_VALUES; do\n    [[ \" ${PROFILE_POLICY_FLAG_VALUES} \"")
    check = source[start:source.index("done\n", start) + 5]
    c1, c2 = _policy(HERE / "profiles" / CHAIN[0]), _policy(HERE / "profiles" / CHAIN[1])
    dropped = " ".join(p for p in c2["FLAG_VALUES"].split() if not p.startswith("KALILLAC_SPACES_ACCESS="))
    body = 'die() { echo "ERROR: $*"; exit 1; }\n' + check + "echo STATED\n"
    for values, ok in ((c2["FLAG_VALUES"], True), (dropped, False)):
        code, out = _bash_with("", body, FLAG_VALUES=c1["FLAG_VALUES"], PROFILE_POLICY_FLAG_VALUES=values)
        assert ("STATED" in out) == ok, out
    assert "the profile does not state KALILLAC_SPACES_ACCESS" in out


@pytest.mark.parametrize("content, refused", [
    ("KALILLAC_SPACES_ACCESS=verified\n", True),
    ("export KALILLAC_SPACES_ACCESS=allowlist\n", True),
    ("KALILLAC_SPACES_BETA_ACCOUNT_IDS=\nKALILLAC_SITE_ORIGIN=https://kalillac.ai\n", False),   # ordinary settings
    ("# KALILLAC_SPACES_ACCESS=allowlist\n", False),                                            # a comment
], ids=["set", "exported-allowlist", "other-spaces-settings", "comment"])
def test_the_preflight_refuses_spaces_access_in_an_environment_file(tmp_path, content, refused):
    envfile = tmp_path / "settings.env"
    envfile.write_text(content, encoding="utf-8")
    c1, n1 = _policy(HERE / "profiles" / CHAIN[0]), _policy(N1)
    body = ('log() { echo "LOG $*"; }\nSERVICE_CONTEXT=(-p User=svc -p "EnvironmentFile=-$KD_ENVFILE")\n'
            'profile_values_dropin_only && echo PASSED\n')
    code, out = _bash_with(_script_function(RECONFIGURE, "profile_values_dropin_only"), body,
                           KD_ENVFILE=envfile.as_posix(), PROFILE_POLICY_FLAG_VALUES=c1["FLAG_VALUES"],
                           FLAG_VALUES=n1["FLAG_VALUES"], RELEASE_POLICY_FLAG_VALUES=n1["FLAG_VALUES"])
    assert ("PASSED" not in out) == refused, out
    if refused:
        assert "KALILLAC_SPACES_ACCESS is set in" in out


@pytest.mark.parametrize("value, ok", [("verified", True), ("allowlist", False), (None, False)],
                         ids=["verified", "allowlist", "absent"])
def test_spaces_admission_is_verified_in_the_running_process(tmp_path, value, ok):
    c1 = _policy(HERE / "profiles" / CHAIN[0])
    env = {**_release_policy_env(), **_dropin(CHAIN[0])}
    if value is None:
        env.pop("KALILLAC_SPACES_ACCESS")
    else:
        env["KALILLAC_SPACES_ACCESS"] = value
    (tmp_path / "environ").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    lib = LIB.read_text(encoding="utf-8")
    functions = (re.search(r"^truthy\(\) \{.*\}$", lib, re.M).group(0) + "\n"
                 + "die() { echo \"ERROR: $*\"; exit 1; }\n"
                 + 'proc_env() { sed -n "s/^$2=//p" "$KD_ENVIRON" | head -n 1; }\n'
                 + 'proc_has_env() { grep -q "^$2=" "$KD_ENVIRON"; }\n'
                 + _script_function(LIB, "verify_flags"))
    code, out = _bash_with(functions, "verify_flags 4242 && echo VERIFIED\n", KD_ENVIRON=(tmp_path / "environ").as_posix(),
                           FLAGS_ON=c1["FLAGS_ON"], FLAGS_OFF=c1["FLAGS_OFF"], FLAG_VALUES=c1["FLAG_VALUES"])
    assert ("VERIFIED" in out) == ok, out
    if not ok:
        assert "KALILLAC_SPACES_ACCESS is not verified" in out


# ---------------------------------------------------------------- registration V2 (R-b, R-c; owner decisions R1-R3)
# C2R = C2 + registration V2, then C3R and F1R: once activated, registration is never turned off again (a V2-off
# process refuses the activated database), so every later profile is the R variant of its base.
R_OF = {"C2R-registration.env.template": "C2-recovery.env.template",
        "C3R-billing.env.template": "C3-billing.env.template", "F1R-files.env.template": "F1-files.env.template"}
REG = "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED"
REG_IMPORTS = {"kalillac_accounts.registration_startup", "kalillac_accounts.registration_http"}
REG_CHANGES = {"KALILLAC_MIGRATION_REGISTRATION_ROLE", "KALILLAC_ACCOUNT_REGISTRATION_URL", "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE",
               "KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE", "KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE"}


@pytest.mark.parametrize("r_name", sorted(R_OF))
def test_each_r_profile_is_its_base_plus_registration_v2_only(r_name):
    r, base = keys(HERE / "profiles" / r_name), keys(HERE / "profiles" / R_OF[r_name])
    assert set(r["FLAGS_ON"].split()) - set(base["FLAGS_ON"].split()) == {REG}
    assert set(base["FLAGS_OFF"].split()) - set(r["FLAGS_OFF"].split()) == {REG}
    assert set(r["FLAGS_OFF"].split()) <= set(base["FLAGS_OFF"].split())
    assert r["FLAG_VALUES"] == base["FLAG_VALUES"]                    # S1 and D2 carried unchanged
    assert "KALILLAC_ACCOUNT_EMAIL_VERIFICATION_ENABLED" in r["FLAGS_OFF"].split()
    assert set(base["INACTIVE_PREFIXES"].split()) - set(r["INACTIVE_PREFIXES"].split()) == {"/register"}
    assert (r["EMPTY_TABLES"], r["INACTIVE_GET"], r["INACTIVE_POST"]) == (
        base["EMPTY_TABLES"], base["INACTIVE_GET"], base["INACTIVE_POST"])
    assert set(r["PROFILE_IMPORTS"].split()) - set(base["PROFILE_IMPORTS"].split()) == REG_IMPORTS
    assert r.get("PROFILE_AI_BEHAVIOUR", "") == base.get("PROFILE_AI_BEHAVIOUR", "")
    assert r["PROFILE_V1_LATCH"] == "active" and r["PROFILE_NAME"] == base["PROFILE_NAME"] + "R"
    expected = REG_CHANGES if r_name.startswith("C2R") else set(base["PROFILE_CHANGES"].split())
    assert set(r["PROFILE_CHANGES"].split()) == expected


def test_only_the_r_profiles_turn_registration_on_and_they_are_packaged_after_c2():
    on = [p.name for p in TEMPLATES if REG in keys(p)["FLAGS_ON"].split()]
    assert sorted(on) == sorted(R_OF)
    package = (HERE / "package.sh").read_text(encoding="utf-8")
    packaged = package.split("readonly PROFILES=(", 1)[1].split(")", 1)[0].split()
    assert set(R_OF) <= set(packaged)
    assert packaged.index("C2-recovery.env.template") < packaged.index("C2R-registration.env.template") \
        < packaged.index("C3R-billing.env.template") < packaged.index("F1R-files.env.template")
    assert "registration_activation.py" in package.split("readonly FILES=(", 1)[1].split(")", 1)[0].split()


COMMIT_R = "c" * 40
POINT = "0123456789abcdef0123456789abcdef"
GATE_STUBS = r'''
set -u
is_on() { local ref=${1}FLAGS_ON; [[ " ${!ref-} " == *" $2 "* ]]; }
die() { echo "DIE: $*"; exit 3; }
log() { echo "LOG: $*"; }
psql_ro() { [[ $STATE != unreadable ]] && echo "$STATE"; }
recovery_ready() { [[ $READY == 1 ]]; }
stat() { echo "$APPROVAL_OWNER_MODE"; }
REG_FLAG=KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED; V1_FLAG=KALILLAC_V1_ACCOUNT_SECURITY_ENABLED
RECOVERY_FLAG=KALILLAC_ACCOUNT_RECOVERY_ENABLED; REG_ACTIVATION=0; REG_POINT=""
'''


def _gate(tmp_path, before, target, state="unactivated", approval=None, ready=1, owner_mode="root 600", **extra):
    path = tmp_path / "registration-activation.approved"
    if approval is not None:
        path.write_text(approval, encoding="utf-8")
    env = dict(BEFORE_FLAGS_ON=" ".join(keys(HERE / "profiles" / before)["FLAGS_ON"].split()) if before else "",
               PROFILE_POLICY_FLAGS_ON=keys(HERE / "profiles" / target)["FLAGS_ON"],
               DEPLOYMENT_ID="kalillac-prod-1", REGISTRATION_PROTECTED_DIR="/srv/kalillac/protected",
               RELEASE_COMMIT=COMMIT_R, DB_SCHEMA="kalillac", STATE=state, READY=ready,
               APPROVAL_OWNER_MODE=owner_mode, REG_APPROVAL=path.as_posix())
    env.update(extra)
    body = _script_function(RECONFIGURE, "registration_gate")
    return _bash_with(GATE_STUBS + body, 'registration_gate; echo "GATE $REG_ACTIVATION $REG_POINT"\n', **env)


GOOD_APPROVAL = f"kalillac-registration-activation v1 {COMMIT_R} kalillac-prod-1 {POINT}\n"


def test_the_gate_activates_c2_to_c2r_only_with_the_owners_approval(tmp_path):
    code, out = _gate(tmp_path, "C2-recovery.env.template", "C2R-registration.env.template", approval=GOOD_APPROVAL)
    assert code == 0 and f"GATE 1 {POINT}" in out, out


@pytest.mark.parametrize("before, target", [
    ("C2-recovery.env.template", "C3R-billing.env.template"),
    ("C2-recovery.env.template", "F1R-files.env.template"),
    ("C3-billing.env.template", "C3R-billing.env.template"),
])
def test_first_registration_activation_requires_its_own_prebilling_window(tmp_path, before, target):
    code, out = _gate(tmp_path, before, target, approval=GOOD_APPROVAL)
    assert code == 3 and "apply C2R in its own window" in out, out


@pytest.mark.parametrize("before, target", [
    ("C2R-registration.env.template", "C3R-billing.env.template"),
    ("C3R-billing.env.template", "F1R-files.env.template"),
    ("C2R-registration.env.template", "C2R-registration.env.template"),
])
def test_after_the_activation_later_r_profiles_pass_without_activating(tmp_path, before, target):
    code, out = _gate(tmp_path, before, target, state="active_zero_legacy")
    assert code == 0 and "GATE 0 " in out, out


@pytest.mark.parametrize("before, target", [
    ("C2R-registration.env.template", "C2-recovery.env.template"),
    ("C2R-registration.env.template", "C3-billing.env.template"),
    ("C3R-billing.env.template", "C3-billing.env.template"),
    ("F1R-files.env.template", "F1-files.env.template"),
])
def test_no_profile_turns_registration_off_again(tmp_path, before, target):
    code, out = _gate(tmp_path, before, target, state="active_zero_legacy")
    assert code == 3 and "turns registration V2 off" in out, out


@pytest.mark.parametrize("case, kwargs, message", [
    ("from-c1", dict(before="C1-commercial.env.template"), "apply profile C2 first"),
    ("recovery-not-verified", dict(ready=0), "apply profile C2 first"),
    ("no-approval", dict(approval=None), "must hold the owner's approval"),
    ("approval-not-root-600", dict(owner_mode="root 644"), "must hold the owner's approval"),
    ("other-release", dict(approval=GOOD_APPROVAL.replace(COMMIT_R, "d" * 40)), "must hold exactly"),
    ("other-deployment", dict(approval=GOOD_APPROVAL.replace("kalillac-prod-1", "staging-1")), "must hold exactly"),
    ("short-point", dict(approval=GOOD_APPROVAL.replace(POINT, POINT[:-1])), "must hold exactly"),
    ("extra-words", dict(approval=GOOD_APPROVAL.strip() + " yes\n"), "must hold exactly"),
    ("v2-on-but-unactivated", dict(before="C2R-registration.env.template"), "unactivated"),
    ("unknown-state", dict(state="active_legacy"), "is 'active_legacy'"),
    ("unreadable-state", dict(state="unreadable"), "could not be read"),
    ("no-protected-dir", dict(REGISTRATION_PROTECTED_DIR=""), "REGISTRATION_PROTECTED_DIR"),
    ("dotted-protected-dir", dict(REGISTRATION_PROTECTED_DIR="/srv/../etc"), "REGISTRATION_PROTECTED_DIR"),
    ("no-deployment", dict(DEPLOYMENT_ID=""), "DEPLOYMENT_ID"),
])
def test_the_gate_refuses_every_activation_without_its_conditions(tmp_path, case, kwargs, message):
    args = dict(before="C2-recovery.env.template", target="C2R-registration.env.template", approval=GOOD_APPROVAL)
    args.update(kwargs)
    code, out = _gate(tmp_path, args.pop("before"), args.pop("target"), **args)
    assert code == 3 and message in out, out
    assert "GATE" not in out


def test_the_reconfiguration_halts_fenced_once_the_activation_is_recorded():
    script = RECONFIGURE.read_text(encoding="utf-8")
    on_exit = script[script.index("on_exit() {"):script.index("\n}\n", script.index("on_exit() {"))]
    halt = on_exit.index("RECONFIGURE_HALTED_REGISTRATION_ACTIVE")
    assert on_exit.index("traffic_fence_holds || traffic_fence_on") < halt < on_exit.index("case $PHASE in")
    assert on_exit.index('-e $REG_RUN_DIR/committing') < halt          # a lost reply: the database decides
    assert on_exit.index('systemctl stop "$SERVICE"') < on_exit.index("RECONFIGURE_HALTED_REGISTRATION_UNCONTAINED") < halt
    # Before the activation is recorded, the rollback undoes it before restarting the previous profile.
    assert on_exit.index("reg_tool undo") < on_exit.index('systemctl start "$SERVICE"; else systemctl restart')
    # The activation runs behind the fence, with the service and writers stopped, after the point re-verifies.
    assert script.index("registration_point_ok || die \"the recovery point $REG_POINT no longer verifies\"") \
        < script.index("PHASE=registering") < script.index("verify_registration_contract || die")
    assert script.index('record_active_profile || die "the registration profile') < script.index('traffic_fence_off || die')
