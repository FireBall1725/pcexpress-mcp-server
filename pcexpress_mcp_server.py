#!/usr/bin/env python3
"""
PC Express MCP Server - Model Context Protocol server for Loblaws grocery shopping

Works with all PC Express enabled banners:
- Zehrs (zehrs)
- Loblaws (loblaws)
- No Frills (nofrills)
- Real Canadian Superstore (superstore)
- Independent (independent)
- T&T Supermarket (tandt)

This server provides tools for:
- Searching past orders
- Searching for products
- Adding items to cart
- Removing items from cart
- Viewing cart contents
"""

import json
import logging
import os
from typing import Any
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from pcid_token import TokenManager

# Load .env if present (no-op when the launcher passes env directly)
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("pcexpress-mcp")


class PCExpressAPI:
    """Wrapper for PC Express API (works across all Loblaws banners)"""

    BASE_URL = "https://api.pcexpress.ca/pcx-bff/api/v1"

    # Static web API key (not user-specific). PCID auth lives in pcid_token/pcid_config.
    API_KEY = "C1xujSegT5j3ap3yexJjqhOfELwGKYvz"

    # Banner to website mapping
    BANNER_DOMAINS = {
        "zehrs": "www.zehrs.ca",
        "loblaws": "www.loblaws.ca",
        "nofrills": "www.nofrills.ca",
        "superstore": "www.realcanadiansuperstore.ca",
        "independent": "www.yourindependentgrocer.ca",
        "tandt": "www.tntsupermarket.com",
    }

    def __init__(
        self,
        token_manager: TokenManager,
        cart_id: str,
        store_id: str = "1234",
        banner: str = "zehrs",
    ):
        """
        Initialize PCExpressAPI client

        Args:
            token_manager: mints/refreshes PCID access tokens on demand
            cart_id: Active cart ID
            store_id: Store ID (4-digit code for your preferred store)
            banner: Store banner (zehrs, loblaws, nofrills, superstore, independent, tandt)
        """
        self.tokens = token_manager
        self._cart_id = cart_id
        self.store_id = store_id
        self.banner = banner.lower()
        self.domain = self.BANNER_DOMAINS.get(self.banner, "www.zehrs.ca")
        self.session = requests.Session()

    @property
    def cart_id(self) -> str:
        """The active cart id. Auto-discovered from the customer profile if not provided."""
        if not self._cart_id:
            self._cart_id = self._discover_cart_id()
        return self._cart_id

    def _cart_matches_banner(self, cart: dict) -> bool:
        """True when a cart belongs to the configured banner and a real account."""
        customer = cart.get("customer") or {}
        return (
            cart.get("bannerId") == self.banner
            and cart.get("status", "OPEN") == "OPEN"
            and customer.get("name") != "Anonymous"
        )

    def _discover_cart_id(self) -> str:
        """Find the account's open cart for the configured banner.

        The profile's `cartId` can point at a stale guest cart on another banner
        (an anonymous Superstore cart, say). Using it sends every add to the wrong
        store and fails with a 400, so the profile id is checked first and the
        carts list is the fallback.
        """
        customer = self.get_customer()
        candidate = customer.get("cartId")
        if candidate:
            cart = self._request("GET", f"{self.BASE_URL}/carts/{candidate}").json()
            if self._cart_matches_banner(cart):
                return candidate
            logger.warning(
                "Profile cartId %s is not an open %s cart (banner=%s, customer=%s); "
                "looking through the carts list",
                candidate,
                self.banner,
                cart.get("bannerId"),
                (cart.get("customer") or {}).get("name"),
            )

        # The carts list only carries id and modifiedTime, so each cart is fetched to
        # check its banner. Newest first, and capped since the first match wins.
        customer_id = customer.get("customerId") or customer.get("id")
        if customer_id:
            url = f"{self.BASE_URL}/customers/{customer_id}/carts"
            listed = self._request("GET", url, params={"banner": self.banner}).json().get("carts")
            listed = sorted(listed or [], key=lambda c: c.get("modifiedTime") or "", reverse=True)
            for entry in listed[:5]:
                if entry.get("id") in (None, candidate):
                    continue
                cart = self._request("GET", f"{self.BASE_URL}/carts/{entry['id']}").json()
                if self._cart_matches_banner(cart):
                    return entry["id"]

        raise ValueError(
            f"No open {self.banner} cart found on the account. Add an item in the "
            "PC Express app or website to create one, then retry."
        )

    def _refresh_cart_id(self) -> str | None:
        """Force re-discovery of the active cart id.

        Loblaws expires carts server-side; when that happens the cached id is
        dead and every /carts/{id} call 404s. Dropping the cache and discovering
        again picks up the account's current cart for the configured banner.
        """
        self._cart_id = None
        try:
            return self.cart_id
        except ValueError:
            return None

    def _request_cart(self, method: str, path: str, **kwargs) -> requests.Response:
        """Request a cart-scoped endpoint, self-healing a stale or wrong cart.

        `path` must contain a literal ``{cart_id}`` placeholder. On a 404 (the
        cached cart was deleted server-side) or a 400 (the cart is on another
        banner) the cart id is re-discovered once and the request retried. If no
        fresh cart exists, a clear error is raised instead of a bare 404.
        """
        stale_id = self.cart_id
        url = f"{self.BASE_URL}{path.format(cart_id=stale_id)}"
        try:
            return self._request(method, url, **kwargs)
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code not in (400, 404):
                raise
            fresh_id = self._refresh_cart_id()
            if fresh_id and fresh_id == stale_id and e.response.status_code == 400:
                raise  # same cart, so the request itself is bad
            if not fresh_id or fresh_id == stale_id:
                raise ValueError(
                    "The active cart no longer exists and the account has no "
                    "current cart. Add an item in the PC Express app or website "
                    "to create a fresh cart, then retry."
                ) from e
            url = f"{self.BASE_URL}{path.format(cart_id=fresh_id)}"
            return self._request(method, url, **kwargs)

    def get_customer(self) -> dict:
        """Customer profile: cartId, customerId, name, postalCode, PC Optimum status, etc."""
        url = f"{self.BASE_URL}/ecommerce/v2/{self.banner}/customers"
        return self._request("GET", url).json()

    def _get_headers(self) -> dict:
        """Get standard headers for API requests (fresh bearer each call)"""
        return {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en",
            "Authorization": f"Bearer {self.tokens.get_access_token()}",
            "Business-User-Agent": "PCXWEB",
            "Content-Type": "application/json",
            "Origin": f"https://{self.domain}",
            "Referer": f"https://{self.domain}/",
            "Site-Banner": self.banner,
            "x-apikey": self.API_KEY,
            "x-application-type": "Web",
            "x-loblaw-tenant-id": "ONLINE_GROCERIES",
            "baseSiteId": self.banner,
            "is-helios-account": "true",
        }

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        """Authenticated request with one transparent refresh-and-retry on 401."""
        headers = self._get_headers()
        resp = self.session.request(method, url, headers=headers, **kwargs)
        if resp.status_code == 401:
            headers["Authorization"] = f"Bearer {self.tokens.get_access_token(force=True)}"
            resp = self.session.request(method, url, headers=headers, **kwargs)
        resp.raise_for_status()
        return resp

    def get_historical_orders(self) -> dict:
        """
        Get list of past orders

        Returns:
            dict: Order history with list of orders
        """
        url = f"{self.BASE_URL}/ecommerce/v2/{self.banner}/customers/historical-orders"

        return self._request("GET", url).json()

    def get_order_details(self, order_id: str) -> dict:
        """
        Get details for a specific order including all items

        Args:
            order_id: The order ID

        Returns:
            dict: Order details including items, prices, etc.
        """
        url = f"{self.BASE_URL}/ecommerce/v2/{self.banner}/customers/historical-orders/{order_id}"

        return self._request("GET", url).json()

    def search_products(self, query: str, size: int = 48) -> dict:
        """
        Search for products and return the fields needed to add them to cart.

        Uses the authenticated pcx-bff product-search endpoint (the same API the
        other tools use), not website scraping. The endpoint requires lang, term,
        storeId, and banner at the top level of the body; the product array comes
        back under "results".

        Args:
            query: Search term (e.g., "milk", "ground beef")
            size: Maximum number of results to return (default: 48)

        Returns:
            dict: Search results with products including their codes
        """
        url = f"{self.BASE_URL}/products/search"

        payload = {
            "lang": "en",
            "term": query,
            "storeId": self.store_id,
            "banner": self.banner,
            "cartId": self.cart_id,
            "pagination": {"from": 0, "size": size},
        }

        data = self._request("POST", url, json=payload).json()

        products = []
        for item in data.get("results", [])[:size]:
            products.append(
                {
                    "code": item.get("code") or item.get("articleNumber"),
                    "name": item.get("name"),
                    "brand": item.get("brand"),
                    "packageSize": item.get("packageSize"),
                    "prices": item.get("prices"),
                    "dealPrice": item.get("dealPrice"),
                    "mopDealPrice": item.get("mopDealPrice"),
                    "pricingUnits": item.get("pricingUnits"),
                    "promotions": item.get("promotions"),
                    "memberOnlyPromotions": item.get("memberOnlyPromotions"),
                    "badges": item.get("badges"),
                    "dietaryTags": item.get("dietaryTags"),
                    "shoppable": item.get("shoppable"),
                    "fees": item.get("fees"),
                    "taxes": item.get("taxes"),
                    "stockStatus": item.get("stockStatus"),
                    "link": item.get("link") or item.get("webLink"),
                    "imageUrl": _product_image(item),
                    "offerType": item.get("offerType"),
                }
            )

        return {
            "query": query,
            "totalResults": data.get("pagination", {}).get("totalResults", len(products)),
            "products": products,
        }

    def get_product_details(self, product_code: str) -> dict:
        """
        Get detailed information about a specific product by its code

        Args:
            product_code: Product code (e.g., "20039684_EA")

        Returns:
            dict: Product details including name, price, availability, etc.
        """
        url = f"{self.BASE_URL}/products/{product_code}"

        return self._request("GET", url).json()

    def get_cart(self) -> dict:
        """
        Get current cart contents

        Returns:
            dict: Cart data including items
        """
        return self._request_cart("GET", "/carts/{cart_id}").json()

    def add_to_cart(
        self, product_code: str, quantity: int = 1, fulfillment_method: str = "pickup"
    ) -> dict:
        """
        Add item to cart or update quantity

        Args:
            product_code: Product code (e.g., "21657456_EA")
            quantity: Quantity to add (use 0 to remove)
            fulfillment_method: "pickup" or "delivery"

        Returns:
            dict: Updated cart data
        """
        payload = {
            "entries": {
                product_code: {
                    "quantity": quantity,
                    "fulfillmentMethod": fulfillment_method,
                    "sellerId": self.store_id,
                }
            }
        }

        return self._request_cart("POST", "/carts/{cart_id}?inventory=true", json=payload).json()

    def remove_from_cart(self, product_code: str) -> dict:
        """
        Remove item from cart

        Args:
            product_code: Product code to remove

        Returns:
            dict: Updated cart data
        """
        return self.add_to_cart(product_code, quantity=0)


# Initialize MCP server
app = Server("pcexpress-mcp")

# Global API client (will be initialized with credentials)
api_client: PCExpressAPI | None = None


def get_api_client() -> PCExpressAPI:
    """Get or initialize API client"""
    global api_client

    if api_client is None:
        # cart_id is optional — auto-discovered from the customer profile when omitted.
        cart_id = os.getenv("PCEXPRESS_CART_ID")
        store_id = os.getenv("PCEXPRESS_STORE_ID", "1234")
        banner = os.getenv("PCEXPRESS_BANNER", "zehrs")

        # TokenManager mints/refreshes access tokens from the stored refresh token.
        token_manager = TokenManager()
        api_client = PCExpressAPI(token_manager, cart_id, store_id, banner)

    return api_client


_VERBOSE = {
    "type": "boolean",
    "description": "Include the original response fields, including storefront metadata.",
    "default": False,
}

_IMAGE_FIELDS = ("primaryImage", "imageAssets", "images", "imageUrl", "image")
_STOREFRONT_FIELDS = {
    *_IMAGE_FIELDS,
    "webLink",
    "link",
    "analytics",
    "tracking",
    "sponsoredCreative",
    "storeConfig",
    "storeConfiguration",
    "customer",
    "payment",
    "giftCardPayment",
    "deliveryAddress",
    "subscriptionAvailableCadences",
}


def _product_image(product: dict) -> str | None:
    """Prefer the medium or small version of the first available photo."""
    sizes = (
        "mediumUrl",
        "smallUrl",
        "thumbnailUrl",
        "imageUrl",
        "url",
        "largeUrl",
        "extraLargeUrl",
    )
    for key in _IMAGE_FIELDS:
        assets = product.get(key)
        if not assets:
            continue
        for asset in assets if isinstance(assets, list) else [assets]:
            urls = (asset.get(size) for size in sizes) if isinstance(asset, dict) else (asset,)
            for url in urls:
                if isinstance(url, str) and url.startswith(("https://", "http://")):
                    return url
    return None


def _compact(value: Any, domain: str, parent: str = "") -> Any:
    """Keep every line and its prices, including zeros and false availability flags."""
    if isinstance(value, list):
        return [_compact(item, domain, parent) for item in value]
    if not isinstance(value, dict):
        return value

    result = {}
    for key, field in value.items():
        if key in _STOREFRONT_FIELDS or field is None or field == "":
            continue
        if parent == "product" and key == "description":
            continue
        if key == "environmentalHandlingFee" and value.get("ehfTotal") is not None:
            continue
        if key == "reasonCode" and "unit" in value:
            continue
        if parent.endswith("Badge") and key == "name" and field == value.get("type"):
            continue
        if key == "expiryDate" and field == "9999-12-31T00:00":
            continue
        if field == [] and key in {
            "promotions",
            "memberOnlyPromotions",
            "memberOnlyComparisonPrices",
            "fees",
            "taxes",
        }:
            continue
        cleaned = _compact(field, domain, key)
        if cleaned != {}:
            result[key] = cleaned

    if parent in {"products", "product", "offer", "entries", "items", "orderItems", "lineItems"}:
        # Cart offers carry the page link one level above the product photo.
        offer = result.get("offer", result)
        product = offer.get("product", offer) if isinstance(offer, dict) else result
        if isinstance(product, dict):
            if image := _product_image(value):
                product.setdefault("imageUrl", image)
            link = value.get("link") or value.get("webLink")
            if isinstance(link, str) and link.startswith(("/", "https://", "http://")):
                path = link.partition("?")[0].partition("#")[0]
                product.setdefault("link", urljoin(f"https://{domain}", path))
    return result


@app.list_tools()
async def list_tools() -> list[Tool]:
    """List available MCP tools"""
    return [
        Tool(
            name="search_past_orders",
            description=(
                "Search through past grocery orders to find previously purchased items. "
                "Returns a list of past orders with order IDs, dates, totals, and store info. "
                "Useful for finding items the user has purchased before."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verbose": _VERBOSE,
                    "limit": {
                        "type": "number",
                        "description": "Maximum number of orders to return (default: 10)",
                        "default": 10,
                    },
                },
            },
        ),
        Tool(
            name="get_order_items",
            description=(
                "Get detailed items from a specific past order. "
                "Returns all products from that order with names, quantities, and prices. "
                "Use this after search_past_orders to see what was in a specific order."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verbose": _VERBOSE,
                    "order_id": {
                        "type": "string",
                        "description": "The order ID from search_past_orders",
                    },
                },
                "required": ["order_id"],
            },
        ),
        Tool(
            name="search_products",
            description=(
                "Search for products by name or keyword. "
                "Returns product codes, sizes, prices, promotions, badges, and availability. "
                "Use get_product_details for the full product record."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verbose": _VERBOSE,
                    "query": {
                        "type": "string",
                        "description": "Search term (e.g., 'ice cream', 'milk', 'bananas')",
                    },
                    "limit": {
                        "type": "number",
                        "description": "Maximum number of results (default: 48)",
                        "default": 48,
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_product_details",
            description=(
                "Get detailed information about a specific product by its code. "
                "Use this after finding a product code from past orders. "
                "Returns full product details including name, price, brand, and availability."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "product_code": {
                        "type": "string",
                        "description": "Product code (e.g., '20039684_EA', '21218152_EA')",
                    }
                },
                "required": ["product_code"],
            },
        ),
        Tool(
            name="add_to_cart",
            description=(
                "Add a product to the shopping cart or update its quantity. "
                "Requires the product code from search results or past orders."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verbose": _VERBOSE,
                    "product_code": {
                        "type": "string",
                        "description": "Product code (e.g., '21657456_EA')",
                    },
                    "quantity": {
                        "type": "number",
                        "description": "Quantity to set (default: 1)",
                        "default": 1,
                    },
                    "fulfillment_method": {
                        "type": "string",
                        "description": "Fulfillment method: 'pickup' or 'delivery' (default: 'pickup')",
                        "enum": ["pickup", "delivery"],
                        "default": "pickup",
                    },
                },
                "required": ["product_code"],
            },
        ),
        Tool(
            name="remove_from_cart",
            description="Remove a product from the shopping cart completely.",
            inputSchema={
                "type": "object",
                "properties": {
                    "verbose": _VERBOSE,
                    "product_code": {
                        "type": "string",
                        "description": "Product code to remove",
                    },
                },
                "required": ["product_code"],
            },
        ),
        Tool(
            name="view_cart",
            description="View current shopping cart contents with all items, quantities, and prices.",
            inputSchema={"type": "object", "properties": {"verbose": _VERBOSE}},
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: Any) -> list[TextContent]:
    """Handle tool calls"""
    try:
        client = get_api_client()

        if name == "search_past_orders":
            limit = arguments.get("limit", 10)
            result = client.get_historical_orders()

            result = {
                "orders": result.get("orderHistory", [])[:limit],
                "totalOnlineOrders": result.get("onlineOrdersCount"),
                "totalOfflineOrders": result.get("offlineOrdersCount"),
            }

        elif name == "get_order_items":
            order_id = arguments["order_id"]
            result = client.get_order_details(order_id)

        elif name == "search_products":
            query = arguments["query"]
            limit = arguments.get("limit", 48)
            result = client.search_products(query, size=limit)

        elif name == "get_product_details":
            product_code = arguments["product_code"]
            result = client.get_product_details(product_code)

        elif name == "add_to_cart":
            product_code = arguments["product_code"]
            quantity = arguments.get("quantity", 1)
            fulfillment = arguments.get("fulfillment_method", "pickup")

            result = client.add_to_cart(product_code, quantity, fulfillment)

        elif name == "remove_from_cart":
            product_code = arguments["product_code"]
            result = client.remove_from_cart(product_code)

        elif name == "view_cart":
            result = client.get_cart()

        else:
            return [TextContent(type="text", text=f"Unknown tool: {name}")]

        if name != "get_product_details" and not (arguments or {}).get("verbose"):
            result = _compact(result, client.domain)
        return [TextContent(type="text", text=json.dumps(result, separators=(",", ":")))]

    except Exception as e:
        logger.error(f"Error in {name}: {str(e)}", exc_info=True)
        return [TextContent(type="text", text=f"Error: {str(e)}")]


async def main_stdio():
    """Run the MCP server over stdio (default; for Claude Desktop and local clients)."""
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def _build_http_app():
    """Starlette app serving MCP over SSE at /sse (posts to /messages/), plus an
    unauthenticated /health for probes. SSE is used rather than streamable-http because it
    proxies cleanly through Traefik. Set PCEXPRESS_MCP_BEARER to require a bearer on /sse."""
    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Mount, Route

    bearer = os.getenv("PCEXPRESS_MCP_BEARER")
    sse = SseServerTransport("/messages/")

    async def handle_sse(request):
        if bearer and request.headers.get("authorization") != f"Bearer {bearer}":
            return Response(status_code=401)
        async with sse.connect_sse(request.scope, request.receive, request._send) as (r, w):
            await app.run(r, w, app.create_initialization_options())
        return (
            Response()
        )  # SSE response is already sent; give Starlette a callable to close cleanly

    async def health(_request):
        return JSONResponse({"status": "ok"})

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/sse", handle_sse, methods=["GET"]),
            Mount("/messages/", app=sse.handle_post_message),
        ]
    )


def main_http():
    """Serve MCP over HTTP/SSE (for containers and Kubernetes)."""
    import uvicorn

    port = int(os.getenv("PCEXPRESS_HTTP_PORT", "8090"))
    logger.info("Serving MCP over SSE on 0.0.0.0:%s (endpoints: /sse, /health)", port)
    uvicorn.run(_build_http_app(), host="0.0.0.0", port=port)


if __name__ == "__main__":
    import asyncio
    import sys

    if "--http" in sys.argv or os.getenv("PCEXPRESS_HTTP") == "1":
        main_http()
    else:
        asyncio.run(main_stdio())
