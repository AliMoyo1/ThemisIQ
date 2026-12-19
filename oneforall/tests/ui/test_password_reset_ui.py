"""Forgotten password, end to end in a real browser under the strict script policy
(plans/2026-12-holistic-build-and-assurance-plan.md E1): the sign-in page's link, the request page, the mailed link
with its token in the fragment, a refused weak password, the new password, and signing in with it."""
import re
import secrets
import time

import pytest

import database
from core import email as mail
from core.auth import hash_password

OLD = "Synthetic-Reset-Old-1!"
NEW = "Synthetic-Reset-New-2!"


@pytest.fixture
def mailbox(monkeypatch, live_app):
    sent = []

    def capture(**kwargs):
        sent.append(kwargs)
        return {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "fake"}

    monkeypatch.setattr(mail, "send_email", capture)
    monkeypatch.setenv("APP_URL", live_app)
    from core import middleware
    middleware._login_attempts.clear()
    return sent


@pytest.fixture
def person(synthetic_tenant):
    name = "reset_" + secrets.token_hex(3)
    db = database.get_db()
    try:
        db.execute("INSERT INTO users (username, email, full_name, password_hash, org_id, must_change_password) "
                   "VALUES (%s, %s, 'Reset Journey', %s, %s, 0)",
                   (name, f"{name}@example.test", hash_password(OLD), synthetic_tenant["org_id"]))
        uid = db.execute("SELECT id FROM users WHERE username=%s", (name,)).fetchone()["id"]
        db.execute("INSERT INTO user_roles (user_id, role_key) VALUES (%s, 'employee')", (uid,))
        db.commit()
    finally:
        db.close()
    yield {"id": uid, "username": name, "email": f"{name}@example.test"}
    db = database.get_db()
    try:
        db.execute("DELETE FROM password_reset_tokens WHERE user_id=%s", (uid,))
        db.execute("DELETE FROM sessions WHERE user_id=%s", (uid,))
        # The reset's audit rows keep the person; the account is retired, not deleted.
        db.execute("UPDATE users SET is_active=0 WHERE id=%s", (uid,))
        db.commit()
    finally:
        db.close()


def test_a_person_resets_a_forgotten_password_and_signs_in_with_the_new_one(page, live_app, mailbox, person,
                                                                            run_axe):
    problems = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.context.clear_cookies()

    page.goto(f"{live_app}/login")
    page.get_by_role("link", name="Forgot password?").click()
    page.wait_for_load_state("networkidle")
    assert page.url.endswith("/forgot-password")
    page.get_by_label("Email address").fill(person["email"])
    page.get_by_role("button", name="Send the link").click()
    page.wait_for_load_state("networkidle")
    assert "Check your email" in page.locator("h1").inner_text()

    deadline = time.time() + 10
    while not mailbox and time.time() < deadline:
        time.sleep(0.1)
    (message,) = mailbox
    link = re.search(r"(http://\S+/reset-password#[A-Za-z0-9_-]+)", message["body_text"]).group(1)
    token = link.split("#", 1)[1]

    page.goto(link)
    page.wait_for_load_state("networkidle")
    assert page.url == f"{live_app}/reset-password", "the token leaves the address bar"
    assert page.locator("#resetToken").input_value() == token
    assert run_axe() == []

    page.get_by_label("New password", exact=True).fill("short")
    page.get_by_label("Repeat the new password").fill("short")
    page.get_by_role("button", name="Set the new password").click()
    page.wait_for_load_state("networkidle")
    assert "at least 8 characters" in page.locator(".login-error").inner_text()

    page.get_by_label("New password", exact=True).fill(NEW)
    page.get_by_label("Repeat the new password").fill(NEW)
    page.get_by_role("button", name="Set the new password").click()
    page.wait_for_load_state("networkidle")
    assert "Your password is changed" in page.locator("h1").inner_text()

    page.goto(f"{live_app}/login")
    page.fill("#username", person["username"])
    page.fill("#password", NEW)
    page.click("#submitBtn")
    page.wait_for_load_state("networkidle")
    assert "/login" not in page.url, "the new password signs in"
    assert problems == [], problems
