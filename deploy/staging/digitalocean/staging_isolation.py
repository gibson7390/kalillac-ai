#!/usr/bin/env python3
"""Production isolation for the temporary staging server: production's public origin is unreachable from it.

    staging_isolation.py load    install the isolation table from the protected inventory (staging-isolation.service)
    staging_isolation.py check   refuse (exit 2) unless the effective ruleset enforces the inventory; ExecStartPre of
                                 the application and of cloudflared-staging.service, so neither starts unisolated
    staging_isolation.py probe   the full check, then proof on the wire (README step C6), with controls

The expected addresses come from the protected inventory, /etc/staging-isolation/production-origins (root 0600,
written with install_credential.py production-origins from the operator's private record), never from the rule
under test. Nothing here prints an address or the ruleset: origins are numbered (origin#1), so the output may go
into the evidence as it is.

What `check` accepts, exactly:
* table `inet staging_isolation` holds one chain: a base chain, type filter, hook output, priority 0 (filter),
  policy accept; and that chain holds exactly the rules `render` writes, in that order, each expression complete
  and nothing more: per inventory address `<ip|ip6> daddr <address> counter reject with icmpx admin-prohibited`
  (comment "production origin <n>"), then `meta nfproto ipv6 oifname != "lo" counter reject ...`. A rule with an
  extra match (a port, an interface), a rule placed before them (which could accept or return first), a missing
  counter or a different reject, or a comment on a rule that does not do what it says, is refused;
* an allowlist for every other chain on a hook a locally sent packet meets (output, postrouting, egress; any table
  or family): a filter chain whose rules hold only reviewed statements (matches of reviewed fields against
  literals, counters, accept, drop, return, continue, reject, log, limit). Anything else, including an unknown
  statement or an iptables-nft compatibility target, is refused (see _ordering and safe_statement). The release
  tooling's traffic fence passes;
* IPv6 independently of nft: every interface's disable_ipv6 is 1 and no IPv6 address exists at all.

The table has no "kalillac" in its name: the release tooling reads such a table as its own traffic fence. `load`
replaces this table only, in one nft transaction, and never flushes the ruleset, so the release tooling's
independent traffic fence (deploy/release/lib.sh traffic_fence_on) survives every reload.
"""
import ipaddress
import json
import os
import socket
import stat
import subprocess
import sys

TABLE = "staging_isolation"
PRIORITY = 0
INVENTORY = "/etc/staging-isolation/production-origins"
PORTS = (22, 80, 443, 5432)
IPV6_COMMENT = "no ipv6 beyond loopback"
REJECT = {"reject": {"type": "icmpx", "expr": "admin-prohibited"}}
# A documentation address (RFC 5737): never routed and never in the inventory. Connecting to it fails for a reason
# that is not the isolation, so the probe must not count it as an isolation refusal.
UNRELATED_FAILURE = ("192.0.2.1", 443)
# A public IPv6 address that is not production's: with IPv6 refused, no connection to it may succeed.
IPV6_CONTROL = ("2606:4700:4700::1111", 443)
NFT = "/usr/sbin/nft"


class NotIsolated(Exception):
    pass


def read_inventory(path=INVENTORY, owner=0):
    """Production's addresses from the protected inventory; refuses an untrusted, empty or malformed file."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise NotIsolated("the production-origin inventory is missing or a link") from None
    with os.fdopen(fd) as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or stat.S_IMODE(st.st_mode) & 0o077:
            raise NotIsolated("the production-origin inventory is not a root-only file")
        lines = [line.strip() for line in handle.read(65536).splitlines()]
    addresses = []
    for line in lines:
        if not line or line.startswith("#"):
            continue
        try:
            address = ipaddress.ip_address(line)
        except ValueError:
            raise NotIsolated("the production-origin inventory holds a line that is not an address") from None
        if not address.is_global or str(address) in addresses:
            raise NotIsolated("the production-origin inventory holds a non-public or repeated address")
        addresses.append(str(address))
    if not addresses:
        raise NotIsolated("the production-origin inventory is empty")
    return addresses


def comment(index):
    return f"production origin {index}"


def _family(address):
    return "ip6" if ipaddress.ip_address(address).version == 6 else "ip"


def render(addresses):
    """The nft transaction: create-if-absent, delete and re-create this table only. No flush of the ruleset."""
    rules = [f'        {_family(a)} daddr {a} counter reject with icmpx admin-prohibited comment "{comment(i)}"'
             for i, a in enumerate(addresses, 1)]
    rules.append(f'        meta nfproto ipv6 oifname != "lo" counter reject with icmpx admin-prohibited '
                 f'comment "{IPV6_COMMENT}"')
    return "\n".join([f"table inet {TABLE}", f"delete table inet {TABLE}", f"table inet {TABLE} {{",
                      "    chain output {", "        type filter hook output priority filter; policy accept;",
                      *rules, "    }", "}", ""])


def expected_rules(addresses):
    """(comment, expressions) of every rule `render` writes, in order, as `nft -j` reports them."""
    rules = [(comment(i), [{"match": {"op": "==", "left": {"payload": {"protocol": _family(a), "field": "daddr"}},
                                      "right": a}}, {"counter": None}, REJECT])
             for i, a in enumerate(addresses, 1)]
    rules.append((IPV6_COMMENT, [{"match": {"op": "==", "left": {"meta": {"key": "nfproto"}}, "right": "ipv6"}},
                                 {"match": {"op": "!=", "left": {"meta": {"key": "oifname"}}, "right": "lo"}},
                                 {"counter": None}, REJECT]))
    return rules


def nft_json(run=subprocess.run):
    """The whole ruleset as nft's JSON, held in memory only (it is never printed: it holds the addresses)."""
    out = run([NFT, "-j", "list", "ruleset"], capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise NotIsolated("nft could not list the ruleset")
    return json.loads(out.stdout)


def _items(document, kind):
    return [item[kind] for item in document.get("nftables", []) if kind in item]


def _packets(expr):
    counter = expr.get("counter")
    if not isinstance(counter, dict) or not isinstance(counter.get("packets"), int) or set(expr) != {"counter"}:
        raise NotIsolated("an isolation rule's counter is not a plain counter")
    return counter["packets"]


def _same(actual, expected):
    """Exact expression equality, the counter's values aside; returns the counter's packets."""
    if len(actual) != len(expected):
        return None
    packets = None
    for got, want in zip(actual, expected):
        if want == {"counter": None}:
            if set(got) != {"counter"}:
                return None
            packets = _packets(got)
        elif got != want:
            return None
    return packets


def counters(document, addresses):
    """{address: packets, "ipv6": packets} from the exact isolation chain; refuses anything else."""
    tables = [t for t in _items(document, "table") if t.get("name") == TABLE]
    if len(tables) != 1 or tables[0].get("family") != "inet":
        raise NotIsolated(f"there is not exactly one table inet {TABLE}")
    chains = [c for c in _items(document, "chain") if c.get("table") == TABLE and c.get("family") == "inet"]
    if len(chains) != 1:
        raise NotIsolated("the isolation table must hold exactly one chain")
    chain = chains[0]
    if (chain.get("type"), chain.get("hook"), chain.get("prio"), chain.get("policy")) != \
            ("filter", "output", PRIORITY, "accept"):
        raise NotIsolated("the isolation chain is not the output filter base chain at priority 0, policy accept")
    rules = [r for r in _items(document, "rule") if r.get("table") == TABLE and r.get("family") == "inet"]
    if any(r.get("chain") != chain.get("name") for r in rules):
        raise NotIsolated("the isolation table holds a rule outside its chain")
    expected = expected_rules(addresses)
    if len(rules) != len(expected):
        raise NotIsolated("the isolation chain does not hold exactly the expected rules")
    result = {}
    for rule, (want_comment, want_expr), key in zip(rules, expected, [*addresses, "ipv6"]):
        packets = _same(rule.get("expr", []), want_expr)
        if packets is None or rule.get("comment") != want_comment:
            raise NotIsolated("an isolation rule is not exactly the expected rule (an extra match, a missing counter, "
                              "another verdict, or a comment that does not describe it)")
        result[key] = packets
    _ordering(document)
    return result


LATER_HOOKS = ("output", "postrouting", "egress")      # every hook a locally sent packet meets, from ours on
# The reviewed allowlist. Anything not listed here (a jump, goto or verdict map; a queue, dup, NAT, mangle, fwd,
# flow offload, tproxy, notrack, ct helper, set update; an iptables-nft "xt" compatibility target or match, whose
# behaviour nft cannot show; an unknown expression or field) is refused.
SAFE_OPS = ("==", "!=", "<", ">", "<=", ">=", "in")
SAFE_PAYLOAD = {("ip", "saddr"), ("ip", "daddr"), ("ip", "protocol"), ("ip6", "saddr"), ("ip6", "daddr"),
                ("ip6", "nexthdr"), ("tcp", "sport"), ("tcp", "dport"), ("udp", "sport"), ("udp", "dport"),
                ("icmp", "type"), ("icmpv6", "type")}
SAFE_META = ("skuid", "skgid", "oif", "oifname", "iif", "iifname", "nfproto", "l4proto", "protocol", "mark")
SAFE_CT = ("state", "direction", "status")
SAFE_VERDICTS = ("accept", "drop", "return", "continue")
SAFE_LIMIT = {"rate": int, "per": str, "burst": int, "rate_unit": str, "burst_unit": str, "inv": bool}


def _scalar(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def _safe_value(value):
    """A literal: a string or number, a set or list of literals, a range or a prefix. Never an expression."""
    if _scalar(value):
        return True
    if isinstance(value, list):
        return all(_safe_value(item) for item in value)
    if not isinstance(value, dict) or len(value) != 1:
        return False
    (kind, inner), = value.items()
    if kind == "set":
        return isinstance(inner, list) and all(_safe_value(item) for item in inner)
    if kind == "range":
        return isinstance(inner, list) and len(inner) == 2 and all(_scalar(item) for item in inner)
    if kind == "prefix":
        return (isinstance(inner, dict) and set(inner) == {"addr", "len"} and isinstance(inner["addr"], str)
                and _scalar(inner["len"]) and isinstance(inner["len"], int))
    return False


def _safe_left(value):
    if not isinstance(value, dict) or len(value) != 1:
        return False
    (kind, inner), = value.items()
    if not isinstance(inner, dict):
        return False
    if kind == "payload":
        return set(inner) == {"protocol", "field"} and (inner["protocol"], inner["field"]) in SAFE_PAYLOAD
    if kind == "meta":
        return set(inner) == {"key"} and inner["key"] in SAFE_META
    if kind == "ct":
        return set(inner) == {"key"} and inner["key"] in SAFE_CT
    return False


def safe_statement(statement):
    """True only for a reviewed filter statement: a match of a reviewed field against a literal, a counter, a
    verdict that ends or continues this chain, a reject, a log line (no userspace group) or a rate limit."""
    if not isinstance(statement, dict) or len(statement) != 1:
        return False
    (kind, inner), = statement.items()
    if kind == "match":
        return (isinstance(inner, dict) and set(inner) == {"op", "left", "right"} and inner["op"] in SAFE_OPS
                and _safe_left(inner["left"]) and _safe_value(inner["right"]))
    if kind == "counter":
        return inner is None or (isinstance(inner, dict) and set(inner) <= {"packets", "bytes"}
                                 and all(_scalar(v) and isinstance(v, int) for v in inner.values()))
    if kind in SAFE_VERDICTS:
        return inner is None
    if kind == "reject":
        return inner is None or (isinstance(inner, dict) and set(inner) <= {"type", "expr"}
                                 and all(isinstance(v, str) for v in inner.values()))
    if kind == "log":
        return (isinstance(inner, dict) and set(inner) <= {"prefix", "level"}
                and all(isinstance(v, str) for v in inner.values()))
    if kind == "limit":
        return (isinstance(inner, dict) and set(inner) <= set(SAFE_LIMIT)
                and all(type(v) is SAFE_LIMIT[k] for k, v in inner.items()))
    return False


def _ordering(document):
    """Fail closed by allowlist: every other chain, in any table or family, on a hook a locally sent packet meets
    (output, postrouting, egress) must be a filter chain whose every rule consists only of reviewed statements
    (safe_statement). An unknown statement, an opaque compatibility target, an unsupported action or another chain
    type (nat, route) is refused, so no unreviewed path, rewrite or queue can carry a packet past the isolation.
    The release tooling's traffic fence (match, counter, reject) passes."""
    for chain in _items(document, "chain"):
        if chain.get("table") == TABLE and chain.get("family") == "inet":
            continue
        if chain.get("hook") not in LATER_HOOKS:
            continue
        if chain.get("type") != "filter":
            raise NotIsolated("a chain that is not a filter chain sits on a hook every locally sent packet meets")
        for rule in _items(document, "rule"):
            if (rule.get("table"), rule.get("family"), rule.get("chain")) != \
                    (chain.get("table"), chain.get("family"), chain.get("name")):
                continue
            expressions = rule.get("expr", [])
            if not isinstance(expressions, list) or not all(safe_statement(e) for e in expressions):
                raise NotIsolated("a chain on a hook every locally sent packet meets holds a statement outside the "
                                  "reviewed filter allowlist: an unreviewed path, rewrite or queue could bypass "
                                  "the isolation")


def ipv6_disabled(proc="/proc"):
    """IPv6 off, independently of nft: every interface's disable_ipv6 is 1, and no IPv6 address exists."""
    conf = f"{proc}/sys/net/ipv6/conf"
    if os.path.isdir(conf):
        for name in sorted(os.listdir(conf)):
            path = f"{conf}/{name}/disable_ipv6"
            if not os.path.exists(path):
                return False
            with open(path) as handle:
                if handle.read().strip() != "1":
                    return False
    path = f"{proc}/net/if_inet6"
    if os.path.exists(path):
        with open(path) as handle:
            if any(line.strip() for line in handle):
                return False
    return True


def check(reader=read_inventory, run=subprocess.run, proc="/proc"):
    addresses = reader()
    counters(nft_json(run), addresses)
    if not ipv6_disabled(proc):
        raise NotIsolated("IPv6 is enabled on an interface, or an IPv6 address exists")
    return addresses


def load(inventory=INVENTORY, run=subprocess.run, owner=0):
    addresses = read_inventory(inventory, owner)
    out = run([NFT, "-f", "-"], input=render(addresses), capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise NotIsolated("nft refused the isolation table")
    return addresses


def attempt(address, port, timeout=5.0):
    """'connected', or the errno name of the failure."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError as error:
        return os.strerror(error.errno) if error.errno else type(error).__name__
    with sock:
        sock.settimeout(timeout)
        try:
            sock.connect((address, port))
            return "connected"
        except socket.timeout:
            return "timeout"
        except OSError as error:
            return os.strerror(error.errno) if error.errno else type(error).__name__


def classify(outcome, before, after):
    if outcome == "connected":
        return "REACHABLE"
    if after > before:
        return "refused by isolation"
    return "UNEXPLAINED"       # it failed, but not at the isolation rule: proves nothing


def probe(reader=read_inventory, run=subprocess.run, connect=attempt, control=("www.cloudflare.com", 443),
          proc="/proc", out=print):
    """The full check first (inventory, exact rules, ordering, IPv6), then the wire: each IPv4 origin and port must
    fail AND raise that origin's own counter; IPv6 must carry nothing; two controls must behave."""
    addresses = check(reader, run, proc)
    ok = True
    for index, address in enumerate(addresses, 1):
        for port in PORTS:
            if _family(address) == "ip6":
                outcome = connect(address, port)       # IPv6 is off: no counter can move, nothing may connect
                verdict = "REACHABLE" if outcome == "connected" else "refused (IPv6 off)"
            else:
                before = counters(nft_json(run), addresses)[address]
                outcome = connect(address, port)
                after = counters(nft_json(run), addresses)[address]
                verdict = classify(outcome, before, after)
                outcome = f"{outcome}; counter +{after - before}"
            ok = ok and verdict.startswith("refused")
            out(f"origin#{index} port {port}: {verdict} ({outcome})")
    outcome = connect(*IPV6_CONTROL)
    ok = ok and outcome != "connected"
    out(f"IPv6 control (public, not production): {outcome} -> {'ok' if outcome != 'connected' else 'FAILED'}")
    # Negative control: an unrelated failure must not be attributed to the isolation.
    before = counters(nft_json(run), addresses)
    outcome = connect(*UNRELATED_FAILURE)
    after = counters(nft_json(run), addresses)
    rose = any(after[a] > before[a] for a in after)
    control_ok = outcome != "connected" and not rose
    ok = ok and control_ok
    out(f"negative control (documentation address): {outcome}; isolation counters unchanged: "
        f"{'yes' if not rose else 'NO'} -> {'ok' if control_ok else 'FAILED'}")
    # Positive control: the server reaches an unrelated public host, so the refusals are not a general outage.
    outcome = connect(*control)
    ok = ok and outcome == "connected"
    out(f"positive control ({control[0]}:{control[1]}): {outcome} -> {'ok' if outcome == 'connected' else 'FAILED'}")
    return ok


def main(argv):
    command = argv[1] if len(argv) == 2 else ""
    try:
        if command == "load":
            addresses = load()
            print(f"ISOLATION_LOADED {len(addresses)} production address(es)")
        elif command == "check":
            addresses = check()
            print(f"ISOLATION_ENFORCED {len(addresses)} production address(es), IPv6 off")
        elif command == "probe":
            ok = probe()
            print("ISOLATION_PROVEN" if ok else "ISOLATION_NOT_PROVEN (stop the rehearsal)")
            return 0 if ok else 2
        else:
            print("usage: staging_isolation.py load|check|probe")
            return 2
    except NotIsolated as error:
        print(f"ISOLATION_NOT_ENFORCED: {error}")
        return 2
    except Exception as error:      # the class only: a message could carry an address
        print(f"ISOLATION_NOT_ENFORCED: unexpected {type(error).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
