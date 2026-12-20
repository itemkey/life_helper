from __future__ import annotations

import re
from copy import deepcopy

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import AnswerCallbackQuery, GetMe, SendMessage
from aiogram.types import Update, User

from app.db.session import build_session_factory
from app.tgbot import handlers, santa
from app.tgbot.middleware import DbSessionMiddleware


class RecordingBot(Bot):
    """Run real aiogram routes and database middleware without contacting Telegram."""

    def __init__(self, engine):
        super().__init__(token="123456:fake")
        self.dispatcher = Dispatcher()
        self.dispatcher.update.middleware(DbSessionMiddleware(build_session_factory(engine)))
        self.dispatcher.include_routers(deepcopy(santa.router), deepcopy(handlers.router))
        self.calls = []
        self.blocked = set()

    async def __call__(self, method, **kwargs):
        if isinstance(method, GetMe):
            return User(id=self.id, is_bot=True, first_name="Bot", username="helper_bot")
        self.calls.append(method)
        if isinstance(method, SendMessage) and method.chat_id in self.blocked:
            raise TelegramForbiddenError(method=method, message="Bot blocked")
        return True

    async def interact(self, uid, value, *, chat_id=None):
        self.calls.clear()
        user = {"id": uid, "is_bot": False, "first_name": "Аня <&>"}
        if uid != 3:
            user["username"] = f"player_{uid}"
        chat = {"id": chat_id or uid, "type": "group" if chat_id else "private"}
        message = {"message_id": 10, "date": 1234567890, "chat": chat, "from": user}
        if value.startswith("/"):
            update = Update(update_id=1, message={**message, "text": value})
        else:
            update = Update(update_id=1, callback_query={
                "id": "test", "from": user, "message": message, "chat_instance": "123", "data": value,
            })
        await self.dispatcher.feed_update(self, update)
        return self.calls[-1]

    def gifts(self):
        return [call for call in self.calls if isinstance(call, SendMessage) and "Вы дарите подарок" in call.text]


def _buttons(message):
    return {b.text: b.callback_data for row in message.reply_markup.inline_keyboard for b in row}


async def test_real_routes_create_join_distribute_retry_and_redraw(session):
    async with RecordingBot(session.bind) as bot:
        home = await bot.interact(1, "/start")
        menu = await bot.interact(1, _buttons(home)["🎅 Тайный Санта"])
        card = await bot.interact(1, _buttons(menu)["Создать Тайного Санту"])
        payload = re.search(r"https://t.me/helper_bot\?start=(santa_[\w-]+)", card.text).group(1)
        draw = _buttons(card)["🎁 Распределить подарки"]
        refresh = _buttons(card)["Обновить"]
        assert "два участника" in (await bot.interact(1, draw)).text
        assert "личном чате" in (await bot.interact(2, f"/start {payload}", chat_id=-5)).text
        assert "недействительна" in (await bot.interact(2, "/start santa_missing")).text
        for uid in (2, 2, 3):
            joined = await bot.interact(uid, f"/start {payload}")
            assert "Вы в игре" in joined.text and payload not in joined.text
            assert draw not in _buttons(joined).values()
        refreshed = await bot.interact(1, refresh)
        assert "Участники · 3" in refreshed.text
        assert "Аня &lt;&amp;&gt;" in refreshed.text
        denied = await bot.interact(2, draw)
        assert isinstance(denied, AnswerCallbackQuery) and denied.show_alert and not bot.gifts()

        bot.blocked.add(2)
        done = await bot.interact(1, draw)
        gifts = {call.chat_id: call.text for call in bot.gifts()}
        assert len(bot.gifts()) == 3 and set(gifts) == {1, 2, 3}
        assert "2 из 3" in done.text and "Вы дарите подарок" not in done.text
        assert payload not in done.text
        for uid, name in [(1, "@player_1"), (2, "@player_2"), (3, 'href="tg://user?id=3"')]:
            assert name not in gifts[uid]
            assert sum(name in text for text in gifts.values()) == 1
        bot.blocked.clear()
        retry = _buttons(done)["Повторить отправку"]
        sent = await bot.interact(1, retry)
        assert [(call.chat_id, call.text) for call in bot.gifts()] == [(2, gifts[2])]
        assert "3 из 3" in sent.text and retry not in _buttons(sent).values()
        assert "закрыт" in (await bot.interact(4, f"/start {payload}")).text
        assert "уже прошла" in (await bot.interact(1, draw)).text and not bot.gifts()

        redraw = _buttons(sent)["🔄 Перераспределить подарки"]
        assert "только создатель" in (await bot.interact(2, redraw)).text
        confirmation = await bot.interact(1, redraw)
        assert not bot.gifts()
        await bot.interact(1, _buttons(confirmation)["Отмена"])
        assert not bot.gifts()
        confirmation = await bot.interact(1, redraw)
        apply = _buttons(confirmation)["Да, перераспределить"]
        final = await bot.interact(1, apply)
        updated = {call.chat_id: call.text for call in bot.gifts()}
        assert set(updated) == set(gifts)
        assert "Раунд 2" in final.text
        for uid, text in updated.items():
            assert "Предыдущий результат отменён" in text
            assert text.split("🎁")[-1] != gifts[uid].split("🎁")[-1]
        assert "уже прошла" in (await bot.interact(1, apply)).text and not bot.gifts()
        assert "нет сообщений" in (await bot.interact(1, retry)).text and not bot.gifts()

        games = await bot.interact(2, "/santa")
        opened = await bot.interact(2, _buttons(games)["№1 · @player_1 · раунд 2"])
        assert "🔄 Перераспределить подарки" not in _buttons(opened)
        mine = _buttons(opened)["🎁 Кому я дарю?"]
        assert (await bot.interact(2, mine)).text == updated[2]
        assert "не участвуете" in (await bot.interact(4, mine)).text
        assert "личном чате" in (await bot.interact(2, mine, chat_id=-5)).text
