"""The isolated commercial preflight refuses unsafe or incomplete profiles offline."""

import importlib.util
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from finance_test_support import OFFICIAL_PRICES, limits_env
from kalillac_finance.config import load_financial_config

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("commercial_release_preflight", ROOT / "deploy/commercial/preflight.py")
preflight = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(preflight)


def config(tmp_path):
    state = tmp_path / "kalillac-commercial-dev-test"
    return state, {
        **OFFICIAL_PRICES,
        **limits_env((100_000_000, 20_000_000, 60_000_000), (3_000_000_000, 500_000_000, 1_500_000_000)),
        **{name: "true" for name in preflight.REQUIRED},
        "KALILLAC_DEPLOYMENT_ID": state.name,
        "KALILLAC_FILES_ROOT": str(state / "files"),
        "KALILLAC_DB_HOST": "127.0.0.1",
        "KALILLAC_DB_NAME": "kalillac_commercial_dev_test",
        "KALILLAC_DB_USER": "kalillac_commercial_dev_runtime",
        "KALILLAC_DB_PORT": "56312",
        "KALILLAC_COMMERCIAL_HOST": "127.0.0.1",
        "KALILLAC_COMMERCIAL_PORT": "18112",
        "KALILLAC_BILLING_ENABLED": "false",
        "OPENAI_MODEL": OFFICIAL_PRICES["KALILLAC_PRICE_OPENAI_MODEL"],
        "KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD": "1",
        "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD": "2",
        "KALILLAC_FINANCE_ACCOUNT_MONTH_FREE_LIMIT_USD": "15",
        "KALILLAC_FINANCE_ACCOUNT_MONTH_PAID_LIMIT_USD": "30",
    }


def test_commercial_preflight_validates_the_real_migration_and_financial_config(tmp_path):
    state, env = config(tmp_path)
    heads = ScriptDirectory(str(ROOT / "candidate/migrations")).get_heads()
    env["KALILLAC_ADMIN_DATABASE_URL"] = (
        "postgresql+psycopg://kalillac_commercial_dev_admin:synthetic@127.0.0.1:56312/kalillac_commercial_dev_test"
    )
    result = preflight.check(env, state, heads, load_financial_config)
    assert result["migration_head"] == "0033_commercial_closure_terminal"
    changed = preflight.check({**env, "KALILLAC_FINANCE_ACCOUNT_DAY_FREE_LIMIT_USD": "2"},
                              state, heads, load_financial_config)
    assert changed["finance_configuration_sha256"] != result["finance_configuration_sha256"]


@pytest.mark.parametrize("setting,value", [
    ("KALILLAC_COMMERCIAL_PORT", "8060"),
    ("KALILLAC_COMMERCIAL_PORT", "8061"),
    ("KALILLAC_DB_PORT", "55440"),
    ("KALILLAC_DB_HOST", "prod.example.test"),
    ("KALILLAC_DB_NAME", "kalillac"),
    ("KALILLAC_FILES_ROOT", "/var/lib/kalillac-local-staging-acceptance/state/files"),
    ("KALILLAC_DATABASE_URL", "postgresql://example.test/example"),
    ("KALILLAC_ADMIN_DATABASE_URL", "postgresql+psycopg://admin@127.0.0.1:5432/kalillac"),
    ("KALILLAC_ADMIN_ALLOW_NON_LOOPBACK", "true"),
    ("KALILLAC_BILLING_ENABLED", "true"),
    ("KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED", "false"),
    ("KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS", "false"),
])
def test_commercial_preflight_refuses_unsafe_settings(tmp_path, setting, value):
    state, env = config(tmp_path)
    with pytest.raises(preflight.PreflightError):
        preflight.check({**env, setting: value}, state, [preflight.HEAD], load_financial_config)


def test_commercial_preflight_refuses_wrong_head_or_missing_price_or_limit(tmp_path):
    from kalillac_finance.pricing import PricingConfigError

    state, env = config(tmp_path)
    with pytest.raises(preflight.PreflightError, match="migration head"):
        preflight.check(env, state, ["0029_account_preferences"], load_financial_config)
    for setting in ("KALILLAC_PRICE_OPENAI_MODEL", "KALILLAC_FINANCE_ACCOUNT_MONTH_PAID_LIMIT_USD"):
        with pytest.raises(PricingConfigError):
            preflight.check({key: value for key, value in env.items() if key != setting},
                            state, [preflight.HEAD], load_financial_config)
