"""Public sign-up and Premium availability facts for the model, by activation stage.

Each fact follows the switch that opens it in the running deployment:

* public sign-up: ``KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED`` (set from registration activation, C2R, on);
* Premium purchase: ``KALILLAC_BILLING_ENABLED`` (set from C3 on).

Both need ``KALILLAC_ACCOUNTS_ENABLED``; the application refuses to start billing without it and builds no
registration route without it. While neither is open, callers keep their existing pre-launch text unchanged
(``availability_text`` returns it as given). Pure functions of the environment: no I/O, no imports beyond ``os``.
"""

import os

_TRUE = {"1", "true", "yes", "on"}

REGISTRATION_OPEN = ("Public account registration is open: anyone can create a Kalillac account on the website and "
                     "must verify their email address before using account features.")
PREMIUM_NOT_SOLD = "Paid plans have not launched; do not imply that Premium can be bought."
PREMIUM_FOR_EXISTING = ("Kalillac Premium, the paid membership, is available to existing signed-in accounts from the "
                        "Premium page.")
SIGNUP_CLOSED = "Public sign-up is not open; do not imply signup works or invent a signup URL."
PREMIUM_FOR_SIGNED_IN = "Kalillac Premium, the paid membership, is available to signed-in accounts from the Premium page."
PAYING_IS_SEPARATE = "Paying does not turn on Saved Mode or memory."


def _on(env, name):
    return env.get(name, "").strip().lower() in _TRUE


def stage(env=None):
    """(public sign-up open, Premium purchasable) for this process's configuration."""
    env = os.environ if env is None else env
    accounts = _on(env, "KALILLAC_ACCOUNTS_ENABLED")
    return (accounts and _on(env, "KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED"),
            accounts and _on(env, "KALILLAC_BILLING_ENABLED"))


def statement(env=None):
    """The availability sentences for the current stage, or None while neither is open."""
    registration, premium = stage(env)
    if registration and premium:
        return f"{REGISTRATION_OPEN} {PREMIUM_FOR_SIGNED_IN}"
    if registration:
        return f"{REGISTRATION_OPEN} {PREMIUM_NOT_SOLD}"
    if premium:
        return f"{PREMIUM_FOR_EXISTING} {SIGNUP_CLOSED}"
    return None


def availability_text(prelaunch, env=None):
    """``prelaunch`` unchanged while neither is open; otherwise the stage's facts, ending with a space like it."""
    text = statement(env)
    if text is None:
        return prelaunch
    registration, premium = stage(env)
    return (f"publicly_available: accounts {str(registration).lower()}, paid plans {str(premium).lower()}. "
            f"{text} {PAYING_IS_SEPARATE} ")


def public_availability(prelaunch, env=None):
    """The structured fact: ``prelaunch`` (a dict) unchanged while neither is open, else the stage's values."""
    registration, premium = stage(env)
    if not (registration or premium):
        return prelaunch
    return {**prelaunch, "accounts": registration, "paid_subscription": premium,
            "basis": "this deployment's activation of public registration and billing; not inferred from enabled "
                     "endpoints"}
