"""
Launcher sub-router: Authentication — Login, Logout, Change Password, /api/auth/me.
"""
import hashlib
import hmac
import re
import secrets
from fastapi import APIRouter, Request, Form
from core.sanitize import sanitize_str as _s
from fastapi.responses import HTMLResponse, RedirectResponse

from modules.launcher._route_helpers import (
    _JSONResp, require_auth, get_current_user, generate_csrf_token,
    validate_csrf, check_rate_limit, record_failed_login, clear_login_attempts,
    log_audit, authenticate_user, create_session, destroy_session,
    hash_password, verify_password, _must_change_pw,
    settings, templates, shell_templates, shell_ctx, get_db,
)
from modules.sentinel.data_service import get_setting  # org policy (settings table)
from core.mfa import mfa_required_for
from core.best_effort import swallowed
from core.auth import rotate_session_in_db
from core.timeutils import utcnow
from database import tenant_context

router = APIRouter()

_SECURE = not settings.DEBUG  # Require HTTPS cookies in production


def _pw_change_csrf(request: Request) -> str:
    """Derive a CSRF token for the change-password page from the session cookie.

    Uses HMAC so the token is bound to the session without needing a separate
    CSRF cookie — avoids breakage when the cookie is stripped by a proxy or
    lost in the redirect chain.
    """
    session_tok = request.cookies.get(settings.SESSION_COOKIE_NAME, "")
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"change-password:{session_tok}".encode(),
        hashlib.sha256,
    ).hexdigest()


# ── Password complexity ─────────────────────────────────────────────────────

_PW_MIN_LEN = 8
_PW_RULES = [
    (r"[A-Z]", "at least one uppercase letter"),
    (r"[a-z]", "at least one lowercase letter"),
    (r"[0-9]", "at least one digit"),
    (r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>/?]", "at least one special character"),
]


def _validate_password(pw: str) -> str | None:
    """Return an error message if pw is weak, else None."""
    if len(pw) < _PW_MIN_LEN:
        return f"Password must be at least {_PW_MIN_LEN} characters."
    for pattern, desc in _PW_RULES:
        if not re.search(pattern, pw):
            return f"Password must contain {desc}."
    return None


# ── Login ────────────────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    user = await get_current_user(request)
    if user:
        return RedirectResponse("/", status_code=303)
    csrf = generate_csrf_token()
    response = templates.TemplateResponse(request, "login.html", _login_ctx(csrf))
    response.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


def _login_ctx(csrf: str, error: str | None = None) -> dict:
    return {
        "error": error,
        "csrf_token": csrf,
        "posthog_api_key": settings.POSTHOG_API_KEY,
        "posthog_host": settings.POSTHOG_HOST,
    }


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request,
                       username: str = Form(...),
                       password: str = Form(...),
                       csrf_token: str = Form("")):
    # CSRF check
    if not validate_csrf(request, csrf_token):
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "login.html",
                                          _login_ctx(csrf, "Invalid request. Please try again."))
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    # Rate limit
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(client_ip):
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "login.html",
                                          _login_ctx(csrf, "Too many login attempts. Please wait 5 minutes."))
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    username = _s(username)
    user = authenticate_user(username, password)
    if not user:
        record_failed_login(client_ip)
        log_audit(None, "platform", "login_failed",
                  details=f"username={username}", ip=client_ip)
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "login.html",
                                          _login_ctx(csrf, "Invalid username or password."))
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    # Successful login — clear rate limit history for this IP
    clear_login_attempts(client_ip)

    from core import mfa as mfa_helper
    enrolled = mfa_helper.is_enabled(user["id"])
    # Org policy can require MFA even if the user hasn't opted in.
    with tenant_context(user.get("org_id"), user.get("org_slug"),
                        is_super_admin=bool(user.get("is_super_admin"))):
        policy = (get_setting("security.require_mfa", "off") or "off").strip().lower()
    policy_requires = (not enrolled) and mfa_required_for(user, policy)
    needs_mfa = enrolled or policy_requires

    token = create_session(
        user["id"], ip=client_ip,
        user_agent=request.headers.get("user-agent", ""),
        mfa_pending=needs_mfa,
    )
    log_audit(user, "platform", "login_pending_mfa" if needs_mfa else "login",
              details=f"mfa_policy={policy}" if policy_requires else None,
              ip=client_ip)

    if needs_mfa:
        # If the user hasn't actually enrolled yet (policy-enforced), send them
        # to setup rather than the verify page (which would bounce them home).
        target = "/mfa/setup" if policy_requires else "/mfa/verify"
    elif user.get("must_change_password"):
        target = "/change-password"
    else:
        target = "/"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        settings.SESSION_COOKIE_NAME, token,
        httponly=True, samesite="strict", path="/",
        secure=_SECURE, max_age=settings.SESSION_MAX_AGE,
    )
    return response


# ── Logout ───────────────────────────────────────────────────────────────────

@router.post("/logout")
@require_auth
async def logout(request: Request):
    """POST-only logout to prevent CSRF-based logouts."""
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    user = request.state.user
    log_audit(user, "platform", "logout",
              ip=request.client.host if request.client else "")
    destroy_session(token)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(settings.SESSION_COOKIE_NAME, path="/", samesite="strict", secure=_SECURE)
    return response


@router.get("/logout")
async def logout_get(request: Request):
    """GET /logout — redirect to login without destroying the session.

    Destroying the session on GET is vulnerable to logout-CSRF via <img> tags.
    Users must POST to /logout (from the sidebar button) to actually sign out.
    """
    return RedirectResponse("/login", status_code=303)


# ── Profile Page ─────────────────────────────────────────────────────────────

@router.get("/profile", response_class=HTMLResponse)
@require_auth
async def profile_page(request: Request):
    user = request.state.user
    db = get_db()
    try:
        # Only this user's live, fully signed-in sessions; the token column is never read.
        sessions = db.execute(
            "SELECT created_at, expires_at, ip_address, user_agent FROM sessions "
            "WHERE user_id = %s AND expires_at > %s AND COALESCE(mfa_pending, 0) = 0 "
            "ORDER BY created_at DESC LIMIT 10",
            (user["id"], utcnow().isoformat()),
        ).fetchall()
        session_count = len(sessions)
    except Exception:
        swallowed("profile_page (sessions)")
        sessions = []
        session_count = 0
    finally:
        db.close()
    ctx = shell_ctx(request, active_module="platform", active_section="profile", show_sidebar=False)
    ctx["profile_user"] = user
    ctx["sessions"] = [dict(s) for s in sessions]
    ctx["session_count"] = session_count
    return shell_templates.TemplateResponse(request, "profile.html", ctx)


# ── Email preference ────────────────────────────────────────────────────────

_EMAIL_PREFS = {"action": "email.action", "mode": "email.mode", "weekly": "email.weekly", "quiet": "email.quiet",
                "utc_offset": "email.utc_offset"}


def _email_preferences(uid: int) -> dict:
    from core import email_outbox
    db = get_db()
    try:
        prefs = email_outbox.preferences(db, uid)
    finally:
        db.close()
    quiet = prefs["quiet"]
    return {"action": prefs["action"], "mode": prefs["mode"], "weekly": prefs["weekly"],
            "quiet": {"start": f"{quiet[0] // 60:02d}:{quiet[0] % 60:02d}", "end": f"{quiet[1] // 60:02d}:{quiet[1] % 60:02d}"}
            if quiet else None, "utc_offset": prefs["utc_offset"]}


@router.get("/api/my-email-preferences")
@require_auth
async def api_my_email_preferences(request: Request):
    """What this person chose about their mail. Critical deadline alerts for the people named to receive them, and
    delivery problems for administrators, are not affected by any of it (06 section 3). Everything stays in the app."""
    return _JSONResp(_email_preferences(request.state.user["id"]))


def _clean_time(value) -> str:
    text = str(value or "").strip()
    try:
        hour, minute = text.split(":", 1)
        hour, minute = int(hour), int(minute)
    except ValueError:
        raise ValueError("Times are written as HH:MM.") from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Times are written as HH:MM.")
    return f"{hour:02d}:{minute:02d}"


@router.put("/api/my-email-preferences")
@require_auth
async def api_my_email_preferences_put(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _JSONResp({"error": "Invalid JSON body"}, status_code=400)
    if not isinstance(body, dict) or not body:
        return _JSONResp({"error": "Send the choices to change"}, status_code=400)
    unknown = sorted(set(body) - set(_EMAIL_PREFS))
    if unknown:
        return _JSONResp({"error": f"Unknown choice: {', '.join(unknown)}"}, status_code=400)
    values = {}
    try:
        if "action" in body:
            if not isinstance(body["action"], bool):
                raise ValueError("action must be true or false")
            values["email.action"] = "on" if body["action"] else "off"
        if "weekly" in body:
            if not isinstance(body["weekly"], bool):
                raise ValueError("weekly must be true or false")
            values["email.weekly"] = "on" if body["weekly"] else "off"
        if "mode" in body:
            if body["mode"] not in ("immediate", "daily"):
                raise ValueError("mode must be immediate or daily")
            values["email.mode"] = body["mode"]
        if "utc_offset" in body:
            offset = body["utc_offset"]
            if isinstance(offset, bool) or not isinstance(offset, int) or offset % 15 or not -720 <= offset <= 840:
                raise ValueError("utc_offset is minutes from UTC, in steps of 15, between -720 and 840")
            values["email.utc_offset"] = str(offset)
        if "quiet" in body:
            quiet = body["quiet"]
            if quiet is None:
                values["email.quiet"] = ""
            elif isinstance(quiet, dict) and set(quiet) == {"start", "end"}:
                start, end = _clean_time(quiet["start"]), _clean_time(quiet["end"])
                if start == end:
                    raise ValueError("Quiet hours must start and end at different times.")
                values["email.quiet"] = f"{start}-{end}"
            else:
                raise ValueError("quiet is null or {start, end}")
    except ValueError as exc:
        return _JSONResp({"error": str(exc)}, status_code=400)
    uid = request.state.user["id"]
    db = get_db()
    try:
        for key, value in values.items():
            db.execute(
                "INSERT INTO user_preferences (user_id, pref_key, pref_value, updated_at) "
                "VALUES (%s, %s, %s, CURRENT_TIMESTAMP) "
                "ON CONFLICT(user_id, pref_key) DO UPDATE SET pref_value = excluded.pref_value, "
                "updated_at = excluded.updated_at", (uid, key, value))
        db.commit()
    finally:
        db.close()
    return _JSONResp(_email_preferences(uid))


# ── Change Password ─────────────────────────────────────────────────────────

@router.get("/change-password", response_class=HTMLResponse)
@require_auth
async def change_password_page(request: Request):
    user = request.state.user
    csrf = _pw_change_csrf(request)
    ctx = shell_ctx(request, active_module="platform", active_section="", show_sidebar=False)
    ctx["forced"] = _must_change_pw(user["id"])
    ctx["csrf_token"] = csrf
    response = shell_templates.TemplateResponse(request, "change_password.html", ctx)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


@router.post("/change-password", response_class=HTMLResponse)
@require_auth
async def change_password_submit(request: Request,
                                  current_password: str = Form(""),
                                  new_password: str = Form(...),
                                  confirm_password: str = Form(...),
                                  csrf_token: str = Form("")):
    user = request.state.user
    forced = _must_change_pw(user["id"])
    ctx = shell_ctx(request, active_module="platform", active_section="", show_sidebar=False)
    ctx["forced"] = forced

    # CSRF: token is derived from the session cookie via HMAC, so no separate
    # CSRF cookie is needed and cookie-delivery issues can't break this.
    expected_csrf = _pw_change_csrf(request)
    if not secrets.compare_digest(expected_csrf, csrf_token or ""):
        ctx["csrf_token"] = expected_csrf
        ctx["error"] = "Invalid request. Please try again."
        resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    # Re-derive for re-renders on later validation errors.
    csrf = expected_csrf
    ctx["csrf_token"] = csrf

    if not forced and not check_rate_limit(f"pw:{user['id']}"):
        ctx["error"] = "Too many failed attempts. Please wait 5 minutes."
        resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    if new_password != confirm_password:
        ctx["error"] = "The two new password fields don't match."
        resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    # Password complexity check
    pw_error = _validate_password(new_password)
    if pw_error:
        ctx["error"] = pw_error
        resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return resp

    db = get_db()
    try:
        row = db.execute(
            "SELECT password_hash FROM users WHERE id=%s", (int(user["id"]),)
        ).fetchone()
        if not forced:
            if not current_password or not verify_password(current_password, row["password_hash"]):
                record_failed_login(f"pw:{user['id']}")
                ctx["error"] = "Current password is incorrect."
                resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
                resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
                return resp

        # Prevent reusing the same password
        if verify_password(new_password, row["password_hash"]):
            ctx["error"] = "New password must be different from your current password."
            resp = shell_templates.TemplateResponse(request, "change_password.html", ctx)
            resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
            return resp

        db.execute(
            "UPDATE users SET password_hash=%s, must_change_password=0 WHERE id=%s",
            (hash_password(new_password), int(user["id"])),
        )
        new_token = rotate_session_in_db(
            db, int(user["id"]), request.cookies.get(settings.SESSION_COOKIE_NAME, ""),
        )
        db.commit()
        clear_login_attempts(f"pw:{user['id']}")
        log_audit(user, "platform", "Changed own password",
                  "user", user["id"])
    finally:
        db.close()

    response = RedirectResponse("/", status_code=303)
    response.set_cookie(settings.SESSION_COOKIE_NAME, new_token, httponly=True,
                        samesite="strict", path="/", secure=_SECURE,
                        max_age=settings.SESSION_MAX_AGE)
    return response


# ── Self-service password reset (E1) ───────────────────────────────────────
# plans/2026-12-holistic-build-and-assurance-plan.md section 7.4. The request page answers the same way for any
# well-formed address and does the work after the reply; the token lives in the link's URL fragment and only its
# digest is stored (core/password_reset.py).

def _reset_page(request: Request, mode: str, csrf: str = "", **extra):
    from core.password_reset import TOKEN_TTL_MINUTES
    ctx = {"mode": mode, "csrf_token": csrf, "ttl_minutes": TOKEN_TTL_MINUTES, **extra}
    resp = templates.TemplateResponse(request, "password_reset.html", ctx)
    if csrf:
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="strict", path="/", max_age=3600, secure=_SECURE)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    # same-origin, not no-referrer: with no-referrer a browser posts the form with "Origin: null", which the
    # origin guard refuses. Nothing goes to another site, and the token sits in the fragment, never in a Referer.
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    if await get_current_user(request):
        return RedirectResponse("/", status_code=303)
    return _reset_page(request, "request", generate_csrf_token())


@router.post("/forgot-password", response_class=HTMLResponse)
async def forgot_password_submit(request: Request, email: str = Form(""), csrf_token: str = Form("")):
    from starlette.background import BackgroundTask
    from core.email import valid_address
    from core.password_reset import email_digest, request_reset
    if not validate_csrf(request, csrf_token):
        return _reset_page(request, "request", generate_csrf_token(), error="Invalid request. Please try again.")
    client_ip = request.client.host if request.client else "unknown"
    email = (email or "").strip()
    if not valid_address(email):
        return _reset_page(request, "request", generate_csrf_token(), error="Enter a valid email address.")
    keys = (f"pwreset-ip:{client_ip}", f"pwreset-addr:{email_digest(email)}")
    if not all(check_rate_limit(k) for k in keys):
        return _reset_page(request, "request", generate_csrf_token(),
                           error="Too many reset requests. Please wait 5 minutes.")
    for key in keys:
        record_failed_login(key)
    # The same page whatever the address; the lookup and the mail happen after the reply.
    resp = _reset_page(request, "sent")
    resp.background = BackgroundTask(request_reset, email, client_ip)
    return resp


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request):
    return _reset_page(request, "set", generate_csrf_token())


@router.post("/reset-password", response_class=HTMLResponse)
async def reset_password_submit(request: Request, token: str = Form(""), new_password: str = Form(""),
                                confirm_password: str = Form(""), csrf_token: str = Form("")):
    from starlette.concurrency import run_in_threadpool
    from core.password_reset import INVALID_LINK, ResetRefused, complete_reset
    token = (token or "").strip()
    if not validate_csrf(request, csrf_token):
        return _reset_page(request, "set", generate_csrf_token(), token=token,
                           error="Invalid request. Please try again.")
    client_ip = request.client.host if request.client else "unknown"
    key = f"pwreset-use:{client_ip}"
    if not check_rate_limit(key):
        return _reset_page(request, "set", generate_csrf_token(), token=token,
                           error="Too many attempts. Please wait 5 minutes.")
    if not token:
        return _reset_page(request, "invalid", error=INVALID_LINK)
    if new_password != confirm_password:
        return _reset_page(request, "set", generate_csrf_token(), token=token,
                           error="The two new password fields don't match.")
    if len(new_password) > 200:
        return _reset_page(request, "set", generate_csrf_token(), token=token,
                           error="Use at most 200 characters.")
    pw_error = _validate_password(new_password)
    if pw_error:
        return _reset_page(request, "set", generate_csrf_token(), token=token, error=pw_error)
    try:
        await run_in_threadpool(complete_reset, token, new_password, client_ip)
    except ResetRefused as exc:
        record_failed_login(key)
        if str(exc) == INVALID_LINK:
            return _reset_page(request, "invalid", error=INVALID_LINK)
        return _reset_page(request, "set", generate_csrf_token(), token=token, error=str(exc))
    resp = _reset_page(request, "done")
    resp.delete_cookie(settings.SESSION_COOKIE_NAME, path="/")
    return resp


# ── Auth API ────────────────────────────────────────────────────────────────

@router.get("/api/auth/me")
@require_auth
async def api_auth_me(request: Request):
    """Return current user info as JSON."""
    u = request.state.user
    return _JSONResp({
        "id": u["id"],
        "username": u["username"],
        "full_name": u.get("full_name", ""),
        "email": u.get("email", ""),
        "avatar_initials": u.get("avatar_initials", ""),
    })


# ── Two-Factor Authentication ───────────────────────────────────────────────

from core import mfa as mfa_helper
from core.auth import promote_mfa_session


@router.get("/mfa/verify", response_class=HTMLResponse)
async def mfa_verify_page(request: Request):
    user = await get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not user.get("mfa_pending"):
        return RedirectResponse("/", status_code=303)
    if not mfa_helper.is_enabled(user["id"]):
        # Pending because the organization requires MFA, not because it is enrolled: no code can match yet.
        return RedirectResponse("/mfa/setup", status_code=303)
    csrf = generate_csrf_token()
    resp = templates.TemplateResponse(request, "mfa_verify.html", {
        "csrf_token": csrf,
    })
    resp.set_cookie("csrf_token", csrf, httponly=True, samesite="lax",
                    path="/", max_age=3600, secure=_SECURE)
    return resp


@router.post("/mfa/verify", response_class=HTMLResponse)
async def mfa_verify_submit(request: Request,
                             code: str = Form(...),
                             csrf_token: str = Form("")):
    user = await get_current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if not user.get("mfa_pending"):
        return RedirectResponse("/", status_code=303)

    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(f"mfa:{client_ip}"):
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "mfa_verify.html", {
            "csrf_token": csrf,
            "error": "Too many failed attempts. Please wait 5 minutes.",
        })
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="lax",
                        path="/", max_age=3600, secure=_SECURE)
        return resp

    if not validate_csrf(request, csrf_token):
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "mfa_verify.html", {
            "csrf_token": csrf,
            "error": "Invalid request. Please try again.",
        })
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="lax",
                        path="/", max_age=3600, secure=_SECURE)
        return resp

    if not mfa_helper.verify_code(user["id"], code):
        record_failed_login(f"mfa:{client_ip}")
        csrf = generate_csrf_token()
        resp = templates.TemplateResponse(request, "mfa_verify.html", {
            "csrf_token": csrf,
            "error": "That code didn't match. Try again or use a backup code.",
        })
        resp.set_cookie("csrf_token", csrf, httponly=True, samesite="lax",
                        path="/", max_age=3600, secure=_SECURE)
        return resp

    clear_login_attempts(f"mfa:{client_ip}")
    token = request.cookies.get(settings.SESSION_COOKIE_NAME, "")
    promote_mfa_session(token)
    log_audit(user, "platform", "mfa_verified", "user", user["id"])
    target = "/change-password" if user.get("must_change_password") else "/"
    return RedirectResponse(target, status_code=303)


@router.get("/mfa/setup", response_class=HTMLResponse)
@require_auth
async def mfa_setup_page(request: Request):
    user = request.state.user
    if user.get("mfa_pending") and mfa_helper.is_enabled(user["id"]):
        return RedirectResponse("/mfa/verify", status_code=303)
    csrf = generate_csrf_token()
    ctx = shell_ctx(request, active_module="platform", active_section="security")
    ctx["csrf_token"] = csrf
    ctx["mfa_active"] = mfa_helper.is_enabled(user["id"])
    policy = (get_setting("security.require_mfa", "off") or "off").strip().lower()
    ctx["mfa_required_by_policy"] = mfa_required_for(user, policy)
    if ctx["mfa_active"]:
        row = mfa_helper.get_mfa_row(user["id"]) or {}
        ctx["enrolled_at"] = row.get("enrolled_at")
    elif not mfa_helper.encryption_ready():
        ctx["setup_unavailable"] = True
    else:
        pending_row = mfa_helper.get_mfa_row(user["id"])
        if request.query_params.get("bad") and pending_row:
            secret, codes = pending_row["totp_secret"], []
            ctx["backup_codes_saved"] = True
        else:
            secret, codes = mfa_helper.start_enrollment(user["id"])
        ctx["secret"] = secret
        ctx["qr"] = mfa_helper.qr_png_data_uri(user["username"], secret)
        ctx["backup_codes"] = codes
    resp = shell_templates.TemplateResponse(request, "mfa_setup.html", ctx)
    resp.set_cookie("csrf_token", csrf, httponly=True, samesite="lax",
                    path="/", max_age=3600, secure=_SECURE)
    return resp


@router.post("/mfa/enable", response_class=HTMLResponse)
@require_auth
async def mfa_enable_submit(request: Request,
                             code: str = Form(...),
                             csrf_token: str = Form("")):
    user = request.state.user
    if user.get("mfa_pending") and mfa_helper.is_enabled(user["id"]):
        return RedirectResponse("/mfa/verify", status_code=303)
    if not validate_csrf(request, csrf_token):
        return RedirectResponse("/mfa/setup", status_code=303)
    client_ip = request.client.host if request.client else "unknown"
    limit_key = f"mfa-enroll:{user['id']}:{client_ip}"
    if not check_rate_limit(limit_key):
        return RedirectResponse("/mfa/setup?bad=1", status_code=303)
    if mfa_helper.confirm_enrollment(user["id"], code):
        clear_login_attempts(limit_key)
        db = get_db()
        try:
            new_token = rotate_session_in_db(
                db, int(user["id"]), request.cookies.get(settings.SESSION_COOKIE_NAME, ""),
            )
            db.commit()
        finally:
            db.close()
        log_audit(user, "platform", "mfa_enabled", "user", user["id"])
        target = "/change-password" if user.get("must_change_password") else "/mfa/setup?ok=1"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(settings.SESSION_COOKIE_NAME, new_token, httponly=True,
                            samesite="strict", path="/", secure=_SECURE,
                            max_age=settings.SESSION_MAX_AGE)
        return response
    record_failed_login(limit_key)
    return RedirectResponse("/mfa/setup?bad=1", status_code=303)


@router.post("/mfa/disable", response_class=HTMLResponse)
@require_auth
async def mfa_disable_submit(request: Request,
                              password: str = Form(...),
                              csrf_token: str = Form("")):
    user = request.state.user
    if not validate_csrf(request, csrf_token):
        return RedirectResponse("/mfa/setup", status_code=303)
    policy = (get_setting("security.require_mfa", "off") or "off").strip().lower()
    if mfa_required_for(user, policy):
        return RedirectResponse("/mfa/setup", status_code=303)
    db = get_db()
    try:
        row = db.execute(
            "SELECT password_hash FROM users WHERE id=%s", (int(user["id"]),)
        ).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return RedirectResponse("/mfa/setup?badpw=1", status_code=303)
        db.execute("DELETE FROM user_mfa WHERE user_id=%s", (int(user["id"]),))
        new_token = rotate_session_in_db(
            db, int(user["id"]), request.cookies.get(settings.SESSION_COOKIE_NAME, ""),
        )
        db.commit()
    finally:
        db.close()
    log_audit(user, "platform", "mfa_disabled", "user", user["id"])
    response = RedirectResponse("/mfa/setup?off=1", status_code=303)
    response.set_cookie(settings.SESSION_COOKIE_NAME, new_token, httponly=True,
                        samesite="strict", path="/", secure=_SECURE,
                        max_age=settings.SESSION_MAX_AGE)
    return response
