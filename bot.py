"""
╔══════════════════════════════════════════════════════╗
║            ULTIMATE UNDRESS TELEGRAM BOT             ║
║  Credits: 8 per activation code = 4 undresses        ║
║  Admin Panel • Unique Codes • Web Store Ready         ║
╚══════════════════════════════════════════════════════╝
"""

import asyncio
import base64
import html
import json
import logging
import os
import random
import re
import time
import unicodedata
import urllib.parse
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
    BufferedInputFile,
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

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

def result_webhook_url() -> str:
    path = "/undress/result" + (f"/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "")
    return f"{WEBAPP_URL}{path}"

for _var in ("BOT_TOKEN", "ADMIN_ID", "API_BASE_URL", "API_KEY", "REDIS_URL"):
    if not os.getenv(_var):
        raise SystemExit(f"❌ Missing required env var: {_var}")
if not WEBAPP_URL:
    logging.warning("WEBAPP_URL is empty — API results can never reach the bot!")

# ─── Economy ───
CREDITS_PER_UNDRESS   = 2
UNDRESSES_PER_CODE    = 4
CREDITS_PER_CODE      = CREDITS_PER_UNDRESS * UNDRESSES_PER_CODE  # 8

# ─── Job sweeper ───
JOB_TIMEOUT_SECONDS = 600   # silent safety net — NOT mentioned to users anymore

# ─── Activation codes ───
CODE_PREFIX   = "MVP-"
CODE_LEN      = 11
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O/1/I confusion
CODE_REGEX    = re.compile(rf"^{CODE_PREFIX}[A-Z0-9]{{{CODE_LEN}}}$")

CANCEL_TEXT = "❌ Cancel"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("undressbot")

# ═══════════════════════════ GLOBALS ═══════════════════════════

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp  = Dispatcher()
r   = aioredis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_timeout=10,
    socket_connect_timeout=10,
    health_check_interval=30,
    retry_on_timeout=1,
)
router = Router()
dp.include_router(router)

# ─── SECURITY ─────────────────────────────────────────────────────
# Credits can ONLY enter a user's account through:
#   1) Redeeming a REAL activation code (atomic Lua script below —
#      a code exists only if YOU generated it, and can be used exactly once)
#   2) YOU (admin) transferring credits via the panel
# There is no other handler in this bot that writes a positive credit
# delta. Users typing codes / messages can never create credits.
_REDEEM_LUA = """
local used = redis.call('HGET', KEYS[1], 'used')
if used == '1' then return -1 end
local credits = tonumber(redis.call('HGET', KEYS[1], 'credits'))
redis.call('HSET', KEYS[1],
           'used', '1',
           'used_by', ARGV[1],
           'used_at', ARGV[2])
redis.call('SADD', 'codes:used', KEYS[1])
return credits
"""
redeem_script = r.register_script(_REDEEM_LUA)

# ═══════════════════════════ FSM STATES ═══════════════════════════

class UserFSM(StatesGroup):
    waiting_photo = State()
    waiting_code  = State()

class AdminFSM(StatesGroup):
    gen_credits   = State()
    gen_amount    = State()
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
    keyboard=[[KeyboardButton(text=CANCEL_TEXT)]],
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
        [InlineKeyboardButton(text="📊 Dashboard",     callback_data="adm:stats"),
         InlineKeyboardButton(text="📈 Usage Report", callback_data="adm:usage")],
        [InlineKeyboardButton(text="➕ Generate Codes", callback_data="adm:gen"),
         InlineKeyboardButton(text="⚡ Quick 8💎 Code", callback_data="adm:quickgen")],
        [InlineKeyboardButton(text="🔍 Check Code",    callback_data="adm:check"),
         InlineKeyboardButton(text="💳 Add Credits",  callback_data="adm:add")],
        [InlineKeyboardButton(text="📢 Broadcast",     callback_data="adm:broadcast")],
        [InlineKeyboardButton(text="🧪 Webhook Test", callback_data="adm:test"),
         InlineKeyboardButton(text="🐞 Debug Info",   callback_data="adm:debug")],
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

async def add_credits(uid: int, amount: int, count_as_redeemed: bool = False):
    await r.hincrby(f"user:{uid}", "credits", amount)
    if count_as_redeemed:
        await r.hincrby("stats", "total_redeemed", amount)

async def refund_undress(uid: int):
    """Silent internal refund routine — never counts as 'redeemed'."""
    await add_credits(uid, CREDITS_PER_UNDRESS, count_as_redeemed=False)
    await r.hincrby("stats", "total_spent", -CREDITS_PER_UNDRESS)
    await r.incr("stats:photos_failed")

async def _audit(text: str):
    try:
        await r.set("debug:disposition",
                    f"[{datetime.now().strftime('%H:%M:%S')}] {html.escape(text)}")
    except Exception as e:
        log.error(f"audit failed: {e}")

# ═══════════════════════════ UNDRESS API ═══════════════════════════

def clean_api_key(key: str) -> str:
    return "".join(
        ch for ch in (key or "").strip()
        if unicodedata.category(ch)[0] != "C"
        and ord(ch) < 128
    )

async def call_undress_api(photo_bytes: bytes, id_gen: str) -> tuple:
    url = f"{API_BASE}/api/v1/photos/undress"
    key = clean_api_key(API_KEY)
    log.info(f"🌐 Undress API → POST {url} | key starts: {key[:15]}… "
             f"(length={len(key)})")

    auth_variants = [
        {"Authorization": f"Bearer {key}"},
        {"X-API-Key": key},
        {"api-key": key},
        {"Authorization": key},
    ]

    async with aiohttp.ClientSession() as session:
        for headers in auth_variants:
            try:
                form = aiohttp.FormData()
                form.add_field("id_gen", id_gen)
                form.add_field("photo", photo_bytes,
                               filename="photo.jpg",
                               content_type="image/jpeg")
                form.add_field("webhook", result_webhook_url())

                async with session.post(
                    url,
                    data=form,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=120),
                ) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = {"status": "error", "message": await resp.text()}
                    log.warning(f"🌐 API response: HTTP {resp.status} "
                                f"| header: {list(headers)[0]} "
                                f"| body: {str(data)[:300]}")

                    if resp.status in (401, 403):
                        continue

                    try:
                        await r.set("debug:last_api", str(data)[:4000], ex=86400)
                    except Exception:
                        pass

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

# ═══════════════ WEBHOOK RESULT PARSING ═════════════════════

def _extract_result(data) -> tuple:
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
        for k in ("image", "result", "photo", "photo_url", "image_url",
                  "url", "result_url", "output", "output_url", "data",
                  "image_b64", "photo_b64"):
            if k in data:
                b, u = _extract_result(data[k])
                if b or u:
                    return b, u
        for v in data.values():
            b, u = _extract_result(v)
            if b or u:
                return b, u
    return "", ""

def _decode_b64(s: str) -> bytes:
    if "," in s[:100] and s.strip().startswith("data:"):
        s = s.split(",", 1)[1]
    return base64.b64decode("".join(s.split()))

def _parse_webhook_body(raw_bytes: bytes, ctype: str, query: dict) -> dict:
    if raw_bytes:
        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            pass
        if "application/x-www-form-urlencoded" in ctype:
            try:
                return dict(urllib.parse.parse_qsl(
                    raw_bytes.decode("utf-8", errors="replace"),
                    keep_blank_values=True))
            except Exception:
                pass
        boundary = None
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if m:
            boundary = ("--" + m.group(1)).encode()
        else:
            first_line = raw_bytes.split(b"\r\n", 1)[0].strip()
            if first_line.startswith(b"--") and len(first_line) > 4:
                boundary = first_line
        if boundary:
            fields = {}
            for part in raw_bytes.split(boundary):
                nm = re.search(rb'name="([^"]+)"', part) or \
                     re.search(rb"name=([^;\r\n]+)", part)
                if not nm or b"\r\n\r\n" not in part:
                    continue
                name = nm.group(1).decode(errors="replace").strip()
                value = part.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
                if name:
                    fields[name] = value.decode("utf-8", errors="replace")
            if fields:
                return fields
    return dict(query)

async def undress_result_handler(request: web.Request) -> web.Response:
    raw_bytes = await request.read()
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    ctype = request.headers.get("Content-Type", "(none)")
    log.info(f"📥 WEBHOOK | Content-Type: {ctype!r} | length: {len(raw_bytes)}")
    log.info(f"📥 WEBHOOK RAW PAYLOAD: {raw_text[:1500]}")
    try:
        await r.set("debug:last_webhook", raw_text[:4000] or "(empty body)",
                    ex=86400 * 7)
        await r.set("debug:last_ctype", ctype, ex=86400)
    except Exception:
        pass

    data = _parse_webhook_body(raw_bytes, ctype, dict(request.query))
    if not isinstance(data, dict):
        data = {"payload": data}
    await _audit(f"parsed fields: {list(data.keys())}")
    log.info(f"📥 WEBHOOK PARSED: {data}")

    id_gen = (data.get("id_gen") or data.get("id") or
              data.get("request_id") or data.get("gen_id") or "")

    if not id_gen:
        pending = await r.zrange("jobs:pending", 0, -1)
        flat = raw_text or json.dumps(data)
        for pid in pending:
            if pid in flat:
                id_gen = pid
                break

    await _audit(f"matched job id_gen={id_gen!r}")
    log.info(f"📥 Webhook matched job: {id_gen!r}")

    raw_job = await r.getdel(f"job:{id_gen}") if id_gen else None
    if not raw_job:
        await _audit(f"NO JOB FOUND for id_gen={id_gen!r}")
        log.warning(f"⚠️ No pending job found for webhook (id_gen={id_gen}).")
        return web.json_response({"ok": True})

    job = json.loads(raw_job)
    chat_id, user_id = job["chat_id"], job["user_id"]
    await r.zrem("jobs:pending", id_gen)

    b64, img_url = _extract_result(data)
    status = str(data.get("status", "")).lower()

    async def cleanup_notice():
        try:
            await bot.delete_message(chat_id, job["notice_id"])
        except Exception:
            pass

    try:
        if status in ("failed", "error") or (not b64 and not img_url):
            await refund_undress(user_id)
            await _audit(f"REFUNDED — no image | keys={list(data.keys())}")
            await cleanup_notice()
            await bot.send_message(
                chat_id,
                "❌ <b>Undressing failed</b> 😢\n"
                f"Your <b>{CREDITS_PER_UNDRESS} credits were refunded</b>. 💎")
        else:
            caption = ("✨ <b>Here is your result!</b> 😏\n\n"
                       "Send more photos anytime — press 📸 Undress Photo.")
            if b64:
                try:
                    img = _decode_b64(b64)
                except Exception:
                    await refund_undress(user_id)
                    await _audit("REFUNDED — invalid base64 image")
                    await cleanup_notice()
                    await bot.send_message(
                        chat_id,
                        "❌ <b>Result was corrupted</b> 😢\n"
                        f"Your <b>{CREDITS_PER_UNDRESS} credits were refunded</b>. 💎")
                    return web.json_response({"ok": True})
                await bot.send_photo(chat_id,
                                     BufferedInputFile(img, filename="result.jpg"),
                                     caption=caption, reply_markup=MAIN_KB)
            else:
                async with aiohttp.ClientSession(headers={
                    "User-Agent": "Mozilla/5.0 (compatible; UndressBot/1.0)"
                }) as s:
                    async with s.get(img_url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                        img_bytes = await resp.read()
                await bot.send_photo(chat_id,
                                     BufferedInputFile(img_bytes, filename="result.png"),
                                     caption=caption, reply_markup=MAIN_KB)
            await r.incr("stats:photos_done")
            await r.hincrby(f"user:{user_id}", "photos", 1)
            await _audit("✅ RESULT DELIVERED to user")
            await cleanup_notice()
    except Exception as e:
        log.error(f"Result delivery failed: {e}")
        await _audit(f"EXCEPTION: {e}")
        await refund_undress(user_id)
        await cleanup_notice()
        try:
            await bot.send_message(chat_id, "❌ Delivery error — credits refunded. 💎")
        except Exception:
            pass

    return web.json_response({"ok": True})

# ═════════════════ JOB TIMEOUT SWEEPER (auto-refund) ═════════════════

async def job_sweeper():
    """Silent safety net — refunds are handled without bothering the user
    with technical details."""
    log.info(f"⏰ Job sweeper started (silent auto-refund after "
             f"{JOB_TIMEOUT_SECONDS // 60} min)")
    while True:
        try:
            cutoff = int(time.time()) - JOB_TIMEOUT_SECONDS
            expired = await r.zrangebyscore("jobs:pending", 0, cutoff)
            for id_gen in expired:
                raw_job = await r.getdel(f"job:{id_gen}")
                await r.zrem("jobs:pending", id_gen)
                if not raw_job:
                    continue
                job = json.loads(raw_job)

                await refund_undress(job["user_id"])
                log.warning(f"⏰ Job {id_gen} timed out — refunded user "
                            f"{job['user_id']}")
                try:
                    await bot.delete_message(job["chat_id"], job["notice_id"])
                except Exception:
                    pass
                try:
                    await bot.send_message(
                        job["chat_id"],
                        "😅 <b>Sorry, your photo is taking longer than usual.</b>\n"
                        "Your credits have been returned to your balance — "
                        "please try again! 💎",
                        reply_markup=MAIN_KB)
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
        "3️⃣ Hold on about a minute — your result arrives right here! ✨\n\n"
        f"💵 <b>Credits:</b>\n"
        f"• 1 undress = <b>{CREDITS_PER_UNDRESS} credits</b>\n"
        f"• 1 activation code = <b>{CREDITS_PER_CODE} credits</b> "
        f"({UNDRESSES_PER_CODE} undresses)\n\n"
        "🛒 Buy codes from the website or contact admin\n"
        "in the 💎 <b>Recharge Center</b>.\n\n"
        "🚫 /cancel anytime."
    )
    await msg.answer(text)

@router.message(Command("ping"))
async def cmd_ping(msg: Message):
    redis_ok = True
    try:
        await asyncio.wait_for(r.ping(), timeout=5)
    except Exception:
        redis_ok = False
    await msg.answer(
        f"🏓 pong\n"
        f"Redis: {'✅ ok' if redis_ok else '❌ DOWN/TIMEOUT'}")

# ─── CANCEL (registered BEFORE state handlers so the ❌ Cancel
#     button always wins over "photo, not text" / "enter code" prompts) ───

@router.message(Command("cancel"))
@router.message(F.text == CANCEL_TEXT)
async def cancel_any(msg: Message, state: FSMContext):
    """Works from ANY state — always returns the user to the main menu."""
    await state.clear()
    await msg.answer(
        "🚫 <b>Okay, cancelled!</b>\n\n"
        "What would you like to do next? 👇",
        reply_markup=MAIN_KB,
    )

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
        "📸 <b>Alright, send me the photo you want to undress!</b>\n\n"
        "⚡ Tip: clear, full-body photos give the best results.\n"
        "🚫 Or tap ❌ Cancel to go back.",
        reply_markup=CANCEL_KB,
    )

@router.message(UserFSM.waiting_photo, F.photo)
async def process_photo(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    user = await register_user(msg)

    if user["credits"] < CREDITS_PER_UNDRESS:
        await state.clear()
        await msg.answer("😢 Not enough credits. Recharge first!", reply_markup=MAIN_KB)
        return

    notice = await msg.answer("📸 <b>Got it!</b> Working on your photo…")

    # Deduct credits FIRST — refunded silently on any failure
    await r.hincrby(f"user:{uid}", "credits", -CREDITS_PER_UNDRESS)
    await r.hincrby("stats", "total_spent", CREDITS_PER_UNDRESS)

    try:
        tg_file = await bot.download(msg.photo[-1])
        photo_bytes = tg_file.read()
    except Exception as e:
        log.error(f"Download failed: {e}")
        await refund_undress(uid)
        await notice.edit_text(
            "❌ Couldn't download your photo. Please try again! 💎 (credits returned)")
        return

    id_gen = uuid.uuid4().hex
    ok, resp = await call_undress_api(photo_bytes, id_gen)

    if not ok:
        await refund_undress(uid)
        http_status = resp.get("_http_status", "?")
        await notice.edit_text(
            f"❌ <b>Oops, something went wrong (HTTP {http_status})</b>\n"
            "Your credits were returned — please try again! 💎"
        )
        return

    # Save pending job — must exist before the webhook can arrive
    await r.set(f"job:{id_gen}", json.dumps({
        "chat_id": msg.chat.id,
        "user_id": uid,
        "notice_id": notice.message_id,
        "ts": int(time.time()),
    }), ex=7200)
    await r.zadd("jobs:pending", {id_gen: int(time.time())})

    # ★ Friendly message — no technical time limits mentioned
    await notice.edit_text(
        "🪄 <b>Magic in progress…</b>\n\n"
        "😌 Sit back and relax — your result usually arrives within a minute.\n"
        "I'll send it right here when it's ready! ✨"
    )
    await state.clear()

@router.message(UserFSM.waiting_photo)
async def bad_photo(msg: Message):
    await msg.answer(
        "📷 <b>That's not a photo!</b>\n"
        "Please send a picture, or tap ❌ Cancel to go back. 😊")

@router.message(F.photo)
async def stray_photo(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(
        "📸 Got your photo!\nPress <b>📸 Undress Photo</b> first, "
        "then send it again to undress it.")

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
        f"Format: <code>{CODE_PREFIX}XXXXXXXXXXX</code>\n\n"
        "🚫 Or tap ❌ Cancel to go back.",
        reply_markup=CANCEL_KB,
    )

@router.message(Command("redeem"))
async def cmd_redeem(msg: Message, state: FSMContext):
    await state.clear()
    raw = msg.text.strip()
    if len(raw.split(maxsplit=1)) > 1:
        await do_redeem(msg, normalize_code(raw.split(maxsplit=1)[1]))
    else:
        await state.set_state(UserFSM.waiting_code)
        await msg.answer(
            "🔑 <b>Enter your activation code now:</b>\n"
            f"Format: <code>{CODE_PREFIX}XXXXXXXXXXX</code>\n\n"
            "🚫 Or tap ❌ Cancel to go back.",
            reply_markup=CANCEL_KB,
        )

@router.message(UserFSM.waiting_code, F.text)
async def redeem_code(msg: Message, state: FSMContext):
    await state.clear()
    raw = msg.text.strip()
    if raw.lower().startswith("/redeem"):
        raw = raw[7:]
    await do_redeem(msg, normalize_code(raw))

async def do_redeem(msg: Message, code: str):
    """The ONLY way users can gain credits: a REAL code you generated.
    Atomic Lua redemption — impossible to reuse or forge a code."""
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
        await msg.answer(
            "❌ Code not found. Please check and try again.",
            reply_markup=MAIN_KB)
        return

    # Atomic check-and-mark — can never be redeemed twice
    credits = await redeem_script(
        keys=[f"code:{code}"],
        args=[str(uid), datetime.now().strftime("%Y-%m-%d %H:%M")],
    )
    if credits in (-1, None):
        await msg.answer("❌ This code was <b>already used</b>!", reply_markup=MAIN_KB)
        return
    credits = int(credits)

    await add_credits(uid, credits, count_as_redeemed=True)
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
    photos_done = user.get("photos", 0)
    await msg.answer(
        "👤 <b>My Profile</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"💎 Credits: <b>{user['credits']}</b> "
        f"(≈ {ndresses} undresses)\n"
        f"📸 Photos processed: <b>{photos_done}</b>\n"
        f"📅 Registered: <b>{user.get('joined', '—')}</b>"
    )

# ═══════════════════════════ ADMIN PANEL ═══════════════════════════

@router.message(Command("admin"))
async def admin_panel(msg: Message, state: FSMContext):
    if msg.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await msg.answer(await admin_dashboard_text(), reply_markup=admin_kb())

async def admin_dashboard_text() -> str:
    """Live overview shown with the admin panel buttons."""
    users        = await r.scard("users")
    total_codes  = await r.scard("codes:all")
    used_codes   = await r.scard("codes:used")
    free_codes   = max(total_codes - used_codes, 0)
    spent        = int(await r.hget("stats", "total_spent") or 0)
    redeem       = int(await r.hget("stats", "total_redeemed") or 0)
    photos_done  = await r.get("stats:photos_done") or 0
    photos_fail  = await r.get("stats:photos_failed") or 0
    pending      = await r.zcard("jobs:pending")
    circulating  = max(redeem - spent, 0)
    now = datetime.now().strftime("%d %b %Y, %H:%M")
    return (
        "🛡 <b>ADMIN CONTROL PANEL</b>\n"
        f"┌─────────────────────────────\n"
        f"│ 🕐 <i>{now}</i>\n"
        f"├─────────────────────────────\n"
        f"│ 👥 Users: <b>{users}</b>\n"
        f"│ 💎 Credits circulating: <b>{circulating}</b>\n"
        f"│ ⏳ Jobs in progress: <b>{pending}</b>\n"
        f"├─────────────────────────────\n"
        f"│ 📸 Completed: <b>{photos_done}</b>   "
        f"❌ Failed: <b>{photos_fail}</b>\n"
        f"├─────────────────────────────\n"
        f"│ 🔑 Codes: <b>{total_codes}</b> total, "
        f"🟢 <b>{free_codes}</b> unused\n"
        f"└─────────────────────────────\n\n"
        "👇 <b>Select an action below:</b>"
    )

# ---------- SHARED DIAGNOSTICS (used by commands AND panel buttons) ----------

async def show_debug(m: Message):
    disp      = await r.get("debug:disposition")
    ctype     = await r.get("debug:last_ctype")
    last_api  = await r.get("debug:last_api")
    last_hook = await r.get("debug:last_webhook")
    pending   = await r.zcard("jobs:pending")
    await m.answer(
        "🐞 <b>DEBUG INFO</b>\n\n"
        f"🧭 LAST SERVER ACTION: <b>{html.escape(disp) if disp else '(nothing yet)'}</b>\n"
        f"📋 Webhook Content-Type: <code>{html.escape(ctype) if ctype else '(never received)'}</code>\n\n"
        f"📤 Last API response:\n<code>{html.escape(last_api or '(none)')[:800]}</code>\n\n"
        f"📥 Last webhook payload:\n<code>{html.escape(last_hook or '(none)')[:1200]}</code>\n\n"
        f"⏳ Pending jobs: <b>{pending}</b>",
        disable_web_page_preview=True,
    )

@router.message(Command("debug"))
async def cmd_debug(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    await show_debug(msg)

async def run_webhook_test(m: Message):
    """End-to-end webhook self-test (works from command or admin button)."""
    id_gen = uuid.uuid4().hex
    notice = await m.answer("🧪 Self-test: 1/4 sent message…")
    try:
        await r.set(f"job:{id_gen}", json.dumps({
            "chat_id": m.chat.id,
            "user_id": m.from_user.id,
            "notice_id": notice.message_id,
            "ts": int(time.time()),
        }), ex=3600)
        await r.zadd("jobs:pending", {id_gen: int(time.time())})
        await notice.edit_text("🧪 Self-test: 2/4 job saved in Redis…")
    except Exception as e:
        await notice.edit_text(f"🧪 ❌ Redis write failed: <code>{html.escape(str(e))}</code>")
        return

    form = aiohttp.FormData()
    form.add_field("webhook", result_webhook_url())
    form.add_field("id_gen", id_gen)
    form.add_field("image_url", "https://picsum.photos/600")
    form.add_field("expires_at", "2099-01-01T00:00:00Z")
    err, code = None, None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(result_webhook_url(), data=form,
                             timeout=aiohttp.ClientTimeout(total=90)) as resp:
                await resp.read()
                code = resp.status
        await notice.edit_text("🧪 Self-test: 3/4 webhook POST returned…")
    except Exception as e:
        err = e

    await asyncio.sleep(2)
    try:
        result = await r.get("debug:disposition")
    except Exception as e:
        result = f"(Redis read failed: {html.escape(str(e))})"

    if err:
        await notice.edit_text(f"🧪 Self-test failed: <code>{html.escape(str(err))}</code>")
    else:
        await m.answer(
            f"🧪 <b>Self-test complete.</b>\n"
            f"HTTP of POST: <b>{code}</b>\n"
            f"🧭 Disposition: <b>{html.escape(result) if result else '(none!)'}</b>")

@router.message(Command("testcb"))
async def cmd_testcb(msg: Message):
    if msg.from_user.id != ADMIN_ID:
        return
    await run_webhook_test(msg)

# ---------- ADMIN BUTTONS ----------

@router.callback_query(F.data.startswith("adm:"))
async def admin_actions(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        return
    action = cb.data.split(":")[1]
    await cb.answer()

    if action == "stats":
        await cb.message.answer(await admin_dashboard_text(), reply_markup=admin_kb())
    elif action == "usage":
        await admin_usage(cb.message)
    elif action == "debug":
        await show_debug(cb.message)
    elif action == "test":
        await run_webhook_test(cb.message)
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

async def admin_usage(m: Message):
    spent  = int(await r.hget("stats", "total_spent") or 0)
    redeem = int(await r.hget("stats", "total_redeemed") or 0)
    photos = await r.get("stats:photos_done") or 0
    fails  = await r.get("stats:photos_failed") or 0
    circulating = max(redeem - spent, 0)
    await m.answer(
        "📈 <b>CREDIT USAGE REPORT</b>\n"
        f"┌─────────────────────────────\n"
        f"│ 💎 Redeemed: <b>{redeem}</b>\n"
        f"│ 🔥 Spent on photos: <b>{spent}</b>\n"
        f"│ 💰 In circulation: <b>{circulating}</b>\n"
        f"├─────────────────────────────\n"
        f"│ 📸 Completed: <b>{photos}</b>\n"
        f"│ ❌ Failed/refunded: <b>{fails}</b>\n"
        f"└─────────────────────────────"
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

# ---------- ADD CREDITS TO USER (admin-only path) ----------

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
        await add_credits(uid, amount, count_as_redeemed=True)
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

# ═══════════════════════════ FALLBACK ═══════════════════════════

@router.message(F.text)
async def fallback(msg: Message, state: FSMContext):
    """Users can type their activation code directly in chat."""
    code = normalize_code(msg.text.strip())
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
                              "webhook_url": result_webhook_url()})

async def main():
    try:
        await r.ping()
        log.info("✅ Redis connected")
    except Exception as e:
        log.error(f"❌ Redis connection failed: {e}")
        return

    app = web.Application()
    route = "/undress/result" + (f"/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "")
    app.router.add_post(route, undress_result_handler)
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info(f"🌐 Result webhook server listening on :{PORT} "
             f"| public: {result_webhook_url()}")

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
