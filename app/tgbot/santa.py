from __future__ import annotations

import asyncio
from html import escape
from urllib.parse import urlencode

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.deep_linking import create_start_link
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.services import santa
from app.services.errors import LifeHelperError, ValidationError
from app.tgbot.common import _answer_callback, _ensure_user, _handle_service_error, _send_or_edit
from app.tgbot.keyboards import home_keyboard
from app.tgbot.texts import WELCOME_TEXT


router = Router(name="santa")
PRIVATE_ONLY = "Откройте «Тайного Санту» в личном чате с ботом через /santa."
PAGE_SIZE = 15
_sending: set[int] = set()


class SantaAction(CallbackData, prefix="santa"):
    action: str
    game_id: int = Field(default=0, ge=0, le=2**31 - 1)
    round_no: int = Field(default=0, ge=0, le=2**31 - 1)
    page: int = Field(default=0, ge=0, le=2**31 - 1)


def _button(text: str, action: str, game_id: int = 0, *, round_no: int = 0, page: int = 0) -> InlineKeyboardButton:
    data = SantaAction(action=action, game_id=game_id, round_no=round_no, page=page)
    return InlineKeyboardButton(text=text, callback_data=data.pack())


def _page_buttons(action: str, game_id: int, page: int, count: int) -> list[list[InlineKeyboardButton]]:
    buttons = []
    if page:
        buttons.append(_button("←", action, game_id, page=page - 1))
    if (page + 1) * PAGE_SIZE < count:
        buttons.append(_button("→", action, game_id, page=page + 1))
    return [buttons] if buttons else []


def _name(user: User) -> str:
    if user.username:
        return f"@{user.username}"
    full_name = " ".join(part for part in (user.first_name, user.last_name) if part)
    return " ".join(full_name.split()) or f"ID {user.id}"


def _gift_text(view: santa.GameView, user_id: int) -> str:
    recipient = view.recipient(user_id)
    name = escape(_name(recipient))
    if not recipient.username:
        name = f'<a href="tg://user?id={recipient.id}">{name}</a>'
    game = view.game
    text = f"🎅 <b>Тайный Санта №{game.id} · Раунд {game.round_no}</b>\n\n"
    if game.round_no > 1:
        text += "Подарки перераспределены. Предыдущий результат отменён.\n"
    return text + f"🎁 Вы дарите подарок: {name}"


async def _show_menu(target: Message | CallbackQuery, session: AsyncSession, user_id: int, page: int = 0) -> None:
    games = await santa.list_games(session, user_id=user_id)
    text = (
        "🎅 <b>Тайный Санта</b>\n\n"
        "Создайте игру и отправьте ссылку друзьям. Вы тоже участвуете.\n\n"
        "Нужно хотя бы два человека. Каждый дарит и получает один подарок. "
        "Бот напишет каждому в личку, кому дарить."
    )
    rows = [[_button("Создать Тайного Санту", "new")]]
    start = page * PAGE_SIZE
    for game, host in games[start:start + PAGE_SIZE]:
        owner = "вы создатель" if host.id == user_id else _name(host)[:32]
        status = f"раунд {game.round_no}" if game.round_no else "набор"
        rows.append([_button(f"№{game.id} · {owner} · {status}", "open", game.id)])
    rows.extend(_page_buttons("menu", 0, page, len(games)))
    rows.append([_button("Главное меню", "home")])
    await _send_or_edit(target, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_game(
    target: Message | CallbackQuery, view: santa.GameView, user_id: int, *, page: int = 0, ack: bool = True
) -> None:
    game = view.game
    host = game.host_id == user_id
    count = len(view.players)
    lines = [f"🎅 <b>Тайный Санта №{game.id}</b>", "Вы создатель и участвуете в игре." if host else "Вы в игре."]
    rows = []
    pending = {m.user_id for m in view.pending}
    if not game.round_no:
        if host:
            link = await create_start_link(target.bot, f"santa_{game.invite_token}")
            lines.extend(["", "Пригласите друзей по ссылке", link, "",
                          "Нажмите «Обновить», чтобы проверить состав. После жеребьёвки набор закроется."])
            share = urlencode({"url": link, "text": "🎅 Присоединяйся к игре «Тайный Санта»!"})
            rows.append([InlineKeyboardButton(text="Пригласить друзей", url=f"https://t.me/share/url?{share}")])
            rows.append([_button("🎁 Распределить подарки", "draw", game.id)])
        else:
            lines.append("Когда создатель распределит подарки, вы получите личное сообщение.")
    else:
        lines.append(f"Раунд {game.round_no}. Набор закрыт.")
        rows.append([_button("🎁 Кому я дарю?", "mine", game.id)])
        if host:
            lines.append(f"Отправлено сообщений — {count - len(pending)} из {count}.")
            if pending:
                lines.append("⏳ Сообщение ещё не отправлено. Попросите участника открыть чат с ботом.")
                rows.append([_button("Повторить отправку", "retry", game.id, round_no=game.round_no)])
            if count > 2:
                rows.append([_button("🔄 Перераспределить подарки", "confirm", game.id, round_no=game.round_no)])
            else:
                lines.append("Вдвоём можно дарить только друг другу.")

    lines.extend(["", f"<b>Участники · {count}</b>"])
    start = page * PAGE_SIZE
    for i, player in enumerate(list(view.players.values())[start:start + PAGE_SIZE], start + 1):
        label = " (создатель)" if player.id == game.host_id else ""
        status = " ⏳" if host and player.id in pending else ""
        lines.append(f"{i}. {escape(_name(player)[:70])}{label}{status}")
    rows.extend(_page_buttons("open", game.id, page, count))
    rows.append([_button("Обновить", "open", game.id, page=page), _button("Мои игры", "menu")])
    await _send_or_edit(target, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), ack=ack)


async def join_santa(message: Message, session: AsyncSession, user_id: int, token: str) -> None:
    if message.chat.id != user_id:
        await message.answer(PRIVATE_ONLY)
        return
    try:
        game = await santa.join_game(session, user_id=user_id, token=token)
        await session.commit()
        view = await santa.get_game(session, user_id=user_id, game_id=game.id)
        await _show_game(message, view, user_id)
    except LifeHelperError as error:
        await _handle_service_error(message, error)


@router.message(Command("santa"))
async def cmd_santa(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.chat.id != message.from_user.id:
        await message.answer(PRIVATE_ONLY)
        return
    await state.clear()
    user_id = await _ensure_user(session, message.from_user)
    await _show_menu(message, session, user_id)


async def _send_gift(bot: Bot, user_id: int, text: str) -> None:
    try:
        await bot.send_message(chat_id=user_id, text=text)
    except TelegramRetryAfter as error:
        await asyncio.sleep(error.retry_after)
        await bot.send_message(chat_id=user_id, text=text)


async def _distribute(
    query: CallbackQuery, bot: Bot, session: AsyncSession, user_id: int, data: SantaAction
) -> None:
    # Keep sends from overlapping in the polling worker, including a retry
    # from another open menu while the first batch is still in flight.
    if data.game_id in _sending:
        raise ValidationError("Идёт отправка сообщений. Подождите немного.")
    _sending.add(data.game_id)
    try:
        if data.action == "draw":
            view = await santa.draw(session, user_id=user_id, game_id=data.game_id, expected_round=data.round_no)
        else:
            view = await santa.get_game(session, user_id=user_id, game_id=data.game_id, host_only=True)
            if view.game.round_no != data.round_no or not view.pending:
                raise ValidationError("Обновите игру. Для этого раунда нет сообщений для отправки.")

        # A Telegram error must never roll back an assignment someone already saw.
        await session.commit()
        await _answer_callback(query, "Отправляю личные сообщения…")
        for member in view.pending:
            try:
                await _send_gift(bot, member.user_id, _gift_text(view, member.user_id))
            except TelegramAPIError:
                continue
            member.notified = True
            await session.commit()
        await _show_game(query, view, user_id, ack=False)
    finally:
        _sending.discard(data.game_id)


@router.callback_query(F.data == "santa")
@router.callback_query(SantaAction.filter())
async def callback_santa(
    query: CallbackQuery, state: FSMContext, bot: Bot, session: AsyncSession, callback_data: SantaAction | None = None
) -> None:
    if query.message is None or query.message.chat.id != query.from_user.id:
        await _answer_callback(query, PRIVATE_ONLY, show_alert=True)
        return
    await state.clear()
    user_id = await _ensure_user(session, query.from_user)
    data = callback_data or SantaAction(action="menu")
    try:
        if data.action == "home":
            await _send_or_edit(query, WELCOME_TEXT, reply_markup=home_keyboard())
        elif data.action == "menu":
            await _show_menu(query, session, user_id, data.page)
        elif data.action == "new":
            game = await santa.create_game(session, host_id=user_id)
            view = await santa.get_game(session, user_id=user_id, game_id=game.id)
            await _show_game(query, view, user_id)
        elif data.action in {"draw", "retry"}:
            await _distribute(query, bot, session, user_id, data)
        elif data.action == "confirm":
            view = await santa.get_game(session, user_id=user_id, game_id=data.game_id, host_only=True)
            if not data.round_no or view.game.round_no != data.round_no:
                raise ValidationError("Кнопка устарела. Обновите игру.")
            await _send_or_edit(
                query,
                f"Перераспределить подарки в игре №{data.game_id}?\n"
                "Прежние результаты будут отменены. Все участники получат новые сообщения.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [_button("Да, перераспределить", "draw", data.game_id, round_no=data.round_no)],
                    [_button("Отмена", "open", data.game_id)],
                ]),
            )
        elif data.action == "mine":
            view = await santa.get_game(session, user_id=user_id, game_id=data.game_id)
            await _send_or_edit(
                query, _gift_text(view, user_id),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_button("К игре", "open", data.game_id)]]),
            )
        elif data.action == "open":
            view = await santa.get_game(session, user_id=user_id, game_id=data.game_id)
            await _show_game(query, view, user_id, page=data.page)
        else:
            raise ValidationError("Неизвестная кнопка.")
    except LifeHelperError as error:
        await _handle_service_error(query, error)
