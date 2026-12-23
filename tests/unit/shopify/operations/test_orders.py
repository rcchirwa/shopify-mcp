"""
Offline unit tests for shopify.operations.orders.

These exercise the operations layer DIRECTLY with a FakeClient — no MCP server,
no FastMCP import — proving the orders operations are callable from non-MCP entry
points (Story 10.29 / A5, AC4). The two reads (GET_ORDERS and GET_ORDER_BY_ID)
share the order-node core selection, so it is factored into one OrderCoreFields
fragment both spread (AC3). test_admin_schema_contract.py validates every
document against the pinned schema, so a broken spread or a removed field such as
referringSite fails there (Story 10.127). A valid query that drops a field
passes it, so test_order_reads_select_the_shared_fields_the_tools_consume checks
the OrderCoreFields fields of each read (Story 10.131).
test_order_reads_select_the_inline_fields_the_tools_consume and
test_single_read_selects_the_status_and_unit_price_fields check fields outside
the fragment, and test_order_reads_pass_exactly_these_arguments checks every
argument (Story 10.132). orders is a read-only domain — no mutations.

Usage:
  cd ~/shopify-mcp
  source .venv/bin/activate
  pytest tests/unit/shopify/operations/test_orders.py -v
"""

import pytest

from shopify_mcp.shopify.operations import orders as ops
from shopify_mcp.shopify.queries import orders as q
from tests.support import FakeClient
from tests.support.graphql_shape import (
    expand_walked_spreads,
    field_names,
    operation_arguments,
    walk_field,
)

# ---------- Story 10.131: each read selects the shared fields -------------------


@pytest.mark.parametrize(
    ("query", "path"),
    [
        (q.GET_ORDERS, ["orders", "nodes"]),
        (q.GET_ORDER_BY_ID, ["order"]),
    ],
    ids=["list", "by_id"],
)
def test_order_reads_select_the_shared_fields_the_tools_consume(query, path):
    """The spread on the order is expanded first, so the test passes with the
    fragment spread there or written in place."""
    where = ".".join(path)
    order = walk_field(expand_walked_spreads(query, path, where), path, where)
    assert {"id", "name", "createdAt", "totalPriceSet"} <= field_names(order.selection_set, where)
    total = walk_field(order.selection_set, ["totalPriceSet"], where)
    assert "shopMoney" in field_names(total.selection_set, "totalPriceSet")
    money = walk_field(total.selection_set, ["shopMoney"], where)
    assert "amount" in field_names(money.selection_set, "shopMoney")


# ---------- Story 10.132: the fields and page sizes outside the fragment --------


@pytest.mark.parametrize(
    ("query", "path", "visits"),
    [
        (q.GET_ORDERS, ["orders", "nodes"], ["firstVisit", "lastVisit"]),
        (q.GET_ORDER_BY_ID, ["order"], ["lastVisit"]),
    ],
    ids=["list", "by_id"],
)
def test_order_reads_select_the_inline_fields_the_tools_consume(query, path, visits):
    where = ".".join(path)
    order = walk_field(expand_walked_spreads(query, path, where), path, where)

    journey = walk_field(order.selection_set, ["customerJourneySummary"], where)
    for name in visits:
        visit = walk_field(journey.selection_set, [name], where)
        assert {"source", "referrerUrl", "utmParameters"} <= field_names(visit.selection_set, name)
        utm = walk_field(visit.selection_set, ["utmParameters"], where)
        assert {"source", "medium", "campaign"} <= field_names(
            utm.selection_set, f"{name}.utmParameters"
        )

    nodes = walk_field(order.selection_set, ["lineItems", "nodes"], where)
    assert {"name", "quantity"} <= field_names(nodes.selection_set, "lineItems.nodes")


def test_single_read_selects_the_status_and_unit_price_fields():
    """Only get_order shows these. Without them it prints None or N/A."""
    where = "order"
    order = walk_field(expand_walked_spreads(q.GET_ORDER_BY_ID, ["order"], where), ["order"], where)
    assert {"displayFinancialStatus", "displayFulfillmentStatus"} <= field_names(
        order.selection_set, where
    )
    price = walk_field(order.selection_set, ["lineItems", "nodes", "originalUnitPriceSet"], where)
    assert "shopMoney" in field_names(price.selection_set, "originalUnitPriceSet")
    money = walk_field(price.selection_set, ["shopMoney"], where)
    assert "amount" in field_names(money.selection_set, "shopMoney")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            q.GET_ORDERS,
            {"orders": {"first": "$first"}, "orders.nodes.lineItems": {"first": "$lineItemsFirst"}},
        ),
        (
            q.GET_ORDER_BY_ID,
            {"order": {"id": "$id"}, "order.lineItems": {"first": "$first", "after": "$after"}},
        ),
    ],
    ids=["list", "by_id"],
)
def test_order_reads_pass_exactly_these_arguments(query, expected):
    """A fixed id reads another order. An added `query:` or `reverse:` changes
    which rows come back. A literal page size ignores the caller's limit."""
    assert operation_arguments(query) == expected


# ---------- Story 9.12: traffic source comes from customerJourneySummary ------


def test_get_orders_selects_first_and_last_visit_from_customer_journey_summary():
    """Approach 2: surface first/last touch + UTM on the list read (GA4 UTM
    stitching depends on it)."""
    assert "customerJourneySummary" in q.GET_ORDERS
    assert "firstVisit" in q.GET_ORDERS
    assert "lastVisit" in q.GET_ORDERS
    assert "utmParameters" in q.GET_ORDERS


def test_get_order_by_id_selects_last_visit_from_customer_journey_summary():
    assert "customerJourneySummary" in q.GET_ORDER_BY_ID
    assert "lastVisit" in q.GET_ORDER_BY_ID


# ---------- read operations (build vars + execute, return structured data) ----


def test_read_orders_builds_first_var_and_returns_nodes():
    resp = {
        "orders": {
            "nodes": [
                {"id": "gid://shopify/Order/1001", "name": "#1001"},
                {"id": "gid://shopify/Order/1002", "name": "#1002"},
            ]
        }
    }
    fc = FakeClient([resp])
    out = ops.read_orders(fc, 20)
    assert out == resp["orders"]["nodes"]
    assert fc.calls[0][0] == q.GET_ORDERS
    assert fc.calls[0][1] == {"first": 20, "lineItemsFirst": 50}
    assert fc.calls[0][1]["lineItemsFirst"] == ops.GET_ORDERS_LINE_ITEM_CAP


def test_read_orders_passes_through_the_callers_first_unchanged():
    """read_orders does no clamping — it executes with the count the tool hands
    it (the tool owns the ≤250 clamp), so a value of 250 flows straight through."""
    fc = FakeClient([{"orders": {"nodes": []}}])
    ops.read_orders(fc, 250)
    assert fc.calls[0][1] == {"first": 250, "lineItemsFirst": 50}


def test_read_orders_empty_returns_empty_list():
    fc = FakeClient([{"orders": {"nodes": []}}])
    assert ops.read_orders(fc, 20) == []


def test_read_orders_missing_connection_returns_empty_list():
    """Defensive: a permissions-trimmed / shape-drifted response with no orders
    connection yields an empty list rather than raising."""
    fc = FakeClient([{}])
    assert ops.read_orders(fc, 20) == []


def test_read_order_paginates_with_order_gid_and_page_cap():
    resp = {
        "order": {
            "id": "gid://shopify/Order/1001",
            "name": "#1001",
            "lineItems": {
                "nodes": [{"name": "Tee", "quantity": 1}],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    }
    fc = FakeClient([resp])
    order, line_items, capped = ops.read_order(fc, "1001")
    assert order == resp["order"]
    assert line_items == [{"name": "Tee", "quantity": 1}]
    assert capped is False
    assert fc.calls[0][0] == q.GET_ORDER_BY_ID
    assert fc.calls[0][1] == {"id": "gid://shopify/Order/1001", "first": 50, "after": None}
    assert ops.ORDER_LINE_ITEMS_PAGE_SIZE == 50


def test_read_order_missing_order_returns_none_and_empty_items():
    """A deleted / wrong id yields ``{"order": null}`` — surfaced as (None, [], False)."""
    fc = FakeClient([{"order": None}])
    order, line_items, capped = ops.read_order(fc, "999")
    assert order is None
    assert line_items == []
    assert capped is False


# ---- A3 / Story 10.34: per-order line-item cap detection on the list read ----
# GET_ORDERS caps each order's lineItems at a fixed first:50 and cannot paginate
# that nested-in-list connection. Rather than silently truncate, the query now
# selects pageInfo.hasNextPage and the operations layer surfaces which orders were
# capped, so tools/orders.py can warn — parity with read_order's `capped` flag.


def test_get_orders_query_selects_lineitems_pageinfo():
    """GET_ORDERS must select lineItems.pageInfo.hasNextPage so the list path can
    DETECT the fixed first:50 cap (it cannot paginate the nested connection).

    Parsed, not substring-matched (Story 10.127): a substring check still passes
    when pageInfo moves up from lineItems onto the orders connection, and then
    capped_line_item_order_ids reads no hasNextPage and reports no order capped.
    """
    line_items = walk_field(q.GET_ORDERS, ["orders", "nodes", "lineItems"]).selection_set
    assert "pageInfo" in field_names(line_items, "GET_ORDERS lineItems")
    page_info = walk_field(q.GET_ORDERS, ["orders", "nodes", "lineItems", "pageInfo"]).selection_set
    assert "hasNextPage" in field_names(page_info, "GET_ORDERS lineItems.pageInfo")


def _node_with_line_item_page(oid, has_next):
    return {
        "id": f"gid://shopify/Order/{oid}",
        "lineItems": {
            "nodes": [{"name": "Tee", "quantity": 1}],
            "pageInfo": {"hasNextPage": has_next},
        },
    }


def test_capped_line_item_order_ids_flags_orders_past_the_cap():
    """An order whose lineItems.pageInfo.hasNextPage is True is reported capped,
    named by its gid (the tool layer applies from_gid for display)."""
    orders = [_node_with_line_item_page("1001", has_next=True)]
    assert ops.capped_line_item_order_ids(orders) == ["gid://shopify/Order/1001"]


def test_capped_line_item_order_ids_empty_when_within_cap():
    orders = [_node_with_line_item_page("1001", has_next=False)]
    assert ops.capped_line_item_order_ids(orders) == []


def test_capped_line_item_order_ids_returns_only_truncated_ids():
    """Mixed batch: only the over-cap order's id comes back; an order with
    hasNextPage False and one missing pageInfo entirely are both treated as
    not-capped (defensive against shape drift / permissions-trimmed responses)."""
    orders = [
        _node_with_line_item_page("1001", has_next=True),
        _node_with_line_item_page("1002", has_next=False),
        {"id": "gid://shopify/Order/1003", "lineItems": {"nodes": []}},  # no pageInfo
    ]
    assert ops.capped_line_item_order_ids(orders) == ["gid://shopify/Order/1001"]


def test_capped_line_item_order_ids_empty_for_empty_batch():
    assert ops.capped_line_item_order_ids([]) == []
