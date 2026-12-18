"""Schemas for root and health check endpoints."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class RootResponse(BaseModel):
    """Metadata returned by the root service endpoint."""

    service: str
    status: Literal["running"]
    version: str
    environment: str
    docs_url: str
    health_url: str


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: Literal["ok"]
    service: str
    version: str
    environment: str
    timestamp: datetime = Field(description="Current UTC timestamp in ISO-8601 format.")


class ReadinessResponse(BaseModel):
    """Readiness probe response reporting active Phase 1 checks."""

    status: Literal["ready", "not_ready"]
    service: str
    version: str
    environment: str
    timestamp: datetime
    checks: dict[str, str]
