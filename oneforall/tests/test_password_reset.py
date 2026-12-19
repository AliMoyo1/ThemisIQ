"""Self-service password reset (plans/2026-12-holistic-build-and-assurance-plan.md E1, section 7.4).

The request page answers the same way whether or not an account uses the address. A link is mailed only for an active
account in an active organization, from the configured HTTPS origin, with its token in the fragment; only the token's
digest is stored. A link works once, for 20 minutes, for the address it was sent to; using it sets the password and ends
every session; a newer link, an administrator's reset or an email change voids it.
"""
import re
from datetime import timedelta

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from config import settings
from core import email as mail
from core import password_reset as pr
from core.auth import create_session, hash_password, verify_password
from core.timeutils import utcnow

OLD = "Old-Passw0rd!"
NEW = "New-Passw0rd!"


@pytest.fixture
def reset(test_db, monkeypatch):
    from core import middleware
    from modules.launcher.routes import router as launcher_router
    middleware._login_attempts.clear()
    sent = []

    def capture(**kwargs):
        sent.append(kwargs)
        return {"status": mail.STATUS_ACCEPTED, "ok": True, "provider": "fake"}

    monkeypatch.setattr(mail, "send_email", capture)
    monkeypatch.setenv("APP_URL", "https://app.example.test")
    test_db.execute("INSERT INTO organizations (id, name, slug) VALUES (1, 'org', 'org')")
    test_db.execute("INSERT INTO organizations (id, name, slug, status) VALUES (2, 'gone', 'gone', 'suspended')")
    test_db.commit()

    def person(name, org=1, active=1):
        test_db.execute("INSERT INTO users (username, email, full_name, password_hash, org_id, is_active, "
                        "must_change_password) VALUES (%s,%s,%s,%s,%s,%s,1)",
                        (name, f"{name}@example.test", name.title(), hash_password(OLD), org, active))
        test_db.commit()
        return test_db.execute("SELECT id FROM users WHERE username=%s", (name,)).fetchone()["id"]

    app = FastAPI()
    app.include_router(launcher_router)
    client = TestClient(app, base_url="http://testserver", follow_redirects=False)
    yield type("World", (), {"db": test_db, "sent": sent, "person": staticmethod(person), "client": client})
    middleware._login_attempts.clear()


def _csrf(client, path):
    page = client.get(path)
    assert page.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)


def _ask(w, email):
    return w.client.post("/forgot-password", data={"email": email, "csrf_token": _csrf(w.client, "/forgot-password")})


def _token(message):
    return re.search(r"/reset-password#([A-Za-z0-9_-]+)", message["body_text"]).group(1)


def _use(w, token, password=NEW, confirm=None):
    return w.client.post("/reset-password", data={
        "token": token, "new_password": password, "confirm_password": confirm or password,
        "csrf_token": _csrf(w.client, "/reset-password")})


def _hash(w, uid):
    return w.db.execute("SELECT password_hash FROM users WHERE id=%s", (uid,)).fetchone()["password_hash"]


def test_known_and_unknown_addresses_get_the_same_page_and_only_the_account_is_mailed(reset):
    w = reset
    w.person("ruvimbo")
    known, unknown = _ask(w, "ruvimbo@example.test"), _ask(w, "nobody@example.test")
    assert known.status_code == unknown.status_code == 200
    assert known.text == unknown.text and "Check your email" in known.text
    (message,) = w.sent
    assert message["to"] == "ruvimbo@example.test"
    assert message["body_text"].count("https://app.example.test/reset-password#") == 1
    assert "ruvimbo" not in message["subject"] + message["body_text"].lower(), "the mail names no account"
    token = _token(message)
    stored = w.db.execute("SELECT token_hash FROM password_reset_tokens").fetchall()
    assert len(stored) == 1 and stored[0]["token_hash"] != token and token not in stored[0]["token_hash"]
    audit = " ".join(r["details"] or "" for r in w.db.execute("SELECT details FROM audit_log").fetchall())
    assert token not in audit and "example.test" not in audit


def test_the_pages_are_not_cached_send_no_referrer_elsewhere_and_load_no_analytics(reset):
    for path in ("/forgot-password", "/reset-password"):
        page = reset.client.get(path)
        assert page.headers["cache-control"].startswith("no-store")
        assert page.headers["referrer-policy"] == "same-origin"
        assert "posthog" not in page.text.lower() and "ph-key" not in page.text


def test_a_link_sets_the_password_ends_every_session_and_works_once(reset):
    w = reset
    uid = w.person("chipo")
    create_session(uid, ip="203.0.113.5")
    _ask(w, "chipo@example.test")
    token = _token(w.sent[0])
    done = _use(w, token)
    assert done.status_code == 200 and "Your password is changed" in done.text
    assert verify_password(NEW, _hash(w, uid)) and not verify_password(OLD, _hash(w, uid))
    assert w.db.execute("SELECT COUNT(*) AS n FROM sessions WHERE user_id=%s", (uid,)).fetchone()["n"] == 0
    assert w.db.execute("SELECT must_change_password FROM users WHERE id=%s", (uid,)).fetchone()[0] == 0
    again = _use(w, token, password="Another-Passw0rd!")
    assert "invalid or has expired" in again.text
    assert verify_password(NEW, _hash(w, uid))


def test_a_weak_or_unchanged_password_keeps_the_link_usable(reset):
    w = reset
    uid = w.person("farai")
    _ask(w, "farai@example.test")
    token = _token(w.sent[0])
    weak = _use(w, token, password="short")
    assert "at least 8 characters" in weak.text and f'value="{token}"' in weak.text
    mismatch = _use(w, token, password=NEW, confirm="Other-Passw0rd!")
    assert "don&#39;t match" in mismatch.text or "don't match" in mismatch.text
    same = _use(w, token, password=OLD)
    assert "different from your current one" in same.text
    assert w.db.execute("SELECT used_at FROM password_reset_tokens").fetchone()["used_at"] is None
    assert "Your password is changed" in _use(w, token).text and verify_password(NEW, _hash(w, uid))


def test_an_expired_link_is_refused(reset):
    w = reset
    uid = w.person("tatenda")
    _ask(w, "tatenda@example.test")
    w.db.execute("UPDATE password_reset_tokens SET expires_at=%s",
                 ((utcnow() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),))
    w.db.commit()
    assert "invalid or has expired" in _use(w, _token(w.sent[0])).text
    assert verify_password(OLD, _hash(w, uid))


def test_a_newer_link_an_admin_reset_or_an_email_change_voids_a_link(reset):
    w = reset
    uid = w.person("nyasha")
    _ask(w, "nyasha@example.test")
    _ask(w, "nyasha@example.test")
    first, second = _token(w.sent[0]), _token(w.sent[1])
    assert "invalid or has expired" in _use(w, first).text, "the newer link replaces the older"

    w.db.execute("UPDATE users SET email='nyasha.new@example.test' WHERE id=%s", (uid,))
    w.db.commit()
    assert "invalid or has expired" in _use(w, second).text, "an email change voids the link"

    w.db.execute("UPDATE users SET email='nyasha@example.test' WHERE id=%s", (uid,))
    w.db.commit()
    _ask(w, "nyasha@example.test")
    third = _token(w.sent[2])
    pr.void_links_in_db(w.db, uid)
    w.db.commit()
    assert "invalid or has expired" in _use(w, third).text, "an administrator's reset voids the link"
    assert verify_password(OLD, _hash(w, uid))


def test_no_link_for_an_inactive_account_or_a_suspended_organization(reset):
    w = reset
    w.person("left", active=0)
    w.person("suspended", org=2)
    assert pr.request_reset("left@example.test") == ["not_eligible"]
    assert pr.request_reset("suspended@example.test") == ["not_eligible"]
    assert w.sent == [] and w.db.execute("SELECT COUNT(*) AS n FROM password_reset_tokens").fetchone()["n"] == 0


def test_no_link_without_an_https_app_url(reset, monkeypatch):
    w = reset
    w.person("rudo")
    monkeypatch.setenv("APP_URL", "")
    monkeypatch.setattr(settings, "APP_URL", "", raising=False)
    assert pr.request_reset("rudo@example.test") == ["no_app_url"]
    assert w.sent == [] and w.db.execute("SELECT COUNT(*) AS n FROM password_reset_tokens").fetchone()["n"] == 0


def test_at_most_three_links_per_account_per_hour(reset):
    w = reset
    w.person("kuda")
    outcomes = [pr.request_reset("kuda@example.test")[0] for _ in range(4)]
    assert outcomes == ["sent:provider_accepted"] * 3 + ["capped"]
    assert len(w.sent) == 3


def test_requests_are_limited_per_address(reset):
    w = reset
    w.person("tino")
    for _ in range(5):
        assert "Check your email" in _ask(w, "tino@example.test").text
    assert "Too many reset requests" in _ask(w, "tino@example.test").text


def test_a_link_cannot_be_used_twice_even_when_both_uses_pass_the_first_check(reset, monkeypatch):
    """Two uses that both read the link as unused: the conditional update lets only one through."""
    w = reset
    uid = w.person("simba")
    _ask(w, "simba@example.test")
    token = _token(w.sent[0])
    pr.complete_reset(token, NEW)
    # Simulate the second use having read the row before the first committed: put used_at back for its read only.
    import database
    real = database.get_db_bypass_rls

    def stale_reads():
        conn = real()
        original = conn.execute

        def execute(sql, params=()):
            if sql.lstrip().startswith("SELECT t.id AS token_id"):
                row = original(sql, params).fetchone()
                fake = dict(row) | {"used_at": None}
                return type("R", (), {"fetchone": staticmethod(lambda: fake)})()
            return original(sql, params)

        conn.execute = execute
        return conn

    monkeypatch.setattr(database, "get_db_bypass_rls", stale_reads)
    with pytest.raises(pr.ResetRefused):
        pr.complete_reset(token, "Third-Passw0rd!")
    monkeypatch.setattr(database, "get_db_bypass_rls", real)
    assert verify_password(NEW, _hash(w, uid))


def test_a_signed_in_session_cookie_is_cleared_after_a_reset(reset):
    w = reset
    uid = w.person("anesu")
    pr.request_reset("anesu@example.test")
    w.client.cookies.set(settings.SESSION_COOKIE_NAME, create_session(uid, ip="203.0.113.6"))
    done = _use(w, _token(w.sent[0]))
    assert settings.SESSION_COOKIE_NAME in done.headers.get("set-cookie", "")
