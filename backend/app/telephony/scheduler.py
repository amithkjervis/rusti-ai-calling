"""Async background scheduler that dispatches due scheduled outbound calls."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging

from fastapi import HTTPException

from app.config import Settings
from app.database import get_call_store
from app.telephony.outbound import dispatch_outbound_call
from app.telephony.teler_client import TelerClient, TelerClientError

logger = logging.getLogger("rusti_calling.scheduler")

_IST_OFFSET = timedelta(hours=5, minutes=30)


def is_within_ist_calling_hours(now_utc: datetime, start_hour: int, end_hour: int) -> bool:
    """Return True if now_utc converted to IST falls within [start_hour, end_hour)."""
    ist_now = now_utc.astimezone(timezone(_IST_OFFSET))
    if start_hour < end_hour:
        return start_hour <= ist_now.hour < end_hour
    if start_hour > end_hour:
        return ist_now.hour >= start_hour or ist_now.hour < end_hour
    return True


class CallScheduler:
    """Polls SQLite scheduled_calls and dispatches due jobs via FreJun Teler."""

    def __init__(self, settings: Settings, *, client: TelerClient | None = None) -> None:
        self._settings = settings
        self._client = client
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def process_due_calls_once(self, *, now_utc: datetime | None = None) -> int:
        """Claim and dispatch all currently due scheduled calls once. Returns processed count."""
        now = now_utc or datetime.now(timezone.utc)
        store = get_call_store(self._settings.database_url)
        claimed = store.claim_due_scheduled_calls(now_utc=now, limit=10)
        if not claimed:
            return 0

        try:
            client = self._client or TelerClient.from_settings(self._settings)
        except TelerClientError as exc:
            for item in claimed:
                store.complete_scheduled_call(
                    item.job.job_id,
                    status="failed",
                    error_message=str(exc),
                )
            return len(claimed)

        for item in claimed:
            job = item.job
            if job.trigger_source == "auto_event" and not is_within_ist_calling_hours(
                now,
                self._settings.allowed_calling_start_hour_ist,
                self._settings.allowed_calling_end_hour_ist,
            ):
                store.complete_scheduled_call(
                    job.job_id,
                    status="failed",
                    error_message="Outside allowed IST calling hours.",
                )
                continue

            try:
                result = await dispatch_outbound_call(
                    settings=self._settings,
                    client=client,
                    to_number=item.to_number,
                    consent_granted=job.consent_granted,
                    opted_out=False,
                    idempotency_key=f"sched:{job.job_id}",
                    language=job.language,
                    record=False,
                    trigger_source=job.trigger_source,
                    context_note=job.context_note,
                    enforce_sandbox_only=self._settings.teler_sandbox_only,
                )
                store.complete_scheduled_call(
                    job.job_id,
                    status="dispatched",
                    linked_internal_call_id=result.record.internal_call_id,
                )
            except HTTPException as exc:
                store.complete_scheduled_call(
                    job.job_id,
                    status="failed",
                    error_message=str(exc.detail),
                )
            except Exception as exc:
                logger.warning("Scheduled call dispatch failed (job_id=%s): %s", job.job_id, exc)
                store.complete_scheduled_call(
                    job.job_id,
                    status="failed",
                    error_message="Unexpected scheduler dispatch error.",
                )
        return len(claimed)

    async def _run_loop(self) -> None:
        logger.info(
            "Call scheduler started (poll_interval=%.1fs)",
            self._settings.scheduler_poll_interval_secs,
        )
        while not self._stop_event.is_set():
            try:
                await self.process_due_calls_once()
            except Exception as exc:
                logger.exception("Call scheduler loop error: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.scheduler_poll_interval_secs,
                )
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        """Recover any stranded dispatching jobs and start the background scheduler loop."""
        try:
            recovered = get_call_store(self._settings.database_url).recover_stale_dispatching_calls()
            if recovered:
                logger.info("Recovered %s stale dispatching scheduled call(s) on startup", recovered)
        except Exception as exc:
            logger.warning("Failed to check stale dispatching calls on startup: %s", exc)
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop the background scheduler loop cleanly."""
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
