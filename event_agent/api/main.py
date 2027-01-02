"""FastAPI application factory."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from event_agent.api.routes import backup as backup_router
from event_agent.api.routes import config as config_router
from event_agent.api.routes import events as events_router
from event_agent.api.routes import setup as setup_router
from event_agent.api.routes import ui as ui_router
from event_agent.db.schema import DatabaseNotReady, upgrade_database

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create or update the tables. If that fails the server must not start: an older
    # database holds event times in another form, so every time would be shown wrong.
    try:
        upgrade_database()
    except DatabaseNotReady as exc:
        logger.error("Attendable cannot start. %s", exc)
        raise

    from event_agent.api.scheduler import build_scheduler  # noqa: PLC0415
    from event_agent.api.routes.config import _merged      # noqa: PLC0415

    cfg = _merged()
    app.state.scheduler = build_scheduler(
        enabled=cfg.get("schedule_enabled", True),
        hour=cfg.get("schedule_hour", 6),
        minute=cfg.get("schedule_minute", 0),
        cleanup_enabled=cfg.get("cleanup_schedule_enabled", True),
        cleanup_day_of_week=cfg.get("cleanup_day_of_week", 6),
        cleanup_hour=cfg.get("cleanup_schedule_hour", 3),
    )
    yield
    app.state.scheduler.shutdown(wait=False)
    logger.info("Scheduler stopped")


def create_app() -> FastAPI:
    application = FastAPI(
        title="Attendable",
        description="AI Powered Event Discovery",
        version="0.5.0a1",
        lifespan=lifespan,
    )
    application.include_router(ui_router.router)
    application.include_router(events_router.router)
    application.include_router(config_router.router)
    application.include_router(setup_router.router)
    application.include_router(backup_router.router)
    return application


app = create_app()
