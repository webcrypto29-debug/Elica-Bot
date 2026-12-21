import os
import json
import time
import secrets
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = os.getenv("BOT_TOKEN", "9092391012:AAH819sbYO1ZAQMe3u5Xakzg68I5CniUZmg").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "2065836523").split(",") if x.strip()}
DB_CHANNEL_ID = int(os.getenv("DB_CHANNEL_ID", "-1005851364485"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "Elica7283_bot").lstrip("@")
LANDING_URL = os.getenv("LANDING_URL", "https://webcrypto29-debug.github.io/Elica-Bot/")
AD_REQUIRED = os.getenv("AD_REQUIRED", "true").lower() == "true"
UNLOCK_TTL_SECONDS = int(os.getenv("UNLOCK_TTL_SECONDS", "900"))
DB_PATH = os.getenv("DB_PATH", "elica_bot.db")
MAX_BATCH_SIZE = int(os.getenv("MAX_BATCH_SIZE", "300"))

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

DB_LOCK = threading.Lock()
BATCH_SESSIONS = {}  # admin_id -> {"step": "await_start"|"await_end", "start_id": int | None}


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


# --- SQLite Persistence (Survives Restarts) ---
def get_conn():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    token TEXT PRIMARY KEY,
                    rec_type TEXT NOT NULL,
                    msg_ids_json TEXT NOT NULL,
                    title TEXT NOT NULL,
                    views INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_unlocks (
                    nonce TEXT PRIMARY KEY,
                    token TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    exp REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_sessions (
                    session_key TEXT PRIMARY KEY,
                    exp REAL NOT NULL
                );
            """)
            conn.commit()
        finally:
            conn.close()


def cleanup_expired():
    now = time.time()
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.execute("DELETE FROM pending_unlocks WHERE exp < ?", (now,))
            conn.execute("DELETE FROM user_sessions WHERE exp < ?", (now,))
            conn.commit()
        finally:
            conn.close()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def register_record(rec_type: str, msg_ids: list, title: str) -> str:
    token = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
    clean_title = str(title).strip()[:80] or "Untitled"
    now = int(time.time())
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                """
                INSERT INTO records (token, rec_type, msg_ids_json, title, views, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (token, rec_type, json.dumps(msg_ids), clean_title, now),
            )
            conn.commit()
        finally:
            conn.close()
    return token


def get_record(token: str):
    with DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute("SELECT * FROM records WHERE token = ?", (token,)).fetchone()
            if not row:
                return None
            return {
                "token": row["token"],
                "type": row["rec_type"],
                "msgs": json.loads(row["msg_ids_json"]),
                "title": row["title"],
                "views": row["views"],
                "created_at": row["created_at"],
            }
        finally:
            conn.close()


def increment_views(token: str):
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.execute("UPDATE records SET views = views + 1 WHERE token = ?", (token,))
            conn.commit()
        finally:
            conn.close()


def create_pending_unlock(nonce: str, token: str, user_id: int, exp: float):
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO pending_unlocks (nonce, token, user_id, exp) VALUES (?, ?, ?, ?)",
                (nonce, token, user_id, exp),
            )
            conn.commit()
        finally:
            conn.close()


def consume_pending_unlock(nonce: str, user_id: int):
    now = time.time()
    with DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute("SELECT * FROM pending_unlocks WHERE nonce = ?", (nonce,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM pending_unlocks WHERE nonce = ?", (nonce,))
            conn.commit()
            if row["exp"] < now or row["user_id"] != user_id:
                return None
            return row["token"]
        finally:
            conn.close()


def set_user_session(user_id: int, token: str, exp: float):
    key = f"{user_id}:{token}"
    with DB_LOCK:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO user_sessions (session_key, exp) VALUES (?, ?)",
                (key, exp),
            )
            conn.commit()
        finally:
            conn.close()


def has_valid_session(user_id: int, token: str) -> bool:
    key = f"{user_id}:{token}"
    now = time.time()
    with DB_LOCK:
        conn = get_conn()
        try:
            row = conn.execute("SELECT exp FROM user_sessions WHERE session_key = ?", (key,)).fetchone()
            return bool(row and row["exp"] > now)
        finally:
            conn.close()


def get_stats_page(page: int = 1, page_size: int = 8):
    page = max(1, page)
    offset = (page - 1) * page_size
    with DB_LOCK:
        conn = get_conn()
        try:
            summary = conn.execute(
                "SELECT COUNT(*) AS total_links, COALESCE(SUM(views), 0) AS total_views FROM records"
            ).fetchone()
            rows = conn.execute(
                """
                SELECT token, rec_type, title, views, msg_ids_json
                FROM records
                ORDER BY views DESC, created_at DESC
                LIMIT ? OFFSET ?
                """,
                (page_size, offset),
            ).fetchall()
            return summary["total_links"], summary["total_views"], [dict(r) for r in rows]
        finally:
            conn.close()


def build_ad_url(nonce: str, token: str) -> str:
    base = LANDING_URL if LANDING_URL.endswith("/") or LANDING_URL.endswith(".html") else LANDING_URL + "/"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}nonce={nonce}&token={token}&bot={BOT_USERNAME}"


def deliver_record(chat_id: int, token: str):
    rec = get_record(token)
    if not rec:
        bot.send_message(chat_id, "❌ Ye link exist nahi karta ya remove ho chuka hai.")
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
        increment_views(token)
    else:
        bot.send_message(chat_id, "⚠️ Files DB Channel se copy nahi ho paayin.")


# --- UI Builders ---
def build_start_keyboard(admin: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    if admin:
        kb.add(
            InlineKeyboardButton("📊 Stats", callback_data="stats:1"),
            InlineKeyboardButton("📦 Batch Mode", callback_data="ui:batch_help"),
        )
        kb.add(
            InlineKeyboardButton("🔗 GenLink Guide", callback_data="ui:genlink_help"),
            InlineKeyboardButton("🗑 Delete Link", callback_data="ui:del_help"),
        )
    else:
        kb.add(InlineKeyboardButton("📢 Channel / Updates", url=f"https://t.me/{BOT_USERNAME}"))
    return kb


def render_stats_message(page: int = 1):
    total_links, total_views, rows = get_stats_page(page=page, page_size=8)
    if total_links == 0:
        return "📊 <b>Stats</b>\n\nAbhi tak koi link create nahi hua hai.", None

    total_pages = max(1, (total_links + 7) // 8)
    page = min(page, total_pages)

    lines = [
        "📊 <b>Elica7283_bot Dashboard</b>",
        f"🔗 Total Links: <b>{total_links}</b>  |  👁 Total Views: <b>{total_views}</b>",
        f"📄 Page <b>{page}/{total_pages}</b>\n",
    ]

    for idx, r in enumerate(rows, start=(page - 1) * 8 + 1):
        count_files = len(json.loads(r["msg_ids_json"]))
        safe_title = (r["title"] or "File").replace("<", "&lt;").replace(">", "&gt;")
        lines.append(
            f"{idx}. <code>{r['token']}</code> • <b>{r['views']}</b> views • {count_files} msg\n"
            f"    <i>{safe_title}</i>"
        )

    kb = InlineKeyboardMarkup()
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"stats:{page - 1}"))
    if page < total_pages:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"stats:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.add(InlineKeyboardButton("🔄 Refresh", callback_data=f"stats:{page}"))
    return "\n".join(lines), kb


# --- Handlers ---
@bot.message_handler(commands=["start"])
def handle_start(message):
    cleanup_expired()
    user_id = message.from_user.id
    parts = message.text.split(maxsplit=1)
    param = parts[1].strip() if len(parts) > 1 else ""

    if not param:
        admin = is_admin(user_id)
        if admin:
            text = (
                f"✨ <b>@{BOT_USERNAME} — Admin Panel</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "• <b>Single Link:</b> Kisi file/msg ko reply karke <code>/genlink</code>\n"
                "• <b>Batch Link:</b> <code>/batch</code> (cancel ke liye <code>/cancel</code>)\n"
                "• <b>Stats:</b> <code>/stats</code>\n"
                "• <b>Delete:</b> <code>/del &lt;token&gt;</code>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "💾 Storage: <b>SQLite Persistent</b>"
            )
        else:
            text = (
                f"✨ <b>Welcome to @{BOT_USERNAME}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Files ya batches access karne ke liye shareable link open karein."
            )
        bot.send_message(message.chat.id, text, reply_markup=build_start_keyboard(admin))
        return

    if param.startswith("unlock_"):
        nonce = param.replace("unlock_", "", 1)
        token = consume_pending_unlock(nonce, user_id)
        if not token:
            bot.reply_to(message, "⏳ Unlock session expire ya invalid hai. Dubara link open karo.")
            return
        set_user_session(user_id, token, time.time() + UNLOCK_TTL_SECONDS)
        bot.send_message(message.chat.id, "✅ Verified! Files bhej raha hoon...")
        deliver_record(message.chat.id, token)
        return

    token = param
    rec = get_record(token)
    if not rec:
        bot.reply_to(message, "❌ Ye file/batch link exist nahi karta.")
        return

    if not AD_REQUIRED or has_valid_session(user_id, token):
        deliver_record(message.chat.id, token)
        return

    nonce = secrets.token_urlsafe(8)
    create_pending_unlock(nonce, token, user_id, time.time() + UNLOCK_TTL_SECONDS)

    ad_link = build_ad_url(nonce, token)
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🔓 Watch Ad & Unlock", url=ad_link))
    safe_title = (rec.get("title") or "File").replace("<", "&lt;").replace(">", "&gt;")
    bot.reply_to(
        message,
        f"📁 <b>{safe_title}</b>\n"
        f"📦 Items: <b>{len(rec['msgs'])}</b>  |  👁 Views: <b>{rec['views']}</b>\n\n"
        "Unlock karne ke liye neeche button par click karein:",
        reply_markup=kb,
    )


@bot.message_handler(commands=["cancel"])
def handle_cancel(message):
    if not is_admin(message.from_user.id):
        return
    if BATCH_SESSIONS.pop(message.from_user.id, None) is not None:
        bot.reply_to(message, "🛑 Batch mode cancel kar diya gaya.")
    else:
        bot.reply_to(message, "Koi active batch session nahi tha.")


@bot.message_handler(commands=["genlink"])
def handle_genlink(message):
    if not is_admin(message.from_user.id):
        return
    if not message.reply_to_message:
        bot.reply_to(message, "Kisi file/media/text message ko <b>reply</b> karke <code>/genlink</code> bhejo.")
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
        "DB Channel ka pehla message forward karo, uski <b>message ID</b> bhejo, ya reply karo.\n"
        "Rokne ke liye <code>/cancel</code> bhejo.",
    )


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and m.from_user.id in BATCH_SESSIONS)
def handle_batch_steps(message):
    uid = message.from_user.id
    sess = BATCH_SESSIONS.get(uid)
    if not sess:
        return

    msg_id = None
    if message.forward_from_chat and message.forward_from_chat.id == DB_CHANNEL_ID:
        msg_id = message.forward_from_message_id
    elif message.text and message.text.strip().isdigit():
        msg_id = int(message.text.strip())
    elif message.reply_to_message:
        copied = bot.copy_message(DB_CHANNEL_ID, message.chat.id, message.reply_to_message.message_id)
        msg_id = copied.message_id

    if not msg_id:
        bot.reply_to(message, "DB Channel ka forwarded message, ID, ya reply bhejo (ya <code>/cancel</code>).")
        return

    if sess["step"] == "await_start":
        sess["start_id"] = msg_id
        sess["step"] = "await_end"
        bot.reply_to(message, f"✅ Start ID: <code>{msg_id}</code>. Ab <b>End</b> message forward/ID bhejo.")
    else:
        start_id = sess["start_id"]
        end_id = msg_id
        BATCH_SESSIONS.pop(uid, None)
        if end_id < start_id:
            start_id, end_id = end_id, start_id
        count = end_id - start_id + 1
        if count > MAX_BATCH_SIZE:
            bot.reply_to(message, f"⚠️ Max batch limit <b>{MAX_BATCH_SIZE}</b> messages hai.")
            return
        ids = list(range(start_id, end_id + 1))
        token = register_record("batch", ids, f"Batch ({start_id}-{end_id})")
        share_link = f"https://t.me/{BOT_USERNAME}?start={token}"
        bot.reply_to(message, f"✅ <b>Batch Ready</b> ({len(ids)} msgs)\n<code>{share_link}</code>")


@bot.message_handler(commands=["stats"])
def handle_stats(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
    text, kb = render_stats_message(page=page)
    bot.reply_to(message, text, reply_markup=kb)


@bot.message_handler(commands=["del"])
def handle_del(message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(message, "Usage: <code>/del &lt;token&gt;</code>")
        return
    token = parts[1].strip()
    with DB_LOCK:
        conn = get_conn()
        try:
            cur = conn.execute("DELETE FROM records WHERE token = ?", (token,))
            conn.commit()
            deleted = cur.rowcount
        finally:
            conn.close()
    if deleted:
        bot.reply_to(message, f"🗑 Link <code>{token}</code> delete ho gaya.")
    else:
        bot.reply_to(message, f"❌ Token <code>{token}</code> nahi mila.")


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    uid = call.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(call.id, "Admin only.", show_alert=False)
        return

    data = call.data or ""
    if data.startswith("stats:"):
        page = int(data.split(":", 1)[1] or "1")
        text, kb = render_stats_message(page=page)
        try:
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=kb)
        except Exception:
            pass
        bot.answer_callback_query(call.id)
    elif data == "ui:batch_help":
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "📦 <code>/batch</code> bhejo, phir Start aur End message ID/forward do.")
    elif data == "ui:genlink_help":
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🔗 Kisi file ya message ko reply karke <code>/genlink</code> bhejo.")
    elif data == "ui:del_help":
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🗑 Link hatane ke liye <code>/del &lt;token&gt;</code> bhejo.")


if __name__ == "__main__":
    init_db()
    cleanup_expired()
    threading.Thread(target=run_web_server, daemon=True).start()
    print("Elica7283_bot running with SQLite persistence...")
    bot.infinity_polling(skip_pending=True)
