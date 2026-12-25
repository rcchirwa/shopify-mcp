"""Tests of the query check in ``FakeClient.execute`` (Story 10.135).

The contract suite sees only the documents that discovery finds. A query that is
written inside a function is not one of them, so ``FakeClient`` checks each query
that a test sends. These tests prove that the check fires for each source form
that discovery cannot see, that a tool cannot catch its error, and that each
named exception excuses one known set of messages and nothing else.
"""

import pytest

from shopify_mcp.shopify.queries.products import GET_PRODUCT_BY_ID
from tests.support import FakeClient, pinned_queries
from tests.support.pinned_queries import SCHEMA_EXCEPTIONS, UnpinnedQueryError

GOOD = "query Probe($id: ID!) { product(id: $id) { id } }"
UNKNOWN_FIELD = "query Probe($id: ID!) { product(id: $id) { notARealField } }"
SYNTAX_ERROR = GOOD.removesuffix(" }")

# Each source form that ``discover_documents`` cannot see, or (the constant) that
# it once dropped without an error. ``{q}`` is the query as a string literal.
SOURCE_FORMS = {
    "literal in the call": "def read(client): return client.execute({q}, {{}})",
    "upper-case constant": "Q = {q}\ndef read(client): return client.execute(Q, {{}})",
    "local variable": "def read(client):\n    q = {q}\n    return client.execute(q, {{}})",
    "lower-case constant": "q = {q}\ndef read(client): return client.execute(q, {{}})",
    "dict value": "D = {{'q': {q}}}\ndef read(client): return client.execute(D['q'], {{}})",
    "class attribute": "class C:\n    Q = {q}\ndef read(client): return client.execute(C.Q, {{}})",
    "constant inside if": "if True:\n    Q = {q}\ndef read(client): return client.execute(Q, {{}})",
    "tuple unpacking": "Q, R = {q}, 1\ndef read(client): return client.execute(Q, {{}})",
    "builder": "def make(): return {q}\ndef read(client): return client.execute(make(), {{}})",
}


def _reader(form: str, query: str):
    namespace: dict = {}
    exec(SOURCE_FORMS[form].format(q=repr(query)), namespace)  # fixed test source
    return namespace["read"]


@pytest.mark.parametrize("form", SOURCE_FORMS)
def test_a_valid_query_in_each_source_form_gets_its_response(form):
    """The control: the check does not depend on how the source holds the query."""
    fc = FakeClient([{"product": None}])
    assert _reader(form, GOOD)(fc) == {"product": None}
    assert fc.calls == [(GOOD, {})]


@pytest.mark.parametrize("form", SOURCE_FORMS)
@pytest.mark.parametrize(
    ("query", "message"),
    [(UNKNOWN_FIELD, "notARealField"), (SYNTAX_ERROR, "Syntax Error")],
    ids=["unknown-field", "syntax-error"],
)
def test_a_broken_query_in_each_source_form_is_refused(form, query, message):
    fc = FakeClient([{"product": None}])
    with pytest.raises(UnpinnedQueryError, match=message) as excinfo:
        _reader(form, query)(fc)
    assert query in str(excinfo.value)  # the report shows which query is broken


def test_a_tool_that_catches_exception_cannot_hide_the_error():
    """Tools turn an ``Exception`` into an ``Error`` reply, and a test that expects
    an error reply would then pass on a broken query."""

    def tool(client):
        try:
            return client.execute(UNKNOWN_FIELD, {})
        except Exception as e:
            return f"Error: {e}"

    with pytest.raises(UnpinnedQueryError):
        tool(FakeClient([{}]))


def test_a_scripted_error_does_not_hide_a_broken_query():
    """The check runs before the scripted response. If it ran after, each test of
    an error reply would pass on a broken query."""
    fc = FakeClient([RuntimeError("boom")])
    with pytest.raises(UnpinnedQueryError):
        fc.execute(UNKNOWN_FIELD, {})


def test_paginate_checks_the_query_too():
    fc = FakeClient([{"product": None}])
    with pytest.raises(UnpinnedQueryError):
        fc.paginate(UNKNOWN_FIELD, {}, connection_path=["product"])


# ---------- the named exceptions ----------


def test_there_are_exactly_eight_exceptions_and_each_has_a_reason():
    """A new exception is a deliberate edit here, with Robert's agreement."""
    assert sorted(SCHEMA_EXCEPTIONS) == [
        "live-webhooks-guard-development-store",
        "live-webhooks-guard-not-a-development-store",
        "live-webhooks-guard-plan-missing",
        "live-webhooks-guard-query-raises",
        "paginate-vanish-flat-missing-key",
        "paginate-vanish-flat-null-connection",
        "paginate-vanish-nested-missing-key",
        "paginate-vanish-nested-null-parent",
    ]
    assert all(e.reason.strip() and e.messages for e in SCHEMA_EXCEPTIONS.values())


def test_an_unregistered_exception_name_is_refused():
    with pytest.raises(KeyError):
        FakeClient([], schema_exception="not-registered")


@pytest.mark.parametrize("name", sorted(SCHEMA_EXCEPTIONS))
@pytest.mark.parametrize(
    "query", [GOOD, UNKNOWN_FIELD, SYNTAX_ERROR], ids=["valid", "other-error", "syntax-error"]
)
def test_an_exception_excuses_only_its_own_messages(name, query):
    """A valid query is refused as well: the exception is then out of date."""
    with pytest.raises(UnpinnedQueryError):
        FakeClient([{}], schema_exception=name).execute(query, {})


def test_an_exception_does_not_excuse_an_additional_error():
    name = "live-webhooks-guard-query-raises"
    assert FakeClient([{}], schema_exception=name).execute("{ shop { name } }", {}) == {}
    with pytest.raises(UnpinnedQueryError, match="'bogus'"):
        FakeClient([{}], schema_exception=name).execute("{ shop { name } bogus }", {})


# ---------- SERVED_DESPITE_DRIFT ----------


def test_confirmed_drift_on_a_package_document_is_accepted(monkeypatch):
    """An entry must excuse the document here as it does in the contract suite,
    or a confirmed entry would leave each tool test of that document red."""
    label = "shopify_mcp.shopify.queries.products.GET_PRODUCT_BY_ID"
    monkeypatch.setattr(pinned_queries, "schema_errors", lambda _q: ("confirmed",))
    with pytest.raises(UnpinnedQueryError):
        FakeClient([{}]).execute(GET_PRODUCT_BY_ID, {})

    entry = ("served anyway", "2026-12-24", ("confirmed",))
    monkeypatch.setitem(pinned_queries.SERVED_DESPITE_DRIFT, label, entry)
    assert FakeClient([{"product": None}]).execute(GET_PRODUCT_BY_ID, {}) == {"product": None}
    with pytest.raises(UnpinnedQueryError):  # the entry is for one document only
        FakeClient([{}]).execute(GOOD, {})

    monkeypatch.setattr(pinned_queries, "schema_errors", lambda _q: ("confirmed", "new drift"))
    with pytest.raises(UnpinnedQueryError, match="new drift"):
        FakeClient([{}]).execute(GET_PRODUCT_BY_ID, {})
