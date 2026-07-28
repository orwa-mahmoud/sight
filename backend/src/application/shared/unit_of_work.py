"""Unit of Work — single transactional scope across repositories.

A UoW owns one async session, exposes the typed repositories needed for a
flow, and is committed/rolled back by the caller (typically the route handler).
Use cases interact ONLY with the UoW; they never see the session directly.

Repos are annotated with domain Protocol types, and the concrete
implementations are handed in by the composition root
(`bootstrap.unit_of_work.create_unit_of_work`) — this layer never names a
Postgres class, so the dependency still points inward.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from src.bootstrap.events import publish
from src.domain.shared.entities import BaseEntity

if TYPE_CHECKING:
    from src.domain.contacts.repositories import ContactRepository
    from src.domain.conversations.repositories import ConversationRepository, MessageRepository
    from src.domain.documents.repositories import ChunkRepository, DocumentRepository
    from src.domain.invitations.repositories import InvitationRepository
    from src.domain.key_facts.repositories import KeyFactRepository
    from src.domain.llm_usage.repositories import TokenUsageRepository
    from src.domain.questions.repositories import QuestionRepository
    from src.domain.telegram.repositories import TelegramPhoneRepository
    from src.domain.tenant_config.repositories import TenantConfigRepository
    from src.domain.tenants.repositories import TenantRepository
    from src.domain.users.repositories import UserRepository, UserTenantRepository


class TransactionalSession(Protocol):
    """The transaction the UoW drives — just the three verbs it needs.

    A port, so this layer never names SQLAlchemy: any store offering these
    satisfies it, and tests can pass a fake without a database.
    """

    async def flush(self) -> None: ...
    async def commit(self) -> None: ...
    async def rollback(self) -> None: ...


class TenantScope(Protocol):
    """Scopes the current transaction to one tenant for Row-Level Security.

    Bound to its session by the composition root, so the UoW passes only the
    tenant and never reaches into the Postgres RLS helper.
    """

    async def __call__(self, tenant_id: UUID) -> None: ...


@dataclass(frozen=True, kw_only=True, slots=True)
class Repositories:
    """The repository set a UoW exposes, as abstract contracts.

    The composition root builds this from concrete implementations; nothing
    in this layer knows which persistence technology backs them.
    """

    tenants: TenantRepository
    users: UserRepository
    user_tenants: UserTenantRepository
    token_usages: TokenUsageRepository
    conversations: ConversationRepository
    messages: MessageRepository
    documents: DocumentRepository
    chunks: ChunkRepository
    questions: QuestionRepository
    tenant_configs: TenantConfigRepository
    key_facts: KeyFactRepository
    contacts: ContactRepository
    telegram_phones: TelegramPhoneRepository
    invitations: InvitationRepository


class UnitOfWork:
    tenants: TenantRepository
    users: UserRepository
    user_tenants: UserTenantRepository
    token_usages: TokenUsageRepository
    conversations: ConversationRepository
    messages: MessageRepository
    documents: DocumentRepository
    chunks: ChunkRepository
    questions: QuestionRepository
    tenant_configs: TenantConfigRepository
    key_facts: KeyFactRepository
    contacts: ContactRepository
    telegram_phones: TelegramPhoneRepository
    invitations: InvitationRepository

    def __init__(
        self,
        session: TransactionalSession,
        *,
        repositories: Repositories,
        tenant_scope: TenantScope,
    ) -> None:
        self._session = session
        self._tenant_scope = tenant_scope
        self._tracked_entities: list[BaseEntity] = []
        self.tenants = repositories.tenants
        self.users = repositories.users
        self.user_tenants = repositories.user_tenants
        self.token_usages = repositories.token_usages
        self.conversations = repositories.conversations
        self.messages = repositories.messages
        self.documents = repositories.documents
        self.chunks = repositories.chunks
        self.questions = repositories.questions
        self.tenant_configs = repositories.tenant_configs
        self.key_facts = repositories.key_facts
        self.contacts = repositories.contacts
        self.telegram_phones = repositories.telegram_phones
        self.invitations = repositories.invitations

    def track(self, entity: BaseEntity) -> None:
        """Register an entity for post-commit event collection."""
        self._tracked_entities.append(entity)

    async def set_tenant_scope(self, tenant_id: UUID) -> None:
        """Scope this transaction to a tenant for Row-Level Security.

        A no-op in effect under a superuser DB role (RLS bypassed); enforced once
        the app connects as a non-superuser role. See infrastructure .../rls.py.
        """
        await self._tenant_scope(tenant_id)

    async def flush(self) -> None:
        """Push pending inserts/updates to the DB without committing — useful
        before referencing newly created entities in FK rows within the same txn."""
        await self._session.flush()

    async def commit(self) -> None:
        await self._session.commit()
        self._dispatch_events()

    async def rollback(self) -> None:
        self._tracked_entities.clear()
        await self._session.rollback()

    def _dispatch_events(self) -> None:
        all_events = []
        for entity in self._tracked_entities:
            all_events.extend(entity.pending_events)
            entity.clear_events()
        self._tracked_entities.clear()
        if all_events:
            publish(all_events)
