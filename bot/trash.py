"""♻️ Корзина: удалённого клиента можно вернуть с тем же ключом и той же Happ-ссылкой.

Панель удаляет клиента насовсем, поэтому бот сохраняет его данные перед удалением.
В файле лежат ключи клиентов, поэтому читать его может только сам бот.
"""
import asyncio
import html
import json
import logging
import os
import time
from datetime import datetime

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.types import InlineKeyboardButton as B

from . import devices
from . import keyboards as K
from .config import STATE_DIR
from .handlers import edit, fmt_bytes, fmt_expiry, render_card
from .history import History
from .xui import XUI, XUIError

log = logging.getLogger(__name__)
router = Router()

TRASH_FILE = STATE_DIR / "trash.json"
KEEP_DAYS = 30

# Поля записи панели, которые /clients/add принимает под тем же именем
FIELDS = ("email", "subId", "password", "auth", "flow", "security", "privateKey", "publicKey", "preSharedKey",
          "secret", "adTag", "reverse", "wireguardDevices", "wgDeviceLimit", "keepAlive", "forwardedPorts",
          "limitIp", "limitHwid", "totalGB", "expiryTime", "tgId", "group", "comment",
          "reset", "resetDay", "resetWeekday", "resetMax", "trafficReset", "trafficResetDay")


def to_client(rec: dict) -> dict:
    """Запись из /clients/list -> клиент для /clients/add: ключ и подписка остаются прежними."""
    client = {k: rec[k] for k in FIELDS if rec.get(k)}
    client["enable"] = rec.get("enable", True)
    if rec.get("uuid"):
        client["id"] = rec["uuid"]
    if rec.get("createdAt"):
        client["created_at"] = rec["createdAt"]
    ips = rec.get("allowedIPs")
    if ips:  # в записи строка через запятую, на входе список
        client["allowedIPs"] = [x.strip() for x in ips.split(",") if x.strip()] if isinstance(ips, str) else ips
    return client


class Trash:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()  # двойное нажатие не должно вернуть или удалить дважды
        try:
            self.items: dict[str, dict] = json.loads(TRASH_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.items = {}
        except ValueError:  # не затираем: данные ещё можно достать вручную
            bad = TRASH_FILE.with_name(f"trash.bad-{int(time.time())}.json")
            TRASH_FILE.replace(bad)
            log.error("Файл корзины повреждён, сохранён как %s", bad)
            self.items = {}

    def _save(self, items: dict[str, dict]) -> None:
        """Сначала диск, потом память: при ошибке записи корзина остаётся прежней."""
        TRASH_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TRASH_FILE.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        tmp.replace(TRASH_FILE)
        self.items = items

    def purge(self) -> None:
        old = time.time() - KEEP_DAYS * 86400
        fresh = {k: v for k, v in self.items.items() if v["at"] > old}
        if len(fresh) != len(self.items):
            self._save(fresh)

    def get(self, key: str) -> dict:
        self.purge()
        if key not in self.items:
            raise XUIError("В корзине этого клиента уже нет")
        return self.items[key]

    def remove(self, key: str) -> None:
        self._save({k: v for k, v in self.items.items() if k != key})

    async def delete(self, xui: XUI, rid: int) -> tuple[str, dict]:
        """Сохранить клиента и удалить из панели. Не удалось сохранить — не удаляем."""
        async with self.lock:
            rec = await xui.client(rid)
            blocked = sum(bool(d.get("blocked")) for d in await devices.hwids(xui, rec["email"]))
            key = str(time.time_ns() // 1_000_000)
            self._save({**self.items, key: {"at": time.time(), "blocked": blocked, "client": rec}})
            try:
                await xui.delete_client(rec["email"])
            except XUIError:
                # Убираем запись, только если клиент точно остался в панели: ответ мог потеряться после удаления
                if any(c.get("id") == rid for c in await xui.clients()):
                    self.remove(key)
                raise
            return key, rec

    async def restore(self, xui: XUI, key: str) -> tuple[int, str]:
        """Вернуть клиента. Возвращает (новый id, пояснение)."""
        async with self.lock:
            item = self.get(key)
            rec = item["client"]
            email = rec["email"]
            if any(c.get("email") == email for c in await xui.clients()):
                raise XUIError(f"Клиент {email} уже есть в панели. Переименуй его и попробуй снова")
            have = {ib.get("id") for ib in await xui.inbounds()}
            inbounds = [i for i in rec.get("inboundIds") or [] if i in have]
            if not inbounds:
                raise XUIError("Инбаунд этого клиента удалён из панели, вернуть некуда")
            await xui.add_client(to_client(rec), inbounds, "↩️ Возвращён из корзины")
            log.info("Возвращён из корзины: %s", email)
            note = "✅ Клиент возвращён. Ключ и Happ-ссылка прежние"
            t = rec.get("traffic") or {}
            try:
                await xui.set_client_traffic(email, t.get("up", 0), t.get("down", 0))
            except Exception as e:  # клиент уже возвращён, это не повод показывать ошибку вместо карточки
                log.warning("Трафик %s не восстановлен: %s", email, e)
                note += "\n⚠️ Счётчик трафика не восстановился, считается с нуля"
            if len(inbounds) < len(rec["inboundIds"]):
                note += "\n⚠️ Часть инбаундов уже удалена, клиент возвращён в остальные"
            if item.get("blocked"):
                note += (f"\n⚠️ Было заблокировано устройств: {item['blocked']}. Панель забыла блокировку: "
                         "если они снова появятся в 📱 Устройства, заблокируй их ещё раз")
            self.remove(key)
            return next(c["id"] for c in await xui.clients() if c.get("email") == email), note


def key_of(data: str) -> str:
    return data.split(":", 1)[1]


@router.callback_query(F.data == "tr")
async def show(cb: CallbackQuery, trash: Trash) -> None:
    trash.purge()
    rows = [[B(text=f"👤 {v['client']['email']} · {datetime.fromtimestamp(v['at']):%d.%m.%Y}"[:60],
               callback_data=f"tr:{k}")] for k, v in sorted(trash.items.items(), reverse=True)[:50]]
    text = (f"♻️ <b>Корзина</b>\nУдалённые через бота хранятся {KEEP_DAYS} дней. Нажми, чтобы вернуть."
            if rows else "♻️ Корзина пуста")
    await edit(cb, text, K.kb(*rows, K.back("more")))


@router.callback_query(F.data.startswith("tr:"))
async def show_one(cb: CallbackQuery, trash: Trash) -> None:
    key = key_of(cb.data)
    item = trash.get(key)
    c, t = item["client"], item["client"].get("traffic") or {}
    total = c.get("totalGB", 0)
    left = max(0, int(KEEP_DAYS - (time.time() - item["at"]) / 86400))
    await edit(cb, f"♻️ <b>{html.escape(c['email'])}</b>\n"
                   f"Удалён: {datetime.fromtimestamp(item['at']):%d.%m.%Y} · хранится ещё {left} дн.\n"
                   f"Трафик: {fmt_bytes(t.get('up', 0) + t.get('down', 0))} / {fmt_bytes(total) if total else '♾'}\n"
                   f"Срок: {fmt_expiry(c.get('expiryTime', 0))}",
               K.kb([B(text="↩️ Вернуть", callback_data=f"tr!:{key}")],
                    [B(text="🗑 Удалить навсегда", callback_data=f"trx?:{key}")], K.back("tr")))


@router.callback_query(F.data.startswith("tr!:"))
async def restore(cb: CallbackQuery, xui: XUI, trash: Trash) -> None:
    rid, note = await trash.restore(xui, key_of(cb.data))
    await render_card(cb, xui, rid, note)


@router.callback_query(F.data.startswith("trx?:"))
async def forget_ask(cb: CallbackQuery, trash: Trash) -> None:
    key = key_of(cb.data)
    await edit(cb, f"🗑 Удалить <b>{html.escape(trash.get(key)['client']['email'])}</b> навсегда?\n"
                   "Вернуть его потом будет нельзя.", K.confirm("trx", key, cancel_to=f"tr:{key}"))


@router.callback_query(F.data.startswith("trx!:"))
async def forget(cb: CallbackQuery, trash: Trash, history: History) -> None:
    async with trash.lock:
        email = trash.get(key_of(cb.data))["client"]["email"]
        trash.remove(key_of(cb.data))
    history.add("🗑 Удалён из корзины навсегда", email)
    await show(cb, trash)


# ---------- удаление клиента ----------

@router.callback_query(F.data.startswith("del?:"))
async def delete_ask(cb: CallbackQuery, xui: XUI) -> None:
    rid = int(key_of(cb.data))
    c = await xui.client(rid)
    await edit(cb, f"🗑 Удалить <b>{html.escape(c['email'])}</b>?\n"
                   f"VPN у клиента перестанет работать. {KEEP_DAYS} дней его можно вернуть из ♻️ Корзины.",
               K.confirm("del", str(rid), cancel_to=f"c:{rid}"))


@router.callback_query(F.data.startswith("del!:"))
async def delete_do(cb: CallbackQuery, xui: XUI, trash: Trash) -> None:
    key, c = await trash.delete(xui, int(key_of(cb.data)))
    log.info("Удалён клиент %s", c["email"])
    await edit(cb, f"🗑 Клиент <b>{html.escape(c['email'])}</b> удалён и лежит в корзине {KEEP_DAYS} дней",
               K.kb([B(text="↩️ Вернуть", callback_data=f"tr!:{key}")],
                    K.back("clients", "📋 К клиентам"), K.back("menu", "🏠 Меню")))
