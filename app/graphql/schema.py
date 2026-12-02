import strawberry
from strawberry.extensions import AddValidationRules, DisableIntrospection, MaskErrors, QueryDepthLimiter
from strawberry.tools import merge_types

from app.core.config import Settings
from app.graphql.extensions.limits import ErrorLogging, make_complexity_rule, should_mask_error
from app.graphql.mutations.analysis import AnalysisMutation
from app.graphql.mutations.auth import AuthMutation
from app.graphql.mutations.database import DatabaseMutation
from app.graphql.mutations.document import DocumentMutation
from app.graphql.queries.analysis import AnalysisQuery
from app.graphql.queries.auth import AuthQuery
from app.graphql.queries.database import DatabaseQuery
from app.graphql.queries.document import DocumentQuery
from app.graphql.queries.search import SearchQuery

# Later phases append their query/mutation/subscription classes here.
Query = merge_types("Query", (AuthQuery, DatabaseQuery, DocumentQuery, AnalysisQuery, SearchQuery))
Mutation = merge_types("Mutation", (AuthMutation, DatabaseMutation, DocumentMutation, AnalysisMutation))


def build_schema(settings: Settings) -> strawberry.Schema:
    extensions: list = [
        QueryDepthLimiter(max_depth=settings.graphql_max_depth, should_ignore=_ignore_introspection),
        AddValidationRules([make_complexity_rule(settings.graphql_max_complexity, settings.graphql_max_page_size)]),
        # Order matters: ErrorLogging must see errors before MaskErrors rewrites them.
        MaskErrors(should_mask_error=should_mask_error, error_message="Internal server error"),
        ErrorLogging,
    ]
    if not settings.graphql_introspection:
        extensions.append(DisableIntrospection)
    return strawberry.Schema(query=Query, mutation=Mutation, extensions=extensions)


def _ignore_introspection(ignore) -> bool:
    return bool(ignore.field_name and ignore.field_name.startswith("__"))
