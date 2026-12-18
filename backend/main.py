"""FastAPI application entrypoint for Rusti AI Calling Assistant."""

from contextlib import asynccontextmanager
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_router
from app.api.webrtc import webrtc_manager
from app.config import Settings, get_settings
from app.config.logging_filters import SensitiveQueryRedactionFilter, install_log_redaction_filters
from app.telephony import CallScheduler


def _configure_logging(log_level: str) -> None:
    """Configure application-wide logging format, level, file sink, and token redaction."""
    resolved_level = getattr(logging, log_level, logging.INFO)
    log_format = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    logging.basicConfig(
        level=resolved_level,
        format=log_format,
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(resolved_level)

    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "rusti_calling.log"
    has_file_handler = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == log_file
        for h in root_logger.handlers
    )
    if not has_file_handler:
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(resolved_level)
        file_handler.setFormatter(logging.Formatter(log_format))
        file_handler.addFilter(SensitiveQueryRedactionFilter())
        root_logger.addHandler(file_handler)

    install_log_redaction_filters()


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Manage startup and shutdown lifecycle hooks."""
    install_log_redaction_filters()
    override_getter = application.dependency_overrides.get(get_settings)
    settings = override_getter() if override_getter is not None else get_settings()
    logger = logging.getLogger("rusti_calling")
    logger.info(
        "Starting %s v%s in %s mode (pid=%s)",
        settings.app_name,
        settings.app_version,
        settings.app_env,
        os.getpid(),
    )
    scheduler: CallScheduler | None = None
    if settings.scheduler_enabled and settings.app_env != "test":
        scheduler = CallScheduler(settings)
        scheduler.start()
    try:
        yield
    finally:
        logger.info(
            "Shutting down %s (pid=%s); closing active WebRTC sessions",
            settings.app_name,
            os.getpid(),
        )
        if scheduler is not None:
            await scheduler.stop()
        await webrtc_manager.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    _configure_logging(resolved_settings.log_level)

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        debug=resolved_settings.debug,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(api_router)
    if settings is not None:
        application.dependency_overrides[get_settings] = lambda: resolved_settings
    return application


app = create_app()

if __name__ == "__main__":
    import uvicorn

    runtime_settings = get_settings()
    uvicorn.run(
        "main:app",
        host=runtime_settings.host,
        port=runtime_settings.port,
        reload=runtime_settings.debug,
    )
