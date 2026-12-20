"""MCP responses with synthetic PC Express data."""

import asyncio
import json
from unittest.mock import Mock

import pcexpress_mcp_server as server


def call(name, **arguments):
    (content,) = asyncio.run(server.call_tool(name, arguments))
    assert "\n" not in content.text
    return json.loads(content.text)


def test_search_keeps_requested_products_and_shopping_fields(monkeypatch):
    api = server.PCExpressAPI(Mock(), "cart")
    monkeypatch.setattr(server, "api_client", api)
    fields = {
        "name": "Milk",
        "brand": "Dairy",
        "packageSize": "2 L",
        "prices": {
            "price": {"value": 3},
            "wasPrice": {"value": 4},
            "comparisonPrices": [{"value": 0.15, "quantity": 100, "unit": "ml"}],
        },
        "dealPrice": 3,
        "promotions": [{"text": "Limit 2", "expiryDate": "2026-01-01"}],
        "badges": {"textBadge": {"text": "Organic", "type": "ORGANIC"}},
        "shoppable": False,
        "stockStatus": "OUT_OF_STOCK",
    }
    assets = [
        {"smallUrl": "https://img/s.jpg", "mediumUrl": "https://img/m.jpg"},
        {"mediumUrl": "https://img/back.jpg"},
    ]
    rows = [dict(fields, articleNumber=str(i), link="/milk", imageAssets=assets) for i in range(51)]
    api._request = Mock()
    api._request.return_value.json.return_value = {
        "results": rows,
        "pagination": {"totalResults": 90},
    }

    result = call("search_products", query="milk", limit=50)
    assert result["totalResults"] == 90
    assert result["products"] == [
        dict(fields, code=str(i), link="https://www.zehrs.ca/milk", imageUrl="https://img/m.jpg")
        for i in range(50)
    ]
    assert call("search_products", query="milk", verbose=True)["products"][0]["link"] == "/milk"


def test_cart_preserves_groups_line_prices_and_zero_tax(monkeypatch):
    api = Mock(domain="www.realcanadiansuperstore.ca")
    monkeypatch.setattr(server, "api_client", api)
    product = {"id": "milk_EA", "name": "Milk", "primaryImage": "https://img/milk.jpg"}
    offer = {"product": product, "webLink": "/milk/p/milk_EA?utm_source=ad", "tracking": "ad"}
    line = {"quantity": 2, "offer": offer, "prices": {"totalSalePrice": 6}, "link": "/milk"}
    totals = {"subTotal": 6, "totalTax": 0, "totalPrice": 6}
    cart = {
        "orders": [{"entries": [line, line], "totals": totals}, {"entries": []}],
        "orderAggregations": {"open": {"totals": totals}},
        "customer": {"name": "Customer"},
    }
    api.get_cart.return_value = cart

    result = call("view_cart")
    clean_product = {
        "id": "milk_EA",
        "name": "Milk",
        "imageUrl": "https://img/milk.jpg",
        "link": "https://www.realcanadiansuperstore.ca/milk/p/milk_EA",
    }
    clean = {"quantity": 2, "offer": {"product": clean_product}, "prices": {"totalSalePrice": 6}}
    assert result["orders"] == [{"entries": [clean, clean], "totals": totals}, {"entries": []}]
    assert result["orderAggregations"] == cart["orderAggregations"]
    assert "customer" not in result
    assert call("view_cart", verbose=True) == cart


def test_order_images_skip_missing_assets_and_keep_one_link(monkeypatch):
    api = Mock(domain="www.zehrs.ca")
    monkeypatch.setattr(server, "api_client", api)
    api.get_order_details.return_value = {
        "items": [
            {"images": [None, {"smallUrl": "https://img/s.jpg"}], "link": "https://store/milk"},
            {"id": "bread", "images": [{"url": "invalid"}]},
        ]
    }
    assert call("get_order_items", order_id="order")["items"] == [
        {"imageUrl": "https://img/s.jpg", "link": "https://store/milk"},
        {"id": "bread"},
    ]


def test_product_details_bypass_compaction(monkeypatch):
    api = Mock()
    monkeypatch.setattr(server, "api_client", api)
    details = {"ingredients": ["Milk"], "nutrition": {"fat": 0}, "images": ["url"], "link": None}
    api.get_product_details.return_value = details
    assert call("get_product_details", product_code="milk_EA") == details
