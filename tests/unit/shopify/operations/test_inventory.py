"""
Offline unit tests for shopify.operations.inventory.

These exercise the operations layer DIRECTLY with a FakeClient — no MCP server,
no FastMCP import — proving the inventory operations are callable from non-MCP
entry points (Story 10.28 / A5, AC4). The two reads (GET_PRODUCT_INVENTORY and
GET_INVENTORY_ITEM) share the 2024-07+ inventory-level quantities selection, so
it is factored into one InventoryLevelQuantities fragment both spread (AC3).
test_admin_schema_contract.py validates every document against the pinned schema,
so a broken spread fails there (Story 10.127). A valid query that drops a field
passes it, so test_inventory_reads_select_the_quantities_the_tools_consume checks
the quantities selection of each read (Story 10.131).
test_product_read_selects_the_inline_fields_the_tools_consume and
test_item_read_selects_the_location_id check fields outside the fragment, and
test_inventory_reads_pass_exactly_these_arguments checks every argument (Story
10.132).

Usage:
  cd ~/shopify-mcp
  source .venv/bin/activate
  pytest tests/unit/shopify/operations/test_inventory.py -v
"""

import pytest
from graphql import FieldNode, FragmentDefinitionNode, ListValueNode, StringValueNode, parse

from shopify_mcp.shopify.operations import inventory as ops
from shopify_mcp.shopify.queries import inventory as q
from tests.support import FakeClient
from tests.support.graphql_shape import (
    expand_walked_spreads,
    field_names,
    operation_arguments,
    walk_field,
)

# ---------- Story 10.131: each read selects the quantities ----------------------


@pytest.mark.parametrize(
    ("query", "path"),
    [
        (
            q.GET_PRODUCT_INVENTORY,
            ["product", "variants", "nodes", "inventoryItem", "inventoryLevels", "nodes"],
        ),
        (q.GET_INVENTORY_ITEM, ["inventoryItem", "inventoryLevels", "nodes"]),
    ],
    ids=["by_product", "by_item"],
)
def test_inventory_reads_select_the_quantities_the_tools_consume(query, path):
    """The spread on the level is expanded first, so the test passes with the
    fragment spread there or written in place."""
    where = ".".join(path)
    levels = walk_field(expand_walked_spreads(query, path, where), path, where)
    quantities = walk_field(levels.selection_set, ["quantities"], where)
    assert {"name", "quantity"} <= field_names(quantities.selection_set, "quantities")
    (arg,) = quantities.arguments
    assert arg.name.value == "names" and isinstance(arg.value, ListValueNode)
    names = {v.value for v in arg.value.values if isinstance(v, StringValueNode)}
    assert {"available", "on_hand", "committed"} <= names


# ---------- Story 10.132: the fields and page sizes outside the fragment --------


def test_product_read_selects_the_inline_fields_the_tools_consume():
    where = "GET_PRODUCT_INVENTORY"
    path = ["product", "variants", "nodes", "inventoryItem", "inventoryLevels", "nodes"]
    selections = expand_walked_spreads(q.GET_PRODUCT_INVENTORY, path, where)

    product = walk_field(selections, ["product"], where)
    assert "title" in field_names(product.selection_set, "product")
    variant = walk_field(product.selection_set, ["variants", "nodes"], where)
    assert {"id", "title", "sku", "inventoryItem"} <= field_names(
        variant.selection_set, "variants.nodes"
    )
    item = walk_field(variant.selection_set, ["inventoryItem"], where)
    assert {"id", "tracked", "inventoryLevels"} <= field_names(item.selection_set, "inventoryItem")
    location = walk_field(item.selection_set, ["inventoryLevels", "nodes", "location"], where)
    assert {"id", "name"} <= field_names(location.selection_set, "location")


def test_item_read_selects_the_location_id():
    where = "GET_INVENTORY_ITEM"
    path = ["inventoryItem", "inventoryLevels", "nodes"]
    selections = expand_walked_spreads(q.GET_INVENTORY_ITEM, path, where)

    location = walk_field(
        selections, ["inventoryItem", "inventoryLevels", "nodes", "location"], where
    )
    assert "id" in field_names(location.selection_set, "location")


_QUANTITY_NAMES = '["available", "on_hand", "committed"]'


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            q.GET_PRODUCT_INVENTORY,
            {
                "product": {"id": "$id"},
                "product.variants": {"first": "$first", "after": "$after"},
                # The inventory tools see only the levels on this page (CLAUDE.md).
                "product.variants.nodes.inventoryItem.inventoryLevels": {"first": "10"},
                "product.variants.nodes.inventoryItem.inventoryLevels.nodes.quantities": {
                    "names": _QUANTITY_NAMES
                },
            },
        ),
        (
            q.GET_INVENTORY_ITEM,
            {
                "inventoryItem": {"id": "$id"},
                # update_inventory looks for the location on this page.
                "inventoryItem.inventoryLevels": {"first": "10"},
                "inventoryItem.inventoryLevels.nodes.quantities": {"names": _QUANTITY_NAMES},
            },
        ),
    ],
    ids=["by_product", "by_item"],
)
def test_inventory_reads_pass_exactly_these_arguments(query, expected):
    assert operation_arguments(query) == expected


# ---------- Story 10.111: the shared fragment reads on-hand and committed ----


def test_shared_fragment_reads_available_on_hand_and_committed():
    """Story 10.111: the write sets on-hand, so the read must return on-hand
    (and committed, which explains why available is lower) as well as available."""
    fragment = parse(q.INVENTORY_LEVEL_QUANTITIES).definitions[0]
    assert isinstance(fragment, FragmentDefinitionNode)
    (field,) = fragment.selection_set.selections
    assert isinstance(field, FieldNode) and field.name.value == "quantities"
    (arg,) = field.arguments
    assert arg.name.value == "names"
    assert isinstance(arg.value, ListValueNode)
    names = [v.value for v in arg.value.values if isinstance(v, StringValueNode)]
    assert names == ["available", "on_hand", "committed"]


# ---------- read operations (build vars + execute, return structured data) ----


def test_read_product_inventory_paginates_with_product_gid_and_page_cap():
    resp = {
        "product": {
            "title": "Luminous Reef Tee",
            "variants": {
                "nodes": [{"id": "gid://shopify/ProductVariant/100", "title": "S"}],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    }
    fc = FakeClient([resp])
    product, variants, capped = ops.read_product_inventory(fc, "555")
    assert product == resp["product"]
    assert variants == [{"id": "gid://shopify/ProductVariant/100", "title": "S"}]
    assert capped is False
    assert fc.calls[0][0] == q.GET_PRODUCT_INVENTORY
    assert fc.calls[0][1] == {"id": "gid://shopify/Product/555", "first": 50, "after": None}
    assert ops.VARIANTS_PAGE_CAP == 50


def test_read_product_inventory_missing_product_returns_none():
    fc = FakeClient([{"product": None}])
    product, variants, capped = ops.read_product_inventory(fc, "555")
    assert product is None
    assert variants == []


def test_read_inventory_item_levels_builds_gid_and_returns_inventory_item():
    inv_item = {"inventoryLevels": {"nodes": [{"location": {"id": "gid://shopify/Location/9"}}]}}
    fc = FakeClient([{"inventoryItem": inv_item}])
    out = ops.read_inventory_item_levels(fc, "42")
    assert out == inv_item
    assert fc.calls[0][0] == q.GET_INVENTORY_ITEM
    assert fc.calls[0][1] == {"id": "gid://shopify/InventoryItem/42"}


def test_read_inventory_item_levels_returns_none_when_item_absent():
    """A deleted / wrong id yields ``{"inventoryItem": null}`` — surfaced as None."""
    fc = FakeClient([{"inventoryItem": None}])
    assert ops.read_inventory_item_levels(fc, "42") is None


# ---------- write operations (build input + execute, return raw result) -------


def test_update_inventory_item_tracked_builds_input_and_returns_raw_result():
    raw = {"inventoryItemUpdate": {"inventoryItem": {"id": "g", "tracked": True}, "userErrors": []}}
    fc = FakeClient([raw])
    out = ops.update_inventory_item_tracked(fc, "gid://shopify/InventoryItem/7", True)
    assert out is raw
    assert fc.calls[0][0] == q.UPDATE_INVENTORY_ITEM_TRACKED
    assert fc.calls[0][1] == {
        "id": "gid://shopify/InventoryItem/7",
        "input": {"tracked": True},
    }


def test_set_inventory_on_hand_wraps_set_quantities_and_returns_raw_result():
    raw = {"inventorySetOnHandQuantities": {"inventoryAdjustmentGroup": {}, "userErrors": []}}
    fc = FakeClient([raw])
    set_quantities = [
        {
            "inventoryItemId": "gid://shopify/InventoryItem/42",
            "locationId": "gid://shopify/Location/9",
            "quantity": 0,
        }
    ]
    out = ops.set_inventory_on_hand(fc, set_quantities)
    assert out is raw
    assert fc.calls[0][0] == q.SET_INVENTORY
    assert fc.calls[0][1] == {"input": {"reason": "correction", "setQuantities": set_quantities}}
