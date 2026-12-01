"""Federation helpers keep anonymous reads separate from explicit system reads."""

import pytest
from sqlmodel import select

from lantai.core.acl import (
    SYSTEM_VIEWER,
    Principal,
    federation_scope_clause,
    federation_visible,
)
from lantai.models.tables import MemoryItem


@pytest.mark.parametrize(
    "principal, expected",
    [
        pytest.param(None, {"legacy"}, id="anonymous"),
        pytest.param(Principal(user_id="default"), {"legacy"}, id="unbound"),
        pytest.param(
            Principal(user_id="default", federation_id="fed-a"),
            {"legacy", "member"},
            id="member",
        ),
        pytest.param(Principal(role="admin"), {"legacy", "member", "foreign"}, id="admin"),
        pytest.param(
            Principal(user_id=SYSTEM_VIEWER),
            {"legacy", "member", "foreign"},
            id="explicit-system",
        ),
    ],
)
def test_federation_predicates_agree_on_real_rows(param_env, principal, expected):
    session_factory, _ = param_env
    with session_factory() as session:
        rows = [
            MemoryItem(id="legacy", content="legacy", user_id="default"),
            MemoryItem(id="member", content="member", user_id="default", federation_id="fed-a"),
            MemoryItem(id="foreign", content="foreign", user_id="default", federation_id="fed-b"),
        ]
        session.add_all(rows)
        session.commit()
        clause = federation_scope_clause(MemoryItem, principal)
        statement = select(MemoryItem)
        if clause is not None:
            statement = statement.where(clause)
        sql_ids = {row.id for row in session.exec(statement).all()}
        python_ids = {row.id for row in rows if federation_visible(principal, row.federation_id)}
    assert sql_ids == expected
    assert python_ids == expected
