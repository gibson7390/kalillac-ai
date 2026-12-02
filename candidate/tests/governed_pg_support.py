"""Phase 4C.3B S2: shared support for the governed-database suites (tests only).

A disposable PostgreSQL 16 cluster is created by initdb from KALILLAC_GOVERNED_PGBIN in a private directory under
/tmp (prefix kalillac-e0x-s2-), bound to 127.0.0.1 on a free port, with statement and connection logging, and
removed afterwards. Nothing here touches an existing database. The same cluster also serves the application's own
PostgreSQL fixtures (registration_test_support.postgres_world) through KALILLAC_REGISTRATION_TEST_POSTGRES_URL.

Independent observers: the PostgreSQL statement log, a wire-protocol proxy that logs every frontend message,
counting listeners, a TLS-terminating proxy, and an observer connection.

The governed suites must run in a process started with KALILLAC_GOVERNED_TEST_CONTROLS=1 and KALILLAC_GOVERNED_TRACE=1
(negative controls and trace evidence); otherwise every fixture fails rather than skipping.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import uuid

import psycopg
import pytest
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import declarative_base

PROTECTED_PORTS = {55440, 8060, 8061}
_REQUIRED_ENV = ("KALILLAC_GOVERNED_TEST_CONTROLS", "KALILLAC_GOVERNED_TRACE")


def _require_environment():
    missing = [k for k in _REQUIRED_ENV if os.environ.get(k) != "1"]
    if missing or not os.environ.get("KALILLAC_GOVERNED_PGBIN"):
        pytest.fail("the governed suites need KALILLAC_GOVERNED_PGBIN and " + ", ".join(_REQUIRED_ENV) + "=1")


def free_port() -> int:
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port not in PROTECTED_PORTS:
            return port


class Cluster:
    def __init__(self, pgbin: str):
        self.pgbin = pgbin
        self.dir = tempfile.mkdtemp(prefix="kalillac-e0x-s2-", dir="/tmp")
        self._claim()
        self.data = os.path.join(self.dir, "data")
        self.sock = os.path.join(self.dir, "sock")
        os.mkdir(self.sock)
        self.log = os.path.join(self.dir, "server.log")
        self.port = free_port()
        try:
            self._run("initdb", "-D", self.data, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--no-instructions",
                      "--no-sync")
            with open(os.path.join(self.data, "postgresql.conf"), "a") as conf:
                conf.write(f"""
port = {self.port}
listen_addresses = '127.0.0.1'
unix_socket_directories = '{self.sock}'
log_statement = 'all'
log_connections = on
log_disconnections = on
log_line_prefix = '%m [%p] app=%a xid=%x '
logging_collector = off
lc_messages = 'C'
fsync = off
max_connections = 120
shared_buffers = 32MB
""")
            # SCRAM for every TCP database (the application's PostgreSQL fixtures, as in CI); trust only on the
            # private socket (admin, observer) and for the ported suites' synthetic nd5 database.
            with open(os.path.join(self.data, "pg_hba.conf"), "w") as hba:
                hba.write("local all all trust\n"
                          "host nd5 all 127.0.0.1/32 trust\n"
                          "host all all 127.0.0.1/32 scram-sha-256\n")
            self.password = uuid.uuid4().hex
            self._run("pg_ctl", "-D", self.data, "-l", self.log, "-w", "start")
            self.psql("postgres", f"ALTER ROLE postgres PASSWORD '{self.password}'")
            self.psql("postgres", "CREATE ROLE app LOGIN")
            self.psql("postgres", "CREATE DATABASE nd5 OWNER app")
            self.psql("nd5", "CREATE TABLE items (id serial PRIMARY KEY, note text NOT NULL, "
                             "created timestamptz NOT NULL DEFAULT now())", user="app")
        except BaseException:
            self.stop()
            self.remove()
            raise

    def _run(self, tool, *args):
        return subprocess.run([os.path.join(self.pgbin, tool), *args], check=True, capture_output=True, text=True)

    def psql(self, db, sql, user="postgres"):
        return self._run("psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", self.sock, "-p", str(self.port),
                         "-U", user, "-d", db, "-c", sql)

    def observer(self, dbname="nd5"):
        return psycopg.connect(host=self.sock, port=self.port, user="postgres", dbname=dbname, autocommit=True,
                               application_name="observer")

    def write_record(self, path) -> dict:
        """At creation: the sanitized endpoint record, with `removed` false (the cluster exists)."""
        self._record = dict(self.config_record(), removed=False)
        with open(path, "w") as f:
            json.dump(self._record, f, indent=2)
        return self._record

    def write_teardown_record(self, path) -> dict:
        """After stop and remove: the same record, with `removed` verified on disk (the directory is gone)."""
        record = dict(getattr(self, "_record", None) or {"dir": self.dir, "port": self.port},
                      removed=not os.path.exists(self.dir))
        with open(path, "w") as f:
            json.dump(record, f, indent=2)
        return record

    def config_record(self) -> dict:
        """Evidence of the disposable endpoint and its sanitized configuration (never the generated password)."""
        with open(os.path.join(self.data, "pg_hba.conf")) as hba:
            hba_lines = [line.strip() for line in hba if line.strip() and not line.startswith("#")]
        version = self._run("postgres", "--version").stdout.strip()
        return {"dir": self.dir, "port": self.port, "listen_addresses": "127.0.0.1", "socket_dir": self.sock,
                "pg_hba": hba_lines, "server_binary": os.path.join(self.pgbin, "postgres"), "server_version": version,
                "settings": ["log_statement = 'all'", "log_connections = on", "fsync = off", "max_connections = 120"]}

    @property
    def admin_url(self) -> str:
        return f"postgresql+psycopg://postgres:{self.password}@127.0.0.1:{self.port}/postgres"

    # --- disposable identity: only the directory this harness created is ever stopped or removed ---------------

    MARKER = ".kalillac-disposable-cluster"
    PREFIX = "kalillac-e0x-s2-"

    def _claim(self) -> None:
        """Record the directory's identity and a disposable marker immediately after mkdtemp created it."""
        st = os.lstat(self.dir)
        self._identity = (st.st_dev, st.st_ino, os.getuid())
        self._token = uuid.uuid4().hex
        fd = os.open(os.path.join(self.dir, self.MARKER), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(self._token)

    def disposable_problems(self) -> list[str]:
        """Every reason this directory must not be stopped or removed by this harness (empty when it may)."""
        import stat as _stat
        problems = []
        d = self.dir
        if not d or not os.path.isabs(d):
            return ["path is empty or relative"]
        if os.path.realpath(d) != d or os.path.normpath(d) != d:
            problems.append("path is not canonical")
        parent, name = os.path.split(d)
        if parent != "/tmp" or not name.startswith(self.PREFIX) or len(name) <= len(self.PREFIX):
            problems.append("path is not a harness directory directly under /tmp")
        if d in ("/", "/tmp", os.path.expanduser("~")):
            problems.append("path is a root")
        try:
            st = os.lstat(d)
        except FileNotFoundError:
            return problems + ["directory is gone"]
        if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISDIR(st.st_mode):
            problems.append("path is a link or not a directory")
        if (st.st_dev, st.st_ino, st.st_uid) != getattr(self, "_identity", None):
            problems.append("directory identity or owner differs from the one created")
        if os.path.ismount(d) or st.st_dev != os.lstat("/tmp").st_dev:
            problems.append("directory is a mount point")
        if _stat.S_IMODE(st.st_mode) & 0o077:
            problems.append("directory is not private")
        marker = os.path.join(d, self.MARKER)
        try:
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd) as f:
                if f.read() != getattr(self, "_token", None):
                    problems.append("disposable marker does not match")
        except OSError:
            problems.append("disposable marker missing or a link")
        return problems

    def _assert_disposable(self) -> None:
        problems = self.disposable_problems()
        if problems:
            raise RuntimeError("refusing to touch a cluster directory this harness does not own: " + "; ".join(problems))

    def stop(self):
        if not os.path.lexists(self.dir):
            return
        self._assert_disposable()
        if os.path.exists(os.path.join(self.data, "postmaster.pid")):
            self._run("pg_ctl", "-D", self.data, "-m", "fast", "-w", "stop")

    def remove(self):
        if not os.path.lexists(self.dir):
            return
        self._assert_disposable()
        dev = os.lstat(self.dir).st_dev

        def _onerror(func, path, exc):
            raise exc[1] if isinstance(exc, tuple) else exc

        # Refuse mount crossings inside the tree before deleting anything (rmtree never follows symlinks).
        for root, dirs, _files in os.walk(self.dir, followlinks=False):
            for name in dirs:
                p = os.path.join(root, name)
                if not os.path.islink(p) and os.lstat(p).st_dev != dev:
                    raise RuntimeError("refusing to remove a cluster directory that contains a mount point")
        shutil.rmtree(self.dir)


class ServerLog:
    STATEMENT = re.compile(r"\[(\d+)\] app=(\S*) xid=\S* LOG:  (?:statement|execute [^:]*): (.*)$")
    CONNECT = re.compile(r"\[(\d+)\] app=\S* xid=\S* LOG:  connection (received|authorized): (.*)$")
    DISCONNECT = re.compile(r"\[(\d+)\] app=(\S*) xid=\S* LOG:  disconnection: (.*)$")

    def __init__(self, path):
        self.path = path

    def offset(self) -> int:
        time.sleep(0.05)
        return os.path.getsize(self.path)

    def since(self, offset, settle=0.15) -> list[str]:
        time.sleep(settle)
        with open(self.path, "rb") as f:
            f.seek(offset)
            return f.read().decode(errors="replace").splitlines()

    @classmethod
    def statements(cls, lines, app=None):
        out = []
        for ln in lines:
            m = cls.STATEMENT.search(ln)
            if m and (app is None or m.group(2) == app):
                out.append((int(m.group(1)), m.group(3)))
        return out

    @classmethod
    def connections(cls, lines):
        return [m.groups() for ln in lines if (m := cls.CONNECT.search(ln))]


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


class Proxy:
    """A PostgreSQL wire-protocol proxy that logs every frontend message and can delay, drop or swallow traffic.

    Rules are callables (state, type, payload) -> None | "drop_close" | "forward_swallow" | "close_after_reply" |
    ("delay_reply", seconds). `startup_delay` delays the server's first ReadyForQuery (a late connect result)."""

    FRONT_FLUSH = frozenset("SQXHpdcfF")

    def __init__(self, target_port, target_host="127.0.0.1"):
        self.target = (target_host, target_port)
        self.lsock = socket.socket()
        self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(32)
        self.port = self.lsock.getsockname()[1]
        self.log = []
        self.rules = []
        self.accepts = 0
        self.startup_delay = 0.0
        self._lock = threading.Lock()
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._closed = True
        try:
            self.lsock.close()
        except OSError:
            pass

    def messages(self, since=0):
        with self._lock:
            return list(self.log[since:])

    def mark(self):
        with self._lock:
            return len(self.log)

    def _accept(self):
        while not self._closed:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            with self._lock:
                self.accepts += 1
                cid = self.accepts
            s = socket.create_connection(self.target)
            for sock_ in (c, s):
                sock_.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            state = {"id": cid, "swallow": False, "delay_z": None, "closed": False, "c": c, "s": s,
                     "startup_pending": self.startup_delay}
            threading.Thread(target=self._front, args=(state,), daemon=True).start()
            threading.Thread(target=self._back, args=(state,), daemon=True).start()

    def _close(self, st):
        st["closed"] = True
        for k in ("c", "s"):
            for op in ("shutdown", "close"):
                try:
                    getattr(st[k], op)(*((socket.SHUT_RDWR,) if op == "shutdown" else ()))
                except OSError:
                    pass

    def _record(self, st, direction, mtype, payload):
        summary = ""
        if mtype == "Q":
            summary = payload.rstrip(b"\0").decode(errors="replace")
        elif mtype == "P":
            name, _, rest = payload.partition(b"\0")
            q, _, _ = rest.partition(b"\0")
            summary = f"name={name.decode()!r} {q.decode(errors='replace')}"
        elif mtype == "C" and direction == "B":
            summary = payload.rstrip(b"\0").decode(errors="replace")
        with self._lock:
            self.log.append((time.monotonic(), st["id"], direction, mtype, summary))

    def _front(self, st):
        c, s = st["c"], st["s"]
        try:
            head = _recv_exact(c, 4)
            (length,) = struct.unpack("!I", head)
            body = _recv_exact(c, length - 4)
            s.sendall(head + body)
            self._record(st, "F", "startup", b"")
            out = bytearray()
            while not st["closed"]:
                t = _recv_exact(c, 1)
                (length,) = struct.unpack("!I", _recv_exact(c, 4))
                payload = _recv_exact(c, length - 4)
                mtype = t.decode()
                self._record(st, "F", mtype, payload)
                action = None
                for rule in list(self.rules):
                    action = rule(st, mtype, payload)
                    if action:
                        break
                if action == "drop_close":
                    self._record(st, "P", "dropped", b"")
                    self._close(st)
                    return
                out += t + struct.pack("!I", length) + payload
                if mtype in self.FRONT_FLUSH:
                    s.sendall(out)
                    out.clear()
                if action == "forward_swallow":
                    st["swallow"] = True
                elif action == "close_after_reply":
                    st["close_after_z"] = True
                elif isinstance(action, tuple) and action[0] == "delay_reply":
                    st["delay_z"] = action[1]
        except (ConnectionError, OSError):
            self._close(st)

    def _back(self, st):
        c, s = st["c"], st["s"]
        out = bytearray()
        try:
            while not st["closed"]:
                t = _recv_exact(s, 1)
                (length,) = struct.unpack("!I", _recv_exact(s, 4))
                payload = _recv_exact(s, length - 4)
                mtype = t.decode()
                self._record(st, "B", mtype, payload)
                if st["swallow"]:
                    if mtype == "Z":
                        self._record(st, "P", "swallowed-reply-closed", b"")
                        self._close(st)
                        return
                    continue
                out += t + struct.pack("!I", length) + payload
                if mtype == "R":                     # an authentication request (SCRAM) waits for the client
                    c.sendall(out)
                    out.clear()
                    continue
                if mtype != "Z":
                    continue
                if st["startup_pending"]:
                    delay, st["startup_pending"] = st["startup_pending"], 0.0
                    self._record(st, "P", "delaying-startup", b"")
                    time.sleep(delay)
                if st["delay_z"]:
                    delay, st["delay_z"] = st["delay_z"], None
                    self._record(st, "P", "delaying-reply", b"")
                    time.sleep(delay)
                c.sendall(out)
                out.clear()
                if st.get("close_after_z"):
                    self._record(st, "P", "closed-after-reply", b"")
                    self._close(st)
                    return
        except (ConnectionError, OSError):
            try:
                if out and not st["swallow"]:
                    c.sendall(out)
            except OSError:
                pass
            self._close(st)


def sql_rule(pattern, action):
    """Apply `action` to the first frontend Q/P message whose SQL matches `pattern` (regex), once."""
    rx = re.compile(pattern)
    fired = {"done": False}

    def rule(st, mtype, payload):
        if fired["done"] or mtype not in ("Q", "P"):
            return None
        if rx.search(payload.decode(errors="replace")):
            fired["done"] = True
            return action
        return None
    rule.fired = fired
    return rule


class CountingListener:
    def __init__(self):
        self.lsock = socket.socket()
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(16)
        self.port = self.lsock.getsockname()[1]
        self.accepts = 0
        self._closed = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self._closed:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            self.accepts += 1
            c.close()

    def close(self):
        self._closed = True
        self.lsock.close()


def make_tls_material(directory, name="db.kalillac.test"):
    def run(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=directory)
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
        "-subj", "/CN=s2 governed test CA")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", f"/CN={name}")
    with open(os.path.join(directory, "ext.cnf"), "w") as f:
        f.write(f"subjectAltName=DNS:{name}\n")
    run("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.pem",
        "-days", "2", "-extfile", "ext.cnf")
    return {k: os.path.join(directory, v) for k, v in (("ca", "ca.pem"), ("cert", "srv.pem"), ("key", "srv.key"))}


class TLSProxy:
    """Terminates PostgreSQL TLS (SSLRequest then a TLS handshake) and forwards plaintext to the cluster."""

    def __init__(self, target_port, material):
        self.target = ("127.0.0.1", target_port)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(material["cert"], material["key"])
        self.sni, self.handshakes = [], []
        self.ctx.sni_callback = lambda sock, server_name, ctx: self.sni.append(server_name)
        self.lsock = socket.socket()
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(8)
        self.port = self.lsock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            length, code = struct.unpack("!II", _recv_exact(c, 8))
            if code != 80877103:
                self.handshakes.append(("no-sslrequest", code))
                c.close()
                return
            c.sendall(b"S")
            tc = self.ctx.wrap_socket(c, server_side=True)
            self.handshakes.append(("ok", tc.version()))
        except (ssl.SSLError, OSError, ConnectionError) as e:
            self.handshakes.append(("failed", type(e).__name__))
            return
        s = socket.create_connection(self.target)

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for x in (src, dst):
                    try:
                        x.close()
                    except OSError:
                        pass
        threading.Thread(target=pump, args=(tc, s), daemon=True).start()
        threading.Thread(target=pump, args=(s, tc), daemon=True).start()

    def close(self):
        self.lsock.close()


def tcp_params(port, app, **extra):
    p = {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(port), "user": "app", "dbname": "nd5",
         "target_session_attrs": "any", "load_balance_hosts": "disable", "gssencmode": "disable",
         "sslmode": "disable", "application_name": app}
    p.update(extra)
    return p


Base = declarative_base()


class Item(Base):
    __tablename__ = "items"
    id = Column(Integer, primary_key=True)
    note = Column(String, nullable=False)


def statements(log, offset, app):
    return [t for _, t in ServerLog.statements(log.since(offset), app=app)]


def rows(observer, note):
    return observer.execute("SELECT count(*) FROM items WHERE note = %s", (note,)).fetchone()[0]


def frontend(proxy_obj, since):
    return [(m[3], m[4]) for m in proxy_obj.messages(since=since) if m[2] == "F"]


# --- Fixtures (import these into each governed test module) ------------------------------------------------------
@pytest.fixture(scope="session")
def cluster():
    _require_environment()
    c = Cluster(os.environ["KALILLAC_GOVERNED_PGBIN"])
    previous = os.environ.get("KALILLAC_REGISTRATION_TEST_POSTGRES_URL")
    os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"] = c.admin_url
    evidence = os.environ.get("KALILLAC_GOVERNED_EVIDENCE_DIR")
    try:
        if evidence:
            obs = c.observer()
            from kalillac_db import governed
            versions = {
                "postgresql": obs.execute("SELECT version()").fetchone()[0], "libpq": psycopg.pq.version(),
                "psycopg": psycopg.__version__, "psycopg_impl": psycopg.pq.__impl__,
                "sqlalchemy": __import__("sqlalchemy").__version__, "pins_ok": governed.PINS_OK,
                "cluster_dir": c.dir, "cluster_port": c.port,
            }
            obs.close()
            os.makedirs(evidence, exist_ok=True)
            with open(os.path.join(evidence, "versions.json"), "w") as f:
                json.dump(versions, f, indent=2)
            c.write_record(os.path.join(evidence, "cluster-config.json"))
        yield c
    finally:
        if previous is None:
            os.environ.pop("KALILLAC_REGISTRATION_TEST_POSTGRES_URL", None)
        else:
            os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"] = previous
        try:
            c.stop()
        finally:
            if evidence and os.path.exists(c.log):
                shutil.copy(c.log, os.path.join(evidence, "server.log"))   # raw scratch: never published
            c.remove()
            if evidence:
                c.write_teardown_record(os.path.join(evidence, "cluster-config.json"))


@pytest.fixture(scope="session")
def log(cluster):
    return ServerLog(cluster.log)


@pytest.fixture()
def observer(cluster):
    o = cluster.observer()
    yield o
    o.close()


@pytest.fixture(autouse=True)
def reset_controls():
    yield
    from kalillac_db import governed
    governed.reset_test_controls()


@pytest.fixture()
def make_engine(cluster):
    from kalillac_db import governed
    made = []

    def make(port=None, warm=True, params=None, **kw):
        app = "g" + uuid.uuid4().hex[:10]
        p = params if params is not None else tcp_params(port or cluster.port, app)
        p.setdefault("application_name", app)
        eng = governed.GovernedEngine(p, **kw)
        eng.app = p["application_name"]
        made.append(eng)
        if warm:
            eng.warm_up()
        return eng
    yield make
    for e in made:
        try:
            e.sa.dispose()
        except Exception:
            pass


@pytest.fixture()
def proxy(cluster):
    made = []

    def make(port=None):
        p = Proxy(port or cluster.port)
        made.append(p)
        return p
    yield make
    for p in made:
        p.close()


@pytest.fixture()
def record(request):
    data = {"test": request.node.nodeid, "recorded_at": time.time()}

    def put(**kw):
        data.update(kw)
    yield put
    evidence = os.environ.get("KALILLAC_GOVERNED_EVIDENCE_DIR")
    if evidence:
        name = request.node.nodeid.split("::", 1)[-1].replace("/", "_").replace("[", "_").replace("]", "")
        prefix = os.path.basename(request.node.fspath).replace(".py", "")
        os.makedirs(os.path.join(evidence, "observations"), exist_ok=True)
        with open(os.path.join(evidence, "observations", f"{prefix}__{name}.json"), "w") as f:
            json.dump(data, f, indent=1, default=str)
