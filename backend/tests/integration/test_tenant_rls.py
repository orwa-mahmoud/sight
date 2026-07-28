"""Row-Level Security actually isolates tenants.

The suite connects as the owning superuser, which Postgres exempts from RLS —
so each test drops to a NOSUPERUSER role for the duration of its transaction
(`SET LOCAL ROLE`). That is the standing the app has in production, and the
only way these assertions mean anything.

If RLS regresses — a policy dropped, `FORCE` lost, a new tenant table left
unprotected — the reads below start returning the other tenant's rows.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.persistence.postgres.database import async_session_factory

pytestmark = pytest.mark.integration

# Stands in for the app role. Created here so the test is self-contained.
_ROLE = "sight_rls_probe"

# Tables carrying a tenant_id and a policy (see the a83dce9a149a migration).
_RLS_TABLES = (
    "conversations",
    "messages",
    "contacts",
    "documents",
    "chunks",
    "questions",
    "key_facts",
    "token_usages",
)


async def _ensure_probe_role(session: AsyncSession) -> None:
    await session.execute(
        text(
            f"""
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{_ROLE}') THEN
                CREATE ROLE {_ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS;
              END IF;
            END $$;
            """
        )
    )
    await session.execute(text(f"GRANT USAGE ON SCHEMA public TO {_ROLE}"))
    await session.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {_ROLE}"))
    await session.commit()


async def _seed_two_tenants(session: AsyncSession) -> tuple[UUID, UUID]:
    """One contact per tenant, inserted as the owner (no policy in the way)."""
    a, b = uuid4(), uuid4()
    for tenant_id in (a, b):
        await session.execute(
            text(
                "INSERT INTO tenants (id, name, slug, status, created_at, updated_at) "
                "VALUES (:i, :n, :s, 'active', now(), now())"
            ),
            {"i": tenant_id, "n": f"T-{tenant_id.hex[:6]}", "s": f"t-{tenant_id.hex[:6]}"},
        )
        await session.execute(
            text(
                "INSERT INTO contacts (id, tenant_id, phone, name, created_at, updated_at) "
                "VALUES (:i, :t, :p, :d, now(), now())"
            ),
            {"i": uuid4(), "t": tenant_id, "p": f"+9715{tenant_id.int % 10**8:08d}", "d": "probe"},
        )
    await session.commit()
    return a, b


async def _scope_to(session: AsyncSession, tenant_id: str) -> None:
    await session.execute(text(f"SET LOCAL ROLE {_ROLE}"))
    await session.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": tenant_id})


async def test_scoped_role_sees_only_its_own_tenant() -> None:
    async with async_session_factory() as session:
        await _ensure_probe_role(session)
        tenant_a, tenant_b = await _seed_two_tenants(session)
        await _scope_to(session, str(tenant_a))

        rows = (await session.execute(text("SELECT tenant_id FROM contacts"))).scalars().all()

        assert rows, "tenant A should see its own contact"
        assert set(rows) == {tenant_a}
        assert tenant_b not in rows


async def test_unset_scope_sees_nothing() -> None:
    """Fail closed: no `app.current_tenant` must not mean 'every tenant'."""
    async with async_session_factory() as session:
        await _ensure_probe_role(session)
        await _seed_two_tenants(session)
        await _scope_to(session, "")

        count = (await session.execute(text("SELECT count(*) FROM contacts"))).scalar_one()

        assert count == 0


async def test_cannot_write_into_another_tenant() -> None:
    """The policy's WITH CHECK blocks a cross-tenant insert, not just reads."""
    async with async_session_factory() as session:
        await _ensure_probe_role(session)
        tenant_a, tenant_b = await _seed_two_tenants(session)
        await _scope_to(session, str(tenant_a))

        with pytest.raises(Exception, match="row-level security"):
            await session.execute(
                text(
                    "INSERT INTO contacts (id, tenant_id, phone, name, created_at, updated_at) "
                    "VALUES (:i, :t, :p, 'smuggled', now(), now())"
                ),
                {"i": uuid4(), "t": tenant_b, "p": "+971500000000"},
            )


async def test_every_tenant_table_is_enabled_and_forced() -> None:
    """`ENABLE` alone leaves the table owner exempt — `FORCE` is what closes it."""
    async with async_session_factory() as session:
        rows = (
            await session.execute(
                text("SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(:names)"),
                {"names": list(_RLS_TABLES)},
            )
        ).all()

    found = {r[0]: (r[1], r[2]) for r in rows}
    assert set(found) == set(_RLS_TABLES), "a tenant table is missing from pg_class"
    for table, (enabled, forced) in found.items():
        assert enabled, f"{table}: row security is not ENABLEd"
        assert forced, f"{table}: row security is not FORCEd — the owner bypasses it"
