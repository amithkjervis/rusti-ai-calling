"""Root and health check endpoints."""

from datetime import datetime, timezone
import logging

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.database import detect_database_dialect
from app.schemas import HealthResponse, ReadinessResponse, RootResponse

logger = logging.getLogger("rusti_calling.health")

router = APIRouter(tags=["Health"])


@router.get("/", response_model=RootResponse, summary="Service root metadata")
async def root(settings: Settings = Depends(get_settings)) -> RootResponse:
    """Return basic service metadata and navigation URLs."""
    return RootResponse(
        service=settings.app_name,
        status="running",
        version=settings.app_version,
        environment=settings.app_env,
        docs_url="/docs",
        health_url="/health",
    )


@router.get("/health", response_model=HealthResponse, summary="Liveness health check")
async def health_check(settings: Settings = Depends(get_settings)) -> HealthResponse:
    """Confirm the FastAPI service process is alive and responding."""
    logger.debug("Handling GET /health liveness check")
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness check",
)
async def readiness_check(settings: Settings = Depends(get_settings)) -> ReadinessResponse:
    """Report readiness of configured components without fabricating external checks."""
    logger.debug("Handling GET /health/ready readiness check")
    checks = {
        "configuration": "ok",
        "database": detect_database_dialect(settings.database_url),
        "webrtc_transport": "ok",
        "sarvam_stt_tts": "configured" if settings.sarvam_api_key else "not_configured",
        "llm_provider": "configured" if settings.has_llm_credentials else "not_configured",
        "rusti_marketplace": (
            "configured" if settings.has_rusti_marketplace_integration else "not_configured"
        ),
        "calling_event_receiver": (
            "configured" if settings.has_calling_event_auth else "not_configured"
        ),
        "teler_telephony": (
            "configured" if settings.has_teler_telephony else "not_configured"
        ),
        "admin_dashboard": (
            "configured" if settings.has_admin_dashboard_auth else "not_configured"
        ),
        "auto_calling": "enabled" if settings.auto_call_enabled else "disabled",
        "exotel_telephony": (
            "configured"
            if settings.exotel_account_sid and settings.exotel_api_key and settings.exotel_api_token
            else "not_configured"
        ),
    }
    return ReadinessResponse(
        status="ready",
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
        checks=checks,
    )
