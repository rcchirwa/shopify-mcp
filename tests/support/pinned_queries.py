"""Check a query against the pinned Admin API schema (Story 10.135).

``FakeClient.execute`` calls :func:`check_query` on each query that a test sends.
The contract suite (``tests/unit/shopify/test_admin_schema_contract.py``) sees
only the documents that discovery finds; this check does not depend on how the
source holds the query, so it also covers a query written inside a function. It
sees only what a test sends through ``FakeClient``.
"""

from dataclasses import dataclass
from functools import cache

from graphql import GraphQLSchema, GraphQLSyntaxError, build_schema, parse, validate

from tests.support.admin_schema_snapshot import SNAPSHOT_PATH, all_documents


class UnpinnedQueryError(BaseException):
    """A test sent a query that does not parse or does not match the snapshot.

    Not an ``Exception``: the tools catch ``Exception`` and return an error
    reply, so a test that expects an error reply would pass on a broken query."""


@dataclass(frozen=True)
class SchemaException:
    """Permission for one test to send a query that the snapshot does not cover.

    ``messages`` are the exact validation errors it excuses. A syntax error is
    never excused. If the query starts to match the snapshot, the check fails
    and the entry must go."""

    messages: tuple[str, ...]
    reason: str


_INVENTED_CONNECTION = (
    "Cannot query field 'data' on type 'QueryRoot'.",
    "Variable '$first' is never used in operation 'Q'.",
    "Variable '$after' is never used in operation 'Q'.",
)
_LIVE_RUNNER_SHOP_QUERY = ("Cannot query field 'shop' on type 'QueryRoot'.",)

_PAGINATE_REASON = (
    "test_paginate.py tests the page walk of ShopifyClient.paginate(), not a Shopify "
    "query. Its QUERY is invented and the walk never reads it. Case: "
)
_LIVE_GUARD_REASON = (
    "SHOP_PLAN_QUERY belongs to the live runner tests/live/test_webhooks.py. The "
    "snapshot is trimmed to the documents of the package, so it has no 'shop' field. Case: "
)

# One entry per test case, passed as FakeClient(..., schema_exception=<name>).
# The names are pinned in tests/unit/test_pinned_queries.py.
SCHEMA_EXCEPTIONS: dict[str, SchemaException] = {
    "paginate-vanish-nested-null-parent": SchemaException(
        _INVENTED_CONNECTION, _PAGINATE_REASON + "the parent object is null on page two."
    ),
    "paginate-vanish-nested-missing-key": SchemaException(
        _INVENTED_CONNECTION, _PAGINATE_REASON + "the parent has no connection on page two."
    ),
    "paginate-vanish-flat-null-connection": SchemaException(
        _INVENTED_CONNECTION, _PAGINATE_REASON + "a top-level connection is null on page two."
    ),
    "paginate-vanish-flat-missing-key": SchemaException(
        _INVENTED_CONNECTION, _PAGINATE_REASON + "a top-level connection is absent on page two."
    ),
    "live-webhooks-guard-not-a-development-store": SchemaException(
        _LIVE_RUNNER_SHOP_QUERY,
        _LIVE_GUARD_REASON + "the guard stops on a store that is not a development store.",
    ),
    "live-webhooks-guard-plan-missing": SchemaException(
        _LIVE_RUNNER_SHOP_QUERY, _LIVE_GUARD_REASON + "the guard stops when the reply has no plan."
    ),
    "live-webhooks-guard-development-store": SchemaException(
        _LIVE_RUNNER_SHOP_QUERY, _LIVE_GUARD_REASON + "the guard lets a development store pass."
    ),
    "live-webhooks-guard-query-raises": SchemaException(
        _LIVE_RUNNER_SHOP_QUERY, _LIVE_GUARD_REASON + "the guard stops when the query fails."
    ),
}

# Drift the contract suite reports on an operation Shopify has been confirmed
# to serve anyway. {label: (reason, date last confirmed served live (ISO),
# the exact validation error messages confirmed)}. The messages are pinned so an
# entry excuses only the drift that was confirmed, not any new drift on the same
# document. Empty on landing: every document matches the pinned schema. An
# entry must be re-confirmed (and re-dated) whenever the snapshot is refreshed,
# because a refresh is the only moment the fact can change; see
# test_served_despite_drift_entries_are_dated_and_current.
SERVED_DESPITE_DRIFT: dict[str, tuple[str, str, tuple[str, ...]]] = {}


@cache
def pinned_schema() -> GraphQLSchema:
    """The committed snapshot. ``assume_valid``: see _KNOWN_VENDOR_SCHEMA_ERRORS
    in the contract suite, which checks what this skips."""
    return build_schema(SNAPSHOT_PATH.read_text(encoding="utf-8"), assume_valid=True)


@cache
def schema_errors(query: str) -> tuple[str, ...]:
    """The validation messages for a query. Raises ``GraphQLSyntaxError``."""
    return tuple(e.message for e in validate(pinned_schema(), parse(query)))


def _confirmed_drift(query: str) -> tuple[str, ...]:
    if not SERVED_DESPITE_DRIFT:
        return ()
    labels = [label for label, text in all_documents().items() if text == query]
    return tuple(
        m for lb in labels if lb in SERVED_DESPITE_DRIFT for m in SERVED_DESPITE_DRIFT[lb][2]
    )


def check_query(query: str, exception: SchemaException | None = None) -> None:
    """Raise :class:`UnpinnedQueryError` unless ``query`` matches the snapshot."""
    try:
        errors = schema_errors(query)
    except GraphQLSyntaxError as e:
        raise UnpinnedQueryError(f"This query does not parse: {e.message}\n{query}") from e
    if exception is not None:
        if errors != exception.messages:
            raise UnpinnedQueryError(
                f"The schema exception excuses {exception.messages}, but the query has "
                f"{errors}. Correct the query, or remove the exception.\n{query}"
            )
        return
    unexcused = [m for m in errors if m not in _confirmed_drift(query)]
    if unexcused:
        raise UnpinnedQueryError(
            f"This query does not match the pinned Admin API schema: {unexcused}\n"
            "If the query is correct, refresh the snapshot (README: 'Refreshing the "
            f"Admin API schema snapshot').\n{query}"
        )
