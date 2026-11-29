"""Phase 4C.3B S2: local performance measurement of governed Space transactions (synthetic, disposable only).

One disposable PostgreSQL 16 cluster (tests/governed_pg_support.Cluster: initdb under /tmp, 127.0.0.1, free port,
removed afterwards) serves three worker processes, each a fresh interpreter with tracing and test controls OFF:

  p1          the ordinary SQLAlchemy engine; kalillac_db.governed is never imported (the deployment baseline)
  p1-wrapped  the same engine with kalillac_db.governed imported: its process-wide pass-through wrappers are
              installed, so this measures what governance costs the connections it does not govern
  governed    the governed engine through the real Space runner (run_space_transaction, the router's bound_phase,
              a RequestBudget)

Measured per worker: per-statement time inside one transaction; Space-shaped transaction time; backend count and
backend memory (VmRSS / RssAnon from /proc for the worker's own backends); pool behaviour under 8 concurrent
threads; and (governed) the refresh refusal rate over deadline-bound attempts, cleanup attempts without a request,
and connection reuse after rolled-back attempts. Local WSL numbers only: they are not production measurements.

Usage: python tools/measure_governed_performance.py --pgbin DIR --out results.json [--attempts 1200]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CANDIDATE), str(CANDIDATE / "tests")]


def _summary(samples_s):
    ms = sorted(s * 1000 for s in samples_s)
    if not ms:
        return {"n": 0}
    return {"n": len(ms), "mean_ms": round(statistics.fmean(ms), 4), "median_ms": round(statistics.median(ms), 4),
            "p95_ms": round(ms[int(0.95 * (len(ms) - 1))], 4), "max_ms": round(ms[-1], 4)}


def _backend_memory(observer, app):
    rows = observer.execute("SELECT pid FROM pg_stat_activity WHERE application_name = %s ORDER BY pid",
                            (app,)).fetchall()
    out = []
    for (pid,) in rows:
        fields = {}
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in ("VmRSS", "RssAnon", "RssShmem"):
                    fields[key] = int(value.split()[0])
        except OSError:
            continue
        out.append({"pid": pid, **{k + "_kB": v for k, v in fields.items()}})
    return out


# --- Worker --------------------------------------------------------------------------------------------------------
def worker(mode, port, attempts, sock, pg_port):
    import psycopg
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from kalillac_routing.request_budget import RequestBudget, RequestDeadlineExceeded
    from kalillac_spaces.router import bound_phase

    app = "perf-" + mode
    observer = psycopg.connect(host=sock, port=pg_port, user="postgres", dbname="nd5", autocommit=True,
                               application_name="perf-observer")
    result = {"mode": mode, "governed_imported_at_start": "kalillac_db.governed" in sys.modules}
    pool = {"pool_size": 2, "max_overflow": 0, "pool_timeout": 2.0, "pool_recycle": 1800, "pool_pre_ping": True}

    def budget(seconds=60.0):
        return RequestBudget(duration_seconds=seconds, max_model_attempts=1, max_search_attempts=1)

    if mode in ("p1", "p1-wrapped"):
        if mode == "p1-wrapped":
            from kalillac_db import governed  # noqa: F401  (installs the class-level pass-through wrappers)
        engine = create_engine(f"postgresql+psycopg://app@127.0.0.1:{port}/nd5",
                               connect_args={"application_name": app, "connect_timeout": 3}, **pool)
        factory = sessionmaker(bind=engine, expire_on_commit=False)

        def transaction(work, b, cap=3.0):
            with factory() as session:
                with session.begin():
                    session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                    bound_phase(session, b, cap)
                    value = work(session)
                    bound_phase(session, b, cap)
                return value
    else:
        from kalillac_db import governed
        result["pins_ok"], result["trace"], result["test_mode"] = governed.PINS_OK, governed.TRACE, governed._TEST_MODE
        engine_g = governed.GovernedEngine(
            {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(port), "user": "app", "dbname": "nd5",
             "target_session_attrs": "any", "load_balance_hosts": "disable", "gssencmode": "disable",
             "sslmode": "disable", "application_name": app}, **governed.GOVERNED_POOL)
        engine_g.warm_up()
        engine = engine_g.sa

        def transaction(work, b, cap=3.0):
            return governed.run_space_transaction(engine_g, work, b, cap, False, bound_phase)

    result["governed_imported_after_setup"] = "kalillac_db.governed" in sys.modules
    select = text("SELECT note FROM items WHERE id = :id")
    insert = text("INSERT INTO items (note) VALUES (:note)")

    # 1. Per-statement time inside one transaction (steady state: the limits are already within tolerance).
    def statements(session, n=2000):
        times = []
        for i in range(n):
            started = time.perf_counter()
            session.execute(select, {"id": i % 50 + 1}).fetchall()
            times.append(time.perf_counter() - started)
        return times
    transaction(lambda s: s.execute(insert, {"note": "warm"}), budget())
    result["per_statement"] = _summary(transaction(statements, budget()))

    # 2. Space-shaped transaction time: SET TRANSACTION, bound_phase, INSERT + SELECT, bound_phase, COMMIT.
    def one(session):
        session.execute(insert, {"note": "perf-" + mode})
        return session.execute(select, {"id": 1}).fetchall()
    times = []
    for _ in range(500):
        started = time.perf_counter()
        transaction(one, budget())
        times.append(time.perf_counter() - started)
    result["per_transaction"] = _summary(times)

    # 3. Backends and memory after the sequential load.
    result["backends_after_sequential"] = _backend_memory(observer, app)

    # 4. Eight concurrent threads, 100 Space transactions each, on a pool of 2 with overflow 0.
    errors, peak, done = {}, [0], threading.Event()
    lock = threading.Lock()

    def sample():
        while not done.is_set():
            n = observer.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                                 (app,)).fetchone()[0]
            peak[0] = max(peak[0], n)
            time.sleep(0.01)
    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    per_thread = []

    def run_thread():
        local = []
        for _ in range(100):
            started = time.perf_counter()
            try:
                transaction(one, budget())
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors[type(exc).__name__] = errors.get(type(exc).__name__, 0) + 1
            local.append(time.perf_counter() - started)
        with lock:
            per_thread.extend(local)
    started = time.perf_counter()
    threads = [threading.Thread(target=run_thread) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started
    done.set()
    sampler.join()
    result["concurrent"] = {"threads": 8, "transactions": 800, "wall_s": round(wall, 3),
                            "throughput_tps": round(800 / wall, 1), "errors": errors,
                            "peak_backends": peak[0], "latency": _summary(per_thread)}
    result["backends_after_concurrent"] = _backend_memory(observer, app)

    if mode == "governed":
        # 5. Deadline-bound attempts: the budget (250 ms) is shorter than the cap (3 s), so every statement's target
        #    is the shrinking remainder and the limits are refreshed before most statements.
        outcomes, rounds, pids = {}, [], set()

        def bound_work(session):
            a = governed.current_attempt()
            for i in range(3):
                session.execute(select, {"id": i + 1}).fetchall()
            pids.add(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
            return a
        for _ in range(attempts):
            try:
                a = transaction(bound_work, budget(0.25))
                rounds.append(getattr(a, "refresh_rounds", 0))
                outcomes["committed"] = outcomes.get("committed", 0) + 1
            except governed.Refused as exc:
                key = "refused: " + str(exc)[:80]
                outcomes[key] = outcomes.get(key, 0) + 1
            except RequestDeadlineExceeded:
                outcomes["deadline"] = outcomes.get("deadline", 0) + 1
            except Exception as exc:  # noqa: BLE001
                outcomes[type(exc).__name__] = outcomes.get(type(exc).__name__, 0) + 1
        spurious = sum(v for k, v in outcomes.items() if "refreshed within the tolerance" in k)
        result["deadline_bound"] = {"attempts": attempts, "outcomes": outcomes,
                                    "spurious_refresh_refusals": spurious,
                                    "refusal_rate": round(spurious / attempts, 6),
                                    "refresh_rounds_per_attempt": {
                                        "mean": round(statistics.fmean(rounds), 3) if rounds else None,
                                        "max": max(rounds) if rounds else None},
                                    "distinct_backends": len(pids)}

        # 5b. The same, with 3 ms between statements: the remainder then moves more than the 2 ms tolerance between
        #     statements, so every statement after the first is preceded by a refresh.
        outcomes, rounds = {}, []

        def refreshing_work(session):
            a = governed.current_attempt()
            for i in range(3):
                time.sleep(0.003)
                session.execute(select, {"id": i + 1}).fetchall()
            return a
        for _ in range(attempts):
            try:
                a = transaction(refreshing_work, budget(0.25))
                rounds.append(getattr(a, "refresh_rounds", 0))
                outcomes["committed"] = outcomes.get("committed", 0) + 1
            except governed.Refused as exc:
                key = "refused: " + str(exc)[:80]
                outcomes[key] = outcomes.get(key, 0) + 1
            except RequestDeadlineExceeded:
                outcomes["deadline"] = outcomes.get("deadline", 0) + 1
            except Exception as exc:  # noqa: BLE001
                outcomes[type(exc).__name__] = outcomes.get(type(exc).__name__, 0) + 1
        spurious = sum(v for k, v in outcomes.items() if "refreshed within the tolerance" in k)
        result["deadline_bound_refreshing"] = {"attempts": attempts, "outcomes": outcomes,
                                               "spurious_refresh_refusals": spurious,
                                               "refusal_rate": round(spurious / attempts, 6),
                                               "refresh_rounds_per_attempt": {
                                                   "mean": round(statistics.fmean(rounds), 3) if rounds else None,
                                                   "min": min(rounds) if rounds else None,
                                                   "max": max(rounds) if rounds else None},
                                               "refreshes_total": sum(rounds)}

        # 6. Cleanup attempts without a request (deadline = now + cap).
        times = []
        for _ in range(200):
            started = time.perf_counter()
            transaction(one, None)
            times.append(time.perf_counter() - started)
        result["cleanup_attempts"] = _summary(times)

        # 7. Reuse after rolled-back attempts: the work fails after writing; nothing is committed and the pooled
        #    connection is reused (or replaced only when the governed engine disposes it).
        marker = "perf-rollback"
        pids.clear()

        class Planted(Exception):
            pass

        def failing(session):
            session.execute(insert, {"note": marker})
            pids.add(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
            raise Planted()
        failures = 0
        times = []
        for _ in range(200):
            started = time.perf_counter()
            try:
                transaction(failing, budget())
            except Planted:
                failures += 1
            times.append(time.perf_counter() - started)
        durable = observer.execute("SELECT count(*) FROM items WHERE note = %s", (marker,)).fetchone()[0]
        result["rollback_reuse"] = {"attempts": 200, "raised_original": failures, "durable_rows": durable,
                                    "distinct_backends": len(pids), "latency": _summary(times),
                                    "pool_checkedout_after": engine.pool.checkedout()}
        result["attempts_total"] = engine_g.attempts
    result["backends_final"] = _backend_memory(observer, app)
    engine.dispose()
    observer.close()
    return result


# --- Driver --------------------------------------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--pgbin")
    parser.add_argument("--out")
    parser.add_argument("--attempts", type=int, default=1200)
    parser.add_argument("--worker")
    parser.add_argument("--port", type=int)
    parser.add_argument("--sock")
    args = parser.parse_args(argv)
    if args.worker:
        print(json.dumps(worker(args.worker, args.port, args.attempts, args.sock, args.port)))
        return 0
    import platform
    import psycopg
    import sqlalchemy
    from governed_pg_support import Cluster
    cluster = Cluster(args.pgbin)
    results = {"host": {"platform": platform.platform(), "python": platform.python_version(),
                        "cpu_count": os.cpu_count(), "psycopg": psycopg.__version__,
                        "psycopg_impl": psycopg.pq.__impl__, "libpq": psycopg.pq.version(),
                        "sqlalchemy": sqlalchemy.__version__},
               "note": "local WSL, loopback TCP, fsync=off, synthetic data; not a production measurement"}
    try:
        with cluster.observer() as obs:
            results["host"]["postgresql"] = obs.execute("SELECT version()").fetchone()[0]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("KALILLAC_", "PG"))}            # tracing and test controls off
        for mode in ("p1", "p1-wrapped", "governed", "p1", "governed"):   # interleaved repeats
            out = subprocess.run([sys.executable, "-I", "-B", __file__, "--worker", mode, "--port", str(cluster.port),
                                  "--sock", cluster.sock, "--attempts", str(args.attempts)],
                                 capture_output=True, text=True, env=env, timeout=1800)
            if out.returncode != 0:
                raise SystemExit(f"worker {mode} failed:\n{out.stderr[-4000:]}")
            results.setdefault("runs", []).append(json.loads(out.stdout.strip().splitlines()[-1]))
    finally:
        cluster.stop()
        cluster.remove()
    Path(args.out).write_text(json.dumps(results, indent=2))
    print(json.dumps({r["mode"]: {"stmt_median_ms": r["per_statement"]["median_ms"],
                                  "txn_median_ms": r["per_transaction"]["median_ms"],
                                  "tps": r["concurrent"]["throughput_tps"],
                                  "errors": r["concurrent"]["errors"]} for r in results["runs"]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
