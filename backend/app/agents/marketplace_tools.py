"""Pipecat LLM function-calling tools backed by live Rusti marketplace APIs."""

import logging
from typing import Any

from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.services.llm_service import FunctionCallParams

from app.config import Settings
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


def build_marketplace_tools(
    settings: Settings,
    *,
    client: RustiMarketplaceClient | None = None,
) -> list[FunctionSchema]:
    """Create read-only Rusti catalog FunctionSchemas with attached async handlers."""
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
            products = [
                _summarize_product(p)
                for p in (data.get("products") or [])
                if isinstance(p, dict)
            ]
            await params.result_callback(
                {
                    "count": len(products),
                    "total_matching": data.get("total", len(products)),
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

    return [list_categories_tool, search_products_tool]
