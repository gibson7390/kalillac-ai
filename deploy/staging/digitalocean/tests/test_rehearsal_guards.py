"""Regression tests and negative controls for the staging rehearsal's guards (Codex FAIL, 2026-12-06):
the credential installer, production isolation, the billable-provider gate and the teardown control.
Synthetic only: no nft, systemd, network, provider or credential is touched. The installer's filesystem tests need
Linux (directory descriptors); they run in deploy-tooling-verification."""
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).resolve().parents[1]
ROOT = KIT.parents[2]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, KIT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ic = _load("install_credential")
iso = _load("staging_isolation")
gate = _load("provider_gate")
td = _load("teardown_check")

linux_only = pytest.mark.skipif(os.open not in os.supports_dir_fd or not hasattr(os, "getuid"),
                                reason="directory descriptors (Linux)")
ACCESS_ID, ACCESS_SECRET = "0123456789abcdef0123456789abcdef.access", "ab" * 32


def answers(*values):
    queue = list(values)
    return lambda prompt: queue.pop(0)


# ------------------------------------------------------------------------------------------- credential installer
def test_access_credential_accepts_cloudflare_format_and_satisfies_both_consumers():
    text, _ = ic.content_for("edge-access", answers(ACCESS_ID, ACCESS_SECRET))
    lines = text.splitlines()
    assert lines == [f"CF-Access-Client-Id: {ACCESS_ID}", f"CF-Access-Client-Secret: {ACCESS_SECRET}"]
    sys.path.insert(0, str(ROOT / "deploy" / "release"))
    try:
        rs = _load_release("recovery_staging")
    finally:
        sys.path.pop(0)
    assert rs.ACCESS_ID.fullmatch(lines[0]) and rs.ACCESS_SECRET.fullmatch(lines[1])
    lib = (ROOT / "deploy/release/lib.sh").read_text()
    for pattern in re.findall(r"grep -cxE '([^']+)'", lib[lib.index("EDGE_ACCESS_CREDENTIAL $file must be owned"):lib.index("must hold exactly the lines CF-Access")]):
        assert sum(bool(re.fullmatch(pattern, line)) for line in lines) == 1


def _load_release(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "deploy/release" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("client_id", [
    "0123456789ABCDEF0123456789ABCDEF.access",        # not Cloudflare's lowercase hex
    "0123456789abcdef0123456789abcdef",               # no .access
    "0123456789abcdef.access",                        # too short
    "0123456789abcdef0123456789abcdef.access extra",  # a second word
    "CF-Access-Client-Id: 0123456789abcdef0123456789abcdef.access",   # the header pasted, not the id
])
def test_access_client_id_outside_the_format_is_refused(client_id):
    with pytest.raises(ic.Refused, match="Client ID"):
        ic.content_for("edge-access", answers(client_id, ACCESS_SECRET))


@pytest.mark.parametrize("kind,value", [("stripe-key", "sk_" + "live_abcdefgh12345678"), ("stripe-key", "rk_" + "live_abcdefgh1"),
                                        ("tunnel-token", "x" * 120), ("stripe-webhook", "whsec_short")])
def test_wrong_kind_of_value_is_refused(kind, value):
    with pytest.raises(ic.Refused):
        ic.content_for(kind, answers(value))


@pytest.mark.parametrize("values,match", [(["10.0.0.5", ""], "public"), (["198.51.100.7", ""], "public"),
                                          (["203.0.113.300", ""], "IP address"), ([""], "no address"),
                                          (["8.8.8.8", "8.8.8.8", ""], "already")])
def test_production_origin_inventory_input_is_validated(values, match):
    with pytest.raises(ic.Refused, match=match):
        ic.content_for("production-origins", answers(*values))


def test_production_origin_inventory_is_one_address_per_line():
    text, shown = ic.content_for("production-origins", answers("8.8.8.8", "2001:4860:4860::8888", ""))
    assert text == "8.8.8.8\n2001:4860:4860::8888\n" and shown == "2 address(es)"


@pytest.fixture
def tree(tmp_path):
    os.chmod(tmp_path, 0o755)
    (tmp_path / "etc").mkdir(mode=0o755)
    return tmp_path


def _install(tree, dest, *values, kind="stripe-key"):
    return ic.install(kind, str(dest), answers(*values), owner=os.getuid(), group=os.getgid(), anchor=str(tree))


def _leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.startswith(ic.TEMP_PREFIX)]


@linux_only
def test_installs_a_root_only_file_at_the_exact_name(tree):
    dest = tree / "etc" / "stripe_secret_key"
    assert _install(tree, dest, "rk_test_abcdefgh12345678") == "24 characters"
    st = dest.lstat()
    assert dest.read_text() == "rk_test_abcdefgh12345678\n" and oct(st.st_mode & 0o777) == "0o600"
    assert st.st_nlink == 1 and _leftovers(tree / "etc") == []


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
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, "rk_test_abcdefgh12345678")
    if occupant == "file":
        assert dest.read_text() == "old\n"
    if occupant == "dangling-symlink":
        assert not target.exists()
    if occupant == "symlink-to-file":
        assert target.read_text() == "victim\n"
    if occupant == "directory":
        assert list(dest.iterdir()) == []
    assert _leftovers(tree / "etc") == []


@linux_only
def test_a_destination_that_appears_during_publication_is_not_replaced(tree, monkeypatch):
    dest = tree / "etc" / "key"
    real_link = os.link

    def racing_link(*args, **kwargs):
        dest.mkdir()                     # substituted between the check and the link
        return real_link(*args, **kwargs)
    monkeypatch.setattr(ic.os, "link", racing_link)
    with pytest.raises(ic.Refused, match="already exists"):
        _install(tree, dest, "rk_test_abcdefgh12345678")
    assert list(dest.iterdir()) == [] and _leftovers(tree / "etc") == []


@linux_only
def test_a_symlinked_parent_is_refused(tree):
    real = tree / "real"
    real.mkdir(mode=0o755)
    (tree / "etc" / "private").symlink_to(real)
    with pytest.raises(ic.Refused, match="symlink"):
        _install(tree, tree / "etc" / "private" / "key", "rk_test_abcdefgh12345678")
    assert list(real.iterdir()) == []


@linux_only
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_parent_others_can_write_is_refused(tree, mode):
    os.chmod(tree / "etc", mode)
    with pytest.raises(ic.Refused, match="only root can change"):
        _install(tree, tree / "etc" / "key", "rk_test_abcdefgh12345678")
    assert list((tree / "etc").iterdir()) == []


@linux_only
def test_a_parent_owned_by_someone_else_is_refused(tree):
    with pytest.raises(ic.Refused, match="only root can change"):
        ic.install("stripe-key", str(tree / "etc" / "key"), answers("rk_test_abcdefgh12345678"),
                   owner=os.getuid() + 1, group=os.getgid(), anchor=str(tree))


@linux_only
def test_interruption_at_the_prompt_writes_nothing(tree):
    def interrupted(prompt):
        raise ic.Interrupted(2)
    with pytest.raises(ic.Interrupted):
        ic.install("stripe-key", str(tree / "etc" / "key"), interrupted, owner=os.getuid(), group=os.getgid(),
                   anchor=str(tree))
    assert list((tree / "etc").iterdir()) == []


@linux_only
@pytest.mark.parametrize("stage", ["write", "link"])
def test_interruption_during_publication_leaves_no_temporary_file(tree, monkeypatch, stage):
    def interrupt(*args, **kwargs):
        raise ic.Interrupted(15)
    monkeypatch.setattr(ic.os, "fsync" if stage == "write" else "link", interrupt)
    with pytest.raises(ic.Interrupted):
        _install(tree, tree / "etc" / "key", "rk_test_abcdefgh12345678")
    assert list((tree / "etc").iterdir()) == []


def test_main_refuses_to_echo_a_value_and_never_takes_one_from_argv():
    source = (KIT / "install_credential.py").read_text()
    assert 'warnings.simplefilter("error", getpass.GetPassWarning)' in source
    assert "len(argv) != 3" in source and "input(" not in source


PROCEDURES = ["deploy/release/STAGING_REHEARSAL.md", "deploy/staging/README.md", "deploy/staging/digitalocean/README.md",
              "docs/STRIPE_TEST_MODE_SETUP.md", "deploy/staging/CLOUDFLARE-ACCESS.md"]


@pytest.mark.parametrize("doc", PROCEDURES)
def test_no_rehearsal_procedure_types_a_credential_into_an_echoing_terminal(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert "/dev/stdin" not in text and "install-credential.sh" not in text
    for found in re.finditer("cloudflared service install", text):     # only ever as a prohibition
        assert "never" in text[max(0, found.start() - 30):found.start()]


# -------------------------------------------------------------------------------------------- production isolation
ORIGIN, ORIGIN6 = "203.0.113.10", "2001:db8::10"     # documentation addresses, standing in for the inventory


def nft_document(rules, policy="accept"):
    items = [{"table": {"family": "inet", "name": iso.TABLE}},
             {"chain": {"family": "inet", "table": iso.TABLE, "name": "output", "type": "filter", "hook": "output",
                        "prio": 0, "policy": policy}}]
    for rule in rules:
        items.append({"rule": {"family": "inet", "table": iso.TABLE, "chain": "output", **rule}})
    return {"nftables": items}


def reject_rule(address, packets=0, comment="production origin 1"):
    return {"expr": [{"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "daddr"}},
                                "right": address}},
                     {"counter": {"packets": packets, "bytes": 0}},
                     {"reject": {"type": "icmpx", "expr": "admin-prohibited"}}], "comment": comment}


IPV6_RULE = {"expr": [{"match": {"op": "==", "left": {"meta": {"key": "nfproto"}}, "right": "ipv6"}},
                      {"counter": {"packets": 0, "bytes": 0}}, {"reject": {"type": "icmpx", "expr": "admin-prohibited"}}],
             "comment": iso.IPV6_COMMENT}


def test_render_replaces_only_its_own_table_and_never_flushes_the_release_fence():
    text = iso.render([ORIGIN, ORIGIN6])
    assert "flush" not in text and "kalillac" not in text
    assert text.splitlines()[:3] == [f"table inet {iso.TABLE}", f"delete table inet {iso.TABLE}",
                                     f"table inet {iso.TABLE} {{"]
    assert f"ip daddr {ORIGIN} counter reject" in text and f"ip6 daddr {ORIGIN6} counter reject" in text
    assert 'meta nfproto ipv6 oifname != "lo" counter reject' in text
    assert ORIGIN not in "".join(re.findall(r'comment "([^"]*)"', text))


def test_check_accepts_rules_that_enforce_every_inventory_address():
    assert iso.counters(nft_document([reject_rule(ORIGIN, 3), IPV6_RULE]), [ORIGIN]) == {ORIGIN: 3}


@pytest.mark.parametrize("rules,policy", [
    ([reject_rule("203.0.113.99"), IPV6_RULE], "accept"),       # a rule, but not for the inventory's address
    ([IPV6_RULE], "accept"),                                     # no production rule
    ([reject_rule(ORIGIN)], "accept"),                           # no IPv6 refusal
    ([{"expr": reject_rule(ORIGIN)["expr"][:2] + [{"accept": None}]}, IPV6_RULE], "accept"),   # counts, accepts
    ([reject_rule(ORIGIN), IPV6_RULE], "drop"),                  # not the chain this tool installs
])
def test_check_is_against_the_inventory_not_the_rule_under_test(rules, policy):
    with pytest.raises(iso.NotIsolated):
        iso.counters(nft_document(rules, policy), [ORIGIN])


def test_an_unloaded_table_refuses():
    class Out:
        returncode, stdout = 1, ""
    with pytest.raises(iso.NotIsolated, match="not loaded"):
        iso.nft_json(lambda *a, **k: Out())


def _proc(tmp_path, all_="1", default="1", if_inet6=""):
    for scope, value in (("all", all_), ("default", default)):
        path = tmp_path / "sys/net/ipv6/conf" / scope
        path.mkdir(parents=True)
        (path / "disable_ipv6").write_text(value + "\n")
    (tmp_path / "net").mkdir()
    (tmp_path / "net/if_inet6").write_text(if_inet6)
    return str(tmp_path)


def test_ipv6_must_be_disabled_with_no_global_address(tmp_path):
    assert iso.ipv6_disabled(_proc(tmp_path / "a"))
    assert not iso.ipv6_disabled(_proc(tmp_path / "b", all_="0"))
    assert not iso.ipv6_disabled(_proc(tmp_path / "c", default="0"))
    glob = "20010db8000000000000000000000010 02 40 00 80 eth0\n"
    assert not iso.ipv6_disabled(_proc(tmp_path / "d", if_inet6=glob))
    assert iso.ipv6_disabled(_proc(tmp_path / "e", if_inet6="00000000000000000000000000000001 01 80 10 80 lo\n"))


@linux_only
@pytest.mark.parametrize("content,mode,match", [("", 0o600, "empty"), ("10.0.0.1\n", 0o600, "non-public"),
                                                ("203.0.113.10\n", 0o644, "root-only"), ("nonsense\n", 0o600, "not an address")])
def test_the_inventory_must_be_a_valid_root_only_file(tmp_path, content, mode, match):
    path = tmp_path / "production-origins"
    path.write_text(content)
    os.chmod(path, mode)
    with pytest.raises(iso.NotIsolated, match=match):
        iso.read_inventory(str(path), owner=os.getuid())


class FakeNet:
    """A fake nft counter and network: refused ports raise the counter, as the kernel's reject rule would."""
    def __init__(self, outcomes, control="connected", unrelated_raises=False):
        self.packets, self.outcomes, self.control, self.unrelated_raises = 0, outcomes, control, unrelated_raises

    def run(self, *args, **kwargs):
        class Out:
            returncode = 0
            stdout = json.dumps(nft_document([reject_rule(ORIGIN, self.packets), IPV6_RULE]))
        return Out()

    def connect(self, address, port):
        if address == ORIGIN:
            outcome, counted = self.outcomes.get(port, ("No route to host", True))
            self.packets += counted
            return outcome
        if (address, port) == iso.UNRELATED_FAILURE:
            self.packets += self.unrelated_raises
            return "timeout"
        return self.control


def _probe(net):
    lines = []
    ok = iso.probe([ORIGIN], net.run, net.connect, out=lines.append)
    assert not any(ORIGIN in line for line in lines)        # evidence never names the address
    return ok, lines


def test_probe_proves_isolation_only_when_each_refusal_raises_the_origin_counter():
    ok, lines = _probe(FakeNet({}))
    assert ok and sum("refused by isolation" in line for line in lines) == len(iso.PORTS)


def test_probe_does_not_count_an_unrelated_failure_as_isolation():
    ok, lines = _probe(FakeNet({5432: ("Connection timed out", False)}))
    assert not ok and any("port 5432: UNEXPLAINED" in line for line in lines)


def test_probe_reports_a_reachable_origin():
    ok, lines = _probe(FakeNet({443: ("connected", False)}))
    assert not ok and any("port 443: REACHABLE" in line for line in lines)


def test_negative_control_fails_if_an_unrelated_address_moves_the_isolation_counter():
    ok, lines = _probe(FakeNet({}, unrelated_raises=True))
    assert not ok and any("negative control" in line and "FAILED" in line for line in lines)


def test_positive_control_fails_when_the_server_reaches_nothing():
    ok, lines = _probe(FakeNet({}, control="timeout"))
    assert not ok and any("positive control" in line and "FAILED" in line for line in lines)


def test_units_make_isolation_a_start_prerequisite_and_read_the_tunnel_token_from_a_file():
    guards = (KIT / "units/10-staging-guards.conf").read_text()
    assert "Requires=staging-isolation.service" in guards
    assert "ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/kalillac-staging/staging_isolation.py check" in guards
    assert "ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/kalillac-staging/provider_gate.py startcheck" in guards
    tunnel = (KIT / "units/cloudflared-staging.service").read_text()
    assert "LoadCredential=tunnel-token:/etc/cloudflared/tunnel-token" in tunnel
    assert "--token-file %d/tunnel-token" in tunnel and "staging_isolation.py check" in tunnel
    assert not re.search(r"--token\s", tunnel) and "TUNNEL_TOKEN" not in tunnel
    service = " ".join(line for line in (KIT / "units/staging-isolation.service").read_text().splitlines()
                       if not line.startswith("#"))      # directives only
    assert "ExecStop" not in service and "flush" not in service


def test_cloud_init_keeps_ipv6_and_forwarding_off_and_never_flushes_the_ruleset():
    text = (KIT / "cloud-init.yaml").read_text()
    assert "flush ruleset" not in text and "<PRODUCTION_ORIGIN_IPV4>" not in text
    assert "[systemctl, mask, nftables.service]" in text
    assert "net.ipv6.conf.all.disable_ipv6 = 1" in text and "net.ipv6.conf.default.disable_ipv6 = 1" in text
    for line in ("AllowAgentForwarding no", "AllowTcpForwarding no", "AllowStreamLocalForwarding no"):
        assert line in text
    readme = (KIT / "README.md").read_text(encoding="utf-8")
    assert "ssh -a -o ForwardAgent=no -o IdentitiesOnly=yes -o IdentityAgent=none" in readme
    assert "grep -oE 'ip daddr" not in readme       # never derives the expectation from the rule under test


# --------------------------------------------------------------------------------------- billable-provider gate
KEYS = {"OPENAI_API_KEY": "sk-test", "BRAVE_API_KEY": "b", "TAVILY_API_KEY": "tvly-x"}
C1 = {**{name: "true" for name in gate.REQUIRED_ON}, **{n: str(v) for n, v in gate.APPROVED_MAX.items()},
      **{n: str(v) for n, v in gate.APPROVED_MIN_PRICE.items()}}
N1 = {"KALILLAC_DB_ENABLED": "true"}        # the dormant launch release: no safeguards


def test_a_start_without_provider_keys_is_not_billable_and_proceeds():
    assert gate.startcheck(N1).startswith("PROVIDERS_NOT_ATTACHED")
    assert gate.startcheck({**N1, "OPENAI_API_KEY": "  "}).startswith("PROVIDERS_NOT_ATTACHED")


@pytest.mark.parametrize("environ,match", [
    ({**N1, **KEYS}, "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED is not on"),            # N1 or a rollback to it
    ({**C1, **KEYS, "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED": "false"}, "is not on"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD": "0.51"}, "above the approved 0.50"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_MONTH_OPENAI_LIMIT_USD": "1"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_ACCOUNT_DAY_PAID_LIMIT_USD": "0.21"}, "above the approved"),
    ({**C1, **KEYS, "KALILLAC_PRICE_OPENAI_OUTPUT_USD_PER_MTOK": "0.10"}, "below the approved price"),
    ({**{k: v for k, v in C1.items() if k != "KALILLAC_FINANCE_DAY_BRAVE_LIMIT_USD"}, **KEYS}, "missing"),
    ({**C1, **KEYS, "KALILLAC_FINANCE_DAY_TAVILY_LIMIT_USD": "NaN"}, "not a finite"),
    ({**C1, "TAVILY_API_KEY": "tvly-x", "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS": "no"}, "is not on"),
])
def test_a_start_with_a_provider_key_and_no_approved_safeguards_is_refused(environ, match):
    with pytest.raises(gate.Refused, match=match):
        gate.startcheck(environ)


def test_a_start_with_keys_under_the_approved_or_lower_ceilings_proceeds():
    assert gate.startcheck({**C1, **KEYS}).startswith("PROVIDERS_UNDER_SAFEGUARDS")
    assert gate.startcheck({**C1, **KEYS, "KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD": "0.30"})


class FakeSystem:
    def __init__(self, tmp_path, environ, cgroup_unit=gate.UNIT, pids=("4242", "4242")):
        self.proc, self.pids, self.calls = tmp_path / "proc", list(pids), []
        (self.proc / pids[0]).mkdir(parents=True)
        (self.proc / pids[0] / "cgroup").write_bytes(f"0::/system.slice/{cgroup_unit}\n".encode())
        (self.proc / pids[0] / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in environ.items()))
        self.base = tmp_path / "systemd"
        (self.base / (gate.UNIT + ".d")).mkdir(parents=True)

    def run(self, argv, **kwargs):
        self.calls.append(argv)

        class Out:
            stdout = f"LoadState=loaded\nActiveState=active\nMainPID={self.pids.pop(0) if argv[1] == 'show' else ''}\n"
        return Out()

    def enable(self):
        return gate.enable(run=self.run, proc=str(self.proc), base=str(self.base), check_keys=lambda path: None)


def test_enable_refuses_while_the_running_process_is_n1_and_attaches_nothing(tmp_path):
    system = FakeSystem(tmp_path, N1)
    with pytest.raises(gate.Refused, match="not on"):
        system.enable()
    assert not Path(gate.dropin_path(base=str(system.base))).exists()


def test_enable_attaches_keys_only_after_the_running_c1_process_shows_the_approved_ceilings(tmp_path):
    system = FakeSystem(tmp_path, C1)
    assert system.enable().startswith("PROVIDER_KEYS_ATTACHED_PENDING_RESTART")
    dropin = Path(gate.dropin_path(base=str(system.base))).read_text()
    assert f"EnvironmentFile={gate.KEYS_FILE}" in dropin and ["systemctl", "daemon-reload"] in system.calls


@pytest.mark.parametrize("cgroup_unit,pids,match", [("other.service", ("4242", "4242"), "does not belong"),
                                                    (gate.UNIT, ("4242", "4243"), "restarted while")])
def test_enable_reads_only_the_units_own_unchanged_process(tmp_path, cgroup_unit, pids, match):
    system = FakeSystem(tmp_path, C1, cgroup_unit, pids)
    with pytest.raises(gate.Refused, match=match):
        system.enable()


def test_a_rollback_below_c1_with_keys_attached_cannot_start():
    # After enable, the drop-in stays: a rollback that restores N1's settings starts with the keys and no safeguards.
    with pytest.raises(gate.Refused):
        gate.startcheck({**N1, **KEYS, "KALILLAC_REQUEST_BUDGET_ENABLED": "true"})


def test_the_global_ceiling_is_the_approved_fifty_cents():
    assert gate.GLOBAL_CEILING == gate.APPROVED_MAX["KALILLAC_FINANCE_DAY_GLOBAL_LIMIT_USD"] == \
        gate.APPROVED_MAX["KALILLAC_FINANCE_MONTH_GLOBAL_LIMIT_USD"] == td.AI_CAP
    assert max(gate.APPROVED_MAX.values()) == gate.GLOBAL_CEILING


# ----------------------------------------------------------------------------------------------- teardown control
from datetime import datetime, timedelta, timezone  # noqa: E402

CREATED = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
EMPTY = {"billable": {kind: [] for kind in td.BILLABLE}, "free": {kind: [] for kind in td.FREE}}


def record(**changes):
    base = {"droplet_id": "123", "created": "2026-12-07T09:00:00Z", "destroyed": "2026-12-10T08:00:00Z",
            "droplet_lookup": "not_found", "production_droplet_unchanged": True, "invoice_usd": None, **EMPTY}
    return {**base, **changes}


def test_schedule_fits_the_budget_and_names_both_destroy_times():
    lines = td.schedule(CREATED, CREATED + timedelta(hours=10))
    assert "planned destroy 2026-12-10T09:00Z" in lines[1] and "hard deadline 2026-12-11T09:00Z" in lines[2]
    assert "worst case $3.93 of $5.00" in lines[3]
    assert "PAST THE DEADLINE" in td.schedule(CREATED, CREATED + timedelta(hours=97))[2]


def test_verified_teardown():
    assert td.verify(record()).startswith("TEARDOWN_VERIFIED droplet 123")


@pytest.mark.parametrize("changes,match", [
    ({"droplet_lookup": "off"}, "only 'not_found' is destruction"),
    ({"droplet_lookup": "archived"}, "only 'not_found'"),
    ({"billable": {**EMPTY["billable"], "snapshots": ["s1"]}}, "1 snapshots remain and bill"),
    ({"billable": {k: [] for k in td.BILLABLE if k != "reserved_ips"}}, "reserved_ips was not checked"),
    ({"free": {**EMPTY["free"], "vpcs": ["v"]}}, "vpcs remain"),
    ({"production_droplet_unchanged": None}, "production's droplet"),
    ({"destroyed": "2026-12-11T09:01:00Z"}, "after the 96-hour deadline"),
    ({"invoice_usd": 5.01}, "above the \\$5.00 budget"),
])
def test_shutdown_alerts_or_leftovers_are_not_teardown(changes, match):
    with pytest.raises(td.Refused, match=match):
        td.verify(record(**changes))
