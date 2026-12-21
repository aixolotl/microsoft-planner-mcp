"""
PlannerService — wraps GraphServiceClient for Planner PATCH/DELETE operations.

Uses SDK primitives only:
- RequestConfiguration (kiota_abstractions) for If-Match / Prefer headers.
- ODataError (msgraph) for structured error access.
- Read-Resolve-Retry on 412/409: re-GETs the task for a fresh ETag, retries once.

All non-retryable errors surface as ODataError directly; callers can inspect
.error.code and .error.message for details.  If the retry path cannot resolve
a fresh ETag (task missing or response contains no @odata.etag), a ValueError
is raised from _refresh_task_etag.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, TypeVar

from kiota_abstractions.base_request_configuration import RequestConfiguration
from kiota_abstractions.headers_collection import HeadersCollection
from kiota_serialization_json.json_serialization_writer import JsonSerializationWriter
from msgraph import GraphServiceClient
from msgraph.generated.models.o_data_errors.o_data_error import ODataError
from msgraph.generated.models.planner_task import PlannerTask
from msgraph_core.tasks.page_iterator import PageIterator
from odata_v4_query import ODataFilterParser
from odata_v4_query.filter_parser import FilterNode

from ..types import CollectionRequestBuilder

T = TypeVar("T")

# An ISO date or datetime standing alone in a filter (not inside a word or a number).
_BARE_ISO_DATE = re.compile(
    r"(?<![\w.:'-])(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?)(?![\w:'-])"
)


# Fields on PlannerTask that are OData internals or navigation relationships
# rather than selectable data properties. Excluded from list_task_fields so
# callers only see fields valid in $select or usable as task attributes.
# Docs: https://learn.microsoft.com/en-us/graph/api/resources/plannertask#relationships
TASK_NON_DATA_FIELDS = frozenset({
    "@odata.type",
    "assignedToTaskBoardFormat",  # navigation: board view format
    "bucketTaskBoardFormat",       # navigation: board view format
    "progressTaskBoardFormat",     # navigation: board view format
    "details",                     # navigation: PlannerTaskDetails sub-resource
})

# Task fields a filter may use, keyed by lower-case name without underscores
# so camelCase, PascalCase and snake_case spellings all map to the canonical
# camelCase name. Same source as list_task_fields: the SDK's deserializer
# registry, so the list stays in step with the installed msgraph-sdk.
_FILTER_FIELDS = {
    name.lower(): name
    for name in PlannerTask().get_field_deserializers()
    if name not in TASK_NON_DATA_FIELDS
}


class PlannerService:
    """Planner operations over a caller-supplied GraphServiceClient."""

    def __init__(self, client: GraphServiceClient, *, serialize: bool = True) -> None:
        self._client = client
        # When True, return values from tools are converted from Kiota Parsable
        # objects to plain dicts via JSON round-trip. Without serialization,
        # FastMCP's default serializer produces incomplete or opaque output
        # because it does not understand Kiota models.
        # Docs: https://learn.microsoft.com/en-us/openapi/kiota/serialization
        self.serialize = serialize

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------

    def serialize_graph_object(self, obj: Any) -> Any:
        """Convert a Kiota Parsable object to a plain dict via JSON round-trip.

        Kiota model objects (PlannerTask, Group, User, etc.) implement
        Parsable.serialize() which writes fields into a SerializationWriter.
        Using JsonSerializationWriter produces a UTF-8 JSON byte string that
        we decode and parse into a native dict. Without this, returning a raw
        Kiota object from an MCP tool can produce incomplete or opaque output
        because FastMCP's default serializer does not understand Kiota models.

        When self.serialize is False the original object is returned unchanged —
        useful for internal callers that need the typed SDK object.
        """
        if not self.serialize:
            return obj
        writer = JsonSerializationWriter()
        obj.serialize(writer)
        return json.loads(writer.get_serialized_content().decode("utf-8"))

    def serialize_graph_list(self, items: list[Any]) -> list[Any]:
        """Convert a list of Kiota Parsable objects to a list of plain dicts.

        Each item is serialized independently via serialize_graph_object. When
        self.serialize is False the original list is returned unchanged.
        """
        if not self.serialize:
            return items
        return [self.serialize_graph_object(item) for item in items]

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def paginate(
        request_builder: CollectionRequestBuilder,
        request_configuration: RequestConfiguration | None = None,
        *,
        top: int | None = None,
    ) -> list:
        """Fetch pages from a Graph collection endpoint using PageIterator.

        Args:
            request_builder: A Graph SDK request builder that supports .get().
            request_configuration: Optional RequestConfiguration for the first request.
                Its headers (not its query parameters, which the nextLink already
                carries) are also sent on every next-page request.
            top: Optional ceiling on the total number of items returned across all
                pages. When provided, iteration stops as soon as this many items
                have been collected — even if further pages exist. When ``None``
                (the default) all pages are fetched.

        Returns:
            Flat list of items, capped at ``top`` when supplied.
        """
        if top is not None and top <= 0:
            return []
        result = await request_builder.get(request_configuration=request_configuration)
        if result is None or not result.value:
            return []
        all_items: list = []

        def _callback(item: Any) -> bool:
            all_items.append(item)
            # Return False to stop PageIterator once we reach the top limit.
            # Without this, paginate() would follow every @odata.nextLink even
            # when the caller only needs the first N items (e.g. list_users with
            # top=10), causing unnecessary Graph API requests.
            # Docs: https://learn.microsoft.com/en-us/graph/sdks/paging
            return top is None or len(all_items) < top

        # PageIterator follows @odata.nextLink URLs automatically until no more
        # pages exist. Using it instead of a manual while-loop is safer because
        # the SDK handles auth header injection, request retry, and deseriali-
        # sation for each subsequent page request.
        # Docs: https://learn.microsoft.com/en-us/graph/sdks/paging
        page_iterator = PageIterator(result, request_builder.request_adapter)
        # PageIterator requests every @odata.nextLink page with its own, empty
        # headers. Without copying them, page 2+ of an advanced query (list_users
        # search/filter, list_my_groups filter/search) is sent without the
        # required ConsistencyLevel: eventual. add_all copies them: the auth
        # provider writes the bearer token into the iterator's headers, so
        # sharing the caller's collection (or kiota's process-wide default one)
        # would leak that token into other requests.
        # Docs: https://learn.microsoft.com/en-us/graph/sdks/paging#request-headers
        if request_configuration is not None:
            page_iterator.headers.add_all(request_configuration.headers)
        await page_iterator.iterate(_callback)
        return all_items

    # ------------------------------------------------------------------
    # Client-side OData filter / search
    # ------------------------------------------------------------------
    # The Graph Planner API ignores $filter and $search on
    # /me/planner/tasks and /planner/plans/{id}/tasks, so we fetch all
    # items via paginate() above and apply filtering in Python.
    # Parsing is delegated to odata-v4-query; evaluation walks the AST
    # against object attributes.
    # Docs (Graph limitation): https://github.com/aixolotl/microsoft-planner-mcp/issues/29

    # OData uses camelCase field names; Kiota models use snake_case.
    # This regex converts camelCase → snake_case so getattr() works on
    # raw SDK objects. Without it, ``filter=percentComplete eq 50``
    # would fail because PlannerTask uses ``percent_complete``.
    _CAMEL_RE = re.compile(r"(?<=[a-z0-9])([A-Z])")

    @classmethod
    def _to_snake(cls, name: str) -> str:
        return cls._CAMEL_RE.sub(r"_\1", name).lower()

    _filter_parser = ODataFilterParser()

    @classmethod
    def _get_attr(cls, item: Any, field_name: str) -> Any:
        """Resolve a field on a Kiota model object using snake_case conversion.

        OData filter expressions use camelCase (``percentComplete``), but Kiota
        SDK models expose attributes in snake_case (``percent_complete``).
        This helper converts and falls back to the original name so both forms
        work. Returns ``None`` when the attribute does not exist.
        """
        snake = cls._to_snake(field_name)
        val = getattr(item, snake, None)
        if val is None and snake != field_name:
            val = getattr(item, field_name, None)
        return val

    @classmethod
    def _eval_node(cls, node: FilterNode, item: Any) -> Any:
        """Walk a FilterNode AST and evaluate it against a single item.

        Returns a bool for logical/comparison nodes, or a Python value for
        literal/identifier/function nodes used as sub-expressions.

        Raises ValueError for unsupported node types or operators.
        """
        if node.type_ == "literal":
            return node.value

        if node.type_ == "identifier":
            if node.value is None:
                return None
            # OData boolean keywords ``true``, ``false``, and ``null`` are
            # parsed as identifiers by odata-v4-query, not as literals.
            # Without this check, ``hasDescription eq true`` would attempt
            # getattr(item, "true") and always return None → mismatch.
            lower = node.value.lower()
            if lower == "true":
                return True
            if lower == "false":
                return False
            if lower == "null":
                return None
            # filter_items() has already checked every field via filter_fields().
            return cls._get_attr(item, cls.task_field(node.value))

        if node.type_ == "function":
            return cls._eval_function(node, item)

        if node.type_ == "operator":
            return cls._eval_operator(node, item)

        raise ValueError(f"Unsupported filter node type: {node.type_!r}")

    @staticmethod
    def _escape_string(literal: str) -> str:
        """Rewrite an OData string literal (``'O''Brien'``) in the parser's escapes (``'O\\'Brien'``).

        OData escapes a quote by doubling it, but the parser only knows
        backslash escapes and ends a string at any quote, ``'`` or ``"``. It
        then drops the rest of the filter without an error.
        """
        body = literal[1:-1].replace("\\", "\\\\").replace('"', '\\"').replace("''", "\\'")
        return f"'{body}'"

    @classmethod
    def _quote_bare_dates(cls, expression: str) -> str:
        """Quote ISO dates written bare (``dueDateTime le 2026-11-30``), outside quoted strings.

        The parser reads a bare date as the number 2026 and fails on ``-11``;
        quoted, it compares as a datetime (``_as_datetime``). Quoted strings
        get their escapes rewritten for the parser (``_escape_string``).
        """
        parts = re.split(r"('(?:[^']|'')*')", expression)
        return "".join(
            cls._escape_string(part) if i % 2 else _BARE_ISO_DATE.sub(r"'\1'", part)
            for i, part in enumerate(parts)
        )

    @staticmethod
    def _as_datetime(value: str, like: datetime) -> str | datetime:
        """Parse an ISO date/datetime literal, matching ``like``'s awareness (UTC when unzoned)."""
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return value
        if like.tzinfo is not None and parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        if like.tzinfo is None and parsed.tzinfo is not None:
            return parsed.replace(tzinfo=None)
        return parsed

    @classmethod
    def _eval_function(cls, node: FilterNode, item: Any) -> bool:
        """Evaluate a function call node (startswith, endswith, contains)."""
        fn_name = (node.value or "").lower()
        args = node.arguments or []
        if fn_name in ("startswith", "endswith", "contains") and len(args) == 2:
            field_val = cls._eval_node(args[0], item)
            literal_val = cls._eval_node(args[1], item)
            if field_val is None or literal_val is None:
                return False
            field_str = str(field_val).lower()
            literal_str = str(literal_val).lower()
            if fn_name == "startswith":
                return field_str.startswith(literal_str)
            if fn_name == "endswith":
                return field_str.endswith(literal_str)
            return literal_str in field_str  # contains
        raise ValueError(
            f"Unsupported filter function: {fn_name}({len(args)} args). "
            "Supported: startswith(field, value), endswith(field, value), "
            "contains(field, value)."
        )

    @classmethod
    def _eval_operator(cls, node: FilterNode, item: Any) -> bool:
        """Evaluate a comparison or logical operator node."""
        op = (node.value or "").lower()

        # Logical: and, or, not
        if op == "and":
            return bool(cls._eval_node(node.left, item)) and bool(cls._eval_node(node.right, item))
        if op == "or":
            return bool(cls._eval_node(node.left, item)) or bool(cls._eval_node(node.right, item))
        if op == "not":
            return not bool(cls._eval_node(node.right, item))

        # Comparison: eq, ne, gt, ge, lt, le
        left = cls._eval_node(node.left, item)
        right = cls._eval_node(node.right, item)

        # A datetime field compared with a quoted ISO literal
        # (``dueDateTime le '2026-11-30'``) compares as datetimes; a string
        # that is no date falls through to the type error below.
        if isinstance(left, datetime) and isinstance(right, str):
            right = cls._as_datetime(right, left)
        elif isinstance(right, datetime) and isinstance(left, str):
            left = cls._as_datetime(left, right)

        # Case-insensitive string comparison for LLM ergonomics.
        # Without this, ``title eq 'hello'`` would not match ``title='Hello'``.
        if isinstance(left, str) and isinstance(right, str):
            left = left.lower()
            right = right.lower()

        if op == "eq":
            return left == right
        if op == "ne":
            return left != right
        if op in ("gt", "ge", "lt", "le"):
            if left is None or right is None:
                return False
            try:
                if op == "gt":
                    return left > right
                if op == "ge":
                    return left >= right
                if op == "lt":
                    return left < right
                return left <= right
            except TypeError as exc:
                # Convert Python's mixed-type comparison failure into the
                # ValueError contract exposed by filter_items(). Without this,
                # incompatible filters like "title gt 1" leak TypeError to callers.
                # Docs: https://docs.python.org/3/reference/expressions.html#value-comparisons
                raise ValueError(
                    "Incompatible types for filter comparison "
                    f"{op!r}: {type(left).__name__} and {type(right).__name__}."
                ) from exc

        raise ValueError(
            f"Unsupported filter operator: {op!r}. "
            "Supported: eq, ne, gt, ge, lt, le, and, or, not."
        )

    @staticmethod
    def task_field(name: str) -> str:
        """Return the canonical camelCase task field for a filter identifier.

        Accepts any case and snake_case (``PercentComplete``,
        ``percent_complete``). Raises ValueError for a name that is not a task
        data field: a typo, a details-only field, a property path, or an SDK
        attribute such as ``serialize``. Without this, such a name read as None,
        so ``titel eq 'x'`` matched no task and ``titel ne 'x'`` every task.
        """
        field = _FILTER_FIELDS.get(name.replace("_", "").lower())
        if field is None:
            raise ValueError(
                f"Unknown field in filter: {name!r}. Use a task field "
                "from list_task_fields (detailed: false)."
            )
        return field

    @classmethod
    def filter_fields(cls, filter: str | None) -> list[str]:
        """Return the canonical task fields a filter reads, in order, once each.

        Walks the whole parsed expression, so every identifier is checked
        before any item is evaluated: ``and``/``or`` short-circuiting, an empty
        task list or a Graph call cannot skip an unknown field.
        Raises ValueError for an unknown field or unparsable filter.
        """
        if not filter:
            return []
        fields: list[str] = []
        nodes = [cls._filter_parser.parse(cls._quote_bare_dates(filter))]
        while nodes:
            node = nodes.pop(0)
            if node is None:
                continue
            if node.type_ == "identifier" and node.value and node.value.lower() not in ("true", "false", "null"):
                fields.append(cls.task_field(node.value))
            nodes += [node.left, node.right, *(node.arguments or [])]
        return list(dict.fromkeys(fields))

    @classmethod
    def select_with_filter_fields(
        cls,
        select: list[str] | None,
        *,
        filter: str | None = None,
        search: str | None = None,
        search_fields: list[str] | None = None,
    ) -> list[str] | None:
        """Add the fields a client-side filter or search reads to a $select list.

        Graph returns only the $select fields, so filter_items() would read
        None for any other field: ``percentComplete eq 100`` with
        select "id,title" matched nothing, and ``ne 100`` matched every task.
        None (no $select, all fields) is returned unchanged.
        """
        # Before the select short-circuit, so an unknown field fails before
        # the Graph call whatever select is.
        fields = cls.filter_fields(filter)
        if select is None:
            return None
        needed = (list(search_fields or ["title"]) if search else []) + fields
        return select + [f for f in dict.fromkeys(needed) if f not in select]

    @classmethod
    def filter_items(
        cls,
        items: list,
        *,
        filter: str | None = None,
        search: str | None = None,
        search_fields: list[str] | None = None,
    ) -> list:
        """Apply OData-like $filter and $search expressions client-side.

        The Graph Planner API ignores $filter/$search on task endpoints, so
        this method applies them in Python after all items have been fetched.
        Parsing uses odata-v4-query's ODataFilterParser; evaluation walks the
        AST against item attributes using getattr().

        Args:
            items: List of Kiota model objects (e.g. PlannerTask).
            filter: OData $filter expression string, e.g. "title eq 'Hello'".
            search: Free-text search term. Matched as a case-insensitive
                substring against each field in *search_fields*.
            search_fields: Attribute names (camelCase) to search. Defaults
                to ["title"] when *search* is provided.

        Returns:
            Filtered list. May be empty.

        Raises:
            ValueError: If the filter expression uses unsupported syntax or
                a field that is not a task data field.
        """
        # Before the empty-list return, so an unknown field fails whatever
        # the plan holds.
        cls.filter_fields(filter)
        if not items:
            return items

        result = items

        if filter:
            ast = cls._filter_parser.parse(cls._quote_bare_dates(filter))
            result = [item for item in result if cls._eval_node(ast, item)]

        if search:
            # Strip surrounding quotes if present — LLM callers often pass
            # search terms quoted (e.g. ``"Project"``).
            term = search.strip().strip('"').strip("'").lower()
            # Treat an empty normalized term as "no search". Without this,
            # `'' in <field>` matches every item and turns quoted-empty input
            # into an accidental match-all filter.
            # Docs: https://docs.python.org/3/reference/expressions.html#membership-test-operations
            if not term:
                return result
            fields = search_fields or ["title"]
            result = [
                item for item in result
                if any(
                    term in str(cls._get_attr(item, f) or "").lower()
                    for f in fields
                )
            ]

        return result

    @staticmethod
    def to_utc(s: str) -> datetime:
        """Parse an ISO 8601 datetime string and return it normalised to UTC.

        Naive datetimes (no timezone) are assumed to be UTC.
        """
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    @staticmethod
    def make_config(etag: str, *, prefer_representation: bool = False) -> RequestConfiguration:
        """Build a RequestConfiguration with If-Match and optionally Prefer: return=representation.

        HeadersCollection must be passed explicitly — RequestConfiguration uses
        a shared mutable default for `headers` that would bleed across calls.
        """
        # A fresh HeadersCollection must be created for every config object.
        # RequestConfiguration's default `headers` field is a class-level
        # mutable default shared across all instances; re-using it causes
        # If-Match values from one call to bleed into the next. This is covered
        # by test_configs_do_not_share_headers in test_planner_service.py.
        headers = HeadersCollection()
        headers.add("If-Match", etag)
        if prefer_representation:
            # "Prefer: return=representation" tells Graph to return the updated
            # object in the PATCH response body instead of a 204 No Content.
            # Without it, PATCH returns nothing and callers cannot confirm the
            # new field values without an extra GET request.
            # Docs: https://learn.microsoft.com/en-us/graph/api/plannertask-update
            headers.add("Prefer", "return=representation")
        return RequestConfiguration(headers=headers)

    @staticmethod
    async def refresh_etag(get_fn: Callable[[], Awaitable[Any]], label: str) -> str:
        """GET a resource and return its current @odata.etag value.

        Consolidates the per-resource refresh helpers into a single function.
        Without a current ETag, Graph rejects PATCH/DELETE with 428 Precondition
        Required. The label is used only in the ValueError message on failure.

        Accepts a zero-arg callable that returns an awaitable (e.g. ``item.get``)
        rather than a pre-built coroutine. This ensures a fresh coroutine is
        created on each invocation — awaiting the same coroutine twice raises
        ``RuntimeError: cannot reuse already awaited coroutine``.

        A Graph error is raised as the cleaned RuntimeError here, so a caller
        that awaits this outside with_retry (e.g. update_task's details ETag
        lookup) cannot leak the raw ODataError (request IDs, timestamp).
        """
        try:
            obj = await get_fn()
        except ODataError as exc:
            raise RuntimeError(PlannerService.clean_graph_error(exc)) from None
        etag: str | None = obj.additional_data.get("@odata.etag") if obj else None
        if not etag:
            raise ValueError(f"No @odata.etag found on {label}")
        return etag

    async def with_retry(self, etag: str, operation: Callable[[str], Awaitable[T]], refresh: Callable[[], Awaitable[str]]) -> T:
        """Run ``operation(etag)``, retrying once with a fresh ETag on 412/409."""
        try:
            return await operation(etag)
        except ODataError as exc:
            # Graph Planner requires an If-Match header containing the current
            # ETag of the resource. If another client has modified the resource
            # since the caller last read it, Graph returns 412 (Precondition
            # Failed) or 409 (Conflict). Rather than surfacing this as an error,
            # we re-fetch the current ETag and retry once. A single retry is
            # sufficient because concurrent modifications are rare and a second
            # conflict is indistinguishable from a persistent server error.
            # Docs: https://learn.microsoft.com/en-us/graph/api/plannertask-update#request-headers
            if exc.response_status_code not in (409, 412):
                raise RuntimeError(self.clean_graph_error(exc)) from None
            try:
                return await operation(await refresh())
            except ODataError as retry_exc:
                raise RuntimeError(self.clean_graph_error(retry_exc)) from None

    @staticmethod
    def clean_graph_error(exc: ODataError) -> str:
        """Format a Graph API error as a user-safe string without internal IDs.

        ODataError.__str__() includes client_request_id, datetime, and InnerError
        objects that leak server internals. This helper extracts only the HTTP
        status and user-facing message so callers can re-raise a clean exception.
        Without this, mask_error_details=True on FastMCP still exposes the raw
        repr because it masks tracebacks, not exception messages.
        """
        status = exc.response_status_code or "unknown"
        msg = (exc.error.message if exc.error else None) or "Unknown error"
        return f"Graph API error ({status}): {msg}"
