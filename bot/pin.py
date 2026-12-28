"""🔒 PIN-код: смотреть можно свободно, а создавать и менять — только после ввода PIN.

Защищает, если телефон с открытым Telegram попал в чужие руки. PIN вводится кнопками,
чтобы цифры не оставались в переписке. На диске лежит только хеш с солью.

Правило «закрыто всё, что не разрешено»: новая кнопка потребует PIN сама, пока её не добавят в VIEW.
Забытый PIN сбрасывается только на сервере: удалить pin.json (см. README).
"""
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.types import InlineKeyboardButton as B

from . import keyboards as K
from .config import STATE_DIR

log = logging.getLogger(__name__)

PIN_FILE = STATE_DIR / "pin.json"
LENGTH = 4
IDLE = 600          # PIN снова нужен через 10 минут без изменений
MAX_FAILS = 5       # столько ошибок подряд —
LOCK = 900          # — и пауза 15 минут

# Кнопки, которые только показывают
VIEW = {"menu", "online", "clients", "status", "ipcheck", "nc:cancel",
        "al", "al:set", "al:noop", "al:cc", "al:sum", "al:reach"}
VIEW_PREFIX = ("c:", "dev:", "hw:")
FREE_COMMANDS = {"/start", "/cancel"}

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


class PinStore:
    """Хеш PIN и счётчик ошибок. Счётчик на диске, чтобы перезапуск бота его не обнулял."""

    def __init__(self) -> None:
        try:
            self.s = json.loads(PIN_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.s = {}
        # Повреждённый файл — ошибка запуска: молча снять защиту нельзя

    def _save(self) -> None:
        PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PIN_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s), encoding="utf-8")
        tmp.replace(PIN_FILE)

    @staticmethod
    def _hash(pin: str, salt: str) -> str:
        return hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()

    @property
    def is_set(self) -> bool:
        return bool(self.s.get("hash"))

    def set(self, pin: str) -> None:
        salt = secrets.token_hex(16)
        self.s = {"salt": salt, "hash": self._hash(pin, salt), "fails": {}}
        self._save()

    def wait(self, uid: int) -> int:
        """Сколько секунд ещё ждать после серии ошибок."""
        return max(0, int(self.s.get("fails", {}).get(str(uid), {}).get("until", 0) - time.time()))

    def check(self, uid: int, pin: str) -> bool:
        fails = self.s.setdefault("fails", {})
        if hmac.compare_digest(self._hash(pin, self.s["salt"]), self.s["hash"]):
            if fails.pop(str(uid), None):
                self._save()
            return True
        f = fails.setdefault(str(uid), {"n": 0, "until": 0})
        f["n"] += 1
        if f["n"] >= MAX_FAILS:
            f.update(n=0, until=time.time() + LOCK)
        self._save()
        return False


@dataclass
class Entry:
    """Незаконченный ввод PIN одного админа."""
    step: str                       # check — ввод; old — старый при смене; new, repeat — новый дважды
    title: str = ""
    buf: str = ""
    first: str = ""
    resume: tuple[Handler, TelegramObject, dict] | None = None  # что сделать после верного PIN
    pad: Message | None = None


def _needs_pin(event: TelegramObject, data: dict[str, Any]) -> bool:
    if isinstance(event, CallbackQuery):
        d = event.data or ""
        return not (d in VIEW or d.startswith(VIEW_PREFIX))
    if isinstance(event, Message):  # текст меняет что-то, только если бот его ждёт
        return data.get("raw_state") is not None and (event.text or "").strip() not in FREE_COMMANDS
    return True


class PinGuard(BaseMiddleware):
    def __init__(self) -> None:
        self.store = PinStore()
        self.last: dict[int, float] = {}     # админ -> время последнего изменения
        self.entries: dict[int, Entry] = {}

    def unlocked(self, uid: int) -> bool:
        return self.store.is_set and time.monotonic() - self.last.get(uid, float("-inf")) < IDLE

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        uid = data["event_from_user"].id
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("pin:"):
            return await self.on_button(uid, event)
        if not _needs_pin(event, data):
            return await handler(event, data)
        if self.unlocked(uid):
            self.last[uid] = time.monotonic()
            return await handler(event, data)
        if self.store.is_set:
            entry = Entry("check", "🔒 Введи PIN-код, чтобы продолжить")
        else:
            entry = Entry("new", "🔑 Сначала придумай PIN-код.\nБез него нельзя будет ничего создать или изменить")
        entry.resume = (handler, event, data)
        await self.ask(uid, event, entry)

    # ---------- клавиатура ----------

    @staticmethod
    def _pad(entry: Entry, note: str = "") -> tuple[str, Any]:
        dots = " ".join("●" * len(entry.buf) + "○" * (LENGTH - len(entry.buf)))
        text = (f"{note}\n\n" if note else "") + f"{entry.title}\n\n<b>{dots}</b>"
        digits = [B(text=str(n), callback_data=f"pin:d:{n}") for n in range(1, 10)]
        return text, K.kb(*K.grid(digits, 3),
                          [B(text="❌ Отмена", callback_data="pin:x"),
                           B(text="0", callback_data="pin:d:0"),
                           B(text="⌫", callback_data="pin:back")])

    @staticmethod
    async def _edit(msg: Message, text: str, markup=None) -> None:
        try:
            await msg.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                raise

    @staticmethod
    async def _delete(msg: Message | None) -> None:
        if msg:
            try:
                await msg.delete()
            except TelegramBadRequest:
                pass

    async def ask(self, uid: int, event: CallbackQuery | Message, entry: Entry) -> None:
        """Клавиатура приходит новым сообщением: исходное (карточка, тревога) остаётся как было."""
        old = self.entries.pop(uid, None)
        cb = isinstance(event, CallbackQuery)
        wait = self.store.wait(uid) if entry.step in ("check", "old") else 0
        if wait:
            text = f"⛔ Слишком много ошибок. Попробуй через {wait // 60 + 1} мин."
            await (event.answer(text, show_alert=True) if cb else event.answer(text))
        else:
            self.entries[uid] = entry
            if cb:
                await event.answer()
            text, markup = self._pad(entry)
            entry.pad = await (event.message if cb else event).answer(text, reply_markup=markup)
        if old:
            await self._delete(old.pad)

    # ---------- нажатия ----------

    async def on_button(self, uid: int, cb: CallbackQuery) -> None:
        cmd = cb.data[len("pin:"):]
        if cmd == "menu":
            await self.menu(uid, cb)
        elif cmd == "lock":
            self.last.pop(uid, None)
            await self.menu(uid, cb)
        elif cmd == "set":
            step = "old" if self.store.is_set else "new"
            await self.ask(uid, cb, Entry(step, "🔑 Введи текущий PIN-код" if step == "old"
                                          else "🔑 Придумай PIN-код"))
        else:
            await self.on_pad(uid, cb, cmd)

    async def menu(self, uid: int, cb: CallbackQuery) -> None:
        if not self.store.is_set:
            status, rows = "не задан", [[B(text="🔑 Придумать PIN", callback_data="pin:set")]]
        else:
            rows = [[B(text="🔑 Сменить PIN", callback_data="pin:set")]]
            status = "🔒 изменения закрыты"
            if self.unlocked(uid):
                status = "🔓 введён, изменения открыты"
                rows.insert(0, [B(text="🔒 Закрыть сейчас", callback_data="pin:lock")])
        await self._edit(cb.message,
                         f"🔒 <b>PIN-код</b>: {status}\n\n"
                         "Смотреть клиентов и статус можно без PIN. Чтобы создать, изменить, удалить "
                         f"или получить Happ-ссылку, нужен PIN. Через {IDLE // 60} минут без изменений "
                         "бот спросит его снова.", K.kb(*rows, K.back()))
        await cb.answer()

    async def on_pad(self, uid: int, cb: CallbackQuery, cmd: str) -> None:
        entry = self.entries.get(uid)
        # Старая клавиатура (бот перезапускался или открыта новая) ничего вводить не должна
        if entry is None or entry.pad is None or entry.pad.message_id != cb.message.message_id:
            await cb.answer("Ввод устарел — нажми нужную кнопку ещё раз", show_alert=True)
            await self._delete(cb.message)
            return
        if cmd == "x":
            del self.entries[uid]
            await cb.answer("Отменено")
            await self._delete(cb.message)
            return
        if cmd == "back":
            entry.buf = entry.buf[:-1]
        elif cmd.startswith("d:") and cmd[2:] in set("0123456789"):
            entry.buf += cmd[2:]
        note = ""
        if len(entry.buf) == LENGTH:
            pin, entry.buf = entry.buf, ""
            note = self.accept(uid, entry, pin)
            if uid not in self.entries:  # ввод закончен
                await self.finish(entry, cb, note)
                return
        await self._edit(cb.message, *self._pad(entry, note))
        await cb.answer()

    def accept(self, uid: int, entry: Entry, pin: str) -> str:
        """Без await: параллельные нажатия не должны обойти счётчик ошибок. Возвращает текст-пояснение."""
        if entry.step in ("check", "old"):
            if not self.store.wait(uid) and self.store.check(uid, pin):
                if entry.step == "check":
                    self.last[uid] = time.monotonic()
                    del self.entries[uid]
                else:
                    entry.step, entry.title = "new", "🔑 Придумай новый PIN-код"
                return ""
            log.warning("Неверный PIN: id=%s", uid)
            if self.store.wait(uid):
                del self.entries[uid]
                entry.resume = None
                return f"⛔ Слишком много ошибок. Попробуй через {LOCK // 60} мин."
            return "❌ Неверный PIN"
        if entry.step == "new":
            entry.step, entry.first, entry.title = "repeat", pin, "🔑 Повтори PIN-код"
            return ""
        if pin != entry.first:
            entry.step, entry.first, entry.title = "new", "", "🔑 Придумай PIN-код"
            return "❌ PIN не совпал, начни заново"
        self.store.set(pin)
        self.last = {uid: time.monotonic()}  # у остальных админов старый PIN больше не действует
        del self.entries[uid]
        log.info("PIN задан: id=%s", uid)
        return "✅ PIN-код сохранён"

    async def finish(self, entry: Entry, cb: CallbackQuery, note: str) -> None:
        if entry.resume is None:
            await self._edit(cb.message, note, K.kb(K.back("menu", "🏠 Меню")))
            await cb.answer()
            return
        await self._delete(cb.message)
        handler, event, data = entry.resume
        if isinstance(event, CallbackQuery):
            # Исходное нажатие могло устареть, Telegram примет ответ только на свежее
            event = event.model_copy(update={"id": cb.id})
        else:
            await cb.answer()
        await handler(event, data)
