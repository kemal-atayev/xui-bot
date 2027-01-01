"""Доступ только по Telegram ID и только в личке. Чужим бот не отвечает, а админам пишет, кто заходил.

Скрыть бота от поиска по username или запретить нажать «Start» Telegram не даёт,
поэтому закрыто всё, что после этого: чужой не увидит ни меню, ни ответа.
"""
import asyncio
import html
import logging
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.types import CallbackQuery, Chat, ChatMemberUpdated, Message, TelegramObject, User

log = logging.getLogger(__name__)

ACTOR: ContextVar[str] = ContextVar("actor", default="бот")  # кто нажал кнопку — для 📜 истории

REPEAT = 3600       # об одном и том же человеке — не чаще раза в час
MAX_PER_HOUR = 20   # всего уведомлений в час: толпа ботов не должна завалить чат

Notify = Callable[[str], Awaitable[None]]


def describe(user: User) -> str:
    username = f"@{html.escape(user.username)}" if user.username else "нет"
    lines = [f'👤 <a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>',
             f"Username: {username}",
             f"ID: <code>{user.id}</code>"]
    if user.language_code:
        lines.append(f"Язык Telegram: {html.escape(user.language_code)}")
    return "\n".join(lines)


def _action(event: TelegramObject) -> str:
    if isinstance(event, CallbackQuery):
        return "нажал(а) кнопку"
    if isinstance(event, Message):
        text = event.text or event.caption
        return f"написал(а): <code>{html.escape(text[:200])}</code>" if text else "прислал(а) файл или медиа"
    return "обратился(ась) к боту"


class Intruders:
    """Сообщает админам о чужих. Отправка в фоне: чужой не должен тормозить бота."""

    def __init__(self, notify: Notify):
        self.notify = notify
        self.seen: dict[int, float] = {}    # чужой -> когда о нём сообщили
        self.tasks: set[asyncio.Task] = set()

    def report(self, user: User, action: str) -> None:
        now = time.monotonic()
        self.seen = {uid: t for uid, t in self.seen.items() if now - t < REPEAT}
        if user.id in self.seen or len(self.seen) >= MAX_PER_HOUR:
            return
        self.seen[user.id] = now
        task = asyncio.create_task(self.notify(
            f"🚷 <b>Чужой зашёл в бота</b>\n\n{describe(user)}\n\nЧто сделал(а): {action}\n\n⛔ Доступ закрыт"))
        self.tasks.add(task)  # иначе сборщик мусора может убить задачу
        task.add_done_callback(self.tasks.discard)


class AdminOnly(BaseMiddleware):
    def __init__(self, admin_ids: frozenset[int], intruders: Intruders):
        self.admin_ids = admin_ids
        self.intruders = intruders

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None or user.id not in self.admin_ids:
            log.warning(
                "Чужой доступ: id=%s username=%s",
                getattr(user, "id", None),
                getattr(user, "username", None),
            )
            if user:
                self.intruders.report(user, _action(event))
            if isinstance(event, CallbackQuery):
                await event.answer()
            return None  # молчим
        chat: Chat | None = data.get("event_chat")
        if chat and chat.type != "private":
            return None  # в группе ответ админу увидели бы все
        ACTOR.set(f"@{user.username}" if user.username else user.full_name)
        return await handler(event, data)


router = Router()


@router.my_chat_member(F.chat.type != "private", F.new_chat_member.status.in_({"member", "administrator", "restricted"}))
async def added_to_chat(event: ChatMemberUpdated, bot: Bot, intruders: Intruders, admin_ids: frozenset[int]) -> None:
    """Бота добавили в группу или канал — сразу выходим, кто бы ни добавил."""
    log.warning("Бота добавили в чат %s: id=%s", event.chat.id, event.from_user.id)
    if event.from_user.id not in admin_ids:
        intruders.report(event.from_user, f"добавил(а) бота в «{html.escape(event.chat.title or '')}», бот вышел")
    await bot.leave_chat(event.chat.id)
