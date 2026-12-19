"""Self-service password reset (plans/2026-12-holistic-build-and-assurance-plan.md, E1 and section 7.4).

A request names an email address. Whatever the address, the person sees the same page, and the work happens after the
reply, so neither the words nor the timing say whether an account exists. For an active account in an active
organization, a link is issued: 32 random bytes, of which only the SHA-256 digest is stored, valid for 20 minutes and
once. A newer link voids the older ones. The link carries the token in the URL fragment, so it never reaches a server
access log, a proxy or a Referer header; the page's script moves it into the form.

Using the link checks that the account still has the address the link was sent to, sets the new password, clears a
forced change, voids every other link and ends every session, in one transaction. The conditional update that consumes
the token makes a second, concurrent use fail. Sign-in afterwards is unchanged: MFA is still asked for.

The reset message is built here, not in core.email_templates, and is sent directly, not through the outbox: the
catalogue promises that no message carries a token, and the outbox stores what it sends.
"""
from __future__ import annotations

import hashlib
import html
import logging
import secrets
from datetime import timedelta

from core.timeutils import to_dt, utcnow

log = logging.getLogger("oneforall.password_reset")

TOKEN_TTL_MINUTES = 20
MAX_LINKS_PER_HOUR = 3
RESET_ROUTE = "/reset-password"
_TOKEN_MAX = 200


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def email_digest(email: str) -> str:
    return _digest((email or "").strip().lower())


def _stamp(moment) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def void_links_in_db(db, user_id: int) -> int:
    """Void every unused link of the account. The caller commits, with the change that made them stale."""
    return db.execute("UPDATE password_reset_tokens SET used_at=%s WHERE user_id=%s AND used_at IS NULL",
                      (_stamp(utcnow()), int(user_id))).rowcount


def _audit(db, user, action: str, details: str, ip: str) -> None:
    """An audit row in the account's organization, so its administrators see it. Never the token, never an address."""
    db.execute(
        "INSERT INTO audit_log (user_id, username, module, action, entity_type, entity_id, details, ip_address, "
        "org_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (user["id"] if user else None, user["username"] if user else "system", "platform", action,
         "user", user["id"] if user else 0, details, ip, user["org_id"] if user else None))


def _eligible(db, user) -> bool:
    if not user["is_active"] or user["deleted_at"]:
        return False
    if user["org_id"]:
        org = db.execute("SELECT status FROM organizations WHERE id=%s", (user["org_id"],)).fetchone()
        if (not org or org["status"] != "active") and not user["is_super_admin"]:
            return False
    return True


def reset_message(link: str) -> dict:
    """Subject, text and HTML of the reset mail. It names no account and says what to do if it was not asked for."""
    minutes = TOKEN_TTL_MINUTES
    lead = (f"Someone asked to reset the password of the ThemisIQ account that uses this email address. "
            f"The link below works once, for {minutes} minutes.")
    ignore = "If you did not ask for this, ignore this message: your password stays as it is."
    esc = html.escape
    body = (
        '<div style="font-family:Segoe UI,Arial,sans-serif;max-width:560px;margin:0 auto;padding:20px;color:#1e293b">'
        '<div style="font-size:12px;font-weight:700;letter-spacing:.06em;color:#64748b">THEMISIQ</div>'
        f'<p style="font-size:15px;line-height:1.6">{esc(lead)}</p>'
        f'<p><a href="{esc(link, quote=True)}" style="display:inline-block;background:#1e3a8a;color:#ffffff;'
        'padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:600">Choose a new password</a></p>'
        f'<p style="font-size:15px;line-height:1.6">{esc(ignore)}</p>'
        '<p style="font-size:12px;color:#64748b;border-top:1px solid #e2e8f0;padding-top:10px">'
        'This is an operational message from ThemisIQ. Do not reply to it.</p></div>')
    text = (f"{lead}\n\nChoose a new password: {link}\n\n{ignore}\n\n"
            "This is an operational message from ThemisIQ. Do not reply to it.\n")
    return {"subject": "ThemisIQ: reset your password", "html": body, "text": text}


def request_reset(email: str, ip: str = "") -> list[str]:
    """Issue and send a link for each eligible account with this address. Runs after the reply has gone.

    Returns the outcome per matching account (for tests and the audit log); the person never sees it."""
    from core.email import app_origin, send_email, valid_address
    from database import get_db_bypass_rls

    email = (email or "").strip()
    if not valid_address(email):
        return []
    outcomes: list[str] = []
    db = get_db_bypass_rls()
    try:
        users = db.execute(
            "SELECT id, username, email, org_id, is_active, deleted_at, COALESCE(is_super_admin, 0) AS is_super_admin "
            "FROM users WHERE LOWER(email)=LOWER(%s) ORDER BY id LIMIT 2", (email,)).fetchall()
        if not users:
            _audit(db, None, "password_reset_requested", "outcome=no_account", ip)
            db.commit()
            return ["no_account"]
        for user in users:
            if not _eligible(db, user):
                outcome = "not_eligible"
            else:
                now = utcnow()
                recent = db.execute(
                    "SELECT COUNT(*) AS n FROM password_reset_tokens WHERE user_id=%s AND created_at >= %s",
                    (user["id"], _stamp(now - timedelta(hours=1)))).fetchone()["n"]
                origin = app_origin()
                if recent >= MAX_LINKS_PER_HOUR:
                    outcome = "capped"
                elif not origin:
                    outcome = "no_app_url"  # never a link built from the request Host
                else:
                    token = secrets.token_urlsafe(32)
                    void_links_in_db(db, user["id"])
                    db.execute(
                        "INSERT INTO password_reset_tokens (token_hash, user_id, email_hash, created_at, expires_at) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (_digest(token), user["id"], email_digest(user["email"]), _stamp(now),
                         _stamp(now + timedelta(minutes=TOKEN_TTL_MINUTES))))
                    db.commit()
                    msg = reset_message(f"{origin}{RESET_ROUTE}#{token}")
                    result = send_email(to=user["email"], subject=msg["subject"], body_html=msg["html"],
                                        body_text=msg["text"])
                    outcome = f"sent:{result.get('status') or 'failed'}"
            _audit(db, user, "password_reset_requested", f"outcome={outcome}", ip)
            db.commit()
            outcomes.append(outcome)
        return outcomes
    except Exception as exc:
        db.rollback()
        log.error("Password reset request could not be completed (%s)", type(exc).__name__)
        return outcomes + ["error"]
    finally:
        db.close()


class ResetRefused(ValueError):
    """The link cannot be used. The message is safe to show: it says nothing about the account."""


INVALID_LINK = "This reset link is invalid or has expired. Ask for a new one."


def complete_reset(token: str, new_password: str, ip: str = "") -> int:
    """Use a link: set the password and end every session. Returns the account id; raises ResetRefused.

    The caller has already checked the password rules and that both fields match."""
    from core.auth import hash_password, verify_password
    from database import get_db_bypass_rls

    if not isinstance(token, str) or not token or len(token) > _TOKEN_MAX:
        raise ResetRefused(INVALID_LINK)
    db = get_db_bypass_rls()
    try:
        row = db.execute(
            "SELECT t.id AS token_id, t.email_hash, t.expires_at, t.used_at, u.id, u.username, u.email, u.org_id, "
            "u.is_active, u.deleted_at, u.password_hash, COALESCE(u.is_super_admin, 0) AS is_super_admin "
            "FROM password_reset_tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash=%s",
            (_digest(token),)).fetchone()
        if (not row or row["used_at"] or to_dt(row["expires_at"]) < utcnow() or not _eligible(db, row)
                or not secrets.compare_digest(row["email_hash"], email_digest(row["email"]))):
            raise ResetRefused(INVALID_LINK)
        if verify_password(new_password, row["password_hash"]):
            raise ResetRefused("Choose a password different from your current one.")
        consumed = db.execute("UPDATE password_reset_tokens SET used_at=%s WHERE id=%s AND used_at IS NULL",
                              (_stamp(utcnow()), row["token_id"])).rowcount
        if consumed != 1:
            raise ResetRefused(INVALID_LINK)
        db.execute("UPDATE users SET password_hash=%s, must_change_password=0 WHERE id=%s",
                   (hash_password(new_password), row["id"]))
        void_links_in_db(db, row["id"])
        db.execute("DELETE FROM sessions WHERE user_id=%s", (row["id"],))
        _audit(db, row, "password_reset_completed", "sessions ended", ip)
        db.commit()
        return int(row["id"])
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
