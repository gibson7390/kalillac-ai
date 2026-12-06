#!/usr/bin/env python3
"""Teardown control for the temporary staging server: the clock decides, not the rehearsal. Run on the operator's
or the owner's own machine, never on the server.

    teardown_check.py schedule <created>        the destroy times and the cost so far
    teardown_check.py notify <created> > f.ics  a calendar file with alarms at the planned destroy and before the
                                                deadline, for the owner's own calendar: the reminder does not depend
                                                on the staging server, which may be stopped, unreachable or wrong
    teardown_check.py verify <record.json>      TEARDOWN_VERIFIED only from the owner's post-destroy observations

<created> is the droplet's creation time from the dashboard, ISO 8601 UTC ending in Z.

Destruction is manual and only manual: the owner destroys the droplet from the DigitalOcean dashboard, in their own
session, by its exact recorded ID (never by name or tag search). Nothing in this kit destroys anything
automatically, and no DigitalOcean credential exists in it. The server's own deadline timer only stops services
(containment): a stopped or powered-off droplet still bills, and a billing alert is only a notification.

Record (JSON, exactly these keys):
  {"droplet_id": "<digits>", "created": "...Z", "destroyed": "...Z",
   "droplet_lookup": "not_found"   (what searching the recorded ID shows after destruction),
   "billable": {"droplets": [], "volumes": [], "snapshots": [], "backups": [], "reserved_ips": [],
                "load_balancers": [], "spaces_buckets": [], "databases": []},   (staging items still listed)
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
EARLIEST = datetime(2026, 12, 1, tzinfo=timezone.utc)    # nothing of this rehearsal exists before
BILLABLE = ("droplets", "volumes", "snapshots", "backups", "reserved_ips", "load_balancers", "spaces_buckets",
            "databases")
FREE = ("firewalls", "vpcs", "projects", "ssh_keys")
RECORD_KEYS = {"droplet_id", "created", "destroyed", "droplet_lookup", "billable", "free",
               "production_droplet_unchanged", "invoice_usd"}


class Refused(Exception):
    pass


def when(text, now, name="time"):
    """A UTC instant from the dashboard: ISO 8601 ending in Z, not before December 2026, not in the future."""
    if not isinstance(text, str) or not text.endswith("Z"):
        raise Refused(f"{name} must be ISO 8601 UTC ending in Z")
    try:
        value = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError:
        raise Refused(f"{name} is not a valid ISO 8601 time") from None
    if value < EARLIEST or value > now + timedelta(minutes=5):
        raise Refused(f"{name} is impossible (before December 2026 or in the future)")
    return value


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
        "destruction is manual: the owner, in the dashboard, by the recorded droplet ID",
    ]


def notify(created, droplet_id="(recorded ID)"):
    """iCalendar text: two events, each with alarms, for the owner's own calendar."""
    def stamp(value):
        return value.strftime("%Y%m%dT%H%M%SZ")

    def event(uid, start, summary, alarms):
        lines = ["BEGIN:VEVENT", f"UID:{uid}-{stamp(created)}@kalillac-staging", f"DTSTAMP:{stamp(created)}",
                 f"DTSTART:{stamp(start)}", f"DTEND:{stamp(start + timedelta(minutes=30))}", f"SUMMARY:{summary}",
                 f"DESCRIPTION:Destroy the staging droplet {droplet_id} in the DigitalOcean dashboard by its ID"
                 " (manual). Then run teardown_check.py verify."]
        for minutes in alarms:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{summary}",
                      f"TRIGGER:-PT{minutes}M", "END:VALARM"]
        return lines + ["END:VEVENT"]
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//kalillac//staging teardown//EN",
                        *event("planned", created + PLANNED, "Destroy the staging droplet (planned, 72 h)", (60, 0)),
                        *event("deadline", created + DEADLINE - timedelta(hours=4),
                               "LAST CALL: staging droplet deadline in 4 hours (96 h)", (120, 0)),
                        "END:VCALENDAR", ""])


def _names(value, kind):
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise Refused(f"{kind} must be a list of the names or IDs still listed (empty when none)")
    return value


def verify(record, now):
    if not isinstance(record, dict) or set(record) != RECORD_KEYS:
        raise Refused("the record must hold exactly: " + ", ".join(sorted(RECORD_KEYS)))
    if not isinstance(record["droplet_id"], str) or not record["droplet_id"].isdigit():
        raise Refused("droplet_id must be the droplet's numeric ID, as text")
    created = when(record["created"], now, "created")
    destroyed = when(record["destroyed"], now, "destroyed")
    if destroyed <= created:
        raise Refused("destroyed is not after created")
    problems = []
    if record["droplet_lookup"] != "not_found":
        problems.append(f"the droplet lookup shows {record['droplet_lookup']!r}: only 'not_found' is destruction "
                        "(off, archived or locked still bills)")
    for group, kinds in (("billable", BILLABLE), ("free", FREE)):
        listed = record[group]
        if not isinstance(listed, dict) or set(listed) != set(kinds):
            raise Refused(f"{group} must list exactly: " + ", ".join(kinds))
        for kind in kinds:
            if _names(listed[kind], kind):
                problems.append(f"{len(listed[kind])} {kind} remain" + (" and bill" if group == "billable" else
                                                                        " (free, but to be removed)"))
    if record["production_droplet_unchanged"] is not True:
        problems.append("production's droplet was not confirmed unchanged")
    if destroyed - created > DEADLINE:
        problems.append("destroyed after the 96-hour deadline")
    invoice = record["invoice_usd"]
    if invoice is not None:
        if isinstance(invoice, bool) or not isinstance(invoice, (int, float)) or invoice < 0:
            raise Refused("invoice_usd must be null or a non-negative amount")
        if Decimal(str(invoice)) > BUDGET:
            problems.append(f"the billed amount ${invoice} is above the ${BUDGET} budget")
    if problems:
        raise Refused("; ".join(problems))
    return (f"TEARDOWN_VERIFIED droplet {record['droplet_id']}: {destroyed - created} rented, droplet "
            f"${droplet_cost(created, destroyed)}" + (f", billed ${invoice}" if invoice is not None
                                                     else ", billed amount still to be read"))


def main(argv, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        if len(argv) == 3 and argv[1] == "schedule":
            for line in schedule(when(argv[2], now, "created"), now):
                print(line)
        elif len(argv) in (3, 4) and argv[1] == "notify":
            sys.stdout.write(notify(when(argv[2], now, "created"), *argv[3:]))
        elif len(argv) == 3 and argv[1] == "verify":
            with open(argv[2]) as handle:
                print(verify(json.load(handle), now))
        else:
            print("usage: teardown_check.py schedule <created> | notify <created> [droplet id] | verify <record.json>")
            return 2
    except (Refused, ValueError) as error:
        print(f"TEARDOWN_NOT_VERIFIED: {error}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
