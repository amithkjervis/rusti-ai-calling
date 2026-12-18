"""API routes package."""

from fastapi import APIRouter

from app.api.admin import router as admin_router
from app.api.events import router as events_router
from app.api.health import router as health_router
from app.api.teler import router as teler_router
from app.api.webrtc import router as webrtc_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(webrtc_router)
api_router.include_router(events_router)
api_router.include_router(teler_router)
api_router.include_router(admin_router)

__all__ = ["api_router"]
