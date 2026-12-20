from __future__ import annotations

from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import shopping
from app.services.errors import AccessDenied, ListNotFound, ValidationError


async def _ensure_user(session: AsyncSession, event_user: Any) -> int:
    session.info["audit_actor_id"] = int(event_user.id)
    user = await shopping.upsert_user(session, event_user)
    return user.id


async def _answer_callback(query: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await query.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass


def _is_callback_target(target: Any) -> bool:
    return isinstance(target, CallbackQuery) or (
        hasattr(target, "answer")
        and hasattr(target, "data")
        and hasattr(target, "message")
    )


async def _send_or_edit(
    target: Message | CallbackQuery,
    text: str,
    *,
    reply_markup: Any = None,
    ack: bool = True,
) -> Any | None:
    if _is_callback_target(target):
        if ack:
            await _answer_callback(target)
        if target.message is None:
            return None
        try:
            result = await target.message.edit_text(text, reply_markup=reply_markup)
            return result if isinstance(result, Message) else target.message
        except TelegramBadRequest as error:
            if "message is not modified" in str(error).lower():
                return target.message
            return await target.message.answer(text, reply_markup=reply_markup)

    return await target.answer(text, reply_markup=reply_markup)


async def _handle_service_error(target: Message | CallbackQuery, error: Exception) -> None:
    if isinstance(error, (AccessDenied, ListNotFound, ValidationError)):
        text = str(error)
    else:
        text = "Что-то пошло не так. Попробуй еще раз."

    if _is_callback_target(target):
        await _answer_callback(target, text, show_alert=True)
    else:
        await target.answer(text)
