#!/usr/bin/env python3
"""Teardown control for the temporary staging server: the clock decides, not the rehearsal.

    teardown_check.py schedule <created, ISO 8601 UTC>   the destroy times and the cost so far (run at creation,
                                                         and whenever asked "how long is left")
    teardown_check.py verify <record.json>               TEARDOWN_VERIFIED only from the owner's post-destroy
                                                         observations; anything else exits 2

No DigitalOcean credential is used or needed: the owner destroys from the dashboard (their own session), and
copies what the dashboard shows into the record. Destruction is the only end state: a droplet that is off still
bills, and a billing alert is a notification. Every billable kind is accounted for; the free ones are listed so
nothing is left behind.

Record (JSON): {"droplet_id": "...", "created": "...Z", "destroyed": "...Z",
  "droplet_lookup": "not_found" (what the droplet's own page or ID search shows after destruction),
  "billable": {"droplets": [], "volumes": [], "snapshots": [], "backups": [], "reserved_ips": [],
               "load_balancers": [], "spaces_buckets": [], "databases": []},   (staging-tagged/named items left)
  "free": {"firewalls": [], "vpcs": [], "projects": [], "ssh_keys": []},
  "production_droplet_unchanged": true, "invoice_usd": null or the billing page's amount}
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal

HOURLY = Decimal("0.03571")              # Basic Regular 2 vCPU / 4 GiB, billed per second
AI_CAP = Decimal("0.50")                 # the application's own staging ceiling
BUDGET = Decimal("5.00")
PLANNED = timedelta(hours=72)            # the planned destroy: 24 hours before the deadline
DEADLINE = timedelta(hours=96)           # the hard maximum rental window
BILLABLE = ("droplets", "volumes", "snapshots", "backups", "reserved_ips", "load_balancers", "spaces_buckets",
            "databases")
FREE = ("firewalls", "vpcs", "projects", "ssh_keys")


class Refused(Exception):
    pass


def when(text):
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise Refused("times must carry a zone (UTC, ending in Z)")
    return value.astimezone(timezone.utc)


def droplet_cost(created, end):
    hours = Decimal((end - created).total_seconds()) / Decimal(3600)
    return (max(hours, Decimal(0)) * HOURLY).quantize(Decimal("0.01"), rounding=ROUND_UP)


def schedule(created, now):
    worst = droplet_cost(created, created + DEADLINE) + AI_CAP
    if worst > BUDGET:
        raise Refused("the 96-hour window and the AI cap exceed the $5 budget")
    left = created + DEADLINE - now
    return [
        f"created {created:%Y-%m-%dT%H:%MZ}",
        f"planned destroy {created + PLANNED:%Y-%m-%dT%H:%MZ} (whatever the rehearsal's state)",
        f"hard deadline {created + DEADLINE:%Y-%m-%dT%H:%MZ}; {max(left, timedelta()) // timedelta(minutes=1)} "
        f"minutes left" + ("" if left > timedelta() else " — PAST THE DEADLINE: destroy now"),
        f"droplet so far ${droplet_cost(created, now)}; worst case ${worst} of ${BUDGET}",
    ]


def verify(record):
    problems = []
    lookup = record.get("droplet_lookup")
    if lookup != "not_found":
        problems.append(f"the droplet lookup shows {lookup!r}: only 'not_found' is destruction "
                        "(off, archived or locked still bills)")
    billable = record.get("billable") or {}
    for kind in BILLABLE:
        if kind not in billable:
            problems.append(f"billable kind {kind} was not checked")
        elif billable[kind]:
            problems.append(f"{len(billable[kind])} {kind} remain and bill")
    free = record.get("free") or {}
    for kind in FREE:
        if kind not in free:
            problems.append(f"{kind} were not checked")
        elif free[kind]:
            problems.append(f"{len(free[kind])} {kind} remain (free, but to be removed)")
    if record.get("production_droplet_unchanged") is not True:
        problems.append("production's droplet was not confirmed unchanged")
    created, destroyed = when(record["created"]), when(record["destroyed"])
    if destroyed - created > DEADLINE:
        problems.append("destroyed after the 96-hour deadline")
    cost = droplet_cost(created, destroyed)
    invoice = record.get("invoice_usd")
    if invoice is not None and Decimal(str(invoice)) > BUDGET:
        problems.append(f"the billed amount ${invoice} is above the ${BUDGET} budget")
    if problems:
        raise Refused("; ".join(problems))
    return f"TEARDOWN_VERIFIED droplet {record['droplet_id']}: {destroyed - created} rented, droplet ${cost}" + (
        f", billed ${invoice}" if invoice is not None else ", billed amount still to be read")


def main(argv, now=None):
    try:
        if len(argv) == 3 and argv[1] == "schedule":
            for line in schedule(when(argv[2]), now or datetime.now(timezone.utc)):
                print(line)
        elif len(argv) == 3 and argv[1] == "verify":
            with open(argv[2]) as handle:
                print(verify(json.load(handle)))
        else:
            print("usage: teardown_check.py schedule <created> | verify <record.json>")
            return 2
    except (Refused, KeyError, ValueError) as error:
        print(f"TEARDOWN_NOT_VERIFIED: {error}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
