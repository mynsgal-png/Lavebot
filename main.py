import asyncio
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
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

try:
    from telethon import TelegramClient
except ImportError:
    TelegramClient = None

# === НАСТРОЙКИ ===
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TOKEN")
)
if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN! Проверь поле Bot Token в настройках Bothost.")

ADMIN_ID = 6617369146  # <-- ЗАМЕНИ НА СВОЙ ID ОТ @userinfobot

# После тестов поменяй на True, чтобы ты сам не мог выиграть в своём розыгрыше
EXCLUDE_ADMIN = False

# Параметры по умолчанию (меняются кнопками прямо в боте)
DEFAULT_PRIZE = 1_000_000
DEFAULT_WINNERS = 1
DEFAULT_MINUTES = 60
DEFAULT_PAYOUT_CMD = "!с {amount} лав"

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# === БАЗА ДАННЫХ ===
conn = sqlite3.connect("giveaways.db")
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cur.execute("""
CREATE TABLE IF NOT EXISTS giveaways (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    thread_id INTEGER,
    media_group_id TEXT,
    prize INTEGER,
    winners_count INTEGER,
    end_time REAL,
    finished INTEGER DEFAULT 0,
    UNIQUE(chat_id, thread_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS thread_messages (
    chat_id INTEGER,
    msg_id INTEGER,
    thread_id INTEGER,
    PRIMARY KEY (chat_id, msg_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS participants (
    chat_id INTEGER,
    thread_id INTEGER,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    comment_msg_id INTEGER,
    PRIMARY KEY (chat_id, thread_id, user_id)
)
""")
conn.commit()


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


def fmt_num(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def fmt_time(minutes: int) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60} ч."
    return f"{minutes} мин."


def make_msg_link(chat_id: int, msg_id: int) -> str:
    short_id = str(chat_id).removeprefix("-100")
    return f"https://t.me/c/{short_id}/{msg_id}"


# === КЛАВИАТУРЫ ===
kb_main = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Настройки бота")],
        [KeyboardButton(text="Настройки авторозыгрыша")],
        [KeyboardButton(text="Активные розыгрыши")],
    ],
    resize_keyboard=True,
)

kb_bot_settings = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Вкл/Выкл авторозыгрыш")],
        [KeyboardButton(text="Назад")],
    ],
    resize_keyboard=True,
)

kb_draw_settings = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Изменить сумму LAVE")],
        [KeyboardButton(text="Изменить кол-во победителей")],
        [KeyboardButton(text="Изменить время (в минутах)")],
        [KeyboardButton(text="Назад")],
    ],
    resize_keyboard=True,
)

kb_queue = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Моментальный розыгрыш по ID")],
        [KeyboardButton(text="Отменить розыгрыш по ID")],
        [KeyboardButton(text="Назад")],
    ],
    resize_keyboard=True,
)


class AdminStates(StatesGroup):
    set_prize = State()
    set_winners = State()
    set_minutes = State()
    cancel_id = State()
    instant_id = State()


# === ПОДВЕДЕНИЕ ИТОГОВ ===
async def finish_giveaway(gw_id: int, chat_id: int, thread_id: int, prize: int, winners_count: int):
    cur.execute(
        "SELECT user_id, username, full_name, comment_msg_id FROM participants WHERE chat_id = ? AND thread_id = ?",
        (chat_id, thread_id),
    )
    users = cur.fetchall()

    cur.execute("UPDATE giveaways SET finished = 1 WHERE id = ?", (gw_id,))
    conn.commit()

    if not users:
        try:
            await bot.send_message(
                chat_id,
                "Розыгрыш завершён, но под постом никто не оставил комментарий.",
                reply_to_message_id=thread_id,
            )
        except Exception as e:
            logging.error(e)
        return

    selected = random.sample(users, min(winners_count, len(users)))
    mentions = []
    admin_lines = []

    for uid, uname, fname, comment_msg_id in selected:
        tag = f"@{uname}" if uname else f'<a href="tg://user?id={uid}">{fname}</a>'
        mentions.append(tag)
        link = make_msg_link(chat_id, comment_msg_id)
        cmd_example = DEFAULT_PAYOUT_CMD.format(amount=prize)
        admin_lines.append(
            f'• {tag} (ID: <code>{uid}</code>)\n'
            f'  Комментарий: <a href="{link}">перейти и ответить</a>\n'
            f'  Команда: <code>{cmd_example}</code>'
        )

    result_text = (
        f"🎉 Розыгрыш {fmt_num(prize)} LAVE завершён!\n"
        f"Победитель(и): {', '.join(mentions)}\n\n"
        f"Администратор скоро отправит выигрыш."
    )

    try:
        await bot.send_message(
            chat_id,
            result_text,
            reply_to_message_id=thread_id,
            parse_mode="HTML",
        )
        await bot.send_message(
            ADMIN_ID,
            f"🏆 Итоги розыгрыша #{gw_id} ({fmt_num(prize)} LAVE):\n\n" + "\n\n".join(admin_lines),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        logging.error(e)


# === МЕНЮ АДМИНА ===
@dp.message(Command("start"), F.chat.type == "private", F.from_user.id == ADMIN_ID)
@dp.message(F.text == "Назад", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_main(message: Message, state: FSMContext):
    await state.clear()
    enabled = "включен ✅" if get_setting("enabled", True) else "выключен ❌"
    await message.answer(
        f"Управление розыгрышами LAVE\n\n• Авторозыгрыш: {enabled}",
        reply_markup=kb_main,
    )


@dp.message(F.text == "Настройки бота", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_bot_settings(message: Message):
    enabled = "включен ✅" if get_setting("enabled", True) else "выключен ❌"
    await message.answer(
        f"Настройки бота:\n\n• Авторозыгрыш под новыми постами: {enabled}",
        reply_markup=kb_bot_settings,
    )


@dp.message(F.text == "Вкл/Выкл авторозыгрыш", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def toggle_bot(message: Message):
    set_setting("enabled", not get_setting("enabled", True))
    await menu_bot_settings(message)


@dp.message(F.text == "Настройки авторозыгрыша", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_draw_settings(message: Message):
    prize = get_setting("prize", DEFAULT_PRIZE)
    winners = get_setting("winners", DEFAULT_WINNERS)
    minutes = get_setting("minutes", DEFAULT_MINUTES)
    await message.answer(
        f"Текущие параметры:\n\n"
        f"• Приз: {fmt_num(prize)} LAVE\n"
        f"• Победителей: {winners}\n"
        f"• Время: {fmt_time(minutes)}",
        reply_markup=kb_draw_settings,
    )


@dp.message(F.text == "Изменить сумму LAVE", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_prize(message: Message, state: FSMContext):
    await state.set_state(AdminStates.set_prize)
    await message.answer("Введи сумму LAVE числом (например: 1000000):")


@dp.message(AdminStates.set_prize, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_prize(message: Message, state: FSMContext):
    clean = message.text.replace(" ", "")
    if not clean.isdigit():
        return await message.answer("Нужно целое число, например: 1000000")
    set_setting("prize", int(clean))
    await state.clear()
    await message.answer(f"Сумма обновлена: {fmt_num(int(clean))} LAVE", reply_markup=kb_draw_settings)


@dp.message(F.text == "Изменить кол-во победителей", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_winners(message: Message, state: FSMContext):
    await state.set_state(AdminStates.set_winners)
    await message.answer("Введи количество победителей (например: 1):")


@dp.message(AdminStates.set_winners, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_winners(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) < 1:
        return await message.answer("Введи число от 1 и выше.")
    set_setting("winners", int(message.text))
    await state.clear()
    await message.answer(f"Победителей: {message.text}", reply_markup=kb_draw_settings)


@dp.message(F.text == "Изменить время (в минутах)", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_minutes(message: Message, state: FSMContext):
    await state.set_state(AdminStates.set_minutes)
    await message.answer("Введи время в минутах (например: 15, 60 или 240 для 4 часов):")


@dp.message(AdminStates.set_minutes, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_minutes(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) < 1:
        return await message.answer("Введи число от 1 и выше.")
    mins = int(message.text)
    set_setting("minutes", mins)
    await state.clear()
    await message.answer(f"Время обновлено: {fmt_time(mins)}", reply_markup=kb_draw_settings)


@dp.message(F.text == "Активные розыгрыши", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def menu_queue(message: Message):
    cur.execute("SELECT id, chat_id, thread_id, prize, end_time FROM giveaways WHERE finished = 0 ORDER BY id ASC")
    rows = cur.fetchall()
    if not rows:
        return await message.answer("Нет активных розыгрышей.", reply_markup=kb_queue)

    lines = ["Активные розыгрыши:\n"]
    now = time.time()
    for gw_id, cid, tid, prize, end_time in rows:
        cur.execute("SELECT COUNT(*) FROM participants WHERE chat_id = ? AND thread_id = ?", (cid, tid))
        cnt = cur.fetchone()[0]
        left = max(0, int((end_time - now) // 60))
        lines.append(
            f"• ID: <code>{gw_id}</code> | {fmt_num(prize)} LAVE | участников: {cnt} | осталось ~{left} мин."
        )
    await message.answer("\n".join(lines), reply_markup=kb_queue, parse_mode="HTML")


@dp.message(F.text == "Отменить розыгрыш по ID", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_cancel_id(message: Message, state: FSMContext):
    await state.set_state(AdminStates.cancel_id)
    await message.answer("Введи ID розыгрыша для отмены:")


@dp.message(AdminStates.cancel_id, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def do_cancel_id(message: Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Введи числовой ID.")
    cur.execute("UPDATE giveaways SET finished = 1 WHERE id = ? AND finished = 0", (int(message.text),))
    conn.commit()
    await state.clear()
    msg = f"Розыгрыш #{message.text} отменён." if cur.rowcount else "Активный розыгрыш с таким ID не найден."
    await message.answer(msg, reply_markup=kb_queue)


@dp.message(F.text == "Моментальный розыгрыш по ID", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_instant_id(message: Message, state: FSMContext):
    await state.set_state(AdminStates.instant_id)
    await message.answer("Введи ID розыгрыша для моментальных итогов:")


@dp.message(AdminStates.instant_id, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def do_instant_id(message: Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Введи числовой ID.")
    cur.execute(
        "SELECT id, chat_id, thread_id, prize, winners_count FROM giveaways WHERE id = ? AND finished = 0",
        (int(message.text),),
    )
    row = cur.fetchone()
    await state.clear()
    if not row:
        return await message.answer("Активный розыгрыш с таким ID не найден.", reply_markup=kb_queue)
    await finish_giveaway(*row)
    await message.answer(f"Итоги розыгрыша #{row[0]} подведены.", reply_markup=kb_queue)


# === НОВЫЙ ПОСТ ИЗ КАНАЛА ===
@dp.message(F.is_automatic_forward == True)
async def on_new_channel_post(message: Message):
    if not get_setting("enabled", True):
        return

    if message.media_group_id:
        cur.execute(
            "SELECT thread_id FROM giveaways WHERE chat_id = ? AND media_group_id = ?",
            (message.chat.id, message.media_group_id),
        )
        existing = cur.fetchone()
        if existing:
            cur.execute(
                "INSERT OR IGNORE INTO thread_messages (chat_id, msg_id, thread_id) VALUES (?, ?, ?)",
                (message.chat.id, message.message_id, existing[0]),
            )
            conn.commit()
            return

    prize = get_setting("prize", DEFAULT_PRIZE)
    winners = get_setting("winners", DEFAULT_WINNERS)
    minutes = get_setting("minutes", DEFAULT_MINUTES)
    end_time = time.time() + minutes * 60
    thread_id = message.message_id

    cur.execute(
        "INSERT OR IGNORE INTO giveaways (chat_id, thread_id, media_group_id, prize, winners_count, end_time) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (message.chat.id, thread_id, message.media_group_id, prize, winners, end_time),
    )
    cur.execute(
        "INSERT OR IGNORE INTO thread_messages (chat_id, msg_id, thread_id) VALUES (?, ?, ?)",
        (message.chat.id, thread_id, thread_id),
    )
    conn.commit()

    text = (
        f"🎁 Случайный комментатор выиграет {fmt_num(prize)} LAVE\n"
        f"Количество победителей: {winners}\n"
        f"Розыгрыш через {fmt_time(minutes)}"
    )
    sent = await message.reply(text)
    cur.execute(
        "INSERT OR IGNORE INTO thread_messages (chat_id, msg_id, thread_id) VALUES (?, ?, ?)",
        (message.chat.id, sent.message_id, thread_id),
    )
    conn.commit()


# === СБОР УЧАСТНИКОВ ТОЛЬКО ПОД КОНКРЕТНЫМ ПОСТОМ ===
@dp.message(F.chat.type.in_({"supergroup", "group"}))
async def on_comment(message: Message):
    if not message.from_user or message.from_user.is_bot or message.sender_chat:
        return
    if EXCLUDE_ADMIN and message.from_user.id == ADMIN_ID:
        return

    thread_id = None

    if message.message_thread_id:
        cur.execute(
            "SELECT thread_id FROM giveaways WHERE chat_id = ? AND thread_id = ? AND finished = 0",
            (message.chat.id, message.message_thread_id),
        )
        row = cur.fetchone()
        if row:
            thread_id = row[0]

    if thread_id is None and message.reply_to_message:
        cur.execute(
            "SELECT tm.thread_id FROM thread_messages tm "
            "JOIN giveaways g ON g.chat_id = tm.chat_id AND g.thread_id = tm.thread_id "
            "WHERE tm.chat_id = ? AND tm.msg_id = ? AND g.finished = 0",
            (message.chat.id, message.reply_to_message.message_id),
        )
        row = cur.fetchone()
        if row:
            thread_id = row[0]

    if thread_id is None:
        return

    cur.execute(
        "INSERT OR IGNORE INTO thread_messages (chat_id, msg_id, thread_id) VALUES (?, ?, ?)",
        (message.chat.id, message.message_id, thread_id),
    )
    cur.execute(
        "INSERT OR IGNORE INTO participants (chat_id, thread_id, user_id, username, full_name, comment_msg_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            message.chat.id,
            thread_id,
            message.from_user.id,
            message.from_user.username or "",
            message.from_user.full_name,
            message.message_id,
        ),
    )
    conn.commit()


# === ФОНОВАЯ ПРОВЕРКА ТАЙМЕРОВ ===
async def giveaway_checker():
    while True:
        cur.execute(
            "SELECT id, chat_id, thread_id, prize, winners_count FROM giveaways WHERE finished = 0 AND end_time <= ?",
            (time.time(),),
        )
        for row in cur.fetchall():
            await finish_giveaway(*row)
        await asyncio.sleep(15)


async def main():
    asyncio.create_task(giveaway_checker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
