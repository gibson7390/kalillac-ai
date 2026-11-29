"""Phase 4C.3B S2: ported from the accepted ND-5F feasibility suite (encryption-nd5-batch-atomicity-correction/tests/test_e3_endpoint.py), run against the application module kalillac_db.governed. Needs governed_pg_support's disposable cluster."""
# Original description:
# Experiment 3: effective endpoint validation (environment and service defaults), one candidate, TLS identity.

import os
import tempfile

import psycopg
import pytest
from governed_pg_support import statements
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from kalillac_db import governed
import governed_pg_support as harness
from governed_pg_support import (cluster, log, make_engine, observer, proxy, record,  # noqa: F401
                                 reset_controls)  # fixtures


@pytest.fixture()
def env():
    saved = dict(os.environ)
    yield os.environ
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture()
def listeners():
    made = [harness.CountingListener(), harness.CountingListener()]
    yield made
    for m in made:
        m.close()


def _service_file(directory, ports):
    path = os.path.join(directory, "pg_service.conf")
    with open(path, "w") as f:
        f.write(f"[nd5svc]\nhost=127.0.0.1,127.0.0.1\nhostaddr=127.0.0.1,127.0.0.1\nport={ports[0]},{ports[1]}\n"
                "dbname=nd5\nuser=app\nconnect_timeout=2\n")
    return path


def test_e3_c1_control_service_defaults_add_candidates(cluster, env, record):
    """Control: with PGSERVICE in effect, plain libpq takes candidates from the service file and fails over.

    The service file lists a closed port first and the real cluster second; the conninfo names neither."""
    closed = harness.free_port()
    env["PGSERVICEFILE"] = _service_file(tempfile.mkdtemp(dir=cluster.dir), [closed, cluster.port])
    env["PGSERVICE"] = "nd5svc"
    conn = psycopg.connect("", connect_timeout=2, application_name="control-e3c1")
    port = conn.info.port
    conn.close()
    record(closed_port=closed, connected_port=port)
    assert port == cluster.port                            # the second, service-supplied candidate was used


def test_e3_n1_service_in_effect_refused_at_connect(make_engine, cluster, env, log, record):
    eng = make_engine()                                   # built and warmed without a service in effect
    env["PGSERVICEFILE"] = _service_file(tempfile.mkdtemp(dir=cluster.dir), [harness.free_port(), cluster.port])
    env["PGSERVICE"] = "nd5svc"
    eng.sa.dispose()                                      # force a new physical connection
    before = len(eng.connect_log)
    off = log.offset()
    with pytest.raises(governed.Ungovernable) as err:
        governed.run_governed(eng, lambda s: s.execute(text("SELECT 1")), deadline_s=5, cap=3)
    conns = harness.ServerLog.connections(log.since(off))
    record(error=str(err.value), connections=conns, connects_attempted=len(eng.connect_log) - before)
    assert conns == [] and len(eng.connect_log) == before
    with pytest.raises(governed.Ungovernable):
        governed.GovernedEngine(harness.tcp_params(cluster.port, "e3n1b"))   # refused at construction too


BAD = {
    "service-key": {"service": "nd5svc"},
    "tsa-prefer-standby": {"target_session_attrs": "prefer-standby"},
    "tsa-missing": {"target_session_attrs": None},
    "load-balance-random": {"load_balance_hosts": "random"},
    "load-balance-missing": {"load_balance_hosts": None},
    "sslmode-prefer": {"sslmode": "prefer"},
    "sslmode-allow": {"sslmode": "allow"},
    "sslmode-missing": {"sslmode": None},
    "gssencmode-prefer": {"gssencmode": "prefer"},
    "two-hosts": {"host": "127.0.0.1,127.0.0.1", "hostaddr": "127.0.0.1,127.0.0.1"},
    "two-ports": {"port": "5432,5433"},
    "hostname-without-hostaddr": {"host": "db.kalillac.test", "hostaddr": None},
    "hostaddr-not-literal": {"hostaddr": "localhost"},
    "socket-without-empty-hostaddr": {"host": "/tmp", "hostaddr": None},
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_e3_n2_option_sets_that_can_add_candidates_refused(cluster, case, record):
    p = harness.tcp_params(cluster.port, "e3n2")
    for k, v in BAD[case].items():
        if v is None:
            p.pop(k, None)
        else:
            p[k] = v
    with pytest.raises(governed.Ungovernable) as err:
        governed.validate_endpoint(p, {})
    record(error=str(err.value))


def test_e3_nc_validation_removed_two_legs(cluster, log, env, record):
    """Negative control: without validation, an environment default turns one target into two connection legs."""
    governed.CONTROLS["endpoint_validation"] = False
    p = harness.tcp_params(cluster.port, "e3nc")
    p.pop("target_session_attrs")
    env["PGTARGETSESSIONATTRS"] = "prefer-standby"
    # The construction-time check is bypassed as well, so the engine connects exactly as configured.
    off = log.offset()
    orig = governed.validate_endpoint
    governed.validate_endpoint = lambda params, environ=None: dict(params)
    try:
        eng = governed.GovernedEngine(p)
        eng.app = "e3nc"
        eng.warm_up()
    finally:
        governed.validate_endpoint = orig
    conns = [c for c in harness.ServerLog.connections(log.since(off)) if c[1] == "authorized"]
    eng.sa.dispose()
    record(authorized_connections=conns)
    assert len(conns) >= 2                                 # one configured target, several legs


def test_e3_p1_explicit_keys_override_environment(make_engine, cluster, env, listeners, log, record):
    env.update({"PGHOST": "127.0.0.1,127.0.0.1", "PGHOSTADDR": "127.0.0.1,127.0.0.1",
                "PGPORT": f"{listeners[0].port},{listeners[1].port}", "PGTARGETSESSIONATTRS": "prefer-standby",
                "PGSSLMODE": "prefer", "PGLOADBALANCEHOSTS": "random", "PGGSSENCMODE": "prefer"})
    off = log.offset()
    eng = make_engine()
    out = governed.run_governed(eng, lambda s: s.execute(text("SELECT inet_server_port()")).scalar(),
                                deadline_s=5, cap=3)
    conns = [c for c in harness.ServerLog.connections(log.since(off)) if c[1] == "authorized"]
    record(result=out.result, accepts=[l.accepts for l in listeners], authorized=conns,
           connect_log=eng.connect_log)
    assert [l.accepts for l in listeners] == [0, 0] and out.result == cluster.port and len(conns) == 1


def test_e3_p2_socket_target_ignores_env_hostaddr(make_engine, cluster, env, log, record):
    env["PGHOSTADDR"] = "127.0.0.1"
    p = dict(harness.tcp_params(cluster.port, "e3p2"), host=cluster.sock, hostaddr="")
    off = log.offset()
    eng = make_engine(params=p)
    governed.run_governed(eng, lambda s: s.execute(text("SELECT 1")), deadline_s=5, cap=3)
    received = [c for c in harness.ServerLog.connections(log.since(off)) if c[1] == "received"]
    # Control: plain libpq with the socket directory but no explicit empty hostaddr goes over TCP instead.
    off2 = log.offset()
    psycopg.connect(host=cluster.sock, port=cluster.port, user="app", dbname="nd5",
                    application_name="control-e3p2").close()
    received_ctrl = [c for c in harness.ServerLog.connections(log.since(off2)) if c[1] == "received"]
    record(governed_received=received, control_received=received_ctrl)
    assert received and all("[local]" in c[2] for c in received)
    assert received_ctrl and "127.0.0.1" in received_ctrl[0][2]


@pytest.fixture()
def tls_material(cluster):
    return harness.make_tls_material(tempfile.mkdtemp(dir=cluster.dir))


def test_e3_p3_tls_identity_preserved_with_pinned_address(make_engine, cluster, tls_material, log, record):
    tls = harness.TLSProxy(cluster.port, tls_material)
    try:
        p = dict(harness.tcp_params(tls.port, "e3p3"), host="db.kalillac.test", hostaddr="127.0.0.1",
                 sslmode="verify-full", sslrootcert=tls_material["ca"])
        eng = make_engine(params=p)
        seen = {}

        def work(s):
            raw = s.connection().connection.dbapi_connection
            seen.update(host=raw.info.host, hostaddr=raw.info.hostaddr, port=raw.info.port,
                        ssl=raw.pgconn.ssl_in_use)
        governed.run_governed(eng, work, deadline_s=5, cap=3)
        good_sni = list(tls.sni)
        bad = dict(p, host="other.kalillac.test", application_name="e3p3bad")
        off = log.offset()
        with pytest.raises(sa_exc.OperationalError) as err:
            bad_eng = governed.GovernedEngine(bad)
            bad_eng.warm_up()
        conns = [c for c in harness.ServerLog.connections(log.since(off)) if c[1] == "authorized"]
        record(seen=seen, sni=good_sni, handshakes=tls.handshakes, mismatch_error=str(err.value)[:200],
               mismatch_authorized=conns)
        assert seen == {"host": "db.kalillac.test", "hostaddr": "127.0.0.1", "port": tls.port, "ssl": True}
        assert good_sni[0] == "db.kalillac.test" and "does not match host name" in str(err.value)
        assert conns == []
    finally:
        tls.close()


def test_e3_p4_checked_target_is_the_one_connected(make_engine, cluster, record):
    eng = make_engine()
    seen = {}

    def work(s):
        raw = s.connection().connection.dbapi_connection
        seen.update(hostaddr=raw.info.hostaddr, port=raw.info.port, attempts=len(
            governed.conninfo_attempts(governed.validate_endpoint(eng.params, {}))))
    governed.run_governed(eng, work, deadline_s=5, cap=3)
    record(seen=seen, connect_log=eng.connect_log)
    assert seen == {"hostaddr": "127.0.0.1", "port": cluster.port, "attempts": 1}
    assert all("target_session_attrs=any" in c and "load_balance_hosts=disable" in c for c in eng.connect_log)
