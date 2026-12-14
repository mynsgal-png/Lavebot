import asyncio
from collections import deque
from datetime import datetime, timezone, timedelta
import html
import logging
import os
import random
import sqlite3
import time

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyParameters,
)

# === НАСТРОЙКИ ===
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TOKEN")
)
if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN! Проверь поле Bot Token в Bothost.")

ADMIN_ID = 6617369146
EXCLUDE_ADMIN = True
MIN_TEXT_LEN = 5
MSK = timezone(timedelta(hours=3))

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

BOT_USERNAME = ""

# Память таймеров, дропов и антифлуда
giveaway_tasks: dict[tuple[int, int], asyncio.Task] = {}
hold_tasks: dict[tuple[int, int], asyncio.Task] = {}
seen_media_groups: dict[str, float] = {}
last_user_text: dict[tuple[int, int], str] = {}
last_weekly_msg_ts: dict[tuple[int, int], float] = {}
last_board_edit: dict[tuple[int, int], float] = {}

# Для внезапных аирдропов в чате
chat_recent_ts: dict[int, deque] = {}
chat_msg_counter: dict[int, int] = {}
last_drop_ts: dict[int, float] = {}
active_drops: dict[str, dict] = {}
drop_seq = 0

# === БАЗА ДАННЫХ ===
conn = sqlite3.connect("lavebot.db")
cur = conn.cursor()

cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cur.execute("""
CREATE TABLE IF NOT EXISTS daily_budget (
    day_key TEXT PRIMARY KEY,
    spent INTEGER DEFAULT 0
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS post_events (
    chat_id INTEGER,
    post_msg_id INTEGER,
    post_seq INTEGER DEFAULT 0,
    announce_msg_id INTEGER DEFAULT 0,
    giveaway_enabled INTEGER DEFAULT 1,
    giveaway_prize INTEGER DEFAULT 1000000,
    giveaway_end_ts INTEGER DEFAULT 0,
    giveaway_done INTEGER DEFAULT 0,
    first_enabled INTEGER DEFAULT 1,
    first_prize INTEGER DEFAULT 3000000,
    first_done INTEGER DEFAULT 0,
    first_winner TEXT DEFAULT '',
    hold_enabled INTEGER DEFAULT 1,
    hold_prize INTEGER DEFAULT 4000000,
    hold_seconds INTEGER DEFAULT 299,
    hold_user_id INTEGER DEFAULT 0,
    hold_username TEXT DEFAULT '',
    hold_full_name TEXT DEFAULT '',
    hold_msg_id INTEGER DEFAULT 0,
    hold_end_ts INTEGER DEFAULT 0,
    hold_done INTEGER DEFAULT 0,
    hold_winner TEXT DEFAULT '',
    sniper_enabled INTEGER DEFAULT 1,
    sniper_prize INTEGER DEFAULT 2000000,
    sniper_target INTEGER DEFAULT 0,
    sniper_done INTEGER DEFAULT 0,
    sniper_winner TEXT DEFAULT '',
    valid_comments INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, post_msg_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS post_participants (
    chat_id INTEGER,
    post_msg_id INTEGER,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    PRIMARY KEY (chat_id, post_msg_id, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS user_streaks (
    chat_id INTEGER,
    user_id INTEGER,
    last_post_seq INTEGER DEFAULT 0,
    streak INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS weekly_activity (
    chat_id INTEGER,
    week_key TEXT,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    msg_count INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, week_key, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS weekly_payouts (
    chat_id INTEGER,
    week_key TEXT,
    paid_at INTEGER,
    PRIMARY KEY (chat_id, week_key)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS known_users (
    user_id INTEGER PRIMARY KEY,
    username TEXT DEFAULT '',
    full_name TEXT DEFAULT '',
    first_seen INTEGER DEFAULT 0
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS referrals (
    invitee_id INTEGER PRIMARY KEY,
    inviter_id INTEGER NOT NULL,
    status TEXT DEFAULT 'pending',
    msgs_count INTEGER DEFAULT 0,
    last_msg_ts INTEGER DEFAULT 0,
    reward_amount INTEGER DEFAULT 0,
    created_at INTEGER DEFAULT 0
)
""")
conn.commit()


def ensure_columns():
    """Автомиграция таблицы post_events при обновлении поверх старой БД."""
    cur.execute("PRAGMA table_info(post_events)")
    existing = {row[1] for row in cur.fetchall()}
    needed = {
        "post_seq": "INTEGER DEFAULT 0",
        "announce_msg_id": "INTEGER DEFAULT 0",
        "first_winner": "TEXT DEFAULT ''",
        "hold_winner": "TEXT DEFAULT ''",
        "sniper_enabled": "INTEGER DEFAULT 1",
        "sniper_prize": "INTEGER DEFAULT 2000000",
        "sniper_target": "INTEGER DEFAULT 0",
        "sniper_done": "INTEGER DEFAULT 0",
        "sniper_winner": "TEXT DEFAULT ''",
        "valid_comments": "INTEGER DEFAULT 0",
    }
    for col, col_def in needed.items():
        if col not in existing:
            cur.execute(f"ALTER TABLE post_events ADD COLUMN {col} {col_def}")
    conn.commit()


ensure_columns()


# === УТИЛИТЫ ===
def get_setting(key: str, default):
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    if not row:
        return default
    if isinstance(default, bool):
        return row[0] == "1"
    return type(default)(row[0])


def set_setting(key: str, value):
    val = "1" if value is True else ("0" if value is False else str(value))
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, val))
    conn.commit()


def current_day_key() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d")


def current_week_key() -> str:
    iso = datetime.now(MSK).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def fmt_num(n: int) -> str:
    return f"{int(n):,}".replace(",", ".")


def fmt_sec(sec: int) -> str:
    m, s = divmod(max(0, int(sec)), 60)
    if m and s:
        return f"{m} мин {s} сек"
    if m:
        return f"{m} мин"
    return f"{s} сек"


def user_tag(uid: int, username: str, full_name: str) -> str:
    if username:
        return f"@{html.escape(username)}"
    return f'<a href="tg://user?id={uid}">{html.escape(full_name or "Участник")}</a>'


def parse_int(text: str) -> int | None:
    clean = text.replace(" ", "").replace(".", "").replace(",", "").strip()
    return int(clean) if clean.isdigit() and int(clean) > 0 else None


def get_daily_spent(day_key: str | None = None) -> int:
    day = day_key or current_day_key()
    cur.execute("SELECT spent FROM daily_budget WHERE day_key = ?", (day,))
    row = cur.fetchone()
    return row[0] if row else 0


def get_budget_left(day_key: str | None = None) -> int:
    limit = get_setting("daily_limit", 45_000_000)
    return max(0, limit - get_daily_spent(day_key))


def try_spend_budget(amount: int, allow_partial: bool = False) -> int:
    """Атомарно списывает сумму из дневного лимита 45 млн."""
    if amount <= 0:
        return 0
    day = current_day_key()
    left = get_budget_left(day)
    if left <= 0:
        return 0
    if amount > left:
        if not allow_partial:
            return 0
        actual = left
    else:
        actual = amount
    cur.execute(
        "INSERT INTO daily_budget (day_key, spent) VALUES (?, ?) "
        "ON CONFLICT(day_key) DO UPDATE SET spent = spent + ?",
        (day, actual, actual),
    )
    conn.commit()
    return actual


def weighted_sample_unique(items: list, weights: list[int], k: int) -> list:
    pool = list(zip(items, weights))
    chosen = []
    for _ in range(min(k, len(pool))):
        total = sum(w for _, w in pool)
        r = random.uniform(0, total)
        upto = 0.0
        idx = 0
        for i, (_, w) in enumerate(pool):
            upto += w
            if upto >= r:
                idx = i
                break
        chosen.append(pool.pop(idx)[0])
    return chosen


def get_user_info(uid: int) -> tuple[str, str]:
    cur.execute("SELECT username, full_name FROM known_users WHERE user_id = ?", (uid,))
    row = cur.fetchone()
    return (row[0], row[1]) if row else ("", f"ID {uid}")


def save_known_user(uid: int, username: str, full_name: str):
    cur.execute(
        "INSERT INTO known_users (user_id, username, full_name, first_seen) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, full_name = excluded.full_name",
        (uid, username, full_name, int(time.time())),
    )
    conn.commit()


def streak_multiplier(streak: int) -> int:
    if streak >= 5:
        return 3
    if streak >= 3:
        return 2
    return 1


def gw_short_progress(valid_comments: int) -> str:
    if valid_comments < 20:
        return f"{valid_comments}/20 до 2-х призов"
    if valid_comments < 40:
        return f"{valid_comments}/40 до 3-х призов"
    return f"{valid_comments} 🔥 (макс. банк!)"


def gw_board_progress(valid_comments: int, base_prize: int) -> str:
    if valid_comments < 20:
        return f"комм: <b>{valid_comments}/20</b> (сейчас 1 приз × {fmt_num(base_prize)}; на 20 комм. → 2 приза)"
    if valid_comments < 40:
        return f"комм: <b>{valid_comments}/40</b> (сейчас 2 приза × {fmt_num(base_prize)}; на 40 комм. → 3 × {fmt_num(int(base_prize * 1.5))})"
    return f"комм: <b>{valid_comments} 🔥</b> (макс. банк: 3 приза × {fmt_num(int(base_prize * 1.5))})"


async def safe_reply(chat_id: int, reply_to_id: int, text: str) -> Message | None:
    try:
        return await bot.send_message(
            chat_id,
            text,
            reply_parameters=ReplyParameters(
                message_id=reply_to_id,
                allow_sending_without_reply=True,
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(f"Ошибка отправки сообщения в чат {chat_id}: {e}")
        return None


async def notify_admin_winner(title: str, prize: int, uid: int, username: str, full_name: str, extra: str = ""):
    tag = user_tag(uid, username, full_name)
    uname_hint = f" (@{html.escape(username)})" if username else ""
    left = get_budget_left()
    limit = get_setting("daily_limit", 45_000_000)
    extra_line = f" ({html.escape(extra)})" if extra else ""
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🏆 <b>{html.escape(title)}</b>{extra_line}\n\n"
            f"Победитель: {tag}{uname_hint} (ID: <code>{uid}</code>)\n"
            f"Приз: <b>{fmt_num(prize)} $LAVE$</b>\n"
            f"Остаток дневного лимита: <b>{fmt_num(left)} / {fmt_num(limit)}</b>\n\n"
            f"Команда для выдачи:\n<code>!send {prize} lave</code>",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(f"Не удалось уведомить админа: {e}")


# === ЖИВОЕ ТАБЛО СТАТУСА ПОД ПОСТОМ ===
def build_post_board_text(chat_id: int, post_msg_id: int) -> str | None:
    cur.execute(
        """
        SELECT giveaway_enabled, giveaway_prize, giveaway_end_ts, giveaway_done,
               first_enabled, first_prize, first_done, first_winner,
               hold_enabled, hold_prize, hold_seconds, hold_user_id, hold_username, hold_full_name, hold_end_ts, hold_done, hold_winner,
               sniper_enabled, sniper_prize, sniper_done, sniper_winner,
               valid_comments
        FROM post_events
        WHERE chat_id = ? AND post_msg_id = ?
        """,
        (chat_id, post_msg_id),
    )
    row = cur.fetchone()
    if not row:
        return None

    (
        gw_en, gw_prize, gw_end, gw_done,
        f_en, f_prize, f_done, f_win,
        h_en, h_prize, h_sec, h_uid, h_uname, h_fname, h_end, h_done, h_win,
        s_en, s_prize, s_done, s_win,
        v_cnt,
    ) = row

    cur.execute("SELECT COUNT(*) FROM post_participants WHERE chat_id = ? AND post_msg_id = ?", (chat_id, post_msg_id))
    p_cnt = cur.fetchone()[0]
    now = int(time.time())

    lines = ["🔥 <b>РАЗДАЧИ $LAVE$ ПОД ЭТИМ ПОСТОМ</b>\n"]
    any_active = False

    if f_en:
        if f_done:
            lines.append(f"⚡️ <b>1-й коммент ({fmt_num(f_prize)}):</b> ✅ забрал {f_win or 'участник'}")
        else:
            any_active = True
            lines.append(f"⚡️ <b>1-й коммент:</b> 🟢 свободно — <b>{fmt_num(f_prize)} $LAVE$</b>")

    if h_en:
        if h_done:
            lines.append(f"👑 <b>Не перебьют {fmt_sec(h_sec)} ({fmt_num(h_prize)}):</b> ✅ выиграл {h_win or 'участник'}")
        elif h_uid:
            any_active = True
            left_h = max(0, h_end - now)
            leader = user_tag(h_uid, h_uname, h_fname)
            lines.append(
                f"👑 <b>Не перебьют {fmt_sec(h_sec)} ({fmt_num(h_prize)}):</b> ⏳ лидирует {leader} "
                f"(~{fmt_sec(left_h)} — перебей!)"
            )
        else:
            any_active = True
            lines.append(
                f"👑 <b>Не перебьют {fmt_sec(h_sec)}:</b> 🟢 напиши и удержи последний коммент — <b>{fmt_num(h_prize)} $LAVE$</b>"
            )

    if s_en:
        if s_done:
            lines.append(f"🎯 <b>Снайпер ({fmt_num(s_prize)}):</b> ✅ поймал {s_win or 'участник'}")
        else:
            any_active = True
            lines.append(f"🎯 <b>Снайпер (10–30 комм.):</b> 🟢 ждёт секретный номер — <b>{fmt_num(s_prize)} $LAVE$</b>")

    if gw_en:
        if gw_done:
            lines.append(f"🎲 <b>Рандом «Раскачай банк»:</b> ✅ завершён (участников: {p_cnt}, комм.: {v_cnt})")
        else:
            any_active = True
            left_g = max(0, gw_end - now)
            lines.append(
                f"🎲 <b>Рандом «Раскачай банк» (итоги через ~{fmt_sec(left_g)}):</b>\n"
                f"   └ Участников: <b>{p_cnt}</b> | {gw_board_progress(v_cnt, gw_prize)}\n"
                f"   └ <i>Достаточно 1 коммента для участия! Стрик постов даёт шанс x2/x3.</i>"
            )

    if any_active:
        lines.append(f"\n<i>Засчитываются тексты от {MIN_TEXT_LEN} символов (без точек и дублей). Пиши 👇</i>")
    else:
        lines.append("\n✅ <i>Все раздачи под этим постом завершены.</i>")

    return "\n".join(lines)


async def update_post_board(chat_id: int, post_msg_id: int, force: bool = False):
    key = (chat_id, post_msg_id)
    now = time.time()
    if not force and (now - last_board_edit.get(key, 0) < 5):
        return

    cur.execute("SELECT announce_msg_id FROM post_events WHERE chat_id = ? AND post_msg_id = ?", (chat_id, post_msg_id))
    row = cur.fetchone()
    if not row or not row[0]:
        return

    text = build_post_board_text(chat_id, post_msg_id)
    if not text:
        return

    last_board_edit[key] = now
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=row[0], parse_mode="HTML")
    except Exception:
        pass


# === ЗАВЕРШЕНИЕ РАНДОМ-РОЗЫГРЫША («РАСКАЧАЙ БАНК» + СТРИКИ) ===
async def finish_giveaway(chat_id: int, post_msg_id: int):
    giveaway_tasks.pop((chat_id, post_msg_id), None)

    cur.execute(
        "SELECT giveaway_prize, giveaway_done, valid_comments FROM post_events WHERE chat_id = ? AND post_msg_id = ?",
        (chat_id, post_msg_id),
    )
    row = cur.fetchone()
    if not row or row[1] == 1:
        return

    base_prize, _, valid_comments = row
    cur.execute(
        "UPDATE post_events SET giveaway_done = 1 WHERE chat_id = ? AND post_msg_id = ?",
        (chat_id, post_msg_id),
    )
    conn.commit()

    cur.execute(
        "SELECT user_id, username, full_name FROM post_participants WHERE chat_id = ? AND post_msg_id = ?",
        (chat_id, post_msg_id),
    )
    participants = cur.fetchall()

    if not participants:
        await safe_reply(
            chat_id,
            post_msg_id,
            "🎲 <b>Итоги РАНДОМ-розыгрыша:</b> под этим постом никто не оставил подходящий комментарий — приз остаётся в казне.",
        )
        await update_post_board(chat_id, post_msg_id, force=True)
        return

    if valid_comments >= 40:
        winners_target = 3
        prize_each = int(base_prize * 1.5)
        tier_label = f"🔥 Планка 40+ комментов пробита ({valid_comments}) — 3 случайных победителя с повышенным призом!"
    elif valid_comments >= 20:
        winners_target = 2
        prize_each = base_prize
        tier_label = f"⚡️ Планка 20+ комментов пробита ({valid_comments}) — сразу 2 случайных победителя!"
    else:
        winners_target = 1
        prize_each = base_prize
        tier_label = f"💬 Комментариев: {valid_comments} | 👥 Участников: {len(participants)}"

    weights = []
    streak_map = {}
    for uid, _, _ in participants:
        cur.execute("SELECT streak FROM user_streaks WHERE chat_id = ? AND user_id = ?", (chat_id, uid))
        srow = cur.fetchone()
        st = srow[0] if srow else 1
        streak_map[uid] = st
        weights.append(streak_multiplier(st))

    selected = weighted_sample_unique(participants, weights, winners_target)
    awarded_lines = []

    for uid, uname, fname in selected:
        actual = try_spend_budget(prize_each, allow_partial=True)
        if actual <= 0:
            break
        mult = streak_multiplier(streak_map[uid])
        mult_txt = f" (стрик x{mult})" if mult > 1 else ""
        awarded_lines.append(f"• {user_tag(uid, uname, fname)}{mult_txt} — <b>{fmt_num(actual)} $LAVE$</b>")
        await notify_admin_winner("Рандом-розыгрыш под постом", actual, uid, uname, fname, f"пост {post_msg_id}")

    await update_post_board(chat_id, post_msg_id, force=True)

    if not awarded_lines:
        await safe_reply(
            chat_id,
            post_msg_id,
            "⏳ Дневной лимит раздач (45.000.000 $LAVE$) на сегодня полностью исчерпан — ждём новый день в 00:00 МСК!",
        )
        return

    await safe_reply(
        chat_id,
        post_msg_id,
        f"🎲 <b>ИТОГИ РАНДОМ-РОЗЫГРЫША!</b>\n"
        f"{tier_label}\n\n"
        f"<b>Случайный выбор среди комментаторов:</b>\n" + "\n".join(awarded_lines),
    )


def schedule_giveaway(chat_id: int, post_msg_id: int, delay: float):
    key = (chat_id, post_msg_id)
    old = giveaway_tasks.get(key)
    if old and not old.done():
        old.cancel()

    async def runner():
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await finish_giveaway(chat_id, post_msg_id)
        except asyncio.CancelledError:
            pass

    giveaway_tasks[key] = asyncio.create_task(runner())


# === ЗАВЕРШЕНИЕ ИГРЫ «НЕ ПЕРЕБЬЮТ 4:59» ===
async def finish_hold_game(chat_id: int, post_msg_id: int):
    hold_tasks.pop((chat_id, post_msg_id), None)

    cur.execute(
        "SELECT hold_prize, hold_seconds, hold_user_id, hold_username, hold_full_name, hold_msg_id, hold_end_ts, hold_done "
        "FROM post_events WHERE chat_id = ? AND post_msg_id = ?",
        (chat_id, post_msg_id),
    )
    row = cur.fetchone()
    if not row:
        return

    prize, hold_sec, uid, uname, fname, msg_id, end_ts, done = row
    if done == 1 or uid == 0:
        return

    if time.time() < end_ts - 1:
        schedule_hold(chat_id, post_msg_id, end_ts - time.time())
        return

    tag = user_tag(uid, uname, fname)
    cur.execute(
        "UPDATE post_events SET hold_done = 1, hold_winner = ? WHERE chat_id = ? AND post_msg_id = ?",
        (tag, chat_id, post_msg_id),
    )
    conn.commit()
    await update_post_board(chat_id, post_msg_id, force=True)

    actual = try_spend_budget(prize, allow_partial=True)
    if actual <= 0:
        await safe_reply(
            chat_id,
            msg_id or post_msg_id,
            "⏳ Комментарий удержан, но дневной лимит раздач 45.000.000 $LAVE$ на сегодня уже исчерпан.",
        )
        return

    await safe_reply(
        chat_id,
        msg_id or post_msg_id,
        f"👑 <b>ПОБЕДА В ИГРЕ «{fmt_sec(hold_sec)}»!</b>\n"
        f"Комментарий {tag} никто не перебил!\n\n"
        f"Выигрыш: <b>{fmt_num(actual)} $LAVE$</b> 🔥",
    )
    await notify_admin_winner(f"Игра {fmt_sec(hold_sec)}", actual, uid, uname, fname, f"пост {post_msg_id}")


def schedule_hold(chat_id: int, post_msg_id: int, delay: float):
    key = (chat_id, post_msg_id)
    old = hold_tasks.get(key)
    if old and not old.done():
        old.cancel()

    async def runner():
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await finish_hold_game(chat_id, post_msg_id)
        except asyncio.CancelledError:
            pass

    hold_tasks[key] = asyncio.create_task(runner())


# === ВНЕЗАПНЫЙ АИРДРОП В ЧАТЕ ===
async def trigger_chat_airdrop(chat_id: int):
    global drop_seq
    prize = get_setting("drop_prize", 2_000_000)
    if get_budget_left() < prize:
        return

    drop_seq += 1
    did = f"{chat_id}_{drop_seq}_{int(time.time())}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text=f"⚡ Забрать {fmt_num(prize)} $LAVE$", callback_data=f"drop:{did}")
        ]]
    )
    try:
        sent = await bot.send_message(
            chat_id,
            f"🎁 <b>ВНЕЗАПНЫЙ АИРДРОП В ЧАТЕ!</b>\n\n"
            f"Кто первый нажмёт кнопку ниже — мгновенно заберёт <b>{fmt_num(prize)} $LAVE$</b>! 🚀",
            reply_markup=kb,
            parse_mode="HTML",
        )
        active_drops[did] = {
            "chat_id": chat_id,
            "msg_id": sent.message_id,
            "prize": prize,
            "created_at": time.time(),
        }
        last_drop_ts[chat_id] = time.time()
    except Exception as e:
        logging.error(f"Ошибка отправки аирдропа: {e}")


@dp.callback_query(F.data.startswith("drop:"))
async def on_drop_claim(cb: CallbackQuery):
    did = cb.data.split(":", 1)[1]
    drop = active_drops.get(did)
    if not drop:
        return await cb.answer("Увы, дроп уже забрали!", show_alert=True)

    user = cb.from_user
    if get_setting("exclude_admin", EXCLUDE_ADMIN) and user.id == ADMIN_ID:
        return await cb.answer("Админ в дропах не участвует 😉", show_alert=True)

    drop = active_drops.pop(did, None)
    if not drop:
        return await cb.answer("Кто-то оказался быстрее!", show_alert=True)

    actual = try_spend_budget(drop["prize"], allow_partial=True)
    if actual <= 0:
        try:
            await cb.message.edit_text("⏳ Дневной лимит раздач на сегодня исчерпан — дроп закрыт.")
        except Exception:
            pass
        return await cb.answer("Дневной лимит уже исчерпан.", show_alert=True)

    save_known_user(user.id, user.username or "", user.full_name or "Участник")
    tag = user_tag(user.id, user.username or "", user.full_name or "Участник")
    try:
        await cb.message.edit_text(
            f"⚡ <b>АИРДРОП ЗАБРАН!</b>\n\n"
            f"Самый быстрый в чате: {tag}\n"
            f"Выигрыш: <b>{fmt_num(actual)} $LAVE$</b> 💰",
            parse_mode="HTML",
        )
    except Exception:
        pass
    await cb.answer(f"Красава! Ты забрал {fmt_num(actual)} $LAVE$ 🔥", show_alert=True)
    await notify_admin_winner("Внезапный Аирдроп в чате", actual, user.id, user.username or "", user.full_name or "Участник")


# === РЕФЕРАЛЬНЫЕ ВЫПЛАТЫ (С ОЧЕРЕДЬЮ ПРИ ЛИМИТЕ 45КК) ===
async def process_referral_reward(invitee_id: int, inviter_id: int, reward: int, chat_id: int | None = None) -> bool:
    actual = try_spend_budget(reward, allow_partial=False)
    if actual <= 0:
        cur.execute(
            "UPDATE referrals SET status = 'queued', reward_amount = ? WHERE invitee_id = ?",
            (reward, invitee_id),
        )
        conn.commit()
        try:
            await bot.send_message(
                inviter_id,
                f"👥 Твой приглашённый друг выполнил активность в чате!\n"
                f"На сегодня дневной лимит раздач 45 млн исчерпан, поэтому твои <b>{fmt_num(reward)} $LAVE$</b> "
                f"поставлены в очередь и придут в выдачу завтра после 00:00 МСК ✅",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return False

    cur.execute(
        "UPDATE referrals SET status = 'paid', reward_amount = ? WHERE invitee_id = ?",
        (actual, invitee_id),
    )
    conn.commit()

    inv_uname, inv_fname = get_user_info(inviter_id)
    new_uname, new_fname = get_user_info(invitee_id)
    inv_tag = user_tag(inviter_id, inv_uname, inv_fname)
    new_tag = user_tag(invitee_id, new_uname, new_fname)

    if chat_id:
        try:
            await bot.send_message(
                chat_id,
                f"🤝 <b>Реферальный бонус!</b>\n"
                f"{new_tag} проявил активность в чате — {inv_tag} забирает <b>{fmt_num(actual)} $LAVE$</b> за приглашение!",
                parse_mode="HTML",
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            inviter_id,
            f"🎉 Твой реферал {new_tag} выполнил активность в чате!\n"
            f"Твоя награда: <b>{fmt_num(actual)} $LAVE$</b> (передано админу на выдачу).",
            parse_mode="HTML",
        )
    except Exception:
        pass

    await notify_admin_winner(
        "Реферальная награда",
        actual,
        inviter_id,
        inv_uname,
        inv_fname,
        f"за активного новичка ID {invitee_id}",
    )
    return True


async def process_queued_referrals():
    cur.execute("SELECT invitee_id, inviter_id, reward_amount FROM referrals WHERE status = 'queued'")
    rows = cur.fetchall()
    if not rows:
        return
    main_chat_id = get_setting("main_chat_id", 0)
    for invitee_id, inviter_id, reward in rows:
        amt = reward or get_setting("ref_reward", 2_000_000)
        if get_budget_left() < amt:
            break
        await process_referral_reward(invitee_id, inviter_id, amt, main_chat_id or None)


# === ЕЖЕНЕДЕЛЬНЫЙ ТОП АКТИВНЫХ (ВОСКРЕСЕНЬЕ 21:00 МСК) ===
async def finish_weekly_top(chat_id: int, week_key: str):
    cur.execute("SELECT 1 FROM weekly_payouts WHERE chat_id = ? AND week_key = ?", (chat_id, week_key))
    if cur.fetchone():
        return

    cur.execute(
        "SELECT user_id, username, full_name, msg_count FROM weekly_activity "
        "WHERE chat_id = ? AND week_key = ? ORDER BY msg_count DESC LIMIT 3",
        (chat_id, week_key),
    )
    rows = cur.fetchall()
    cur.execute(
        "INSERT OR IGNORE INTO weekly_payouts (chat_id, week_key, paid_at) VALUES (?, ?, ?)",
        (chat_id, week_key, int(time.time())),
    )
    conn.commit()

    if not rows:
        return

    prizes = [
        get_setting("top1_prize", 5_000_000),
        get_setting("top2_prize", 3_000_000),
        get_setting("top3_prize", 2_000_000),
    ]
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>ИТОГИ НЕДЕЛИ ПО АКТИВНОСТИ В ЧАТЕ!</b>\n"]

    for i, (uid, uname, fname, cnt) in enumerate(rows):
        actual = try_spend_budget(prizes[i], allow_partial=True)
        if actual <= 0:
            lines.append(f"{medals[i]} {user_tag(uid, uname, fname)} ({cnt} сообщ.) — лимит дня исчерпан")
            continue
        lines.append(f"{medals[i]} {user_tag(uid, uname, fname)} ({cnt} сообщ.) — <b>{fmt_num(actual)} $LAVE$</b>")
        await notify_admin_winner(f"Топ-{i + 1} недели", actual, uid, uname, fname, f"{cnt} сообщ.")

    lines.append("\nС новой недели гонка стартует заново — пиши в чат и забирай банк! 🔥")
    try:
        await bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")
    except Exception as e:
        logging.error(f"Ошибка публикации итогов недели: {e}")


# === ФОНОВЫЙ ПЛАНИРОВЩИК ===
async def background_scheduler():
    while True:
        try:
            now_ts = time.time()
            for did, drop in list(active_drops.items()):
                if now_ts - drop["created_at"] > 300:
                    active_drops.pop(did, None)
                    try:
                        await bot.edit_message_text(
                            "⌛ Время аирдропа вышло — никто не успел нажать кнопку.",
                            chat_id=drop["chat_id"],
                            message_id=drop["msg_id"],
                        )
                    except Exception:
                        pass

            await process_queued_referrals()

            if get_setting("weekly_enabled", True):
                now_msk = datetime.now(MSK)
                main_chat_id = get_setting("main_chat_id", 0)
                if main_chat_id and now_msk.weekday() == 6 and now_msk.hour >= 21:
                    await finish_weekly_top(main_chat_id, current_week_key())
        except Exception as e:
            logging.error(f"Ошибка планировщика: {e}")
        await asyncio.sleep(60)


# === ЛИЧКА БОТА: АДМИН-ПАНЕЛЬ И РЕФЕРАЛЫ ===
kb_admin = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Статус и лимит 45кк"), KeyboardButton(text="Настройки постов")],
        [KeyboardButton(text="Аирдропы и Топ недели"), KeyboardButton(text="Реферальная программа")],
        [KeyboardButton(text="Активные посты"), KeyboardButton(text="Досрочный итог по ID")],
    ],
    resize_keyboard=True,
)


class AdminStates(StatesGroup):
    set_daily_limit = State()
    set_gw_prize = State()
    set_gw_minutes = State()
    set_first_prize = State()
    set_hold_prize = State()
    set_hold_seconds = State()
    set_sniper_prize = State()
    set_drop_prize = State()
    set_drop_every = State()
    set_ref_reward = State()
    set_ref_msgs = State()
    set_chat_invite = State()
    instant_draw_id = State()


def build_status_text() -> str:
    limit = get_setting("daily_limit", 45_000_000)
    spent = get_daily_spent()
    left = max(0, limit - spent)

    def st(k, d=True):
        return "✅" if get_setting(k, d) else "❌"

    cur.execute("SELECT COUNT(*) FROM referrals WHERE status = 'paid'")
    paid_refs = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM referrals WHERE status = 'queued'")
    queued_refs = cur.fetchone()[0]

    return (
        f"💰 <b>Панель раздач $LAVE$</b>\n\n"
        f"📊 <b>Дневной лимит:</b> {fmt_num(spent)} / {fmt_num(limit)} $LAVE$\n"
        f"🟢 <b>Осталось сегодня:</b> {fmt_num(left)} $LAVE$\n\n"
        f"<b>Режимы под постами:</b>\n"
        f"• {st('first_enabled')} 1-й коммент: {fmt_num(get_setting('first_prize', 3_000_000))}\n"
        f"• {st('hold_enabled')} Не перебили {fmt_sec(get_setting('hold_seconds', 299))}: {fmt_num(get_setting('hold_prize', 4_000_000))}\n"
        f"• {st('hold_announce')} Писать о каждом перебиве 4:59\n"
        f"• {st('sniper_enabled')} Снайпер (10–30 комм.): {fmt_num(get_setting('sniper_prize', 2_000_000))}\n"
        f"• {st('gw_enabled')} Рандом «Раскачай банк»: от {fmt_num(get_setting('gw_prize', 1_000_000))} ({get_setting('gw_minutes', 60)} мин)\n\n"
        f"<b>Актив в чате и рост:</b>\n"
        f"• {st('drop_enabled')} Аирдроп: {fmt_num(get_setting('drop_prize', 2_000_000))} (раз в {get_setting('drop_every', 45)} сообщ.)\n"
        f"• {st('weekly_enabled')} Топ недели (вс 21:00): 5 / 3 / 2 млн\n"
        f"• {st('ref_enabled')} Рефералка: {fmt_num(get_setting('ref_reward', 2_000_000))} за друга ({get_setting('ref_req_msgs', 5)} сообщ.)\n"
        f"  └ подтверждено: {paid_refs} | в очереди: {queued_refs}\n"
        f"• {st('exclude_admin', EXCLUDE_ADMIN)} Исключать админа из призов"
    )


def kb_toggles() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1-й коммент", callback_data="tog:first_enabled"),
                InlineKeyboardButton(text="Игра 4:59", callback_data="tog:hold_enabled"),
            ],
            [
                InlineKeyboardButton(text="Перебивы 4:59", callback_data="tog:hold_announce"),
                InlineKeyboardButton(text="Снайпер", callback_data="tog:sniper_enabled"),
            ],
            [
                InlineKeyboardButton(text="Рандом банк", callback_data="tog:gw_enabled"),
                InlineKeyboardButton(text="Аирдропы чата", callback_data="tog:drop_enabled"),
            ],
            [
                InlineKeyboardButton(text="Топ недели", callback_data="tog:weekly_enabled"),
                InlineKeyboardButton(text="Рефералка", callback_data="tog:ref_enabled"),
            ],
            [
                InlineKeyboardButton(text="Искл. админа", callback_data="tog:exclude_admin"),
                InlineKeyboardButton(text="Лимит 45кк", callback_data="edit:daily_limit"),
            ],
        ]
    )


def get_ref_stats_text(uid: int) -> str:
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    cur.execute("SELECT COUNT(*) FROM referrals WHERE inviter_id = ?", (uid,))
    total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*), COALESCE(SUM(reward_amount), 0) FROM referrals WHERE inviter_id = ? AND status = 'paid'", (uid,))
    active, earned = cur.fetchone()
    reward = get_setting("ref_reward", 2_000_000)
    req = get_setting("ref_req_msgs", 5)

    return (
        f"🤝 <b>Реферальная программа $LAVE$</b>\n\n"
        f"Приглашай активных друзей — за каждого новичка, который зайдёт в чат и напишет <b>{req} осмысленных сообщений</b>, "
        f"ты получаешь <b>{fmt_num(reward)} $LAVE$</b>! 💰\n\n"
        f"Твоя личная ссылка:\n<code>{link}</code>\n\n"
        f"📊 Перешло по ссылке: <b>{total}</b>\n"
        f"✅ Подтверждено активных: <b>{active}</b>\n"
        f"💸 Заработано: <b>{fmt_num(earned)} $LAVE$</b>"
    )


@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start_private(message: Message, state: FSMContext):
    user = message.from_user
    save_known_user(user.id, user.username or "", user.full_name or "Участник")

    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    if arg.startswith("ref_") and user.id != ADMIN_ID:
        inviter_s = arg[4:]
        if inviter_s.isdigit():
            inviter_id = int(inviter_s)
            if inviter_id != user.id:
                cur.execute("SELECT 1 FROM referrals WHERE invitee_id = ?", (user.id,))
                already_ref = cur.fetchone()
                cur.execute("SELECT 1 FROM weekly_activity WHERE user_id = ? LIMIT 1", (user.id,))
                already_active = cur.fetchone()
                cur.execute("SELECT 1 FROM post_participants WHERE user_id = ? LIMIT 1", (user.id,))
                already_commented = cur.fetchone()

                if not already_ref and not already_active and not already_commented:
                    cur.execute(
                        "INSERT OR IGNORE INTO referrals (invitee_id, inviter_id, status, msgs_count, last_msg_ts, created_at) "
                        "VALUES (?, ?, 'pending', 0, 0, ?)",
                        (user.id, inviter_id, int(time.time())),
                    )
                    conn.commit()
                    invite_url = get_setting("chat_invite_url", "")
                    req = get_setting("ref_req_msgs", 5)
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="💬 Перейти в чат / канал", url=invite_url)]]
                    ) if invite_url.startswith("http") else None
                    await message.answer(
                        f"👋 Добро пожаловать!\n\n"
                        f"Залетай в наш чат и напиши <b>{req} осмысленных сообщений</b> (от {MIN_TEXT_LEN} символов), "
                        f"чтобы активировать бонус для друга и влиться в раздачи $LAVE$!",
                        reply_markup=kb,
                        parse_mode="HTML",
                    )

    if user.id == ADMIN_ID:
        await state.clear()
        await message.answer(build_status_text(), reply_markup=kb_admin, parse_mode="HTML")
        await message.answer("Быстрые переключатели:", reply_markup=kb_toggles())
        return

    await message.answer(get_ref_stats_text(user.id), parse_mode="HTML")


@dp.message(F.text == "Статус и лимит 45кк", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def admin_status(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(build_status_text(), reply_markup=kb_admin, parse_mode="HTML")
    await message.answer("Быстрые переключатели:", reply_markup=kb_toggles())


@dp.callback_query(F.data.startswith("tog:"), F.from_user.id == ADMIN_ID)
async def on_toggle(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    default = EXCLUDE_ADMIN if key == "exclude_admin" else True
    set_setting(key, not get_setting(key, default))
    await cb.message.edit_text(build_status_text(), reply_markup=kb_toggles(), parse_mode="HTML")
    await cb.answer("Сохранено ✅")


@dp.message(F.text == "Настройки постов", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_posts(message: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Приз: 1-й коммент", callback_data="edit:first_prize")],
            [InlineKeyboardButton(text="Приз: игра 4:59", callback_data="edit:hold_prize")],
            [InlineKeyboardButton(text="Время удержания (сек)", callback_data="edit:hold_seconds")],
            [InlineKeyboardButton(text="Приз: Снайпер (10–30)", callback_data="edit:sniper_prize")],
            [InlineKeyboardButton(text="Базовый приз рандома", callback_data="edit:gw_prize")],
            [InlineKeyboardButton(text="Длительность рандома (мин)", callback_data="edit:gw_minutes")],
        ]
    )
    await message.answer("⚙️ <b>Настройки активностей под постами:</b>", reply_markup=kb, parse_mode="HTML")


@dp.message(F.text == "Аирдропы и Топ недели", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_drops(message: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Приз Аирдропа в чате", callback_data="edit:drop_prize")],
            [InlineKeyboardButton(text="Частота Аирдропа (сообщений)", callback_data="edit:drop_every")],
            [InlineKeyboardButton(text="⚡ Кинуть Аирдроп в чат сейчас", callback_data="act:force_drop")],
        ]
    )
    await message.answer(
        f"🎁 <b>Аирдропы и Топ недели</b>\n\n"
        f"• Аирдроп: <b>{fmt_num(get_setting('drop_prize', 2_000_000))} $LAVE$</b> каждые "
        f"<b>{get_setting('drop_every', 45)}</b> сообщ. (не чаще раза в 2 часа)\n"
        f"• Топ недели подводится автоматически каждое <b>воскресенье в 21:00 МСК</b> (5 / 3 / 2 млн).",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "act:force_drop", F.from_user.id == ADMIN_ID)
async def on_force_drop(cb: CallbackQuery):
    chat_id = get_setting("main_chat_id", 0)
    if not chat_id:
        return await cb.answer("Бот ещё не видел сообщений в чате.", show_alert=True)
    if get_budget_left() < get_setting("drop_prize", 2_000_000):
        return await cb.answer("Не хватает дневного лимита 45кк!", show_alert=True)
    await trigger_chat_airdrop(chat_id)
    await cb.answer("Аирдроп отправлен в чат! ⚡", show_alert=True)


@dp.message(F.text == "Реферальная программа", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_ref(message: Message, state: FSMContext):
    await state.clear()
    invite_url = get_setting("chat_invite_url", "не задана")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Награда за активного друга", callback_data="edit:ref_reward")],
            [InlineKeyboardButton(text="Сколько сообщений должен написать", callback_data="edit:ref_msgs")],
            [InlineKeyboardButton(text="Задать ссылку на чат/канал", callback_data="edit:chat_invite")],
        ]
    )
    await message.answer(
        f"🤝 <b>Настройки реферальной программы</b>\n\n"
        f"• Награда пригласившему: <b>{fmt_num(get_setting('ref_reward', 2_000_000))} $LAVE$</b>\n"
        f"• Порог активности новичка: <b>{get_setting('ref_req_msgs', 5)} сообщ.</b>\n"
        f"• Ссылка для кнопки новичку: <code>{html.escape(invite_url)}</code>",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("edit:"), F.from_user.id == ADMIN_ID)
async def on_edit_setting(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    prompts = {
        "daily_limit": (AdminStates.set_daily_limit, "Введи общий дневной лимит раздач в $LAVE$ (например <code>45000000</code>):"),
        "gw_prize": (AdminStates.set_gw_prize, "Введи базовый приз рандома (например <code>1000000</code>):"),
        "gw_minutes": (AdminStates.set_gw_minutes, "Введи длительность рандома под постом в минутах (например <code>60</code>):"),
        "first_prize": (AdminStates.set_first_prize, "Введи приз за 1-й комментарий (например <code>3000000</code>):"),
        "hold_prize": (AdminStates.set_hold_prize, "Введи приз за удержание комментария (например <code>4000000</code>):"),
        "hold_seconds": (AdminStates.set_hold_seconds, "Введи время удержания в секундах (4:59 = <code>299</code>):"),
        "sniper_prize": (AdminStates.set_sniper_prize, "Введи приз «Снайпера» (например <code>2000000</code>):"),
        "drop_prize": (AdminStates.set_drop_prize, "Введи приз внезапного Аирдропа (например <code>2000000</code>):"),
        "drop_every": (AdminStates.set_drop_every, "Через сколько сообщений в чате падает Аирдроп (например <code>45</code>):"),
        "ref_reward": (AdminStates.set_ref_reward, "Введи награду за активного реферала (например <code>2000000</code>):"),
        "ref_msgs": (AdminStates.set_ref_msgs, "Сколько осмысленных сообщений должен написать реферал (например <code>5</code>):"),
        "chat_invite": (AdminStates.set_chat_invite, "Отправь ссылку-приглашение на свой канал или чат (начинается с <code>https://t.me/...</code>):"),
    }
    st, text = prompts[key]
    await state.set_state(st)
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()


@dp.message(F.text == "Активные посты", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def show_active(message: Message, state: FSMContext):
    await state.clear()
    cur.execute(
        "SELECT chat_id, post_msg_id, giveaway_done, giveaway_end_ts, first_done, hold_done, hold_user_id, hold_end_ts, sniper_done, valid_comments "
        "FROM post_events WHERE giveaway_done = 0 OR first_done = 0 OR hold_done = 0 OR sniper_done = 0 "
        "ORDER BY post_msg_id DESC LIMIT 12"
    )
    rows = cur.fetchall()
    if not rows:
        return await message.answer("Сейчас нет постов с незавершёнными играми.")

    now = int(time.time())
    lines = ["📋 <b>Активные посты:</b>\n"]
    for chat_id, pid, gw_d, gw_end, f_d, h_d, h_uid, h_end, s_d, v_cnt in rows:
        parts = [f"комм: {v_cnt}"]
        if gw_d == 0:
            parts.append(f"рандом ({fmt_sec(max(0, gw_end - now))})")
        if f_d == 0:
            parts.append("ждёт 1-й")
        if h_d == 0:
            parts.append(f"4:59 ({fmt_sec(max(0, h_end - now))})" if h_uid else "4:59 ждёт")
        if s_d == 0:
            parts.append("снайпер активен")
        lines.append(f"• ID <code>{pid}</code>: " + ", ".join(parts))

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "Досрочный итог по ID", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_instant_draw(message: Message, state: FSMContext):
    await state.set_state(AdminStates.instant_draw_id)
    await message.answer("Отправь ID поста из «Активных постов», чтобы прямо сейчас подвести итог рандома:")


# === СОХРАНЕНИЕ НАСТРОЕК (FSM) ===
async def save_int_setting(message: Message, state: FSMContext, key: str, label: str, min_val: int = 1):
    val = parse_int(message.text or "")
    if not val or val < min_val:
        return await message.answer(f"Введи число не меньше {min_val}.")
    set_setting(key, val)
    await state.clear()
    await message.answer(f"{label}: <b>{fmt_num(val)}</b> ✅", reply_markup=kb_admin, parse_mode="HTML")


@dp.message(AdminStates.set_daily_limit, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_limit(m: Message, st: FSMContext): await save_int_setting(m, st, "daily_limit", "Дневной лимит ($LAVE$)", 100_000)

@dp.message(AdminStates.set_gw_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_gw_p(m: Message, st: FSMContext): await save_int_setting(m, st, "gw_prize", "Базовый приз рандома ($LAVE$)")

@dp.message(AdminStates.set_gw_minutes, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_gw_m(m: Message, st: FSMContext): await save_int_setting(m, st, "gw_minutes", "Длительность рандома (мин)")

@dp.message(AdminStates.set_first_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_fp(m: Message, st: FSMContext): await save_int_setting(m, st, "first_prize", "Приз за 1-й коммент ($LAVE$)")

@dp.message(AdminStates.set_hold_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_hp(m: Message, st: FSMContext): await save_int_setting(m, st, "hold_prize", "Приз за удержание ($LAVE$)")

@dp.message(AdminStates.set_hold_seconds, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_hs(m: Message, st: FSMContext): await save_int_setting(m, st, "hold_seconds", "Время удержания (сек)", 10)

@dp.message(AdminStates.set_sniper_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_sp(m: Message, st: FSMContext): await save_int_setting(m, st, "sniper_prize", "Приз Снайпера ($LAVE$)")

@dp.message(AdminStates.set_drop_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_dp(m: Message, st: FSMContext): await save_int_setting(m, st, "drop_prize", "Приз Аирдропа ($LAVE$)")

@dp.message(AdminStates.set_drop_every, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_de(m: Message, st: FSMContext): await save_int_setting(m, st, "drop_every", "Частота Аирдропа (сообщений)", 10)

@dp.message(AdminStates.set_ref_reward, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_rr(m: Message, st: FSMContext): await save_int_setting(m, st, "ref_reward", "Награда за реферала ($LAVE$)")

@dp.message(AdminStates.set_ref_msgs, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_rm(m: Message, st: FSMContext): await save_int_setting(m, st, "ref_req_msgs", "Порог сообщений реферала", 1)


@dp.message(AdminStates.set_chat_invite, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def s_invite(message: Message, state: FSMContext):
    url = message.text.strip()
    if not url.startswith("http"):
        return await message.answer("Ссылка должна начинаться с https://t.me/...")
    set_setting("chat_invite_url", url)
    await state.clear()
    await message.answer("Ссылка на чат/канал сохранена ✅", reply_markup=kb_admin)


@dp.message(AdminStates.instant_draw_id, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def do_instant_draw(message: Message, state: FSMContext):
    pid = parse_int(message.text or "")
    if not pid:
        return await message.answer("Введи числовой ID поста.")
    cur.execute("SELECT chat_id FROM post_events WHERE post_msg_id = ? AND giveaway_done = 0", (pid,))
    row = cur.fetchone()
    await state.clear()
    if not row:
        return await message.answer("Активный розыгрыш с таким ID не найден.", reply_markup=kb_admin)
    await finish_giveaway(row[0], pid)
    await message.answer(f"Итоги по посту <code>{pid}</code> подведены ✅", reply_markup=kb_admin, parse_mode="HTML")


# === КОМАНДЫ ДЛЯ УЧАСТНИКОВ В ЧАТЕ ===
@dp.message(Command("ref"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!реф", "!реферал", "!рефералка")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_ref_chat(message: Message):
    if message.sender_chat or not message.from_user:
        return
    u = message.from_user
    save_known_user(u.id, u.username or "", u.full_name or "Участник")
    await message.reply(get_ref_stats_text(u.id), parse_mode="HTML")


@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!бюджет", "!лимит")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_budget_chat(message: Message):
    limit = get_setting("daily_limit", 45_000_000)
    spent = get_daily_spent()
    left = max(0, limit - spent)
    await message.reply(
        f"🏦 <b>Дневной банк раздач $LAVE$:</b>\n"
        f"• Уже разыграно сегодня: <b>{fmt_num(spent)} $LAVE$</b>\n"
        f"• Осталось до 00:00 МСК: <b>{fmt_num(left)} / {fmt_num(limit)} $LAVE$</b> 🔥",
        parse_mode="HTML",
    )


@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!стрик", "!серия")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_streak_chat(message: Message):
    if message.sender_chat or not message.from_user:
        return
    u = message.from_user
    cur.execute("SELECT streak FROM user_streaks WHERE chat_id = ? AND user_id = ?", (message.chat.id, u.id))
    row = cur.fetchone()
    st = row[0] if row else 0
    mult = streak_multiplier(st)
    await message.reply(
        f"🔥 {user_tag(u.id, u.username or '', u.full_name or '')}, твой стрик комментариев под постами: <b>{st}</b>\n"
        f"Текущий множитель шансов в рандоме: <b>x{mult}</b>\n"
        f"<i>(3 поста подряд = x2, 5 постов подряд = x3)</i>",
        parse_mode="HTML",
    )


@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!призы", "!неделя")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_weekly_chat(message: Message):
    wk = current_week_key()
    cur.execute(
        "SELECT user_id, username, full_name, msg_count FROM weekly_activity "
        "WHERE chat_id = ? AND week_key = ? ORDER BY msg_count DESC LIMIT 10",
        (message.chat.id, wk),
    )
    rows = cur.fetchall()
    if not rows:
        return await message.reply("Гонка недели только началась — пиши осмысленные сообщения в чат!")

    prizes_lbl = ["(5 млн $LAVE$)", "(3 млн $LAVE$)", "(2 млн $LAVE$)"]
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Гонка недели за призами (итоги в вс 21:00 МСК):</b>\n"]
    for i, (uid, uname, fname, cnt) in enumerate(rows):
        prefix = medals[i] if i < 3 else f"{i + 1}."
        tail = f" — <i>{prizes_lbl[i]}</i>" if i < 3 else ""
        lines.append(f"{prefix} <b>{html.escape(fname or uname or 'Участник')}</b> — {cnt} сообщ.{tail}")
    await message.reply("\n".join(lines), parse_mode="HTML")


# === НОВЫЙ ПОСТ ИЗ КАНАЛА ===
@dp.message(F.chat.type.in_({"group", "supergroup"}), F.is_automatic_forward)
async def on_new_channel_post(message: Message):
    set_setting("main_chat_id", message.chat.id)

    if message.media_group_id:
        now = time.time()
        for mg_id, ts in list(seen_media_groups.items()):
            if now - ts > 60:
                seen_media_groups.pop(mg_id, None)
        if message.media_group_id in seen_media_groups:
            return
        seen_media_groups[message.media_group_id] = now

    left = get_budget_left()
    if left < 1_000_000:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"ℹ️ Под новым постом <code>{message.message_id}</code> раздачи не запущены: "
                f"дневной лимит 45кк почти исчерпан (осталось {fmt_num(left)} $LAVE$).",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    gw_prize = get_setting("gw_prize", 1_000_000)
    gw_min = get_setting("gw_minutes", 60)
    first_prize = get_setting("first_prize", 3_000_000)
    hold_prize = get_setting("hold_prize", 4_000_000)
    hold_sec = get_setting("hold_seconds", 299)
    sniper_prize = get_setting("sniper_prize", 2_000_000)

    planned = 0
    first_on = get_setting("first_enabled", True) and (planned + first_prize <= left)
    if first_on:
        planned += first_prize

    hold_on = get_setting("hold_enabled", True) and (planned + hold_prize <= left)
    if hold_on:
        planned += hold_prize

    sniper_on = get_setting("sniper_enabled", True) and (planned + sniper_prize <= left)
    if sniper_on:
        planned += sniper_prize

    gw_on = get_setting("gw_enabled", True) and (planned + gw_prize <= left)
    if not (first_on or hold_on or sniper_on or gw_on):
        return

    chat_id = message.chat.id
    post_msg_id = message.message_id
    cur.execute("SELECT COALESCE(MAX(post_seq), 0) + 1 FROM post_events WHERE chat_id = ?", (chat_id,))
    post_seq = cur.fetchone()[0]

    gw_end_ts = int(time.time()) + gw_min * 60 if gw_on else 0
    sniper_target = random.randint(10, 30) if sniper_on else 0

    cur.execute(
        """
        INSERT OR REPLACE INTO post_events (
            chat_id, post_msg_id, post_seq, announce_msg_id,
            giveaway_enabled, giveaway_prize, giveaway_end_ts, giveaway_done,
            first_enabled, first_prize, first_done, first_winner,
            hold_enabled, hold_prize, hold_seconds, hold_done, hold_winner,
            sniper_enabled, sniper_prize, sniper_target, sniper_done, sniper_winner,
            valid_comments
        ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, '', ?, ?, ?, ?, '', 0)
        """,
        (
            chat_id, post_msg_id, post_seq,
            1 if gw_on else 0, gw_prize, gw_end_ts, 0 if gw_on else 1,
            1 if first_on else 0, first_prize, 0 if first_on else 1,
            1 if hold_on else 0, hold_prize, hold_sec, 0 if hold_on else 1,
            1 if sniper_on else 0, sniper_prize, sniper_target, 0 if sniper_on else 1,
        ),
    )
    conn.commit()

    board_text = build_post_board_text(chat_id, post_msg_id)
    sent = await safe_reply(chat_id, post_msg_id, board_text)
    if sent:
        cur.execute(
            "UPDATE post_events SET announce_msg_id = ? WHERE chat_id = ? AND post_msg_id = ?",
            (sent.message_id, chat_id, post_msg_id),
        )
        conn.commit()

    if gw_on:
        schedule_giveaway(chat_id, post_msg_id, gw_min * 60)


# === ОСНОВНОЙ ОБРАБОТЧИК СООБЩЕНИЙ В ГРУППЕ И КОММЕНТАРИЯХ ===
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    if message.sender_chat or not message.from_user or message.from_user.is_bot:
        return

    chat_id = message.chat.id
    set_setting("main_chat_id", chat_id)

    user = message.from_user
    uname = user.username or ""
    fname = user.full_name or "Участник"
    save_known_user(user.id, uname, fname)

    if get_setting("exclude_admin", EXCLUDE_ADMIN) and user.id == ADMIN_ID:
        return

    text = (message.text or message.caption or "").strip()
    is_command = text.startswith(("!", "/"))

    clean_low = text.lower()
    prev_text = last_user_text.get((chat_id, user.id), "")
    is_valid_text = (not is_command) and (len(text) >= MIN_TEXT_LEN) and (clean_low != prev_text)
    if is_valid_text:
        last_user_text[(chat_id, user.id)] = clean_low

    now_ts = time.time()

    # --- А. РЕФЕРАЛЬНАЯ АКТИВАЦИЯ (5 сообщений с паузой >= 15 сек) ---
    if is_valid_text and get_setting("ref_enabled", True):
        cur.execute(
            "SELECT inviter_id, msgs_count, last_msg_ts FROM referrals WHERE invitee_id = ? AND status = 'pending'",
            (user.id,),
        )
        rrow = cur.fetchone()
        if rrow:
            inviter_id, m_cnt, last_ts = rrow
            if now_ts - last_ts >= 15:
                m_cnt += 1
                req = get_setting("ref_req_msgs", 5)
                cur.execute(
                    "UPDATE referrals SET msgs_count = ?, last_msg_ts = ? WHERE invitee_id = ?",
                    (m_cnt, int(now_ts), user.id),
                )
                conn.commit()
                if m_cnt >= req:
                    reward = get_setting("ref_reward", 2_000_000)
                    await process_referral_reward(user.id, inviter_id, reward, chat_id)

    # --- Б. УЧЁТ ЕЖЕНЕДЕЛЬНОГО ТОПА (антифлуд 10 сек) ---
    if is_valid_text and (now_ts - last_weekly_msg_ts.get((chat_id, user.id), 0) >= 10):
        last_weekly_msg_ts[(chat_id, user.id)] = now_ts
        cur.execute(
            "INSERT INTO weekly_activity (chat_id, week_key, user_id, username, full_name, msg_count) "
            "VALUES (?, ?, ?, ?, ?, 1) "
            "ON CONFLICT(chat_id, week_key, user_id) DO UPDATE SET "
            "username = excluded.username, full_name = excluded.full_name, msg_count = msg_count + 1",
            (chat_id, current_week_key(), user.id, uname, fname),
        )
        conn.commit()

    # --- В. ПРОВЕРКА: ЭТО КОММЕНТАРИЙ ПОД АКТИВНЫМ ПОСТОМ? ---
    candidates = []
    if message.message_thread_id:
        candidates.append(message.message_thread_id)
    if message.reply_to_message:
        candidates.append(message.reply_to_message.message_id)
        if message.reply_to_message.message_thread_id:
            candidates.append(message.reply_to_message.message_thread_id)

    post_row = None
    post_msg_id = None
    for cid in dict.fromkeys(candidates):
        cur.execute(
            "SELECT post_seq, giveaway_done, giveaway_prize, first_done, first_prize, "
            "hold_done, hold_prize, hold_seconds, hold_user_id, hold_username, hold_full_name, "
            "sniper_done, sniper_prize, sniper_target, valid_comments "
            "FROM post_events "
            "WHERE chat_id = ? AND post_msg_id = ? AND (giveaway_done = 0 OR first_done = 0 OR hold_done = 0 OR sniper_done = 0)",
            (chat_id, cid),
        )
        found = cur.fetchone()
        if found:
            post_row = found
            post_msg_id = cid
            break

    if post_row and post_msg_id is not None and is_valid_text:
        (
            post_seq, gw_done, gw_prize, first_done, first_prize,
            hold_done, hold_prize, hold_sec, hold_uid, hold_uname, hold_fname,
            sniper_done, sniper_prize, sniper_target, valid_comments,
        ) = post_row

        tag = user_tag(user.id, uname, fname)
        valid_comments += 1
        cur.execute(
            "UPDATE post_events SET valid_comments = ? WHERE chat_id = ? AND post_msg_id = ?",
            (valid_comments, chat_id, post_msg_id),
        )
        conn.commit()

        # Обновляем стрик участника
        cur.execute("SELECT last_post_seq, streak FROM user_streaks WHERE chat_id = ? AND user_id = ?", (chat_id, user.id))
        srow = cur.fetchone()
        if not srow:
            cur.execute(
                "INSERT INTO user_streaks (chat_id, user_id, last_post_seq, streak) VALUES (?, ?, ?, 1)",
                (chat_id, user.id, post_seq),
            )
            conn.commit()
        else:
            last_seq, cur_st = srow
            if last_seq != post_seq:
                new_st = cur_st + 1 if last_seq == post_seq - 1 else 1
                cur.execute(
                    "UPDATE user_streaks SET last_post_seq = ?, streak = ? WHERE chat_id = ? AND user_id = ?",
                    (post_seq, new_st, chat_id, user.id),
                )
                conn.commit()

        # 1. Записываем в участники рандома «Раскачай банк»
        is_new_gw = False
        if gw_done == 0:
            cur.execute(
                "INSERT OR IGNORE INTO post_participants (chat_id, post_msg_id, user_id, username, full_name) "
                "VALUES (?, ?, ?, ?, ?)",
                (chat_id, post_msg_id, user.id, uname, fname),
            )
            if cur.rowcount > 0:
                is_new_gw = True
            conn.commit()

        cur.execute("SELECT COUNT(*) FROM post_participants WHERE chat_id = ? AND post_msg_id = ?", (chat_id, post_msg_id))
        p_cnt = cur.fetchone()[0]

        # 2. Первый комментарий -> 3.000.000 $LAVE$
        caught_first = False
        first_actual = 0
        if first_done == 0:
            cur.execute(
                "UPDATE post_events SET first_done = 1, first_winner = ? WHERE chat_id = ? AND post_msg_id = ? AND first_done = 0",
                (tag, chat_id, post_msg_id),
            )
            if cur.rowcount > 0:
                conn.commit()
                first_actual = try_spend_budget(first_prize, allow_partial=True)
                if first_actual > 0:
                    caught_first = True
                    await notify_admin_winner("Первый комментарий", first_actual, user.id, uname, fname, f"пост {post_msg_id}")

        # 3. Игра «Не перебили 4:59» -> 4.000.000 $LAVE$
        hold_changed = False
        prev_leader_tag = user_tag(hold_uid, hold_uname, hold_fname) if hold_uid else None
        if hold_done == 0 and hold_uid != user.id:
            new_end = int(now_ts) + hold_sec
            cur.execute(
                "UPDATE post_events "
                "SET hold_user_id = ?, hold_username = ?, hold_full_name = ?, hold_msg_id = ?, hold_end_ts = ? "
                "WHERE chat_id = ? AND post_msg_id = ? AND hold_done = 0",
                (user.id, uname, fname, message.message_id, new_end, chat_id, post_msg_id),
            )
            conn.commit()
            schedule_hold(chat_id, post_msg_id, hold_sec)
            hold_changed = True

        # Формируем единый понятный ответ под комментарием (без лишнего дублирования)
        reply_parts = []

        if caught_first:
            reply_parts.append(
                f"⚡️ <b>Первый комментарий пойман!</b>\n"
                f"{tag} забирает <b>{fmt_num(first_actual)} $LAVE$</b> 🚀"
            )
            if hold_changed and get_setting("hold_announce", True):
                reply_parts.append(
                    f"👑 Ты же захватил лидерство в игре <b>«{fmt_sec(hold_sec)}»</b>!\n"
                    f"Продержись без перебива — заберёшь ещё <b>{fmt_num(hold_prize)} $LAVE$</b> ⏳"
                )
        elif hold_changed and get_setting("hold_announce", True):
            if prev_leader_tag:
                reply_parts.append(
                    f"❌ {prev_leader_tag} потерял лидерство!\n"
                    f"👑 Его место занял {tag} — таймер сброшен на <b>{fmt_sec(hold_sec)}</b> (приз <b>{fmt_num(hold_prize)} $LAVE$</b>)!"
                )
            else:
                reply_parts.append(
                    f"👑 {tag} захватил лидерство в игре <b>«{fmt_sec(hold_sec)}»</b>!\n"
                    f"Если никто не перебьёт — заберёшь <b>{fmt_num(hold_prize)} $LAVE$</b> ⏳"
                )

        if is_new_gw:
            gw_note = (
                f"🎲 <i>{tag}, ты в списке участников рандома!</i> "
                f"(участников: <b>{p_cnt}</b> | комм: <b>{gw_short_progress(valid_comments)}</b>)"
            )
            if reply_parts:
                reply_parts.append(gw_note)
            else:
                reply_parts.append(
                    f"🎟 {tag}, ты записан в <b>рандом-розыгрыш</b> под этим постом!\n"
                    f"👥 Участников: <b>{p_cnt}</b> | 💬 Комментов: <b>{gw_short_progress(valid_comments)}</b>"
                )

        if reply_parts:
            await safe_reply(chat_id, message.message_id, "\n\n".join(reply_parts))

        # 4. Снайпер (секретный номер комментария) -> 2.000.000 $LAVE$
        caught_sniper = False
        if sniper_done == 0 and sniper_target > 0 and valid_comments >= sniper_target:
            cur.execute(
                "UPDATE post_events SET sniper_done = 1, sniper_winner = ? WHERE chat_id = ? AND post_msg_id = ? AND sniper_done = 0",
                (tag, chat_id, post_msg_id),
            )
            if cur.rowcount > 0:
                conn.commit()
                actual = try_spend_budget(sniper_prize, allow_partial=True)
                if actual > 0:
                    caught_sniper = True
                    await safe_reply(
                        chat_id,
                        message.message_id,
                        f"🎯 <b>СНАЙПЕР! В яблочко!</b>\n"
                        f"{tag} оставил секретный <b>{valid_comments}-й</b> комментарий и забирает <b>{fmt_num(actual)} $LAVE$</b>! 🔥",
                    )
                    await notify_admin_winner(f"Снайпер (#{valid_comments})", actual, user.id, uname, fname, f"пост {post_msg_id}")

        # 5. Оповещение о пробитии планок «Раскачай банк» (20 и 40 комментов)
        if gw_done == 0 and valid_comments == 20:
            await safe_reply(
                chat_id,
                post_msg_id,
                f"🔥 <b>20 комментариев набрано!</b> Банк рандома прокачан — в конце будет сразу <b>2 победителя</b> "
                f"по <b>{fmt_num(gw_prize)} $LAVE$</b>! Добейте до 40, чтобы открыть 3 приза по {fmt_num(int(gw_prize * 1.5))}!",
            )
        elif gw_done == 0 and valid_comments == 40:
            await safe_reply(
                chat_id,
                post_msg_id,
                f"🚀 <b>40 комментариев пробито!</b> Максимальный банк рандома открыт — в конце будет <b>3 победителя</b> "
                f"по <b>{fmt_num(int(gw_prize * 1.5))} $LAVE$</b>!",
            )

        # Обновляем живое табло в шапке комментов
        await update_post_board(chat_id, post_msg_id, force=(caught_first or caught_sniper))

    # --- Г. СЧЁТЧИК ВНЕЗАПНОГО АИРДРОПА В ЧАТЕ ---
    if is_valid_text and get_setting("drop_enabled", True):
        if chat_id not in chat_recent_ts:
            chat_recent_ts[chat_id] = deque(maxlen=20)
        chat_recent_ts[chat_id].append(now_ts)
        chat_msg_counter[chat_id] = chat_msg_counter.get(chat_id, 0) + 1

        drop_every = get_setting("drop_every", 45)
        recent_alive = sum(1 for ts in chat_recent_ts[chat_id] if now_ts - ts <= 600)
        cooldown_ok = (now_ts - last_drop_ts.get(chat_id, 0)) >= 7200

        if chat_msg_counter[chat_id] >= drop_every and recent_alive >= 5 and cooldown_ok:
            chat_msg_counter[chat_id] = 0
            await trigger_chat_airdrop(chat_id)


async def restore_timers():
    now = time.time()
    cur.execute("SELECT chat_id, post_msg_id, giveaway_end_ts FROM post_events WHERE giveaway_done = 0")
    for chat_id, pid, end_ts in cur.fetchall():
        schedule_giveaway(chat_id, pid, max(1.0, end_ts - now))

    cur.execute(
        "SELECT chat_id, post_msg_id, hold_end_ts FROM post_events WHERE hold_done = 0 AND hold_user_id != 0"
    )
    for chat_id, pid, end_ts in cur.fetchall():
        schedule_hold(chat_id, pid, max(1.0, end_ts - now))


async def main():
    global BOT_USERNAME
    await restore_timers()
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    logging.info(f"Lavebot запущен: @{BOT_USERNAME}")
    asyncio.create_task(background_scheduler())
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
