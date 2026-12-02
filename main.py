import asyncio
import logging
import os
import re
import sqlite3
import sys
import time

import aiohttp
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
#   GROQ_API_KEY    - Groq API kaliti (AI uchun, ixtiyoriy)
#   GROQ_MODEL      - (ixtiyoriy) model nomi, standart: openai/gpt-oss-120b
#   DB_PATH         - (ixtiyoriy) bazaning joyi, masalan /data/bot.db
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()


def clean_key(raw):
    """Kalitdagi ortiqcha belgilarni (bo'sh joy, qator, qo'shtirnoq, 'Bearer') tozalaydi."""
    m = re.search(r"gsk_[A-Za-z0-9]+", raw or "")
    if m:  # butun curl buyrug'i qo'yilgan bo'lsa ham, kalitning o'zini ajratib oladi
        return m.group(0)
    raw = (raw or "").strip().strip("\"'")
    if "=" in raw:
        raw = raw.split("=")[-1]
    if raw.lower().startswith("bearer"):
        raw = raw[6:]
    return "".join(ch for ch in raw if 33 <= ord(ch) <= 126)


GROQ_API_KEY = clean_key(os.getenv("GROQ_API_KEY", ""))
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_COOLDOWN_MIN = 30
DEFAULT_AI_PAUSE_MIN = 60
AI_MAX_PER_HOUR = 15  # bitta chatga soatiga eng ko'pi bilan AI javoblar soni
DB_PATH = os.getenv(
    "DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")
)
DEFAULT_PROMPT = (
    "Sen akkaunt egasining Telegramdagi yordamchisisan. Egasi hozir band, "
    "shuning uchun uning o'rniga mijozlarga qisqa, xushmuomala va aniq javob berasan.\n"
    "Qoidalar:\n"
    "- Mijoz qaysi tilda yozsa, shu tilda javob ber (asosan o'zbekcha).\n"
    "- Javob 1-3 gapdan oshmasin.\n"
    "- Narx, vaqt, va'da yoki bilmagan narsangni o'ylab topma. "
    "Bilmasang: «Admin tez orada o'zi javob beradi» de.\n"
    "- Agar so'rashsa, sen sun'iy intellekt yordamchisan, deb ayt.\n"
    "- Pul, parol, karta raqami yoki shaxsiy ma'lumot so'rama."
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
SCOPES = {
    "all": "hamma chatlarda",
    "new": "faqat yangi odamlarga",
    "existing": "faqat yozishgan chatlarda",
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
CREATE TABLE IF NOT EXISTS history(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, role TEXT,
    content TEXT, ts REAL);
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


def hist_add(chat_id, role, content):
    q(
        "INSERT INTO history(chat_id,role,content,ts) VALUES(?,?,?,?)",
        (chat_id, role, content[:2000], time.time()),
    )
    q(
        "DELETE FROM history WHERE chat_id=? AND id NOT IN "
        "(SELECT id FROM history WHERE chat_id=? ORDER BY id DESC LIMIT 12)",
        (chat_id, chat_id),
    )


def hist_get(chat_id):
    rows = q("SELECT role,content FROM history WHERE chat_id=? ORDER BY id", (chat_id,))
    return [{"role": r, "content": c} for r, c in rows]


def get_prompt():
    return get_setting("ai_prompt") or DEFAULT_PROMPT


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
    prompt = State()
    aipause = State()
    aitest = State()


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


# ---------------- AI (Groq) ----------------
async def groq_chat(messages):
    """Groq'ga so'rov. Xato bo'lsa None qaytaradi."""
    if not GROQ_API_KEY:
        return None
    payload = {
        "model": GROQ_MODEL,
        "messages": messages,
        "max_completion_tokens": 800,
        "temperature": 0.6,
        "reasoning_effort": "low",
    }
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            for _ in range(2):
                async with s.post(GROQ_URL, json=payload, headers=headers) as r:
                    data = await r.json(content_type=None)
                    if r.status == 200:
                        txt = (data["choices"][0]["message"].get("content") or "").strip()
                        return txt or None
                    logging.warning("Groq xato %s: %s", r.status, str(data)[:300])
                    # ba'zi modellar reasoning_effort ni qabul qilmaydi
                    if r.status == 400 and "reasoning_effort" in payload:
                        payload.pop("reasoning_effort")
                        continue
                    return None
    except Exception as e:
        logging.warning("Groq ulanishda xato: %s", e)
    return None


ai_times = {}  # chat_id -> [yuborilgan vaqtlar]


def ai_allowed(chat_id):
    now = time.time()
    lst = [t for t in ai_times.get(chat_id, []) if now - t < 3600]
    ai_times[chat_id] = lst
    return len(lst) < AI_MAX_PER_HOUR


async def ai_reply(chat_id, name, bc_id):
    """AI javob yuboradi. Muvaffaqiyatli bo'lsa True."""
    if not ai_allowed(chat_id):
        return False
    try:
        await bot.send_chat_action(chat_id, "typing", business_connection_id=bc_id)
    except Exception:
        pass
    system = get_prompt() + (f"\n\nMijozning ismi: {name}." if name else "")
    reply = await groq_chat([{"role": "system", "content": system}] + hist_get(chat_id))
    if not reply:
        return False
    try:
        for i in range(0, len(reply), 4000):
            await bot.send_message(
                chat_id, reply[i : i + 4000], business_connection_id=bc_id
            )
    except Exception as e:
        logging.warning("AI javobni yuborishda xato: %s", e)
        return False
    ai_times.setdefault(chat_id, []).append(time.time())
    hist_add(chat_id, "assistant", reply)
    return True


# ---------------- Business: avtomatik javob ----------------
@dp.business_message()
async def on_business(message: Message):
    if not message.from_user or message.chat.type != "private":
        return
    chat_id = message.chat.id
    now = time.time()
    text = message.text or message.caption

    # Akkaunt egasining o'z xabari: chat "tanish" deb belgilanadi
    if message.from_user.id != chat_id:
        q(
            "INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,0,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET last_owner=excluded.last_owner",
            (chat_id, now),
        )
        if text:
            hist_add(chat_id, "assistant", text)
        return

    if message.from_user.is_bot:
        return

    name = message.from_user.first_name or ""
    bc_id = message.business_connection_id
    if text:
        hist_add(chat_id, "user", text)

    row = q("SELECT last_auto,last_owner FROM chats WHERE chat_id=?", (chat_id,))
    is_new = not row

    ai_on = get_setting("ai_on", "1") == "1" and bool(GROQ_API_KEY)
    scope = get_setting("ai_scope", "all")
    use_ai = bool(
        ai_on
        and text
        and (scope == "all" or (scope == "new" and is_new) or (scope == "existing" and not is_new))
    )

    if is_new:
        # YANGI odam: salomlashish, keyin AI yoki uzr xabari
        q("INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,?,0)", (chat_id, now))
        await send_items("greet", chat_id, name, bc_id)
        if not (use_ai and await ai_reply(chat_id, name, bc_id)):
            await send_items("sorry", chat_id, name, bc_id)
        return

    last_auto, last_owner = row[0]

    # Egasi yaqinda o'zi yozgan bo'lsa, AI jim turadi
    ai_pause = int(get_setting("ai_pause", DEFAULT_AI_PAUSE_MIN)) * 60
    if use_ai and now - last_owner >= ai_pause:
        if await ai_reply(chat_id, name, bc_id):
            q("UPDATE chats SET last_auto=? WHERE chat_id=?", (now, chat_id))
            return

    # Oddiy tayyor «kutish xabari» (oraliq bilan)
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
    b.button(text="🤖 AI sozlamalari", callback_data="ai")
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
async def safe_edit(cb: CallbackQuery, text, kb=None):
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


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
    await safe_edit(cb, "Admin panel:", menu_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("slot:"))
async def cb_slot(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    slot = cb.data.split(":")[1]
    await safe_edit(cb, slot_text(slot), slot_kb(slot))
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
    await safe_edit(
        cb,
        f"{SLOTS[slot]}\n\nEndi menga yuboring: matn, stiker, ovozli xabar yoki dumaloq video.\n"
        "Bir nechtasini ketma-ket yuborsangiz bo'ladi. Tugagach «Tayyor» ni bosing.",
        b.as_markup(),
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
    await safe_edit(cb, slot_text(slot), slot_kb(slot))
    await cb.answer("O'chirildi")


@dp.callback_query(F.data.startswith("clear:"))
async def cb_clear(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    slot = cb.data.split(":")[1]
    q("DELETE FROM items WHERE slot=?", (slot,))
    await safe_edit(cb, slot_text(slot), slot_kb(slot))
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
    await safe_edit(
        cb,
        f"Hozirgi oraliq: {cur} daqiqa.\n\n"
        "Yozishgan chatdan xabar kelganda «Kutish xabari» necha daqiqada bir marta yuborilsin?\n"
        "Yangi sonni yozing (0 = har bir xabarga). Bekor qilish: /cancel",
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
    await safe_edit(
        cb,
        f"📊 Bot tanigan chatlar: {n}\n"
        f"⏱ Kutish oralig'i: {get_setting('cooldown')} daqiqa",
        b.as_markup(),
    )
    await cb.answer()


# ---------------- Admin: AI sozlamalari ----------------
def ai_kb():
    on = get_setting("ai_on", "1") == "1"
    b = InlineKeyboardBuilder()
    b.button(text="🔴 AI ni o'chirish" if on else "🟢 AI ni yoqish", callback_data="ai:toggle")
    b.button(text="🎯 Qayerda ishlasin", callback_data="ai:scope")
    b.button(text="✏️ Ko'rsatma matni", callback_data="ai:prompt")
    b.button(text="⏸ Egasi yozsa to'xtash vaqti", callback_data="ai:pause")
    b.button(text="🧪 AI ni sinash", callback_data="ai:test")
    b.button(text="♻️ Ko'rsatmani asliga qaytarish", callback_data="ai:reset")
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


def ai_text():
    on = get_setting("ai_on", "1") == "1"
    key = f"✅ ulangan ({GROQ_MODEL})" if GROQ_API_KEY else "❌ GROQ_API_KEY kiritilmagan"
    prompt = get_prompt()
    short = prompt if len(prompt) <= 500 else prompt[:500] + "…"
    return (
        "🤖 AI sozlamalari\n\n"
        f"Holati: {'yoqilgan' if on else 'o`chirilgan'}\n"
        f"Groq: {key}\n"
        f"Qayerda: {SCOPES[get_setting('ai_scope', 'all')]}\n"
        f"Egasi yozsa AI to'xtaydi: {get_setting('ai_pause', DEFAULT_AI_PAUSE_MIN)} daqiqa\n\n"
        f"Ko'rsatma:\n{short}\n\n"
        "AI ishlamasa yoki limit tugasa, oddiy tayyor xabarlar ketadi."
    )


@dp.callback_query(F.data == "ai")
async def cb_ai(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer()


@dp.callback_query(F.data == "ai:toggle")
async def cb_ai_toggle(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    on = get_setting("ai_on", "1") == "1"
    set_setting("ai_on", "0" if on else "1")
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer("O'chirildi" if on else "Yoqildi")


@dp.callback_query(F.data == "ai:scope")
async def cb_ai_scope(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    order = ["all", "new", "existing"]
    cur = get_setting("ai_scope", "all")
    nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "all"
    set_setting("ai_scope", nxt)
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer(SCOPES[nxt])


@dp.callback_query(F.data == "ai:prompt")
async def cb_ai_prompt(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.set_state(Edit.prompt)
    await safe_edit(
        cb,
        "AI uchun yangi ko'rsatma matnini yuboring.\n\n"
        "Unda AI kim ekanini, qanday gapirishini va nimani bilishini yozing "
        "(masalan: ish vaqti, xizmatlar, narxlar).\n"
        "Bekor qilish: /cancel",
    )
    await cb.answer()


@dp.message(Edit.prompt, F.chat.type == "private")
async def set_prompt(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.text:
        await message.answer("Matn yuboring.")
        return
    set_setting("ai_prompt", message.text.strip())
    await state.clear()
    await message.answer("✅ Ko'rsatma saqlandi.", reply_markup=ai_kb())


@dp.callback_query(F.data == "ai:pause")
async def cb_ai_pause(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.set_state(Edit.aipause)
    await safe_edit(
        cb,
        f"Hozir: {get_setting('ai_pause', DEFAULT_AI_PAUSE_MIN)} daqiqa.\n\n"
        "Siz biror chatga o'zingiz javob yozsangiz, AI o'sha chatda necha daqiqa jim tursin?\n"
        "Sonni yozing (0 = to'xtamasin). Bekor qilish: /cancel",
    )
    await cb.answer()


@dp.message(Edit.aipause, F.chat.type == "private")
async def set_ai_pause(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not (message.text and message.text.strip().isdigit()):
        await message.answer("Faqat son yozing, masalan: 60")
        return
    set_setting("ai_pause", int(message.text.strip()))
    await state.clear()
    await message.answer("✅ Saqlandi.", reply_markup=ai_kb())


@dp.callback_query(F.data == "ai:reset")
async def cb_ai_reset(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    q("DELETE FROM settings WHERE key='ai_prompt'")
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer("Asliga qaytarildi")


@dp.callback_query(F.data == "ai:test")
async def cb_ai_test(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    if not GROQ_API_KEY:
        await cb.answer("GROQ_API_KEY kiritilmagan", show_alert=True)
        return
    await state.set_state(Edit.aitest)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data="ai")
    await safe_edit(
        cb,
        "Mijoz sifatida istalgan xabar yozing, AI qanday javob berishini ko'rasiz.\n"
        "Tugagach «Tayyor» ni bosing.",
        b.as_markup(),
    )
    await cb.answer()


@dp.message(Edit.aitest, F.chat.type == "private")
async def ai_test_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.text:
        await message.answer("Matn yozing.")
        return
    reply = await groq_chat(
        [
            {"role": "system", "content": get_prompt()},
            {"role": "user", "content": message.text},
        ]
    )
    await message.answer(reply or "❌ AI javob bermadi. Hosting loglarini tekshiring (kalit yoki limit).")


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    if GROQ_API_KEY:
        logging.info(
            "Bot ishga tushdi. AI kaliti: %s... (uzunligi %d)",
            GROQ_API_KEY[:4],
            len(GROQ_API_KEY),
        )
    else:
        logging.info("Bot ishga tushdi. AI kaliti kiritilmagan")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
