"""Async outbound call REST client for FreJun Teler Voice API."""

import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from app.config import Settings
from app.config.logging_filters import redact_sensitive_text

logger = logging.getLogger("rusti_calling.teler_client")


def _extract_safe_error_detail(body: Any, status_code: int) -> str:
    """Extract sanitized error/validation summary without echoing raw inputs or secrets."""
    if not isinstance(body, dict):
        return f"HTTP {status_code}"

    raw_detail = body.get("detail") if body.get("detail") is not None else body.get("errors")
    parts: list[str] = []

    if isinstance(raw_detail, str) and raw_detail.strip():
        parts.append(raw_detail.strip())
    elif isinstance(raw_detail, list):
        for item in raw_detail[:5]:
            if isinstance(item, dict):
                loc = ".".join(str(x) for x in (item.get("loc") or ()) if x is not None)
                msg = str(item.get("msg") or item.get("message") or "").strip()
                if loc and msg:
                    parts.append(f"{loc}: {msg}")
                elif msg:
                    parts.append(msg)
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())

    for fallback_key in ("message", "error"):
        val = body.get(fallback_key)
        if isinstance(val, str) and val.strip() and val.strip() not in parts:
            parts.append(val.strip())

    if not parts:
        return f"HTTP {status_code}"
    return redact_sensitive_text("; ".join(parts))[:300]


class TelerClientError(RuntimeError):
    """Safe error raised when a FreJun Teler API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TelerClient:
    """Async client for FreJun Teler `POST /api/v1/voice/calls/initiate`."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.frejun.ai",
        timeout_secs: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise TelerClientError("TELER_API_KEY (or FREJUN_API_KEY) must be configured.")
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url.startswith(("http://", "https://")):
            raise TelerClientError("TELER_API_BASE_URL must be an http(s) URL.")

        self._api_key = cleaned_key
        self._base_url = cleaned_url
        self._timeout_secs = timeout_secs
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings) -> "TelerClient":
        """Create a TelerClient from validated application Settings."""
        resolved_key = settings.resolved_teler_api_key
        if not resolved_key:
            raise TelerClientError("TELER_API_KEY (or FREJUN_API_KEY) is not configured.")
        return cls(
            api_key=resolved_key.get_secret_value(),
            base_url=settings.teler_api_base_url,
        )

    async def initiate_outbound_call(
        self,
        *,
        from_number: str,
        to_number: str,
        flow_url: str,
        status_callback_url: str,
        record: bool = False,
    ) -> dict[str, Any]:
        """Queue an outbound call via `POST /api/v1/voice/calls/initiate`."""
        payload: dict[str, Any] = {
            "from_number": from_number.strip(),
            "to_number": to_number.strip(),
            "flow_url": flow_url.strip(),
            "status_callback_url": status_callback_url.strip(),
            "record": bool(record),
        }

        parsed_flow = urlsplit(payload["flow_url"])
        flow_query = parse_qs(parsed_flow.query, keep_blank_values=True)
        parsed_api = urlsplit(self._base_url)
        has_path_flow_call_token = (
            "/flow/c/" in parsed_flow.path
            and bool(parsed_flow.path.split("/flow/c/", 1)[1].strip("/"))
        )
        logged_flow_path = (
            "/api/telephony/teler/flow/c/[REDACTED]"
            if has_path_flow_call_token
            else parsed_flow.path
        )
        logger.info(
            "Initiating FreJun Teler outbound call (api_host=%s, api_path=/api/v1/voice/calls/initiate, "
            "flow_host=%s, flow_path=%s, flow_query_param_names=%s, has_flow_call_token=%s, has_flow_token=%s)",
            parsed_api.hostname,
            parsed_flow.hostname,
            logged_flow_path,
            sorted(flow_query.keys()),
            has_path_flow_call_token
            or bool(flow_query.get("flow_call_token") and flow_query["flow_call_token"][0]),
            bool(flow_query.get("flow_token") and flow_query["flow_token"][0]),
        )

        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout_secs,
                transport=self._transport,
                headers={
                    "x-api-key": self._api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            ) as client:
                response = await client.post("/api/v1/voice/calls/initiate", json=payload)
        except httpx.TimeoutException as exc:
            raise TelerClientError("FreJun Teler outbound call request timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise TelerClientError(
                f"Unable to reach FreJun Teler API ({exc.__class__.__name__}).",
                status_code=502,
            ) from exc

        try:
            body = response.json()
        except ValueError:
            body = {}

        if response.status_code >= 400:
            safe_detail = _extract_safe_error_detail(body, response.status_code)
            logger.warning(
                "FreJun Teler outbound call rejected (status_code=%s, detail=%s)",
                response.status_code,
                safe_detail,
            )
            raise TelerClientError(
                f"FreJun Teler rejected outbound call request: {safe_detail}",
                status_code=response.status_code,
            )

        if not isinstance(body, dict):
            return {"status": "queued"}
        return body
