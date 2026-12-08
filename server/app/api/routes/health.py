"""Health check routes.

* ``GET /api/v1/health`` — PUBLIC, unauthenticated: only ``{"status": ...}``
  (``ok`` / ``degraded``, HTTP 200 either way). No MySQL state, disk sizes,
  version or degradation reason is disclosed (harden-prod-api-surface).
* ``GET /api/v1/health/details`` — requires ``X-API-Key``: the full
  diagnostic payload for operators.
"""

import asyncio
import logging
import shutil

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_client
from app.config import settings
from app.db.database import get_db
from app.models.client import Client
from app.services.storage_probe import probe_storage_writable_cached

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["health"])


class HealthResponse(BaseModel):
    """Public health response: status only."""

    status: str


class HealthDetailsResponse(BaseModel):
    """Authenticated health diagnostics."""

    status: str
    version: str
    mysql: str
    storage_available_mb: float
    storage_total_mb: float
    description: str | None = None
    api_version: str = "v1"


async def _collect_health(db: AsyncSession) -> HealthDetailsResponse:
    """Run the MySQL / capacity / write-probe checks (all off the event loop
    where they touch the filesystem)."""
    mysql_status = "ok"
    try:
        await db.execute(text("SELECT 1"))
    except Exception as e:
        logger.warning("MySQL health check failed: %s", e)
        mysql_status = "unavailable"

    storage_usage = await asyncio.to_thread(shutil.disk_usage, settings.storage_root)
    storage_available_mb = round(storage_usage.free / (1024 * 1024), 1)
    storage_total_mb = round(storage_usage.total / (1024 * 1024), 1)

    # Storage write probe (startup-resilience D2): rate-limited to one
    # probe per 30 s (result cached). It creates, fsyncs and unlinks a file,
    # so it runs in a worker thread — a slow disk must not stall the single
    # event loop. The failure cause goes to the logs at WARNING (in the
    # probe), never into a public response.
    storage_writable = await asyncio.to_thread(
        probe_storage_writable_cached, settings.storage_root
    )

    overall_status = "ok"
    description = None
    if mysql_status != "ok":
        overall_status = "degraded"
        description = f"MySQL is {mysql_status}"
    elif storage_available_mb < 100:
        overall_status = "degraded"
        description = f"Storage nearly full ({storage_available_mb:.0f} MB available)"
    elif not storage_writable:
        overall_status = "degraded"
        description = "Storage is not writable"

    return HealthDetailsResponse(
        status=overall_status,
        version="1.0.0",
        mysql=mysql_status,
        storage_available_mb=storage_available_mb,
        storage_total_mb=storage_total_mb,
        description=description,
    )


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Server health check",
    description="Returns the overall server status (ok or degraded). "
    "No authentication required; no infrastructure detail is exposed.",
)
async def health_check(
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> HealthResponse:
    """Public liveness/degradation signal (status only, always HTTP 200)."""
    details = await _collect_health(db)
    return HealthResponse(status=details.status)


@router.get(
    "/health/details",
    response_model=HealthDetailsResponse,
    summary="Detailed server health (authenticated)",
    description="Operator diagnostics: MySQL state, storage capacity and the "
    "degradation reason. Requires a valid X-API-Key.",
)
async def health_details(
    _client: Client = Depends(get_current_client),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> HealthDetailsResponse:
    """Full health diagnostics for an authenticated client."""
    return await _collect_health(db)
