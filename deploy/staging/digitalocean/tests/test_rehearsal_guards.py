"""Regression tests and negative controls for the staging rehearsal's guards (Codex FAIL, 2026-12-06, and its
residual findings): the credential installer, production isolation, the billable-provider gate, the deadline and
teardown controls, and the admin database credential. Synthetic only: no nft, systemd, network, provider or
credential is touched. Tests marked linux_only need directory descriptors or POSIX ownership; they run in
deploy-tooling-verification."""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
ROOT = KIT.parents[2]
RELEASE = ROOT / "deploy" / "release"
BASH = shutil.which("bash")


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ic = _load(KIT / "install_credential.py", "install_credential")
iso = _load(KIT / "staging_isolation.py", "staging_isolation")
gate = _load(KIT / "provider_gate.py", "provider_gate")
sd = _load(KIT / "staging_deadline.py", "staging_deadline")
td = _load(KIT / "teardown_check.py", "teardown_check")

linux_only = pytest.mark.skipif(os.open not in os.supports_dir_fd or not hasattr(os, "getuid"),
                                reason="directory descriptors and POSIX ownership (Linux)")
ACCESS_ID, ACCESS_SECRET = "0123456789abcdef0123456789abcdef.access", "ab" * 32
STRIPE_KEY = "rk_test_abcdefgh12345678"


def answers(*values):
    queue = list(values)
    return lambda prompt: queue.pop(0)


# =========================================================================================== SG-1 credential installer
def test_access_credential_accepts_cloudflare_format_and_satisfies_both_consumers():
    text, _ = ic.content_for("edge-access", answers(ACCESS_ID, ACCESS_SECRET))
    lines = text.splitlines()
    assert lines == [f"CF-Access-Client-Id: {ACCESS_ID}", f"CF-Access-Client-Secret: {ACCESS_SECRET}"]
    rs = _load(RELEASE / "recovery_staging.py", "recovery_staging")
    assert rs.ACCESS_ID.fullmatch(lines[0]) and rs.ACCESS_SECRET.fullmatch(lines[1])
    lib = (RELEASE / "lib.sh").read_text()
    span = lib[lib.index("EDGE_ACCESS_CREDENTIAL $file must be owned"):lib.index("must hold exactly the lines CF-Access")]
    patterns = re.findall(r"grep -cxE '([^']+)'", span)
    assert len(patterns) == 2
    for pattern in patterns:
        assert sum(bool(re.fullmatch(pattern, line)) for line in lines) == 1


@pytest.mark.parametrize("client_id", [
    "0123456789ABCDEF0123456789ABCDEF.access", "0123456789abcdef0123456789abcdef", "0123456789abcdef.access",
    "0123456789abcdef0123456789abcdef.access extra", "CF-Access-Client-Id: 0123456789abcdef0123456789abcdef.access"])
def test_access_client_id_outside_the_format_is_refused(client_id):
    with pytest.raises(ic.Refused, match="Client ID"):
        ic.content_for("edge-access", answers(client_id, ACCESS_SECRET))


@pytest.mark.parametrize("kind,value", [("stripe-key", "sk_" + "live_abcdefgh12345678"), ("stripe-key", "rk_" + "live_abcdefgh1"),
                                        ("tunnel-token", "x" * 120), ("stripe-webhook", "whsec_short")])
def test_wrong_kind_of_value_is_refused(kind, value):
    with pytest.raises(ic.Refused):
        ic.content_for(kind, answers(value))


def test_provider_keys_are_exactly_the_three_billable_keys_and_resend_is_its_own_kind():
    text, _ = ic.content_for("provider-keys", answers("sk-" + "a" * 30, "b" * 20, "tvly-" + "c" * 20))
    assert [line.split("=")[0] for line in text.splitlines()] == list(gate.PROVIDER_KEYS)
    text, _ = ic.content_for("email-key", answers("re_" + "d" * 20))
    assert text.startswith("KALILLAC_RESEND_API_KEY=re_")


@pytest.mark.parametrize("values,match", [(["10.0.0.5", ""], "public"), (["198.51.100.7", ""], "public"),
                                          (["203.0.113.300", ""], "IP address"), ([""], "no address"),
                                          (["8.8.8.8", "8.8.8.8", ""], "already")])
def test_production_origin_inventory_input_is_validated(values, match):
    with pytest.raises(ic.Refused, match=match):
        ic.content_for("production-origins", answers(*values))


def test_outcome_never_says_nothing_was_written_once_a_file_was_published():
    line, code = ic.outcome("interrupted", {"published": ["/etc/x/key"]})
    assert code == 3 and "/etc/x/key WAS INSTALLED" in line and "nothing was written" not in line
    line, code = ic.outcome("interrupted", {})
    assert code == 2 and line.endswith("nothing was written")


def test_run_reports_an_interruption_after_publication_as_installed(monkeypatch):
    def published_then_interrupted(kind, dest, read, state, params):
        state.setdefault("published", []).append(dest)
        raise ic.Interrupted(2)
    monkeypatch.setattr(ic, "install", published_then_interrupted)
    line, code = ic.run(["x", "stripe-key", "/etc/k"], None, True, True, {})
    assert code == 3 and "/etc/k WAS INSTALLED" in line


def test_postgres_login_generates_a_password_that_only_the_url_file_holds():
    url, sql = ic.postgres_login({"login": "kalillac_admin", "port": "5432", "database": "kalillac"})
    password = re.fullmatch(r"postgresql\+psycopg://kalillac_admin:([0-9a-f]{64})@127\.0\.0\.1:5432/kalillac\n", url)[1]
    assert password not in sql
    verifier = re.fullmatch(r"ALTER ROLE \"kalillac_admin\" PASSWORD '(.+)';\n", sql)[1]
    iterations, salt, stored, server = re.fullmatch(r"SCRAM-SHA-256\$(\d+):([^$]+)\$([^:]+):(.+)", verifier).groups()
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iterations))
    client = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    assert base64.b64decode(stored) == hashlib.sha256(client).digest()
    assert base64.b64decode(server) == hmac.new(salted, b"Server Key", hashlib.sha256).digest()


@pytest.mark.parametrize("params", [{"login": "a;drop", "port": "5432", "database": "d"},
                                    {"login": "a", "port": "5432"}, {"login": "a", "port": "0x1", "database": "d"},
                                    {"login": "a", "port": "1", "database": "d", "password": "x"}])
def test_postgres_login_refuses_malformed_parameters(params):
    with pytest.raises(ic.Refused):
        ic.postgres_login(params)


def test_main_never_echoes_and_takes_no_secret_from_argv():
    source = (KIT / "install_credential.py").read_text()
    assert 'warnings.simplefilter("error", getpass.GetPassWarning)' in source and "input(" not in source
    assert "pthread_sigmask" in source


PROCEDURES = ["deploy/release/STAGING_REHEARSAL.md", "deploy/staging/README.md", "deploy/staging/digitalocean/README.md",
              "docs/STRIPE_TEST_MODE_SETUP.md", "deploy/staging/CLOUDFLARE-ACCESS.md", "deploy/admin/README.md"]


@pytest.mark.parametrize("doc", PROCEDURES)
def test_no_procedure_types_a_credential_into_an_echoing_terminal(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert "/dev/stdin" not in text and "install-credential.sh" not in text
    for found in re.finditer("cloudflared service install", text):     # only ever as a prohibition
        assert "never" in text[max(0, found.start() - 30):found.start()]


def test_the_admin_database_password_is_never_displayed():
    text = (ROOT / "deploy/admin/README.md").read_text(encoding="utf-8")
    assert "print(secrets.token_hex" not in text and "<password>" not in text
    assert "install_credential.py postgres-login" in text and ".scram.sql" in text


@pytest.fixture
def tree(tmp_path):
    os.chmod(tmp_path, 0o755)
    (tmp_path / "etc").mkdir(mode=0o755)
    return tmp_path


def _install(tree, dest, *values, kind="stripe-key", state=None, params=None):
    return ic.install(kind, str(dest), answers(*values), owner=os.getuid(), group=os.getgid(), anchor=str(tree),
                      state=state, params=params)


def _leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.startswith(ic.TEMP_PREFIX)]


@linux_only
def test_installs_a_root_only_file_at_the_exact_name(tree):
    dest, state = tree / "etc" / "stripe_secret_key", {}
    assert _install(tree, dest, STRIPE_KEY, state=state) == "24 characters"
    st = dest.lstat()
    assert dest.read_text() == STRIPE_KEY + "\n" and oct(st.st_mode & 0o777) == "0o600"
    assert st.st_nlink == 1 and _leftovers(tree / "etc") == [] and state["published"] == [str(dest)]


@linux_only
def test_an_interruption_immediately_after_publication_is_reported_as_installed(tree, monkeypatch):
    dest, state, real_stat, real_link, linked = tree / "etc" / "key", {}, os.stat, os.link, []

    def link_then_mark(*args, **kwargs):
        real_link(*args, **kwargs)
        linked.append(True)

    def stat_after_link(*args, **kwargs):            # the first call after link(): the signal arrives here
        if linked:
            raise ic.Interrupted(2)
        return real_stat(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", link_then_mark)
    monkeypatch.setattr(ic.os, "stat", stat_after_link)
    with pytest.raises(ic.Interrupted):
        _install(tree, dest, STRIPE_KEY, state=state)
    monkeypatch.undo()
    assert linked and dest.read_text() == STRIPE_KEY + "\n" and _leftovers(tree / "etc") == []
    line, code = ic.outcome("interrupted", state)
    assert code == 3 and f"{dest} WAS INSTALLED" in line


@linux_only
def test_a_signal_during_publication_is_held_until_publication_is_recorded_and_cleaned(tree, monkeypatch):
    dest, state, real_link = tree / "etc" / "key", {}, os.link
    previous = signal.signal(signal.SIGTERM, ic._interrupted)

    def link_with_signal(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)          # arrives while held: delivered only after cleanup
        return real_link(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", link_with_signal)
    try:
        with pytest.raises(ic.Interrupted):
            _install(tree, dest, STRIPE_KEY, state=state)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert state["published"] == [str(dest)] and dest.exists() and _leftovers(tree / "etc") == []


@linux_only
@pytest.mark.parametrize("occupant", ["file", "dangling-symlink", "symlink-to-file", "directory"])
def test_an_existing_destination_of_any_kind_is_never_replaced_or_followed(tree, occupant):
    dest, target = tree / "etc" / "key", tree / "etc" / "elsewhere"
    if occupant == "file":
        dest.write_text("old\n")
    elif occupant == "dangling-symlink":
        dest.symlink_to(target)
    elif occupant == "symlink-to-file":
        target.write_text("victim\n")
        dest.symlink_to(target)
    else:
        dest.mkdir()
    state = {}
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, STRIPE_KEY, state=state)
    assert state == {} and _leftovers(tree / "etc") == []
    assert (occupant != "file" or dest.read_text() == "old\n") and (occupant != "dangling-symlink" or not target.exists())
    assert (occupant != "symlink-to-file" or target.read_text() == "victim\n")
    assert (occupant != "directory" or list(dest.iterdir()) == [])


@linux_only
def test_a_destination_that_appears_during_publication_is_not_replaced(tree, monkeypatch):
    dest, real_link = tree / "etc" / "key", os.link

    def racing_link(*args, **kwargs):
        dest.mkdir()
        return real_link(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", racing_link)
    state = {}
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, STRIPE_KEY, state=state)
    assert list(dest.iterdir()) == [] and _leftovers(tree / "etc") == [] and state == {}
    assert ic.outcome("x", state)[1] == 2


@linux_only
def test_a_symlinked_parent_is_refused(tree):
    real = tree / "real"
    real.mkdir(mode=0o755)
    (tree / "etc" / "private").symlink_to(real)
    with pytest.raises(ic.Refused, match="symlink"):
        _install(tree, tree / "etc" / "private" / "key", STRIPE_KEY)
    assert list(real.iterdir()) == []


@linux_only
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_parent_others_can_write_is_refused(tree, mode):
    os.chmod(tree / "etc", mode)
    with pytest.raises(ic.Refused, match="only root can change"):
        _install(tree, tree / "etc" / "key", STRIPE_KEY)
    assert list((tree / "etc").iterdir()) == []


@linux_only
def test_a_parent_owned_by_someone_else_is_refused(tree):
    with pytest.raises(ic.Refused, match="only root can change"):
        ic.install("stripe-key", str(tree / "etc" / "key"), answers(STRIPE_KEY), owner=os.getuid() + 1,
                   group=os.getgid(), anchor=str(tree))


@linux_only
def test_interruption_at_the_prompt_writes_nothing(tree):
    def interrupted(prompt):
        raise ic.Interrupted(2)
    state = {}
    with pytest.raises(ic.Interrupted):
        ic.install("stripe-key", str(tree / "etc" / "key"), interrupted, owner=os.getuid(), group=os.getgid(),
                   anchor=str(tree), state=state)
    assert list((tree / "etc").iterdir()) == [] and ic.outcome("interrupted", state)[1] == 2


@linux_only
@pytest.mark.parametrize("stage", ["write", "link"])
def test_interruption_before_publication_leaves_nothing(tree, monkeypatch, stage):
    def interrupt(*args, **kwargs):
        raise ic.Interrupted(15)
    monkeypatch.setattr(ic.os, "fsync" if stage == "write" else "link", interrupt)
    state = {}
    with pytest.raises(ic.Interrupted):
        _install(tree, tree / "etc" / "key", STRIPE_KEY, state=state)
    assert list((tree / "etc").iterdir()) == [] and state == {}


@linux_only
def test_postgres_login_publishes_the_url_and_the_verifier_root_only(tree):
    dest, state = tree / "etc" / "admin_url", {}
    _install(tree, dest, kind="postgres-login", state=state,
             params={"login": "kalillac_admin", "port": "5432", "database": "kalillac"})
    sql = Path(str(dest) + ".scram.sql")
    assert oct(dest.stat().st_mode & 0o777) == oct(sql.stat().st_mode & 0o777) == "0o600"
    assert state["published"] == [str(sql), str(dest)] and "SCRAM-SHA-256$" in sql.read_text()
    with pytest.raises(ic.Refused, match="already exists"):          # never a second password over the first
        _install(tree, dest, kind="postgres-login", params={"login": "a", "port": "1", "database": "d"})


# ============================================================================================ SG-2 production isolation
ORIGIN, ORIGIN6 = "203.0.113.10", "2001:db8::10"     # documentation addresses, standing in for the inventory
COUNTER = {"counter": {"packets": 0, "bytes": 0}}


def origin_rule(address=ORIGIN, index=1, packets=0, extra=(), family="ip", reject=iso.REJECT):
    return {"expr": [{"match": {"op": "==", "left": {"payload": {"protocol": family, "field": "daddr"}},
                                "right": address}}, *extra, {"counter": {"packets": packets, "bytes": 0}}, reject],
            "comment": iso.comment(index)}


def ipv6_rule(comment=iso.IPV6_COMMENT, oif=True):
    return {"expr": [{"match": {"op": "==", "left": {"meta": {"key": "nfproto"}}, "right": "ipv6"}},
                     *([{"match": {"op": "!=", "left": {"meta": {"key": "oifname"}}, "right": "lo"}}] if oif else []),
                     COUNTER, iso.REJECT], "comment": comment}


def ruleset(rules, prio=0, policy="accept", others=()):
    """nft -j list ruleset: the isolation table, the release tooling's fence, and any other chains given."""
    items = [{"table": {"family": "inet", "name": iso.TABLE}},
             {"chain": {"family": "inet", "table": iso.TABLE, "name": "output", "type": "filter", "hook": "output",
                        "prio": prio, "policy": policy}}]
    items += [{"rule": {"family": "inet", "table": iso.TABLE, "chain": "output", **r}} for r in rules]
    fence = {"family": "inet", "table": "kalillac_traffic_fence", "name": "output", "type": "filter",
             "hook": "output", "prio": 0, "policy": "accept"}
    items += [{"table": {"family": "inet", "name": "kalillac_traffic_fence"}}, {"chain": fence},
              {"rule": {"family": "inet", "table": "kalillac_traffic_fence", "chain": "output", "expr": [
                  {"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": 33}}, COUNTER,
                  {"reject": {"type": "tcp reset"}}]}}]
    for chain, rule_exprs in others:
        items.append({"chain": chain})
        items += [{"rule": {"family": chain["family"], "table": chain["table"], "chain": chain["name"], "expr": e}}
                  for e in rule_exprs]
    return {"nftables": items}


GOOD = [origin_rule(), ipv6_rule()]


def test_render_replaces_only_its_own_table_and_matches_what_check_expects():
    text = iso.render([ORIGIN, ORIGIN6])
    assert "flush" not in text and "kalillac" not in text
    assert text.splitlines()[:3] == [f"table inet {iso.TABLE}", f"delete table inet {iso.TABLE}",
                                     f"table inet {iso.TABLE} {{"]
    assert re.findall(r'comment "([^"]*)"', text) == [c for c, _ in iso.expected_rules([ORIGIN, ORIGIN6])]
    assert f"ip6 daddr {ORIGIN6} counter reject with icmpx admin-prohibited" in text


def test_the_exact_chain_alongside_the_release_fence_is_accepted():
    assert iso.counters(ruleset(GOOD), [ORIGIN]) == {ORIGIN: 0, "ipv6": 0}


NAT_LATE = ({"family": "ip", "table": "nat", "name": "out", "type": "nat", "hook": "output", "prio": 100},
            [[{"dnat": {"addr": ORIGIN}}]])
MANGLE_LATE = ({"family": "inet", "table": "m", "name": "out", "type": "filter", "hook": "output", "prio": 10},
               [[{"mangle": {"key": {"payload": {"protocol": "ip", "field": "daddr"}}, "value": ORIGIN}}]])
QUEUE_EARLY = ({"family": "inet", "table": "q", "name": "out", "type": "filter", "hook": "output", "prio": -10},
               [[{"queue": {"num": 0}}]])


@pytest.mark.parametrize("document", [
    ruleset([origin_rule(extra=[{"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                                           "right": 9999}}]), ipv6_rule()]),       # an extra match condition
    ruleset([{"expr": [{"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "daddr"}},
                                  "right": ORIGIN}}, {"accept": None}]}, *GOOD]),   # makes the reject unreachable
    ruleset([origin_rule(), ipv6_rule(oif=False)]),                                 # IPv6 rule, different expression
    ruleset([origin_rule(), {**origin_rule("203.0.113.99"), "comment": iso.IPV6_COMMENT}]),   # misleading comment
    ruleset([{**origin_rule(), "comment": "production origin 2"}, ipv6_rule()]),    # comment for another rule
    ruleset([origin_rule(reject={"reject": {"type": "tcp reset"}}), ipv6_rule()]),  # another reject
    ruleset([{"expr": [e for e in origin_rule()["expr"] if "counter" not in e], "comment": iso.comment(1)},
             ipv6_rule()]),                                                         # no counter
    ruleset([origin_rule("203.0.113.99"), ipv6_rule()]),                            # not the inventory's address
    ruleset([origin_rule()]),                                                       # no IPv6 refusal
    ruleset([*GOOD, origin_rule("203.0.113.99", 2)]),                               # an extra rule
    ruleset(GOOD, prio=10),                                                         # after the standard priority
    ruleset(GOOD, policy="drop"),
    ruleset(GOOD, others=[NAT_LATE]),                                               # dnat after the check
    ruleset(GOOD, others=[MANGLE_LATE]),                                            # daddr rewritten after the check
    ruleset(GOOD, others=[QUEUE_EARLY]),                                            # userspace before the check
], ids=["extra-match", "unreachable", "ipv6-expression", "misleading-ipv6-comment", "misleading-origin-comment",
        "other-reject", "no-counter", "other-address", "no-ipv6", "extra-rule", "late-priority", "drop-policy",
        "late-dnat", "late-daddr-mangle", "early-queue"])
def test_anything_but_the_exact_effective_isolation_is_refused(document):
    with pytest.raises(iso.NotIsolated):
        iso.counters(document, [ORIGIN])


def test_an_address_rewrite_before_the_check_is_accepted():
    early_nat = ({"family": "ip", "table": "nat", "name": "out", "type": "nat", "hook": "output", "prio": -100},
                 [[{"dnat": {"addr": "198.51.100.1"}}]])
    assert iso.counters(ruleset(GOOD, others=[early_nat]), [ORIGIN])


def _proc(tmp_path, interfaces=None, if_inet6=""):
    for name, value in (interfaces or {"all": "1", "default": "1", "lo": "1", "eth0": "1"}).items():
        path = tmp_path / "sys/net/ipv6/conf" / name
        path.mkdir(parents=True)
        (path / "disable_ipv6").write_text(value + "\n")
    (tmp_path / "net").mkdir(parents=True)
    (tmp_path / "net/if_inet6").write_text(if_inet6)
    return str(tmp_path)


def test_ipv6_is_checked_on_every_interface_and_any_address_refuses(tmp_path):
    assert iso.ipv6_disabled(_proc(tmp_path / "a"))
    assert not iso.ipv6_disabled(_proc(tmp_path / "b", {"all": "1", "default": "1", "eth1": "0"}))
    assert not iso.ipv6_disabled(_proc(tmp_path / "c", if_inet6="00000000000000000000000000000001 01 80 10 80 lo\n"))


def test_no_procedure_records_the_raw_ruleset_or_keeps_the_user_data_placeholder():
    for doc in ("deploy/release/STAGING_REHEARSAL.md", "deploy/staging/digitalocean/README.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "nft list ruleset | head" not in text and "nft list table inet staging_isolation" not in text
        assert "PRODUCTION_ORIGIN" not in text and "grep -oE 'ip daddr" not in text
    assert "PRODUCTION_ORIGIN" not in (KIT / "cloud-init.yaml").read_text()


class FakeNet:
    """A fake ruleset and network: refused IPv4 ports raise the counter, as the kernel's reject rule would."""
    def __init__(self, outcomes=None, control="connected", unrelated_raises=False, ipv6="Network is unreachable",
                 rules=None):
        self.packets, self.outcomes, self.control = 0, outcomes or {}, control
        self.unrelated_raises, self.ipv6, self.rules = unrelated_raises, ipv6, rules

    def run(self, *args, **kwargs):
        net = self

        class Out:
            returncode = 0
            stdout = json.dumps(ruleset(net.rules or [origin_rule(packets=net.packets), ipv6_rule()]))
        return Out()

    def connect(self, address, port):
        if address == ORIGIN:
            outcome, counted = self.outcomes.get(port, ("No route to host", True))
            self.packets += counted
            return outcome
        if ":" in address:
            return self.ipv6
        if (address, port) == iso.UNRELATED_FAILURE:
            self.packets += self.unrelated_raises
            return "timeout"
        return self.control


def _probe(net, tmp_path, proc=None):
    lines = []
    ok = iso.probe(lambda: [ORIGIN], net.run, net.connect, proc=proc or _proc(tmp_path / "p"), out=lines.append)
    assert not any(ORIGIN in line for line in lines)        # evidence never names the address
    return ok, lines


def test_probe_proves_isolation_only_when_each_refusal_raises_the_origin_counter(tmp_path):
    ok, lines = _probe(FakeNet(), tmp_path)
    assert ok and sum("refused by isolation" in line for line in lines) == len(iso.PORTS)


def test_probe_runs_the_full_check_first_and_stops_on_a_wrong_ruleset(tmp_path):
    with pytest.raises(iso.NotIsolated):
        _probe(FakeNet(rules=[origin_rule()]), tmp_path)
    with pytest.raises(iso.NotIsolated, match="IPv6"):
        _probe(FakeNet(), tmp_path, _proc(tmp_path / "q", {"all": "0"}))


@pytest.mark.parametrize("net,needle", [
    (FakeNet({5432: ("Connection timed out", False)}), "port 5432: UNEXPLAINED"),
    (FakeNet({443: ("connected", False)}), "port 443: REACHABLE"),
    (FakeNet(unrelated_raises=True), "negative control"),
    (FakeNet(control="timeout"), "positive control"),
    (FakeNet(ipv6="connected"), "IPv6 control"),
], ids=["unrelated-failure", "reachable", "misattributed-control", "general-outage", "ipv6-reachable"])
def test_probe_fails_on_every_unexplained_or_reachable_case(net, needle, tmp_path):
    ok, lines = _probe(net, tmp_path)
    assert not ok and any(needle in line for line in lines)


def test_units_gate_every_start_on_deadline_isolation_and_providers():
    guards = (KIT / "units/10-staging-guards.conf").read_text()
    pre = re.findall(r"^ExecStartPre=\+/usr/bin/python3 -I /usr/local/lib/kalillac-staging/(\S+ \S+)$", guards, re.M)
    assert pre == ["staging_deadline.py admit", "staging_isolation.py check", "provider_gate.py startcheck"]
    tunnel = (KIT / "units/cloudflared-staging.service").read_text()
    assert re.findall(r"kalillac-staging/(\S+ \S+)$", tunnel, re.M) == ["staging_deadline.py admit",
                                                                         "staging_isolation.py check"]
    assert "LoadCredential=tunnel-token:/etc/cloudflared/tunnel-token" in tunnel
    assert "--token-file %d/tunnel-token" in tunnel and not re.search(r"--token\s", tunnel)
    service = " ".join(line for line in (KIT / "units/staging-isolation.service").read_text().splitlines()
                       if not line.startswith("#"))
    assert "ExecStop" not in service and "flush" not in service


def test_cloud_init_keeps_ipv6_and_forwarding_off_and_never_flushes_the_ruleset():
    text = (KIT / "cloud-init.yaml").read_text()
    assert "flush ruleset" not in text and "[systemctl, mask, nftables.service]" in text
    assert "net.ipv6.conf.all.disable_ipv6 = 1" in text and "net.ipv6.conf.default.disable_ipv6 = 1" in text
    for line in ("AllowAgentForwarding no", "AllowTcpForwarding no", "AllowStreamLocalForwarding no"):
        assert line in text
    assert "ssh -a -o ForwardAgent=no -o IdentitiesOnly=yes -o IdentityAgent=none" in \
        (KIT / "README.md").read_text(encoding="utf-8")


# ============================================================================== SG-3 billable providers and the tooling
KEYS = {"OPENAI_API_KEY": "sk-test", "BRAVE_API_KEY": "b", "TAVILY_API_KEY": "tvly-x"}
C1 = {**{name: "true" for name in gate.REQUIRED_ON}, **{n: str(v) for n, v in gate.APPROVED_MAX.items()},
      **{n: str(v) for n, v in gate.APPROVED_MIN_PRICE.items()}}
N1 = {"KALILLAC_DB_ENABLED": "true"}        # the dormant launch release: no safeguards


def test_a_start_without_provider_keys_is_not_billable_and_proceeds():
    assert gate.startcheck(N1).startswith("PROVIDERS_NOT_ATTACHED")
    assert gate.startcheck({**N1, "OPENAI_API_KEY": "  "}).startswith("PROVIDERS_NOT_ATTACHED")


@pytest.mark.parametrize("environ,match", [
    ({**N1, **KEYS}, "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED is not on"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD": "0.51"}, "above the approved 0.50"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_MONTH_OPENAI_LIMIT_USD": "1"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD": "0.21"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_PRICE_OPENAI_OUTPUT_USD_PER_MTOK": "0.10"}, "below the approved price"),
    ({**{k: v for k, v in C1.items() if k != "KALILLAC_FINANCE_DAY_BRAVE_LIMIT_USD"}, **KEYS}, "missing"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_TAVILY_LIMIT_USD": "NaN"}, "not a finite"),
])
def test_a_start_with_a_provider_key_and_no_approved_safeguards_is_refused(environ, match):
    with pytest.raises(gate.Refused, match=match):
        gate.startcheck(environ)


class FakeSystem:
    def __init__(self, tmp_path, environ, cgroup_unit=gate.UNIT, pids=("4242", "4242"), env_files=""):
        self.proc, self.pids, self.calls, self.env_files = tmp_path / "proc", list(pids), [], env_files
        for pid in set(pids):
            (self.proc / pid).mkdir(parents=True, exist_ok=True)
            (self.proc / pid / "cgroup").write_bytes(f"0::/system.slice/{cgroup_unit}\n".encode())
            (self.proc / pid / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in environ.items()))
        self.base, self.state = tmp_path / "systemd", str(tmp_path / "gate.pid")
        (self.base / (gate.UNIT + ".d")).mkdir(parents=True)

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        system = self

        class Out:
            stdout = ""
        if argv[1] == "show" and "EnvironmentFiles" in argv:
            Out.stdout = f"EnvironmentFiles={system.env_files}\n"
        elif argv[1] == "show":
            Out.stdout = f"LoadState=loaded\nActiveState=active\nMainPID={system.pids.pop(0)}\n"
        return Out()

    def attach(self):
        return gate.attach(run=self.run, proc=str(self.proc), base=str(self.base), state=self.state,
                           check_keys=lambda path: None)

    def verify(self):
        return gate.verify(run=self.run, proc=str(self.proc), state=self.state)


def test_attach_refuses_while_the_running_process_is_n1_and_attaches_nothing(tmp_path):
    system = FakeSystem(tmp_path, N1)
    with pytest.raises(gate.Refused, match="not on"):
        system.attach()
    assert not Path(gate.dropin_path(base=str(system.base))).exists()


def test_attach_then_verify_proves_the_restart_and_the_ceilings(tmp_path):
    system = FakeSystem(tmp_path, C1)
    assert system.attach().startswith("PROVIDER_KEYS_ATTACHED_PENDING_RESTART")
    assert f"EnvironmentFile={gate.KEYS_FILE}" in Path(gate.dropin_path(base=str(system.base))).read_text()
    assert Path(system.state).read_text().strip() == "4242" and ["systemctl", "daemon-reload"] in system.calls
    restarted = FakeSystem(tmp_path / "after", {**C1, **KEYS}, pids=("5151", "5151"))
    restarted.state = system.state
    assert restarted.verify().startswith("PROVIDERS_ENABLED_UNDER_SAFEGUARDS")


@pytest.mark.parametrize("environ,pid,match", [({**C1, **KEYS}, "4242", "no restart happened"),
                                               (C1, "5151", "holds no provider key"),
                                               ({**N1, **KEYS}, "5151", "not on")])
def test_verify_refuses_without_a_restart_keys_or_ceilings(tmp_path, environ, pid, match):
    Path(tmp_path / "gate.pid").write_text("4242\n")
    system = FakeSystem(tmp_path / "s", environ, pids=(pid, pid))
    system.state = str(tmp_path / "gate.pid")
    with pytest.raises(gate.Refused, match=match):
        system.verify()


@pytest.mark.parametrize("cgroup_unit,pids,match", [("other.service", ("4242", "4242"), "does not belong"),
                                                    (gate.UNIT, ("4242", "4243"), "restarted while")])
def test_attach_reads_only_the_units_own_unchanged_process(tmp_path, cgroup_unit, pids, match):
    with pytest.raises(gate.Refused, match=match):
        FakeSystem(tmp_path, C1, cgroup_unit, pids).attach()


def test_detach_proves_the_next_start_names_no_key_file(tmp_path):
    system = FakeSystem(tmp_path, C1)
    system.attach()
    assert gate.detach(run=system.run, base=str(system.base)).startswith("PROVIDER_KEYS_DETACHED")
    assert not Path(gate.dropin_path(base=str(system.base))).exists()
    stale = FakeSystem(tmp_path / "stale", C1, env_files=f"{gate.KEYS_FILE} (ignore_errors=no)")
    with pytest.raises(gate.Refused, match="still names"):
        gate.detach(run=stale.run, base=str(stale.base))


def test_after_detach_a_rollback_to_n1_starts_without_keys_and_without_detach_it_is_refused():
    assert gate.startcheck(N1).startswith("PROVIDERS_NOT_ATTACHED")                 # detached
    with pytest.raises(gate.Refused):
        gate.startcheck({**N1, **KEYS})                                              # forgotten: refused, not billed


@linux_only
@pytest.mark.parametrize("content,ok", [("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\nTAVILY_API_KEY=c\n", True),
                                        ("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\n", False),
                                        ("OPENAI_API_KEY=a\nBRAVE_API_KEY=b\nTAVILY_API_KEY=c\nKALILLAC_X=1\n", False)])
def test_the_key_file_holds_exactly_the_names_the_staging_profile_allows(tmp_path, content, ok):
    path = tmp_path / "keys.env"
    path.write_text(content)
    os.chmod(path, 0o600)
    if ok:
        gate.keys_file_ok(str(path), owner=os.getuid())
    else:
        with pytest.raises(gate.Refused, match="exactly"):
            gate.keys_file_ok(str(path), owner=os.getuid())


def _profile(path):
    return dict(line.split("=", 1) for line in Path(path).read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#"))


STAGING_PROFILE = KIT / "profiles/C1-staging-providers.env.template"
C1_PROFILE = RELEASE / "profiles/C1-commercial.env.template"


def test_the_staging_profile_is_c1_with_only_the_three_keys_allowed_to_change():
    staging, c1 = _profile(STAGING_PROFILE), _profile(C1_PROFILE)
    assert staging.pop("PROFILE_CHANGES").split() == list(gate.PROVIDER_KEYS)
    assert staging.pop("PROFILE_TITLE") != c1.pop("PROFILE_TITLE")
    c1.pop("PROFILE_CHANGES")
    assert staging == c1


def test_no_production_profile_lets_a_provider_key_change():
    for template in (RELEASE / "profiles").glob("*.env.template"):
        assert not set(_profile(template).get("PROFILE_CHANGES", "").split()) & set(gate.PROVIDER_KEYS), template


def test_the_tooling_admits_attaching_keys_only_through_the_staging_profile():
    envcheck = _load(RELEASE / "envcheck.py", "envcheck")
    running = {**C1, "KALILLAC_DB_ENABLED": "true"}
    next_start = {**running, **KEYS}
    with pytest.raises(envcheck.Refuse, match="pending change"):        # C1's own changes: refused (the defect)
        envcheck.compare(next_start, running, set(), set(_profile(C1_PROFILE)["PROFILE_CHANGES"].split()))
    assert envcheck.compare(next_start, running, set(), set(_profile(STAGING_PROFILE)["PROFILE_CHANGES"].split())) == []


@pytest.mark.skipif(BASH is None, reason="bash")
def test_the_staging_profile_parses_with_the_tooling_s_own_parser(tmp_path):
    path = tmp_path / "C1-staging-providers.env"
    path.write_bytes(STAGING_PROFILE.read_bytes().replace(b"<40-hex RELEASE_COMMIT of N1>", b"a" * 40))
    script = 'source "$1"; read_profile "$2"; echo "OK $PROFILE_NAME $PROFILE_CHANGES"'
    done = subprocess.run([BASH, "-c", script, "x", (RELEASE / "lib.sh").as_posix(), path.as_posix()],
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "OK C1 OPENAI_API_KEY BRAVE_API_KEY TAVILY_API_KEY", done.stderr


def test_the_global_ceiling_is_the_approved_fifty_cents():
    assert gate.GLOBAL_CEILING == td.AI_CAP == max(gate.APPROVED_MAX.values())


# ========================================================================================== SG-4 deadline and teardown
NOW = 1796636000.0        # 2026-12-07T09:33:20Z


def test_no_service_starts_after_the_authorized_expiry():
    assert sd.admit(NOW + 3600, NOW).startswith("DEADLINE_ADMITTED")
    with pytest.raises(sd.Refused, match="window has ended"):
        sd.admit(NOW, NOW)


class FakeUnits:
    def __init__(self, after_stop):
        self.after_stop, self.calls = after_stop, []

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        units = self

        class Out:
            stdout = ""
        if argv[1] == "show":
            active, pid = units.after_stop[argv[2]]
            Out.stdout = f"ActiveState={active}\nMainPID={pid}\n"
        return Out()


def test_containment_is_reported_only_after_each_service_is_verified_down():
    stopped = FakeUnits({u: ("inactive", "0") for u in sd.UNITS})
    assert sd.enforce(NOW, NOW, stopped.run).startswith("DEADLINE_CONTAINED")
    assert stopped.calls[0] == ["systemctl", "stop", *sd.UNITS]
    stuck = FakeUnits({sd.UNITS[0]: ("inactive", "0"), sd.UNITS[1]: ("deactivating", "777")})
    with pytest.raises(sd.Refused, match="still running after the stop: kalillac-rehearsal-app.service"):
        sd.enforce(NOW, NOW, stuck.run)
    early = FakeUnits({})
    assert sd.enforce(NOW + 60, NOW, early.run) == "DEADLINE_NOT_REACHED" and early.calls == []


@linux_only
@pytest.mark.parametrize("content,match", [("", "whole number"), ("12abc", "whole number"),
                                           ("1000", "impossible"), (str(int(NOW) + 97 * 3600), "impossible")])
def test_an_implausible_deadline_is_refused(tmp_path, content, match):
    path = tmp_path / "deadline"
    path.write_text(content)
    with pytest.raises(sd.Refused, match=match):
        sd.read_deadline(str(path), NOW, owner=os.getuid())


def test_the_deadline_timer_and_cloud_init_never_destroy_and_write_the_deadline_once():
    text = (KIT / "cloud-init.yaml").read_text()
    assert "[ -e /etc/staging-deadline ] ||" in text and "staging-deadline.timer" not in text.split("runcmd:")[1]
    assert "staging_deadline.py enforce" in (KIT / "units/staging-deadline.service").read_text()
    for path in [KIT / "cloud-init.yaml", *KIT.glob("units/*"), KIT / "staging_deadline.py"]:
        assert not re.search(r"doctl|api\.digitalocean\.com|DIGITALOCEAN_TOKEN", path.read_text()), path


CREATED = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 12, tzinfo=timezone.utc)
EMPTY = {"billable": {kind: [] for kind in td.BILLABLE}, "free": {kind: [] for kind in td.FREE}}


def record(**changes):
    base = {"droplet_id": "123", "created": "2026-12-07T09:00:00Z", "destroyed": "2026-12-10T08:00:00Z",
            "droplet_lookup": "not_found", "production_droplet_unchanged": True, "invoice_usd": None, **EMPTY}
    return {**base, **changes}


def test_schedule_fits_the_budget_and_says_destruction_is_manual():
    lines = td.schedule(CREATED, CREATED + timedelta(hours=10))
    assert "planned destroy 2026-12-10T09:00Z" in lines[1] and "hard deadline 2026-12-11T09:00Z" in lines[2]
    assert "worst case $3.93 of $5.00" in lines[3] and "manual" in lines[4]
    assert "PAST THE DEADLINE" in td.schedule(CREATED, CREATED + timedelta(hours=97))[2]


def test_the_notification_is_a_calendar_file_with_alarms_off_the_server():
    ics = td.notify(CREATED, "987654")
    assert ics.count("BEGIN:VEVENT") == 2 and ics.count("BEGIN:VALARM") == 4
    assert "DTSTART:20261210T090000Z" in ics and "DTSTART:20261211T050000Z" in ics
    assert "987654" in ics and "(manual)" in ics and ics.endswith("END:VCALENDAR\r\n")


def test_verified_teardown():
    assert td.verify(record(), LATER).startswith("TEARDOWN_VERIFIED droplet 123")


@pytest.mark.parametrize("changes,match", [
    ({"droplet_lookup": "off"}, "only 'not_found' is destruction"),
    ({"billable": {**EMPTY["billable"], "snapshots": ["s1"]}}, "1 snapshots remain and bill"),
    ({"free": {**EMPTY["free"], "vpcs": ["v"]}}, "vpcs remain"),
    ({"production_droplet_unchanged": None}, "production's droplet"),
    ({"destroyed": "2026-12-11T09:01:00Z"}, "after the 96-hour deadline"),
    ({"invoice_usd": 5.01}, "above the \\$5.00 budget"),
    # impossible timestamps
    ({"destroyed": "2026-12-07T08:00:00Z"}, "not after created"),
    ({"destroyed": "2026-12-20T08:00:00Z"}, "impossible"),
    ({"created": "2025-12-07T09:00:00Z"}, "impossible"),
    ({"created": "2026-12-07T09:00:00"}, "ending in Z"),
    ({"created": "2026-13-07T09:00:00Z"}, "not a valid"),
    # malformed inventories
    ({"billable": {k: [] for k in td.BILLABLE if k != "reserved_ips"}}, "billable must list exactly"),
    ({"billable": {**EMPTY["billable"], "kubernetes": []}}, "billable must list exactly"),
    ({"billable": ["droplets"]}, "billable must list exactly"),
    ({"billable": {**EMPTY["billable"], "volumes": [7]}}, "must be a list"),
    ({"free": {**EMPTY["free"], "vpcs": "none"}}, "must be a list"),
    ({"droplet_id": "staging-1"}, "numeric ID"),
    ({"invoice_usd": True}, "non-negative amount"),
    ({"invoice_usd": -1}, "non-negative amount"),
    ({"extra": 1}, "exactly"),
])
def test_leftovers_impossible_times_and_malformed_records_are_not_teardown(changes, match):
    with pytest.raises(td.Refused, match=match):
        td.verify(record(**changes), LATER)


def test_a_record_missing_a_key_is_refused():
    broken = record()
    del broken["free"]
    with pytest.raises(td.Refused, match="exactly"):
        td.verify(broken, LATER)
