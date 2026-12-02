from graphql import parse

from app.graphql.extensions.limits import operation_cost


def cost(q: str, page: int = 100) -> int:
    doc = parse(q)
    op = doc.definitions[0]
    return operation_cost(op.selection_set, {}, page)


def test_flat_query():
    assert cost("{ me { id email } }") == 3


def test_list_multiplier_literal_and_variable():
    assert cost("{ apiKeys(first: 10) { items { id name } } }") == 1 + 10 * (1 + 2)
    # variable page size assumes the configured maximum
    assert cost("query($n:Int){ apiKeys(first:$n) { items { id } } }", page=50) == 1 + 50 * 2


def test_introspection_is_free():
    assert cost("{ __schema { types { name } } }") == 0


def test_fragment_cycle_terminates():
    doc = parse("fragment A on X { ...B } fragment B on X { ...A } query { f { ...A } }")
    from graphql import FragmentDefinitionNode, OperationDefinitionNode

    frags = {d.name.value: d for d in doc.definitions if isinstance(d, FragmentDefinitionNode)}
    op = next(d for d in doc.definitions if isinstance(d, OperationDefinitionNode))
    assert operation_cost(op.selection_set, frags, 100) >= 1
