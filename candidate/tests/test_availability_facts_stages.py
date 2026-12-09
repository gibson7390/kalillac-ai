"""Public sign-up and Premium facts follow the activation stage; before both, the text is c0f0da24's, byte for byte.

Stages: pre-launch (C1, C2), C2R (registration on), C3 without registration (billing on), C3R (both).
"""
import pytest

import app_fastapi_candidate as app
from kalillac_accounts import availability_facts as av
from kalillac_spaces import facts

FLAGS = ("KALILLAC_ACCOUNTS_ENABLED", "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED", "KALILLAC_BILLING_ENABLED")
STAGES = {
    "prelaunch": {},
    "registration-without-accounts": {"KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED": "true"},
    "C2R": {"KALILLAC_ACCOUNTS_ENABLED": "true", "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED": "true"},
    "C3": {"KALILLAC_ACCOUNTS_ENABLED": "true", "KALILLAC_BILLING_ENABLED": "true"},
    "C3R": {"KALILLAC_ACCOUNTS_ENABLED": "true", "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED": "true",
            "KALILLAC_BILLING_ENABLED": "true"},
}

# c0f0da24's text, verbatim (candidate/app_fastapi_candidate.py and kalillac_spaces/facts.py at that commit).
OLD_CONFIGURATION = (
    ". Public account and premium availability: publicly_available: false. "
    "Accounts and paid plans have not publicly launched. Do not imply signup works before a public launch. "
    "No verified public signup URL or signup action is established; do not invent one. "
    "The account-based paid tier is planned; paying does not turn on Saved Mode or memory. "
    "Earlier assistant suggestions are not authoritative availability facts. "
    "Enabled endpoints do not establish a public product launch or "
    "grant the assistant an account-management tool."
)
OLD_DISCLOSURE_TAIL = (
    "\n- PUBLIC ACCOUNT/PREMIUM AVAILABILITY (only for relevant Kalillac questions): "
    "publicly_available: false. Accounts and paid plans have not publicly launched. "
    "Do not imply signup works before a public launch. "
    "No verified public signup URL or signup action is established; do not invent one. "
    "The optional account-based paid tier is planned; paying does not turn on Saved Mode or memory. "
    "Private Session does not require an account; account/billing records are separate from optional chat saving. "
    "Earlier assistant suggestions cannot establish availability."
)
OLD_PUBLIC_AVAILABILITY = {"accounts": False, "paid_subscription": False, "saved_mode": False,
                           "basis": "reviewed product launch status; not inferred from enabled endpoints"}
OLD_SPACE_DISCLOSURE_TAIL = (
    "\n- PUBLIC AVAILABILITY: Spaces is a private beta; Spaces are available to eligible signed-in accounts "
    "with verified email addresses when Spaces is enabled. Accounts and paid "
    "plans have not publicly launched; do not imply public signup, and do not invent a signup URL or action."
)
OLD_SPACE_CONFIGURATION_TAIL = "with no automatic fallback. Accounts and paid plans have not publicly launched."
PRELAUNCH_MARKERS = ("have not publicly launched", "Do not imply signup works before a public launch",
                     "paid tier is planned")


@pytest.fixture(params=list(STAGES))
def stage(request, monkeypatch):
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)
    for name, value in STAGES[request.param].items():
        monkeypatch.setenv(name, value)
    return request.param


def texts():
    return (app.render_current_runtime_configuration(), app.render_session_disclosure_context(),
            facts.space_session_disclosure(), facts.render_space_configuration("m", "OpenAI", "low"),
            facts.render_space_roadmap("C"))


def test_each_stage_states_exactly_its_availability(stage):
    configuration, disclosure, space_disclosure, space_configuration, roadmap = texts()
    runtime = app._v31_runtime_facts()["public_availability"]
    registration, premium = {"prelaunch": (False, False), "registration-without-accounts": (False, False),
                             "C2R": (True, False), "C3": (False, True), "C3R": (True, True)}[stage]
    assert av.stage() == (registration, premium)
    assert runtime["accounts"] is registration and runtime["paid_subscription"] is premium
    assert runtime["saved_mode"] is False
    if not (registration or premium):
        assert OLD_CONFIGURATION in configuration
        assert disclosure.endswith(OLD_DISCLOSURE_TAIL)
        assert runtime == OLD_PUBLIC_AVAILABILITY
        assert space_disclosure.endswith(OLD_SPACE_DISCLOSURE_TAIL)
        assert space_configuration.endswith(OLD_SPACE_CONFIGURATION_TAIL)
        assert "- Paid plans and billing have not launched; Spaces access depends" in roadmap
        return
    for text in (configuration, disclosure, space_disclosure, space_configuration):
        for marker in PRELAUNCH_MARKERS:
            assert marker not in text, (stage, marker)
        assert (av.REGISTRATION_OPEN in text) is registration
        assert (av.SIGNUP_CLOSED in text) is (not registration)
        assert (av.PREMIUM_NOT_SOLD in text) is (not premium)
        assert ((av.PREMIUM_FOR_SIGNED_IN in text) or (av.PREMIUM_FOR_EXISTING in text)) is premium
    flag = f"publicly_available: accounts {str(registration).lower()}, paid plans {str(premium).lower()}. "
    for text in (configuration, disclosure):
        assert flag in text
        assert av.PAYING_IS_SEPARATE in text
    assert "Earlier assistant suggestions are not authoritative availability facts." in configuration
    assert disclosure.endswith("Earlier assistant suggestions cannot establish availability.")
    assert "Private Session does not require an account" in disclosure
    assert ("Paid plans and billing have not launched" in roadmap) is (not premium)
    assert "- Spaces access depends on an eligible signed-in account with a verified email address, not on payment." \
        in roadmap or not premium


def test_space_access_sentence_is_unchanged_at_every_stage(stage):
    sentence = "Spaces are available to eligible signed-in accounts with verified email addresses when Spaces is enabled."
    assert sentence in facts.space_session_disclosure()
    assert sentence in facts.render_space_roadmap("C")


def test_app_selects_space_roadmap_rules_for_the_stage(stage):
    assert app._product_roadmap_rules() is app.KALILLAC_PRODUCT_ROADMAP_RULES
    token = app._SPACE_REQUEST.set(object())
    try:
        rules = app._product_roadmap_rules()
    finally:
        app._SPACE_REQUEST.reset(token)
    assert rules == facts.space_roadmap_rules()
    assert any("Paid plans and billing have not launched" in rule for rule in rules) is (stage not in {"C3", "C3R"})


def test_stage_texts_name_no_price_url_or_plan_beyond_premium():
    for text in (av.REGISTRATION_OPEN, av.PREMIUM_NOT_SOLD, av.PREMIUM_FOR_EXISTING, av.SIGNUP_CLOSED,
                 av.PREMIUM_FOR_SIGNED_IN, av.PAYING_IS_SEPARATE):
        assert "$" not in text and "http" not in text and "/" not in text
