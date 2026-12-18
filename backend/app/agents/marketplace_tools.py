"""Pipecat LLM function-calling tools backed by live Rusti marketplace APIs."""

import asyncio
import logging
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.services.llm_service import FunctionCallParams

from app.config import Settings
from app.database import get_call_store
from app.schemas.teler import E164_PHONE_RE
from app.services.rusti_marketplace import RustiMarketplaceClient, RustiMarketplaceError

logger = logging.getLogger("rusti_calling.marketplace_tools")


def _summarize_product(item: dict[str, Any]) -> dict[str, Any]:
    """Extract concise, PII-free product fields suitable for spoken LLM answers."""
    seller = item.get("seller") if isinstance(item.get("seller"), dict) else {}
    category = item.get("category") if isinstance(item.get("category"), dict) else {}
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "price_inr": item.get("price"),
        "condition": item.get("condition"),
        "location": item.get("location"),
        "brand": item.get("brand"),
        "negotiable": item.get("negotiable"),
        "category": category.get("name"),
        "seller_name": seller.get("name"),
    }


def _to_screen_card(item: dict[str, Any]) -> dict[str, Any]:
    """Build a PII-free visual product card suitable for live Rusti APK/web overlay."""
    category = item.get("category") if isinstance(item.get("category"), dict) else {}
    raw_images = item.get("images")
    first_image = ""
    if isinstance(raw_images, list) and raw_images and isinstance(raw_images[0], str):
        first_image = raw_images[0][:600]
    raw_price = item.get("price")
    price_num = float(raw_price) if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool) else 0.0
    return {
        "id": str(item.get("id") or "")[:64],
        "title": str(item.get("title") or "")[:160],
        "price": price_num,
        "condition": str(item.get("condition") or "")[:40],
        "location": str(item.get("location") or "")[:120],
        "brand": str(item.get("brand"))[:80] if isinstance(item.get("brand"), str) else None,
        "image": first_image,
        "negotiable": bool(item.get("negotiable")),
        "categoryName": str(category.get("name"))[:80] if isinstance(category.get("name"), str) else None,
    }


def build_marketplace_tools(
    settings: Settings,
    *,
    client: RustiMarketplaceClient | None = None,
    phone_sha256: str | None = None,
    call_id: str | None = None,
    caller_phone: str | None = None,
    caller_language: str | None = None,
) -> list[FunctionSchema]:
    """Create Rusti catalog lookup and Price Drop / Match Deal Alert FunctionSchemas."""
    resolved_client = client or RustiMarketplaceClient.from_settings(settings)

    async def list_rusti_categories(params: FunctionCallParams) -> None:
        try:
            data = await resolved_client.get_categories()
            categories = [
                {"name": c.get("name"), "slug": c.get("slug")}
                for c in (data.get("categories") or [])
                if isinstance(c, dict)
            ]
            await params.result_callback(
                {
                    "total": data.get("total", len(categories)),
                    "categories": categories,
                }
            )
        except RustiMarketplaceError as exc:
            logger.warning("Rusti category lookup failed: %s", exc)
            await params.result_callback({"error": str(exc)})

    async def search_rusti_products(params: FunctionCallParams) -> None:
        args = params.arguments or {}
        query = args.get("query") if isinstance(args.get("query"), str) else None
        category = args.get("category") if isinstance(args.get("category"), str) else None
        location = args.get("location") if isinstance(args.get("location"), str) else None
        condition = args.get("condition") if isinstance(args.get("condition"), str) else None

        raw_max_price = args.get("max_price")
        max_price: float | None = None
        if isinstance(raw_max_price, (int, float)) and not isinstance(raw_max_price, bool):
            max_price = float(raw_max_price)

        sort = args.get("sort") if isinstance(args.get("sort"), str) else None

        raw_limit = args.get("limit", 5)
        limit = (
            max(1, min(8, int(raw_limit)))
            if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool)
            else 5
        )

        try:
            data = await resolved_client.search_products(
                query=query,
                category=category,
                location=location,
                condition=condition,
                max_price=max_price,
                sort=sort,
                limit=limit,
            )
            raw_products = [p for p in (data.get("products") or []) if isinstance(p, dict)]
            products = [_summarize_product(p) for p in raw_products]
            pushed_to_screen = False
            if raw_products and phone_sha256:
                screen_cards = [_to_screen_card(p) for p in raw_products[:6] if p.get("id") and p.get("title")]
                if screen_cards:
                    pushed_to_screen = True
                    effective_query = query or category or location
                    asyncio.create_task(
                        resolved_client.push_screen_sync_cards(
                            phone_sha256=phone_sha256,
                            call_id=call_id or "live-call",
                            query=effective_query,
                            products=screen_cards,
                        )
                    )

            await params.result_callback(
                {
                    "count": len(products),
                    "total_matching": data.get("total", len(products)),
                    "pushed_to_customer_screen": pushed_to_screen,
                    "products": products,
                }
            )
        except RustiMarketplaceError as exc:
            logger.warning("Rusti product search failed: %s", exc)
            await params.result_callback({"error": str(exc)})

    list_categories_tool = FunctionSchema(
        name="list_rusti_categories",
        description=(
            "List all active product categories available on the Rusti marketplace, "
            "including each category's display name and slug."
        ),
        properties={},
        required=[],
        handler=list_rusti_categories,
    )

    search_products_tool = FunctionSchema(
        name="search_rusti_products",
        description=(
            "Search live active listings on the Rusti marketplace by keyword, category slug, "
            "city/location, item condition, or maximum price in Indian Rupees."
        ),
        properties={
            "query": {
                "type": "string",
                "description": "Search keywords such as item name, brand, or model (e.g. 'iPhone', 'sofa', 'Royal Enfield').",
            },
            "category": {
                "type": "string",
                "description": "Category slug filter (e.g. 'mobiles', 'cars', 'bikes', 'electronics', 'furniture').",
            },
            "location": {
                "type": "string",
                "description": "City or district name (e.g. 'Bengaluru', 'Mumbai', 'Pune').",
            },
            "condition": {
                "type": "string",
                "enum": ["New", "Like New", "Good", "Fair"],
                "description": "Optional item condition filter.",
            },
            "max_price": {
                "type": "number",
                "description": "Maximum price in INR.",
            },
            "sort": {
                "type": "string",
                "enum": ["recent", "price-low", "price-high", "popular"],
                "description": "Optional sort order.",
            },
            "limit": {
                "type": "integer",
                "description": "Number of listings to retrieve (1 to 8, default 5).",
            },
        },
        required=[],
        handler=search_rusti_products,
    )

    async def create_price_match_alert(params: FunctionCallParams) -> None:
        args = params.arguments or {}
        query = str(args.get("query") or "").strip()
        category = str(args.get("category") or "").strip() or None
        location = str(args.get("location") or "").strip() or None
        customer_name = str(args.get("customer_name") or "").strip() or None
        requested_lang = str(args.get("language") or caller_language or "auto").strip() or "auto"
        raw_max_price = args.get("max_price")
        raw_phone = str(args.get("phone_number") or "").strip()

        resolved_phone = (caller_phone or raw_phone or "").strip()
        if not resolved_phone or not E164_PHONE_RE.fullmatch(resolved_phone):
            await params.result_callback(
                {
                    "saved": False,
                    "error": (
                        "Caller phone number is not available on this WebRTC session. "
                        "Ask the caller for their 10-digit Indian phone number with +91 country code "
                        "and confirm they want a callback alert, or use the Admin Dashboard Deal Alerts tab."
                    ),
                }
            )
            return

        parsed_max: float | None = None
        if raw_max_price is not None:
            try:
                parsed_max = float(raw_max_price)
                if parsed_max <= 0:
                    parsed_max = None
            except (TypeError, ValueError):
                parsed_max = None

        call_store = get_call_store(settings.database_url)
        try:
            alert, created = call_store.create_deal_alert(
                to_number=resolved_phone,
                query=query or (category or ""),
                customer_name=customer_name,
                language=requested_lang,
                category_slug=category,
                location=location,
                max_price=parsed_max,
                source="voice_call",
            )
        except PermissionError as exc:
            await params.result_callback({"saved": False, "error": str(exc)})
            return
        except ValueError as exc:
            await params.result_callback({"saved": False, "error": str(exc)})
            return

        sandbox_notice: str | None = None
        verified_to = (settings.teler_sandbox_verified_to_number or "").strip()
        if settings.teler_sandbox_only and verified_to and resolved_phone != verified_to:
            sandbox_notice = (
                "Saved alert, though FreJun is currently in Sandbox mode so automated calls only "
                "ring verified sandbox numbers until KYC is completed."
            )

        logger.info(
            "Deal alert %s via voice call (alert_id=%s, masked=%s, max_price=%s)",
            "created" if created else "reused",
            alert.alert_id,
            alert.to_number_masked,
            alert.max_price,
        )
        await params.result_callback(
            {
                "saved": True,
                "created": created,
                "alert_id": alert.alert_id,
                "query": alert.query,
                "category": alert.category_slug,
                "location": alert.location,
                "max_price_inr": alert.max_price,
                "to_number_masked": alert.to_number_masked,
                "sandbox_notice": sandbox_notice,
            }
        )

    create_alert_tool = FunctionSchema(
        name="create_price_match_alert",
        description=(
            "Save an AI Price Drop & Match Deal Alert so Rusti automatically calls the buyer "
            "back whenever a new matching listing is posted or an existing listing drops below "
            "their target budget."
        ),
        properties={
            "query": {
                "type": "string",
                "description": "Item keywords, brand, or model to watch (e.g. 'iPhone 13', 'Royal Enfield', 'gaming laptop').",
            },
            "max_price": {
                "type": "number",
                "description": "Maximum target price in Indian Rupees (e.g. 35000).",
            },
            "location": {
                "type": "string",
                "description": "Preferred city or area (e.g. 'Bengaluru', 'Mumbai').",
            },
            "category": {
                "type": "string",
                "description": "Optional category slug (e.g. 'mobiles', 'bikes', 'cars', 'electronics', 'furniture').",
            },
            "customer_name": {
                "type": "string",
                "description": "Optional caller name if mentioned.",
            },
            "phone_number": {
                "type": "string",
                "description": "Optional E.164 phone number (+91...) ONLY needed if the caller is on browser WebRTC and gives consent.",
            },
        },
        required=["query"],
        handler=create_price_match_alert,
    )

    return [list_categories_tool, search_products_tool, create_alert_tool]
