"""
One For All - Unified Compliance Platform.

Main FastAPI application.  Mounts all module routers and shared middleware.
"""
import logging
import os
import sqlite3
import sys

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.gzip import GZipMiddleware

from config import settings
from database import init_db, get_db, get_db_bypass_rls, OperationalError
from core.ai_client import AIUnavailable
from core.ai_policy import AIPolicyError
from core.middleware import (
    security_headers_middleware, csrf_origin_middleware, tenant_context_middleware,
    cors_block_middleware, BodySizeLimitMiddleware, SanitizeJsonMiddleware,
    module_audit_middleware, request_id_middleware,
)
import core.event_handlers  # noqa: F401 - registers cross-module event handlers

# -- Logging ------------------------------------------------------------------
# Level is env-driven: LOG_LEVEL overrides; DEBUG mode defaults to DEBUG-level.
_default_level = "DEBUG" if settings.DEBUG else "INFO"
_log_level = os.getenv("LOG_LEVEL", _default_level).upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("oneforall")

# -- App ----------------------------------------------------------------------
app = FastAPI(
    title="ThemisIQ",
    description="Unified GRC Platform — Governance, Risk, Compliance, Privacy & Resilience",
    version="1.0.0",
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
)

# -- Middleware ---------------------------------------------------------------
# GZip: compresses all text responses >= 1 KB automatically.
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Order matters: outermost first -- but registered in the OPPOSITE order
# from that intent, because both app.middleware("http") and
# app.add_middleware() insert at the front of Starlette's internal
# middleware list (each new registration becomes the new head), and
# build_middleware_stack() then wraps that list in reverse, so the LAST
# middleware registered ends up OUTERMOST, not the first (code-review
# finding, 2026-09-28; confirmed directly: a cross-origin rejection
# returned 403 with no X-Request-ID or CSP headers, because with the old
# registration order request_id/security_headers were wrapped INSIDE
# cors_block_middleware -- a request cors_block_middleware rejects before
# calling further inward never reaches them at all). Registering in this
# reversed order makes the ACTUAL runtime order (outermost to innermost)
# match the one the comment above describes: request ID wraps everything
# (so it is set before any other middleware/handler runs and never
# missing from a response, even an early rejection), then security
# headers, then CSRF origin check runs before the route handler.
app.middleware("http")(module_audit_middleware)
app.middleware("http")(tenant_context_middleware)
app.add_middleware(SanitizeJsonMiddleware)
app.middleware("http")(csrf_origin_middleware)
app.middleware("http")(cors_block_middleware)
app.add_middleware(BodySizeLimitMiddleware)
app.middleware("http")(security_headers_middleware)
app.middleware("http")(request_id_middleware)
# (module_audit_middleware is registered first above so it ends up
# innermost: closest to the route, so request.state.user (set inside
# @require_auth/@require_capability) and the final response status are
# both available. See core/middleware.py for why this exists.)

# -- Static files -------------------------------------------------------------
os.makedirs("static", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

_err_tpl = Jinja2Templates(directory="templates")

# -- Startup ------------------------------------------------------------------

def bind_users_to_default_org(db, org_id: int) -> int:
    """Put every ordinary user without an organization into the default one; keep the platform super admin out.

    The platform super admin (users.is_super_admin=1) manages every organization, creates them, and belongs to none.
    Each organization's own super admin holds the role only, with is_super_admin=0, and keeps its organization.
    Earlier releases bound the platform super admin to the default organization on every start; it is released from
    there (only there). Returns how many platform super admins were released. The caller commits."""
    db.execute(
        "UPDATE users SET org_id = %s WHERE org_id IS NULL AND COALESCE(is_super_admin, 0) = 0",
        (org_id,),
    )
    released = db.execute(
        "UPDATE users SET org_id = NULL, business_unit_id = NULL "
        "WHERE COALESCE(is_super_admin, 0) = 1 AND org_id = %s",
        (org_id,),
    ).rowcount or 0
    if released:
        log.info("Released %d platform super admin account(s) from organization membership", released)
    return released


@app.on_event("startup")
async def startup():
    from core.monitoring import init_monitoring
    init_monitoring(settings)

    log.info("Initialising database...")
    init_db()
    from modules.aria.ask_service import init_index as _ask_init_index
    try:
        _ask_init_index()
    except Exception as _e:
        log.warning("aria_ask_index init skipped: %s", _e)

    # Bootstrap checks the global users table before any request has an RLS scope.
    db = get_db_bypass_rls()
    try:
        count = db.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"]
    finally:
        db.close()

    if count == 0:
        log.info("No users found - running seed...")
        from seeds.seed import run_seed
        run_seed()

    # Ensure the default organisation exists and all users are assigned to it.
    # This is idempotent — safe to run on every startup.
    if settings.is_postgres():
        db3 = get_db_bypass_rls()
        try:
            org = db3.execute(
                "SELECT id FROM organizations WHERE slug = 'public'"
            ).fetchone()
            if not org:
                db3.execute(
                    "INSERT INTO organizations (name, slug, plan, status) "
                    "VALUES ('Default', 'public', 'enterprise', 'active') "
                    "ON CONFLICT (slug) DO NOTHING"
                )
                db3.commit()
                org = db3.execute(
                    "SELECT id FROM organizations WHERE slug = 'public'"
                ).fetchone()
                db3.execute(
                    "INSERT INTO licenses (org_id, module_keys, seats) "
                    "VALUES (%s, 'aria,bcm,erm,grid,orm,sentinel', 999) "
                    "ON CONFLICT DO NOTHING",
                    (org["id"],),
                )
                db3.commit()
                log.info("Created default organisation (slug=public)")
            if org:
                bind_users_to_default_org(db3, org["id"])
                db3.commit()
        except Exception as exc:
            log.warning("Default org seed failed (non-fatal): %s", exc)
        finally:
            db3.close()

    if False:
        pass
    else:
        # Migrate: ensure unified frameworks table is populated from legacy table
        db2 = get_db()
        try:
            unified = db2.execute("SELECT COUNT(*) as c FROM frameworks").fetchone()["c"]
            if unified == 0:
                legacy = db2.execute(
                    "SELECT name, description, color, relevant_modules, is_active "
                    "FROM aria_frameworks"
                ).fetchall()
                if legacy:
                    for r in legacy:
                        db2.execute(
                            "INSERT INTO frameworks "
                            "(name, description, color, relevant_modules, is_active) "
                            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                            (r["name"], r["description"], r["color"],
                             r["relevant_modules"], r["is_active"]),
                        )
                    db2.commit()
                    log.info("Migrated %d frameworks from legacy table", len(legacy))
        finally:
            db2.close()

        # Ensure controls are populated for existing deployments
        from seeds.seed import seed_controls
        seed_controls()

        # Ensure pre-built control mappings are loaded
        try:
            from seeds.control_mappings import seed_control_mappings
            count = seed_control_mappings()
            if count:
                log.info("Seeded %d pre-built control mappings", count)
        except Exception as exc:
            log.warning("Control mapping seed failed (non-fatal): %s", exc)

    # Start GRID background scheduler (reminders, escalations, backups, etc.)
    try:
        from modules.grid.scheduler import start_scheduler
        start_scheduler()
    except Exception as exc:
        log.warning("GRID scheduler failed to start: %s", exc)

    # Start Sentinel background scheduler (breach 72h, DSR 30d, retention reviews)
    try:
        from modules.sentinel.scheduler import start_scheduler as sentinel_start
        sentinel_start()
    except Exception as exc:
        log.warning("Sentinel scheduler failed to start: %s", exc)

    # Start BCM background scheduler (plan reviews, exercise alerts, training reminders)
    try:
        from modules.bcm.scheduler import start_scheduler as bcm_start
        bcm_start()
    except Exception as exc:
        log.warning("BCM scheduler failed to start: %s", exc)

    # Start Evidence Vault scheduler (expiry notifications at 30/7/1 days)
    try:
        from modules.evidence.scheduler import start_scheduler as evidence_start
        evidence_start()
    except Exception as exc:
        log.warning("Evidence scheduler failed to start: %s", exc)

    # Start ERM scheduler (weekly emerging-risk horizon scan)
    try:
        from modules.erm.scheduler import start_scheduler as erm_start
        erm_start()
    except Exception as exc:
        log.warning("ERM scheduler failed to start: %s", exc)

    # Start Advisory scheduler (daily governance briefing at 05:30 UTC)
    try:
        from modules.launcher.advisory_scheduler import start_scheduler as advisory_start
        advisory_start()
    except Exception as exc:
        log.warning("Advisory scheduler failed to start: %s", exc)

    # Start reminder scheduler (auto-processes email_reminders table every 5 minutes)
    try:
        from core.reminder_scheduler import start_scheduler as reminder_start
        reminder_start()
    except Exception as exc:
        log.warning("Reminder scheduler failed to start: %s", exc)

    # Start Workflow/SLA scheduler (breach detection, pre-breach warnings, step reminders)
    try:
        from core.workflow_scheduler import start_scheduler as workflow_start
        workflow_start()
    except Exception as exc:
        log.warning("Workflow/SLA scheduler failed to start: %s", exc)

    # Start Governance scheduler (nightly control effectiveness recompute at 03:00 UTC)
    try:
        from modules.governance.scheduler import start_scheduler as governance_start
        governance_start()
    except Exception as exc:
        log.warning("Governance scheduler failed to start: %s", exc)

    # Start ARIA policy workflow scheduler (publication queue drain every
    # 60s, retention sweep daily at 02:00 UTC)
    try:
        from modules.aria.scheduler import start_scheduler as aria_policy_start
        aria_policy_start()
    except Exception as exc:
        log.warning("ARIA policy scheduler failed to start: %s", exc)

    # Start Readiness scheduler (data-integrity scan sweep daily at 03:30 UTC)
    try:
        from modules.readiness.scheduler import start_scheduler as readiness_start
        readiness_start()
    except Exception as exc:
        log.warning("Readiness scheduler failed to start: %s", exc)

    # Start Evidence Campaigns scheduler (overdue/reminder/recurrence sweep daily at 04:00 UTC)
    try:
        from modules.evidence_campaigns.scheduler import start_scheduler as evidence_campaigns_start
        evidence_campaigns_start()
    except Exception as exc:
        log.warning("Evidence Campaigns scheduler failed to start: %s", exc)

    # Start the event delivery sweeper (delivers stored events a crash or a failing handler left undelivered)
    try:
        from core.event_sweeper import start_scheduler as event_sweeper_start
        event_sweeper_start()
    except Exception as exc:
        log.warning("Event delivery sweeper failed to start: %s", exc)

    # Start the expired session sweeper (purges sessions rows past expires_at, once now and then every hour)
    try:
        from core.session_sweeper import start_scheduler as session_sweeper_start
        session_sweeper_start()
    except Exception as exc:
        log.warning("Session sweeper failed to start: %s", exc)

    # Drain frozen register jobs in a tenant-bound, bounded background worker.
    try:
        from modules.launcher.report_job_sweeper import start_scheduler as report_jobs_start
        report_jobs_start()
    except Exception as exc:
        log.warning("Report job sweeper failed to start: %s", exc)

    # Migrate: add due_at column to workflow_actions (idempotent via IF NOT EXISTS)
    try:
        _db_wf = get_db()
        try:
            _db_wf.execute("ALTER TABLE workflow_actions ADD COLUMN IF NOT EXISTS due_at TEXT")
            _db_wf.commit()
        except Exception:
            pass  # Column already exists or DB doesn't support IF NOT EXISTS (SQLite)
        finally:
            _db_wf.close()
    except Exception as exc:
        log.warning("workflow_actions due_at migration skipped: %s", exc)

    # ── Startup config validation ─────────────────────────────────────────────
    from core.ai_client import (
        is_configured as _ai_is_configured,
        provider_name as _ai_provider_name,
    )
    if not _ai_is_configured():
        log.warning(
            "%s is selected but its credentials are not configured. AI features "
            "(policy generation, risk scoring, chat) will be unavailable.",
            _ai_provider_name(),
        )
    if not getattr(settings, "SECRET_KEY", None):
        log.warning("SECRET_KEY not set — using auto-generated key. Sessions will break on restart.")

    log.info("ThemisIQ is ready at http://%s:%s", settings.HOST, settings.PORT)


@app.on_event("shutdown")
async def shutdown():
    try:
        from modules.grid.scheduler import stop_scheduler
        stop_scheduler()
    except Exception:
        pass
    try:
        from modules.sentinel.scheduler import stop_scheduler as sentinel_stop
        sentinel_stop()
    except Exception:
        pass
    try:
        from modules.bcm.scheduler import stop_scheduler as bcm_stop
        bcm_stop()
    except Exception:
        pass
    try:
        from modules.evidence.scheduler import stop_scheduler as evidence_stop
        evidence_stop()
    except Exception:
        pass
    try:
        from modules.erm.scheduler import stop_scheduler as erm_stop
        erm_stop()
    except Exception:
        pass
    try:
        from modules.launcher.advisory_scheduler import stop_scheduler as advisory_stop
        advisory_stop()
    except Exception:
        pass
    try:
        from core.reminder_scheduler import stop_scheduler as reminder_stop
        reminder_stop()
    except Exception:
        pass
    try:
        from core.workflow_scheduler import stop_scheduler as workflow_stop
        workflow_stop()
    except Exception:
        pass
    try:
        from modules.governance.scheduler import stop_scheduler as governance_stop
        governance_stop()
    except Exception:
        pass
    try:
        from modules.aria.scheduler import stop_scheduler as aria_policy_stop
        aria_policy_stop()
    except Exception:
        pass
    try:
        from modules.readiness.scheduler import stop_scheduler as readiness_stop
        readiness_stop()
    except Exception:
        pass
    try:
        from modules.evidence_campaigns.scheduler import stop_scheduler as evidence_campaigns_stop
        evidence_campaigns_stop()
    except Exception:
        pass
    try:
        from core.event_sweeper import stop_scheduler as event_sweeper_stop
        event_sweeper_stop()
    except Exception:
        pass
    try:
        from core.session_sweeper import stop_scheduler as session_sweeper_stop
        session_sweeper_stop()
    except Exception:
        pass
    try:
        from modules.launcher.report_job_sweeper import stop_scheduler as report_jobs_stop
        report_jobs_stop()
    except Exception:
        pass
    log.info("ThemisIQ shutting down")


# -- Health / readiness probes ------------------------------------------------
# Unauthenticated by design — used by load balancers / orchestrators.
# /health is liveness (process up); /ready is readiness (DB reachable).

@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}


@app.api_route("/ready", methods=["GET", "HEAD"])
async def ready():
    try:
        db = get_db()
        try:
            db.execute("SELECT 1").fetchone()
        finally:
            db.close()
        return {"status": "ready"}
    except Exception as exc:
        log.warning("Readiness probe failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready"},
        )


_DEMO_CORS = {"Access-Control-Allow-Origin": "https://themisiq.net",
               "Access-Control-Allow-Methods": "POST, OPTIONS",
               "Access-Control-Allow-Headers": "Content-Type"}


@app.options("/api/demo-request")
async def demo_request_preflight():
    return JSONResponse({}, headers=_DEMO_CORS)


_DEMO_DEDUPE_MINUTES = 10


def _notify_demo_request(req_id: int) -> None:
    """Tell the operator a demo request arrived, after the reply has gone. The message carries the request number and a
    link to the super admin console, never the person's name, email or company. Its outcome is stored on the row, so a
    lead whose notice did not leave the platform shows as such (plans/2026-12-holistic-build-and-assurance-plan.md E2)."""
    import html as _html
    from core.email import app_origin, send_email
    from database import get_db
    admin_to = settings.ADMIN_EMAIL or settings.SMTP_USER
    status = "no_recipient"
    if admin_to:
        origin = app_origin()
        ref = f"DR-{int(req_id)}"
        where = f"{origin}/super-admin" if origin else ""
        lead = f"A demo request was received. Reference: {ref}."
        go = (f"Open the super admin console to read it: {where}" if where
              else "Sign in to ThemisIQ and open the super admin console to read it.")
        esc = _html.escape
        link = (f'<p><a href="{esc(where, quote=True)}">Open the super admin console</a></p>' if where
                else f"<p>{esc(go)}</p>")
        try:
            outcome = send_email(to=admin_to, subject=f"ThemisIQ: new demo request {ref}",
                                 body_html=f"<p>{esc(lead)}</p>{link}", body_text=f"{lead}\n{go}\n")
            status = str(outcome.get("status") or "failed")
        except Exception as exc:  # send_email never raises; this is a last guard so the status is still stored
            status = "failed"
            log.warning("Demo request %s notice failed (%s); the request is saved", req_id, type(exc).__name__)
        if status != "provider_accepted":
            log.warning("Demo request %s notice was not accepted by a mail provider (%s); the request is saved",
                        req_id, status)
    db = get_db()
    try:
        db.execute("UPDATE demo_requests SET notify_status=%s WHERE id=%s", (status[:40], req_id))
        db.commit()
    except Exception as exc:
        log.error("Demo request %s notice status could not be stored (%s)", req_id, type(exc).__name__)
    finally:
        db.close()


@app.post("/api/demo-request")
async def demo_request(request: Request):
    from datetime import timedelta
    from starlette.background import BackgroundTask
    from core.email import valid_address
    from core.middleware import check_rate_limit, record_failed_login
    from core.timeutils import utcnow
    ip_address = request.client.host if request.client else "unknown"
    throttle_key = f"demo-request:{ip_address}"
    if not check_rate_limit(throttle_key):
        return JSONResponse({"ok": False, "error": "Please try again later."},
                            status_code=429, headers=_DEMO_CORS)
    record_failed_login(throttle_key)
    try:
        from core.sanitize import sanitize_dict
        body = sanitize_dict(await request.json())
        if not isinstance(body, dict):
            raise ValueError("not an object")
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid request."}, status_code=400, headers=_DEMO_CORS)

    fields = {k: body.get(k) for k in ("name", "email", "company", "plan")}
    if any(v is not None and not isinstance(v, str) for v in fields.values()):
        return JSONResponse({"ok": False, "error": "Name and valid email are required."}, status_code=422,
                            headers=_DEMO_CORS)
    name, email, company, plan = ((fields[k] or "").strip() for k in ("name", "email", "company", "plan"))
    if (not name or len(name) > 120 or not valid_address(email) or len(company) > 160 or len(plan) > 80):
        return JSONResponse({"ok": False, "error": "Name and valid email are required."}, status_code=422,
                            headers=_DEMO_CORS)

    # Save before replying. A failure is reported, not hidden behind a success, and nothing is mailed.
    now = utcnow()
    try:
        from database import get_db, insert_returning_id
        db = get_db()
        try:
            recent = db.execute(
                "SELECT id FROM demo_requests WHERE LOWER(email)=LOWER(%s) AND created_at >= %s ORDER BY id DESC",
                (email, (now - timedelta(minutes=_DEMO_DEDUPE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
            if recent:
                # A double click or a retry: answer the same way, without a second lead or a second notice.
                log.info("Demo request %s repeated within %s minutes; not saved again", recent["id"],
                         _DEMO_DEDUPE_MINUTES)
                return JSONResponse({"ok": True}, headers=_DEMO_CORS)
            req_id = insert_returning_id(
                db, "INSERT INTO demo_requests (name, email, company, plan, ip_address, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                (name, email, company or None, plan or None, ip_address, now.strftime("%Y-%m-%d %H:%M:%S")))
            db.commit()
        finally:
            db.close()
    except Exception as exc:
        log.error("Demo request could not be saved (%s)", type(exc).__name__)
        return JSONResponse({"ok": False, "error": "We could not record your request. Please try again shortly."},
                            status_code=503, headers=_DEMO_CORS)

    log.info("Demo request %s saved", req_id)
    return JSONResponse({"ok": True}, headers=_DEMO_CORS,
                        background=BackgroundTask(_notify_demo_request, req_id))


# -- Routers ------------------------------------------------------------------
from modules.launcher.routes import router as launcher_router
from modules.launcher.routes_super_admin import router as super_admin_router
from modules.launcher.routes_api_v1 import router as api_v1_router
from modules.launcher.routes_people import router as people_router
from modules.aria.routes import router as aria_router
from modules.aria.routes_policy_workflow import router as aria_policy_workflow_router
from modules.aria.routes_policy_intake import router as aria_policy_intake_router
from modules.aria.routes_workbench import router as aria_workbench_router
from modules.grid.routes import router as grid_router
from modules.bcm.routes import router as bcm_router
from modules.sentinel.routes import router as sentinel_router
from modules.evidence.routes import router as evidence_router
from modules.erm.routes import router as erm_router
from modules.erm.routes_scenarios import router as erm_scenarios_router
from modules.orm.routes import router as orm_router
from modules.governance.routes import router as governance_router
from modules.ai_governance.routes import router as ai_governance_router
from modules.readiness.routes import router as readiness_router
from modules.evidence_campaigns.routes import router as evidence_campaigns_router
from modules.saved_views.routes import router as saved_views_router

app.include_router(super_admin_router)
app.include_router(api_v1_router)
app.include_router(launcher_router)
app.include_router(people_router)
app.include_router(aria_router)
app.include_router(aria_policy_workflow_router)
app.include_router(aria_policy_intake_router)
app.include_router(aria_workbench_router)
app.include_router(grid_router)
app.include_router(bcm_router)
app.include_router(sentinel_router)
app.include_router(evidence_router)
# erm_scenarios_router MUST be included before erm_router: routes.py's own
# generic GET /erm/{page} SPA-page catch-all (gated by _SPA_PAGES) matches
# any single-segment path under /erm, including /erm/scenario-studio, and
# Starlette resolves to whichever matching route was registered first.
# Confirmed the hard way -- the literal route 404'd via the catch-all's own
# "page not in _SPA_PAGES" check until this ordering was fixed.
app.include_router(erm_scenarios_router)
app.include_router(erm_router)
app.include_router(orm_router)
app.include_router(governance_router)
app.include_router(ai_governance_router)
app.include_router(readiness_router)
app.include_router(evidence_campaigns_router)
app.include_router(saved_views_router)


# -- Launcher alias (themisiq.net redirects to /launcher/) -------------------

@app.get("/launcher")
@app.get("/launcher/")
async def launcher_redirect():
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/", status_code=301)


# -- SPA catch-all routes (must be AFTER module routers) ---------------------
# GRID, BCM, and Sentinel are SPAs: one HTML template serves all sub-paths.
# Without catch-all routes, sidebar links like /sentinel/ropa return 404.

@app.get("/sentinel/{path:path}", response_class=HTMLResponse)
async def sentinel_spa_fallback(request: Request, path: str):
    """Catch-all for Sentinel SPA sub-paths."""
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})
    from modules.sentinel.routes import sentinel_index
    return await sentinel_index(request)


@app.get("/grid/{path:path}", response_class=HTMLResponse)
async def grid_spa_fallback(request: Request, path: str):
    """Catch-all for GRID SPA sub-paths."""
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})
    from modules.grid.routes import grid_index
    return await grid_index(request)


@app.get("/bcm/{path:path}", response_class=HTMLResponse)
async def bcm_spa_fallback(request: Request, path: str):
    """Catch-all for BCM SPA sub-paths."""
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})
    from modules.bcm.routes import bcm_spa
    return await bcm_spa(request)


@app.get("/erm/{path:path}", response_class=HTMLResponse)
async def erm_spa_fallback(request: Request, path: str):
    """Catch-all for ERM SPA sub-paths."""
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})
    from modules.erm.routes import erm_spa
    return await erm_spa(request)


@app.get("/orm/{path:path}", response_class=HTMLResponse)
async def orm_spa_fallback(request: Request, path: str):
    """Catch-all for ORM SPA sub-paths."""
    if path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})
    from modules.orm.routes import orm_spa
    return await orm_spa(request)


# -- Global error handler ----------------------------------------------------

def _wants_json(request: Request) -> bool:
    """Return True if the client expects JSON (API call) rather than HTML."""
    accept = request.headers.get("accept", "")
    if request.url.path.startswith("/api/"):
        return True
    if "application/json" in accept:
        return True
    xhr = request.headers.get("x-requested-with", "").lower()
    return xhr == "xmlhttprequest"

@app.exception_handler(AIUnavailable)
async def ai_unavailable_handler(request: Request, exc: AIUnavailable):
    """A feature that needs the AI assistant and cannot have it says so, in words, and saves nothing."""
    return JSONResponse({"detail": str(exc), "error": str(exc), "ai_unavailable": True, "reason": exc.reason},
                        status_code=503)


@app.exception_handler(AIPolicyError)
async def ai_policy_handler(request: Request, exc: AIPolicyError):
    """The organization's AI policy refused the call. The sentence is safe to show: it names no setting."""
    return JSONResponse({"detail": str(exc), "error": str(exc), "ai_unavailable": True, "reason": exc.reason},
                        status_code=403)


@app.exception_handler(OperationalError)
async def db_lock_handler(request: Request, exc: OperationalError):
    """Convert SQLite write-lock timeouts into a friendly 503 so the UI
    can show 'please retry' instead of an unhandled crash page."""
    msg = str(exc).lower()
    if "database is locked" in msg or "unable to open database" in msg:
        log.warning("DB lock on %s %s — returning 503 retry", request.method, request.url.path)
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "detail": "The system is briefly busy processing another request. "
                          "Please retry in a moment.",
                "retry": True,
            },
            headers={"Retry-After": "2"},
        )
    # Unexpected SQLite error — log it and return a generic 500
    log.exception("Unexpected SQLite error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": "A database error occurred. Please contact support."},
    )


def _foreign_key_conflict(request: Request, exc: Exception):
    """A delete or change that other records still depend on (a foreign key): a 409 that says so, not a 500."""
    log.warning("Foreign key conflict on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    detail = ("This record is still used by other records, so it cannot be deleted. Close or archive it instead, "
              "or remove what uses it first." if request.method == "DELETE"
              else "This change refers to a record that is missing or still in use.")
    return JSONResponse(status_code=409, content={"ok": False, "detail": detail, "error": detail})


from modules.evidence.legacy_migration import LegacyAccessDenied  # noqa: E402


@app.exception_handler(LegacyAccessDenied)
async def legacy_access_handler(request: Request, exc: LegacyAccessDenied):
    return JSONResponse(status_code=403, content={"ok": False, "detail": str(exc), "error": str(exc)})


def _missing_required(request: Request, column: str):
    """A required value was not sent: a 400 that names it, not a 500 from the database."""
    log.warning("Missing required value on %s %s: %s", request.method, request.url.path, column or "?")
    field = (column or "").replace("_", " ").strip() or "a required field"
    detail = f"Fill in {field}: it is required."
    return JSONResponse(status_code=400, content={"ok": False, "detail": detail, "error": detail})


try:
    from psycopg2.errors import (
        ForeignKeyViolation as _PgForeignKeyViolation, NotNullViolation as _PgNotNullViolation,
        UniqueViolation as _PgUniqueViolation,
    )

    @app.exception_handler(_PgForeignKeyViolation)
    async def pg_foreign_key_handler(request: Request, exc: Exception):
        return _foreign_key_conflict(request, exc)

    @app.exception_handler(_PgUniqueViolation)
    async def pg_unique_handler(request: Request, exc: Exception):
        log.warning("Duplicate value on %s %s", request.method, request.url.path)
        detail = "A record with the same identifying value already exists."
        return JSONResponse(status_code=409, content={"ok": False, "detail": detail, "error": detail})

    @app.exception_handler(_PgNotNullViolation)
    async def pg_not_null_handler(request: Request, exc: Exception):
        return _missing_required(request, getattr(getattr(exc, "diag", None), "column_name", "") or "")
except ImportError:  # SQLite-only installs
    pass


@app.exception_handler(sqlite3.IntegrityError)
async def sqlite_integrity_handler(request: Request, exc: sqlite3.IntegrityError):
    message = str(exc)
    if "foreign key" in message.lower():
        return _foreign_key_conflict(request, exc)
    if message.startswith("NOT NULL constraint failed:"):
        return _missing_required(request, message.rsplit(".", 1)[-1])
    log.exception("Integrity error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=409, content={"ok": False, "detail": "This change conflicts with an existing record."})


@app.exception_handler(403)
async def forbidden_handler(request: Request, exc):
    if _wants_json(request):
        return JSONResponse(status_code=403, content={"detail": "Access denied."})
    return _err_tpl.TemplateResponse(request, "error.html", {
        "status_code": 403,
        "title": "Access Denied",
        "message": "You do not have permission to access this resource.",
    }, status_code=403)


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    if _wants_json(request):
        return JSONResponse(status_code=404, content={"detail": "Not found."})
    return _err_tpl.TemplateResponse(request, "error.html", {
        "status_code": 404,
        "title": "Page Not Found",
        "message": "The page you are looking for does not exist or has been moved.",
    }, status_code=404)


@app.exception_handler(500)
async def internal_error_handler(request: Request, exc):
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    if _wants_json(request):
        return JSONResponse(status_code=500, content={"detail": "An unexpected error occurred."})
    return _err_tpl.TemplateResponse(request, "error.html", {
        "status_code": 500,
        "title": "Something Went Wrong",
        "message": "An unexpected error occurred. Please try again or contact support if the problem persists.",
    }, status_code=500)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    log.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    if _wants_json(request):
        return JSONResponse(status_code=500, content={"detail": "An unexpected error occurred."})
    return _err_tpl.TemplateResponse(request, "error.html", {
        "status_code": 500,
        "title": "Something Went Wrong",
        "message": "An unexpected error occurred. Please try again or contact support if the problem persists.",
    }, status_code=500)


# -- Run ------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=False,
        log_level="info",
    )
