"""FastAPI application (single service).

Run locally:  make run     (uvicorn app.main:app, PROVIDER_MODE=mock by default)

Later packages plug in without editing this file's logic: add the module path to
EXTENSION_MODULES. A module is imported if it exists; importing it registers its hooks
(app.core.hooks) and jobs (app.core.scheduler.job), and if it exposes `router` (an
APIRouter) the router is mounted, and if it exposes `setup(app)` it is called with the
application (package 6 uses it for the HTML error pages and the security headers).
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.core import api, auth, mock_routes, scheduler, webhooks
from app.core.config import get_settings
from app.core.db import get_engine

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"

EXTENSION_MODULES = [
    "app.billing.jobs",                    # package 3
    "app.agent.router",                    # package 4
    "app.dispatch.jobs",                   # package 5
    "app.dashboard.auth_otp",              # package 6
    "app.dashboard.routes_committee",
    "app.dashboard.routes_admin",
    "app.dashboard.routes_owner_viewer",
    "app.dashboard.routes_leads",          # package 7
    "app.dashboard.public_pages",          # package 8: /privacy, /pay/*, /media/audio/*, and what "/" serves
    "app.dashboard.lifecycle",             # package 8: offboarding, anonymisation, lead retention (jobs)
    "app.dashboard.owner_push",            # package 8: WhatsApp alerts to the owner (new lead, failed job, blocked step)
    "app.dashboard.routes_setup",          # package 9: master-data screens of a building (units, people, tasks)
    "app.dashboard.routes_admin_setup",    # package 9: the owner's screens (building, committee, vendors, go-live, offboarding)
    "app.intake.webhook",                  # package 10: POST /webhooks/inbound-email (bills and notices by e-mail)
    "app.intake.routes",                   # package 10: a building's mail queue and utilities history
    "app.foresight.jobs",                  # package 10: weather warnings and the inspection calendar (jobs)
    "app.foresight.routes",                # package 10: inspection calendar and weather-preparation screens
]


def _load_extensions(app: FastAPI) -> list[str]:
    loaded = []
    for name in EXTENSION_MODULES:
        try:
            if importlib.util.find_spec(name) is None:
                continue
        except ModuleNotFoundError:        # the parent package does not exist yet
            continue
        module = importlib.import_module(name)
        router = getattr(module, "router", None)
        if router is not None:
            app.include_router(router)
        setup = getattr(module, "setup", None)      # optional: exception handlers, middleware (package 6)
        if callable(setup):
            setup(app)
        loaded.append(name)
    return loaded


def _init_error_reporting(settings) -> bool:
    """Sentry (plan 5.1), only when SENTRY_DSN is set and the package is installed (the `prod`
    extra). No personal data is attached: bodies, cookies and user details are not sent."""
    if not settings.SENTRY_DSN:
        return False
    try:
        import sentry_sdk
    except ModuleNotFoundError:
        log.warning("SENTRY_DSN is set but sentry-sdk is not installed (pip install '.[prod]')")
        return False
    sentry_sdk.init(dsn=settings.SENTRY_DSN, environment=settings.APP_ENV, send_default_pii=False,
                    max_request_body_size="never", traces_sample_rate=0.0)
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.check_production_safety()
    if settings.SCHEDULER_ENABLED:
        scheduler.start_scheduler()
    yield
    scheduler.shutdown_scheduler()


def create_app() -> FastAPI:
    settings = get_settings()
    _init_error_reporting(settings)
    app = FastAPI(title=f"{settings.BRAND_NAME} - building management", version="0.2.0", lifespan=lifespan,
                  docs_url="/docs" if settings.APP_ENV != "production" else None, redoc_url=None,
                  # package 8 (security review): the schema lists every route; not served in production
                  openapi_url="/openapi.json" if settings.APP_ENV != "production" else None)

    @app.get("/health", tags=["health"])
    def health() -> dict:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}

    app.include_router(webhooks.router)
    app.include_router(auth.router)
    app.include_router(api.router)
    app.include_router(api.admin_router)
    if settings.is_mock:
        app.include_router(mock_routes.router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.state.extensions = _load_extensions(app)
    return app


app = create_app()
