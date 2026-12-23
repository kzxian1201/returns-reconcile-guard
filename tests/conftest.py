from datetime import datetime, timezone

import pytest

import packs.my  # noqa: F401  (registers MYR, as a deployment would via core.packs.load_pack)
from core.clock import FixedClock
from core.money import register_currency

# Test-only foreign currencies used to exercise cross-currency rejection.
register_currency("USD", 2)
register_currency("JPY", 0)
from core.session import Role, ServerSession


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc))


def make_session(role: Role = Role.AGENT, actor: str = "agent-1", shop: str = "shop-a", tenant: str = "t1") -> ServerSession:
    return ServerSession(tenant_id=tenant, shop_id=shop, role=role, actor_id=actor)


@pytest.fixture
def agent() -> ServerSession:
    return make_session(Role.AGENT, "agent-1")


@pytest.fixture
def approver() -> ServerSession:
    return make_session(Role.FINANCE_APPROVER, "fin-1")


@pytest.fixture
def owner() -> ServerSession:
    return make_session(Role.OWNER, "owner-1")


@pytest.fixture
def other_shop_approver() -> ServerSession:
    return make_session(Role.FINANCE_APPROVER, "fin-x", shop="shop-b")
