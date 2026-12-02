"""Query complexity validation and error logging/masking."""

import logging

from graphql import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    InlineFragmentNode,
    IntValueNode,
    SelectionSetNode,
    ValidationRule,
)
from strawberry.extensions import SchemaExtension

from app.core.errors import DataMindError

logger = logging.getLogger("datamind.graphql")


def _first_arg(node: FieldNode, default_page: int) -> int | None:
    for arg in node.arguments or ():
        if arg.name.value in ("first", "limit"):
            if isinstance(arg.value, IntValueNode):
                return max(int(arg.value.value), 1)
            return default_page  # variable: assume the worst allowed page size
    return None


def operation_cost(selection_set: SelectionSetNode | None, fragments: dict, default_page: int, _stack=()) -> int:
    """cost(field) = 1 + multiplier * cost(children); multiplier is the page size for list fields."""
    if selection_set is None:
        return 0
    total = 0
    for sel in selection_set.selections:
        if isinstance(sel, FieldNode):
            if sel.name.value.startswith("__"):
                continue
            children = operation_cost(sel.selection_set, fragments, default_page, _stack)
            mult = _first_arg(sel, default_page) or 1
            total += 1 + (mult * children if children else 0)
        elif isinstance(sel, InlineFragmentNode):
            total += operation_cost(sel.selection_set, fragments, default_page, _stack)
        elif isinstance(sel, FragmentSpreadNode):
            name = sel.name.value
            frag = fragments.get(name)
            if frag is not None and name not in _stack:
                total += operation_cost(frag.selection_set, fragments, default_page, (*_stack, name))
    return total


def make_complexity_rule(max_complexity: int, default_page: int) -> type[ValidationRule]:
    class ComplexityRule(ValidationRule):
        def enter_operation_definition(self, node, *_):
            fragments = {
                d.name.value: d for d in self.context.document.definitions if isinstance(d, FragmentDefinitionNode)
            }
            cost = operation_cost(node.selection_set, fragments, default_page)
            if cost > max_complexity:
                self.report_error(
                    GraphQLError(
                        f"Query complexity {cost} exceeds the maximum of {max_complexity}",
                        nodes=[node],
                        extensions={"code": "QUERY_TOO_COMPLEX", "retryable": False},
                    )
                )

    return ComplexityRule


def should_mask_error(error: GraphQLError) -> bool:
    """Mask exceptions raised by our code; keep validation/syntax errors and DataMindErrors."""
    if isinstance(error, DataMindError) or isinstance(error.original_error, DataMindError):
        return False
    return error.original_error is not None


class ErrorLogging(SchemaExtension):
    """Logs unexpected resolver exceptions server-side before they are masked."""

    def on_operation(self):
        yield
        result = self.execution_context.result
        for err in getattr(result, "errors", None) or []:
            if should_mask_error(err):
                logger.error(
                    "Unhandled GraphQL error at %s",
                    ".".join(map(str, err.path or [])),
                    exc_info=err.original_error,
                )
