"""Relationship discovery: declared foreign keys plus naming-convention inference."""

import re

from app.connectors.types import Relationship, TableInfo

_FK_SUFFIX = re.compile(r"^(?P<base>.+?)(?:_id|Id|_ID)$")


def declared_relationships(tables: list[TableInfo]) -> list[Relationship]:
    return [
        Relationship(t.schema, t.name, fk.columns, fk.ref_schema or t.schema, fk.ref_table, fk.ref_columns, False)
        for t in tables
        for fk in t.foreign_keys
    ]


def _candidates(base: str) -> set[str]:
    b = base.lower()
    out = {b, b + "s", b + "es"}
    if b.endswith("y"):
        out.add(b[:-1] + "ies")
    if b.endswith("s"):
        out.add(b[:-1])
    return out


def infer_relationships(tables: list[TableInfo], declared: list[Relationship]) -> list[Relationship]:
    """Guess `orders.customer_id -> customers.id` style links where no FK constraint exists.

    Only single-column primary keys are targeted; results are flagged inferred=True so
    consumers (and the LLM) can treat them as hints rather than guarantees.
    """
    known = {(r.from_schema, r.from_table, tuple(r.from_columns)) for r in declared}
    by_name: dict[tuple[str | None, str], TableInfo] = {}
    for t in tables:
        by_name.setdefault((t.schema, t.name.lower()), t)

    found: list[Relationship] = []
    for t in tables:
        for col in t.columns:
            if col.primary_key or (t.schema, t.name, (col.name,)) in known:
                continue
            m = _FK_SUFFIX.match(col.name)
            if not m:
                continue
            for cand in _candidates(m.group("base")):
                target = by_name.get((t.schema, cand))
                if target is None or target is t or len(target.primary_key) != 1:
                    continue
                found.append(Relationship(t.schema, t.name, [col.name], target.schema, target.name, list(target.primary_key), True))
                break
    return found
