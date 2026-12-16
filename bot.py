"""
╔══════════════════════════════════════════════════════╗
║            ULTIMATE UNDRESS TELEGRAM BOT             ║
║  Credits: 8 per activation code = 4 undresses        ║
║  Admin Panel • Unique Codes • Web Store Ready         ║
╚══════════════════════════════════════════════════════╝
"""

import asyncio
import base64
import json
import logging
import os
import random
import re
import time
import unicodedata
import uuid
from datetime import datetime
from io import BytesIO

import aiohttp
import redis.asyncio as aioredis
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiohttp import web

load_dotenv()

# ═══════════════════════════ CONFIG ═══════════════════════════

BOT_TOKEN     = os.getenv("BOT_TOKEN")
ADMIN_ID      = int(os.getenv("ADMIN_ID"))
API_BASE      = (os.getenv("API_BASE_URL") or "").rstrip("/")
API_KEY       = os.getenv("API_KEY")
REDIS_URL     = os.getenv("REDIS_URL")
PURCHASE_URL  = os.getenv("PURCHASE_URL", "")
ADMIN_CONTACT = os.getenv("ADMIN_CONTACT", "")
WEBAPP_URL    = (os.getenv("WEBAPP_URL") or "").rstrip("/")
PORT          = int(os.getenv("PORT", 8080))

# ─── Economy ───
CREDITS_PER_UNDRESS   = 2
UNDRESSES_PER_CODE    = 4
CREDITS_PER_CODE      = CREDITS_PER_UNDRESS * UNDRESSES_PER_CODE  # 8

# ─── Job sweeper ───
JOB_TIMEOUT_SECONDS = 600   # auto-refund if no result after 10 minutes

# ─── Activation codes ───
CODE_PREFIX   = "MVP-"
CODE_LEN      = 11
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I confusion
CODE_REGEX    = re.compile(rf"^{CODE_PREFIX}[A-Z0-9]{{{CODE_LEN}}}$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("undressbot")

# ═══════════════════════════ GLOBALS ═══════════════════════════

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher()
r   = aioredis.from_url(REDIS_URL, decode_responses=True)
router = Router()
dp.include_router(router)

# ═══════════════════════════ FSM STATES ═══════════════════════════

class UserFSM(StatesGroup):
    waiting_photo = State()
    waiting_code  = State()

class AdminFSM(StatesGroup):
    gen_credits   = State()   # credits per code
    gen_amount    = State()   # how many codes
    check_code    = State()
    add_user_id   = State()
    add_amount    = State()
    broadcast     = State()

# ═══════════════════════════ KEYBOARDS ═══════════════════════════

MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📸 Undress Photo")],
        [KeyboardButton(text="💎 Recharge Credits"), KeyboardButton(text="👤 My Profile")],
        [KeyboardButton(text="ℹ️ Help")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Use buttons or type your code…",
)

CANCEL_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="❌ Cancel")]],
    resize_keyboard=True,
)

def recharge_kb() -> InlineKeyboardMarkup:
    rows = []
    if PURCHASE_URL:
        rows.append([InlineKeyboardButton(text="🛒 Buy Activation Code Online", url=PURCHASE_URL)])
    if ADMIN_CONTACT:
        rows.append([InlineKeyboardButton(text="👨‍💼 Contact Admin to Buy", url=ADMIN_CONTACT)])
    rows.append([InlineKeyboardButton(text="🔑 I Have a Code — Redeem Now", callback_data="user:redeem")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def admin_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Total Users & Stats",       callback_data="adm:stats")],
        [InlineKeyboardButton(text="➕ Generate Activation Codes", callback_data="adm:gen")],
        [InlineKeyboardButton(text="💰 Quick-Gen 8-Credit Code",  callback_data="adm:quickgen")],
        [InlineKeyboardButton(text="🔍 Check a Code",             callback_data="adm:check")],
        [InlineKeyboardButton(text="📈 Credit Usage",             callback_data="adm:usage")],
        [InlineKeyboardButton(text="💳 Add Credits to User",      callback_data="adm:add")],
        [InlineKeyboardButton(text="📢 Broadcast Message",        callback_data="adm:broadcast")],
    ])

# ═══════════════════════════ HELPERS ═══════════════════════════

async def get_user(uid: int) -> dict:
    data = await r.hgetall(f"user:{uid}")
    if data:
        data["credits"] = int(data.get("credits", 0))
        return data
    return None

async def register_user(msg: Message) -> dict:
    uid = msg.from_user.id
    if not await r.sismember("users", uid):
        await r.sadd("users", uid)
        await r.hset(f"user:{uid}", mapping={
            "credits": 0,
            "joined": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "name": msg.from_user.full_name,
            "username": msg.from_user.username or "",
            "photos": 0,
        })
    return await get_user(uid)

def normalize_code(text: str) -> str:
    return text.strip().upper().replace(" ", "")

async def generate_unique_code() -> str:
    """Generate MVP-XXXXXXXXXXX guaranteed NEVER repeated (checked in Redis forever)."""
    while True:
        code = CODE_PREFIX + "".join(random.choices(CODE_ALPHABET, k=CODE_LEN))
        if not await r.sismember("codes:all", code):
            return code

async def create_code(credits: int) -> str:
    code = await generate_unique_code()
    await r.sadd("codes:all", code)
    await r.hset(f"code:{code}", mapping={
        "credits": credits,
        "used": "0",
        "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
    })
    return code

async def add_credits(uid: int, amount: int):
    await r.hincrby(f"user:{uid}", "credits", amount)
    await r.hincrby("stats", "total_redeemed", amount)

# ═══════════════════════════ UNDRESS API ═══════════════════════════

def clean_api_key(key: str) -> str:
    """Strip whitespace and remove ANY non-ASCII/invisible Unicode characters.
    Protects against copy-protection Unicode in provider messages."""
    return "".join(
        ch for ch in (key or "").strip()
        if unicodedata.category(ch)[0] != "C"   # removes control/invisible chars
        and ord(ch) < 128                        # keeps plain ASCII only
    )

async def call_undress_api(photo_bytes: bytes, id_gen: str) -> tuple:
    url = f"{API_BASE}/api/v1/photos/undress"
    key = clean_api_key(API_KEY)
    log.info(f"🌐 Undress API → POST {url} | key starts: {key[:15]}… "
             f"(length={len(key)})")

    # Try ALL common auth header styles — the first one that works wins
    auth_variants = [
        {"Authorization": f"Bearer {key}"},
        {"X-API-Key": key},
        {"api-key": key},
        {"Authorization": key},        # raw token, no prefix
    ]

    async with aiohttp.ClientSession() as session:
        for headers in auth_variants:
            try:
                async with session.post(
                    url,
                    data=aiohttp.FormData([
                        ("id_gen", id_gen),
                        # FIX: server expects the file field named "image", not "photo"
                        # (revealed by server error: path '/image', "Expected kind 'File'")
                        ("image", photo_bytes),
                        ("webhook", f"{WEBAPP_URL}/undress/result"),
                    ]),
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    log.warning(f"🌐 API response: HTTP {resp.status} "
                                f"| header: {list(headers)[0]} "
                                f"| body: {str(await _peek_json(resp))[:300]}")

                    # Read body (json or text)
                    try:
                        data = await resp.json()
                    except Exception:
                        data = {"status": "error", "message": await resp.text()}

                    # Log again readable (in case peek consumed issue) — safe double-read avoided
                    log.warning(f"🌐 API response: HTTP {resp.status} "
                                f"| header: {list(headers)[0]} "
                                f"| body: {str(data)[:300]}")

                    # Save for /debug
                    try:
                        await r.set("debug:last_api", str(data)[:4000], ex=86400)
                    except Exception:
                        pass

                    if resp.status in (401, 403):
                        continue   # wrong auth style → try the next one

                    # FIX: HTTP 200 + body status "error" is NOT a success!
                    body_status = str(data.get("status", "")).lower()
                    success = (resp.status == 200
                               and body_status not in ("error", "failed"))

                    data["_http_status"] = resp.status
                    return success, data
            except Exception as e:
                log.error(f"🌐 Request failed with {list(headers)[0]}: {e}")

    log.error("🚨 All auth header variants failed — check API_KEY!")
    return False, {
        "status": "error",
        "message": "Auth failed with all header styles — check API_KEY",
        "_http_status": 401,
    }

async def _peek_json(resp) -> str:
    """Tiny helper that never crashes — returns '' after body is consumed."""
    try:
        return await resp.text()
    except Exception:
        return ""

# ═════════════════════ WEBHOOK RESULT PARSING ═════════════════════

def _extract_result(data) -> tuple:
    """Recursively find (base64_image, image_url) in ANY payload structure.
    Returns ("", "") if nothing image-like is found."""
    if isinstance(data, str):
        s = data.strip()
        if s.startswith("http") and any(
                t in s.lower() for t in (".jpg", ".png", ".jpeg", ".webp",
                                          "photo", "image", "result")):
            return "", s
        if len(s) > 500 and re.fullmatch(r"[A-Za-z0-9+/=\s]+", s[:2000] or ""):
            return s, ""
        return "", ""
    if isinstance(data, list):
        for item in data:
            b, u = _extract_result(item)
            if b or u:
                return b, u
        return "", ""
    if isinstance(data, dict):
        # 1) check promising keys first
        for k in ("image", "result", "photo", "photo_url", "image_url",
                  "url", "result_url", "output", "output_url", "data",
                  "image_b64", "photo_b64"):
            if k in data:
                b, u = _extract_result(data[k])
                if b or u:
                    return b, u
        # 2) then scan everything
        for v in data.values():
            b, u = _extract_result(v)
            if b or u:
                return b, u
    return "", ""

def _decode_b64(s: str) -> bytes:
    """Handle data-URI prefixes and whitespace in base64."""
    if "," in s[:100] and s.strip().startswith("data:"):
        s = s.split(",", 1)[1]
    return base64.b64decode("".join(s.split()))

async def undress_result_handler(request: web.Request) -> web.Response:
    # ── Grab RAW body first — for logging & debugging ──
    try:
        raw_text = await request.text()
    except Exception:
        raw_text = ""
    log.info(f"📥 WEBHOOK RAW PAYLOAD: {raw_text[:1500]}")
    try:
        await r.set("debug:last_webhook", raw_text[:4000] or "(empty body)",
                    ex=86400 * 7)
    except Exception:
        pass

    # ── Parse as JSON, or form-data, or query params ──
    data = {}
    if raw_text:
        try:
            data = json.loads(raw_text)
        except Exception:
            try:
                post = await request.post()
                data = {k: v for k, v in post.items()}
            except Exception:
                data = dict(request.query)
    else:
        data = dict(request.query)

    if not isinstance(data, dict):
        data = {"payload": data}

    # ── Find our job: try known keys, then scan ALL values ──
    id_gen = (data.get("id_gen") or data.get("id") or
              data.get("request_id") or data.get("gen_id") or "")

    if not id_gen:
        pending = await r.zrange("jobs:pending", 0, -1)
        flat = raw_text or json.dumps(data)
        for pid in pending:
            if pid in flat:
                id_gen = pid
                break

    log.info(f"📥 Webhook matched job: {id_gen!r}")

    raw_job = await r.get(f"job:{id_gen}") if id_gen else None
    if not raw_job:
        log.warning(f"⚠️ No pending job found for webhook (id_gen={id_gen}). "
                    "Result could not be delivered!")
        return web.json_response({"ok": True})

    job = json.loads(raw_job)
    chat_id, user_id = job["chat_id"], job["user_id"]
    await r.delete(f"job:{id_gen}")
    await r.zrem("jobs:pending", id_gen)

    # ── Extract the image from ANY structure ──
    b64, img_url = _extract_result(data)
    status = str(data.get("status", "")).lower()

    try:
        if status in ("failed", "error") or (not b64 and not img_url):
            await add_credits(user_id, CREDITS_PER_UNDRESS)
            await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
            await r.incr("stats:photos_failed")
            await bot.send_message(
                chat_id,
                f"❌ <b>Undressing failed</b> 😢\n"
                f"Your <b>{CREDITS_PER_UNDRESS} credits were refunded</b>. 💎")
        else:
            caption = ("✨ <b>Here is your result!</b> 😏\n\n"
                       "Send more photos anytime — press 📸 Undress Photo.")
            if b64:
                await bot.send_photo(chat_id, BytesIO(_decode_b64(b64)),
                                     caption=caption, reply_markup=MAIN_KB)
            else:
                async with aiohttp.ClientSession() as s:
                    async with s.get(img_url, timeout=120) as resp:
                        img_bytes = await resp.read()
                await bot.send_photo(chat_id, BytesIO(img_bytes),
                                     caption=caption, reply_markup=MAIN_KB)
            await r.incr("stats:photos_done")
    except Exception as e:
        log.error(f"Result delivery failed: {e}")
        await add_credits(user_id, CREDITS_PER_UNDRESS)
        await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
        try:
            await bot.send_message(chat_id, "❌ Delivery error — credits refunded. 💎")
        except Exception:
            pass

    return web.json_response({"ok": True})

# ═════════════════ JOB TIMEOUT SWEEPER (auto-refund) ═════════════════

async def job_sweeper():
    """Every minute: refund any job older than JOB_TIMEOUT_SECONDS."""
    log.info(f"⏰ Job sweeper started (auto-refund after "
             f"{JOB_TIMEOUT_SECONDS // 60} min)")
    while True:
        try:
            cutoff = int(time.time()) - JOB_TIMEOUT_SECONDS
            expired = await r.zrangebyscore("jobs:pending", 0, cutoff)
            for id_gen in expired:
                raw_job = await r.get(f"job:{id_gen}")
                await r.zrem("jobs:pending", id_gen)
                if not raw_job:
                    continue
                await r.delete(f"job:{id_gen}")
                job = json.loads(raw_job)

                # Refund
                await add_credits(job["user_id"], CREDITS_PER_UNDRESS)
                await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
                await r.incr("stats:photos_failed")
                log.warning(f"⏰ Job {id_gen} timed out — refunded user "
                            f"{job['user_id']}")
                try:
                    await bot.send_message(
                        job["chat_id"],
                        "⏳ <b>Your photo took too long to process</b> 😢\n"
                        f"Your <b>{CREDITS_PER_UNDRESS} credits were automatically "
                        "refunded</b>. 💎\nPlease try again!")
                except Exception:
                    pass
        except Exception as e:
            log.error(f"Sweeper error: {e}")
        await asyncio.sleep(60)

# ═══════════════════════════ USER PANEL ═══════════════════════════

WELCOME = (
    "👋 <b>Welcome to Ultimate Undress Bot!</b>\n\n"
    "✨ Transform your photos with AI magic.\n\n"
    "💵 <b>Pricing:</b>\n"
    f"• 1 Undress = <b>{CREDITS_PER_UNDRESS} credits</b>\n"
    f"• 1 Activation Code = <b>{CREDITS_PER_CODE} credits</b> "
    f"(<b>{UNDRESSES_PER_CODE} undresses</b>)\n\n"
    "💎 Get your activation code from the Recharge Center!"
)

@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    await register_user(msg)
    await msg.answer(WELCOME, reply_markup=MAIN_KB)

@router.message(F.text == "ℹ️ Help")
async def cmd_help(msg: Message):
    text = (
        "ℹ️ <b>How to use this bot</b>\n\n"
        "1️⃣ Press <b>📸 Undress Photo</b>\n"
        "2️⃣ Send any photo (clear, full-body works best)\n"
        "3️⃣ Wait up to 10 minutes — result arrives here!\n"
        "   (auto-refund if it takes too long)\n\n"
        f"💵 <b>Credits:</b>\n"
        f"• 1 undress = <b>{CREDITS_PER_UNDRESS} credits</b>\n"
        f"• 1 activation code = <b>{CREDITS_PER_CODE} credits</b> "
        f"({UNDRESSES_PER_CODE} undresses)\n\n"
        "🛒 Buy codes from the website or contact admin\n"
        "in the 💎 <b>Recharge Center</b>.\n\n"
        "🚫 /cancel anytime."
    )
    await msg.answer(text)

# ---------- UNDRESS FLOW ----------

@router.message(F.text == "📸 Undress Photo")
async def start_undress(msg: Message, state: FSMContext):
    user = await register_user(msg)
    if user["credits"] < CREDITS_PER_UNDRESS:
        await msg.answer(
            f"😢 <b>Not enough credits!</b>\n\n"
            f"💳 Balance: <b>{user['credits']}</b> | "
            f"⚡ Cost: <b>{CREDITS_PER_UNDRESS}</b>\n\n"
            "👉 Press 💎 <b>Recharge Credits</b> below.",
            reply_markup=MAIN_KB,
        )
        return
    await state.set_state(UserFSM.waiting_photo)
    await msg.answer(
        f"📸 <b>Send me the photo you want to undress.</b>\n\n"
        f"⚡ <b>{CREDITS_PER_UNDRESS} credits</b> will be deducted.\n"
        "🚫 /cancel",
        reply_markup=CANCEL_KB,
    )

@router.message(UserFSM.waiting_photo, F.photo)
async def process_photo(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    user = await get_user(uid)

    if user["credits"] < CREDITS_PER_UNDRESS:
        await state.clear()
        await msg.answer("😢 Not enough credits. Recharge first!", reply_markup=MAIN_KB)
        return

    notice = await msg.answer("⏳ <b>Processing your photo…</b> (10–60 sec)")

    # Deduct credits FIRST — refunded on any failure
    await r.hincrby(f"user:{uid}", "credits", -CREDITS_PER_UNDRESS)
    await r.hincrby("stats", "total_spent", CREDITS_PER_UNDRESS)

    try:
        tg_file = await bot.download(msg.photo[-1])
        photo_bytes = tg_file.read()
    except Exception as e:
        log.error(f"Download failed: {e}")
        await add_credits(uid, CREDITS_PER_UNDRESS)
        await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
        await notice.edit_text("❌ Failed to download photo. Try again.")
        return

    id_gen = uuid.uuid4().hex
    ok, resp = await call_undress_api(photo_bytes, id_gen)

    if not ok:
        await add_credits(uid, CREDITS_PER_UNDRESS)
        await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
        http_status = resp.get("_http_status", "?")
        await notice.edit_text(
            f"❌ <b>API Error (HTTP {http_status})</b>\n"
            f"<code>{str(resp.get('detail', resp.get('message', resp)))[:200]}</code>\n"
            "💎 Your credits were refunded."
        )
        return

    # Save pending job — track it for the sweeper
    await r.set(f"job:{id_gen}", json.dumps({
        "chat_id": msg.chat.id,
        "user_id": uid,
        "notice_id": notice.message_id,
        "ts": int(time.time()),
    }), ex=7200)
    await r.zadd("jobs:pending", {id_gen: int(time.time())})
    await r.hincrby(f"user:{uid}", "photos", 1)

    await notice.edit_text(
        "✅ Photo accepted!\n🪄 Undressing in progress…\n"
        "⏳ Your result will arrive here shortly.\n"
        f"<i>(If it takes longer than {JOB_TIMEOUT_SECONDS // 60} minutes, "
        "your credits will be auto-refunded.)</i>"
    )
    await state.clear()

@router.message(UserFSM.waiting_photo)
async def bad_photo(msg: Message):
    await msg.answer("📷 Please send a <b>photo</b>, not text.")

# ---------- RECHARGE CENTER ----------

@router.message(F.text == "💎 Recharge Credits")
async def recharge_center(msg: Message, state: FSMContext):
    await state.clear()
    user = await register_user(msg)
    text = (
        "💎 <b>RECHARGE CENTER</b>\n\n"
        f"💳 Your balance: <b>{user['credits']} credits</b>\n\n"
        "🔑 <b>Activation Code</b>\n"
        f"• Worth: <b>{CREDITS_PER_CODE} credits</b> "
        f"= <b>{UNDRESSES_PER_CODE} undresses</b>\n"
        f"• Format: <code>{CODE_PREFIX}XXXXXXXXXXX</code>\n"
        "• One-time use only\n\n"
        "👇 <b>Get your code:</b>"
    )
    await msg.answer(text, reply_markup=recharge_kb())

@router.callback_query(F.data == "user:redeem")
async def redeem_btn(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(UserFSM.waiting_code)
    await cb.message.answer(
        "🔑 <b>Enter your activation code now:</b>\n"
        f"Format: <code>{CODE_PREFIX}XXXXXXXXXXX</code>\n\n🚫 /cancel",
        reply_markup=CANCEL_KB,
    )

@router.message(UserFSM.waiting_code, F.text)
async def redeem_code(msg: Message, state: FSMContext):
    await state.clear()
    raw = msg.text.strip()
    if raw.lower().startswith("/redeem"):     # allow "/redeem CODE" too
        raw = raw[7:]
    await do_redeem(msg, normalize_code(raw))

async def do_redeem(msg: Message, code: str):
    """Shared redemption logic — also used by direct-typed codes in chat."""
    uid = msg.from_user.id

    if not CODE_REGEX.match(code):
        await msg.answer(
            "❌ <b>Invalid format!</b>\n"
            f"Code must look like: <code>{CODE_PREFIX}XXXXXXXXXXX</code>\n"
            "(MVP dash + 11 letters/digits)",
            reply_markup=MAIN_KB,
        )
        return

    if not await r.exists(f"code:{code}"):
        await msg.answer("❌ Code not found. Please check and try again.", reply_markup=MAIN_KB)
        return

    if await r.hget(f"code:{code}", "used") == "1":
        await msg.answer("❌ This code was <b>already used</b>!", reply_markup=MAIN_KB)
        return

    code_data = await r.hgetall(f"code:{code}")
    credits = int(code_data["credits"])

    await r.hset(f"code:{code}", mapping={
        "used": "1",
        "used_by": str(uid),
        "used_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    })
    await r.sadd("codes:used", code)   # track redemptions for accurate admin stats
    await add_credits(uid, credits)
    user = await get_user(uid)

    await msg.answer(
        "🎉 <b>CODE REDEEMED SUCCESSFULLY!</b>\n\n"
        f"🔑 Code: <code>{code}</code>\n"
        f"💎 Added: <b>+{credits} credits</b> "
        f"({credits // CREDITS_PER_UNDRESS} undresses)\n"
        f"💳 New balance: <b>{user['credits']} credits</b>\n\n"
        "Ready? Press 📸 <b>Undress Photo</b>!",
        reply_markup=MAIN_KB,
    )

    # Notify admin of redemption
    try:
        await bot.send_message(ADMIN_ID,
            f"🔑 <b>Code redeemed</b>\n<code>{code}</code> ({credits} 💎)\n"
            f"👤 {msg.from_user.mention} (<code>{uid}</code>)")
    except Exception:
        pass

# ---------- PROFILE ----------

@router.message(F.text == "👤 My Profile")
async def profile(msg: Message):
    uid = msg.from_user.id
    user = await register_user(msg)
    ndresses = user["credits"] // CREDITS_PER_UNDRESS
    await msg.answer(
        "👤 <b>My Profile</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"💎 Credits: <b>{user['credits']}</b> "
        f"(≈ {ndresses} undresses)\n"
        f"📸 Photos processed: <b>{user.get('photos', 0)}</b>\n"
        f"📅 Registered: <b>{user.get('joined', '—')}</b>"
    )

# ═══════════════════════════ ADMIN PANEL ═══════════════════════════

@router.message(Command("admin"))
async def admin_panel(msg: Message, state: FSMContext):
    if msg.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await msg.answer("🛡 <b>Admin Control Panel</b>\nSelect an action:", reply_markup=admin_kb())

@router.message(Command("debug"))
async def cmd_debug(msg: Message):
    """Admin-only: show last API response, last webhook payload, pending jobs."""
    if msg.from_user.id != ADMIN_ID:
        return
    last_api = await r.get("debug:last_api")
    last_hook = await r.get("debug:last_webhook")
    pending = await r.zcard("jobs:pending")
    await msg.answer(
        "🐞 <b>DEBUG INFO</b>\n\n"
        f"🌐 WEBAPP_URL in use:\n<code>{WEBAPP_URL}</code>\n\n"
        f"📤 Last API response:\n<code>{(last_api or '(none yet)')[:1500]}</code>\n\n"
        f"📥 Last webhook payload:\n<code>{(last_hook or '(none — webhook was NEVER called!)')[:1500]}</code>\n\n"
        f"⏳ Pending jobs: <b>{pending}</b>",
        disable_web_page_preview=True,
    )

@router.callback_query(F.data.startswith("adm:"))
async def admin_actions(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        return
    action = cb.data.split(":")[1]
    await cb.answer()

    if action == "stats":
        await admin_stats(cb.message)
    elif action == "usage":
        await admin_usage(cb.message)
    elif action == "gen":
        await state.set_state(AdminFSM.gen_credits)
        await cb.message.answer(
            "➕ <b>Generate Codes — Step 1/2</b>\n\n"
            f"Enter the <b>credit amount</b> each code will hold\n"
            f"(default: <b>{CREDITS_PER_CODE}</b> = {UNDRESSES_PER_CODE} undresses):"
        )
    elif action == "quickgen":
        code = await create_code(CREDITS_PER_CODE)
        await cb.message.answer(
            f"⚡ <b>Quick code generated!</b> ({CREDITS_PER_CODE} 💎)\n\n"
            f"<code>{code}</code>"
        )
    elif action == "check":
        await state.set_state(AdminFSM.check_code)
        await cb.message.answer("🔍 Send me the activation code to check:")
    elif action == "add":
        await state.set_state(AdminFSM.add_user_id)
        await cb.message.answer("💳 <b>Add Credits — Step 1/2</b>\n\nEnter the user's <b>Telegram ID</b>:")
    elif action == "broadcast":
        await state.set_state(AdminFSM.broadcast)
        await cb.message.answer("📢 Send the message to broadcast to ALL users:")

async def admin_stats(m: Message):
    users       = await r.scard("users")
    total_codes = await r.scard("codes:all")
    used_codes  = await r.scard("codes:used")
    free_codes  = max(total_codes - used_codes, 0)
    await m.answer(
        "📊 <b>Platform Statistics</b>\n\n"
        f"👥 Total users: <b>{users}</b>\n\n"
        f"🔑 Total codes generated: <b>{total_codes}</b>\n"
        f"✅ Codes used: <b>{used_codes}</b>\n"
        f"🆓 Codes available: <b>{free_codes}</b>"
    )

async def admin_usage(m: Message):
    spent  = int(await r.hget("stats", "total_spent") or 0)
    redeem = int(await r.hget("stats", "total_redeemed") or 0)
    photos = await r.get("stats:photos_done") or 0
    fails  = await r.get("stats:photos_failed") or 0
    await m.answer(
        "📈 <b>Credit Usage Metrics</b>\n\n"
        f"💎 Total credits redeemed: <b>{redeem}</b>\n"
        f"🔥 Total credits spent: <b>{spent}</b>\n"
        f"💰 Credits in circulation: <b>{redeem - spent}</b>\n\n"
        f"📸 Photos completed: <b>{photos}</b>\n"
        f"❌ Photos failed/refunded: <b>{fails}</b>"
    )

# ---------- GEN CODES FLOW ----------

@router.message(AdminFSM.gen_credits)
async def admin_gen_credits(msg: Message, state: FSMContext):
    try:
        credits = int(msg.text.strip())
        assert credits > 0
    except Exception:
        await msg.answer("❌ Enter a valid positive number!")
        return
    await state.update_data(credits=credits)
    await state.set_state(AdminFSM.gen_amount)
    await msg.answer(
        f"✅ Each code = <b>{credits} credits</b> "
        f"({credits // CREDITS_PER_UNDRESS} undresses)\n\n"
        "➕ <b>Step 2/2:</b> How many codes to generate? (1–100)"
    )

@router.message(AdminFSM.gen_amount)
async def admin_gen_amount(msg: Message, state: FSMContext):
    try:
        amount = int(msg.text.strip())
        assert 0 < amount <= 100
    except Exception:
        await msg.answer("❌ Enter a number between 1 and 100!")
        return
    data = await state.get_data()
    credits = data["credits"]
    await state.clear()

    codes = []
    for _ in range(amount):
        codes.append(await create_code(credits))

    await msg.answer(
        f"✅ <b>{amount} code(s) generated!</b>\n"
        f"💎 Each worth <b>{credits} credits</b>\n\n"
        + "\n".join(f"<code>{c}</code>" for c in codes)
    )

# ---------- CHECK CODE ----------

@router.message(AdminFSM.check_code)
async def admin_check(msg: Message, state: FSMContext):
    await state.clear()
    code = normalize_code(msg.text)
    if not await r.exists(f"code:{code}"):
        await msg.answer(f"❌ Code <code>{code}</code> not found.")
        return
    d = await r.hgetall(f"code:{code}")
    status = "🔴 USED" if d.get("used") == "1" else "🟢 AVAILABLE"
    text = (
        f"🔍 <b>Code Details</b>\n\n"
        f"🔑 Code: <code>{code}</code>\n"
        f"💎 Credits: <b>{d['credits']}</b>\n"
        f"📌 Status: <b>{status}</b>\n"
        f"📅 Created: {d.get('created', '—')}\n"
    )
    if d.get("used") == "1":
        text += f"👤 Used by: <code>{d.get('used_by')}</code>\n🕒 Used at: {d.get('used_at')}"
    await msg.answer(text)

# ---------- ADD CREDITS TO USER ----------

@router.message(AdminFSM.add_user_id)
async def admin_add_uid(msg: Message, state: FSMContext):
    try:
        uid = int(msg.text.strip())
        assert await r.exists(f"user:{uid}")
    except Exception:
        await msg.answer("❌ User not found. Enter a valid registered user ID:")
        return
    await state.update_data(target_uid=uid)
    await state.set_state(AdminFSM.add_amount)
    await msg.answer("✅ User found!\n\n<b>Step 2/2:</b> Enter amount (negative to remove):")

@router.message(AdminFSM.add_amount)
async def admin_add_final(msg: Message, state: FSMContext):
    try:
        amount = int(msg.text.strip())
    except Exception:
        await msg.answer("❌ Enter a valid number:")
        return
    data = await state.get_data()
    uid = data["target_uid"]
    await state.clear()

    if amount > 0:
        await add_credits(uid, amount)
    else:
        await r.hincrby(f"user:{uid}", "credits", amount)
    new_bal = (await get_user(uid))["credits"]

    await msg.answer(f"✅ Done! New balance of <code>{uid}</code>: <b>{new_bal} 💎</b>")
    try:
        await bot.send_message(uid,
            f"💳 <b>Your balance was updated!</b>\nNew balance: <b>{new_bal} 💎</b>")
    except Exception:
        pass

# ---------- BROADCAST ----------

@router.message(AdminFSM.broadcast)
async def admin_broadcast(msg: Message, state: FSMContext):
    await state.clear()
    users = [int(u) for u in await r.smembers("users")]
    sent, failed = 0, 0
    status = await msg.answer(f"📢 Broadcasting to {len(users)} users…")

    for uid in users:
        try:
            await bot.copy_message(uid, msg.chat.id, msg.message_id)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # flood-safe

    await status.edit_text(f"📢 <b>Broadcast done!</b>\n✅ Sent: {sent} | ❌ Failed: {failed}")

# ═══════════════════════════ CANCEL / FALLBACK ═══════════════════════════

@router.message(Command("cancel"))
async def cancel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("🚫 Cancelled.", reply_markup=MAIN_KB)

@router.message(F.text)
async def fallback(msg: Message, state: FSMContext):
    """Users can type their activation code directly in chat, or /redeem CODE."""
    raw = msg.text.strip()
    if raw.lower().startswith("/redeem"):        # handle "/redeem CODE"
        raw = raw[7:]
    code = normalize_code(raw)
    if CODE_REGEX.match(code):
        await state.clear()
        await do_redeem(msg, code)
    else:
        await msg.answer(
            "🤔 I didn't understand that.\n"
            "Use the menu buttons below, or type your activation code "
            f"(<code>{CODE_PREFIX}XXXXXXXXXXX</code>)."
        )

# ═══════════════════════════ MAIN ═══════════════════════════

async def health(request):
    return web.json_response({"status": "alive",
                              "webhook_url": f"{WEBAPP_URL}/undress/result"})

async def main():
    try:
        await r.ping()
        log.info("✅ Redis connected")
    except Exception as e:
        log.error(f"❌ Redis connection failed: {e}")
        return

    # Webhook server for the undress API results
    app = web.Application()
    app.router.add_post("/undress/result", undress_result_handler)
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info(f"🌐 Result webhook server listening on :{PORT} "
             f"| public: {WEBAPP_URL}/undress/result")

    # Auto-refund sweeper
    asyncio.create_task(job_sweeper())

    await bot.delete_webhook(drop_pending_updates=True)
    log.info("🤖 Bot polling started…")
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await runner.cleanup()
        await r.close()

if __name__ == "__main__":
    asyncio.run(main())
