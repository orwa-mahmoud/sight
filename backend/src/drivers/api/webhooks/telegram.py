"""Telegram webhook — receives updates from a per-tenant bot.

Verification: compares X-Telegram-Bot-Api-Secret-Token header against
the tenant's configured secret. Replies are sent via the TelegramAdapter
(shared httpx client, retry, HTML fallback).
"""

from __future__ import annotations

import hmac
from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Header, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.ai.gateway import chat_with_agent
from src.ai.types import ChatInput
from src.application.shared.unit_of_work import UnitOfWork
from src.bootstrap.unit_of_work import create_unit_of_work
from src.domain.conversations.value_objects import ConversationChannel
from src.domain.tenant_config.entities import TenantConfig
from src.domain.tenants.value_objects import TenantStatus
from src.drivers.api.dependencies import get_session
from src.infrastructure.channels.cache import get_telegram_adapter
from src.infrastructure.channels.idempotency import mark_message_processed, was_message_processed

logger = structlog.get_logger()

# Sent when an asker messages with non-text content (voice/photo/etc.) — the v1
# agent only handles text, but we acknowledge rather than silently ignore.
_TEXT_ONLY_REPLY = "Sorry, I can only read text messages right now. Please type your question."

# Shown to a Telegram user we can't yet resolve to a contact (no shared phone), so
# the "Share My Phone Number" button — and the whole contact-linking flow — is
# actually reachable. Sent alongside the normal reply; stops once they share.
_SHARE_PHONE_PROMPT = "Tip: share your phone number so I can remember you and pick up where we left off next time."
# Sent once the user taps the button and shares their contact.
_PHONE_SAVED_REPLY = "Thanks! I've saved your number — how can I help?"

_DUPLICATE_LOG = "telegram.webhook.duplicate"

router = APIRouter(tags=["webhooks"])


@router.post("/webhooks/{tenant_id}/telegram")
async def telegram_webhook(
    tenant_id: str,
    request: Request,
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
) -> Response:
    try:
        tid = UUID(tenant_id)
    except ValueError:
        return Response(status_code=400)

    try:
        body = await request.json()
    except Exception:
        # Malformed / non-JSON body — reject cleanly instead of surfacing a 500
        # (matches the WhatsApp webhook).
        return Response(status_code=400)
    if not isinstance(body, dict):
        return Response(status_code=400)

    status = await _handle_telegram_post(tid, body, x_telegram_bot_api_secret_token, tenant_id)
    return Response(status_code=status)


def _parse_telegram_message(body: dict[str, Any]) -> tuple[str, str, str | None, str, str] | None:
    """Extract (text, telegram_user_id, sender_name, chat_id, message_id) or None."""
    message = body.get("message") or body.get("edited_message")
    if not message:
        return None
    from_user = message.get("from", {})
    telegram_user_id = str(from_user.get("id", ""))
    text = message.get("text", "")
    if not text or not telegram_user_id:
        return None
    chat_id = str(message.get("chat", {}).get("id", ""))
    raw_msg_id = message.get("message_id")
    # message_id is unique per chat — qualify with chat_id for global uniqueness.
    message_id = f"{chat_id}:{raw_msg_id}" if raw_msg_id is not None else ""
    return text, telegram_user_id, from_user.get("first_name"), chat_id, message_id


_TELEGRAM_CONTENT_KEYS = ("voice", "audio", "photo", "video", "document", "sticker", "location")


def _nontext_ids(body: dict[str, Any]) -> tuple[str, str] | None:
    """(chat_id, message_id) of an inbound message carrying non-text *content*
    (voice/photo/…). The message_id lets the non-text auto-reply be de-duplicated
    just like the text path, so a redelivered media update isn't answered twice.

    Only fires for real media — empty text and service messages return None so we
    don't reply to them.
    """
    message = body.get("message") or body.get("edited_message")
    if not message or message.get("text"):
        return None
    if not any(key in message for key in _TELEGRAM_CONTENT_KEYS):
        return None
    chat_id = str(message.get("chat", {}).get("id", ""))
    if not chat_id:
        return None
    raw_msg_id = message.get("message_id")
    message_id = f"{chat_id}:{raw_msg_id}" if raw_msg_id is not None else ""
    return chat_id, message_id


def _parse_telegram_contact(body: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """(telegram_user_id, phone, chat_id, message_id) when the user shared THEIR OWN
    phone via the request_contact button, else None.

    A ``contact`` message can also carry someone else's contact card, so we only
    accept it when ``contact.user_id`` equals the sender's id — never binding a
    third party's number to this user."""
    message = body.get("message") or body.get("edited_message")
    if not message:
        return None
    contact = message.get("contact")
    if not contact:
        return None
    telegram_user_id = str(message.get("from", {}).get("id", ""))
    phone = str(contact.get("phone_number", ""))
    if not telegram_user_id or not phone or str(contact.get("user_id", "")) != telegram_user_id:
        return None
    chat_id = str(message.get("chat", {}).get("id", ""))
    raw_msg_id = message.get("message_id")
    message_id = f"{chat_id}:{raw_msg_id}" if raw_msg_id is not None else ""
    return telegram_user_id, phone, chat_id, message_id


async def _validate_telegram_request(
    uow: UnitOfWork, tid: UUID, secret_header: str | None, tenant_id_raw: str
) -> TenantConfig | int:
    """Load config + verify the shared secret. Returns config or an HTTP status."""
    config = await uow.tenant_configs.get_by_tenant_id(tid)
    if config is None:
        return 404
    expected_secret = config.telegram_webhook_secret
    if not expected_secret or not secret_header or not hmac.compare_digest(secret_header, expected_secret):
        logger.warning("telegram.webhook.auth_failed", tenant_id=tenant_id_raw)
        return 403
    tenant = await uow.tenants.get_by_id(tid)
    if tenant is not None and tenant.status == TenantStatus.SUSPENDED:
        # Ack without processing so Telegram stops retrying a suspended tenant.
        logger.info("telegram.webhook.tenant_suspended", tenant_id=tenant_id_raw)
        return 200
    return config


async def _process_telegram_text(
    tid: UUID,
    uow: UnitOfWork,
    session: AsyncSession,
    config: TenantConfig,
    parsed: tuple[str, str, str | None, str, str],
    tenant_id_raw: str,
) -> None:
    """Run the agent for a text message and send the reply back."""
    text, telegram_user_id, sender_name, chat_id, message_id = parsed
    # Telegram re-delivers updates until acked — skip a message we've already fully
    # processed. The marker is set only on success below, so a failed turn stays
    # re-deliverable rather than dropped.
    if await was_message_processed(tenant_id=tid, channel="telegram", message_id=message_id):
        logger.info(_DUPLICATE_LOG, tenant_id=tenant_id_raw, message_id=message_id)
        return
    # Whether we can already resolve this user to a contact — read-only, so it
    # never creates the NULL-phone row that chat_with_agent registers below.
    has_phone = await uow.telegram_phones.get_phone(telegram_user_id) is not None

    result = await chat_with_agent(
        ChatInput(
            message=text,
            tenant_id=tid,
            channel=ConversationChannel.TELEGRAM,
            sender_identifier=telegram_user_id,
            sender_name=sender_name,
            provider_message_id=message_id,
        ),
        uow=uow,
        session=session,
    )
    await uow.commit()
    if not result.duplicate and config.telegram_bot_token and chat_id:
        adapter = await get_telegram_adapter(str(tid), tenant_config=config)
        await adapter.send_text(chat_id, result.response)
        # No phone on file → surface the "Share My Phone Number" button so the user
        # can become a real contact (key facts, continuity). Stops once they share.
        if not has_phone:
            await adapter.send_contact_request(chat_id, _SHARE_PHONE_PROMPT)
    await mark_message_processed(tenant_id=tid, channel="telegram", message_id=message_id)


async def _handle_telegram_contact(
    tid: UUID, uow: UnitOfWork, config: TenantConfig, contact: tuple[str, str, str, str], tenant_id_raw: str
) -> None:
    """Persist a shared phone (telegram_user_id -> phone), then acknowledge and
    drop the keyboard. The user's next message resolves to a real contact."""
    telegram_user_id, phone, chat_id, message_id = contact
    if await was_message_processed(tenant_id=tid, channel="telegram", message_id=message_id):
        logger.info(_DUPLICATE_LOG, tenant_id=tenant_id_raw, message_id=message_id)
        return
    await uow.telegram_phones.set_phone(telegram_user_id, phone)
    await uow.commit()
    if config.telegram_bot_token and chat_id:
        adapter = await get_telegram_adapter(str(tid), tenant_config=config)
        await adapter.send_text(chat_id, _PHONE_SAVED_REPLY, remove_keyboard=True)
    await mark_message_processed(tenant_id=tid, channel="telegram", message_id=message_id)


async def _handle_telegram_nontext(
    tid: UUID, config: TenantConfig, nontext_ids: tuple[str, str], tenant_id_raw: str
) -> None:
    """Reply to a non-text (media) message once, de-duplicated like the text path."""
    nontext_chat_id, nontext_message_id = nontext_ids
    if await was_message_processed(tenant_id=tid, channel="telegram", message_id=nontext_message_id):
        logger.info(_DUPLICATE_LOG, tenant_id=tenant_id_raw, message_id=nontext_message_id)
        return
    if config.telegram_bot_token and nontext_chat_id:
        adapter = await get_telegram_adapter(str(tid), tenant_config=config)
        await adapter.send_text(nontext_chat_id, _TEXT_ONLY_REPLY)
        await mark_message_processed(tenant_id=tid, channel="telegram", message_id=nontext_message_id)


async def _handle_telegram_post(tid: UUID, body: dict[str, Any], secret_header: str | None, tenant_id_raw: str) -> int:
    parsed = _parse_telegram_message(body)
    contact = _parse_telegram_contact(body) if parsed is None else None
    nontext_ids = _nontext_ids(body) if parsed is None and contact is None else None
    if parsed is None and contact is None and nontext_ids is None:
        return 200

    async for session in get_session():
        uow = create_unit_of_work(session)
        try:
            validated = await _validate_telegram_request(uow, tid, secret_header, tenant_id_raw)
            if isinstance(validated, int):
                return validated
            config = validated

            if contact is not None:
                await _handle_telegram_contact(tid, uow, config, contact, tenant_id_raw)
                return 200
            if parsed is None:
                assert nontext_ids is not None  # parsed is None ⇒ nontext_ids was resolved above
                await _handle_telegram_nontext(tid, config, nontext_ids, tenant_id_raw)
                return 200

            await _process_telegram_text(tid, uow, session, config, parsed, tenant_id_raw)
        except Exception:
            # Ask Telegram to redeliver (503) rather than acking a lost reply. The
            # message was not marked processed, so the retry reprocesses it; an
            # already-saved inbound is short-circuited by the gateway's DB de-dup.
            await uow.rollback()
            logger.error("telegram.webhook.failed", tenant_id=tenant_id_raw, exc_info=True)
            return 503

    return 200
