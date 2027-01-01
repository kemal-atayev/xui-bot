"""📜 История: кто и когда создал, изменил, удалил или вернул клиента.

Записи делает XUI при каждом изменении в панели, поэтому новые функции бота попадают сюда сами.
Ключи (UUID, ссылки) в историю не пишем. Изменения, сделанные в самой панели, бот не видит.
"""
import html
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.types import InlineKeyboardButton as B

from . import keyboards as K
from .auth import ACTOR
from .config import STATE_DIR
from .handlers import clip, edit, fmt_bytes
from .limits import DAY_MS
from .monitor import Monitor
from .xui import XUI

log = logging.getLogger(__name__)
router = Router()

FILE = STATE_DIR / "history.jsonl"
MAX = 2000      # столько последних действий храним
PAGE = 10


def _term(ms: int) -> str:
    if not ms:
        return "♾"
    if ms < 0:
        return f"{abs(ms) // DAY_MS} дн. с первого подключения"
    return datetime.fromtimestamp(ms / 1000).strftime("%d.%m.%Y")


def changes(old: dict, new: dict) -> list[str]:
    """Что поменялось, словами: «⏳ Срок: 01.02.2027 → 03.03.2027»."""
    out = []

    def changed(key: str) -> bool:
        return key in new and (old.get(key) or 0) != (new[key] or 0)

    if changed("expiryTime"):
        a, b = old.get("expiryTime") or 0, new["expiryTime"] or 0
        same_kind = (a > 0) == (b > 0) and a and b
        name = "⏳ Срок" if not same_kind else "⏳ Продлён" if abs(b) > abs(a) else "⏳ Срок сокращён"
        out.append(f"{name}: {_term(a)} → {_term(b)}")
    if changed("totalGB"):
        a, b = (fmt_bytes(x) if x else "♾" for x in (old.get("totalGB"), new["totalGB"]))
        out.append(f"📦 Трафик: {a} → {b}")
    if changed("limitHwid"):
        out.append(f"📱 Лимит телефонов: {old.get('limitHwid') or '♾'} → {new['limitHwid'] or '♾'}")
    if "enable" in new and bool(old.get("enable", True)) != bool(new["enable"]):
        out.append("▶️ Включён" if new["enable"] else "⏸ Выключен")
    if "email" in new and old.get("email") != new["email"]:
        out.append(f"✏️ Переименован: {old.get('email')} → {new['email']}")
    if "comment" in new and (old.get("comment") or "") != (new["comment"] or ""):
        out.append("📝 Заметка изменена" if new["comment"] else "📝 Заметка стёрта")
    if "id" in new and old.get("uuid") != new["id"]:
        out.append("🔄 Сменён ключ (UUID)")
    return out


class History:
    def __init__(self) -> None:
        self.items: list[dict] = []
        try:
            lines = FILE.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        for line in lines:
            try:
                self.items.append(json.loads(line))
            except ValueError:  # недописанная строка после сбоя не должна мешать остальным
                log.warning("Пропущена повреждённая строка истории")
        if len(lines) > MAX:
            self.items = self.items[-MAX:]
            tmp = FILE.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in self.items), encoding="utf-8")
            tmp.replace(FILE)

    def add(self, text: str, email: str = "", old: str = "") -> None:
        """old — прежнее имя при переименовании. Ошибка записи не должна мешать самому действию."""
        item = {"at": time.time(), "who": ACTOR.get(), "email": email, "text": text}
        if old:
            item["old"] = old
        self.items = [*self.items, item][-MAX:]
        try:
            FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("История не записана: %s", e)

    def updated(self, old: dict, new: dict) -> None:
        name = new.get("email") or old.get("email", "")
        for text in changes(old, new):
            renamed = text.startswith("✏️")
            self.add(text, name, old["email"] if renamed else "")

    def of(self, email: str | None = None) -> list[dict]:
        """Новые сверху. Для одного клиента — вместе с записями под прежними именами."""
        out = []
        for x in reversed(self.items):
            if email is not None:
                if x["email"] != email:
                    continue
                email = x.get("old") or email
            out.append(x)
        return out


def page(items: list[dict], n: int, tz: int, title: str, prefix: str, back: list[B], names: bool) -> tuple:
    pages = max(1, -(-len(items) // PAGE))
    n = min(max(0, n), pages - 1)
    blocks = []
    for x in items[n * PAGE:(n + 1) * PAGE]:
        at = datetime.fromtimestamp(x["at"], timezone.utc) + timedelta(hours=tz)
        who = f"👤 <b>{html.escape(x['email'])}</b>\n" if names and x["email"] else ""
        blocks.append(f"<b>{at:%d.%m.%Y %H:%M}</b> · {html.escape(x['who'])}\n{who}{html.escape(x['text'])}")
    nav = []
    if n > 0:
        nav.append(B(text="⬅️ Новее", callback_data=f"{prefix}:{n - 1}"))
    if n < pages - 1:
        nav.append(B(text="Старее ➡️", callback_data=f"{prefix}:{n + 1}"))
    text = f"{title}\n\n" + ("\n\n".join(blocks) or "Пока пусто: записываются действия, сделанные через бота")
    return clip(text), K.kb(*([nav] if nav else []), back)


@router.callback_query(F.data.startswith("hist:"))
async def show_all(cb: CallbackQuery, history: History, monitor: Monitor) -> None:
    await edit(cb, *page(history.of(), int(cb.data.split(":")[1]), monitor.conf["tz"],
                         "📜 <b>История действий</b>", "hist", K.back(), True))


@router.callback_query(F.data.startswith("histc:"))
async def show_client(cb: CallbackQuery, xui: XUI, history: History, monitor: Monitor) -> None:
    _, rid, n = cb.data.split(":")
    email = (await xui.client(int(rid)))["email"]
    await edit(cb, *page(history.of(email), int(n), monitor.conf["tz"],
                         f"📜 <b>История: {html.escape(email)}</b>", f"histc:{rid}", K.back(f"c:{rid}"), False))
