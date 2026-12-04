"""Outbox forwarding (tools/ops_forward_outbox.py): nothing is sent without a configured channel, only the
allowlisted notification leaves the host, every notification is sent once, and a failed send is retried."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys

import pytest

from kalillac_ops import storefile

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))
import ops_forward_outbox as forward  # noqa: E402

PLANTED = "PLANTED PROMPT ABOUT MY HEALTH"


def notification(nid="a" * 32, **extra):
    value = {"notification_id": nid, "created_at": "2026-12-20T03:00:00Z", "deployment": "prod-1",
             "alerts": [{"rule": "backup_failed", "severity": "critical", "change": "opened",
                         "incident": "b" * 32, "since": "2026-12-20T02:59:00Z"}]}
    value.update(extra)
    return value


@pytest.fixture()
def state(tmp_path):
    (tmp_path / "outbox").mkdir()
    (tmp_path / "outbox-fallback").mkdir()
    return tmp_path


def put(state, value, folder="outbox", name=None):
    storefile.write_json(state / folder / f"{name or value['notification_id']}.json", value)


def run(state, send=None, **environ):
    out = io.StringIO()
    code = forward.main([], {"KALILLAC_OPS_STATE_DIR": str(state), **environ}, send=send, stdout=out)
    return code, out.getvalue()


def test_without_a_channel_nothing_is_sent_and_nothing_moves(state):
    put(state, notification())
    code, out = run(state)
    assert code == 0 and "delivery_not_configured" in out
    assert (state / "outbox" / ("a" * 32 + ".json")).exists()


def test_each_notification_is_sent_once_with_only_allowlisted_fields(state):
    put(state, notification(note=PLANTED))
    put(state, notification("c" * 32), folder="outbox-fallback")
    sent = []
    assert run(state, send=sent.append)[0] == 0
    assert sorted(n["notification_id"] for n in sent) == ["a" * 32, "c" * 32]
    assert all(PLANTED not in json.dumps(n) for n in sent)
    assert set(sent[0]) == {"notification_id", "created_at", "deployment", "alerts"}
    assert run(state, send=sent.append)[0] == 0 and len(sent) == 2          # Moved to outbox-sent: not resent.
    assert len(list((state / forward.SENT).iterdir())) == 2


def test_a_failed_send_stays_queued_and_exits_1(state):
    put(state, notification())

    def refuse(_):
        raise OSError("down")
    assert run(state, send=refuse)[0] == 1
    assert (state / "outbox" / ("a" * 32 + ".json")).exists()


@pytest.mark.parametrize("damage", [{"notification_id": "x"}, {"created_at": "yesterday"},
                                    {"deployment": PLANTED},
                                    {"alerts": [{"rule": PLANTED, "severity": "critical", "change": "opened"}]},
                                    {"alerts": [{"rule": "backup_failed", "severity": "loud", "change": "opened"}]},
                                    {"alerts": []}])
def test_a_malformed_notification_is_rejected_never_sent(state, damage):
    put(state, notification(**damage), name="d" * 32)
    sent = []
    code, out = run(state, send=sent.append)
    assert code == 0 and not sent and "rejected=1" in out
    assert (state / forward.REJECTED / ("d" * 32 + ".json")).exists()


@pytest.mark.parametrize("environ", [
    {"KALILLAC_OPS_DELIVERY": "pager"},
    {"KALILLAC_OPS_DELIVERY": "webhook", "KALILLAC_OPS_WEBHOOK_URL": "http://hooks.example.test/x"},
    {"KALILLAC_OPS_DELIVERY": "webhook", "KALILLAC_OPS_WEBHOOK_URL": "https://user:pw@hooks.example.test/x"},
    {"KALILLAC_OPS_DELIVERY": "webhook", "KALILLAC_OPS_WEBHOOK_URL": "https://hooks.example.test/x?token=1"},
    {"KALILLAC_OPS_DELIVERY": "smtp", "KALILLAC_OPS_SMTP_HOST": "mail.example.test"},
    {"KALILLAC_OPS_DELIVERY": "smtp", "KALILLAC_OPS_SMTP_HOST": "mail.example.test", "KALILLAC_OPS_SMTP_FROM":
     "ops@example.test", "KALILLAC_OPS_SMTP_TO": "owner@example.test", "KALILLAC_OPS_SMTP_USER": "ops"},
])
def test_an_invalid_channel_is_refused_before_anything_is_read(state, environ):
    put(state, notification())
    assert run(state, **environ)[0] == 2
    assert (state / "outbox" / ("a" * 32 + ".json")).exists()


def test_valid_channels_are_built_without_contacting_anything():
    assert forward.channel_from({"KALILLAC_OPS_DELIVERY": "webhook",
                                 "KALILLAC_OPS_WEBHOOK_URL": "https://hooks.example.test/kalillac"})[0] == "webhook"
    assert forward.channel_from({"KALILLAC_OPS_DELIVERY": "smtp", "KALILLAC_OPS_SMTP_HOST": "127.0.0.1",
                                 "KALILLAC_OPS_SMTP_PORT": "25", "KALILLAC_OPS_SMTP_FROM": "ops@example.test",
                                 "KALILLAC_OPS_SMTP_TO": "owner@example.test"})[0] == "smtp"
    assert forward.channel_from({}) == (None, None)


def test_the_mail_text_carries_codes_only():
    subject, body = forward.text_of(forward.clean(notification(note=PLANTED)))
    assert "critical" in subject and "backup_failed" in body and PLANTED not in subject + body
