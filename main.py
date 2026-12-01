import asyncio
import logging
import os
import sqlite3
import sys
import time

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================== SOZLAMALAR ==================
# Hostingda muhit o'zgaruvchilari (Environment Variables) qilib kiriting:
#   BOT_TOKEN       - BotFather bergan token
#   ADMIN_PASSWORD  - /login uchun parol
#   DB_PATH         - (ixtiyoriy) bazaning joyi, masalan /data/bot.db
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
DEFAULT_COOLDOWN_MIN = 30
DB_PATH = os.getenv(
    "DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")
)
# ================================================

logging.basicConfig(level=logging.INFO)

if not TOKEN or not ADMIN_PASSWORD:
    sys.exit("XATO: BOT_TOKEN va ADMIN_PASSWORD muhit o'zgaruvchilarini kiriting.")

db_dir = os.path.dirname(DB_PATH)
if db_dir:
    os.makedirs(db_dir, exist_ok=True)

SLOTS = {
    "greet": "👋 Salomlashish (yangi odam)",
    "sorry": "🙏 Uzr xabari (yangi odam, 2-xabar)",
    "wait": "⏳ Kutish xabari (yozishgan chat)",
}

# ---------------- Ma'lumotlar bazasi ----------------
db = sqlite3.connect(DB_PATH)
db.executescript(
    """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY AUTOINCREMENT, slot TEXT, kind TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS chats(
    chat_id INTEGER PRIMARY KEY, last_auto REAL DEFAULT 0, last_owner REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
"""
)
db.commit()


def q(sql, args=()):
    cur = db.execute(sql, args)
    db.commit()
    return cur.fetchall()


def get_setting(key, default=None):
    r = q("SELECT value FROM settings WHERE key=?", (key,))
    return r[0][0] if r else default


def set_setting(key, value):
    q(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def get_items(slot):
    return q("SELECT id,kind,content FROM items WHERE slot=? ORDER BY id", (slot,))


def add_item(slot, kind, content):
    q("INSERT INTO items(slot,kind,content) VALUES(?,?,?)", (slot, kind, content))


def is_admin(user_id):
    return bool(q("SELECT 1 FROM admins WHERE user_id=?", (user_id,)))


# Birinchi ishga tushganda standart matnlar
if get_setting("seeded") is None:
    add_item("greet", "text", "Assalomu alaykum, {name}! 👋")
    add_item("sorry", "text", "Tez orada javob beraman. Noqulayliklar uchun uzr 🙏")
    add_item("wait", "text", "Admin tez orada javob beradi, iltimos kuting 🙏")
    set_setting("cooldown", DEFAULT_COOLDOWN_MIN)
    set_setting("seeded", 1)

# ---------------- Bot ----------------
bot = Bot(TOKEN)
dp = Dispatcher()


class Edit(StatesGroup):
    adding = State()
    cooldown = State()


async def send_items(slot, chat_id, name, bc_id=None):
    """Slotdagi hamma narsani ketma-ket yuboradi."""
    for _id, kind, content in get_items(slot):
        try:
            if kind == "text":
                await bot.send_message(
                    chat_id,
                    content.replace("{name}", name),
                    business_connection_id=bc_id,
                )
            elif kind == "sticker":
                await bot.send_sticker(chat_id, content, business_connection_id=bc_id)
            elif kind == "voice":
                await bot.send_voice(chat_id, content, business_connection_id=bc_id)
            elif kind == "video_note":
                await bot.send_video_note(chat_id, content, business_connection_id=bc_id)
        except Exception as e:
            logging.warning("Yuborishda xato (%s): %s", kind, e)
        await asyncio.sleep(0.8)


# ---------------- Business: avtomatik javob ----------------
@dp.business_message()
async def on_business(message: Message):
    if not message.from_user or message.chat.type != "private":
        return
    chat_id = message.chat.id
    now = time.time()

    # Akkaunt egasining o'z xabari: chat "tanish" deb belgilanadi
    if message.from_user.id != chat_id:
        q(
            "INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,0,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET last_owner=excluded.last_owner",
            (chat_id, now),
        )
        return

    if message.from_user.is_bot:
        return

    name = message.from_user.first_name or ""
    bc_id = message.business_connection_id
    row = q("SELECT last_auto,last_owner FROM chats WHERE chat_id=?", (chat_id,))

    if not row:
        # YANGI odam
        q("INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,?,0)", (chat_id, now))
        await send_items("greet", chat_id, name, bc_id)
        await send_items("sorry", chat_id, name, bc_id)
    else:
        last_auto, last_owner = row[0]
        cooldown = int(get_setting("cooldown", DEFAULT_COOLDOWN_MIN)) * 60
        if now - max(last_auto, last_owner) < cooldown:
            return
        q("UPDATE chats SET last_auto=? WHERE chat_id=?", (now, chat_id))
        await send_items("wait", chat_id, name, bc_id)


# ---------------- Admin: kirish ----------------
fails = {}  # user_id -> (urinishlar, blok_vaqti)


def menu_kb():
    b = InlineKeyboardBuilder()
    for k, t in SLOTS.items():
        b.button(text=t, callback_data=f"slot:{k}")
    b.button(text="⏱ Kutish oralig'i", callback_data="cd")
    b.button(text="📊 Statistika", callback_data="stats")
    b.adjust(1)
    return b.as_markup()


@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer("Admin panel:", reply_markup=menu_kb())
    else:
        await message.answer("Admin uchun: /login parol")


@dp.message(Command("login"), F.chat.type == "private")
async def cmd_login(message: Message, command: CommandObject):
    uid = message.from_user.id
    tries, blocked_until = fails.get(uid, (0, 0))
    if time.time() < blocked_until:
        await message.answer("Ko'p xato urinish. 10 daqiqadan keyin qayta urinib ko'ring.")
        return
    password = (command.args or "").strip()
    try:
        await message.delete()  # parol chatda qolmasin
    except Exception:
        pass
    if password == ADMIN_PASSWORD:
        q("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (uid,))
        fails.pop(uid, None)
        await bot.send_message(uid, "✅ Xush kelibsiz, admin!", reply_markup=menu_kb())
    else:
        tries += 1
        if tries >= 5:
            fails[uid] = (0, time.time() + 600)
        else:
            fails[uid] = (tries, 0)
        await bot.send_message(uid, "❌ Parol noto'g'ri.")


@dp.message(Command("logout"), F.chat.type == "private")
async def cmd_logout(message: Message, state: FSMContext):
    await state.clear()
    q("DELETE FROM admins WHERE user_id=?", (message.from_user.id,))
    await message.answer("Chiqdingiz.")


@dp.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer("Bekor qilindi.", reply_markup=menu_kb())


# ---------------- Admin: tugmalar ----------------
def slot_kb(slot):
    b = InlineKeyboardBuilder()
    b.button(text="➕ Qo'shish", callback_data=f"add:{slot}")
    b.button(text="↩️ Oxirgisini o'chirish", callback_data=f"del:{slot}")
    b.button(text="🗑 Hammasini tozalash", callback_data=f"clear:{slot}")
    b.button(text="👁 Sinab ko'rish", callback_data=f"test:{slot}")
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


def slot_text(slot):
    lines = [SLOTS[slot], ""]
    items = get_items(slot)
    if not items:
        lines.append("(bo'sh, hech narsa yuborilmaydi)")
    icons = {
        "sticker": "🎭 Stiker",
        "voice": "🎤 Ovozli xabar",
        "video_note": "⭕ Dumaloq video",
    }
    for i, (_id, kind, content) in enumerate(items, 1):
        if kind == "text":
            short = content if len(content) <= 60 else content[:60] + "…"
            lines.append(f"{i}. 📝 {short}")
        else:
            lines.append(f"{i}. {icons.get(kind, kind)}")
    lines.append("")
    lines.append("Matnda {name} yozsangiz, odamning ismi qo'yiladi.")
    return "\n".join(lines)


async def admin_only(cb: CallbackQuery) -> bool:
    if not is_admin(cb.from_user.id):
        await cb.answer("Avval /login qiling", show_alert=True)
        return False
    return True


@dp.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    await cb.message.edit_text("Admin panel:", reply_markup=menu_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("slot:"))
async def cb_slot(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    slot = cb.data.split(":")[1]
    await cb.message.edit_text(slot_text(slot), reply_markup=slot_kb(slot))
    await cb.answer()


@dp.callback_query(F.data.startswith("add:"))
async def cb_add(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    slot = cb.data.split(":")[1]
    await state.set_state(Edit.adding)
    await state.update_data(slot=slot)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data=f"slot:{slot}")
    await cb.message.edit_text(
        f"{SLOTS[slot]}\n\nEndi menga yuboring: matn, stiker, ovozli xabar yoki dumaloq video.\n"
        "Bir nechtasini ketma-ket yuborsangiz bo'ladi. Tugagach «Tayyor» ni bosing.",
        reply_markup=b.as_markup(),
    )
    await cb.answer()


@dp.message(Edit.adding, F.chat.type == "private")
async def adding(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    slot = (await state.get_data()).get("slot")
    if message.text:
        kind, content = "text", message.text
    elif message.sticker:
        kind, content = "sticker", message.sticker.file_id
    elif message.voice:
        kind, content = "voice", message.voice.file_id
    elif message.video_note:
        kind, content = "video_note", message.video_note.file_id
    else:
        await message.answer("Faqat matn, stiker, ovozli xabar yoki dumaloq video yuboring.")
        return
    add_item(slot, kind, content)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data=f"slot:{slot}")
    await message.answer(
        f"✅ Qo'shildi (jami {len(get_items(slot))} ta). Yana yuboring yoki «Tayyor» ni bosing.",
        reply_markup=b.as_markup(),
    )


@dp.callback_query(F.data.startswith("del:"))
async def cb_del(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    slot = cb.data.split(":")[1]
    items = get_items(slot)
    if items:
        q("DELETE FROM items WHERE id=?", (items[-1][0],))
    await cb.message.edit_text(slot_text(slot), reply_markup=slot_kb(slot))
    await cb.answer("O'chirildi")


@dp.callback_query(F.data.startswith("clear:"))
async def cb_clear(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    slot = cb.data.split(":")[1]
    q("DELETE FROM items WHERE slot=?", (slot,))
    await cb.message.edit_text(slot_text(slot), reply_markup=slot_kb(slot))
    await cb.answer("Tozalandi")


@dp.callback_query(F.data.startswith("test:"))
async def cb_test(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    slot = cb.data.split(":")[1]
    await cb.answer("Yuborilmoqda...")
    await send_items(slot, cb.from_user.id, cb.from_user.first_name or "")


@dp.callback_query(F.data == "cd")
async def cb_cd(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.set_state(Edit.cooldown)
    cur = get_setting("cooldown", DEFAULT_COOLDOWN_MIN)
    await cb.message.edit_text(
        f"Hozirgi oraliq: {cur} daqiqa.\n\n"
        "Yozishgan chatdan xabar kelganda «Kutish xabari» necha daqiqada bir marta yuborilsin?\n"
        "Yangi sonni yozing (0 = har bir xabarga). Bekor qilish: /cancel"
    )
    await cb.answer()


@dp.message(Edit.cooldown, F.chat.type == "private")
async def set_cd(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not (message.text and message.text.strip().isdigit()):
        await message.answer("Faqat son yozing, masalan: 30")
        return
    set_setting("cooldown", int(message.text.strip()))
    await state.clear()
    await message.answer(f"✅ Saqlandi: {message.text.strip()} daqiqa.", reply_markup=menu_kb())


@dp.callback_query(F.data == "stats")
async def cb_stats(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    n = q("SELECT COUNT(*) FROM chats")[0][0]
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Orqaga", callback_data="menu")
    await cb.message.edit_text(
        f"📊 Bot tanigan chatlar: {n}\n"
        f"⏱ Kutish oralig'i: {get_setting('cooldown')} daqiqa",
        reply_markup=b.as_markup(),
    )
    await cb.answer()


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Bot ishga tushdi")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
