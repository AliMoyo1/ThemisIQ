"""The public demo request (plans/2026-12-holistic-build-and-assurance-plan.md E2, section 7.3).

A lead is saved before the visitor is told it was received; a save failure is reported and mails nobody; a double
click does not make a second lead; the operator's mail and the application log carry the request number, never the
person's details; and what became of the mail is stored on the lead.
"""
import asyncio
import logging
import types

import pytest

from core import email as mail


@pytest.fixture
def demo(test_db, monkeypatch):
    import main
    from core import middleware
    middleware._login_attempts.clear()
    sent = []

    def capture(**kwargs):
        sent.append(kwargs)
        return {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "fake"}

    monkeypatch.setattr(mail, "send_email", capture)
    monkeypatch.setattr(main.settings, "ADMIN_EMAIL", "operator@example.test")
    monkeypatch.setenv("APP_URL", "https://app.example.test")

    def post(body, ip="203.0.113.7"):
        async def _json():
            return body
        request = types.SimpleNamespace(json=_json, client=types.SimpleNamespace(host=ip))
        response = asyncio.run(main.demo_request(request))
        if response.background is not None:
            asyncio.run(response.background())
        return response

    yield types.SimpleNamespace(db=test_db, sent=sent, post=post, main=main)
    middleware._login_attempts.clear()


LEAD = {"name": "Tendai Moyo", "email": "tendai@example.test", "company": "Harare Mining", "plan": "Team"}


def _rows(db):
    return db.execute("SELECT id, name, email, notify_status FROM demo_requests ORDER BY id").fetchall()


def test_a_saved_lead_is_answered_and_the_operator_gets_a_reference(demo, caplog):
    with caplog.at_level(logging.INFO):
        response = demo.post(LEAD)
    assert response.status_code == 200
    (row,) = _rows(demo.db)
    assert (row["name"], row["email"], row["notify_status"]) == ("Tendai Moyo", "tendai@example.test",
                                                                 mail.STATUS_ACCEPTED)
    (message,) = demo.sent
    assert f"DR-{row['id']}" in message["subject"]
    logged = " ".join(r.getMessage() for r in caplog.records)
    for detail in ("Tendai", "tendai@example.test", "Harare"):
        assert detail not in logged and detail not in message["body_html"] and detail not in message["body_text"]


def test_a_failed_save_is_reported_and_nobody_is_mailed(demo, monkeypatch):
    import database

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(database, "insert_returning_id", broken)
    response = demo.post(LEAD)
    assert response.status_code == 503
    assert b'"ok":false' in response.body
    assert demo.sent == [] and _rows(demo.db) == []


def test_a_repeat_within_ten_minutes_is_one_lead_and_one_mail(demo):
    assert demo.post(LEAD).status_code == 200
    again = demo.post({**LEAD, "email": "TENDAI@example.test"})
    assert again.status_code == 200 and again.background is None
    assert len(_rows(demo.db)) == 1 and len(demo.sent) == 1


def test_a_mail_that_does_not_leave_keeps_the_lead_and_says_so(demo, monkeypatch):
    monkeypatch.setattr(mail, "send_email",
                        lambda **kw: {"status": mail.STATUS_FAILED, "ok": False, "provider": "fake"})
    assert demo.post(LEAD).status_code == 200
    (row,) = _rows(demo.db)
    assert row["notify_status"] == mail.STATUS_FAILED


def test_no_operator_address_is_recorded_as_such(demo, monkeypatch):
    monkeypatch.setattr(demo.main.settings, "ADMIN_EMAIL", "")
    monkeypatch.setattr(demo.main.settings, "SMTP_USER", "")
    assert demo.post(LEAD).status_code == 200
    (row,) = _rows(demo.db)
    assert row["notify_status"] == "no_recipient" and demo.sent == []


@pytest.mark.parametrize("body", [
    {**LEAD, "email": "not-an-address"},
    {**LEAD, "email": "tendai@localhost"},
    {**LEAD, "name": ""},
    {**LEAD, "name": "x" * 121},
    {**LEAD, "company": ["a list"]},
    {**LEAD, "email": "a@b.test\nBcc: x@example.test"},
])
def test_bad_input_is_refused_before_anything_is_saved(demo, body):
    assert demo.post(body).status_code == 422
    assert _rows(demo.db) == [] and demo.sent == []
