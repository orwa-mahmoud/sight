"""Composition root for the Unit of Work.

The only place that names concrete persistence classes for a UoW: it builds
the Postgres repository set and the RLS tenant scope, then hands them to the
application-layer `UnitOfWork`. Everything else — drivers, jobs, the CLI,
tests — calls `create_unit_of_work(session)`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.shared.unit_of_work import Repositories, UnitOfWork
from src.infrastructure.persistence.postgres.repositories.chunk_repo import PostgresChunkRepository
from src.infrastructure.persistence.postgres.repositories.contact_repo import PostgresContactRepository
from src.infrastructure.persistence.postgres.repositories.conversation_repo import (
    PostgresConversationRepository,
)
from src.infrastructure.persistence.postgres.repositories.document_repo import PostgresDocumentRepository
from src.infrastructure.persistence.postgres.repositories.invitation_repo import (
    PostgresInvitationRepository,
)
from src.infrastructure.persistence.postgres.repositories.key_fact_repo import PostgresKeyFactRepository
from src.infrastructure.persistence.postgres.repositories.message_repo import PostgresMessageRepository
from src.infrastructure.persistence.postgres.repositories.question_repo import PostgresQuestionRepository
from src.infrastructure.persistence.postgres.repositories.telegram_phone_repo import (
    PostgresTelegramPhoneRepository,
)
from src.infrastructure.persistence.postgres.repositories.tenant_config_repo import (
    PostgresTenantConfigRepository,
)
from src.infrastructure.persistence.postgres.repositories.tenant_repo import PostgresTenantRepository
from src.infrastructure.persistence.postgres.repositories.token_usage_repo import (
    PostgresTokenUsageRepository,
)
from src.infrastructure.persistence.postgres.repositories.user_repo import PostgresUserRepository
from src.infrastructure.persistence.postgres.repositories.user_tenant_repo import (
    PostgresUserTenantRepository,
)
from src.infrastructure.persistence.postgres.rls import set_current_tenant

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


def postgres_repositories(session: AsyncSession) -> Repositories:
    """The Postgres repository set, all sharing one session."""
    return Repositories(
        tenants=PostgresTenantRepository(session),
        users=PostgresUserRepository(session),
        user_tenants=PostgresUserTenantRepository(session),
        token_usages=PostgresTokenUsageRepository(session),
        conversations=PostgresConversationRepository(session),
        messages=PostgresMessageRepository(session),
        documents=PostgresDocumentRepository(session),
        chunks=PostgresChunkRepository(session),
        questions=PostgresQuestionRepository(session),
        tenant_configs=PostgresTenantConfigRepository(session),
        key_facts=PostgresKeyFactRepository(session),
        contacts=PostgresContactRepository(session),
        telegram_phones=PostgresTelegramPhoneRepository(session),
        invitations=PostgresInvitationRepository(session),
    )


def create_unit_of_work(session: AsyncSession) -> UnitOfWork:
    """Build a UoW over `session`, wired to Postgres."""

    async def scope_to_tenant(tenant_id: UUID) -> None:
        await set_current_tenant(session, tenant_id)

    return UnitOfWork(
        session,
        repositories=postgres_repositories(session),
        tenant_scope=scope_to_tenant,
    )
