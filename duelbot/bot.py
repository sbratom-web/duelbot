#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Игровой бот дуэлей для групп Telegram (и админка в ЛС).
python-telegram-bot v20+ (async). Оптимизирован для Termux.

Игры:
- 🎲 Кубик (2 броска каждому, сумма, ничья -> переброс)
- 🎯 Дартс (2 броска каждому, сумма, ничья -> переброс)
- ✊✌️✋ РПС (кнопками, ничья отменяет дуэль без оплаты)

После игры: settlement с кнопками ✅ ОПЛАТИЛ / 🚫 НЕ ОПЛАТИЛ.
Если за 3 минуты не нажать — считается оплачено и settlement удаляется.

Везде, где фигурируют игроки, используется mention_html (HTML).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.helpers import mention_html
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# =========================
# Константы / файлы
# =========================

OWNER_ADMIN_ID = 6415264596  # Ты всегда админ (вшито в код)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATE_PATH = DATA_DIR / "state.json"
LOCK_PATH = BASE_DIR / "bot.lock"
LOG_PATH = BASE_DIR / "bot.log"

STATE_VERSION = 1
ERRORS_KEEP = 50
MAX_TIE_ROUNDS = 20  # защита от бесконечных ничьих


# =========================
# Логирование
# =========================

logger = logging.getLogger("duelbot")


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    logger.setLevel(logging.INFO)
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    stream_handler.setLevel(logging.INFO)

    logger.handlers.clear()
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)


# =========================
# Termux: lock-файл
# =========================

def acquire_lock_or_exit() -> None:
    """
    Простой lock-файл от двойного запуска.
    Если lock есть и PID жив — выходим.
    Если lock "битый" — удаляем и продолжаем.
    """
    if LOCK_PATH.exists():
        try:
            pid = int((LOCK_PATH.read_text(encoding="utf-8") or "").strip() or "0")
        except Exception:
            pid = 0

        if pid > 0:
            try:
                os.kill(pid, 0)
                print("❗ Бот уже запущен (lock). Завершаю.")
                sys.exit(1)
            except OSError:
                # stale lock
                try:
                    LOCK_PATH.unlink()
                except Exception:
                    pass
        else:
            try:
                LOCK_PATH.unlink()
            except Exception:
                pass

    LOCK_PATH.write_text(str(os.getpid()), encoding="utf-8")


def release_lock() -> None:
    try:
        if LOCK_PATH.exists():
            LOCK_PATH.unlink()
    except Exception:
        pass


# =========================
# Утилиты
# =========================

def now_ts() -> int:
    return int(time.time())


def is_group_chat(chat_type: str) -> bool:
    return chat_type in (ChatType.GROUP, ChatType.SUPERGROUP)


def display_name(user) -> str:
    # Требование: username -> @username, иначе first_name
    if getattr(user, "username", None):
        return f"@{user.username}"
    return user.first_name or "Игрок"


def umention(user) -> str:
    return mention_html(user.id, display_name(user))


async def safe_delete(bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (BadRequest, Forbidden):
        return


async def safe_edit_kb(bot, chat_id: int, message_id: int, markup: Optional[InlineKeyboardMarkup]) -> None:
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except (BadRequest, Forbidden):
        return


async def safe_edit_text(query, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        await query.edit_message_text(text=text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    except (BadRequest, Forbidden):
        return


async def safe_answer(query, text: str = "✅", alert: bool = False) -> None:
    try:
        await query.answer(text=text, show_alert=alert)
    except (BadRequest, Forbidden):
        return


def clamp_int(v: int, mn: int, mx: int) -> int:
    return max(mn, min(mx, v))

# Перевод типов ошибок (чтобы не светить английские названия классов)
ERR_TYPE_RU: Dict[str, str] = {
    "NetworkError": "Сеть",
    "TimedOut": "Таймаут",
    "RetryAfter": "Лимит",
    "BadRequest": "Запрос",
    "Forbidden": "Доступ",
    "TelegramError": "Телеграм",
}


def ru_err_type(name: Optional[str]) -> str:
    if not name:
        return "Сбой"
    return ERR_TYPE_RU.get(name, "Сбой")



# =========================
# Дефолтные настройки чата
# =========================

DEFAULT_CHAT_CONFIG: Dict[str, Any] = {
    # игры
    "games": {"dice": True, "darts": True, "rps": True},
    # ставки
    "min_bet": 1,
    "max_bet": 100,
    # тайминги
    "duel_open_sec": 180,      # 3 мин на принятие
    "settle_open_sec": 180,    # 3 мин на оплату
    "rps_choice_sec": 180,     # 3 мин на выбор в РПС
    "result_delay_sec": 2,     # 1–2 сек по ТЗ (по умолчанию 2)
    # автоудаление UI (меню/админка)
    "auto_delete_enabled": True,
    "ui_delete_sec": 180,
    "ui_kb_remove_sec": 120,
    # settlement: удалить/кнопки
    "settle_delete_sec": 180,
    "settle_kb_remove_sec": 180,
    # сообщение "СКАМЕР"
    "scam_msg_delete_sec": 300,
}

DEFAULT_RESET_POLICY: Dict[str, bool] = {
    "clear_duels": True,
    "clear_settlements": True,
    "clear_stats": False,
    "clear_banned": False,
    "clear_scammers": False,
    "clear_admins": False,
    "clear_settings": False,
}

CFG_LABELS: Dict[str, str] = {
    "auto_delete_enabled": "Автоуд",
    "ui_delete_sec": "Меню удалить",
    "ui_kb_remove_sec": "Меню кнопки",
    "duel_open_sec": "Дуэль ждать",
    "rps_choice_sec": "РПС ждать",
    "settle_open_sec": "Оплата ждать",
    "settle_delete_sec": "Оплата удалить",
    "settle_kb_remove_sec": "Оплата кнопки",
    "scam_msg_delete_sec": "Скам msg",
    "result_delay_sec": "Задержка",
}


# =========================
# Хранилище state.json
# =========================

class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.data: Dict[str, Any] = {
            "version": STATE_VERSION,
            "created_at": now_ts(),
            "chats": {},   # chat_id(str) -> state
            "errors": [],  # список последних ошибок
        }
        self._lock = asyncio.Lock()
        self._dirty = False
        self._flush_task: Optional[asyncio.Task] = None

    def load_sync(self) -> None:
        """Синхронная загрузка на старте. При перезапуске очищаем активные дуэли/settlement."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.save_sync()
            return

        try:
            raw = self.path.read_text(encoding="utf-8")
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("state.json не dict")
            self.data = obj
            self.data.setdefault("chats", {})
            self.data.setdefault("errors", [])

            # дефолты + очистка активного
            for _, chat_state in (self.data.get("chats") or {}).items():
                self._apply_defaults(chat_state)
                chat_state["duels"] = {}
                chat_state["settlements"] = {}

            self.save_sync()

        except Exception as e:
            # backup
            backup = self.path.with_suffix(f".broken.{now_ts()}.json")
            try:
                self.path.replace(backup)
            except Exception:
                pass
            logger.exception("Не удалось прочитать state.json, создаю новый. Причина: %s", e)
            self.data = {
                "version": STATE_VERSION,
                "created_at": now_ts(),
                "chats": {},
                "errors": [],
            }
            self.save_sync()

    def save_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    async def save(self) -> None:
        async with self._lock:
            self._dirty = False
            self.save_sync()

    def mark_dirty(self) -> None:
        self._dirty = True
        if self._flush_task is None or self._flush_task.done():
            try:
                self._flush_task = asyncio.create_task(self._flush_soon())
            except RuntimeError:
                self._flush_task = None

    async def _flush_soon(self) -> None:
        await asyncio.sleep(0.5)
        if self._dirty:
            await self.save()

    def _apply_defaults(self, chat_state: Dict[str, Any]) -> None:
        chat_state.setdefault("title", "")
        chat_state.setdefault("admins", [])
        chat_state.setdefault("banned", [])
        chat_state.setdefault("scammers", [])
        chat_state.setdefault("stats", {})
        chat_state.setdefault("duels", {})
        chat_state.setdefault("settlements", {})
        chat_state.setdefault("next_duel_id", 1)
        chat_state.setdefault("next_settle_id", 1)

        cfg = chat_state.setdefault("config", {})
        for k, v in DEFAULT_CHAT_CONFIG.items():
            if k not in cfg:
                cfg[k] = json.loads(json.dumps(v))
            elif k == "games" and isinstance(cfg.get(k), dict):
                for gk, gv in DEFAULT_CHAT_CONFIG["games"].items():
                    cfg[k].setdefault(gk, gv)

        pol = chat_state.setdefault("reset_policy", {})
        for k, v in DEFAULT_RESET_POLICY.items():
            pol.setdefault(k, v)

        # OWNER всегда админ
        if OWNER_ADMIN_ID not in chat_state["admins"]:
            chat_state["admins"].append(OWNER_ADMIN_ID)

    async def ensure_chat(self, chat_id: int, title: str) -> Dict[str, Any]:
        async with self._lock:
            chats = self.data.setdefault("chats", {})
            key = str(chat_id)
            if key not in chats:
                chats[key] = {
                    "title": title or "",
                    "admins": [OWNER_ADMIN_ID],
                    "banned": [],
                    "scammers": [],
                    "stats": {},
                    "duels": {},
                    "settlements": {},
                    "next_duel_id": 1,
                    "next_settle_id": 1,
                    "config": json.loads(json.dumps(DEFAULT_CHAT_CONFIG)),
                    "reset_policy": json.loads(json.dumps(DEFAULT_RESET_POLICY)),
                }
            else:
                if title:
                    chats[key]["title"] = title
                self._apply_defaults(chats[key])

            self.mark_dirty()
            return chats[key]

    async def get_chat(self, chat_id: int) -> Optional[Dict[str, Any]]:
        async with self._lock:
            return (self.data.get("chats") or {}).get(str(chat_id))

    async def list_chats_for_admin(self, user_id: int) -> List[Tuple[int, str]]:
        async with self._lock:
            out: List[Tuple[int, str]] = []
            for cid_str, st in (self.data.get("chats") or {}).items():
                try:
                    cid = int(cid_str)
                except Exception:
                    continue
                admins = st.get("admins") or []
                if user_id == OWNER_ADMIN_ID or user_id in admins:
                    title = st.get("title") or f"чат {cid}"
                    out.append((cid, title))
            out.sort(key=lambda x: x[1].lower())
            return out

    async def add_error(self, err: Dict[str, Any]) -> None:
        async with self._lock:
            errors = self.data.setdefault("errors", [])
            errors.append(err)
            if len(errors) > ERRORS_KEEP:
                del errors[0 : len(errors) - ERRORS_KEEP]
            self.mark_dirty()


STORE = StateStore(STATE_PATH)


# =========================
# Lock по чатам (от race conditions)
# =========================

CHAT_LOCKS: Dict[int, asyncio.Lock] = {}


def get_chat_lock(chat_id: int) -> asyncio.Lock:
    lock = CHAT_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        CHAT_LOCKS[chat_id] = lock
    return lock


# =========================
# Реестр задач (таймауты)
# =========================

@dataclass
class TaskRef:
    task: asyncio.Task
    created_at: int


class TaskRegistry:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.duel_expire: Dict[Tuple[int, int], TaskRef] = {}
        self.settle_auto: Dict[Tuple[int, int], TaskRef] = {}
        self.rps_timeout: Dict[Tuple[int, int], TaskRef] = {}

    async def set(self, bucket: Dict[Tuple[int, int], TaskRef], key: Tuple[int, int], task: asyncio.Task) -> None:
        async with self._lock:
            bucket[key] = TaskRef(task=task, created_at=now_ts())

    async def pop(self, bucket: Dict[Tuple[int, int], TaskRef], key: Tuple[int, int]) -> Optional[TaskRef]:
        async with self._lock:
            return bucket.pop(key, None)


TASKS = TaskRegistry()
STARTED_AT = now_ts()


# =========================
# Права / проверки
# =========================

def is_admin_in_chat_state(chat_state: Dict[str, Any], user_id: int) -> bool:
    if user_id == OWNER_ADMIN_ID:
        return True
    return user_id in (chat_state.get("admins") or [])


def can_play_in_chat_state(chat_state: Dict[str, Any], user_id: int) -> Tuple[bool, str]:
    if user_id in (chat_state.get("banned") or []):
        return False, "🚫 Вы забанены и не можете играть."
    if user_id in (chat_state.get("scammers") or []):
        return False, "🧨 Вы помечены как СКАМЕР и не можете играть."
    return True, ""


def user_has_active_duel(chat_state: Dict[str, Any], user_id: int) -> bool:
    for d in (chat_state.get("duels") or {}).values():
        if d.get("status") in ("open", "running"):
            if d.get("creator_id") == user_id or d.get("opponent_id") == user_id:
                return True
    return False


async def mention_by_id(bot, chat_id: int, user_id: int, chat_state: Dict[str, Any]) -> str:
    """
    Требование: где фигурируют игроки — mention_html.
    Если username/имя не знаем — показываем "айди N" (тоже кликабельно).
    """
    st = (chat_state.get("stats") or {}).get(str(user_id))
    if isinstance(st, dict):
        if st.get("username"):
            return mention_html(user_id, f"@{st['username']}")
        if st.get("first_name"):
            return mention_html(user_id, st["first_name"])

    try:
        cm = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        u = cm.user
        return mention_html(user_id, display_name(u))
    except Exception:
        return mention_html(user_id, f"айди {user_id}")


# =========================
# Ошибки
# =========================

async def record_error(update: Optional[Update], exc: BaseException) -> None:
    try:
        chat = update.effective_chat if update else None
        user = update.effective_user if update else None
        await STORE.add_error(
            {
                "ts": now_ts(),
                "chat_id": chat.id if chat else None,
                "user_id": user.id if user else None,
                "type": type(exc).__name__,
                "text": str(exc)[:500],
            }
        )
    except Exception:
        pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    exc = context.error
    logger.exception("Ошибка: %s", exc)
    if isinstance(update, Update):
        await record_error(update, exc)
    else:
        await STORE.add_error({"ts": now_ts(), "chat_id": None, "user_id": None, "type": type(exc).__name__, "text": str(exc)[:500]})


# =========================
# Кнопки / клавиатуры
# =========================

def kb(rows: List[List[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def duel_accept_kb(chat_id: int, duel_id: int) -> InlineKeyboardMarkup:
    return kb([[btn("⚔️ Принять дуэль", f"duel:acc:{chat_id}:{duel_id}")]])


def settle_kb(chat_id: int, settle_id: int) -> InlineKeyboardMarkup:
    return kb([[btn("✅ ОПЛАТИЛ", f"set:paid:{chat_id}:{settle_id}"),
                btn("🚫 НЕ ОПЛАТИЛ", f"set:unpaid:{chat_id}:{settle_id}")]])


def rps_kb(chat_id: int, duel_id: int) -> InlineKeyboardMarkup:
    return kb([
        [btn("✊ Камень", f"rps:pick:{chat_id}:{duel_id}:R"),
         btn("✌️ Ножн.", f"rps:pick:{chat_id}:{duel_id}:S")],
        [btn("✋ Бумага", f"rps:pick:{chat_id}:{duel_id}:P")],
    ])


def start_group_kb() -> InlineKeyboardMarkup:
    return kb([
        [btn("🎲 Кубик", "m:game:dice"), btn("🎯 Дартс", "m:game:darts")],
        [btn("✊✌️✋ РПС", "m:game:rps"), btn("👑 Админка", "m:admin")],
        [btn("ℹ️ Команды", "m:help")],
    ])


def bet_pick_kb(game: str) -> InlineKeyboardMarkup:
    return kb([
        [btn("1", f"m:bet:{game}:1"), btn("5", f"m:bet:{game}:5"), btn("10", f"m:bet:{game}:10"), btn("25", f"m:bet:{game}:25")],
        [btn("50", f"m:bet:{game}:50"), btn("100", f"m:bet:{game}:100"), btn("⌨️ Своя", f"m:betcustom:{game}")],
        [btn("↩️ Назад", "m:back")],
    ])


def admin_main_kb(chat_id: int) -> InlineKeyboardMarkup:
    cid = str(chat_id)
    rows = [
        [btn("🎮 Игры", f"adm:g:{cid}"), btn("🎟 Ставки", f"adm:bet:{cid}")],
        [btn("🚫 Бан", f"adm:ban:{cid}"), btn("🧨 Скамер", f"adm:scam:{cid}")],
        [btn("👑 Админы", f"adm:admins:{cid}"), btn("🧹 Автоуд.", f"adm:auto:{cid}:1")],
        [btn("🧪 Диагн.", f"adm:diag:{cid}"), btn("🧯 Ошибки", "adm:errs")],
        [btn("📤 Экспорт", "adm:exp"), btn("♻️ Сброс", f"adm:reset:{cid}:1")],
        [btn("❌ Закрыть", "adm:close")],
    ]
    return kb(rows)


def admin_back_kb(chat_id: int) -> InlineKeyboardMarkup:
    cid = str(chat_id)
    return kb([[btn("↩️ Назад", f"adm:home:{cid}"), btn("❌ Закрыть", "adm:close")]])


# =========================
# Автоудаление UI
# =========================

async def schedule_ui_cleanup(bot, chat_id: int, message_id: int, cfg: Dict[str, Any]) -> None:
    if not bool(cfg.get("auto_delete_enabled", True)):
        return

    kb_sec = int(cfg.get("ui_kb_remove_sec", 0))
    del_sec = int(cfg.get("ui_delete_sec", 0))

    if kb_sec > 0:
        asyncio.create_task(_remove_kb_later(bot, chat_id, message_id, kb_sec))
    if del_sec > 0:
        asyncio.create_task(_delete_later(bot, chat_id, message_id, del_sec))


async def _remove_kb_later(bot, chat_id: int, message_id: int, sec: int) -> None:
    await asyncio.sleep(sec)
    await safe_edit_kb(bot, chat_id, message_id, None)


async def _delete_later(bot, chat_id: int, message_id: int, sec: int) -> None:
    await asyncio.sleep(sec)
    await safe_delete(bot, chat_id, message_id)


# =========================
# /start
# =========================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    if user.is_bot:
        return

    if is_group_chat(chat.type):
        chat_state = await STORE.ensure_chat(chat.id, chat.title or "")
        text = (
            "🎮 <b>Дуэли</b>\n\n"
            "Выбери игру и ставку в 🎟 билетах.\n"
            "⚠️ Билеты внутри бота не переводятся.\n\n"
            "<b>Команды:</b>\n"
            "• /kub 10\n"
            "• /darts 5\n"
            "• /rps 25\n"
        )
        sent = await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=start_group_kb())
        await schedule_ui_cleanup(context.bot, chat.id, sent.message_id, chat_state["config"])
        return

    # ЛС
    chats = await STORE.list_chats_for_admin(user.id)
    rows: List[List[InlineKeyboardButton]] = []
    if user.id == OWNER_ADMIN_ID or chats:
        rows.append([btn("👑 Админка", "adm:dm")])
    rows.append([btn("ℹ️ Команды", "m:help_dm")])

    text = (
        "🤖 <b>Бот дуэлей</b>\n\n"
        "В группах: /kub /darts /rps.\n"
        "Админку можно открыть прямо здесь (в ЛС), выбрав чат.\n"
    )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb(rows))


# =========================
# Команды игр
# =========================

def parse_bet(s: str) -> Optional[int]:
    try:
        return int(s)
    except Exception:
        return None


async def handle_game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, game: str, cmd: str) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    if user.is_bot:
        return

    if not is_group_chat(chat.type):
        await msg.reply_text("❗ Эти команды работают только в группах.")
        return

    chat_state = await STORE.ensure_chat(chat.id, chat.title or "")

    if not context.args:
        await msg.reply_text(f"Формат: {cmd} <ставка>\nПример: {cmd} 10")
        return

    bet = parse_bet(context.args[0])
    if bet is None:
        await msg.reply_text(f"❗ Ставка должна быть числом.\nПример: {cmd} 10")
        return

    await create_duel(update, context, game=game, bet=bet)


async def cmd_kub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_game_cmd(update, context, game="dice", cmd="/kub")


async def cmd_darts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_game_cmd(update, context, game="darts", cmd="/darts")


async def cmd_rps(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await handle_game_cmd(update, context, game="rps", cmd="/rps")


# =========================
# Создание дуэли
# =========================

async def create_duel(update: Update, context: ContextTypes.DEFAULT_TYPE, *, game: str, bet: int) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if user.is_bot:
        return
    if not is_group_chat(chat.type):
        await msg.reply_text("❗ Дуэли создаются только в группах.")
        return

    lock = get_chat_lock(chat.id)
    async with lock:
        chat_state = await STORE.ensure_chat(chat.id, chat.title or "")
        cfg = chat_state["config"]

        if not cfg["games"].get(game, False):
            await msg.reply_text("⛔ Эта игра выключена админом.")
            return

        ok, reason = can_play_in_chat_state(chat_state, user.id)
        if not ok:
            await msg.reply_text(reason)
            return

        mn = int(cfg.get("min_bet", 1))
        mx = int(cfg.get("max_bet", 100))
        if bet < mn or bet > mx:
            await msg.reply_text(f"❗ Ставка должна быть от {mn} до {mx}.")
            return

        if user_has_active_duel(chat_state, user.id):
            await msg.reply_text("⚠️ У вас уже есть активная дуэль в этом чате.")
            return

        duel_id = int(chat_state.get("next_duel_id", 1))
        chat_state["next_duel_id"] = duel_id + 1

        thread_id = getattr(msg, "message_thread_id", None)
        duel = {
            "id": duel_id,
            "game": game,
            "bet": bet,
            "creator_id": user.id,
            "creator_username": getattr(user, "username", None),
            "creator_first_name": user.first_name,
            "opponent_id": None,
            "opponent_username": None,
            "opponent_first_name": None,
            "status": "open",
            "created_at": now_ts(),
            "thread_id": thread_id,
            "message_id": None,
        }
        chat_state["duels"][str(duel_id)] = duel
        # обновим стату для удобных упоминаний
        ensure_stat(chat_state, user.id, getattr(user, "username", None), user.first_name)
        STORE.mark_dirty()

    title = {"dice": "🎲 Кубик", "darts": "🎯 Дартс", "rps": "✊✌️✋ РПС"}[game]
    text = (
        f"{title}\n"
        f"🎟 <b>Ставка:</b> {bet}\n"
        f"Создатель: {umention(user)}"
    )

    sent = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=getattr(msg, "message_thread_id", None),
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=duel_accept_kb(chat.id, duel_id),
        disable_web_page_preview=True,
    )

    # сохранить message_id и запланировать таймаут
    lock = get_chat_lock(chat.id)
    async with lock:
        chat_state = await STORE.get_chat(chat.id)
        if not chat_state:
            return
        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        # обновим стату создателя (если нужно)
        ensure_stat(chat_state, int(duel.get("creator_id", 0)), duel.get("creator_username"), duel.get("creator_first_name"))
        if duel and duel.get("status") == "open":
            duel["message_id"] = sent.message_id
            STORE.mark_dirty()

            sec = int(chat_state["config"].get("duel_open_sec", 180))
            if sec > 0:
                t = asyncio.create_task(duel_expire_task(chat.id, duel_id, sent.message_id, duel.get("thread_id"), sec, context.application))
                await TASKS.set(TASKS.duel_expire, (chat.id, duel_id), t)


# =========================
# Принять дуэль
# =========================

async def cb_duel_accept(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    user = q.from_user
    chat = q.message.chat
    if not user or not chat:
        return

    if not is_group_chat(chat.type):
        await safe_answer(q, "❗ Только в группе.", alert=True)
        return

    try:
        _, _, cid_s, did_s = q.data.split(":")
        chat_id = int(cid_s)
        duel_id = int(did_s)
    except Exception:
        await safe_answer(q, "❗ Ошибка кнопки.", alert=True)
        return

    if chat.id != chat_id:
        await safe_answer(q, "❗ Это не тот чат.", alert=True)
        return

    lock = get_chat_lock(chat.id)
    async with lock:
        chat_state = await STORE.get_chat(chat.id)
        if not chat_state:
            await safe_answer(q, "⏳ Дуэль не найдена.", alert=True)
            return

        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        if not duel or duel.get("status") != "open":
            await safe_answer(q, "⏳ Дуэль уже не активна.", alert=True)
            # снимем кнопки
            await safe_edit_kb(context.bot, chat.id, q.message.message_id, None)
            return

        if user.id == duel["creator_id"]:
            await safe_answer(q, "😅 Нельзя принять свою дуэль.", alert=True)
            return

        ok, reason = can_play_in_chat_state(chat_state, user.id)
        if not ok:
            await safe_answer(q, reason, alert=True)
            return

        if user_has_active_duel(chat_state, user.id):
            await safe_answer(q, "⚠️ У вас уже есть активная дуэль в этом чате.", alert=True)
            return

        # фиксируем оппонента
        duel["opponent_id"] = user.id
        duel["opponent_username"] = getattr(user, "username", None)
        duel["opponent_first_name"] = user.first_name
        ensure_stat(chat_state, user.id, getattr(user, "username", None), user.first_name)
        duel["status"] = "running"
        duel["accepted_at"] = now_ts()
        STORE.mark_dirty()

    # отменим expire task
    tr = await TASKS.pop(TASKS.duel_expire, (chat.id, duel_id))
    if tr:
        tr.task.cancel()

    # убрать кнопку "принять"
    await safe_edit_kb(context.bot, chat.id, q.message.message_id, None)

    # сообщение о принятии
    creator_name = f"@{duel.get('creator_username')}" if duel.get("creator_username") else (duel.get("creator_first_name") or "Игрок")
    creator_mention = mention_html(int(duel["creator_id"]), creator_name)
    opponent_mention = umention(user)

    await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=duel.get("thread_id"),
        text=(
            "⚔️ <b>Дуэль принята!</b>\n"
            f"Создатель: {creator_mention}\n"
            f"Принял: {opponent_mention}"
        ),
        parse_mode=ParseMode.HTML,
    )

    await safe_answer(q, "🔥 Поехали!")

    # старт игры в фоне
    asyncio.create_task(run_game(chat.id, duel_id, context.application))


# =========================
# Игры
# =========================

RPS_WINS = {("R", "S"), ("S", "P"), ("P", "R")}


def rps_result(a: str, b: str) -> int:
    """0 ничья, 1 если A победил, -1 если B победил."""
    if a == b:
        return 0
    return 1 if (a, b) in RPS_WINS else -1


def ensure_stat(chat_state: Dict[str, Any], user_id: int, username: Optional[str], first_name: Optional[str]) -> Dict[str, Any]:
    stats = chat_state.setdefault("stats", {})
    key = str(user_id)
    if key not in stats or not isinstance(stats[key], dict):
        stats[key] = {
            "user_id": user_id,
            "username": username,
            "first_name": first_name,
            "wins": 0,
            "losses": 0,
            "ties": 0,
            "games": {
                "dice": {"wins": 0, "losses": 0, "ties": 0},
                "darts": {"wins": 0, "losses": 0, "ties": 0},
                "rps": {"wins": 0, "losses": 0, "ties": 0},
            },
            "paid_ok": 0,
            "paid_auto": 0,
            "scam_reports": 0,
            "last_play_ts": 0,
        }
    if username:
        stats[key]["username"] = username
    if first_name:
        stats[key]["first_name"] = first_name
    return stats[key]


def stat_win_loss(chat_state: Dict[str, Any], winner_id: int, loser_id: int, game: str) -> None:
    w = ensure_stat(chat_state, winner_id, None, None)
    l = ensure_stat(chat_state, loser_id, None, None)
    w["wins"] += 1
    l["losses"] += 1
    if game in w["games"]:
        w["games"][game]["wins"] += 1
    if game in l["games"]:
        l["games"][game]["losses"] += 1
    w["last_play_ts"] = now_ts()
    l["last_play_ts"] = now_ts()


def stat_tie(chat_state: Dict[str, Any], a_id: int, b_id: int, game: str) -> None:
    a = ensure_stat(chat_state, a_id, None, None)
    b = ensure_stat(chat_state, b_id, None, None)
    a["ties"] += 1
    b["ties"] += 1
    if game in a["games"]:
        a["games"][game]["ties"] += 1
    if game in b["games"]:
        b["games"][game]["ties"] += 1
    a["last_play_ts"] = now_ts()
    b["last_play_ts"] = now_ts()


async def run_game(chat_id: int, duel_id: int, app: Application) -> None:
    try:
        lock = get_chat_lock(chat_id)
        async with lock:
            chat_state = await STORE.get_chat(chat_id)
            if not chat_state:
                return
            duel = (chat_state.get("duels") or {}).get(str(duel_id))
            if not duel or duel.get("status") != "running":
                return
            # копия нужного (без await)
            game = duel["game"]
            bet = int(duel["bet"])
            thread_id = duel.get("thread_id")
            creator_id = int(duel["creator_id"])
            opp_id = int(duel.get("opponent_id") or 0)
            creator_name = f"@{duel.get('creator_username')}" if duel.get("creator_username") else (duel.get("creator_first_name") or "Игрок")
            opp_name = f"@{duel.get('opponent_username')}" if duel.get("opponent_username") else (duel.get("opponent_first_name") or "Игрок")
            creator_mention = mention_html(creator_id, creator_name)
            opp_mention = mention_html(opp_id, opp_name)
            delay_sec = float(chat_state["config"].get("result_delay_sec", 2))

        if game == "rps":
            await start_rps(app, chat_id, duel_id, thread_id, creator_id, opp_id, creator_mention, opp_mention)
            return

        emoji = "🎲" if game == "dice" else "🎯"
        winner_id, loser_id, winner_m, loser_m, detail = await play_dice_darts(
            app=app,
            chat_id=chat_id,
            thread_id=thread_id,
            emoji=emoji,
            creator=(creator_id, creator_mention),
            opponent=(opp_id, opp_mention),
            delay_sec=delay_sec,
        )

        await finalize_to_settlement(
            app=app,
            chat_id=chat_id,
            duel_id=duel_id,
            thread_id=thread_id,
            game=game,
            bet=bet,
            winner_id=winner_id,
            loser_id=loser_id,
            winner_mention=winner_m,
            loser_mention=loser_m,
            detail=detail,
        )

    except Exception as e:
        logger.exception("Ошибка игры: %s", e)
        await STORE.add_error({"ts": now_ts(), "chat_id": chat_id, "user_id": None, "type": type(e).__name__, "text": str(e)[:500]})


async def play_dice_darts(
    *,
    app: Application,
    chat_id: int,
    thread_id: Optional[int],
    emoji: str,
    creator: Tuple[int, str],
    opponent: Tuple[int, str],
    delay_sec: float,
) -> Tuple[int, int, str, str, str]:
    bot = app.bot
    (c_id, c_m) = creator
    (o_id, o_m) = opponent

    # По требованию: анимированные броски Telegram (send_dice) и ровно 1 бросок каждому.
    # При ничьей — переброс (новый раунд), снова по 1 броску каждому.
    for round_no in range(1, MAX_TIE_ROUNDS + 1):
        m1 = await bot.send_dice(chat_id=chat_id, emoji=emoji, message_thread_id=thread_id)
        await asyncio.sleep(delay_sec)
        m2 = await bot.send_dice(chat_id=chat_id, emoji=emoji, message_thread_id=thread_id)
        await asyncio.sleep(delay_sec)

        c_val = m1.dice.value if m1.dice else 0
        o_val = m2.dice.value if m2.dice else 0

        # В settlement выводим деталь красиво (HTML допустим).
        detail = f"{emoji} Раунд {round_no}: {c_m} = <b>{c_val}</b> | {o_m} = <b>{o_val}</b>"

        if c_val > o_val:
            return c_id, o_id, c_m, o_m, detail
        if o_val > c_val:
            return o_id, c_id, o_m, c_m, detail

        await bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=f"🤝 <b>Ничья!</b> ({c_val} = {o_val}) Переброс…",
            parse_mode=ParseMode.HTML,
        )
        await asyncio.sleep(delay_sec)

    await bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text="⚠️ Слишком много ничьих подряд. Дуэль отменена.",
        parse_mode=ParseMode.HTML,
    )
    # вернём как бы победителя, но отменим в finalize
    return c_id, o_id, c_m, o_m, "ОТМЕНА"


async def start_rps(
    app: Application,
    chat_id: int,
    duel_id: int,
    thread_id: Optional[int],
    creator_id: int,
    opp_id: int,
    creator_mention: str,
    opp_mention: str,
) -> None:
    bot = app.bot
    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        if not duel or duel.get("status") != "running":
            return

    sent = await bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text=(
            "✊✌️✋ <b>РПС</b>\n\n"
            f"{creator_mention} vs {opp_mention}\n\n"
            "Выберите ход кнопками.\n"
            "⏳ Если за 3 минуты оба не выберут — дуэль отменится.\n"
            "🤝 Ничья отменяет дуэль без оплаты."
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=rps_kb(chat_id, duel_id),
    )

    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        if not duel or duel.get("status") != "running":
            # уже отменили
            return
        duel["rps"] = {
            "message_id": sent.message_id,
            "creator_choice": None,
            "opponent_choice": None,
            "created_at": now_ts(),
        }
        STORE.mark_dirty()

        sec = int(chat_state["config"].get("rps_choice_sec", 180))
        if sec > 0:
            t = asyncio.create_task(rps_timeout_task(chat_id, duel_id, sent.message_id, thread_id, sec, app))
            await TASKS.set(TASKS.rps_timeout, (chat_id, duel_id), t)


async def cb_rps_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    user = q.from_user
    chat = q.message.chat
    if not user or not chat:
        return
    if not is_group_chat(chat.type):
        await safe_answer(q, "❗ Только в группе.", alert=True)
        return

    try:
        _, _, cid_s, did_s, choice = q.data.split(":")
        chat_id = int(cid_s)
        duel_id = int(did_s)
    except Exception:
        await safe_answer(q, "❗ Ошибка кнопки.", alert=True)
        return

    if chat.id != chat_id:
        await safe_answer(q, "❗ Это не тот чат.", alert=True)
        return

    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            await safe_answer(q, "⏳ Дуэль не активна.", alert=True)
            return
        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        if not duel or duel.get("status") != "running" or duel.get("game") != "rps":
            await safe_answer(q, "⏳ Дуэль не активна.", alert=True)
            await safe_edit_kb(context.bot, chat_id, q.message.message_id, None)
            return

        rps = duel.get("rps") or {}
        if not rps:
            await safe_answer(q, "⏳ Дуэль не активна.", alert=True)
            return

        if user.id not in (duel["creator_id"], duel.get("opponent_id")):
            await safe_answer(q, "❗ Вы не участник.", alert=True)
            return

        if user.id == duel["creator_id"]:
            if rps.get("creator_choice"):
                await safe_answer(q, "Уже выбрано.", alert=True)
                return
            rps["creator_choice"] = choice
        else:
            if rps.get("opponent_choice"):
                await safe_answer(q, "Уже выбрано.", alert=True)
                return
            rps["opponent_choice"] = choice

        both = bool(rps.get("creator_choice") and rps.get("opponent_choice"))
        STORE.mark_dirty()

    await safe_answer(q, "✅")

    if not both:
        return

    # отменить таймаут
    tr = await TASKS.pop(TASKS.rps_timeout, (chat_id, duel_id))
    if tr:
        tr.task.cancel()

    # снять кнопки
    await safe_edit_kb(context.bot, chat_id, q.message.message_id, None)

    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        duel = (chat_state.get("duels") or {}).get(str(duel_id))
        if not duel or duel.get("status") != "running":
            return
        rps = duel.get("rps") or {}
        a = rps.get("creator_choice")
        b = rps.get("opponent_choice")
        if not a or not b:
            return

        creator_id = int(duel["creator_id"])
        opp_id = int(duel.get("opponent_id") or 0)
        creator_name = f"@{duel.get('creator_username')}" if duel.get("creator_username") else (duel.get("creator_first_name") or "Игрок")
        opp_name = f"@{duel.get('opponent_username')}" if duel.get("opponent_username") else (duel.get("opponent_first_name") or "Игрок")
        creator_mention = mention_html(creator_id, creator_name)
        opp_mention = mention_html(opp_id, opp_name)

        res = rps_result(a, b)
        bet = int(duel["bet"])
        thread_id = duel.get("thread_id")

        if res == 0:
            stat_tie(chat_state, creator_id, opp_id, "rps")
            # убрать дуэль
            chat_state["duels"].pop(str(duel_id), None)
            STORE.mark_dirty()
            # сообщение отправим после lock
            out = ("tie", thread_id, creator_mention, opp_mention)
        else:
            if res == 1:
                winner_id, loser_id = creator_id, opp_id
                winner_m, loser_m = creator_mention, opp_mention
            else:
                winner_id, loser_id = opp_id, creator_id
                winner_m, loser_m = opp_mention, creator_mention

            # дальше settlement
            out = ("settle", thread_id, winner_id, loser_id, winner_m, loser_m, bet)
            # дуэль уберём в finalize, но чтобы не было повторов — снимем сейчас
            # (finalize проверит существование)
            # оставим дуэль на месте до finalize? нет смысла. finalize сам удаляет.
            # Поэтому удалим сейчас:
            chat_state["duels"].pop(str(duel_id), None)
            # стата побед/поражений
            stat_win_loss(chat_state, winner_id, loser_id, "rps")
            STORE.mark_dirty()

    if out[0] == "tie":
        _, thread_id, c_m, o_m = out
        await context.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=(
                "🤝 <b>Ничья!</b>\n"
                f"{c_m} и {o_m}\n\n"
                "Дуэль отменена. 🎟 Оплаты нет."
            ),
            parse_mode=ParseMode.HTML,
        )
        return

    _, thread_id, winner_id, loser_id, winner_m, loser_m, bet = out
    await create_settlement(
        app=context.application,
        chat_id=chat_id,
        thread_id=thread_id,
        game="rps",
        bet=bet,
        winner_id=winner_id,
        loser_id=loser_id,
        winner_mention=winner_m,
        loser_mention=loser_m,
        detail="РПС",
    )


async def finalize_to_settlement(
    *,
    app: Application,
    chat_id: int,
    duel_id: int,
    thread_id: Optional[int],
    game: str,
    bet: int,
    winner_id: int,
    loser_id: int,
    winner_mention: str,
    loser_mention: str,
    detail: str,
) -> None:
    # отмена по защите
    if detail == "ОТМЕНА":
        lock = get_chat_lock(chat_id)
        async with lock:
            chat_state = await STORE.get_chat(chat_id)
            if chat_state:
                chat_state["duels"].pop(str(duel_id), None)
                STORE.mark_dirty()
        return

    # стата + убрать дуэль
    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        # дуэль могла уже исчезнуть, но ок
        chat_state["duels"].pop(str(duel_id), None)
        stat_win_loss(chat_state, winner_id, loser_id, game)
        STORE.mark_dirty()

    await create_settlement(
        app=app,
        chat_id=chat_id,
        thread_id=thread_id,
        game=game,
        bet=bet,
        winner_id=winner_id,
        loser_id=loser_id,
        winner_mention=winner_mention,
        loser_mention=loser_mention,
        detail=detail,
    )


async def create_settlement(
    *,
    app: Application,
    chat_id: int,
    thread_id: Optional[int],
    game: str,
    bet: int,
    winner_id: int,
    loser_id: int,
    winner_mention: str,
    loser_mention: str,
    detail: str,
) -> None:
    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        settle_id = int(chat_state.get("next_settle_id", 1))
        chat_state["next_settle_id"] = settle_id + 1
        settlement = {
            "id": settle_id,
            "game": game,
            "bet": bet,
            "winner_id": winner_id,
            "loser_id": loser_id,
            "status": "open",
            "created_at": now_ts(),
            "thread_id": thread_id,
            "message_id": None,
        }
        chat_state["settlements"][str(settle_id)] = settlement
        cfg = chat_state["config"]
        STORE.mark_dirty()

    text = (
        "🏁 <b>Результат</b>\n"
        f"{detail}\n\n"
        f"🏆 Победитель: {winner_mention}\n"
        f"😢 Проигравший: {loser_mention}\n"
        f"🎟 Долг: <b>{bet}</b> билетов\n\n"
        "Проигравший должен отправить 🎟 билеты победителю с помощью команды <b>/send</b>.\n"
        "⏳ Если за 3 минуты никто не нажмёт кнопку — считается, что оплата выполнена."
    )

    sent = await app.bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=settle_kb(chat_id, settle_id),
        disable_web_page_preview=True,
    )

    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            return
        settlement = (chat_state.get("settlements") or {}).get(str(settle_id))
        if not settlement or settlement.get("status") != "open":
            return
        settlement["message_id"] = sent.message_id
        cfg = chat_state["config"]
        STORE.mark_dirty()

        kb_sec = int(cfg.get("settle_kb_remove_sec", 0))
        if kb_sec > 0:
            asyncio.create_task(_remove_kb_later(app.bot, chat_id, sent.message_id, kb_sec))

        # автооплата (и удаление)
        sec = int(cfg.get("settle_open_sec", 180))
        del_sec = int(cfg.get("settle_delete_sec", sec))
        if sec > 0 and del_sec > 0:
            t = asyncio.create_task(settlement_auto_paid_task(chat_id, settle_id, sent.message_id, del_sec, app))
            await TASKS.set(TASKS.settle_auto, (chat_id, settle_id), t)


# =========================
# Settlement кнопки
# =========================

async def cb_settlement(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    user = q.from_user
    chat = q.message.chat
    if not user or not chat:
        return

    try:
        _, action, cid_s, sid_s = q.data.split(":")
        chat_id = int(cid_s)
        settle_id = int(sid_s)
    except Exception:
        await safe_answer(q, "❗ Ошибка кнопки.", alert=True)
        return

    if chat.id != chat_id:
        await safe_answer(q, "❗ Это не тот чат.", alert=True)
        return

    lock = get_chat_lock(chat_id)
    async with lock:
        chat_state = await STORE.get_chat(chat_id)
        if not chat_state:
            await safe_answer(q, "⏳ Уже не актуально.", alert=True)
            await safe_edit_kb(context.bot, chat_id, q.message.message_id, None)
            return

        settlement = (chat_state.get("settlements") or {}).get(str(settle_id))
        if not settlement or settlement.get("status") != "open":
            await safe_answer(q, "⏳ Уже закрыто.", alert=True)
            await safe_edit_kb(context.bot, chat_id, q.message.message_id, None)
            return

        winner_id = int(settlement["winner_id"])
        loser_id = int(settlement["loser_id"])

        if user.id != winner_id and not is_admin_in_chat_state(chat_state, user.id):
            await safe_answer(q, "❗ Только победитель или админ.", alert=True)
            return

        # отменим авто задачу
        tr = await TASKS.pop(TASKS.settle_auto, (chat_id, settle_id))
        if tr:
            tr.task.cancel()

        cfg = chat_state["config"]
        auto_del = bool(cfg.get("auto_delete_enabled", True))
        scam_del = int(cfg.get("scam_msg_delete_sec", 300))

        if action == "paid":
            settlement["status"] = "paid"
            settlement["closed_at"] = now_ts()
            w = ensure_stat(chat_state, winner_id, None, None)
            w["paid_ok"] += 1
            chat_state["settlements"].pop(str(settle_id), None)
            STORE.mark_dirty()
            result = ("paid", auto_del)

        elif action == "unpaid":
            settlement["status"] = "unpaid"
            settlement["closed_at"] = now_ts()
            # пометить скамером
            if loser_id not in (chat_state.get("scammers") or []):
                chat_state.setdefault("scammers", []).append(loser_id)
            w = ensure_stat(chat_state, winner_id, None, None)
            w["scam_reports"] += 1
            chat_state["settlements"].pop(str(settle_id), None)
            STORE.mark_dirty()
            result = ("unpaid", auto_del, scam_del, loser_id, settlement.get("thread_id"))

        else:
            await safe_answer(q, "❗ Неизвестно.", alert=True)
            return

    # действия вне lock
    await safe_edit_kb(context.bot, chat_id, q.message.message_id, None)

    if result[0] == "paid":
        await safe_answer(q, "✅ Отмечено.")
        if result[1]:
            await safe_delete(context.bot, chat_id, q.message.message_id)
        return

    # unpaid
    await safe_answer(q, "🧨 СКАМЕР.")
    _, auto_del, scam_del, loser_id, thread_id = result
    # сообщение "скамер"
    chat_state = await STORE.get_chat(chat_id)  # без lock, ок для mention_by_id
    if not chat_state:
        return
    loser_mention = await mention_by_id(context.bot, chat_id, loser_id, chat_state)
    scam_msg = await context.bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text=f"🧨 {loser_mention} помечен как <b>СКАМЕР</b> и заблокирован от игр.",
        parse_mode=ParseMode.HTML,
    )
    if auto_del and scam_del > 0:
        asyncio.create_task(_delete_later(context.bot, chat_id, scam_msg.message_id, scam_del))
    if auto_del:
        await safe_delete(context.bot, chat_id, q.message.message_id)


# =========================
# Таймауты / автоудаления
# =========================

async def duel_expire_task(chat_id: int, duel_id: int, message_id: int, thread_id: Optional[int], sec: int, app: Application) -> None:
    key = (chat_id, duel_id)
    try:
        await asyncio.sleep(sec)

        lock = get_chat_lock(chat_id)
        async with lock:
            chat_state = await STORE.get_chat(chat_id)
            if not chat_state:
                return
            duel = (chat_state.get("duels") or {}).get(str(duel_id))
            if not duel or duel.get("status") != "open":
                return
            chat_state["duels"].pop(str(duel_id), None)
            STORE.mark_dirty()

        await safe_delete(app.bot, chat_id, message_id)

    except asyncio.CancelledError:
        return
    except Exception as e:
        logger.exception("duel_expire_task: %s", e)
        await STORE.add_error({"ts": now_ts(), "chat_id": chat_id, "user_id": None, "type": type(e).__name__, "text": str(e)[:500]})
    finally:
        try:
            await TASKS.pop(TASKS.duel_expire, key)
        except Exception:
            pass


async def rps_timeout_task(chat_id: int, duel_id: int, message_id: int, thread_id: Optional[int], sec: int, app: Application) -> None:
    key = (chat_id, duel_id)
    try:
        await asyncio.sleep(sec)

        lock = get_chat_lock(chat_id)
        async with lock:
            chat_state = await STORE.get_chat(chat_id)
            if not chat_state:
                return
            duel = (chat_state.get("duels") or {}).get(str(duel_id))
            if not duel or duel.get("status") != "running" or duel.get("game") != "rps":
                return

            creator_id = int(duel["creator_id"])
            opp_id = int(duel.get("opponent_id") or 0)
            stat_tie(chat_state, creator_id, opp_id, "rps")
            chat_state["duels"].pop(str(duel_id), None)
            STORE.mark_dirty()

        await safe_edit_kb(app.bot, chat_id, message_id, None)
        await app.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text="⏳ Время вышло. Дуэль РПС отменена. 🎟 Оплаты нет.",
            parse_mode=ParseMode.HTML,
        )

    except asyncio.CancelledError:
        return
    except Exception as e:
        logger.exception("rps_timeout_task: %s", e)
        await STORE.add_error({"ts": now_ts(), "chat_id": chat_id, "user_id": None, "type": type(e).__name__, "text": str(e)[:500]})
    finally:
        try:
            await TASKS.pop(TASKS.rps_timeout, key)
        except Exception:
            pass


async def settlement_auto_paid_task(chat_id: int, settle_id: int, message_id: int, sec: int, app: Application) -> None:
    key = (chat_id, settle_id)
    try:
        await asyncio.sleep(sec)

        lock = get_chat_lock(chat_id)
        async with lock:
            chat_state = await STORE.get_chat(chat_id)
            if not chat_state:
                return
            settlement = (chat_state.get("settlements") or {}).get(str(settle_id))
            if not settlement or settlement.get("status") != "open":
                return

            winner_id = int(settlement["winner_id"])
            w = ensure_stat(chat_state, winner_id, None, None)
            w["paid_auto"] += 1

            settlement["status"] = "auto_paid"
            settlement["closed_at"] = now_ts()
            chat_state["settlements"].pop(str(settle_id), None)
            STORE.mark_dirty()

            auto_del = bool(chat_state["config"].get("auto_delete_enabled", True))

        await safe_edit_kb(app.bot, chat_id, message_id, None)
        if auto_del:
            await safe_delete(app.bot, chat_id, message_id)

    except asyncio.CancelledError:
        return
    except Exception as e:
        logger.exception("settlement_auto_paid_task: %s", e)
        await STORE.add_error({"ts": now_ts(), "chat_id": chat_id, "user_id": None, "type": type(e).__name__, "text": str(e)[:500]})
    finally:
        try:
            await TASKS.pop(TASKS.settle_auto, key)
        except Exception:
            pass


# =========================
# /errors
# =========================

async def cmd_errors(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return

    # В группе: только админы внутренние. В ЛС: только владелец.
    if is_group_chat(chat.type):
        chat_state = await STORE.ensure_chat(chat.id, chat.title or "")
        if not is_admin_in_chat_state(chat_state, user.id):
            await msg.reply_text("⛔ Только админ.")
            return
    else:
        if user.id != OWNER_ADMIN_ID:
            await msg.reply_text("⛔ Только админ.")
            return

    errors = (STORE.data.get("errors") or [])[-ERRORS_KEEP:]
    if not errors:
        await msg.reply_text("✅ Ошибок нет.")
        return

    lines = ["🧯 <b>Последние ошибки</b> (до 50):\n"]
    for e in errors:
        ts = e.get("ts")
        t = time.strftime("%d.%m %H:%M:%S", time.localtime(ts)) if ts else "?"
        lines.append(f"• <b>{t}</b> | {ru_err_type(e.get('type'))} | чат={e.get('chat_id')} | {e.get('text')}")
    text = "\n".join(lines)

    sent = await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb([[btn("🧹 Очистить", "adm:errs:clear"), btn("❌ Закрыть", "adm:close")]]),
        disable_web_page_preview=True,
    )
    if is_group_chat(chat.type):
        chat_state = await STORE.get_chat(chat.id)
        if chat_state:
            await schedule_ui_cleanup(context.bot, chat.id, sent.message_id, chat_state["config"])


# =========================
# /cancel (отмена ввода)
# =========================

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    cleared = False
    if context.user_data.pop("pending_input", None) is not None:
        cleared = True
    if context.user_data.pop("pending_game_bet", None) is not None:
        cleared = True
    await msg.reply_text("✅ Отменено." if cleared else "ℹ️ Нечего отменять.")


# =========================
# Меню /start (m:...)
# =========================

async def cb_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    user = q.from_user
    chat = q.message.chat
    if not user or not chat:
        return

    data = q.data

    if data in ("m:help", "m:help_dm"):
        await safe_answer(q, "ℹ️")
        text = (
            "ℹ️ <b>Команды</b>\n\n"
            "Создать дуэль (только в группе):\n"
            "• /kub 10\n"
            "• /darts 5\n"
            "• /rps 25\n\n"
            "Оплата после игры:\n"
            "Проигравший отправляет N билетов победителю командой <b>/send</b> (через другого бота).\n"
        )
        if is_group_chat(chat.type):
            await safe_edit_text(q, text, markup=kb([[btn("↩️ Назад", "m:back")]]))
        else:
            await safe_edit_text(q, text, markup=kb([[btn("❌ Закрыть", "adm:close")]]))
        return

    if data == "m:back":
        await safe_answer(q, "✅")
        if is_group_chat(chat.type):
            await safe_edit_text(q, "🎮 <b>Дуэли</b>\nВыбери игру:", markup=start_group_kb())
        else:
            await safe_edit_kb(context.bot, chat.id, q.message.message_id, None)
        return

    if data == "m:admin":
        await safe_answer(q, "👑")
        if not is_group_chat(chat.type):
            await safe_answer(q, "❗ Только в группе.", alert=True)
            return
        chat_state = await STORE.ensure_chat(chat.id, chat.title or "")
        if not is_admin_in_chat_state(chat_state, user.id):
            await safe_answer(q, "⛔ Только админ.", alert=True)
            return
        await safe_edit_text(q, "👑 <b>Админ-панель</b>\nВыберите раздел:", markup=admin_main_kb(chat.id))
        return

    if data.startswith("m:game:"):
        if not is_group_chat(chat.type):
            await safe_answer(q, "❗ Только в группе.", alert=True)
            return
        game = data.split(":")[-1]
        await safe_answer(q, "🎟")
        await safe_edit_text(q, "🎟 <b>Выберите ставку</b>:", markup=bet_pick_kb(game))
        return

    if data.startswith("m:bet:"):
        if not is_group_chat(chat.type):
            await safe_answer(q, "❗ Только в группе.", alert=True)
            return
        try:
            _, _, game, bet_s = data.split(":")
            bet = int(bet_s)
        except Exception:
            await safe_answer(q, "❗ Ошибка ставки.", alert=True)
            return
        await safe_answer(q, "✅")
        # создаём дуэль (в том же топике, где меню)
        # NOTE: update.effective_message тут = сообщение меню, create_duel правильно возьмёт thread_id
        await create_duel(update, context, game=game, bet=bet)

        # меню почистим по настройкам
        chat_state = await STORE.get_chat(chat.id)
        if chat_state:
            await schedule_ui_cleanup(context.bot, chat.id, q.message.message_id, chat_state["config"])
        return

    if data.startswith("m:betcustom:"):
        if not is_group_chat(chat.type):
            await safe_answer(q, "❗ Только в группе.", alert=True)
            return
        game = data.split(":")[-1]
        await safe_answer(q, "⌨️")
        context.user_data["pending_game_bet"] = {
            "from_chat_id": chat.id,
            "game": game,
            "thread_id": getattr(q.message, "message_thread_id", None),
            "created_at": now_ts(),
        }
        await safe_edit_text(
            q,
            "⌨️ <b>Своя ставка</b>\n"
            "Отправьте ставку числом одним сообщением.\n"
            "Отмена: напишите «отмена»",
            markup=kb([[btn("↩️ Назад", "m:back")]]),
        )
        return


# =========================
# /admin (и в ЛС)
# =========================

async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if user.is_bot:
        return

    if is_group_chat(chat.type):
        chat_state = await STORE.ensure_chat(chat.id, chat.title or "")
        if not is_admin_in_chat_state(chat_state, user.id):
            await msg.reply_text("⛔ Только админ.")
            return
        sent = await msg.reply_text(
            "👑 <b>Админ-панель</b>\nВыберите раздел:",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_main_kb(chat.id),
            disable_web_page_preview=True,
        )
        await schedule_ui_cleanup(context.bot, chat.id, sent.message_id, chat_state["config"])
        return

    # ЛС: выбор чата
    chats = await STORE.list_chats_for_admin(user.id)
    if user.id != OWNER_ADMIN_ID and not chats:
        await msg.reply_text("⛔ У вас нет доступных чатов для админки.")
        return
    await show_dm_chat_picker(update, context, user.id, page=0)


async def show_dm_chat_picker(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, page: int) -> None:
    chats = await STORE.list_chats_for_admin(user_id)
    if not chats:
        if update.effective_message:
            await update.effective_message.reply_text("⛔ Нет доступных чатов.")
        return

    per_page = 8
    total_pages = max(1, (len(chats) + per_page - 1) // per_page)
    page = clamp_int(page, 0, total_pages - 1)

    start = page * per_page
    chunk = chats[start : start + per_page]

    rows: List[List[InlineKeyboardButton]] = []
    for cid, title in chunk:
        lab = title
        if len(lab) > 28:
            lab = lab[:25] + "…"
        rows.append([btn(f"📌 {lab}", f"adm:dm:chat:{cid}")])

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(btn("⬅️", f"adm:dm:page:{page-1}"))
    nav.append(btn(f"{page+1}/{total_pages}", "adm:noop"))
    if page < total_pages - 1:
        nav.append(btn("➡️", f"adm:dm:page:{page+1}"))
    rows.append(nav)
    rows.append([btn("❌ Закрыть", "adm:close")])

    text = "👑 <b>Админка в ЛС</b>\nВыберите чат:"
    if update.callback_query:
        await safe_edit_text(update.callback_query, text, markup=kb(rows))
    else:
        await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb(rows))


# =========================
# Админ-панель (adm:...)
# =========================

def onoff(v: bool) -> str:
    return "✅" if v else "⛔"


async def show_games_menu(q, chat_id: int) -> None:
    st = await STORE.get_chat(chat_id)
    if not st:
        return
    g = st["config"]["games"]
    rows = [
        [btn(f"🎲 Кубик {onoff(bool(g.get('dice')))}", f"adm:g:t:{chat_id}:dice"),
         btn(f"🎯 Дартс {onoff(bool(g.get('darts')))}", f"adm:g:t:{chat_id}:darts")],
        [btn(f"✊✌️✋ РПС {onoff(bool(g.get('rps')))}", f"adm:g:t:{chat_id}:rps"),
         btn("↩️ Назад", f"adm:home:{chat_id}")],
        [btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "🎮 <b>Игры</b>\nВкл/выкл:", markup=kb(rows))


async def show_bet_menu(q, chat_id: int) -> None:
    st = await STORE.get_chat(chat_id)
    if not st:
        return
    cfg = st["config"]
    mn = int(cfg.get("min_bet", 1))
    mx = int(cfg.get("max_bet", 100))
    rows = [
        [btn(f"Мин: {mn}", f"adm:bet:set:{chat_id}:min"), btn(f"Макс: {mx}", f"adm:bet:set:{chat_id}:max")],
        [btn("➖ Мин", f"adm:bet:adj:{chat_id}:min:-1"), btn("➕ Мин", f"adm:bet:adj:{chat_id}:min:+1")],
        [btn("➖ Макс", f"adm:bet:adj:{chat_id}:max:-1"), btn("➕ Макс", f"adm:bet:adj:{chat_id}:max:+1")],
        [btn("↩️ Назад", f"adm:home:{chat_id}"), btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "🎟 <b>Ставки</b>\nИзмени значения:", markup=kb(rows))


async def show_ban_menu(q, chat_id: int) -> None:
    rows = [
        [btn("🚫 Забанить айди", f"adm:ban:ask:{chat_id}:ban"), btn("✅ Разбанить айди", f"adm:ban:ask:{chat_id}:unban")],
        [btn("📋 Список", f"adm:ban:list:{chat_id}"), btn("↩️ Назад", f"adm:home:{chat_id}")],
        [btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "🚫 <b>Бан</b>\nПо айди:", markup=kb(rows))


async def show_scam_menu(q, chat_id: int) -> None:
    rows = [
        [btn("🧨 Скамер айди", f"adm:scam:ask:{chat_id}:add"), btn("✅ Снять скам", f"adm:scam:ask:{chat_id}:del")],
        [btn("📋 Список", f"adm:scam:list:{chat_id}"), btn("↩️ Назад", f"adm:home:{chat_id}")],
        [btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "🧨 <b>Скамер</b>\nПо айди:", markup=kb(rows))


async def show_admins_menu(q, chat_id: int) -> None:
    rows = [
        [btn("➕ Добавить айди", f"adm:admins:ask:{chat_id}:add"), btn("➖ Удалить айди", f"adm:admins:ask:{chat_id}:del")],
        [btn("📋 Список", f"adm:admins:list:{chat_id}"), btn("↩️ Назад", f"adm:home:{chat_id}")],
        [btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "👑 <b>Админы</b>\nВнутренний список:", markup=kb(rows))


async def show_auto_menu(q, chat_id: int, page: int) -> None:
    st = await STORE.get_chat(chat_id)
    if not st:
        return
    cfg = st["config"]
    page = 1 if page not in (1, 2) else page

    if page == 1:
        rows = [
            [btn(f"{CFG_LABELS['auto_delete_enabled']}: {onoff(bool(cfg.get('auto_delete_enabled', True)))}", f"adm:auto:t:{chat_id}:auto_delete_enabled")],
            [btn(f"{CFG_LABELS['ui_delete_sec']}: {int(cfg.get('ui_delete_sec', 0))}с", f"adm:auto:ask:{chat_id}:ui_delete_sec"),
             btn(f"{CFG_LABELS['ui_kb_remove_sec']}: {int(cfg.get('ui_kb_remove_sec', 0))}с", f"adm:auto:ask:{chat_id}:ui_kb_remove_sec")],
            [btn(f"{CFG_LABELS['duel_open_sec']}: {int(cfg.get('duel_open_sec', 0))}с", f"adm:auto:ask:{chat_id}:duel_open_sec"),
             btn(f"{CFG_LABELS['rps_choice_sec']}: {int(cfg.get('rps_choice_sec', 0))}с", f"adm:auto:ask:{chat_id}:rps_choice_sec")],
            [btn("➡️ Дальше", f"adm:auto:{chat_id}:2"), btn("↩️ Назад", f"adm:home:{chat_id}")],
            [btn("❌ Закрыть", "adm:close")],
        ]
        await safe_edit_text(q, "🧹 <b>Автоудаление</b> (1/2)\nТайминги:", markup=kb(rows))
        return

    rows = [
        [btn(f"{CFG_LABELS['settle_open_sec']}: {int(cfg.get('settle_open_sec', 0))}с", f"adm:auto:ask:{chat_id}:settle_open_sec"),
         btn(f"{CFG_LABELS['settle_delete_sec']}: {int(cfg.get('settle_delete_sec', 0))}с", f"adm:auto:ask:{chat_id}:settle_delete_sec")],
        [btn(f"{CFG_LABELS['settle_kb_remove_sec']}: {int(cfg.get('settle_kb_remove_sec', 0))}с", f"adm:auto:ask:{chat_id}:settle_kb_remove_sec"),
         btn(f"{CFG_LABELS['scam_msg_delete_sec']}: {int(cfg.get('scam_msg_delete_sec', 0))}с", f"adm:auto:ask:{chat_id}:scam_msg_delete_sec")],
        [btn(f"{CFG_LABELS['result_delay_sec']}: {int(cfg.get('result_delay_sec', 2))}с", f"adm:auto:ask:{chat_id}:result_delay_sec"),
         btn("⬅️ Назад", f"adm:auto:{chat_id}:1")],
        [btn("↩️ Меню", f"adm:home:{chat_id}"), btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "🧹 <b>Автоудаление</b> (2/2)\nSettlement/другое:", markup=kb(rows))


async def show_diag(q, chat_id: int) -> None:
    st = await STORE.get_chat(chat_id)
    if not st:
        return
    cfg = st["config"]
    admins = st.get("admins") or []
    banned = st.get("banned") or []
    scammers = st.get("scammers") or []
    stats_count = len(st.get("stats") or {})
    duels_count = len(st.get("duels") or {})
    settles_count = len(st.get("settlements") or {})
    uptime = now_ts() - STARTED_AT

    text = (
        "🧪 <b>Диагностика</b>\n\n"
        f"🆔 Чат: <code>{chat_id}</code>\n"
        f"📌 Название: <b>{st.get('title') or ''}</b>\n\n"
        f"👑 Админы: <b>{len(admins)}</b>\n"
        f"🚫 Бан: <b>{len(banned)}</b>\n"
        f"🧨 Скамеры: <b>{len(scammers)}</b>\n"
        f"📊 Стата: <b>{stats_count}</b>\n"
        f"⚔️ Дуэли активные: <b>{duels_count}</b>\n"
        f"💳 Оплаты активные: <b>{settles_count}</b>\n\n"
        f"⏱ Аптайм: <b>{uptime}с</b>\n\n"
        f"🎟 Ставки: {cfg.get('min_bet')}…{cfg.get('max_bet')}\n"
        f"🎮 Игры: Кубик={onoff(cfg['games'].get('dice'))}, Дартс={onoff(cfg['games'].get('darts'))}, РПС={onoff(cfg['games'].get('rps'))}\n"
    )
    await safe_edit_text(q, text, markup=admin_back_kb(chat_id))


async def show_reset_menu(q, chat_id: int) -> None:
    st = await STORE.get_chat(chat_id)
    if not st:
        return
    pol = st.get("reset_policy") or {}
    for k, v in DEFAULT_RESET_POLICY.items():
        pol.setdefault(k, v)

    def t(key: str, label: str) -> InlineKeyboardButton:
        return btn(f"{label}: {onoff(bool(pol.get(key)))}", f"adm:reset:t:{chat_id}:{key}")

    rows = [
        [t("clear_duels", "Дуэли"), t("clear_settlements", "Оплаты")],
        [t("clear_stats", "Стата"), t("clear_banned", "Бан")],
        [t("clear_scammers", "Скамеры"), t("clear_settings", "Настр.")],
        [t("clear_admins", "Админы"), btn("⚠️ Сброс", f"adm:reset:go:{chat_id}")],
        [btn("↩️ Назад", f"adm:home:{chat_id}"), btn("❌ Закрыть", "adm:close")],
    ]
    await safe_edit_text(q, "♻️ <b>Сброс чата</b>\nВыберите что чистить:", markup=kb(rows))


async def ask_input(q, context: ContextTypes.DEFAULT_TYPE, *, target_chat_id: int, action: str, prompt: str) -> None:
    context.user_data["pending_input"] = {
        "from_chat_id": q.message.chat.id,
        "target_chat_id": target_chat_id,
        "action": action,
        "created_at": now_ts(),
    }
    await safe_edit_text(q, f"⌨️ <b>Ввод</b>\n{prompt}\n\nОтмена: напишите «отмена»", markup=kb([[btn("❌ Отмена", f"adm:home:{target_chat_id}")]]))


async def cb_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.message:
        return
    user = q.from_user
    chat = q.message.chat
    if not user or not chat:
        return

    data = q.data

    # noop
    if data == "adm:noop":
        await safe_answer(q, "…")
        return

    # close
    if data == "adm:close":
        await safe_answer(q, "✅")
        await safe_edit_kb(context.bot, chat.id, q.message.message_id, None)
        return

    # DM open
    if data == "adm:dm":
        await safe_answer(q, "✅")
        await show_dm_chat_picker(update, context, user.id, page=0)
        return

    if data.startswith("adm:dm:page:"):
        try:
            page = int(data.split(":")[-1])
        except Exception:
            page = 0
        await safe_answer(q, "✅")
        await show_dm_chat_picker(update, context, user.id, page=page)
        return

    if data.startswith("adm:dm:chat:"):
        try:
            target_chat_id = int(data.split(":")[-1])
        except Exception:
            await safe_answer(q, "❗ Ошибка.", alert=True)
            return

        st = await STORE.get_chat(target_chat_id)
        if not st:
            await safe_answer(q, "⛔ Чат не найден.", alert=True)
            return
        if user.id != OWNER_ADMIN_ID and user.id not in (st.get("admins") or []):
            await safe_answer(q, "⛔ Нет доступа.", alert=True)
            return

        await safe_answer(q, "✅")
        title = st.get("title") or str(target_chat_id)
        await safe_edit_text(q, f"👑 <b>Админ-панель</b>\nЧат: <b>{title}</b>\nВыберите раздел:", markup=admin_main_kb(target_chat_id))
        return

    # ошибки (глобально)
    if data == "adm:errs":
        await safe_answer(q, "✅")
        errors = (STORE.data.get("errors") or [])[-ERRORS_KEEP:]
        if not errors:
            await safe_edit_text(q, "✅ Ошибок нет.", markup=kb([[btn("❌ Закрыть", "adm:close")]]))
            return
        lines = ["🧯 <b>Последние ошибки</b> (до 50):\n"]
        for e in errors:
            ts = e.get("ts")
            t = time.strftime("%d.%m %H:%M:%S", time.localtime(ts)) if ts else "?"
            lines.append(f"• <b>{t}</b> | {ru_err_type(e.get('type'))} | чат={e.get('chat_id')} | {e.get('text')}")
        await safe_edit_text(q, "\n".join(lines), markup=kb([[btn("🧹 Очистить", "adm:errs:clear"), btn("❌ Закрыть", "adm:close")]]))
        return

    if data == "adm:errs:clear":
        await safe_answer(q, "✅")
        # чистить может только владелец (безопаснее)
        if user.id != OWNER_ADMIN_ID:
            await safe_answer(q, "⛔ Только владелец.", alert=True)
            return
        STORE.data["errors"] = []
        STORE.mark_dirty()
        await safe_edit_text(q, "✅ Очищено.", markup=kb([[btn("❌ Закрыть", "adm:close")]]))
        return

    # экспорт
    if data == "adm:exp":
        await safe_answer(q, "📤")
        if user.id != OWNER_ADMIN_ID:
            await safe_answer(q, "⛔ Только владелец.", alert=True)
            return
        await STORE.save()
        try:
            await context.bot.send_document(chat_id=chat.id, document=STATE_PATH.open("rb"), filename="state.json", caption="📤 state.json")
        except Exception as e:
            await safe_answer(q, f"❗ Не удалось: {e}", alert=True)
        return

        # ниже — админ-действия, привязанные к конкретному чату

    parts = data.split(":")
    if len(parts) < 2:
        await safe_answer(q, "❗ Неизвестно.", alert=True)
        return

    section = parts[1]
    target_chat_id: Optional[int] = None
    sub: List[str] = []

    try:
        if section == "home":
            target_chat_id = int(parts[2])
            sub = parts[3:]

        elif section == "g":
            if len(parts) >= 4 and parts[2] == "t":
                target_chat_id = int(parts[3])
                sub = ["t"] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]

        elif section == "bet":
            if len(parts) >= 4 and parts[2] in ("adj", "set"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]

        elif section == "ban":
            if len(parts) >= 4 and parts[2] in ("ask", "list"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]

        elif section == "scam":
            if len(parts) >= 4 and parts[2] in ("ask", "list"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]

        elif section == "admins":
            if len(parts) >= 4 and parts[2] in ("ask", "list"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]

        elif section == "auto":
            if len(parts) >= 4 and parts[2] in ("t", "ask"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]  # тут может быть page

        elif section == "diag":
            target_chat_id = int(parts[2])
            sub = parts[3:]

        elif section == "reset":
            if len(parts) >= 4 and parts[2] in ("t", "go", "do"):
                target_chat_id = int(parts[3])
                sub = [parts[2]] + parts[4:]
            else:
                target_chat_id = int(parts[2])
                sub = parts[3:]  # например "1"

        else:
            await safe_answer(q, "❗ Неизвестно.", alert=True)
            return

    except Exception:
        await safe_answer(q, "❗ Ошибка чата.", alert=True)
        return

    if target_chat_id is None:
        await safe_answer(q, "❗ Ошибка чата.", alert=True)
        return

    st0 = await STORE.get_chat(target_chat_id)
    if not st0:
        await safe_answer(q, "⛔ Чат не найден.", alert=True)
        return

    st = await STORE.ensure_chat(target_chat_id, st0.get("title") or "")
    if not is_admin_in_chat_state(st, user.id):
        await safe_answer(q, "⛔ Только админ.", alert=True)
        return

    # -------- обработка разделов --------

    if section == "home":
        await safe_answer(q, "✅")
        await safe_edit_text(q, "👑 <b>Админ-панель</b>\nВыберите раздел:", markup=admin_main_kb(target_chat_id))
        return

    if section == "g":
        if sub and sub[0] == "t" and len(sub) >= 2:
            game = sub[1]
            lock = get_chat_lock(target_chat_id)
            async with lock:
                st = await STORE.get_chat(target_chat_id)
                if not st:
                    return
                st["config"]["games"][game] = not bool(st["config"]["games"].get(game, False))
                STORE.mark_dirty()
            await safe_answer(q, "✅")
        else:
            await safe_answer(q, "✅")
        await show_games_menu(q, target_chat_id)
        return

    if section == "bet":
        if sub and sub[0] == "adj" and len(sub) >= 3:
            which = sub[1]
            delta_s = sub[2]
            try:
                delta = int(delta_s.replace("+", ""))
            except Exception:
                delta = 0
            lock = get_chat_lock(target_chat_id)
            async with lock:
                st = await STORE.get_chat(target_chat_id)
                if not st:
                    return
                cfg = st["config"]
                if which == "min":
                    cfg["min_bet"] = max(1, int(cfg.get("min_bet", 1)) + delta)
                    cfg["min_bet"] = min(int(cfg["min_bet"]), int(cfg.get("max_bet", 100)))
                else:
                    cfg["max_bet"] = max(1, int(cfg.get("max_bet", 100)) + delta)
                    cfg["max_bet"] = max(int(cfg["max_bet"]), int(cfg.get("min_bet", 1)))
                STORE.mark_dirty()
            await safe_answer(q, "✅")
            await show_bet_menu(q, target_chat_id)
            return

        if sub and sub[0] == "set" and len(sub) >= 2:
            which = sub[1]
            await safe_answer(q, "⌨️")
            await ask_input(q, context, target_chat_id=target_chat_id, action=f"set_bet_{which}", prompt="Введите число:")
            return

        await safe_answer(q, "✅")
        await show_bet_menu(q, target_chat_id)
        return

    if section == "ban":
        if sub and sub[0] == "ask" and len(sub) >= 2:
            act = sub[1]
            await safe_answer(q, "⌨️")
            prompt = "Введите айди для бана:" if act == "ban" else "Введите айди для разбана:"
            await ask_input(q, context, target_chat_id=target_chat_id, action=act, prompt=prompt)
            return

        if sub and sub[0] == "list":
            await safe_answer(q, "✅")
            st = await STORE.get_chat(target_chat_id)
            ids = st.get("banned") or []
            if not ids:
                txt = "🚫 <b>Бан</b>\nСписок пуст."
            else:
                mentions = [await mention_by_id(context.bot, target_chat_id, int(uid), st) for uid in ids[:50]]
                txt = "🚫 <b>Бан</b>\n" + "\n".join(f"• {m}" for m in mentions)
            await safe_edit_text(q, txt, markup=admin_back_kb(target_chat_id))
            return

        await safe_answer(q, "✅")
        await show_ban_menu(q, target_chat_id)
        return

    if section == "scam":
        if sub and sub[0] == "ask" and len(sub) >= 2:
            act = sub[1]
            await safe_answer(q, "⌨️")
            prompt = "Введите айди чтобы пометить СКАМЕР:" if act == "add" else "Введите айди чтобы снять СКАМЕР:"
            await ask_input(q, context, target_chat_id=target_chat_id, action=f"scam_{act}", prompt=prompt)
            return

        if sub and sub[0] == "list":
            await safe_answer(q, "✅")
            st = await STORE.get_chat(target_chat_id)
            ids = st.get("scammers") or []
            if not ids:
                txt = "🧨 <b>Скамер</b>\nСписок пуст."
            else:
                mentions = [await mention_by_id(context.bot, target_chat_id, int(uid), st) for uid in ids[:50]]
                txt = "🧨 <b>Скамер</b>\n" + "\n".join(f"• {m}" for m in mentions)
            await safe_edit_text(q, txt, markup=admin_back_kb(target_chat_id))
            return

        await safe_answer(q, "✅")
        await show_scam_menu(q, target_chat_id)
        return

    if section == "admins":
        if sub and sub[0] == "ask" and len(sub) >= 2:
            act = sub[1]
            await safe_answer(q, "⌨️")
            prompt = "Введите айди чтобы добавить админа:" if act == "add" else "Введите айди чтобы удалить админа:"
            await ask_input(q, context, target_chat_id=target_chat_id, action=f"admin_{act}", prompt=prompt)
            return

        if sub and sub[0] == "list":
            await safe_answer(q, "✅")
            st = await STORE.get_chat(target_chat_id)
            ids = st.get("admins") or []
            if OWNER_ADMIN_ID not in ids:
                ids.append(OWNER_ADMIN_ID)
            mentions = [await mention_by_id(context.bot, target_chat_id, int(uid), st) for uid in ids[:50]]
            txt = "👑 <b>Админы</b>\n" + "\n".join(f"• {m}" for m in mentions)
            await safe_edit_text(q, txt, markup=admin_back_kb(target_chat_id))
            return

        await safe_answer(q, "✅")
        await show_admins_menu(q, target_chat_id)
        return

    if section == "auto":
        # sub: либо ["t", key] либо ["ask", key] либо ["2"] / [] и т.д.
        # определим страницу
        page = 1
        if sub and sub[0].isdigit():
            try:
                page = int(sub[0])
            except Exception:
                page = 1

        if sub and sub[0] == "t" and len(sub) >= 2:
            key = sub[1]
            lock = get_chat_lock(target_chat_id)
            async with lock:
                st = await STORE.get_chat(target_chat_id)
                if not st:
                    return
                st["config"][key] = not bool(st["config"].get(key, False))
                STORE.mark_dirty()
            await safe_answer(q, "✅")
            # после тумблера возвращаемся на 1 страницу (или текущую)
            page = 1

        if sub and sub[0] == "ask" and len(sub) >= 2:
            key = sub[1]
            await safe_answer(q, "⌨️")
            label = CFG_LABELS.get(key, key)
            await ask_input(q, context, target_chat_id=target_chat_id, action=f"set_cfg:{key}", prompt=f"Введите число (сек) для «{label}»:")
            return

        await safe_answer(q, "✅")
        await show_auto_menu(q, target_chat_id, page=page)
        return

    if section == "diag":
        await safe_answer(q, "✅")
        await show_diag(q, target_chat_id)
        return

    if section == "reset":
        if sub and sub[0] == "t" and len(sub) >= 2:
            key = sub[1]
            lock = get_chat_lock(target_chat_id)
            async with lock:
                st = await STORE.get_chat(target_chat_id)
                if not st:
                    return
                pol = st.get("reset_policy") or {}
                pol[key] = not bool(pol.get(key, False))
                st["reset_policy"] = pol
                STORE.mark_dirty()
            await safe_answer(q, "✅")
            await show_reset_menu(q, target_chat_id)
            return

        if sub and sub[0] == "go":
            await safe_answer(q, "⚠️")
            rows = [[btn("✅ Да, сброс", f"adm:reset:do:{target_chat_id}"), btn("❌ Отмена", f"adm:reset:{target_chat_id}:1")]]
            await safe_edit_text(q, "⚠️ <b>Подтвердите сброс</b>", markup=kb(rows))
            return

        if sub and sub[0] == "do":
            lock = get_chat_lock(target_chat_id)
            async with lock:
                st = await STORE.get_chat(target_chat_id)
                if not st:
                    return
                pol = st.get("reset_policy") or {}
                if pol.get("clear_duels", True):
                    st["duels"] = {}
                if pol.get("clear_settlements", True):
                    st["settlements"] = {}
                if pol.get("clear_stats", False):
                    st["stats"] = {}
                if pol.get("clear_banned", False):
                    st["banned"] = []
                if pol.get("clear_scammers", False):
                    st["scammers"] = []
                if pol.get("clear_admins", False):
                    st["admins"] = [OWNER_ADMIN_ID]
                if pol.get("clear_settings", False):
                    st["config"] = json.loads(json.dumps(DEFAULT_CHAT_CONFIG))
                STORE.mark_dirty()
            await safe_answer(q, "✅")
            await safe_edit_text(q, "♻️ <b>Сброс выполнен</b>", markup=admin_main_kb(target_chat_id))
            return

        await safe_answer(q, "✅")
        await show_reset_menu(q, target_chat_id)
        return

    # fallback
    await safe_answer(q, "❗ Неизвестно.", alert=True)


# =========================
# Текстовый ввод (ставка/админ)
# =========================

async def on_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if user.is_bot:
        return
    text = (msg.text or "").strip()

    # 1) Ввод админки
    pending = context.user_data.get("pending_input")
    if pending and pending.get("from_chat_id") == chat.id:
        # таймаут 5 мин
        if now_ts() - int(pending.get("created_at", now_ts())) > 300:
            context.user_data.pop("pending_input", None)
            await msg.reply_text("⏳ Время ввода вышло.")
            return

        if text.lower() == "отмена":
            context.user_data.pop("pending_input", None)
            await msg.reply_text("✅ Отменено.")
            return

        try:
            val = int(text)
        except Exception:
            await msg.reply_text("❗ Нужно число. Попробуйте ещё раз.")
            return

        target_chat_id = int(pending.get("target_chat_id"))
        action = str(pending.get("action") or "")
        context.user_data.pop("pending_input", None)

        st0 = await STORE.get_chat(target_chat_id)
        if not st0:
            await msg.reply_text("❗ Чат не найден.")
            return
        st = await STORE.ensure_chat(target_chat_id, st0.get("title") or "")
        if not is_admin_in_chat_state(st, user.id):
            await msg.reply_text("⛔ Нет доступа.")
            return

        lock = get_chat_lock(target_chat_id)
        async with lock:
            st = await STORE.get_chat(target_chat_id)
            if not st:
                await msg.reply_text("❗ Чат не найден.")
                return

            if action == "ban":
                if val == OWNER_ADMIN_ID:
                    await msg.reply_text("⚠️ Нельзя забанить владельца.")
                    return
                if val not in (st.get("banned") or []):
                    st.setdefault("banned", []).append(val)
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"🚫 Забанен: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "unban":
                st["banned"] = [x for x in (st.get("banned") or []) if int(x) != val]
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"✅ Разбанен: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "scam_add":
                if val not in (st.get("scammers") or []):
                    st.setdefault("scammers", []).append(val)
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"🧨 СКАМЕР: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "scam_del":
                st["scammers"] = [x for x in (st.get("scammers") or []) if int(x) != val]
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"✅ Снят СКАМЕР: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "admin_add":
                if val not in (st.get("admins") or []):
                    st.setdefault("admins", []).append(val)
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"👑 Админ добавлен: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "admin_del":
                if val == OWNER_ADMIN_ID:
                    await msg.reply_text("⚠️ Нельзя удалить владельца.")
                    return
                st["admins"] = [x for x in (st.get("admins") or []) if int(x) != val]
                STORE.mark_dirty()
                m = await mention_by_id(context.bot, target_chat_id, val, st)
                await msg.reply_text(f"➖ Админ удалён: {m}", parse_mode=ParseMode.HTML)
                return

            if action == "set_bet_min":
                cfg = st["config"]
                cfg["min_bet"] = max(1, val)
                if cfg["min_bet"] > cfg["max_bet"]:
                    cfg["max_bet"] = cfg["min_bet"]
                STORE.mark_dirty()
                await msg.reply_text(f"🎟 Мин ставка = {cfg['min_bet']}")
                return

            if action == "set_bet_max":
                cfg = st["config"]
                cfg["max_bet"] = max(1, val)
                if cfg["max_bet"] < cfg["min_bet"]:
                    cfg["min_bet"] = cfg["max_bet"]
                STORE.mark_dirty()
                await msg.reply_text(f"🎟 Макс ставка = {cfg['max_bet']}")
                return

            if action.startswith("set_cfg:"):
                key = action.split(":", 1)[1]
                cfg = st["config"]
                if key == "result_delay_sec":
                    cfg[key] = clamp_int(val, 1, 5)
                else:
                    cfg[key] = max(0, val)
                STORE.mark_dirty()
                label = CFG_LABELS.get(key, key)
                await msg.reply_text(f"✅ {label} = {cfg[key]}с")
                return

        await msg.reply_text("❗ Неизвестное действие.")
        return

    # 2) Ввод своей ставки из меню
    pending_bet = context.user_data.get("pending_game_bet")
    if pending_bet and pending_bet.get("from_chat_id") == chat.id and is_group_chat(chat.type):
        if now_ts() - int(pending_bet.get("created_at", now_ts())) > 300:
            context.user_data.pop("pending_game_bet", None)
            await msg.reply_text("⏳ Время ввода вышло.")
            return
        if text.lower() == "отмена":
            context.user_data.pop("pending_game_bet", None)
            await msg.reply_text("✅ Отменено.")
            return
        try:
            bet = int(text)
        except Exception:
            await msg.reply_text("❗ Нужно число. Попробуйте ещё раз.")
            return
        game = str(pending_bet.get("game"))
        context.user_data.pop("pending_game_bet", None)
        # создаём дуэль
        await create_duel(update, context, game=game, bet=bet)
        return


# =========================
# Сборка приложения / main
# =========================

def build_app(token: str) -> Application:
    request = HTTPXRequest(connect_timeout=10.0, read_timeout=25.0, write_timeout=25.0, pool_timeout=25.0)
    get_updates_request = HTTPXRequest(connect_timeout=10.0, read_timeout=45.0, write_timeout=25.0, pool_timeout=25.0)

    app = (
        ApplicationBuilder()
        .token(token)
        .request(request)
        .get_updates_request(get_updates_request)
        .build()
    )

    # команды
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("kub", cmd_kub))
    app.add_handler(CommandHandler("darts", cmd_darts))
    app.add_handler(CommandHandler("rps", cmd_rps))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("errors", cmd_errors))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    # callbacks
    app.add_handler(CallbackQueryHandler(cb_duel_accept, pattern=r"^duel:acc:"))
    app.add_handler(CallbackQueryHandler(cb_settlement, pattern=r"^set:(paid|unpaid):"))
    app.add_handler(CallbackQueryHandler(cb_rps_pick, pattern=r"^rps:pick:"))
    app.add_handler(CallbackQueryHandler(cb_menu, pattern=r"^m:"))
    app.add_handler(CallbackQueryHandler(cb_admin, pattern=r"^adm:"))

    # текстовый ввод
    app.add_handler(MessageHandler(filters.TEXT & ~filters.StatusUpdate.ALL, on_text_router))

    app.add_error_handler(on_error)

    return app


def main() -> None:
    setup_logging()
    acquire_lock_or_exit()

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print('❗ Укажи токен: export BOT_TOKEN="..."')
        release_lock()
        sys.exit(1)

    STORE.load_sync()
    logger.info("State загружен. Чатов=%s", len(STORE.data.get("chats") or {}))

    backoff = 2
    max_backoff = 60

    try:
        while True:
            try:
                app = build_app(token)

                # На Termux иногда сигналы работают странно — не мешаем run_polling
                logger.info("Запуск polling...")
                app.run_polling(
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                    close_loop=False,
                    poll_interval=1.2,
                    timeout=25,
                    stop_signals=(signal.SIGINT, signal.SIGTERM),
                )
                logger.info("Остановлен нормально.")
                break

            except (NetworkError, TimedOut, RetryAfter) as e:
                logger.error("Проблема сети: %s. Перезапуск через %sс", e, backoff)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
                continue

            except KeyboardInterrupt:
                logger.info("Остановка: Ctrl+C")
                break

            except Exception as e:
                logger.exception("Фатальная ошибка: %s", e)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
                continue

    finally:
        try:
            STORE.save_sync()
        except Exception:
            pass
        release_lock()


if __name__ == "__main__":
    main()
