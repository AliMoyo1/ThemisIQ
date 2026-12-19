"""
One For All — security middleware.

- Session-based auth dependency for FastAPI
- CSRF protection
- Security headers
- Rate limiting (login endpoint)
- Audit logging helper
"""
import hashlib
import hmac
import re
import time
import secrets
import uuid
from datetime import datetime
from collections import defaultdict
from functools import wraps
from typing import Optional

from fastapi import Request, Response, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse

from config import settings
from core.auth import get_session_user
from core.rbac import has_capability, is_read_only, read_only_may_send, user_modules
from database import get_db


# ── Paths exempt from forced password change ────────────────────────────────
_PW_CHANGE_EXEMPT = {"/change-password", "/logout", "/api/auth/me",
                     "/static", "/favicon.ico"}
_MFA_PENDING_EXEMPT = {"/mfa/verify", "/mfa/setup", "/mfa/enable",
                       "/logout", "/static", "/favicon.ico"}


def _password_change_allowed(user: dict, path: str) -> bool:
    return any(path.startswith(p) for p in _PW_CHANGE_EXEMPT) or (
        bool(user.get("mfa_pending")) and path in {"/mfa/setup", "/mfa/enable"}
    )


def _mfa_pending_response(path: str):
    """Where a session that has not finished two-step sign-in is sent. A page goes to the code page; a background
    API call gets a plain 401, because following the redirect would render the setup or code page, issue a new CSRF
    cookie (and on setup a new secret) and break the form the person is filling in."""
    if path.startswith("/api/"):
        return JSONResponse({"error": "Finish two-step sign-in first."}, status_code=401)
    return RedirectResponse("/mfa/verify", status_code=303)


# ── Auth dependency ──────────────────────────────────────────────────────────

async def get_current_user(request: Request) -> Optional[dict]:
    """Extract user from session cookie. Returns None if not logged in."""
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not token:
        return None
    return get_session_user(token)


def _refuse_read_only_write(request: Request, user: dict) -> None:
    """A read-only role (the external auditor) reads and comments but never files or changes a record. Checked here,
    in front of every signed-in route, so a route that forgets its own capability check cannot let one through."""
    if is_read_only(user) and not read_only_may_send(request.method, request.url.path):
        raise HTTPException(status_code=403, detail=READ_ONLY_REFUSAL)


READ_ONLY_REFUSAL = "Your role is read-only: you can read, ask questions and comment, but not file or change records."


def require_auth(func):
    """Decorator: redirect to login if not authenticated.
    Also enforces must_change_password and mfa_pending redirects."""
    @wraps(func)
    async def wrapper(request: Request, *args, **kwargs):
        user = await get_current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        path = request.url.path
        if user.get("mfa_pending") and not any(
            path.startswith(p) for p in _MFA_PENDING_EXEMPT
        ):
            return _mfa_pending_response(path)
        if user.get("must_change_password") and not _password_change_allowed(user, path):
            return RedirectResponse("/change-password", status_code=303)
        _refuse_read_only_write(request, user)
        request.state.user = user
        return await func(request, *args, **kwargs)
    return wrapper


def require_capability(*capabilities: str):
    """Decorator factory: require at least one of the given capabilities."""
    def decorator(func):
        @wraps(func)
        async def wrapper(request: Request, *args, **kwargs):
            user = await get_current_user(request)
            if not user:
                return RedirectResponse("/login", status_code=303)
            path = request.url.path
            if user.get("mfa_pending") and not any(
                path.startswith(p) for p in _MFA_PENDING_EXEMPT
            ):
                return _mfa_pending_response(path)
            if user.get("must_change_password") and not _password_change_allowed(user, path):
                return RedirectResponse("/change-password", status_code=303)
            if not any(has_capability(user, c) for c in capabilities):
                raise HTTPException(status_code=403, detail="Insufficient permissions")
            _refuse_read_only_write(request, user)
            # Licence check: a module capability requires the tenant licence too
            # (super admins bypass).
            if not user.get("is_super_admin"):
                licensed = user.get("licensed_modules")
                if licensed is not None:
                    licensed_set = set(licensed)
                    for cap in capabilities:
                        if cap.startswith("module.") and cap.endswith(".access"):
                            mod = cap.split(".")[1]
                            if mod not in licensed_set:
                                raise HTTPException(
                                    status_code=403,
                                    detail=f"Your organisation does not have a licence for the {mod.upper()} module.",
                                )
            request.state.user = user
            return await func(request, *args, **kwargs)
        return wrapper
    return decorator


def require_module(module: str):
    """Decorator: require access to a specific module."""
    return require_capability(f"module.{module}.access")


# ── CSRF Protection ──────────────────────────────────────────────────────────

def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def session_csrf_token(request: Request) -> str:
    """Derive a CSRF token from the session cookie via HMAC.

    The token is bound to the user's session, so an attacker without the
    session cookie cannot forge a valid token. This avoids breakage when
    a separate CSRF cookie is stripped by a proxy or lost in a redirect
    chain.
    """
    session_tok = request.cookies.get(settings.SESSION_COOKIE_NAME, "")
    if not session_tok:
        return ""
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"csrf:{session_tok}".encode(),
        hashlib.sha256,
    ).hexdigest()


def validate_csrf(request: Request, form_token: str) -> bool:
    """Validate a CSRF token from a form against the session.

    Accepts either a session-derived HMAC token (preferred) or the legacy
    double-submit cookie token. The HMAC path is robust against cookies
    being stripped by a proxy.
    """
    if not form_token:
        return False
    expected_hmac = session_csrf_token(request)
    if expected_hmac and secrets.compare_digest(expected_hmac, form_token):
        return True
    cookie_tok = request.cookies.get("csrf_token", "")
    if cookie_tok and secrets.compare_digest(cookie_tok, form_token):
        return True
    return False


# ── Rate Limiting ────────────────────────────────────────────────────────────

import logging as _log_rl
_rl_log = _log_rl.getLogger(__name__)

_login_attempts: dict[str, list[float]] = defaultdict(list)
_MAX_LOGIN_ATTEMPTS = 5
_WINDOW_SECONDS = 300  # 5 minutes
_LAST_CLEANUP = 0.0


def _use_db_rate_limit() -> bool:
    return settings.is_postgres()


def check_rate_limit(key: str) -> bool:
    """Return True if the request is allowed, False if rate-limited."""
    global _LAST_CLEANUP
    if not _use_db_rate_limit():
        now = time.time()
        if now - _LAST_CLEANUP > 600:
            stale = [k for k, v in _login_attempts.items()
                     if not v or now - v[-1] > _WINDOW_SECONDS]
            for k in stale:
                del _login_attempts[k]
            _LAST_CLEANUP = now
        _login_attempts[key] = [t for t in _login_attempts[key] if now - t < _WINDOW_SECONDS]
        return len(_login_attempts[key]) < _MAX_LOGIN_ATTEMPTS
    try:
        db = get_db()
        try:
            row = db.execute(
                "SELECT COUNT(*) FROM rate_limit_attempts"
                " WHERE key=%s AND attempted_at > NOW() - INTERVAL %s",
                (key, f"{_WINDOW_SECONDS} seconds"),
            ).fetchone()
            count = row[0] if row else 0
            db.execute(
                "DELETE FROM rate_limit_attempts"
                " WHERE attempted_at < NOW() - INTERVAL %s",
                (f"{_WINDOW_SECONDS * 2} seconds",),
            )
            db.commit()
            return count < _MAX_LOGIN_ATTEMPTS
        finally:
            db.close()
    except Exception:
        _rl_log.warning("[rate-limit] DB check failed, denying login attempt")
        return False


def record_failed_login(key: str):
    """Record a failed login attempt for rate-limiting purposes."""
    if not _use_db_rate_limit():
        _login_attempts[key].append(time.time())
        return
    try:
        db = get_db()
        try:
            db.execute("INSERT INTO rate_limit_attempts (key) VALUES (%s)", (key,))
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        _rl_log.warning("[rate-limit] DB record failed: %s", exc)
        _login_attempts[key].append(time.time())


def clear_login_attempts(key: str):
    """Clear rate limit history on successful login."""
    if not _use_db_rate_limit():
        _login_attempts.pop(key, None)
        return
    try:
        db = get_db()
        try:
            db.execute("DELETE FROM rate_limit_attempts WHERE key=%s", (key,))
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        _rl_log.warning("[rate-limit] DB clear failed: %s", exc)
        _login_attempts.pop(key, None)


# ── AI call rate limiting ─────────────────────────────────────────────────────

_AI_WINDOW_SECONDS = 3600    # 1 hour rolling window
_AI_MAX_CALLS_PER_HOUR = 60  # per authenticated user


def check_ai_rate_limit(user_id: str) -> bool:
    """Return True if this user is allowed to make an AI call (60/hour)."""
    key = f"ai:{user_id}"
    if not _use_db_rate_limit():
        now = time.time()
        _login_attempts[key] = [t for t in _login_attempts[key] if now - t < _AI_WINDOW_SECONDS]
        return len(_login_attempts[key]) < _AI_MAX_CALLS_PER_HOUR
    try:
        db = get_db()
        try:
            row = db.execute(
                "SELECT COUNT(*) FROM rate_limit_attempts"
                " WHERE key=%s AND attempted_at > NOW() - INTERVAL %s",
                (key, f"{_AI_WINDOW_SECONDS} seconds"),
            ).fetchone()
            return (row[0] if row else 0) < _AI_MAX_CALLS_PER_HOUR
        finally:
            db.close()
    except Exception:
        _rl_log.warning("[ai-rate-limit] DB check failed, denying AI request")
        return False


def record_ai_call(user_id: str):
    """Record that an authenticated AI call was made by this user."""
    key = f"ai:{user_id}"
    if not _use_db_rate_limit():
        _login_attempts[key].append(time.time())
        return
    try:
        db = get_db()
        try:
            db.execute("INSERT INTO rate_limit_attempts (key) VALUES (%s)", (key,))
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        _rl_log.warning("[ai-rate-limit] DB record failed: %s", exc)
        _login_attempts[key].append(time.time())


_READINESS_SCAN_WINDOW_SECONDS = 300  # 5 minutes
_READINESS_SCAN_MAX_PER_WINDOW = 1    # per org -- an on-demand scan is not a poll


def check_readiness_scan_rate_limit(org_id) -> bool:
    """Return True if this org may trigger an on-demand readiness scan
    (task_plan.md P04: 'a Send Test action remains an explicit separately
    authorized mutation with rate limiting' -- same principle applied to
    the on-demand scan trigger). Same DB-backed/in-memory dual path as
    check_ai_rate_limit, its own key prefix and threshold."""
    key = f"readiness_scan:{org_id}"
    if not _use_db_rate_limit():
        now = time.time()
        _login_attempts[key] = [t for t in _login_attempts[key] if now - t < _READINESS_SCAN_WINDOW_SECONDS]
        return len(_login_attempts[key]) < _READINESS_SCAN_MAX_PER_WINDOW
    try:
        db = get_db()
        try:
            row = db.execute(
                "SELECT COUNT(*) FROM rate_limit_attempts"
                " WHERE key=%s AND attempted_at > NOW() - INTERVAL %s",
                (key, f"{_READINESS_SCAN_WINDOW_SECONDS} seconds"),
            ).fetchone()
            return (row[0] if row else 0) < _READINESS_SCAN_MAX_PER_WINDOW
        finally:
            db.close()
    except Exception:
        _rl_log.warning("[readiness-scan-rate-limit] DB check failed, failing open")
        return True


def record_readiness_scan(org_id):
    """Record that an on-demand readiness scan was triggered for this org."""
    key = f"readiness_scan:{org_id}"
    if not _use_db_rate_limit():
        _login_attempts[key].append(time.time())
        return
    try:
        db = get_db()
        try:
            db.execute("INSERT INTO rate_limit_attempts (key) VALUES (%s)", (key,))
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        _rl_log.warning("[readiness-scan-rate-limit] DB record failed: %s", exc)
        _login_attempts[key].append(time.time())


# ── CSRF Origin Check ────────────────────────────────────────────────────────

def _is_same_origin(request: Request) -> bool:
    """Check that Origin or Referer header matches the request host.

    Returns True if:
    - The request has an Origin header matching the server, or
    - The request has a Referer header with a matching host, or
    - Neither header is present (same-origin requests from older browsers)
    """
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if origin:
        # Origin: http://localhost:8000 or https://example.com
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        origin_host = parsed.netloc  # includes port
        return origin_host == host

    referer = request.headers.get("referer")
    if referer:
        from urllib.parse import urlparse
        parsed = urlparse(referer)
        referer_host = parsed.netloc
        return referer_host == host

    # Neither Origin nor Referer — this happens on same-origin requests
    # from some browsers. Combined with SameSite=Strict cookies, this is safe.
    return True


async def csrf_origin_middleware(request: Request, call_next):
    """Reject cross-origin mutating requests (defense-in-depth).

    All POST/PUT/DELETE/PATCH requests must come from the same origin.
    This blocks CSRF even if SameSite cookies are somehow bypassed.
    Login is excluded because it's the entry point before a session exists.
    """
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        path = request.url.path
        # Public endpoints with no session to protect
        _CSRF_EXEMPT = {"/login", "/api/demo-request"}
        if path not in _CSRF_EXEMPT:
            if not _is_same_origin(request):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin request blocked."},
                )
    return await call_next(request)


# ── Request ID ────────────────────────────────────────────────────────────────
# PLAN-36 T06: every response carries an X-Request-ID, so a client-side error
# (core/../static/js/api_client.js's ApiError.requestId) can be handed to an
# operator and matched back to a specific request without guessing from a
# timestamp. Set on request.state *before* call_next so route handlers and
# error logging during the request can also include it.

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


async def request_id_middleware(request: Request, call_next):
    incoming = request.headers.get("X-Request-ID", "")
    request_id = incoming if _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


# ── Security Headers ─────────────────────────────────────────────────────────

async def security_headers_middleware(request: Request, call_next):
    # A fresh nonce per response: every <style> element a page renders carries it (templates read
    # request.state.csp_nonce), so a <style> injected into a page is refused (plans/2026-11-zoom-and-style-policy.md).
    nonce = secrets.token_urlsafe(18)
    request.state.csp_nonce = nonce
    response = await call_next(request)

    # Long-lived cache for immutable static assets (JS, CSS, fonts, images).
    # Auth pages set their own no-store header which takes precedence.
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"

    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if "Referrer-Policy" not in response.headers:
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if not settings.DEBUG:
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    # Every page loads executable code from static files only: no inline script, no inline handler, no CDN
    # (plans/csp-script-migration-2026-10.md). The one exception is FastAPI's own API explorer, which exists only
    # with DEBUG on and is built from an inline script and a CDN bundle.
    script_sources = (
        "'self' https://us.i.posthog.com https://eu.i.posthog.com "
        "https://us-assets.i.posthog.com https://eu-assets.i.posthog.com "
        "https://static.cloudflareinsights.com"
    )
    strict_scripts = not (settings.DEBUG and request.url.path == "/docs")
    if not strict_scripts:
        script_sources = "'unsafe-inline' https://cdn.jsdelivr.net " + script_sources
    # Styles: <style> elements need this response's nonce, and no page may write a style="..." attribute (pages use
    # classes and data-s tokens; run-time values go through element.style, which the policy allows; see
    # plans/2026-11-zoom-and-style-policy.md, part 4). The plain style-src line is the fallback for browsers without
    # the -elem/-attr directives, so it must not name the nonce (a nonce would make its 'unsafe-inline' ignored).
    style_policy = "style-src 'self' 'unsafe-inline'; "
    if strict_scripts:
        style_policy += f"style-src-elem 'self' 'nonce-{nonce}'; style-src-attr 'none'; "
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src {script_sources}; " +
        ("script-src-attr 'none'; " if strict_scripts else "") +
        style_policy +
        "font-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self' https://us.i.posthog.com https://eu.i.posthog.com "
            "https://us-assets.i.posthog.com https://eu-assets.i.posthog.com "
            "https://app.posthog.com https://*.sentry.io https://*.ingest.sentry.io "
            "https://cloudflareinsights.com; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    return response


# ── Tenant Context ────────────────────────────────────────────────────────────

async def tenant_context_middleware(request: Request, call_next):
    """Set the current tenant and RLS context from the authenticated user.

    Must run AFTER session validation. Super admins default to public schema
    unless they have explicitly switched org context (future feature).
    """
    token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if token:
        try:
            from core.auth import get_session_user
            from database import set_current_tenant, set_current_org
            user = get_session_user(token)
            if user:
                if user.get("org_slug"):
                    set_current_tenant(user["org_slug"])
                    request.state.org_slug = user["org_slug"]
                set_current_org(
                    user.get("org_id"),
                    is_super_admin=bool(user.get("is_super_admin")),
                    user_id=user.get("id"),
                )
        except Exception:
            pass
    return await call_next(request)


# ── Global Input Sanitization ────────────────────────────────────────────────

import re as _re
import html as _html

_HTML_TAG_RE = _re.compile(r"<[^>]+>")


_MAX_STRIP_TAGS_DEPTH = 100


def _strip_tags_deep(obj, _depth=0):
    """Recursively strip HTML tags from all string values in a JSON structure.

    Depth is capped so a pathologically nested payload can't exhaust the
    recursion limit; nesting beyond the cap is left unstripped rather than
    raising, matching the fail-safe (not fail-crash) intent of this
    middleware — downstream per-route sanitize_dict() and endpoint-level
    validators provide the next layer of defense.
    """
    if _depth >= _MAX_STRIP_TAGS_DEPTH:
        return obj
    if isinstance(obj, str):
        cleaned = _html.unescape(obj)
        from core.sanitize import is_mailbox
        if not is_mailbox(cleaned):  # a sender such as "ThemisIQ <admin@example.com>" keeps its address
            cleaned = _HTML_TAG_RE.sub("", cleaned)
        if len(cleaned) > 50000:
            cleaned = cleaned[:50000]
        return cleaned
    if isinstance(obj, dict):
        return {k: _strip_tags_deep(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_tags_deep(item, _depth + 1) for item in obj[:1000]]
    return obj


class SanitizeJsonMiddleware:
    """Pure ASGI middleware that strips HTML tags from JSON request bodies.

    Written as a raw ASGI middleware (not BaseHTTPMiddleware) to avoid the
    receive-channel stacking bug that occurs when multiple function-based
    middlewares are each wrapped in BaseHTTPMiddleware.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "")
        if method not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        content_type = ""
        for name, value in scope.get("headers", []):
            if name == b"content-type":
                content_type = value.decode("latin-1", errors="replace")
                break

        if "application/json" not in content_type:
            await self.app(scope, receive, send)
            return

        import json as _json
        _done = False

        async def sanitizing_receive():
            nonlocal _done
            msg = await receive()
            if not _done and msg.get("type") == "http.request":
                body = msg.get("body", b"")
                if not msg.get("more_body", False) and body:
                    _done = True
                    try:
                        parsed = _json.loads(body)
                        sanitized = _strip_tags_deep(parsed)
                        return {
                            "type": "http.request",
                            "body": _json.dumps(sanitized).encode("utf-8"),
                            "more_body": False,
                        }
                    except (ValueError, UnicodeDecodeError, RecursionError):
                        pass
                elif not msg.get("more_body", False):
                    _done = True
            return msg

        await self.app(scope, sanitizing_receive, send)


# ── Request Body Size Limit ──────────────────────────────────────────────────

_MAX_BODY_BYTES = 5 * 1024 * 1024  # ordinary API requests
_MAX_VAULT_BODY_BYTES = 105 * 1024 * 1024  # 100 MB file plus multipart fields
_MAX_DOCUMENT_BODY_BYTES = 55 * 1024 * 1024  # 50 MB file plus multipart fields
_MAX_IMPORT_BODY_BYTES = 15 * 1024 * 1024  # 10 MB workbook plus multipart fields
_DOCUMENT_UPLOAD_PATHS = {
    "/aria/documents/parse-upload",
    "/aria/documents/upload-new",
    "/aria/api/templates",
    "/grid/api/ai/parse-checklist",
}
_DOCUMENT_UPLOAD_PATTERNS = (
    re.compile(r"^/aria/documents/[^/]+/upload-revision$"),
    re.compile(r"^/grid/api/evidence/\d+/(?:upload|replace/\d+)$"),
)


def _request_body_limit(scope) -> int:
    if scope.get("method") != "POST":
        return _MAX_BODY_BYTES
    path = scope.get("path", "")
    if path == "/evidence/api/items":
        return _MAX_VAULT_BODY_BYTES
    if path == "/erm/api/risks/import-preview":
        return _MAX_IMPORT_BODY_BYTES
    if path in _DOCUMENT_UPLOAD_PATHS or any(pattern.fullmatch(path) for pattern in _DOCUMENT_UPLOAD_PATTERNS):
        return _MAX_DOCUMENT_BODY_BYTES
    return _MAX_BODY_BYTES


class _RequestBodyTooLarge(Exception):
    pass


class BodySizeLimitMiddleware:
    """Enforce per-route byte limits even for chunked requests without a length header."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = _request_body_limit(scope)
        headers = dict(scope.get("headers", []))
        declared = headers.get(b"content-length")
        from fastapi.responses import JSONResponse
        too_large = JSONResponse({"detail": "Request body too large."}, status_code=413)
        if declared is not None:
            try:
                if int(declared) < 0 or int(declared) > limit:
                    await too_large(scope, receive, send)
                    return
            except ValueError:
                await JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _RequestBodyTooLarge()
            return message

        async def tracking_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _RequestBodyTooLarge:
            if response_started:
                raise
            await too_large(scope, receive, send)


# ── CORS Blocking ────────────────────────────────────────────────────────────

_CORS_ALLOWED_ORIGINS = {
    "https://app.themisiq.net",
    "https://themisiq.net",
    "https://www.themisiq.net",
}


async def cors_block_middleware(request: Request, call_next):
    """Block cross-origin requests from unauthorized domains.

    Rejects any request with an Origin header that does not match
    our allowed origins. Same-origin requests (no Origin header) pass through.
    Handles OPTIONS preflight for the demo endpoint.
    """
    origin = request.headers.get("origin")
    if origin:
        if settings.DEBUG and origin.startswith(("http://localhost", "http://127.0.0.1")):
            response = await call_next(request)
            response.headers["Access-Control-Allow-Origin"] = origin
            return response
        if origin not in _CORS_ALLOWED_ORIGINS:
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=403,
                content={"detail": "Origin not allowed."},
            )
    return await call_next(request)


# ── Audit Logging ────────────────────────────────────────────────────────────

def log_audit(user: Optional[dict], module: str, action: str,
              entity_type: str = "", entity_id: int = 0,
              details: str = "", ip: str = "", org_id: Optional[int] = None):
    effective_org_id = org_id if org_id is not None else (user.get("org_id") if user else None)
    db = get_db()
    try:
        db.execute(
            "INSERT INTO audit_log (user_id, username, module, action, entity_type, "
            "entity_id, details, ip_address, org_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                user["id"] if user else None,
                user["username"] if user else "system",
                module,
                action,
                entity_type,
                entity_id,
                details,
                ip,
                effective_org_id,
            ),
        )
        db.commit()
    finally:
        db.close()


# ── Automatic module audit logging ───────────────────────────────────────────
# Sentinel, BCM, ERM, and ORM never call log_audit() directly (unlike
# platform/aria/evidence/governance), so audit_log has always been empty for
# these 4 modules regardless of real activity. Rather than hand-add a call to
# ~250 individual mutation endpoints across 4 files (guaranteed to miss some
# and drift out of sync as routes are added), this middleware auto-logs every
# successful mutation generically from the request path, and keeps working for
# new endpoints with no further wiring.
#
# GRID is deliberately excluded: it already has its own log_activity() helper
# (modules/grid/data_service.py) called from ~45 of its 64 mutation endpoints
# with richer, entity-specific action names (e.g. "create_nc", "advance_cap")
# than this generic middleware could produce. Including it here would double-
# log those 45 and add noise, not close a gap. The ~19 GRID endpoints without
# a log_activity() call are a separate, smaller follow-up: matching GRID's own
# existing convention there is the right fix, not layering a second mechanism
# on top of it.

_AUDITED_MODULE_PATH_RE = _re.compile(
    r"^/(sentinel|bcm|erm|orm)/api/([a-zA-Z_-]+)(?:/(\d+))?"
)


async def module_audit_middleware(request: Request, call_next):
    """Auto-log successful mutations for modules with no direct log_audit() calls.

    Runs after the route handler so request.state.user (set by @require_auth /
    @require_capability) and the final response status are both available.
    Never lets a logging failure affect the actual response.
    """
    response = await call_next(request)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and 200 <= response.status_code < 300:
        match = _AUDITED_MODULE_PATH_RE.match(request.url.path)
        if match:
            module, entity_type, entity_id = match.group(1), match.group(2), match.group(3)
            try:
                log_audit(
                    getattr(request.state, "user", None),
                    module,
                    f"{request.method} {entity_type}",
                    entity_type=entity_type,
                    entity_id=int(entity_id) if entity_id else 0,
                    ip=request.client.host if request.client else "",
                )
            except Exception:
                pass
    return response
