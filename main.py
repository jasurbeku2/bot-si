# -*- coding: utf-8 -*-
import asyncio
import base64
import csv
import io
import logging
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ======================================================================
#  SOZLAMALAR (hostingda Environment Variables orqali)
#   BOT_TOKEN        - majburiy
#   ADMIN_PASSWORD   - majburiy (/login uchun)
#   GROQ_API_KEY     - 1-AI (ixtiyoriy)
#   GEMINI_API_KEY   - 2-AI, zaxira (ixtiyoriy)
#   ADMIN_IDS        - ixtiyoriy, masalan 123456789 (faqat shu ID lar kira oladi)
#   TZ_OFFSET        - ixtiyoriy, soat farqi (standart 5 = O'zbekiston)
#   DB_PATH          - ixtiyoriy, masalan /data/bot.db
# ======================================================================


def clean_key(raw, pattern=None):
    """Kalitdagi ortiqcha belgilarni tozalaydi."""
    raw = raw or ""
    if pattern:
        m = re.search(pattern, raw)
        if m:
            return m.group(0)
    raw = raw.strip().strip("\"'")
    if "=" in raw:
        raw = raw.split("=")[-1]
    if raw.lower().startswith("bearer"):
        raw = raw[6:]
    return "".join(ch for ch in raw if 33 <= ord(ch) <= 126)


TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", ""))}
GROQ_API_KEY = clean_key(os.getenv("GROQ_API_KEY", ""), r"gsk_[A-Za-z0-9]+")
GEMINI_API_KEY = clean_key(os.getenv("GEMINI_API_KEY", ""), r"AIza[0-9A-Za-z_\-]{20,}")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
GROQ_VISION_MODEL = os.getenv(
    "GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"
).strip()
GROQ_STT_MODEL = os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
AI_ORDER = [x.strip() for x in os.getenv("AI_PROVIDERS", "groq,gemini").split(",") if x.strip()]
try:
    TZ_OFFSET = float(os.getenv("TZ_OFFSET", "5"))
except ValueError:
    TZ_OFFSET = 5.0

DEFAULT_COOLDOWN_MIN = 30
DEFAULT_AI_PAUSE_MIN = 60
AI_MAX_PER_HOUR = 20  # bitta chatga soatiga AI javoblar soni
HIST_LIMIT = 12  # AI ga beriladigan oxirgi xabarlar soni
DB_PATH = os.getenv("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db"))

DEFAULT_PROMPT = (
    "Sen akkaunt egasining Telegramdagi yordamchisisan (sun'iy intellekt). Egasi hozir band, "
    "shuning uchun mijozlarga qisqa, xushmuomala va aniq javob berasan.\n"
    "- Mijoz qaysi tilda yozsa, shu tilda javob ber (asosan o'zbekcha).\n"
    "- Javob 1-3 gapdan oshmasin.\n"
    "- Bilmagan narsangni o'ylab topma. Bilmasang: 'Admin tez orada o'zi javob beradi' de.\n"
    "- Pul, parol, karta raqami so'rama."
)
_pf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompt.txt")
if os.path.exists(_pf):
    with open(_pf, encoding="utf-8") as _f:
        DEFAULT_PROMPT = _f.read().strip() or DEFAULT_PROMPT

logging.basicConfig(level=logging.INFO)

if not TOKEN or not ADMIN_PASSWORD:
    sys.exit("XATO: BOT_TOKEN va ADMIN_PASSWORD muhit o'zgaruvchilarini kiriting.")

_db_dir = os.path.dirname(DB_PATH)
if _db_dir:
    os.makedirs(_db_dir, exist_ok=True)

TZ = timezone(timedelta(hours=TZ_OFFSET))

SLOTS = {
    "greet": "👋 Salomlashish (yangi odam)",
    "sorry": "🙏 Uzr xabari (yangi odam, 2-xabar)",
    "wait": "⏳ Kutish xabari (yozishgan chat)",
    "pool_sticker": "🎭 AI ishlatadigan stikerlar",
    "pool_voice": "🎤 AI ishlatadigan ovozli xabarlar",
}
POOLS = {"pool_sticker": "sticker", "pool_voice": "voice"}
SCOPES = {
    "all": "hamma chatlarda",
    "new": "faqat yangi odamlarga",
    "existing": "faqat yozishgan chatlarda",
}
MODES = {
    "default": "⚙️ Umumiy",
    "ai": "🤖 AI",
    "draft": "📝 Qoralama",
    "fixed": "📨 Tayyor xabar",
    "silent": "🔇 Jim",
}
STYLES = {
    "default": ("odatiy", ""),
    "rasmiy": ("rasmiy", "Rasmiy va hurmatli gapir. 'Siz' deb murojaat qil, hazil va emoji ishlatma."),
    "dostona": ("do'stona", "Iliq va do'stona gapir, oddiy so'zlar ishlat, ba'zan 🙂 qo'yishing mumkin."),
    "hazil": ("hazilkash", "Quvnoq va yengil hazil bilan gapir, lekin hech kimni xafa qilma."),
    "qisqa": ("juda qisqa", "Juda qisqa yoz: har javob bitta gap."),
}
STATUSES = {
    "none": ("belgilanmagan", ""),
    "majlis": ("majlisda", "Jasur hozir majlisda."),
    "dam": ("dam olmoqda", "Jasur hozir dam olmoqda."),
    "safar": ("safarda", "Jasur hozir safarda."),
    "yol": ("yo'lda", "Jasur hozir yo'lda."),
    "custom": ("o'zim yozgan", ""),
}
TOGGLES = {
    "notify_on": "1",
    "translate": "1",
    "human_delay": "1",
    "summary_on": "1",
    "backup_on": "1",
    "night_on": "0",
    "ai_on": "1",
}

# ======================================================================
#  MA'LUMOTLAR BAZASI
# ======================================================================
db = sqlite3.connect(DB_PATH)
db.executescript(
    """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY AUTOINCREMENT, slot TEXT, kind TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS chats(
    chat_id INTEGER PRIMARY KEY, last_auto REAL DEFAULT 0, last_owner REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS contacts(
    chat_id INTEGER PRIMARY KEY, name TEXT DEFAULT '', username TEXT DEFAULT '',
    note TEXT DEFAULT '', mode TEXT DEFAULT 'default', bc_id TEXT DEFAULT '',
    first_seen REAL DEFAULT 0, last_seen REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS msgs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, msg_id INTEGER,
    role TEXT, text TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS msgs_chat ON msgs(chat_id, id);
CREATE TABLE IF NOT EXISTS kb(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT);
CREATE TABLE IF NOT EXISTS kw(id INTEGER PRIMARY KEY AUTOINCREMENT, kw TEXT, reply TEXT);
CREATE TABLE IF NOT EXISTS sp(id INTEGER PRIMARY KEY AUTOINCREMENT, md TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS leads(
    chat_id INTEGER PRIMARY KEY, name TEXT DEFAULT '', phone TEXT DEFAULT '',
    topic TEXT DEFAULT '', ts REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS drafts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, bc_id TEXT, text TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS reminders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, due REAL, text TEXT,
    done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, chat_id INTEGER, kind TEXT);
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


def tog(key):
    return get_setting(key, TOGGLES.get(key, "0")) == "1"


def get_items(slot):
    return q("SELECT id,kind,content FROM items WHERE slot=? ORDER BY id", (slot,))


def add_item(slot, kind, content):
    q("INSERT INTO items(slot,kind,content) VALUES(?,?,?)", (slot, kind, content))


def is_admin(user_id):
    if ADMIN_IDS and user_id not in ADMIN_IDS:
        return False
    return bool(q("SELECT 1 FROM admins WHERE user_id=?", (user_id,)))


def admin_ids():
    ids = set(ADMIN_IDS)
    ids.update(r[0] for r in q("SELECT user_id FROM admins"))
    owner = get_setting("owner_id")
    if owner and owner.lstrip("-").isdigit():
        ids.add(int(owner))
    return ids


def local_now():
    return datetime.now(TZ)


def fmt_ts(ts):
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M")


def today_start():
    return local_now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def log_event(chat_id, kind):
    q("INSERT INTO events(ts,chat_id,kind) VALUES(?,?,?)", (time.time(), chat_id, kind))


def rec_msg(chat_id, msg_id, role, text):
    q(
        "INSERT INTO msgs(chat_id,msg_id,role,text,ts) VALUES(?,?,?,?,?)",
        (chat_id, msg_id, role, (text or "")[:3000], time.time()),
    )
    q(
        "DELETE FROM msgs WHERE chat_id=? AND id NOT IN "
        "(SELECT id FROM msgs WHERE chat_id=? ORDER BY id DESC LIMIT 800)",
        (chat_id, chat_id),
    )


def hist_get(chat_id):
    rows = q(
        "SELECT role,text FROM msgs WHERE chat_id=? AND text!='' ORDER BY id DESC LIMIT ?",
        (chat_id, HIST_LIMIT),
    )
    out = []
    for role, text in reversed(rows):
        out.append({"role": "user" if role == "user" else "assistant", "content": text})
    return out


def get_prompt():
    return get_setting("ai_prompt") or DEFAULT_PROMPT


def chat_mode(chat_id):
    r = q("SELECT mode FROM contacts WHERE chat_id=?", (chat_id,))
    return r[0][0] if r and r[0][0] else "default"


def full_name(obj):
    first = getattr(obj, "first_name", "") or ""
    last = getattr(obj, "last_name", "") or ""
    return (first + " " + last).strip()


def upsert_contact(chat_id, name, username, bc_id):
    now = time.time()
    q(
        "INSERT INTO contacts(chat_id,name,username,bc_id,first_seen,last_seen) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET "
        "name=CASE WHEN excluded.name!='' THEN excluded.name ELSE name END, "
        "username=excluded.username, "
        "bc_id=CASE WHEN excluded.bc_id!='' THEN excluded.bc_id ELSE bc_id END, "
        "last_seen=excluded.last_seen",
        (chat_id, name or "", username or "", bc_id or "", now, now),
    )


# Birinchi ishga tushganda standart ma'lumotlar
if get_setting("seeded") is None:
    add_item("greet", "text", "Assalomu alaykum, {name}! 👋")
    add_item("sorry", "text", "Tez orada javob beraman. Noqulayliklar uchun uzr 🙏")
    add_item("wait", "text", "Admin tez orada javob beradi, iltimos kuting 🙏")
    set_setting("cooldown", DEFAULT_COOLDOWN_MIN)
    set_setting("seeded", 1)
if get_setting("seeded2") is None:
    q(
        "INSERT INTO sp(md,text) VALUES(?,?)",
        ("08-01", "Bugun Jasurning tug'ilgan kuni. Tabriklarga Jasur nomidan samimiy rahmat ayt."),
    )
    set_setting("seeded2", 1)

# ======================================================================
#  BOT
# ======================================================================
bot = Bot(TOKEN)
dp = Dispatcher()


class Edit(StatesGroup):
    adding = State()
    listadd = State()
    setval = State()
    prompt = State()
    aitest = State()
    note = State()
    reply = State()
    draftedit = State()
    search = State()


pending = {}  # chat_id -> {"texts": [], "name":..., "bc":..., "new": bool, "greeted": bool}
tasks = {}
processing = set()
suppress_del = {}  # chat_id -> vaqt (o'zimiz o'chirganda ogohlantirmaslik uchun)


# ----------------------------------------------------------------------
#  Yuborish yordamchilari
# ----------------------------------------------------------------------
async def bsend(chat_id, bc_id, text, role="ai"):
    last = None
    for i in range(0, len(text), 4000):
        part = text[i : i + 4000]
        last = await bot.send_message(chat_id, part, business_connection_id=bc_id)
        rec_msg(chat_id, last.message_id, role, part)
    return last


async def send_long(uid, text, **kw):
    for i in range(0, len(text), 4000):
        await bot.send_message(uid, text[i : i + 4000], **kw)


async def send_items(slot, chat_id, name, bc_id=None):
    """Slotdagi hamma narsani ketma-ket yuboradi."""
    for _id, kind, content in get_items(slot):
        try:
            sent = None
            shown = ""
            if kind == "text":
                shown = content.replace("{name}", name)
                sent = await bot.send_message(chat_id, shown, business_connection_id=bc_id)
            elif kind == "sticker":
                sent = await bot.send_sticker(chat_id, content, business_connection_id=bc_id)
            elif kind == "voice":
                sent = await bot.send_voice(chat_id, content, business_connection_id=bc_id)
            elif kind == "video_note":
                sent = await bot.send_video_note(chat_id, content, business_connection_id=bc_id)
            if sent is not None and bc_id:
                rec_msg(chat_id, sent.message_id, "ai", shown)
        except Exception as e:
            logging.warning("Yuborishda xato (%s): %s", kind, e)
        await asyncio.sleep(0.8)


async def send_pool(slot, chat_id, bc_id):
    items = get_items(slot)
    if not items:
        return
    _id, kind, content = random.choice(items)
    try:
        if kind == "sticker":
            sent = await bot.send_sticker(chat_id, content, business_connection_id=bc_id)
        else:
            sent = await bot.send_voice(chat_id, content, business_connection_id=bc_id)
        rec_msg(chat_id, sent.message_id, "ai", "")
    except Exception as e:
        logging.warning("Pool yuborishda xato: %s", e)


async def human_pause(chat_id, bc_id, text):
    """Odamdek 'yozmoqda...' ko'rsatib kutadi."""
    if not tog("human_delay"):
        return
    end = time.time() + min(max(len(text) / 22.0, 2.0), 9.0)
    while True:
        left = end - time.time()
        if left <= 0:
            break
        try:
            await bot.send_chat_action(chat_id, "typing", business_connection_id=bc_id)
        except Exception:
            pass
        await asyncio.sleep(min(4.0, left))


# ----------------------------------------------------------------------
#  AI: Groq + Gemini (zaxira)
# ----------------------------------------------------------------------
PROVIDERS = {}
if GROQ_API_KEY:
    PROVIDERS["groq"] = {
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": GROQ_API_KEY,
        "model": GROQ_MODEL,
        "tokens_key": "max_completion_tokens",
        "tokens": 900,
        "extra": {"reasoning_effort": "low"},
    }
if GEMINI_API_KEY:
    PROVIDERS["gemini"] = {
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key": GEMINI_API_KEY,
        "model": GEMINI_MODEL,
        "tokens_key": "max_tokens",
        "tokens": 1500,
        "extra": {"reasoning_effort": "none"},
    }
provider_block = {}  # nom -> shu vaqtgacha ishlatilmaydi


def ai_available():
    return any(n in PROVIDERS for n in AI_ORDER)


async def call_provider(name, messages, temperature=0.6, model=None):
    p = PROVIDERS[name]
    payload = {
        "model": model or p["model"],
        "messages": messages,
        "temperature": temperature,
        p["tokens_key"]: p["tokens"],
    }
    extra = dict(p["extra"])
    payload.update(extra)
    headers = {"Authorization": "Bearer " + p["key"], "Content-Type": "application/json"}
    try:
        timeout = aiohttp.ClientTimeout(total=45)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            for attempt in range(2):
                async with s.post(p["url"], json=payload, headers=headers) as r:
                    try:
                        data = await r.json(content_type=None)
                    except Exception:
                        data = {}
                    if r.status == 200:
                        txt = (data["choices"][0]["message"].get("content") or "").strip()
                        return txt or None
                    logging.warning("%s xato %s: %s", name, r.status, str(data)[:300])
                    if r.status == 429:
                        try:
                            wait = float(r.headers.get("retry-after", "60"))
                        except ValueError:
                            wait = 60.0
                        provider_block[name] = time.time() + min(max(wait, 10.0), 300.0)
                    elif r.status in (401, 403):
                        provider_block[name] = time.time() + 600
                    elif r.status == 400 and extra and attempt == 0:
                        for k in extra:
                            payload.pop(k, None)
                        extra = {}
                        continue
                    return None
    except Exception as e:
        logging.warning("%s ulanishda xato: %s", name, e)
        provider_block[name] = time.time() + 30
    return None


async def ai_complete(messages, temperature=0.6):
    """Avval 1-AI, ishlamasa 2-AI."""
    for name in AI_ORDER:
        if name not in PROVIDERS or provider_block.get(name, 0) > time.time():
            continue
        txt = await call_provider(name, messages, temperature)
        if txt:
            return txt
        logging.info("%s javob bermadi, keyingisiga o'tilmoqda", name)
    return None


async def vision_describe(img_bytes):
    b64 = base64.b64encode(img_bytes).decode()
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Rasmda nima borligini o'zbek tilida 1-2 gapda qisqa tasvirla. "
                    "Rasmda yozuv bo'lsa, uni ham yoz.",
                },
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
            ],
        }
    ]
    for name, model in (("groq", GROQ_VISION_MODEL), ("gemini", GEMINI_MODEL)):
        if name not in PROVIDERS or provider_block.get(name, 0) > time.time():
            continue
        txt = await call_provider(name, messages, 0.2, model=model)
        if txt:
            return txt
    return None


async def transcribe(audio_bytes):
    if "groq" not in PROVIDERS or provider_block.get("groq", 0) > time.time():
        return None
    try:
        fd = aiohttp.FormData()
        fd.add_field("file", audio_bytes, filename="voice.ogg", content_type="audio/ogg")
        fd.add_field("model", GROQ_STT_MODEL)
        fd.add_field("response_format", "json")
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                data=fd,
                headers={"Authorization": "Bearer " + GROQ_API_KEY},
            ) as r:
                data = await r.json(content_type=None)
                if r.status == 200:
                    return (data.get("text") or "").strip() or None
                logging.warning("Whisper xato %s: %s", r.status, str(data)[:200])
    except Exception as e:
        logging.warning("Whisper ulanishda xato: %s", e)
    return None


async def translate_uz(text):
    return await ai_complete(
        [
            {
                "role": "system",
                "content": "Matnni o'zbek tiliga (lotin yozuvida) tarjima qil. "
                "Faqat tarjimani yoz, izoh yozma.",
            },
            {"role": "user", "content": text[:1500]},
        ],
        0.2,
    )


# ----------------------------------------------------------------------
#  Matn tahlili
# ----------------------------------------------------------------------
URGENT_RE = re.compile(
    r"zarur|shoshil|favqulodda|tez yordam|срочн|помогит|urgent|emergency|asap|"
    r"halokat|avariya|baxtsiz|kasalxona|yong'in|yongin|politsiya",
    re.I,
)
SCAM_RE = re.compile(
    r"https?://|t\.me/|www\.|karta raqam|sms kod|kodni ayting|parol|yutdingiz|yutuq|"
    r"kripto|investitsiya|tez pul|bonus|airdrop|выигр|код из смс|переведи",
    re.I,
)
EN_RE = re.compile(r"\b(the|you|is|are|what|where|hello|please|thanks|how|can|your)\b", re.I)


def looks_urgent(t):
    return bool(URGENT_RE.search(t or ""))


def looks_scam(t):
    return bool(SCAM_RE.search(t or ""))


def needs_translation(t):
    t = t or ""
    cyr = len(re.findall(r"[А-Яа-яЁё]", t))
    lat = len(re.findall(r"[A-Za-z]", t))
    if cyr >= 4 and cyr / max(cyr + lat, 1) > 0.5:
        return True
    return len(EN_RE.findall(t)) >= 2


TAG_RE = re.compile(r"\[\s*(ZARUR|STIKER|GOLOS)\s*\]", re.I)
LEAD_RE = re.compile(r"\[\s*MA.{0,2}LUMOT\s*:(.*?)\]", re.I | re.S)


def parse_tags(raw):
    tags = {t.upper() for t in TAG_RE.findall(raw)}
    lead = {}
    m = LEAD_RE.search(raw)
    if m:
        for part in re.split(r"[;\n]", m.group(1)):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip().lower(), v.strip()
            if not v or v.lower() in ("noma'lum", "yo'q", "-", "none", "nomalum"):
                continue
            if k.startswith("ism"):
                lead["name"] = v
            elif k.startswith("tel"):
                lead["phone"] = v
            elif k.startswith("mas"):
                lead["topic"] = v
    text = LEAD_RE.sub("", TAG_RE.sub("", raw)).strip()
    return text, tags, lead


def save_lead(chat_id, lead):
    if not lead:
        return
    q("INSERT OR IGNORE INTO leads(chat_id,ts) VALUES(?,?)", (chat_id, time.time()))
    for col in ("name", "phone", "topic"):
        if lead.get(col):
            q(f"UPDATE leads SET {col}=?, ts=? WHERE chat_id=?", (lead[col][:300], time.time(), chat_id))


def match_keyword(text):
    low = (text or "").lower()
    for _id, kws, reply in q("SELECT id,kw,reply FROM kw ORDER BY id"):
        for k in kws.split(","):
            k = k.strip().lower()
            if k and k in low:
                return reply
    return None


def night_now():
    if not tog("night_on"):
        return False
    s = int(get_setting("night_start", 23))
    e = int(get_setting("night_end", 7))
    h = local_now().hour
    return (h >= s or h < e) if s > e else (s <= h < e)


def build_system(chat_id, name):
    parts = [get_prompt()]
    ln = local_now()
    parts.append("\n# HOZIRGI VAQT\nO'zbekiston vaqti: " + ln.strftime("%d.%m.%Y %H:%M") + ".")
    kb = [r[0] for r in q("SELECT text FROM kb ORDER BY id")]
    if kb:
        body = "\n".join("- " + t for t in kb)[:6000]
        parts.append("\n# BILIM BAZASI (ishonchli ma'lumot, javobda foydalan)\n" + body)
    st = get_setting("status", "none")
    stext = get_setting("status_text", "") if st == "custom" else STATUSES.get(st, ("", ""))[1]
    if stext:
        parts.append(
            "\n# HOZIRGI HOLAT\n"
            + stext
            + " Bu holatni Jasurning o'zi belgilagan, shuning uchun mijoz so'raganda shuni ayt "
            "('qayerda?' haqidagi umumiy qoidadan ustun). Tafsilot to'qima."
        )
    sty = STYLES.get(get_setting("style", "default"), ("", ""))[1]
    if sty:
        parts.append("\n# USLUB\n" + sty)
    if night_now():
        parts.append(
            "\n# TUN REJIMI\nHozir kech/tun vaqti. Jasur ertalab javob berishini ayt "
            "(aniq soat va'da qilma)."
        )
    for (t,) in q("SELECT text FROM sp WHERE md=?", (ln.strftime("%m-%d"),)):
        parts.append("\n# BUGUN MAXSUS KUN\n" + t)
    r = q("SELECT note FROM contacts WHERE chat_id=?", (chat_id,))
    note = r[0][0] if r and r[0][0] else ""
    who = "Mijozning ismi: " + (name or "noma'lum") + "."
    if note:
        who += " Jasur bu odam haqida shunday eslatma qoldirgan: " + note
    parts.append("\n# MIJOZ\n" + who)
    tags = [
        "[ZARUR] - masala juda zarur/shoshilinch bo'lsa.",
        "[MA'LUMOT: ism=...; telefon=...; masala=...] - mijoz ism, telefon yoki masalasini "
        "aytganda (bilganlaringni yoz).",
    ]
    if get_items("pool_sticker"):
        tags.append("[STIKER] - suhbat iliq va quvnoq bo'lsa, stiker mos tushsa (kamdan-kam).")
    if get_items("pool_voice"):
        tags.append("[GOLOS] - 'keyinroq javob beraman' kabi holatda ovozli xabar mos bo'lsa (juda kam).")
    parts.append(
        "\n# MAXSUS BELGILAR\nKerak bo'lsa, javob matni OXIRIGA quyidagilarni yoz "
        "(mijoz ularni ko'rmaydi):\n" + "\n".join(tags)
    )
    return "\n".join(parts)


ai_times = {}


def ai_allowed(chat_id):
    now = time.time()
    lst = [t for t in ai_times.get(chat_id, []) if now - t < 3600]
    ai_times[chat_id] = lst
    return len(lst) < AI_MAX_PER_HOUR


async def gen_reply(chat_id, name, bc_id):
    """(matn, belgilar, lead) yoki None."""
    if not ai_allowed(chat_id):
        return None
    try:
        await bot.send_chat_action(chat_id, "typing", business_connection_id=bc_id)
    except Exception:
        pass
    raw = await ai_complete(
        [{"role": "system", "content": build_system(chat_id, name)}] + hist_get(chat_id)
    )
    if not raw:
        return None
    ai_times.setdefault(chat_id, []).append(time.time())
    return parse_tags(raw)


# ----------------------------------------------------------------------
#  Kontent ajratish (matn / ovoz / rasm)
# ----------------------------------------------------------------------
async def extract_content(message: Message):
    if message.text:
        return message.text
    cap = message.caption or ""
    try:
        if message.voice:
            if (message.voice.duration or 0) <= 180:
                buf = await bot.download(message.voice)
                text = await transcribe(buf.read())
                if text:
                    return "[ovozli xabar] " + text
            return "[ovozli xabar, matnga aylantirib bo'lmadi]"
        if message.photo:
            buf = await bot.download(message.photo[-1])
            desc = await vision_describe(buf.read())
            base = "[rasm: " + desc + "]" if desc else "[rasm]"
            return (base + " " + cap).strip()
    except Exception as e:
        logging.warning("Kontentni o'qishda xato: %s", e)
        return "[ovozli xabar]" if message.voice else "[rasm]"
    if message.sticker:
        return "[stiker " + (message.sticker.emoji or "") + "]"
    if message.video_note:
        return "[dumaloq video]"
    if message.video:
        return ("[video] " + cap).strip()
    if message.document:
        return ("[fayl: " + (message.document.file_name or "") + "] " + cap).strip()
    if message.location:
        return "[joylashuv yuborildi]"
    if message.contact:
        return "[kontakt yuborildi]"
    return cap or "[xabar]"


# ----------------------------------------------------------------------
#  Qaror: AI / qoralama / tayyor xabar / jim
# ----------------------------------------------------------------------
def decide(chat_id, is_new):
    mode = chat_mode(chat_id)
    if mode in ("silent", "fixed"):
        return mode
    if not ai_available():
        return "fixed"
    if mode in ("ai", "draft"):
        return mode
    if not tog("ai_on"):
        return "fixed"
    scope = get_setting("ai_scope", "all")
    ok = scope == "all" or (scope == "new" and is_new) or (scope == "existing" and not is_new)
    if not ok:
        return "fixed"
    return "draft" if get_setting("ai_global_mode", "auto") == "draft" else "ai"


# ----------------------------------------------------------------------
#  Ogohlantirishlar
# ----------------------------------------------------------------------
def notif_kb(chat_id, draft_id=None):
    b = InlineKeyboardBuilder()
    if draft_id:
        b.button(text="✅ Yubor", callback_data="dr:send:%d" % draft_id)
        b.button(text="✏️ O'zgartirish", callback_data="dr:edit:%d" % draft_id)
        b.button(text="🗑 Bekor", callback_data="dr:del:%d" % draft_id)
    if chat_mode(chat_id) in ("fixed", "silent"):
        b.button(text="▶️ AI yoqish", callback_data="cm:%d:ai" % chat_id)
    else:
        b.button(text="⏹ AI o'chirish", callback_data="cm:%d:fixed" % chat_id)
    b.button(text="✍️ Javob yozish", callback_data="rp:%d" % chat_id)
    b.button(text="👤 Chat", callback_data="ct:%d" % chat_id)
    if draft_id:
        b.adjust(3, 1, 2)
    else:
        b.adjust(1, 2)
    return b.as_markup()


async def send_admins(text, **kw):
    for uid in admin_ids():
        try:
            await bot.send_message(uid, text[:4000], **kw)
        except Exception as e:
            logging.warning("Adminga yuborib bo'lmadi (%s): %s", uid, e)


async def notify_admins(chat_id, name, username, combined, urgent, scam, kind, reply, draft_id):
    if not tog("notify_on") and not urgent:
        return
    head = []
    if urgent:
        head.append("🚨 ZARUR")
    if scam:
        head.append("⚠️ shubhali")
    lines = []
    if head:
        lines.append(" ".join(head))
    who = name or "Noma'lum"
    if username:
        who += " (@" + username + ")"
    lines.append("👤 " + who)
    lines.append("💬 " + combined[:800])
    if tog("translate") and needs_translation(combined):
        tr = await translate_uz(combined)
        if tr:
            lines.append("🌐 Tarjima: " + tr[:600])
    if kind == "draft":
        lines.append("📝 AI qoralamasi (hali yuborilmagan):\n" + (reply or "")[:900])
    elif kind == "ai":
        lines.append("🤖 AI javobi: " + (reply or "(faqat stiker/ovoz)")[:800])
    elif kind:
        lines.append("📨 " + kind + (": " + reply[:500] if reply else ""))
    else:
        lines.append("— javob yuborilmadi")
    lead = q("SELECT name,phone,topic FROM leads WHERE chat_id=?", (chat_id,))
    if lead and any(lead[0]):
        n, p, t = lead[0]
        lines.append("📋 Ma'lumot: ism=%s, tel=%s, masala=%s" % (n or "-", p or "-", t or "-"))
    await send_admins("\n".join(lines), reply_markup=notif_kb(chat_id, draft_id))


# ----------------------------------------------------------------------
#  Asosiy ishlov: debounce + process
# ----------------------------------------------------------------------
def schedule(chat_id):
    if chat_id in processing:
        return
    t = tasks.get(chat_id)
    if t and not t.done():
        t.cancel()
    tasks[chat_id] = asyncio.create_task(delayed(chat_id))


async def delayed(chat_id):
    try:
        await asyncio.sleep(int(get_setting("debounce", 6)))
    except asyncio.CancelledError:
        return
    processing.add(chat_id)
    try:
        await process(chat_id)
    except Exception:
        logging.exception("process xatosi")
    finally:
        processing.discard(chat_id)
    if pending.get(chat_id):
        schedule(chat_id)


async def process(chat_id):
    ctx = pending.pop(chat_id, None)
    if not ctx or not ctx["texts"]:
        return
    name, bc_id, is_new = ctx["name"], ctx["bc"], ctx["new"]
    combined = "\n".join(ctx["texts"])
    now = time.time()
    mode = decide(chat_id, is_new)
    urgent, scam = looks_urgent(combined), looks_scam(combined)
    kind, reply, draft_id = None, None, None
    handled = False
    row = q("SELECT last_auto,last_owner FROM chats WHERE chat_id=?", (chat_id,))
    last_auto, last_owner = row[0] if row else (0, 0)
    uname = (q("SELECT username FROM contacts WHERE chat_id=?", (chat_id,)) or [[""]])[0][0]

    if mode != "silent":
        # 1) kalit so'zli javob
        kwr = match_keyword(combined)
        if kwr:
            await human_pause(chat_id, bc_id, kwr)
            await bsend(chat_id, bc_id, kwr)
            kind, reply, handled = "Kalit so'zli javob yuborildi", kwr, True
            log_event(chat_id, "kw")
        # 2) AI
        if not handled and mode in ("ai", "draft"):
            pause = int(get_setting("ai_pause", DEFAULT_AI_PAUSE_MIN)) * 60
            if now - last_owner >= pause:
                res = await gen_reply(chat_id, name, bc_id)
                if res is not None:
                    text, tags, lead = res
                    save_lead(chat_id, lead)
                    if "ZARUR" in tags:
                        urgent = True
                    if mode == "draft":
                        if text:
                            q(
                                "INSERT INTO drafts(chat_id,bc_id,text,ts) VALUES(?,?,?,?)",
                                (chat_id, bc_id, text, now),
                            )
                            draft_id = q("SELECT MAX(id) FROM drafts")[0][0]
                            kind, reply, handled = "draft", text, True
                            log_event(chat_id, "draft")
                    else:
                        if text:
                            await human_pause(chat_id, bc_id, text)
                            await bsend(chat_id, bc_id, text)
                        if "STIKER" in tags:
                            await send_pool("pool_sticker", chat_id, bc_id)
                        if "GOLOS" in tags:
                            await send_pool("pool_voice", chat_id, bc_id)
                        kind, reply, handled = "ai", text, True
                        log_event(chat_id, "ai")
        # 3) tayyor xabarlar (zaxira)
        if not handled:
            if is_new:
                await send_items("sorry", chat_id, name, bc_id)
                kind, reply = "Uzr xabari yuborildi", ""
                log_event(chat_id, "fixed")
            else:
                cooldown = int(get_setting("cooldown", DEFAULT_COOLDOWN_MIN)) * 60
                if now - max(last_auto, last_owner) >= cooldown:
                    await send_items("wait", chat_id, name, bc_id)
                    kind, reply = "Kutish xabari yuborildi", ""
                    log_event(chat_id, "fixed")
        if handled or kind:
            q("UPDATE chats SET last_auto=? WHERE chat_id=?", (time.time(), chat_id))
    if urgent:
        log_event(chat_id, "urgent")
    await notify_admins(chat_id, name, uname, combined, urgent, scam, kind, reply, draft_id)


# ----------------------------------------------------------------------
#  Business hodisalari
# ----------------------------------------------------------------------
@dp.business_connection()
async def on_bconn(conn: BusinessConnection):
    try:
        set_setting("owner_id", conn.user.id)
        logging.info("Business ulandi: owner=%s", conn.user.id)
    except Exception:
        pass


@dp.business_message()
async def on_business(message: Message):
    if not message.from_user or message.chat.type != "private":
        return
    chat_id = message.chat.id
    now = time.time()
    bc_id = message.business_connection_id

    # Akkaunt egasining o'z xabari
    if message.from_user.id != chat_id:
        if get_setting("owner_id") != str(message.from_user.id):
            set_setting("owner_id", message.from_user.id)
        upsert_contact(chat_id, full_name(message.chat), message.chat.username, bc_id)
        q(
            "INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,0,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET last_owner=excluded.last_owner",
            (chat_id, now),
        )
        text = message.text or message.caption or ""
        rec_msg(chat_id, message.message_id, "owner", text)
        return

    if message.from_user.is_bot:
        return

    name = full_name(message.from_user)
    first = message.from_user.first_name or ""
    is_new = not q("SELECT 1 FROM chats WHERE chat_id=?", (chat_id,))
    if is_new:
        q("INSERT INTO chats(chat_id,last_auto,last_owner) VALUES(?,0,0)", (chat_id,))
    upsert_contact(chat_id, name, message.from_user.username, bc_id)
    log_event(chat_id, "in")

    content = await extract_content(message)
    rec_msg(chat_id, message.message_id, "user", content)

    ctx = pending.setdefault(
        chat_id, {"texts": [], "name": name, "bc": bc_id, "new": False, "greeted": False}
    )
    ctx["texts"].append(content)
    ctx["bc"] = bc_id
    ctx["name"] = name
    ctx["new"] = ctx["new"] or is_new
    if is_new and not ctx["greeted"] and chat_mode(chat_id) != "silent":
        ctx["greeted"] = True
        await send_items("greet", chat_id, first, bc_id)
    schedule(chat_id)


@dp.edited_business_message()
async def on_business_edit(message: Message):
    if not message.from_user or message.chat.type != "private":
        return
    chat_id = message.chat.id
    if message.from_user.id != chat_id:
        return
    new = message.text or message.caption or ""
    r = q("SELECT id,text FROM msgs WHERE chat_id=? AND msg_id=?", (chat_id, message.message_id))
    old = r[0][1] if r else ""
    if r:
        q("UPDATE msgs SET text=? WHERE id=?", (new, r[0][0]))
    if tog("notify_on"):
        who = full_name(message.from_user) or "Noma'lum"
        await send_admins(
            "✏️ %s xabarini o'zgartirdi\nOldin: %s\nHozir: %s" % (who, old[:500] or "?", new[:500])
        )


@dp.deleted_business_messages()
async def on_business_deleted(ev: BusinessMessagesDeleted):
    chat_id = ev.chat.id
    if suppress_del.get(chat_id, 0) > time.time():
        return
    texts = []
    for mid in ev.message_ids:
        r = q("SELECT role,text FROM msgs WHERE chat_id=? AND msg_id=?", (chat_id, mid))
        if r and r[0][0] == "user":
            texts.append(r[0][1] or "(matnsiz)")
    if texts and tog("notify_on"):
        who = full_name(ev.chat) or "Noma'lum"
        await send_admins(
            "🗑 %s %d ta xabarni o'chirdi:\n" % (who, len(texts)) + "\n".join("• " + t[:300] for t in texts[:10])
        )


# ======================================================================
#  ADMIN: kirish va buyruqlar
# ======================================================================
fails = {}


def menu_kb():
    b = InlineKeyboardBuilder()
    for k in ("greet", "sorry", "wait"):
        b.button(text=SLOTS[k], callback_data="slot:" + k)
    b.button(text="🤖 AI sozlamalari", callback_data="ai")
    b.button(text="👥 Chatlar", callback_data="cl:0")
    b.button(text="📚 Bilim bazasi", callback_data="ls:kb")
    b.button(text="🔑 Kalit so'zli javoblar", callback_data="ls:kw")
    b.button(text="🎉 Maxsus kunlar", callback_data="ls:sp")
    b.button(text="🎛 Rejimlar", callback_data="rj")
    b.button(text="⚙️ Sozlamalar", callback_data="st")
    b.button(text="📊 Statistika", callback_data="stats")
    b.button(text="🔎 Qidiruv", callback_data="se")
    b.button(text="📥 Excel", callback_data="xl")
    b.button(text="💾 Zaxira nusxa", callback_data="bk")
    b.adjust(1, 1, 1, 1, 2, 2, 2, 2, 2, 1)
    return b.as_markup()


HELP = (
    "Buyruqlar:\n"
    "/start - bosh menyu\n"
    "/login parol - kirish\n"
    "/logout - chiqish\n"
    "/cancel - bekor qilish\n"
    "/eslat 18:00 matn - eslatma (yoki /eslat 30m matn, /eslat 2h matn)\n"
    "/eslatmalar - eslatmalar ro'yxati\n"
    "/qidir savol - suhbatlardan qidirish\n"
    "/backup - bazani fayl qilib olish"
)


@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer("Admin panel:", reply_markup=menu_kb())
    else:
        await message.answer("Admin uchun: /login parol")


@dp.message(Command("help"), F.chat.type == "private")
async def cmd_help(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(HELP)


@dp.message(Command("login"), F.chat.type == "private")
async def cmd_login(message: Message, command: CommandObject):
    uid = message.from_user.id
    tries, blocked_until = fails.get(uid, (0, 0))
    if time.time() < blocked_until:
        await message.answer("Ko'p xato urinish. 10 daqiqadan keyin qayta urinib ko'ring.")
        return
    password = (command.args or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if ADMIN_IDS and uid not in ADMIN_IDS:
        await bot.send_message(uid, "❌ Sizga ruxsat berilmagan.")
        return
    if password == ADMIN_PASSWORD:
        q("INSERT OR IGNORE INTO admins(user_id) VALUES(?)", (uid,))
        fails.pop(uid, None)
        await bot.send_message(uid, "✅ Xush kelibsiz, admin!", reply_markup=menu_kb())
    else:
        tries += 1
        fails[uid] = (0, time.time() + 600) if tries >= 5 else (tries, 0)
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


@dp.message(Command("eslat"), F.chat.type == "private")
async def cmd_eslat(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    args = (command.args or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})\s+(.+)$", args, re.S)
    m2 = re.match(r"^(\d+)\s*([mhMH])\s+(.+)$", args, re.S)
    now = local_now()
    if m:
        dt = now.replace(hour=int(m.group(1)) % 24, minute=int(m.group(2)) % 60, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        text = m.group(3)
    elif m2:
        n = int(m2.group(1))
        dt = now + (timedelta(minutes=n) if m2.group(2).lower() == "m" else timedelta(hours=n))
        text = m2.group(3)
    else:
        await message.answer("Format: /eslat 18:00 mijozga qo'ng'iroq\nyoki /eslat 30m matn, /eslat 2h matn")
        return
    q("INSERT INTO reminders(user_id,due,text) VALUES(?,?,?)", (message.from_user.id, dt.timestamp(), text))
    await message.answer("⏰ Eslatma qo'yildi: " + dt.strftime("%d.%m %H:%M"))


@dp.message(Command("eslatmalar"), F.chat.type == "private")
async def cmd_eslatmalar(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = q("SELECT due,text FROM reminders WHERE done=0 AND user_id=? ORDER BY due", (message.from_user.id,))
    if not rows:
        await message.answer("Eslatmalar yo'q.")
        return
    await message.answer("\n".join("⏰ %s - %s" % (fmt_ts(d), t[:100]) for d, t in rows))


@dp.message(Command("backup"), F.chat.type == "private")
async def cmd_backup(message: Message):
    if is_admin(message.from_user.id):
        await send_backup([message.from_user.id])


@dp.message(Command("qidir"), F.chat.type == "private")
async def cmd_qidir(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    if not command.args:
        await message.answer("Masalan: /qidir Ali bilan nima haqida gaplashdik?")
        return
    await message.answer("🔎 Qidiryapman...")
    await send_long(message.from_user.id, await do_search(command.args))


# ======================================================================
#  ADMIN: tayyor xabarlar (slotlar)
# ======================================================================
async def safe_edit(cb: CallbackQuery, text, kb=None):
    try:
        await cb.message.edit_text(text[:4000], reply_markup=kb)
    except Exception:
        pass


async def admin_only(cb: CallbackQuery) -> bool:
    if not is_admin(cb.from_user.id):
        await cb.answer("Avval /login qiling", show_alert=True)
        return False
    return True


def slot_kb(slot):
    b = InlineKeyboardBuilder()
    b.button(text="➕ Qo'shish", callback_data="add:" + slot)
    b.button(text="↩️ Oxirgisini o'chirish", callback_data="del:" + slot)
    b.button(text="🗑 Hammasini tozalash", callback_data="clear:" + slot)
    if slot not in POOLS:
        b.button(text="👁 Sinab ko'rish", callback_data="test:" + slot)
    b.button(text="⬅️ Orqaga", callback_data="ai" if slot in POOLS else "menu")
    b.adjust(1)
    return b.as_markup()


def slot_text(slot):
    lines = [SLOTS[slot], ""]
    items = get_items(slot)
    if not items:
        lines.append("(bo'sh)")
    icons = {"sticker": "🎭 Stiker", "voice": "🎤 Ovozli xabar", "video_note": "⭕ Dumaloq video"}
    for i, (_id, kind, content) in enumerate(items, 1):
        if kind == "text":
            short = content if len(content) <= 60 else content[:60] + "…"
            lines.append("%d. 📝 %s" % (i, short))
        else:
            lines.append("%d. %s" % (i, icons.get(kind, kind)))
    if slot in POOLS:
        lines.append("\nAI vaziyatga qarab shulardan tasodifiy birini yuboradi.")
    else:
        lines.append("\nMatnda {name} yozsangiz, odamning ismi qo'yiladi.")
    return "\n".join(lines)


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
    b.button(text="✅ Tayyor", callback_data="slot:" + slot)
    if slot == "pool_sticker":
        hint = "Endi stikerlarni yuboring."
    elif slot == "pool_voice":
        hint = "Endi ovozli xabarlarni yuboring."
    else:
        hint = "Endi yuboring: matn, stiker, ovozli xabar yoki dumaloq video."
    await safe_edit(cb, SLOTS[slot] + "\n\n" + hint + "\nTugagach «Tayyor» ni bosing.", b.as_markup())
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
        await message.answer("Matn, stiker, ovozli xabar yoki dumaloq video yuboring.")
        return
    if slot in POOLS and kind != POOLS[slot]:
        await message.answer("Bu bo'limga faqat " + ("stiker" if slot == "pool_sticker" else "ovozli xabar") + " qo'shiladi.")
        return
    add_item(slot, kind, content)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data="slot:" + slot)
    await message.answer("✅ Qo'shildi (jami %d ta)." % len(get_items(slot)), reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("del:"))
async def cb_del_last(cb: CallbackQuery):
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


# ======================================================================
#  ADMIN: ro'yxatlar (bilim bazasi, kalit so'zlar, maxsus kunlar)
# ======================================================================
LISTS = {
    "kb": (
        "📚 Bilim bazasi",
        "AI ishonib foydalanadigan ma'lumotlar: narx, ish vaqti, xizmatlar...\n"
        "Har bir yuborgan xabaringiz alohida qator bo'ladi.",
    ),
    "kw": (
        "🔑 Kalit so'zli javoblar",
        "Format: kalit = javob\nMasalan: narx, qancha = Narxlar: ...\n"
        "Mijoz xabarida kalit so'z bo'lsa, AI siz shu javob ketadi.",
    ),
    "sp": (
        "🎉 Maxsus kunlar",
        "Format: OY-KUN matn\nMasalan: 08-01 Bugun Jasurning tug'ilgan kuni, tabriklarga rahmat ayt.\n"
        "O'sha kuni AI shu ko'rsatmani hisobga oladi.",
    ),
}


def list_rows(kind):
    if kind == "kb":
        return [(i, t) for i, t in q("SELECT id,text FROM kb ORDER BY id")]
    if kind == "kw":
        return [(i, "%s → %s" % (k, r)) for i, k, r in q("SELECT id,kw,reply FROM kw ORDER BY id")]
    return [(i, "%s: %s" % (m, t)) for i, m, t in q("SELECT id,md,text FROM sp ORDER BY id")]


def list_add(kind, text):
    text = text.strip()
    if kind == "kb":
        q("INSERT INTO kb(text) VALUES(?)", (text[:1500],))
        return None
    if kind == "kw":
        if "=" not in text:
            return "Format: kalit = javob"
        k, r = text.split("=", 1)
        if not k.strip() or not r.strip():
            return "Format: kalit = javob"
        q("INSERT INTO kw(kw,reply) VALUES(?,?)", (k.strip(), r.strip()[:1500]))
        return None
    m = re.match(r"^(\d{1,2})-(\d{1,2})\s+(.+)$", text, re.S)
    if not m:
        return "Format: 08-01 matn"
    mm, dd = int(m.group(1)), int(m.group(2))
    if not (1 <= mm <= 12 and 1 <= dd <= 31):
        return "Oy 1-12, kun 1-31 bo'lishi kerak."
    q("INSERT INTO sp(md,text) VALUES(?,?)", ("%02d-%02d" % (mm, dd), m.group(3)[:800]))
    return None


def list_screen(kind):
    title, hint = LISTS[kind]
    rows = list_rows(kind)
    lines = [title, "", hint, ""]
    if not rows:
        lines.append("(bo'sh)")
    for n, (_i, d) in enumerate(rows, 1):
        lines.append("%d. %s" % (n, d[:120]))
    b = InlineKeyboardBuilder()
    b.button(text="➕ Qo'shish", callback_data="la:" + kind)
    b.button(text="↩️ Oxirgisini o'chirish", callback_data="ld:" + kind)
    b.button(text="🗑 Hammasini tozalash", callback_data="lc:" + kind)
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(1)
    return "\n".join(lines), b.as_markup()


@dp.callback_query(F.data.startswith("ls:"))
async def cb_ls(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    text, kb = list_screen(cb.data.split(":")[1])
    await safe_edit(cb, text, kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("la:"))
async def cb_la(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    kind = cb.data.split(":")[1]
    await state.set_state(Edit.listadd)
    await state.update_data(kind=kind)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data="ls:" + kind)
    await safe_edit(cb, LISTS[kind][0] + "\n\n" + LISTS[kind][1] + "\n\nYuboring. Tugagach «Tayyor».", b.as_markup())
    await cb.answer()


@dp.message(Edit.listadd, F.chat.type == "private")
async def listadd_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    kind = (await state.get_data()).get("kind")
    if not message.text:
        await message.answer("Matn yuboring.")
        return
    err = list_add(kind, message.text)
    if err:
        await message.answer("❌ " + err)
        return
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data="ls:" + kind)
    await message.answer("✅ Qo'shildi.", reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("ld:"))
async def cb_ld(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    kind = cb.data.split(":")[1]
    rows = list_rows(kind)
    if rows:
        q("DELETE FROM %s WHERE id=?" % kind, (rows[-1][0],))
    text, kb = list_screen(kind)
    await safe_edit(cb, text, kb)
    await cb.answer("O'chirildi")


@dp.callback_query(F.data.startswith("lc:"))
async def cb_lc(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    kind = cb.data.split(":")[1]
    q("DELETE FROM %s" % kind)
    text, kb = list_screen(kind)
    await safe_edit(cb, text, kb)
    await cb.answer("Tozalandi")


# ======================================================================
#  ADMIN: AI sozlamalari
# ======================================================================
def provider_status():
    out = []
    for name in AI_ORDER:
        if name in PROVIDERS:
            blocked = provider_block.get(name, 0) > time.time()
            out.append("%s (%s)%s" % (name, PROVIDERS[name]["model"], " ⏳limit" if blocked else " ✅"))
    return ", ".join(out) if out else "❌ kalit kiritilmagan"


def ai_kb():
    on = tog("ai_on")
    gm = get_setting("ai_global_mode", "auto")
    b = InlineKeyboardBuilder()
    b.button(text="🔴 AI ni o'chirish" if on else "🟢 AI ni yoqish", callback_data="tg:ai_on:ai")
    b.button(text="🎯 Qayerda ishlasin", callback_data="ai:scope")
    b.button(
        text="📝 Rejim: qoralama (men tasdiqlayman)" if gm == "draft" else "🤖 Rejim: to'liq avtomatik",
        callback_data="ai:gmode",
    )
    b.button(text="✏️ Ko'rsatma matni", callback_data="ai:prompt")
    b.button(text="⏸ Egasi yozsa to'xtash vaqti", callback_data="ed:ai_pause")
    b.button(text="🎭 AI stikerlari", callback_data="slot:pool_sticker")
    b.button(text="🎤 AI ovozlari", callback_data="slot:pool_voice")
    b.button(text="🧪 AI ni sinash", callback_data="ai:test")
    b.button(text="♻️ Ko'rsatmani asliga qaytarish", callback_data="ai:reset")
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(1, 1, 1, 1, 1, 2, 1, 1, 1)
    return b.as_markup()


def ai_text():
    prompt = get_prompt()
    short = prompt if len(prompt) <= 400 else prompt[:400] + "…"
    return (
        "🤖 AI sozlamalari\n\n"
        "Holati: %s\n"
        "AI lar (navbat bilan): %s\n"
        "Qayerda: %s\n"
        "Rejim: %s\n"
        "Egasi yozsa AI to'xtaydi: %s daqiqa\n\n"
        "Ko'rsatma:\n%s\n\n"
        "Birinchi AI ishlamasa, ikkinchisi javob beradi. Ikkalasi ham ishlamasa, tayyor xabarlar ketadi."
        % (
            "yoqilgan" if tog("ai_on") else "o'chirilgan",
            provider_status(),
            SCOPES[get_setting("ai_scope", "all")],
            "qoralama" if get_setting("ai_global_mode", "auto") == "draft" else "to'liq avtomatik",
            get_setting("ai_pause", DEFAULT_AI_PAUSE_MIN),
            short,
        )
    )


@dp.callback_query(F.data == "ai")
async def cb_ai(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer()


@dp.callback_query(F.data == "ai:scope")
async def cb_ai_scope(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    order = ["all", "new", "existing"]
    cur = get_setting("ai_scope", "all")
    nxt = order[(order.index(cur) + 1) % 3] if cur in order else "all"
    set_setting("ai_scope", nxt)
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer(SCOPES[nxt])


@dp.callback_query(F.data == "ai:gmode")
async def cb_ai_gmode(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    cur = get_setting("ai_global_mode", "auto")
    set_setting("ai_global_mode", "auto" if cur == "draft" else "draft")
    await safe_edit(cb, ai_text(), ai_kb())
    await cb.answer()


@dp.callback_query(F.data == "ai:prompt")
async def cb_ai_prompt(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.set_state(Edit.prompt)
    await safe_edit(
        cb,
        "AI uchun yangi ko'rsatma yuboring (Telegram bir xabarga 4096 belgigacha sig'diradi).\n"
        "Katta ko'rsatma uchun prompt.txt faylini tahrirlang.\nBekor qilish: /cancel",
    )
    await cb.answer()


@dp.message(Edit.prompt, F.chat.type == "private")
async def set_prompt(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    set_setting("ai_prompt", message.text.strip())
    await state.clear()
    await message.answer("✅ Ko'rsatma saqlandi.", reply_markup=ai_kb())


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
    if not ai_available():
        await cb.answer("AI kaliti kiritilmagan", show_alert=True)
        return
    await state.set_state(Edit.aitest)
    b = InlineKeyboardBuilder()
    b.button(text="✅ Tayyor", callback_data="ai")
    await safe_edit(cb, "Mijoz sifatida xabar yozing, AI javobini ko'rasiz. Tugagach «Tayyor».", b.as_markup())
    await cb.answer()


@dp.message(Edit.aitest, F.chat.type == "private")
async def ai_test_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    raw = await ai_complete(
        [
            {"role": "system", "content": build_system(0, message.from_user.first_name or "")},
            {"role": "user", "content": message.text},
        ]
    )
    if not raw:
        await message.answer("❌ AI javob bermadi. Loglarni va kalitlarni tekshiring.")
        return
    text, tags, lead = parse_tags(raw)
    extra = ""
    if tags or lead:
        extra = "\n\n(belgilar: %s %s)" % (", ".join(sorted(tags)), lead or "")
    await message.answer((text or "(matnsiz)") + extra)


# ======================================================================
#  ADMIN: rejimlar va sozlamalar
# ======================================================================
def rj_text():
    st = get_setting("status", "none")
    stname = STATUSES.get(st, ("?", ""))[0]
    if st == "custom":
        stname += ": " + get_setting("status_text", "")
    return (
        "🎛 Rejimlar\n\n"
        "Uslub: %s\n"
        "Holat: %s\n"
        "Tun rejimi: %s (%s dan %s gacha)\n\n"
        "Uslub - AI qanday gapirishini o'zgartiradi.\n"
        "Holat - mijoz «u qayerda?» desa AI shuni aytadi.\n"
        "Tun rejimi - kechasi AI «ertalab javob beradi» deydi."
        % (
            STYLES.get(get_setting("style", "default"), ("?", ""))[0],
            stname,
            "yoqilgan" if tog("night_on") else "o'chirilgan",
            get_setting("night_start", 23),
            get_setting("night_end", 7),
        )
    )


def rj_kb():
    b = InlineKeyboardBuilder()
    b.button(text="🎨 Uslubni almashtirish", callback_data="rjs:style")
    b.button(text="📍 Holatni almashtirish", callback_data="rjs:status")
    b.button(text="✏️ O'z holatimni yozish", callback_data="ed:status_custom")
    b.button(text="🌙 Tun rejimi yoq/o'chir", callback_data="tg:night_on:rj")
    b.button(text="🕐 Tun soatlari", callback_data="ed:night_range")
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(1)
    return b.as_markup()


@dp.callback_query(F.data == "rj")
async def cb_rj(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    await safe_edit(cb, rj_text(), rj_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("rjs:"))
async def cb_rjs(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    which = cb.data.split(":")[1]
    table = STYLES if which == "style" else STATUSES
    keys = list(table.keys())
    cur = get_setting(which, "default" if which == "style" else "none")
    nxt = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0]
    if which == "status" and nxt == "custom" and not get_setting("status_text"):
        nxt = keys[0]
    set_setting(which, nxt)
    await safe_edit(cb, rj_text(), rj_kb())
    await cb.answer(table[nxt][0])


def st_text():
    return (
        "⚙️ Sozlamalar\n\n"
        "🔔 Ogohlantirishlar: %s\n"
        "🌐 Chet tilidan tarjima: %s\n"
        "⌨️ Insoniy kechikish: %s\n"
        "📅 Kunlik xulosa: %s (soat %s:00)\n"
        "💾 Kunlik zaxira nusxa: %s\n"
        "⏳ Xabarlarni birlashtirish: %s soniya\n"
        "⏱ Kutish xabari oralig'i: %s daqiqa\n"
        "🕐 Vaqt zonasi: UTC%+g"
        % (
            "ha" if tog("notify_on") else "yo'q",
            "ha" if tog("translate") else "yo'q",
            "ha" if tog("human_delay") else "yo'q",
            "ha" if tog("summary_on") else "yo'q",
            get_setting("summary_hour", 21),
            "ha" if tog("backup_on") else "yo'q",
            get_setting("debounce", 6),
            get_setting("cooldown", DEFAULT_COOLDOWN_MIN),
            TZ_OFFSET,
        )
    )


def st_kb():
    b = InlineKeyboardBuilder()
    b.button(text="🔔 Ogohlantirish", callback_data="tg:notify_on:st")
    b.button(text="🌐 Tarjima", callback_data="tg:translate:st")
    b.button(text="⌨️ Insoniy kechikish", callback_data="tg:human_delay:st")
    b.button(text="📅 Kunlik xulosa", callback_data="tg:summary_on:st")
    b.button(text="🕘 Xulosa soati", callback_data="ed:summary_hour")
    b.button(text="💾 Zaxira nusxa", callback_data="tg:backup_on:st")
    b.button(text="⏳ Birlashtirish soniyasi", callback_data="ed:debounce")
    b.button(text="⏱ Kutish oralig'i", callback_data="ed:cooldown")
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(2, 2, 2, 2, 1)
    return b.as_markup()


SCREENS = {
    "st": lambda: (st_text(), st_kb()),
    "rj": lambda: (rj_text(), rj_kb()),
    "ai": lambda: (ai_text(), ai_kb()),
}


@dp.callback_query(F.data == "st")
async def cb_st(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    await safe_edit(cb, st_text(), st_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("tg:"))
async def cb_tg(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    _, key, screen = cb.data.split(":")
    if key not in TOGGLES:
        await cb.answer()
        return
    set_setting(key, "0" if tog(key) else "1")
    text, kb = SCREENS[screen]()
    await safe_edit(cb, text, kb)
    await cb.answer("Yoqildi" if tog(key) else "O'chirildi")


# (matn, tekshiruv, qaytish ekrani)
ED_SPECS = {
    "debounce": ("Necha soniya kutib, ketma-ket xabarlarni birlashtirsin? (0-30)", "int:0:30", "st"),
    "summary_hour": ("Kunlik xulosa soat nechada yuborilsin? (0-23)", "int:0:23", "st"),
    "cooldown": ("«Kutish xabari» necha daqiqada bir marta yuborilsin? (0 = har safar)", "int:0:1440", "st"),
    "ai_pause": ("Siz chatga yozsangiz, AI o'sha chatda necha daqiqa jim tursin? (0 = to'xtamasin)", "int:0:1440", "ai"),
    "night_range": ("Tun soatlarini yozing, masalan: 23-7", "range", "rj"),
    "status_custom": ("Holatingizni yozing, masalan: «shifokorda» yoki «imtihonda»", "text", "rj"),
}


@dp.callback_query(F.data.startswith("ed:"))
async def cb_ed(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    key = cb.data.split(":")[1]
    await state.set_state(Edit.setval)
    await state.update_data(key=key)
    await safe_edit(cb, ED_SPECS[key][0] + "\n\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(Edit.setval, F.chat.type == "private")
async def setval_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    key = (await state.get_data()).get("key")
    _prompt, rule, screen = ED_SPECS[key]
    val = message.text.strip()
    if rule.startswith("int:"):
        _, lo, hi = rule.split(":")
        if not val.isdigit() or not (int(lo) <= int(val) <= int(hi)):
            await message.answer("0 dan %s gacha son yozing." % hi if lo == "0" else "Son yozing.")
            return
        set_setting(key, int(val))
    elif rule == "range":
        m = re.match(r"^(\d{1,2})\s*-\s*(\d{1,2})$", val)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 23:
            await message.answer("Format: 23-7")
            return
        set_setting("night_start", int(m.group(1)))
        set_setting("night_end", int(m.group(2)))
    else:
        set_setting("status_text", val[:200])
        set_setting("status", "custom")
    await state.clear()
    text, kb = SCREENS[screen]()
    await message.answer("✅ Saqlandi.\n\n" + text, reply_markup=kb)


# ======================================================================
#  ADMIN: chatlar ro'yxati va chat sahifasi
# ======================================================================
PAGE = 8


def chats_screen(page):
    total = q("SELECT COUNT(*) FROM contacts")[0][0]
    rows = q(
        "SELECT chat_id,name,username,mode FROM contacts ORDER BY last_seen DESC LIMIT ? OFFSET ?",
        (PAGE, page * PAGE),
    )
    b = InlineKeyboardBuilder()
    for cid, name, uname, mode in rows:
        label = (name or uname or str(cid))[:24]
        b.button(text="%s %s" % (MODES.get(mode, "⚙️")[:2], label), callback_data="ct:%d" % cid)
    nav = []
    if page > 0:
        nav.append(("◀️", "cl:%d" % (page - 1)))
    if (page + 1) * PAGE < total:
        nav.append(("▶️", "cl:%d" % (page + 1)))
    for t, d in nav:
        b.button(text=t, callback_data=d)
    b.button(text="⬅️ Orqaga", callback_data="menu")
    b.adjust(*([1] * len(rows) + ([len(nav)] if nav else []) + [1]))
    text = "👥 Chatlar (%d ta)\n\nBelgi: ⚙️ umumiy, 🤖 AI, 📝 qoralama, 📨 tayyor xabar, 🔇 jim.\nOdamni tanlang." % total
    return text, b.as_markup()


@dp.callback_query(F.data.startswith("cl:"))
async def cb_cl(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    text, kb = chats_screen(int(cb.data.split(":")[1]))
    await safe_edit(cb, text, kb)
    await cb.answer()


def contact_text(chat_id):
    r = q("SELECT name,username,note,mode,first_seen,last_seen FROM contacts WHERE chat_id=?", (chat_id,))
    if not r:
        return "Chat topilmadi."
    name, uname, note, mode, fs, ls = r[0]
    n = q("SELECT COUNT(*) FROM msgs WHERE chat_id=?", (chat_id,))[0][0]
    lines = [
        "👤 " + (name or "Noma'lum") + ((" (@" + uname + ")") if uname else ""),
        "ID: %d" % chat_id,
        "Holat: " + MODES.get(mode, mode),
        "Birinchi marta: " + fmt_ts(fs) + ", oxirgi: " + fmt_ts(ls),
        "Bot biladigan xabarlar: %d ta" % n,
    ]
    if note:
        lines.append("Eslatma: " + note)
    lead = q("SELECT name,phone,topic FROM leads WHERE chat_id=?", (chat_id,))
    if lead:
        ln, lp, lt = lead[0]
        lines.append("📋 Ma'lumot: ism=%s, tel=%s, masala=%s" % (ln or "-", lp or "-", lt or "-"))
    return "\n".join(lines)


def contact_kb(chat_id):
    cur = chat_mode(chat_id)
    b = InlineKeyboardBuilder()
    for m, label in MODES.items():
        b.button(text=("✅ " if m == cur else "") + label, callback_data="cs:%d:%s" % (chat_id, m))
    b.button(text="✏️ Eslatma", callback_data="nt:%d" % chat_id)
    b.button(text="📝 Mazmuni", callback_data="sm:%d" % chat_id)
    b.button(text="✍️ Javob yozish", callback_data="rp:%d" % chat_id)
    b.button(text="🗑 Xabarlarni o'chirish", callback_data="dl:%d" % chat_id)
    b.button(text="⬅️ Ro'yxat", callback_data="cl:0")
    b.adjust(2, 2, 1, 2, 2, 1)
    return b.as_markup()


@dp.callback_query(F.data.startswith("ct:"))
async def cb_ct(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.clear()
    cid = int(cb.data.split(":")[1])
    try:
        await cb.message.answer(contact_text(cid), reply_markup=contact_kb(cid))
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("cs:"))
async def cb_cs(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    _, cid, mode = cb.data.split(":")
    cid = int(cid)
    if mode in MODES:
        q("UPDATE contacts SET mode=? WHERE chat_id=?", (mode, cid))
    await safe_edit(cb, contact_text(cid), contact_kb(cid))
    await cb.answer(MODES.get(mode, ""))


def markup_draft_id(cb):
    try:
        for row in cb.message.reply_markup.inline_keyboard:
            for btn in row:
                if btn.callback_data and btn.callback_data.startswith("dr:send:"):
                    return int(btn.callback_data.split(":")[2])
    except Exception:
        pass
    return None


@dp.callback_query(F.data.startswith("cm:"))
async def cb_cm(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    _, cid, mode = cb.data.split(":")
    cid = int(cid)
    q("UPDATE contacts SET mode=? WHERE chat_id=?", (mode, cid))
    try:
        await cb.message.edit_reply_markup(reply_markup=notif_kb(cid, markup_draft_id(cb)))
    except Exception:
        pass
    await cb.answer("AI yoqildi" if mode == "ai" else "Bu chatda AI o'chirildi")


@dp.callback_query(F.data.startswith("nt:"))
async def cb_nt(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    cid = int(cb.data.split(":")[1])
    await state.set_state(Edit.note)
    await state.update_data(chat_id=cid)
    await cb.message.answer(
        "Bu odam haqida eslatma yozing (masalan: «do'st», «mijoz, narxni so'ragan»). "
        "AI shuni hisobga oladi. O'chirish uchun «-» yozing. Bekor: /cancel"
    )
    await cb.answer()


@dp.message(Edit.note, F.chat.type == "private")
async def note_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    cid = (await state.get_data()).get("chat_id")
    note = "" if message.text.strip() == "-" else message.text.strip()[:300]
    q("UPDATE contacts SET note=? WHERE chat_id=?", (note, cid))
    await state.clear()
    await message.answer(contact_text(cid), reply_markup=contact_kb(cid))


@dp.callback_query(F.data.startswith("sm:"))
async def cb_sm(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    cid = int(cb.data.split(":")[1])
    await cb.answer("Tayyorlanmoqda...")
    rows = q("SELECT role,text,ts FROM msgs WHERE chat_id=? AND text!='' ORDER BY id DESC LIMIT 60", (cid,))
    if not rows:
        await cb.message.answer("Bu chat bo'yicha xabarlar yo'q.")
        return
    conv = "\n".join(
        "[%s] %s: %s" % (fmt_ts(ts), "Mijoz" if role == "user" else "Jasur/AI", text[:300])
        for role, text, ts in reversed(rows)
    )
    out = await ai_complete(
        [
            {
                "role": "system",
                "content": "Suhbatni o'zbek tilida 3-6 gapda qisqacha xulosa qil: nima haqida gaplashildi, "
                "mijoz nima xohlaydi, nima qilish kerak. Faqat suhbatdagi ma'lumotdan foydalan.",
            },
            {"role": "user", "content": conv[:9000]},
        ],
        0.3,
    )
    await cb.message.answer("📝 Mazmuni:\n" + (out or "❌ AI javob bermadi."))


# ---- Javob yozish (admin botdan o'z nomidan yozadi) ----
@dp.callback_query(F.data.startswith("rp:"))
async def cb_rp(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    cid = int(cb.data.split(":")[1])
    await state.set_state(Edit.reply)
    await state.update_data(chat_id=cid)
    await cb.message.answer("✍️ Shu odamga yuboriladigan matnni yozing (sizning nomingizdan ketadi). Bekor: /cancel")
    await cb.answer()


@dp.message(Edit.reply, F.chat.type == "private")
async def reply_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    cid = (await state.get_data()).get("chat_id")
    r = q("SELECT bc_id FROM contacts WHERE chat_id=?", (cid,))
    await state.clear()
    if not r or not r[0][0]:
        await message.answer("❌ Bu chat uchun ulanish topilmadi.")
        return
    try:
        await bsend(cid, r[0][0], message.text, role="owner")
        q("UPDATE chats SET last_owner=? WHERE chat_id=?", (time.time(), cid))
        await message.answer("✅ Yuborildi.")
    except Exception as e:
        await message.answer("❌ Yuborib bo'lmadi: %s" % e)


# ---- Qoralama tugmalari ----
@dp.callback_query(F.data.startswith("dr:"))
async def cb_dr(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    _, act, did = cb.data.split(":")
    r = q("SELECT chat_id,bc_id,text FROM drafts WHERE id=?", (int(did),))
    if not r:
        await cb.answer("Qoralama topilmadi (allaqachon ishlatilgan).", show_alert=True)
        return
    cid, bc, text = r[0]
    if act == "send":
        try:
            await bsend(cid, bc, text)
            q("UPDATE chats SET last_auto=? WHERE chat_id=?", (time.time(), cid))
            q("DELETE FROM drafts WHERE id=?", (int(did),))
            log_event(cid, "ai")
            await cb.answer("✅ Yuborildi")
            await cb.message.edit_reply_markup(reply_markup=notif_kb(cid, None))
        except Exception as e:
            await cb.answer("Xato: %s" % e, show_alert=True)
    elif act == "del":
        q("DELETE FROM drafts WHERE id=?", (int(did),))
        await cb.answer("Bekor qilindi")
        await cb.message.edit_reply_markup(reply_markup=notif_kb(cid, None))
    elif act == "edit":
        await state.set_state(Edit.draftedit)
        await state.update_data(draft_id=int(did))
        await cb.message.answer("✏️ Yangi matnni yozing, shu yuboriladi. Bekor: /cancel")
        await cb.answer()


@dp.message(Edit.draftedit, F.chat.type == "private")
async def draftedit_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    did = (await state.get_data()).get("draft_id")
    r = q("SELECT chat_id,bc_id FROM drafts WHERE id=?", (did,))
    await state.clear()
    if not r:
        await message.answer("Qoralama topilmadi.")
        return
    cid, bc = r[0]
    try:
        await bsend(cid, bc, message.text)
        q("DELETE FROM drafts WHERE id=?", (did,))
        q("UPDATE chats SET last_auto=? WHERE chat_id=?", (time.time(), cid))
        await message.answer("✅ Yuborildi.")
    except Exception as e:
        await message.answer("❌ Yuborib bo'lmadi: %s" % e)


# ---- Xabarlarni o'chirish ----
@dp.callback_query(F.data.startswith("dl:"))
async def cb_dl(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    cid = int(cb.data.split(":")[1])
    n = q("SELECT COUNT(*) FROM msgs WHERE chat_id=?", (cid,))[0][0]
    b = InlineKeyboardBuilder()
    b.button(text="✅ Ha, o'chir", callback_data="dy:%d" % cid)
    b.button(text="❌ Yo'q", callback_data="ct:%d" % cid)
    b.adjust(2)
    await cb.message.answer(
        "⚠️ %s bilan bo'lgan, bot biladigan %d ta xabar o'chiriladi. Buni qaytarib bo'lmaydi.\n"
        "(Faqat bot ulangandan keyingi xabarlar o'chadi. Botga «xabarlarni o'chirish» ruxsati berilgan bo'lishi kerak.)\n\nAniqmi?"
        % ((q("SELECT name FROM contacts WHERE chat_id=?", (cid,)) or [["Bu odam"]])[0][0] or "Bu odam", n),
        reply_markup=b.as_markup(),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("dy:"))
async def cb_dy(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    cid = int(cb.data.split(":")[1])
    r = q("SELECT bc_id FROM contacts WHERE chat_id=?", (cid,))
    bc = r[0][0] if r else ""
    ids = [x[0] for x in q("SELECT msg_id FROM msgs WHERE chat_id=?", (cid,))]
    if not bc or not ids:
        await safe_edit(cb, "O'chiriladigan xabar topilmadi.")
        await cb.answer()
        return
    suppress_del[cid] = time.time() + 90
    ok, err = 0, None
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        try:
            await bot.delete_business_messages(business_connection_id=bc, message_ids=chunk)
            ok += len(chunk)
        except AttributeError:
            err = "aiogram versiyasi eski (requirements.txt da aiogram>=3.20 bo'lsin)."
            break
        except Exception as e:
            err = str(e)
            break
    if ok:
        q("DELETE FROM msgs WHERE chat_id=?", (cid,))
    msg = "🗑 %d ta xabar o'chirildi." % ok
    if err:
        msg += "\n❌ Xato: " + err
    await safe_edit(cb, msg)
    await cb.answer()


# ======================================================================
#  ADMIN: statistika, qidiruv, Excel, zaxira
# ======================================================================
def stats_text():
    now = time.time()
    t0 = today_start()
    wk = now - 7 * 86400

    def cnt(kind, since):
        return q("SELECT COUNT(*) FROM events WHERE kind=? AND ts>=?", (kind, since))[0][0]

    def uniq(since):
        return q("SELECT COUNT(DISTINCT chat_id) FROM events WHERE kind='in' AND ts>=?", (since,))[0][0]

    hours = {}
    for (ts,) in q("SELECT ts FROM events WHERE kind='in' AND ts>=?", (wk,)):
        h = datetime.fromtimestamp(ts, TZ).hour
        hours[h] = hours.get(h, 0) + 1
    peak = ""
    if hours:
        h = max(hours, key=hours.get)
        peak = "\nEng ko'p yoziladigan vaqt: %02d:00-%02d:00" % (h, (h + 1) % 24)
    return (
        "📊 Statistika\n\n"
        "BUGUN\n"
        "• Yozgan odamlar: %d, xabarlar: %d\n"
        "• AI javoblari: %d, tayyor xabarlar: %d, kalit so'zli: %d\n"
        "• Zarur: %d\n"
        "• Yangi odamlar: %d\n\n"
        "OXIRGI 7 KUN\n"
        "• Yozgan odamlar: %d, xabarlar: %d\n"
        "• AI javoblari: %d%s\n\n"
        "Jami tanilgan chatlar: %d\nKutayotgan qoralamalar: %d"
        % (
            uniq(t0), cnt("in", t0), cnt("ai", t0), cnt("fixed", t0), cnt("kw", t0), cnt("urgent", t0),
            q("SELECT COUNT(*) FROM contacts WHERE first_seen>=?", (t0,))[0][0],
            uniq(wk), cnt("in", wk), cnt("ai", wk), peak,
            q("SELECT COUNT(*) FROM contacts")[0][0],
            q("SELECT COUNT(*) FROM drafts")[0][0],
        )
    )


@dp.callback_query(F.data == "stats")
async def cb_stats(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Orqaga", callback_data="menu")
    await safe_edit(cb, stats_text(), b.as_markup())
    await cb.answer()


async def do_search(question):
    toks = [t for t in re.findall(r"\w{3,}", question.lower())][:6]
    rows = []
    if toks:
        clause = " OR ".join(["lower(m.text) LIKE ? OR lower(c.name) LIKE ?"] * len(toks))
        args = []
        for t in toks:
            args += ["%" + t + "%", "%" + t + "%"]
        rows = q(
            "SELECT c.name,m.role,m.text,m.ts FROM msgs m LEFT JOIN contacts c ON c.chat_id=m.chat_id "
            "WHERE m.text!='' AND (" + clause + ") ORDER BY m.id DESC LIMIT 60",
            tuple(args),
        )
    if not rows:
        rows = q(
            "SELECT c.name,m.role,m.text,m.ts FROM msgs m LEFT JOIN contacts c ON c.chat_id=m.chat_id "
            "WHERE m.text!='' ORDER BY m.id DESC LIMIT 50"
        )
    if not rows:
        return "Hali saqlangan suhbatlar yo'q."
    ctx = "\n".join(
        "[%s] %s (%s): %s" % (fmt_ts(ts), name or "?", "mijoz" if role == "user" else "Jasur/AI", text[:250])
        for name, role, text, ts in reversed(rows)
    )
    out = await ai_complete(
        [
            {
                "role": "system",
                "content": "Quyida suhbatlardan parchalar bor. Foydalanuvchi savoliga o'zbek tilida qisqa javob ber. "
                "Faqat shu parchalardagi ma'lumotdan foydalan. Topilmasa, 'topilmadi' de.",
            },
            {"role": "user", "content": "SUHBATLAR:\n" + ctx[:10000] + "\n\nSAVOL: " + question},
        ],
        0.2,
    )
    return out or "❌ AI javob bermadi."


@dp.callback_query(F.data == "se")
async def cb_se(cb: CallbackQuery, state: FSMContext):
    if not await admin_only(cb):
        return
    await state.set_state(Edit.search)
    await safe_edit(cb, "🔎 Savol yozing, masalan: «Ali bilan nima haqida gaplashdik?»\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(Edit.search, F.chat.type == "private")
async def search_msg(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id) or not message.text:
        return
    await state.clear()
    await message.answer("🔎 Qidiryapman...")
    await send_long(message.from_user.id, await do_search(message.text), reply_markup=None)
    await message.answer("Admin panel:", reply_markup=menu_kb())


def build_excel():
    contacts = q("SELECT chat_id,name,username,mode,note,first_seen,last_seen FROM contacts ORDER BY last_seen DESC")
    leads = q(
        "SELECT l.chat_id,c.name,c.username,l.name,l.phone,l.topic,l.ts FROM leads l "
        "LEFT JOIN contacts c ON c.chat_id=l.chat_id ORDER BY l.ts DESC"
    )
    try:
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Odamlar"
        ws.append(["ID", "Ism", "Username", "Holat", "Eslatma", "Birinchi marta", "Oxirgi marta"])
        for cid, n, u, m, note, fs, ls in contacts:
            ws.append([cid, n, u, m, note, fmt_ts(fs), fmt_ts(ls)])
        ws2 = wb.create_sheet("Ma'lumotlar")
        ws2.append(["ID", "Telegram ismi", "Username", "Aytgan ismi", "Telefon", "Masala", "Vaqt"])
        for cid, n, u, ln, ph, tp, ts in leads:
            ws2.append([cid, n, u, ln, ph, tp, fmt_ts(ts)])
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), "jigar_bot.xlsx"
    except ImportError:
        sio = io.StringIO()
        w = csv.writer(sio)
        w.writerow(["ID", "Telegram ismi", "Username", "Aytgan ismi", "Telefon", "Masala", "Vaqt"])
        for cid, n, u, ln, ph, tp, ts in leads:
            w.writerow([cid, n, u, ln, ph, tp, fmt_ts(ts)])
        return sio.getvalue().encode("utf-8-sig"), "jigar_bot.csv"


@dp.callback_query(F.data == "xl")
async def cb_xl(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    data, fname = build_excel()
    await cb.message.answer_document(BufferedInputFile(data, filename=fname), caption="Odamlar va yig'ilgan ma'lumotlar")
    await cb.answer()


def make_backup_bytes():
    path = DB_PATH + ".bak"
    dst = sqlite3.connect(path)
    db.backup(dst)
    dst.close()
    with open(path, "rb") as f:
        data = f.read()
    os.remove(path)
    return data


async def send_backup(to_ids=None):
    data = make_backup_bytes()
    name = "bot_backup_%s.db" % local_now().strftime("%Y%m%d")
    for uid in to_ids or admin_ids():
        try:
            await bot.send_document(
                uid, BufferedInputFile(data, filename=name),
                caption="💾 Baza nusxasi (ichida suhbatlar bor, hech kimga bermang)",
            )
        except Exception as e:
            logging.warning("Zaxira yuborilmadi (%s): %s", uid, e)


@dp.callback_query(F.data == "bk")
async def cb_bk(cb: CallbackQuery):
    if not await admin_only(cb):
        return
    await send_backup([cb.from_user.id])
    await cb.answer("Yuborildi")


# ======================================================================
#  FON VAZIFALAR: eslatmalar, kunlik xulosa, zaxira, tozalash
# ======================================================================
def summary_text():
    t0 = today_start()
    people = q("SELECT COUNT(DISTINCT chat_id) FROM events WHERE kind='in' AND ts>=?", (t0,))[0][0]
    msgs = q("SELECT COUNT(*) FROM events WHERE kind='in' AND ts>=?", (t0,))[0][0]
    ai = q("SELECT COUNT(*) FROM events WHERE kind='ai' AND ts>=?", (t0,))[0][0]
    new = q("SELECT COUNT(*) FROM contacts WHERE first_seen>=?", (t0,))[0][0]
    urg = q(
        "SELECT DISTINCT c.name FROM events e LEFT JOIN contacts c ON c.chat_id=e.chat_id "
        "WHERE e.kind='urgent' AND e.ts>=?",
        (t0,),
    )
    leads = q("SELECT COUNT(*) FROM leads WHERE ts>=?", (t0,))[0][0]
    lines = [
        "📅 Bugungi xulosa",
        "",
        "Yozgan odamlar: %d (yangi: %d)" % (people, new),
        "Xabarlar: %d, AI javoblari: %d" % (msgs, ai),
        "Yig'ilgan ma'lumotlar: %d" % leads,
    ]
    if urg:
        lines.append("🚨 Zarur deb belgilanganlar: " + ", ".join((u[0] or "Noma'lum") for u in urg[:10]))
    drafts = q("SELECT COUNT(*) FROM drafts")[0][0]
    if drafts:
        lines.append("📝 Tasdiq kutayotgan qoralamalar: %d" % drafts)
    return "\n".join(lines)


async def tick():
    now = time.time()
    for rid, uid, text in q("SELECT id,user_id,text FROM reminders WHERE done=0 AND due<=?", (now,)):
        q("UPDATE reminders SET done=1 WHERE id=?", (rid,))
        try:
            await bot.send_message(uid, "⏰ Eslatma: " + text)
        except Exception as e:
            logging.warning("Eslatma yuborilmadi: %s", e)
    ln = local_now()
    today = ln.strftime("%Y-%m-%d")
    if ln.hour >= int(get_setting("summary_hour", 21)) and get_setting("last_summary") != today:
        set_setting("last_summary", today)
        if tog("summary_on"):
            await send_admins(summary_text())
        if tog("backup_on"):
            await send_backup()
        q("DELETE FROM msgs WHERE ts<?", (now - 60 * 86400,))
        q("DELETE FROM events WHERE ts<?", (now - 120 * 86400,))
        q("DELETE FROM drafts WHERE ts<?", (now - 3 * 86400,))
        q("DELETE FROM reminders WHERE done=1 AND due<?", (now - 7 * 86400,))


async def background():
    while True:
        try:
            await tick()
        except Exception:
            logging.exception("fon vazifa xatosi")
        await asyncio.sleep(20)


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info(
        "Bot ishga tushdi. AI lar: %s | adminlar cheklangan: %s",
        ", ".join("%s(%s)" % (n, PROVIDERS[n]["key"][:4]) for n in AI_ORDER if n in PROVIDERS) or "yo'q",
        bool(ADMIN_IDS),
    )
    asyncio.create_task(background())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
