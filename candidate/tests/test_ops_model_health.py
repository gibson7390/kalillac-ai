"""kalillac_ops.model sanitization and kalillac_ops.health bounded execution and classification.

No database, network or application: checks are plain callables, some deliberately slow or failing.
"""
from __future__ import annotations

import threading
import time

import pytest

from kalillac_ops import health, model


# --- sanitization -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "sk_live_51HfakeFAKEfake0123456789", "cus_Q1w2E3r4T5y6U7", "0123456789abcdef0123", "deadbeefcafe",
    "user@example.com", "/var/lib/kalillac/files", "postgresql+psycopg://u:p@h/db", "JBSWY3DPEHPK3PXP",
    "Bearer abc", "a b", "", "x" * 65,
])
def test_identifiers_secrets_and_free_text_are_refused_as_codes(value):
    with pytest.raises(model.UnsafeValue):
        model.code(value)


@pytest.mark.parametrize("value", ["ok", "database_unreachable", "pool_near_exhaustion", "schema_at_head", "x1"])
def test_codes_are_accepted(value):
    assert model.code(value) == value


def test_facts_accept_only_safe_values_and_are_bounded():
    assert model.safe_facts({"count": 3, "ratio": 0.5, "flag": True, "at": "2026-12-04T00:00:00Z",
                             "names": ("KALILLAC_FILES_ROOT",), "none": None})
    for bad in ({"email": "a@b.c"}, {"x": "sk_test_123456789012"}, {"x": object()}, {"x": {"nested": 1}},
                {"Bad-Key": 1}, {f"k{i}": i for i in range(model.MAX_FACTS + 1)}):
        with pytest.raises((model.UnsafeValue, TypeError, ValueError)):
            model.safe_facts(bad)


def test_setting_names_outside_the_kalillac_prefixes_are_refused():
    with pytest.raises(model.UnsafeValue):
        model.safe_facts({"names": ("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",)})
    with pytest.raises(model.UnsafeValue):
        model.safe_facts({"names": ("AWS_SECRET_ACCESS_KEY",)})


def test_check_result_refuses_unknown_component_and_status():
    with pytest.raises(model.UnsafeValue):
        model.result("chat_prompt", model.OK, "ok")
    with pytest.raises(model.UnsafeValue):
        model.result("app", "healthy", "ok")


# --- bounded execution ----------------------------------------------------------------------------------

def _ok(component="app", code="fine"):
    return lambda: model.result(component, model.OK, code)


def test_a_slow_check_is_abandoned_as_unknown_within_its_bound():
    release = threading.Event()

    def slow():
        release.wait(10)
        return model.result("database", model.OK, "late")
    started = time.monotonic()
    report = health.run_checks([health.Check("db_slow", "database", slow), health.Check("app", "app", _ok())],
                               budget=1.0, per_check=0.3, in_flight=health._InFlight())
    elapsed = time.monotonic() - started
    release.set()
    assert elapsed < 1.5
    found = {r.component: r for r in report.results}
    assert found["database"].status == model.UNKNOWN and found["database"].code == "check_timeout"
    assert report.overall == model.NOT_READY and report.ready is False


def test_a_check_still_in_flight_is_not_started_again():
    in_flight = health._InFlight()
    gate = threading.Event()

    def stuck():
        gate.wait(10)
        return model.result("database", model.OK, "late")
    check = health.Check("db_stuck", "database", stuck)
    health.run_checks([check], budget=0.2, per_check=0.1, in_flight=in_flight)
    second = health.run_checks([check], budget=0.2, per_check=0.1, in_flight=in_flight)
    assert second.results[0].code == "check_busy"
    gate.set()


def test_a_failing_check_keeps_no_exception_text():
    def broken():
        raise RuntimeError("password=hunter2 at /etc/secret")
    report = health.run_checks([health.Check("db", "database", broken)], in_flight=health._InFlight())
    text = repr(report.as_dict())
    assert report.results[0].code == "check_failed" and "hunter2" not in text and "/etc" not in text


def test_the_whole_run_is_bounded_by_its_budget():
    gate = threading.Event()
    checks = [health.Check(f"slow{i}", "jobs", lambda: (gate.wait(10), model.result("jobs", model.OK, "x"))[1])
              for i in range(5)]
    started = time.monotonic()
    health.run_checks(checks, budget=0.5, per_check=0.4, in_flight=health._InFlight())
    gate.set()
    assert time.monotonic() - started < 1.0


# --- classification -------------------------------------------------------------------------------------

def _r(component, status, code="c"):
    return model.result(component, status, code)


@pytest.mark.parametrize("results,overall,ready", [
    ([_r("app", "ok"), _r("database", "ok")], "ready", True),
    ([_r("app", "ok"), _r("finance", "degraded")], "degraded", True),
    ([_r("app", "ok"), _r("backup", "unavailable")], "degraded", True),
    ([_r("app", "ok"), _r("database", "unavailable")], "not_ready", False),
    ([_r("app", "ok"), _r("schema", "unknown")], "not_ready", False),
    ([_r("app", "ok"), _r("maintenance", "maintenance")], "maintenance", False),
    ([_r("app", "ok"), _r("crypto", "unsafe"), _r("maintenance", "maintenance")], "unsafe", False),
    ([_r("app", "ok"), _r("database", "disabled")], "ready", True),
])
def test_classification_separates_the_states(results, overall, ready):
    assert health.classify(results) == (overall, ready)


def test_a_running_process_alone_is_not_health():
    # The app check passes whenever this code runs; a critical component without evidence still fails readiness.
    assert health.classify([_r("app", "ok"), _r("database", "unknown")]) == ("not_ready", False)


def test_the_public_view_discloses_one_word():
    report = health.run_checks([health.Check("crypto", "crypto",
                                             lambda: model.result("crypto", "unsafe", "encryption_activation_refused",
                                                                  settings=("KALILLAC_ACCOUNT_KEYS",)))],
                               in_flight=health._InFlight())
    assert report.public() == {"status": "unsafe"}


def test_cached_readiness_evaluates_at_most_once_per_interval():
    calls = []
    now = [0.0]
    cached = health.CachedReadiness(lambda: calls.append(1) or health.Report("2026-12-04T00:00:00Z", "ready", True,
                                                                             True, ()),
                                    interval=5.0, clock=lambda: now[0])
    for _ in range(50):
        cached.get()
    now[0] = 5.1
    cached.get()
    assert len(calls) == 2
