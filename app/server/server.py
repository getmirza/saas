import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi_mongo_base.core import app_factory

from apps.billing import (  # ruff: ignore[unused-import] — register document models
    Invoice,
    PaymentRecord,
)
from apps.billing.invoice_routes import router as invoice_router
from apps.billing.scheduler import (
    create_invoice_scheduler,
    invoice_scheduler_enabled,
    stop_invoice_scheduler,
)
from apps.enrollment.routes import router as enrollment_router
from apps.session import reconciler as session_reconciler
from apps.session import services as session_services
from apps.session.routes import router as session_router
from apps.usage.routes import (
    CacheUnavailableError,
    cache_unavailable_handler,
)
from apps.usage.routes import router as usage_router
from utils.sentry_filters import install_sentry_filters, mark_lifespan_startup_complete
from utils.tracing import install_tracing

from . import config

logger = logging.getLogger(__name__)


def _init_sentry() -> None:
    """Init Sentry before the app is created.

    saas is pinned to fastapi-mongo-base 1.3.6, which has no built-in
    monitoring.sentry helper — wire the SDK directly from env.
    """
    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        return
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration
    except ImportError:
        logger.warning("SENTRY_DSN set but sentry-sdk is not installed")
        return

    debug = os.getenv("DEBUG", "").strip().lower() in {"1", "true", "yes"}
    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("SENTRY_ENVIRONMENT") or "production",
        release=os.getenv("SENTRY_RELEASE") or None,
        debug=debug,
        integrations=[
            StarletteIntegration(transaction_style="endpoint"),
            FastApiIntegration(transaction_style="endpoint"),
        ],
    )
    install_sentry_filters()
    logger.info(
        "Sentry initialized (environment=%s, release=%s)",
        os.getenv("SENTRY_ENVIRONMENT") or "production",
        os.getenv("SENTRY_RELEASE") or "unset",
    )


_init_sentry()

settings = config.Settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with app_factory.lifespan(app=app, settings=settings):
        await session_services.init_indexes()
        scheduler = None
        if invoice_scheduler_enabled():
            scheduler = create_invoice_scheduler()
            scheduler.start()
        if session_reconciler.reconciler_enabled():
            # Sessions that never finished, and settles without an outcome.
            # It does not depend on the invoice job being on.
            if scheduler is None:
                scheduler = session_reconciler.new_scheduler()
                scheduler.start()
            session_reconciler.add_reconciler_job(scheduler)
        mark_lifespan_startup_complete()
        try:
            yield
        finally:
            if scheduler is not None:
                await stop_invoice_scheduler(scheduler)


app = app_factory.create_app(
    settings=settings,
    lifespan_func=lifespan,
)
install_tracing(app)
app.add_exception_handler(CacheUnavailableError, cache_unavailable_handler)


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, str]:
    return {"status": "up"}


server_router = APIRouter()

for router in [enrollment_router, usage_router, invoice_router, session_router]:
    server_router.include_router(router)

app.include_router(server_router, prefix=config.Settings.base_path)
