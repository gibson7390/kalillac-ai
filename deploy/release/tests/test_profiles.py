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
    # Beyond the release's pinned values, only the dependent finance value, and only with the safeguards on.
    assert values - pinned == {"KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS=true"}
    assert "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED" in profile["FLAGS_ON"].split()
    assert not any(name.endswith("_ENABLED") for name in profile.get("PROFILE_CHANGES", "").split())
    assert "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS" not in profile.get("PROFILE_CHANGES", "").split()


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
