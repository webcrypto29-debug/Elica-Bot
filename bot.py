import os
import json
import time
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = os.getenv("BOT_TOKEN", "9092391012:AAH819sbYO1ZAQMe3u5Xakzg68I5CniUZmg")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "2065836523").split(",") if x.strip()}
DB_CHANNEL_ID = int(os.getenv("DB_CHANNEL_ID", "-1005851364485"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "Elica7283_bot").lstrip("@")
LANDING_URL = os.getenv("LANDING_URL", "https://webcrypto29-debug.github.io/Elica-Bot/")
AD_REQUIRED = os.getenv("AD_REQUIRED", "true").lower() == "true"
UNLOCK_TTL_SECONDS = int(os.getenv("UNLOCK_TTL_SECONDS", "900"))

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

STATE_LOCK = threading.Lock()
DB_STATE = {
    "index_msg_id": None,
    "records": {},          # token -> {"type": "single"|"batch", "msgs": [...], "title": str, "views": int}
    "pending_unlocks": {},  # nonce -> {"token": str, "user_id": int, "exp": float}
    "user_sessions": {}     # f"{user_id}:{token}" -> exp_timestamp
}
BATCH_SESSIONS = {}
DIRTY_COUNTER = 0
CACHE_FILE = "elica_db_cache.json"


# --- Render Health Check Server (Stdlib, No Flask Needed) ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"Elica7283_bot is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def run_web_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# --- Telegram DB Channel Helpers ---
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def save_local_cache():
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "index_msg_id": DB_STATE["index_msg_id"],
                "records": DB_STATE["records"]
            }, f, ensure_ascii=False)
    except Exception:
        pass


def load_local_cache():
    if not os.path.exists(CACHE_FILE):
        return
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            DB_STATE["index_msg_id"] = data.get("index_msg_id")
            DB_STATE["records"] = data.get("records", {})
    except Exception:
        pass


def sync_index_to_channel(force: bool = False):
    global DIRTY_COUNTER
    with STATE_LOCK:
        if not force and DIRTY_COUNTER < 5:
            return
        encoded = json.dumps({"records": DB_STATE["records"]}, ensure_ascii=False, separators=(",", ":"))
        save_local_cache()
        msg_id = DB_STATE["index_msg_id"]

    doc_text = f"<b>DB_INDEX_V1</b>\n<code>{encoded[:3900]}</code>"
    try:
        if msg_id:
            bot.edit_message_text(doc_text, DB_CHANNEL_ID, msg_id)
        else:
            sent = bot.send_message(DB_CHANNEL_ID, doc_text)
            try:
                bot.pin_chat_message(DB_CHANNEL_ID, sent.message_id, disable_notification=True)
            except Exception:
                pass
            with STATE_LOCK:
                DB_STATE["index_msg_id"] = sent.message_id
                save_local_cache()
        with STATE_LOCK:
            DIRTY_COUNTER = 0
    except Exception as e:
        print(f"[DB SYNC WARN] {e}")


def bootstrap_from_channel():
    load_local_cache()
    try:
        chat = bot.get_chat(DB_CHANNEL_ID)
        pinned = getattr(chat, "pinned_message", None)
        if pinned and pinned.text and "DB_INDEX_V1" in pinned.text:
            start = pinned.text.find("{")
            end = pinned.text.rfind("}") + 1
            if start != -1 and end > start:
                parsed = json.loads(pinned.text[start:end])
                with STATE_LOCK:
                    DB_STATE["index_msg_id"] = pinned.message_id
                    for k, v in parsed.get("records", {}).items():
                        if k not in DB_STATE["records"]:
                            DB_STATE["records"][k] = v
                        else:
                            DB_STATE["records"][k]["views"] = max(
                                DB_STATE["records"][k].get("views", 0),
                                v.get("views", 0)
                            )
                    save_local_cache()
    except Exception as e:
        print(f"[BOOTSTRAP WARN] {e}")


def register_record(rec_type: str, msg_ids: list, title: str) -> str:
    global DIRTY_COUNTER
    token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
    with STATE_LOCK:
        DB_STATE["records"][token] = {
            "type": rec_type,
            "msgs": msg_ids,
            "title": str(title)[:80],
            "views": 0,
            "created_at": int(time.time())
        }
        DIRTY_COUNTER += 5
    sync_index_to_channel(force=True)
    return token


def deliver_record(chat_id: int, user_id: int, token: str):
    global DIRTY_COUNTER
    with STATE_LOCK:
        rec = DB_STATE["records"].get(token)
    if not rec:
        bot.send_message(chat_id, "❌ Link invalid ya expire ho gaya hai.")
        return

    sent_count = 0
    for mid in rec["msgs"]:
        try:
            bot.copy_message(chat_id, DB_CHANNEL_ID, mid)
            sent_count += 1
            time.sleep(0.15)
        except Exception as e:
            print(f"[COPY ERR] msg {mid}: {e}")

    if sent_count > 0:
        with STATE_LOCK:
            DB_STATE["records"][token]["views"] = DB_STATE["records"][token].get("views", 0) + 1
            DIRTY_COUNTER += 1
        sync_index_to_channel(force=False)
    else:
        bot.send_message(chat_id, "⚠️ Files DB channel se copy nahi ho paayin.")


def build_ad_url(nonce: str, token: str) -> str:
    base = LANDING_URL if LANDING_URL.endswith("/") or LANDING_URL.endswith(".html") else LANDING_URL + "/"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}nonce={nonce}&token={token}&bot={BOT_USERNAME}"


@bot.message_handler(commands=["start"])
def handle_start(message):
    user_id = message.from_user.id
    parts = message.text.split(maxsplit=1)
    param = parts[1].strip() if len(parts) > 1 else ""

    if not param:
        bot.reply_to(
            message,
            f"👋 Welcome to <b>@{BOT_USERNAME}</b>!\n"
            + ("Admin commands: /genlink, /batch, /stats" if is_admin(user_id) else "Shareable link se files access karo.")
        )
        return

    if param.startswith("unlock_"):
        nonce = param.replace("unlock_", "", 1)
        now = time.time()
        with STATE_LOCK:
            entry = DB_STATE["pending_unlocks"].pop(nonce, None)
            if not entry or entry["exp"] < now or entry["user_id"] != user_id:
                bot.reply_to(message, "⏳ Unlock session expire ya invalid hai. Dubara link open karo.")
                return
            token = entry["token"]
            DB_STATE["user_sessions"][f"{user_id}:{token}"] = now + UNLOCK_TTL_SECONDS

        bot.send_message(message.chat.id, "✅ Ad verified! Files bhej raha hoon...")
        deliver_record(message.chat.id, user_id, token)
        return

    token = param
    with STATE_LOCK:
        rec = DB_STATE["records"].get(token)
        session_exp = DB_STATE["user_sessions"].get(f"{user_id}:{token}", 0)

    if not rec:
        bot.reply_to(message, "❌ Ye file/batch link exist nahi karta.")
        return

    if not AD_REQUIRED or session_exp > time.time():
        deliver_record(message.chat.id, user_id, token)
        return

    nonce = secrets.token_urlsafe(8)
    with STATE_LOCK:
        DB_STATE["pending_unlocks"][nonce] = {
            "token": token,
            "user_id": user_id,
            "exp": time.time() + UNLOCK_TTL_SECONDS
        }

    ad_link = build_ad_url(nonce, token)
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🔓 Watch Monetag Ad & Unlock", url=ad_link))
    bot.reply_to(
        message,
        f"📁 <b>{rec.get('title', 'File')}</b>\n"
        f"👁 Views: <b>{rec.get('views', 0)}</b>\n\n"
        "File unlock karne ke liye neeche button par click karo:",
        reply_markup=kb
    )


@bot.message_handler(commands=["genlink"])
def handle_genlink(message):
    if not is_admin(message.from_user.id):
        return
    if not message.reply_to_message:
        bot.reply_to(message, "Kisi file/media/text message ko <b>reply</b> karke /genlink bhejo.")
        return

    src = message.reply_to_message
    try:
        copied = bot.copy_message(DB_CHANNEL_ID, src.chat.id, src.message_id)
        if src.caption:
            title = src.caption
        elif getattr(src, "document", None) and src.document.file_name:
            title = src.document.file_name
        else:
            title = "Single File"
        token = register_record("single", [copied.message_id], title)
        share_link = f"https://t.me/{BOT_USERNAME}?start={token}"
        bot.reply_to(message, f"✅ <b>GenLink Ready</b>\n<code>{share_link}</code>")
    except Exception as e:
        bot.reply_to(message, f"❌ Error: {e}")


@bot.message_handler(commands=["batch"])
def handle_batch(message):
    if not is_admin(message.from_user.id):
        return
    uid = message.from_user.id
    BATCH_SESSIONS[uid] = {"step": "await_start", "start_id": None}
    bot.reply_to(
        message,
        "📦 <b>Batch Mode Started</b>\n"
        "DB Channel se pehla message forward karo, uski <b>message ID</b> bhejo, ya kisi file ko reply karo."
    )


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and m.from_user.id in BATCH_SESSIONS)
def handle_batch_steps(message):
    uid = message.from_user.id
    sess = BATCH_SESSIONS[uid]

    msg_id = None
    if message.forward_from_chat and message.forward_from_chat.id == DB_CHANNEL_ID:
        msg_id = message.forward_from_message_id
    elif message.text and message.text.strip().isdigit():
        msg_id = int(message.text.strip())
    elif message.reply_to_message:
        copied = bot.copy_message(DB_CHANNEL_ID, message.chat.id, message.reply_to_message.message_id)
        msg_id = copied.message_id

    if not msg_id:
        bot.reply_to(message, "DB Channel ka forwarded message, message ID, ya reply bhejo.")
        return

    if sess["step"] == "await_start":
        sess["start_id"] = msg_id
        sess["step"] = "await_end"
        bot.reply_to(message, f"✅ Start ID: <code>{msg_id}</code>. Ab <b>End</b> message forward/ID bhejo.")
    else:
        start_id = sess["start_id"]
        end_id = msg_id
        del BATCH_SESSIONS[uid]
        if end_id < start_id:
            start_id, end_id = end_id, start_id
        ids = list(range(start_id, end_id + 1))
        token = register_record("batch", ids, f"Batch ({start_id}-{end_id})")
        share_link = f"https://t.me/{BOT_USERNAME}?start={token}"
        bot.reply_to(message, f"✅ <b>Batch Ready</b> ({len(ids)} msgs)\n<code>{share_link}</code>")


@bot.message_handler(commands=["stats"])
def handle_stats(message):
    if not is_admin(message.from_user.id):
        return
    sync_index_to_channel(force=True)
    with STATE_LOCK:
        items = sorted(
            DB_STATE["records"].items(),
            key=lambda kv: kv[1].get("views", 0),
            reverse=True
        )[:20]

    if not items:
        bot.reply_to(message, "Abhi koi record nahi hai.")
        return

    lines = ["📊 <b>Elica7283_bot Views Stats</b>\n"]
    for token, rec in items:
        lines.append(
            f"• <code>{token}</code> | {rec.get('type')} | <b>{rec.get('views', 0)}</b> views | {rec.get('title', '')}"
        )
    bot.reply_to(message, "\n".join(lines))


if __name__ == "__main__":
    threading.Thread(target=run_web_server, daemon=True).start()
    bootstrap_from_channel()
    print("Elica7283_bot running with Telegram Channel DB...")
    bot.infinity_polling(skip_pending=True)
