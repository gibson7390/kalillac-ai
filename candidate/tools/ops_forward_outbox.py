"""Forward monitoring notifications from the local outbox to the owner's chosen channel (owner decision OPS-1).

    KALILLAC_OPS_STATE_DIR=/var/lib/<unit>-ops python tools/ops_forward_outbox.py

kalillac_ops.alerts writes every notification as <state>/outbox/<id>.json (and, when that fails,
<state>/outbox-fallback/<id>.json). This command, run by the monitoring user after each monitoring run
(deploy/ops/kalillac-ops-forward.service.template), sends each of them once and moves it to
<state>/outbox-sent/. It selects and contacts no provider by itself: with no channel configured it sends
nothing and says so. The channel is configured in deploy/ops/alert-delivery.env.example:

  KALILLAC_OPS_DELIVERY       none (default) | webhook | smtp
  webhook: KALILLAC_OPS_WEBHOOK_URL (https:// only); optional bearer token in the systemd credential
           kalillac_ops_webhook_token. The JSON body is the notification itself (below).
  smtp:    KALILLAC_OPS_SMTP_HOST, KALILLAC_OPS_SMTP_PORT (default 587), KALILLAC_OPS_SMTP_FROM,
           KALILLAC_OPS_SMTP_TO (comma-separated). STARTTLS is required unless the host is a loopback relay
           (the host's own MTA). Optional KALILLAC_OPS_SMTP_USER with the credential kalillac_ops_smtp_password.

What leaves the host is rebuilt from an allowlist, never copied: notification id, creation time, deployment
id, and per alert its rule id, severity, change (opened, reminder, resolved), incident id and start time.
A file that does not fit is moved to <state>/outbox-rejected/ and counted, never sent.

Exit codes: 0 everything pending was sent (or no channel is configured), 1 at least one send failed (it stays
in the outbox and is retried next run), 2 refused configuration. Wrap it in tools/ops_job.py --job
alert_forward so a failing channel also shows as a failed job.
"""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
SOURCES = ("outbox", "outbox-fallback")
SENT, REJECTED = "outbox-sent", "outbox-rejected"
MAX_PER_RUN = 20
HEX32 = re.compile(r"[0-9a-f]{32}")
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
SEVERITIES = ("info", "warning", "critical")
CHANGES = ("opened", "reminder", "resolved")
WEBHOOK_TOKEN, SMTP_PASSWORD = "kalillac_ops_webhook_token", "kalillac_ops_smtp_password"


class Refused(Exception):
    pass


def clean(notification) -> dict:
    """The allowlisted notification, or Refused."""
    from kalillac_ops import model
    from kalillac_ops.events import DEPLOYMENT
    if not isinstance(notification, dict):
        raise Refused("not_object")
    nid, created, deployment = (notification.get(k) for k in ("notification_id", "created_at", "deployment"))
    if not (isinstance(nid, str) and HEX32.fullmatch(nid)):
        raise Refused("notification_id")
    if not (isinstance(created, str) and model.TIMESTAMP.fullmatch(created)):
        raise Refused("created_at")
    if deployment is not None and not (isinstance(deployment, str) and DEPLOYMENT.fullmatch(deployment)):
        raise Refused("deployment")
    items = notification.get("alerts")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise Refused("alerts")
    alerts = []
    for item in items:
        if not isinstance(item, dict):
            raise Refused("alert")
        rule, severity, change = item.get("rule"), item.get("severity"), item.get("change")
        incident, since = item.get("incident"), item.get("since")
        if not (isinstance(rule, str) and CODE.fullmatch(rule)) or severity not in SEVERITIES or change not in CHANGES:
            raise Refused("alert")
        if incident is not None and not (isinstance(incident, str) and HEX32.fullmatch(incident)):
            raise Refused("incident")
        if since is not None and not (isinstance(since, str) and model.TIMESTAMP.fullmatch(since)):
            raise Refused("since")
        alerts.append({"rule": rule, "severity": severity, "change": change, "incident": incident, "since": since})
    return {"notification_id": nid, "created_at": created, "deployment": deployment, "alerts": alerts}


def text_of(notification: dict) -> tuple:
    worst = max((SEVERITIES.index(a["severity"]) for a in notification["alerts"]), default=0)
    subject = (f"[Kalillac {SEVERITIES[worst]}] {notification['deployment'] or 'deployment'}: "
               f"{len(notification['alerts'])} alert change(s)")
    lines = [f"{a['change']:9} {a['severity']:8} {a['rule']}  incident={a['incident'] or '-'}  since={a['since'] or '-'}"
             for a in notification["alerts"]]
    body = "\n".join([f"notification {notification['notification_id']} at {notification['created_at']}", "", *lines,
                      "", "Details: the owner operational API (docs/OPERATIONS_MONITORING.md)."])
    return subject, body


def _credential(environ, name):
    directory = environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    try:
        return (Path(directory) / name).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def channel_from(environ):
    """(name, send) for the configured channel; (None, None) when none is configured; Refused when invalid."""
    kind = (environ.get("KALILLAC_OPS_DELIVERY", "") or "none").strip().lower()
    if kind == "none":
        return None, None
    if kind == "webhook":
        url = (environ.get("KALILLAC_OPS_WEBHOOK_URL", "") or "").strip()
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/%-]*)?", url):
            raise Refused("KALILLAC_OPS_WEBHOOK_URL must be an https:// URL without query or credentials.")
        token = _credential(environ, WEBHOOK_TOKEN)

        def send(notification):
            import urllib.request
            headers = {"Content-Type": "application/json", "Idempotency-Key": notification["notification_id"]}
            if token:
                headers["Authorization"] = "Bearer " + token
            request = urllib.request.Request(url, data=json.dumps(notification).encode(), method="POST",
                                             headers=headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                if not 200 <= response.status < 300:
                    raise OSError("webhook status")
        return "webhook", send
    if kind == "smtp":
        host = (environ.get("KALILLAC_OPS_SMTP_HOST", "") or "").strip()
        port = (environ.get("KALILLAC_OPS_SMTP_PORT", "") or "587").strip()
        sender = (environ.get("KALILLAC_OPS_SMTP_FROM", "") or "").strip()
        recipients = [r.strip() for r in (environ.get("KALILLAC_OPS_SMTP_TO", "") or "").split(",") if r.strip()]
        user = (environ.get("KALILLAC_OPS_SMTP_USER", "") or "").strip()
        address = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+")
        if not host or not port.isdigit() or not address.fullmatch(sender) or not recipients \
                or not all(address.fullmatch(r) for r in recipients):
            raise Refused("KALILLAC_OPS_SMTP_HOST, _PORT, _FROM and _TO must be set and valid.")
        password = _credential(environ, SMTP_PASSWORD)
        if user and not password:
            raise Refused("KALILLAC_OPS_SMTP_USER needs the kalillac_ops_smtp_password credential.")
        plain = _loopback(host)

        def send(notification):
            import smtplib
            import ssl
            from email.message import EmailMessage
            subject, body = text_of(notification)
            message = EmailMessage()
            message["From"], message["To"], message["Subject"] = sender, ", ".join(recipients), subject
            message["Message-ID"] = f"<{notification['notification_id']}@kalillac-ops>"
            message.set_content(body)
            with smtplib.SMTP(host, int(port), timeout=15) as client:
                if not plain:
                    client.starttls(context=ssl.create_default_context())
                if user:
                    client.login(user, password)
                client.send_message(message)
        return "smtp", send
    raise Refused("KALILLAC_OPS_DELIVERY must be none, webhook or smtp.")


def pending(state: Path):
    found = []
    for source in SOURCES:
        directory = state / source
        if directory.is_dir() and not directory.is_symlink():
            found += [p for p in directory.glob("*.json") if p.is_file() and not p.is_symlink()]
    return sorted(found, key=lambda p: (p.stat().st_mtime, p.name))[:MAX_PER_RUN]


def _move(path: Path, folder: Path):
    folder.mkdir(mode=0o700, exist_ok=True)
    os.replace(path, folder / path.name)


def main(argv=None, environ=os.environ, *, send=None, stdout=None) -> int:
    from kalillac_ops import storefile
    stdout = stdout or sys.stdout
    state = (environ.get("KALILLAC_OPS_STATE_DIR", "") or "").strip()
    if not state or not os.path.isabs(state) or not os.path.isdir(state) or os.path.islink(state):
        print("refused: KALILLAC_OPS_STATE_DIR must name an existing absolute directory", file=sys.stderr)
        return EXIT_REFUSED
    try:
        name, configured = channel_from(environ)
    except Refused as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return EXIT_REFUSED
    send = send or configured
    if send is None:
        print("delivery_not_configured: notifications stay in the outbox (owner decision OPS-1)", file=stdout)
        return EXIT_OK
    root = Path(state)
    sent = failed = rejected = 0
    for path in pending(root):
        try:
            notification = clean(storefile.read_json(path))
        except (Refused, storefile.StateError):
            _move(path, root / REJECTED)
            rejected += 1
            continue
        try:
            send(notification)
        except Exception:
            failed += 1
            continue
        _move(path, root / SENT)
        sent += 1
    print(f"forwarded channel={name or 'injected'} sent={sent} failed={failed} rejected={rejected}", file=stdout)
    return EXIT_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
