"""
Offline unit tests for shopify.operations.publications.

These exercise the operations layer DIRECTLY with a FakeClient — no MCP server,
no FastMCP import — proving the publications operations are callable from non-MCP
entry points (Story 10.30 / A5, AC4). The two product-publication reads
(GET_PRODUCT_PUBLICATIONS_BY_ID and GET_PRODUCT_PUBLICATIONS_BY_HANDLE) differ only
in their root field, so the whole shared Product selection is factored into one
ProductPublicationsFields fragment both spread (AC3).
test_admin_schema_contract.py validates every document against the pinned schema,
so a broken spread fails there. A valid query that drops a field does not, so
test_product_reads_select_the_fields_the_tools_consume checks what each read
selects (Story 10.129).

Usage:
  cd ~/shopify-mcp
  source .venv/bin/activate
  pytest tests/unit/shopify/operations/test_publications.py -v
"""

import graphql
import pytest

from shopify_mcp.client import (
    ShopifyError,
    ShopifyProtocolError,
    ShopifyTransportError,
    TransientShopifyError,
)
from shopify_mcp.shopify.operations import publications as ops
from shopify_mcp.shopify.queries import publications as q
from tests.support import FakeClient
from tests.support.graphql_shape import expand_walked_spreads, field_names, walk_field

# ---------- read_publications (paginated list read) ----------


def test_read_publications_paginates_and_returns_nodes():
    resp = {
        "publications": {
            "nodes": [
                {"id": "gid://shopify/Publication/1", "name": "Online Store"},
                {"id": "gid://shopify/Publication/2", "name": "POS"},
            ],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }
    }
    fc = FakeClient([resp])
    out = ops.read_publications(fc)
    assert out == resp["publications"]["nodes"]
    assert fc.calls[0][0] == q.LIST_PUBLICATIONS
    assert fc.calls[0][1] == {"first": 50, "after": None}
    assert ops.PUBLICATIONS_PAGE_SIZE == 50


def test_read_publications_empty_returns_empty_list():
    fc = FakeClient(
        [{"publications": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}]
    )
    assert ops.read_publications(fc) == []


# ---------- read_product_publications (by id / by handle / neither / null) ------


def _product_pubs_response(root_key: str, pid: str = "123", status: str | None = None) -> dict:
    """The v1 page. ``status`` is set on the product only when given; only a
    DRAFT product gets the second (V2) read (Story 10.99)."""
    resp = {
        root_key: {
            "id": f"gid://shopify/Product/{pid}",
            "title": "Tee",
            "handle": "tee",
            "resourcePublications": {
                "nodes": [
                    {
                        "publication": {
                            "id": "gid://shopify/Publication/1",
                            "name": "Online Store",
                        },
                        "isPublished": True,
                        "publishDate": "2026-01-01",
                    },
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    }
    if status is not None:
        resp[root_key]["status"] = status
    return resp


def _v2_response(nodes: list, has_next: bool = False, end_cursor: str | None = None) -> dict:
    """One page of GET_PRODUCT_ASSIGNED_PUBLICATIONS (Story 10.99)."""
    return {
        "product": {
            "resourcePublicationsV2": {
                "nodes": nodes,
                "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
            }
        }
    }


def _rp(pid: str, is_published: bool) -> dict:
    return {
        "publication": {"id": f"gid://shopify/Publication/{pid}", "name": f"Channel {pid}"},
        "isPublished": is_published,
        "publishDate": "2026-01-01" if is_published else None,
    }


def test_read_product_publications_by_id_coerces_gid_and_returns_product_and_rps():
    resp = _product_pubs_response("product", pid="123", status="DRAFT")
    fc = FakeClient([resp, _v2_response([])])
    product, rps, capped, incomplete = ops.read_product_publications(fc, "123", "")
    assert product == resp["product"]
    assert rps == resp["product"]["resourcePublications"]["nodes"]
    assert capped is False
    assert incomplete is False
    assert fc.calls[0][0] == q.GET_PRODUCT_PUBLICATIONS_BY_ID
    assert fc.calls[0][1] == {"id": "gid://shopify/Product/123", "first": 50, "after": None}
    assert fc.calls[1][0] == q.GET_PRODUCT_ASSIGNED_PUBLICATIONS
    assert fc.calls[1][1] == {"id": "gid://shopify/Product/123", "first": 50, "after": None}


def test_read_product_publications_by_handle_passes_handle_var():
    resp = _product_pubs_response("productByHandle", pid="456", status="DRAFT")
    fc = FakeClient([resp, _v2_response([])])
    product, rps, capped, _incomplete = ops.read_product_publications(fc, "", "tee")
    assert product == resp["productByHandle"]
    assert rps == resp["productByHandle"]["resourcePublications"]["nodes"]
    assert capped is False
    assert fc.calls[0][0] == q.GET_PRODUCT_PUBLICATIONS_BY_HANDLE
    assert fc.calls[0][1] == {"handle": "tee", "first": 50, "after": None}
    # The V2 read goes by the resolved product's id, not the handle.
    assert fc.calls[1][0] == q.GET_PRODUCT_ASSIGNED_PUBLICATIONS
    assert fc.calls[1][1] == {"id": "gid://shopify/Product/456", "first": 50, "after": None}


# ---------- Story 10.99: v1 is the published source, V2 adds assigned records ----


def test_s1099_merge_adds_only_v2_assigned_records_that_v1_lacks():
    """v1 is authoritative for published: V2's isPublished:true records are
    ignored even when v1 lacks them, and a V2 record for a channel v1 already
    lists is not added twice. Only V2's isPublished:false records for channels
    v1 lacks are appended, after the v1 records."""
    v1 = _product_pubs_response("product", status="DRAFT")  # Publication/1, published
    v1_nodes = v1["product"]["resourcePublications"]["nodes"]
    v2 = _v2_response(
        [
            _rp("1", False),  # v1 lists it: v1 wins, not added
            _rp("5", True),  # published per V2 only: ignored
            _rp("4", False),  # assigned: added
        ]
    )
    fc = FakeClient([v1, v2])
    product, rps, capped, incomplete = ops.read_product_publications(fc, "123", "")
    assert product == v1["product"]
    assert rps == [*v1_nodes, _rp("4", False)]
    assert capped is False
    # A V2 read that reached the end is complete: no note in the tools.
    assert incomplete is False
    assert fc.responses == []


def test_s1099_merge_walks_every_v2_page():
    v1 = _product_pubs_response("product", status="DRAFT")
    page0 = _v2_response([_rp("3", False)], has_next=True, end_cursor="v2c")
    page1 = _v2_response([_rp("4", False)])
    fc = FakeClient([v1, page0, page1])
    _product, rps, capped, _incomplete = ops.read_product_publications(fc, "123", "")
    assert [rp["publication"]["id"] for rp in rps] == [
        "gid://shopify/Publication/1",
        "gid://shopify/Publication/3",
        "gid://shopify/Publication/4",
    ]
    assert capped is False
    assert fc.calls[2][1] == {"id": "gid://shopify/Product/123", "first": 50, "after": "v2c"}


def test_s1099_capped_is_true_when_only_the_v2_walk_stops_short():
    """hasNextPage with a null endCursor stops the V2 walk short; the v1 walk
    completed, so only V2 can make capped True here. The assigned records may
    be incomplete, so that is flagged too."""
    v1 = _product_pubs_response("product", status="DRAFT")
    fc = FakeClient([v1, _v2_response([_rp("4", False)], has_next=True, end_cursor=None)])
    _product, rps, capped, incomplete = ops.read_product_publications(fc, "123", "")
    assert capped is True
    assert incomplete is True
    assert len(rps) == 2


def test_s1099_capped_is_true_when_only_the_v1_walk_stops_short():
    """A short v1 walk is not an incomplete assigned read."""
    v1 = _product_pubs_response("product", status="DRAFT")
    v1["product"]["resourcePublications"]["pageInfo"] = {"hasNextPage": True, "endCursor": None}
    fc = FakeClient([v1, _v2_response([])])
    _product, _rps, capped, incomplete = ops.read_product_publications(fc, "123", "")
    assert capped is True
    assert incomplete is False


@pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED", None])
@pytest.mark.parametrize(
    ("product_id", "handle", "root_key"), [("123", "", "product"), ("", "tee", "productByHandle")]
)
def test_s1099_a_non_draft_product_makes_exactly_one_read(status, product_id, handle, root_key):
    """Only a DRAFT product gets the V2 read. An ACTIVE product's
    future-scheduled record would otherwise be labelled assigned, and every
    live-product call would pay a second request. No status key reads as not
    DRAFT."""
    v1 = _product_pubs_response(root_key, status=status)
    fc = FakeClient([v1])
    product, rps, capped, incomplete = ops.read_product_publications(fc, product_id, handle)
    assert product == v1[root_key]
    assert rps == v1[root_key]["resourcePublications"]["nodes"]
    assert (capped, incomplete) == (False, False)
    assert len(fc.calls) == 1


@pytest.mark.parametrize(
    ("product_id", "handle", "root_key"), [("123", "", "product"), ("", "tee", "productByHandle")]
)
def test_s1099_a_draft_product_makes_exactly_two_reads(product_id, handle, root_key):
    fc = FakeClient([_product_pubs_response(root_key, status="DRAFT"), _v2_response([])])
    ops.read_product_publications(fc, product_id, handle)
    assert len(fc.calls) == 2
    assert fc.calls[1][0] == q.GET_PRODUCT_ASSIGNED_PUBLICATIONS


# ---------- Story 10.102: the write paths also read a non-DRAFT product's V2 ----
#
# Live, 2026-11-02 (API 2026-01): an ACTIVE product scheduled on Online Store
# for 2099 had no v1 record. V2 had one, with isPublished false and the future
# publishDate. `with_scheduled=True` (the unpublish and set tools) runs the V2
# read for every status, so that record is added beside the v1 records.

_S10102_SCHEDULED = {
    "publication": {"id": "gid://shopify/Publication/4", "name": "Channel 4"},
    "isPublished": False,
    "publishDate": "2099-01-01T00:00:00Z",
}


@pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED", "UNLISTED", None])
@pytest.mark.parametrize(
    ("product_id", "handle", "root_key"), [("123", "", "product"), ("", "tee", "productByHandle")]
)
def test_s10102_with_scheduled_a_non_draft_product_gets_the_v2_read(
    status, product_id, handle, root_key
):
    v1 = _product_pubs_response(root_key, status=status)
    v1_nodes = v1[root_key]["resourcePublications"]["nodes"]
    fc = FakeClient([v1, _v2_response([_rp("1", True), _S10102_SCHEDULED])])
    product, rps, capped, incomplete = ops.read_product_publications(
        fc, product_id, handle, with_scheduled=True
    )
    assert product == v1[root_key]
    assert rps == [*v1_nodes, _S10102_SCHEDULED]
    assert (capped, incomplete) == (False, False)
    assert fc.calls[1] == (
        q.GET_PRODUCT_ASSIGNED_PUBLICATIONS,
        {"id": "gid://shopify/Product/123", "first": 50, "after": None},
    )
    assert fc.responses == []


def test_s10102_with_scheduled_a_failed_v2_read_is_flagged_incomplete():
    v1 = _product_pubs_response("product", status="ACTIVE")
    fc = FakeClient([v1, ShopifyError("Shopify GraphQL error: boom")])
    _product, rps, _capped, incomplete = ops.read_product_publications(
        fc, "123", "", with_scheduled=True
    )
    assert rps == v1["product"]["resourcePublications"]["nodes"]
    assert incomplete is True


@pytest.mark.parametrize(
    "error",
    [
        ShopifyError("Shopify GraphQL error: boom"),
        ShopifyProtocolError("Shopify protocol error: <html>"),
        TransientShopifyError("Shopify HTTP error: 503 after 4 attempts"),
        ShopifyTransportError("Shopify transport error: connection reset"),
    ],
    ids=["api", "protocol", "transient", "transport"],
)
def test_s1099_a_failed_v2_read_returns_the_v1_records_flagged_incomplete(error):
    """The V2 read only adds assigned records, so its failure must not cost the
    v1 read: the v1 records come back and the gap is flagged for the tools."""
    v1 = _product_pubs_response("product", status="DRAFT")
    fc = FakeClient([v1, error])
    product, rps, capped, incomplete = ops.read_product_publications(fc, "123", "")
    assert product == v1["product"]
    assert rps == v1["product"]["resourcePublications"]["nodes"]
    assert capped is False
    assert incomplete is True
    assert len(fc.calls) == 2


def test_s1099_a_programming_error_in_the_v2_read_still_propagates():
    """Only API, protocol and transport failures degrade. A bug must not be
    hidden behind the incomplete-read note."""
    fc = FakeClient([_product_pubs_response("product", status="DRAFT"), TypeError("bug")])
    with pytest.raises(TypeError, match="bug"):
        ops.read_product_publications(fc, "123", "")


@pytest.mark.parametrize(
    ("product_id", "handle", "root_key"), [("999", "", "product"), ("", "gone", "productByHandle")]
)
def test_s1099_an_unresolved_product_makes_no_v2_read(product_id, handle, root_key):
    fc = FakeClient([{root_key: None}])
    assert ops.read_product_publications(fc, product_id, handle) == (None, [], False, False)
    assert len(fc.calls) == 1


# Story 10.68 (T-10.65-refuse-both-fanout). This replaces
# `test_read_product_publications_product_id_wins_when_both_given`, which pinned
# the silent `product_id`-wins precedence this story deliberately breaks. The two
# identifiers name *different* products on purpose — the failure under test is
# "the wrong one was silently chosen", which a same-product fixture cannot show.
_S1068_DECOY_ID = "123"
_S1068_HANDLE = "some-other-product"
_S1068_DECOY_GID = f"gid://shopify/Product/{_S1068_DECOY_ID}"


def test_s1068_both_identifiers_refused_before_any_network():
    """One rule across the repo: an ambiguous identifier pair is a caller bug
    surfaced loudly, not a precedence that discards the handle in silence."""
    fc = FakeClient([])
    with pytest.raises(ValueError, match="not both"):
        ops.read_product_publications(fc, _S1068_DECOY_ID, _S1068_HANDLE)
    assert fc.calls == []


def test_s1068_both_supplied_never_reads_the_product_id_twin():
    """Under the old precedence this call read gid://shopify/Product/123 and
    dropped the handle. Prove that GID is never addressed."""
    fc = FakeClient([])
    with pytest.raises(ValueError):
        ops.read_product_publications(fc, _S1068_DECOY_ID, _S1068_HANDLE)
    assert _S1068_DECOY_GID not in str(fc.calls)


def test_read_product_publications_neither_id_nor_handle_skips_client():
    """No identifier → (None, [], False, False) without ever calling the client."""
    fc = FakeClient([])
    assert ops.read_product_publications(fc, "", "") == (None, [], False, False)
    assert fc.calls == []


def test_read_product_publications_null_product_returns_none():
    """A deleted / wrong id (Shopify returns {"product": null}) → (None, [], False, False)."""
    fc = FakeClient([{"product": None}])
    product, rps, capped, incomplete = ops.read_product_publications(fc, "999", "")
    assert product is None
    assert rps == []
    assert capped is False
    assert incomplete is False


# ---------- writes: publish / unpublish build PublicationInput + execute --------


def test_publish_builds_publication_input_and_executes():
    result = {
        "publishablePublish": {
            "publishable": {"id": "gid://shopify/Product/123"},
            "userErrors": [],
        }
    }
    fc = FakeClient([result])
    out = ops.publish(
        fc,
        "gid://shopify/Product/123",
        ["gid://shopify/Publication/1", "gid://shopify/Publication/2"],
    )
    assert out == result
    assert fc.calls[0][0] == q.PUBLISHABLE_PUBLISH
    assert fc.calls[0][1] == {
        "id": "gid://shopify/Product/123",
        "input": [
            {"publicationId": "gid://shopify/Publication/1"},
            {"publicationId": "gid://shopify/Publication/2"},
        ],
    }


def test_unpublish_builds_publication_input_and_executes():
    result = {
        "publishableUnpublish": {
            "publishable": {"id": "gid://shopify/Product/123"},
            "userErrors": [],
        }
    }
    fc = FakeClient([result])
    out = ops.unpublish(fc, "gid://shopify/Product/123", ["gid://shopify/Publication/1"])
    assert out == result
    assert fc.calls[0][0] == q.PUBLISHABLE_UNPUBLISH
    assert fc.calls[0][1] == {
        "id": "gid://shopify/Product/123",
        "input": [{"publicationId": "gid://shopify/Publication/1"}],
    }


# ---------- collection publications read (Story 10.83) ----------


def test_read_collection_publications_without_a_handle_reads_nothing():
    """Backstop for non-MCP callers. The tools guard the handle themselves, so
    this branch is unreachable through them — it exists for a CLI or script
    calling the operations layer directly, mirroring the neither-supplied
    behaviour of read_product_publications."""
    fc = FakeClient([])
    col, rps, capped = ops.read_collection_publications(fc, "")
    assert (col, rps, capped) == (None, [], False)
    assert fc.calls == []


def test_read_collection_publications_returns_the_same_triple_as_its_product_sibling():
    resp = {
        "collectionByHandle": {
            "id": "gid://shopify/Collection/900",
            "title": "All (BACKUP)",
            "handle": "all-copy",
            "ruleSet": None,
            "resourcePublications": {
                "nodes": [
                    {
                        "publication": {
                            "id": "gid://shopify/Publication/1",
                            "name": "Online Store",
                        },
                        "publishDate": "2026-04-20T10:00:00Z",
                        "isPublished": True,
                    }
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }
    }
    fc = FakeClient([resp])
    col, rps, capped = ops.read_collection_publications(fc, "all-copy")
    assert col["handle"] == "all-copy"
    assert len(rps) == 1
    assert capped is False
    assert fc.calls[0][0] == q.GET_COLLECTION_PUBLICATIONS_BY_HANDLE
    assert fc.calls[0][1]["handle"] == "all-copy"


def test_read_collection_publications_missing_returns_none():
    fc = FakeClient([{"collectionByHandle": None}])
    col, rps, capped = ops.read_collection_publications(fc, "nope")
    assert col is None
    assert rps == []


# ---------- GraphQL text pins (Story 10.83) ----------
#
# Every other assertion in this suite compares a query by OBJECT IDENTITY
# (`fc.calls[0][0] == q.PUBLISHABLE_PUBLISH`), which cannot notice the query's
# content changing — the fake client returns the scripted response either way.
# Deleting the Collection inline fragment, or swapping the new read's root field
# to productByHandle, left the whole offline suite green. These pin the text the
# live store actually depends on.


def test_publishable_mutations_select_both_product_and_collection():
    """The Collection inline fragment is the load-bearing new GraphQL of Story
    10.83: without it a Collection target comes back as an empty
    `publishable {}`. Nothing else in the suite would notice its removal."""
    for mutation in (q.PUBLISHABLE_PUBLISH, q.PUBLISHABLE_UNPUBLISH):
        assert "... on Product { id title }" in mutation
        assert "... on Collection { id title }" in mutation


def test_collection_publications_read_selects_the_fields_the_tools_consume():
    query = q.GET_COLLECTION_PUBLICATIONS_BY_HANDLE
    # Root field: swapping this to productByHandle is invisible to the fakes.
    assert "collectionByHandle(handle: $handle)" in query
    # `isPublished` drives the published/not-published split; `publishDate` is
    # rendered; `ruleSet` drives the smart/manual line.
    assert "isPublished" in query
    assert "publishDate" in query
    assert "publication { id name }" in query
    assert "ruleSet { appliedDisjunctively }" in query
    # The pagination variables client.paginate() drives must be declared and used.
    assert "$first: Int!" in query
    assert "$after: String" in query
    assert "resourcePublications(first: $first, after: $after)" in query
    assert "pageInfo { hasNextPage endCursor }" in query


def test_collection_publications_read_uses_the_shared_page_size():
    """Unasserted, the page size can be dropped to 1 with the suite green —
    every extra round-trip invisible offline and expensive against the API."""
    from shopify_mcp.shopify.operations.publications import PUBLICATIONS_PAGE_SIZE

    fc = FakeClient([{"collectionByHandle": None}])
    ops.read_collection_publications(fc, "all-copy")
    assert fc.calls[0][1]["first"] == PUBLICATIONS_PAGE_SIZE


def test_product_publications_fragment_reads_v1_resource_publications():
    """Story 10.99: v1 stays the published source. resourcePublicationsV2
    omits published channels that are not in the publications roster (Meta,
    Microsoft Copilot), which v1 returns (live, 2026-09-26, API 2026-01)."""
    (fragment,) = graphql.parse(q.PRODUCT_PUBLICATIONS_FIELDS).definitions
    connection = walk_field(fragment.selection_set, ["resourcePublications"])
    assert {a.name.value for a in connection.arguments} == {"first", "after"}
    names = {s.name.value for s in fragment.selection_set.selections}
    assert "resourcePublicationsV2" not in names


@pytest.mark.parametrize(
    ("query", "root"),
    [
        (q.GET_PRODUCT_PUBLICATIONS_BY_ID, "product"),
        (q.GET_PRODUCT_PUBLICATIONS_BY_HANDLE, "productByHandle"),
    ],
    ids=["by_id", "by_handle"],
)
def test_product_reads_select_the_fields_the_tools_consume(query, root):
    """Story 10.129: check what each query selects, not only the shared fragment.

    A read that stops using the fragment and drops a field is still a valid
    document, so the schema contract passes. The spread is expanded first, so
    the test does not depend on how the query is laid out."""
    selections = expand_walked_spreads(query, [root, "resourcePublications"], root)
    product = walk_field(selections, [root], root)
    assert {"id", "title", "handle", "status"} <= field_names(product.selection_set, root)

    connection = walk_field(product.selection_set, ["resourcePublications"], root)
    assert {a.name.value for a in connection.arguments} == {"first", "after"}
    nodes = walk_field(connection.selection_set, ["nodes"], root)
    assert {"publishDate", "isPublished"} <= field_names(nodes.selection_set, "nodes")
    publication = walk_field(nodes.selection_set, ["publication"], root)
    assert {"id", "name"} <= field_names(publication.selection_set, "publication")


def test_assigned_publications_query_reads_v2_including_unpublished_records():
    """Story 10.99: only resourcePublicationsV2(onlyPublished: false) shows a
    DRAFT product's assigned channel (isPublished false). resourcePublications
    hides it whatever onlyPublished is set to (live, 2026-09-26, API 2026-01).
    Walked down the connection_path the operation passes to paginate()."""
    root = walk_field(q.GET_PRODUCT_ASSIGNED_PUBLICATIONS, ["product"])
    assert {a.name.value: a.value.name.value for a in root.arguments} == {"id": "id"}
    connection = walk_field(
        q.GET_PRODUCT_ASSIGNED_PUBLICATIONS, ["product", "resourcePublicationsV2"]
    )

    args = {a.name.value: a.value for a in connection.arguments}
    assert set(args) == {"first", "after", "onlyPublished"}
    assert isinstance(args["onlyPublished"], graphql.BooleanValueNode)
    assert args["onlyPublished"].value is False
    assert isinstance(args["first"], graphql.VariableNode) and args["first"].name.value == "first"
    assert isinstance(args["after"], graphql.VariableNode) and args["after"].name.value == "after"

    page_info = walk_field(connection.selection_set, ["pageInfo"])
    assert {"hasNextPage", "endCursor"} <= field_names(page_info.selection_set, "pageInfo")
    nodes = walk_field(connection.selection_set, ["nodes"])
    node_names = field_names(nodes.selection_set, "nodes")
    assert {"publication", "publishDate", "isPublished"} <= node_names
    # Story 10.131: the channel match reads the id, and the channel list the name.
    publication = walk_field(nodes.selection_set, ["publication"])
    assert {"id", "name"} <= field_names(publication.selection_set, "publication")


def test_collection_publications_query_parses_and_has_the_shape_paginate_walks():
    """Parse the query instead of grepping it.

    Story 10.76's lesson: substring assertions catch an UNCONVERTED query but
    not a MIS-converted one. Hoisting `pageInfo` out of the walked connection up
    one level keeps every asserted token present, leaves the suite green, and
    breaks pagination against the real API. So walk the AST down the same
    `connection_path` the runtime drives and require pageInfo to be there.

    `graphql-core` is `gql`'s own dependency and is pinned in both lockfiles, so
    this costs nothing to import.
    """
    query = q.GET_COLLECTION_PUBLICATIONS_BY_HANDLE

    # The exact path shopify_mcp.client.paginate is told to walk.
    path = ["collectionByHandle", "resourcePublications"]
    connection = walk_field(query, path, "GET_COLLECTION_PUBLICATIONS_BY_HANDLE")

    page_info = walk_field(query, [*path, "pageInfo"], "GET_COLLECTION_PUBLICATIONS_BY_HANDLE")
    names = field_names(page_info.selection_set, "pageInfo")
    assert {"hasNextPage", "endCursor"} <= names

    nodes = walk_field(query, [*path, "nodes"], "GET_COLLECTION_PUBLICATIONS_BY_HANDLE")
    node_names = field_names(nodes.selection_set, "nodes")
    assert {"publication", "publishDate", "isPublished"} <= node_names

    # The connection must carry the pagination arguments, not hardcode a count.
    args = {a.name.value for a in connection.arguments}
    assert args == {"first", "after"}


def test_product_publications_fragment_selects_the_product_status():
    """Story 10.99: publishing to a DRAFT product only assigns the channel, so
    the tools need the status to mark it (live-found 2026-09-26)."""
    (fragment,) = graphql.parse(q.PRODUCT_PUBLICATIONS_FIELDS).definitions
    assert "status" in field_names(fragment.selection_set, "ProductPublicationsFields")
