"""Tests for Rusti marketplace client, Pipecat tools, and prompt switching."""

import asyncio
import json

import httpx
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.llm_service import FunctionCallParams

from app.agents import build_initial_messages, build_marketplace_tools
from app.config import Settings
from app.services import RustiMarketplaceClient, RustiMarketplaceError


def test_marketplace_client_categories_products_and_orders() -> None:
    """Client should send expected headers/params and never leak secrets on error."""
    captured: list[tuple[str, str, dict[str, str], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (
                request.method,
                str(request.url),
                dict(request.headers),
                request.content.decode("utf-8") if request.content else None,
            )
        )
        if request.url.path == "/api/internal/assistant/categories":
            return httpx.Response(
                200,
                json={"categories": [{"id": "c1", "name": "Mobiles", "slug": "mobiles"}], "total": 1},
            )
        if request.url.path == "/api/internal/assistant/products":
            return httpx.Response(
                200,
                json={
                    "products": [
                        {
                            "id": "p1",
                            "title": "iPhone 14",
                            "price": 45000,
                            "condition": "Like New",
                            "location": "Bengaluru",
                            "brand": "Apple",
                            "negotiable": True,
                            "category": {"name": "Mobiles", "slug": "mobiles"},
                            "seller": {"id": "s1", "name": "Asha"},
                        }
                    ],
                    "count": 1,
                    "total": 1,
                    "limit": 5,
                    "offset": 0,
                },
            )
        if request.url.path == "/api/internal/assistant/customers/verify":
            return httpx.Response(
                200,
                json={
                    "verified": True,
                    "verificationToken": "av1.u1.9999999999.sig",
                    "expiresInSeconds": 600,
                    "customer": {"id": "u1", "name": "Test User"},
                },
            )
        if request.url.path == "/api/internal/assistant/orders":
            return httpx.Response(
                200,
                json={"orders": [{"id": "ord-1", "status": "placed", "total": 45000}], "total": 1, "limit": 10},
            )
        return httpx.Response(404, json={"error": "Not found"})

    client = RustiMarketplaceClient(
        base_url="http://192.168.68.120:3000",
        api_key="super-secret-assistant-key",
        transport=httpx.MockTransport(handler),
    )

    async def _run() -> None:
        cats = await client.get_categories()
        assert cats["total"] == 1

        prods = await client.search_products(query="iPhone", category="mobiles", limit=99)
        assert prods["products"][0]["title"] == "iPhone 14"

        verified = await client.verify_customer_session(session_token="v1.u1.9999.sig")
        assert verified["verified"] is True

        orders = await client.get_customer_orders(
            verification_token="av1.u1.9999999999.sig",
            order_id="ord-1",
        )
        assert orders["orders"][0]["id"] == "ord-1"

    asyncio.run(_run())

    assert captured[0][2]["x-assistant-api-key"] == "super-secret-assistant-key"
    assert "limit=50" in captured[1][1]
    assert "q=iPhone" in captured[1][1]
    assert json.loads(captured[2][3] or "{}") == {"sessionToken": "v1.u1.9999.sig"}
    assert captured[3][2]["x-customer-verification"] == "av1.u1.9999999999.sig"


def test_marketplace_client_error_does_not_leak_api_key() -> None:
    """HTTP error messages must not include the x-assistant-api-key secret."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "Invalid service credential"})

    secret = "secret-key-do-not-expose"
    client = RustiMarketplaceClient(
        base_url="http://192.168.68.120:3000",
        api_key=secret,
        transport=httpx.MockTransport(handler),
    )
    try:
        asyncio.run(client.get_categories())
        raise AssertionError("Expected RustiMarketplaceError")
    except RustiMarketplaceError as exc:
        assert exc.status_code == 401
        assert secret not in str(exc)


def test_marketplace_tools_and_live_prompt() -> None:
    """Pipecat tools should summarize products cleanly and attach to LLMContext."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/internal/assistant/categories":
            return httpx.Response(
                200,
                json={"categories": [{"id": "c1", "name": "Electronics", "slug": "electronics"}], "total": 1},
            )
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "id": "p1",
                        "title": "Sony Headphones",
                        "price": 7500,
                        "condition": "Good",
                        "location": "Bengaluru",
                        "brand": "Sony",
                        "negotiable": False,
                        "category": {"name": "Electronics"},
                        "seller": {"name": "Ravi"},
                    }
                ],
                "total": 1,
            },
        )

    settings = Settings(
        _env_file=None,
        app_env="test",
        rusti_marketplace_base_url="http://192.168.68.120:3000",
        rusti_assistant_api_key="test-key",
    )
    assert settings.has_rusti_marketplace_integration is True

    client = RustiMarketplaceClient(
        base_url="http://192.168.68.120:3000",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    tools = build_marketplace_tools(settings, client=client)
    assert [t.name for t in tools] == [
        "list_rusti_categories",
        "search_rusti_products",
        "create_price_match_alert",
    ]

    live_msgs = build_initial_messages("en-IN", live_marketplace_enabled=True)
    assert "MOCK MARKETPLACE DATA" not in live_msgs[0]["content"]
    assert "search_rusti_products" in live_msgs[0]["content"]

    mock_msgs = build_initial_messages("en-IN", live_marketplace_enabled=False)
    assert "MOCK MARKETPLACE DATA" in mock_msgs[0]["content"]

    ctx = LLMContext(live_msgs, tools=ToolsSchema(standard_tools=tools))
    assert ctx.tools is not None

    results: list[dict] = []

    async def _cb(payload: dict) -> None:
        results.append(payload)

    async def _invoke_tools() -> None:
        for tool, args in ((tools[0], {}), (tools[1], {"query": "Sony", "max_price": 10000})):
            params = FunctionCallParams(
                function_name=tool.name,
                tool_call_id="tc-1",
                arguments=args,
                llm=None,  # type: ignore[arg-type]
                pipeline_worker=None,  # type: ignore[arg-type]
                context=ctx,
                result_callback=_cb,  # type: ignore[arg-type]
            )
            assert tool.handler is not None
            await tool.handler(params)

    asyncio.run(_invoke_tools())
    assert results[0]["categories"] == [{"name": "Electronics", "slug": "electronics"}]
    assert results[1]["products"][0]["title"] == "Sony Headphones"
    assert results[1]["products"][0]["price_inr"] == 7500
    assert results[1]["products"][0]["seller_name"] == "Ravi"


def test_marketplace_tools_push_live_screen_sync_when_phone_hash_present() -> None:
    """When phone_sha256 is attached to a call, product searches push visual cards to rustiapp."""
    pushed_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/internal/assistant/screen-sync":
            pushed_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"synced": True, "count": 1})
        return httpx.Response(
            200,
            json={
                "products": [
                    {
                        "id": "prod_bike_1",
                        "title": "Royal Enfield Classic 350",
                        "price": 125000,
                        "condition": "Good",
                        "location": "Bengaluru",
                        "brand": "Royal Enfield",
                        "images": ["https://res.cloudinary.com/demo/image/upload/sample.jpg"],
                        "negotiable": True,
                        "category": {"name": "Bikes"},
                        "seller": {"name": "Karthik"},
                    }
                ],
                "total": 1,
            },
        )

    settings = Settings(
        _env_file=None,
        app_env="test",
        rusti_marketplace_base_url="https://rustiapp-production.up.railway.app",
        rusti_assistant_api_key="test-key",
    )
    client = RustiMarketplaceClient(
        base_url="https://rustiapp-production.up.railway.app",
        api_key="test-key",
        transport=httpx.MockTransport(handler),
    )
    phone_hash = "a" * 64
    tools = build_marketplace_tools(
        settings,
        client=client,
        phone_sha256=phone_hash,
        call_id="cs_screen_sync_1",
    )
    search_tool = tools[1]
    ctx = LLMContext(build_initial_messages("auto", live_marketplace_enabled=True), tools=ToolsSchema(standard_tools=tools))
    results: list[dict] = []

    async def _cb(payload: dict) -> None:
        results.append(payload)

    async def _run() -> None:
        params = FunctionCallParams(
            function_name=search_tool.name,
            tool_call_id="tc-sync",
            arguments={"query": "Royal Enfield", "location": "Bengaluru"},
            llm=None,  # type: ignore[arg-type]
            pipeline_worker=None,  # type: ignore[arg-type]
            context=ctx,
            result_callback=_cb,  # type: ignore[arg-type]
        )
        assert search_tool.handler is not None
        await search_tool.handler(params)
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert results[0]["pushed_to_customer_screen"] is True
    assert len(pushed_payloads) == 1
    sync = pushed_payloads[0]
    assert sync["phoneSha256"] == phone_hash
    assert sync["callId"] == "cs_screen_sync_1"
    assert sync["query"] == "Royal Enfield"
    assert sync["products"][0]["id"] == "prod_bike_1"
    assert sync["products"][0]["image"].startswith("https://")
