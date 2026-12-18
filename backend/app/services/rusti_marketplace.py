"""Async read-only client for Rusti marketplace internal assistant endpoints."""

from typing import Any

import httpx

from app.config import Settings


class RustiMarketplaceError(RuntimeError):
    """Safe error raised when a Rusti marketplace API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RustiMarketplaceClient:
    """Async HTTP client for Rusti marketplace `/api/internal/assistant/*` routes."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_secs: float = 6.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url.startswith(("http://", "https://")):
            raise RustiMarketplaceError("RUSTI_MARKETPLACE_BASE_URL must be an http(s) URL.")
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise RustiMarketplaceError("RUSTI_ASSISTANT_API_KEY must be configured.")

        self._base_url = cleaned_url
        self._api_key = cleaned_key
        self._timeout_secs = timeout_secs
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings) -> "RustiMarketplaceClient":
        """Create a RustiMarketplaceClient from validated application Settings."""
        if not settings.rusti_marketplace_base_url:
            raise RustiMarketplaceError("RUSTI_MARKETPLACE_BASE_URL is not configured.")
        if not settings.rusti_assistant_api_key:
            raise RustiMarketplaceError("RUSTI_ASSISTANT_API_KEY is not configured.")
        return cls(
            base_url=settings.rusti_marketplace_base_url,
            api_key=settings.rusti_assistant_api_key.get_secret_value(),
            timeout_secs=settings.rusti_marketplace_timeout_secs,
        )

    def _build_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout_secs,
            transport=self._transport,
            headers={
                "x-assistant-api-key": self._api_key,
                "Accept": "application/json",
            },
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._build_client() as client:
                response = await client.request(
                    method=method,
                    url=path,
                    params=params,
                    json=json_body,
                    headers=extra_headers,
                )
        except httpx.TimeoutException as exc:
            raise RustiMarketplaceError("Rusti marketplace request timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise RustiMarketplaceError(
                f"Unable to reach Rusti marketplace ({exc.__class__.__name__}).",
                status_code=502,
            ) from exc

        try:
            payload = response.json()
        except ValueError:
            payload = {}

        if response.status_code >= 400:
            detail = (
                payload.get("error")
                if isinstance(payload, dict) and isinstance(payload.get("error"), str)
                else f"HTTP {response.status_code}"
            )
            raise RustiMarketplaceError(
                f"Rusti marketplace rejected request: {detail}",
                status_code=response.status_code,
            )

        if not isinstance(payload, dict):
            raise RustiMarketplaceError("Unexpected response format from Rusti marketplace.")
        return payload

    async def get_categories(self) -> dict[str, Any]:
        """Fetch active Rusti marketplace categories."""
        return await self._request("GET", "/api/internal/assistant/categories")

    async def search_products(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        location: str | None = None,
        condition: str | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        sort: str | None = None,
        limit: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search active Rusti marketplace listings via read-only internal API."""
        clamped_limit = max(1, min(50, int(limit)))
        clamped_offset = max(0, min(5000, int(offset)))
        if min_price is not None and max_price is not None and min_price > max_price:
            raise RustiMarketplaceError("min_price cannot exceed max_price.", status_code=400)

        params: dict[str, Any] = {
            "limit": clamped_limit,
            "offset": clamped_offset,
        }
        if query and query.strip():
            params["q"] = query.strip()[:120]
        if category and category.strip():
            params["category"] = category.strip()
        if location and location.strip():
            params["location"] = location.strip()
        if condition and condition.strip():
            params["condition"] = condition.strip()
        if min_price is not None:
            params["minPrice"] = min_price
        if max_price is not None:
            params["maxPrice"] = max_price
        if sort and sort.strip():
            params["sort"] = sort.strip()

        return await self._request("GET", "/api/internal/assistant/products", params=params)

    async def verify_customer_session(self, *, session_token: str) -> dict[str, Any]:
        """Exchange a verified Rusti customer session token for a short-lived av1.* token."""
        cleaned = session_token.strip()
        if not cleaned:
            raise RustiMarketplaceError("Customer session token is required.", status_code=400)
        return await self._request(
            "POST",
            "/api/internal/assistant/customers/verify",
            json_body={"sessionToken": cleaned},
        )

    async def get_customer_orders(
        self,
        *,
        verification_token: str,
        order_id: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fetch PII-free order summaries for an already-verified customer."""
        cleaned_token = verification_token.strip()
        if not cleaned_token:
            raise RustiMarketplaceError(
                "Customer verification token is required for order lookup.",
                status_code=401,
            )

        clamped_limit = max(1, min(20, int(limit)))
        params: dict[str, Any] = {"limit": clamped_limit}
        if order_id and order_id.strip():
            params["orderId"] = order_id.strip()

        return await self._request(
            "GET",
            "/api/internal/assistant/orders",
            params=params,
            extra_headers={"x-customer-verification": cleaned_token},
        )

    async def push_screen_sync_cards(
        self,
        *,
        phone_sha256: str,
        call_id: str,
        query: str | None,
        products: list[dict[str, Any]],
    ) -> bool:
        """Push live visual product cards to the matching customer's Rusti app/web screen."""
        cleaned_sha = phone_sha256.strip().lower()
        cleaned_call = call_id.strip()
        if len(cleaned_sha) != 64 or not cleaned_call or not products:
            return False
        payload = {
            "phoneSha256": cleaned_sha,
            "callId": cleaned_call,
            "query": query.strip()[:160] if isinstance(query, str) and query.strip() else None,
            "products": products[:6],
        }
        try:
            await self._request("POST", "/api/internal/assistant/screen-sync", json_body=payload)
            return True
        except RustiMarketplaceError:
            return False
