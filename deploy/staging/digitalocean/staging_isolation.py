#!/usr/bin/env python3
"""Production isolation for the temporary staging server: production's public origin is unreachable from it.

    staging_isolation.py load    install the isolation table from the protected inventory (staging-isolation.service)
    staging_isolation.py check   refuse (exit 2) unless the loaded rules enforce the inventory; ExecStartPre of the
                                 application and of cloudflared-staging.service, so neither starts unisolated
    staging_isolation.py probe   prove it on the wire (README step C6), with controls

The expected addresses come from the protected inventory, /etc/staging-isolation/production-origins (root 0600,
written with install_credential.py production-origins from the operator's private record), never from the rule
under test. Output never prints an address: origins are numbered (origin#1), so the evidence may be shared.

The table is `inet staging_isolation` (no "kalillac" in its name: the release tooling reads such a table as its own
traffic fence). `load` replaces this table only, in one nft transaction, and never flushes the ruleset, so the
release tooling's independent traffic fence (deploy/release/lib.sh traffic_fence_on) survives every reload.
IPv6: the sysctls disable it, and the table refuses any IPv6 packet leaving by a non-loopback interface.
"""
import ipaddress
import json
import os
import socket
import stat
import subprocess
import sys
import time

TABLE = "staging_isolation"
INVENTORY = "/etc/staging-isolation/production-origins"
PORTS = (22, 80, 443, 5432)
IPV6_COMMENT = "no ipv6 beyond loopback"
# A documentation address (RFC 5737): never routed and never in the inventory. Connecting to it fails for a reason
# that is not the isolation, so the probe must not count it as an isolation refusal.
UNRELATED_FAILURE = ("192.0.2.1", 443)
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


def render(addresses):
    """The nft transaction: create-if-absent, delete and re-create this table only. No flush of the ruleset."""
    rules = []
    for index, address in enumerate(addresses, 1):
        family = "ip6" if ipaddress.ip_address(address).version == 6 else "ip"
        rules.append(f'        {family} daddr {address} counter reject with icmpx admin-prohibited '
                     f'comment "{comment(index)}"')
    rules.append(f'        meta nfproto ipv6 oifname != "lo" counter reject with icmpx admin-prohibited '
                 f'comment "{IPV6_COMMENT}"')
    return "\n".join([
        f"table inet {TABLE}",
        f"delete table inet {TABLE}",
        f"table inet {TABLE} {{",
        "    chain output {",
        "        type filter hook output priority filter; policy accept;",
        *rules,
        "    }",
        "}",
        ""])


def nft_json(run=subprocess.run):
    out = run([NFT, "-j", "list", "table", "inet", TABLE], capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise NotIsolated(f"the isolation table inet {TABLE} is not loaded")
    return json.loads(out.stdout)


def _rules(document):
    chains = [i["chain"] for i in document.get("nftables", []) if "chain" in i]
    output = [c for c in chains if c.get("table") == TABLE and c.get("hook") == "output"]
    if len(output) != 1 or output[0].get("policy") != "accept" or output[0].get("type") != "filter":
        raise NotIsolated("the isolation table has no single output filter chain")
    name = output[0]["name"]
    return [i["rule"] for i in document["nftables"] if "rule" in i and i["rule"].get("chain") == name
            and i["rule"].get("table") == TABLE]


def _matches_daddr(rule, address):
    for expr in rule.get("expr", []):
        match = expr.get("match")
        if (match and match.get("op") == "==" and match.get("right") == address
                and match.get("left", {}).get("payload", {}).get("field") == "daddr"):
            return True
    return False


def _rejects(rule):
    exprs = rule.get("expr", [])
    return any("reject" in e for e in exprs) and any("counter" in e for e in exprs) \
        and not any("accept" in e or "return" in e or "jump" in e or "goto" in e for e in exprs)


def counters(document, addresses):
    """{address: packets} for each inventory address's reject rule; refuses if any address is not enforced."""
    rules = _rules(document)
    result = {}
    for address in addresses:
        found = [r for r in rules if _matches_daddr(r, address) and _rejects(r)]
        if len(found) != 1:
            raise NotIsolated("an inventory address has no reject rule in the isolation table")
        result[address] = next(e["counter"]["packets"] for e in found[0]["expr"] if "counter" in e)
    if not any(r.get("comment") == IPV6_COMMENT and _rejects(r) for r in rules):
        raise NotIsolated("the isolation table has no IPv6 refusal")
    return result


def ipv6_disabled(proc="/proc"):
    for scope in ("all", "default"):
        path = f"{proc}/sys/net/ipv6/conf/{scope}/disable_ipv6"
        if os.path.exists(path):
            with open(path) as handle:
                if handle.read().strip() != "1":
                    return False
    path = f"{proc}/net/if_inet6"
    if os.path.exists(path):
        with open(path) as handle:
            for line in handle:
                fields = line.split()
                if len(fields) >= 6 and fields[3] == "00" and fields[5] != "lo":   # a global address
                    return False
    return True


def check(inventory=INVENTORY, run=subprocess.run, proc="/proc", owner=0):
    addresses = read_inventory(inventory, owner)
    counters(nft_json(run), addresses)
    if not ipv6_disabled(proc):
        raise NotIsolated("IPv6 is enabled or a global IPv6 address exists")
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
    with socket.socket(family, socket.SOCK_STREAM) as sock:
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


def probe(addresses=None, run=subprocess.run, connect=attempt, control=("www.cloudflare.com", 443), out=print):
    """Each origin and port must fail AND raise that origin's own counter; two controls must behave."""
    addresses = addresses or check(run=run)
    ok = True
    for index, address in enumerate(addresses, 1):
        for port in PORTS:
            before = counters(nft_json(run), addresses)[address]
            outcome = connect(address, port)
            after = counters(nft_json(run), addresses)[address]
            verdict = classify(outcome, before, after)
            ok = ok and verdict == "refused by isolation"
            out(f"origin#{index} port {port}: {verdict} ({outcome}; counter +{after - before})")
    # Negative control: an unrelated failure must not be attributed to the isolation.
    before = counters(nft_json(run), addresses)
    outcome = connect(*UNRELATED_FAILURE)
    after = counters(nft_json(run), addresses)
    rose = any(after[a] > before[a] for a in addresses)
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
            print(f"ISOLATION_ENFORCED {len(addresses)} production address(es), IPv6 refused")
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
