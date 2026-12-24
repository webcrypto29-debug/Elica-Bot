import asyncio
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

API_ID = int(os.getenv("API_ID", "30941010"))
API_HASH = os.getenv("API_HASH", "656b09c4b54b8bd8ed8af3abaa209cb2").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "9162588787:AAE92bO77z1_dCBNqAHthR2MqEsMTOqzhJc").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # Apni numeric Telegram ID (0 = sabke liye open)

CONFIG_FILE = "config.json"
SESSION_FILE = "session.txt"
URL_REGEX = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)

userbot: TelegramClient | None = None
userbot_ready = False
login_state: dict[int, dict] = {}
relay_queue: asyncio.Queue = asyncio.Queue()
runtime_running = False


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()


def load_config() -> dict:
    default_cfg = {
        "is_running": False,
        "relay_bot": "",
        "source_channels": [],
        "max_sources": 10,
        "only_with_links": True,
        "delay_seconds": 2,
    }
    if not os.path.exists(CONFIG_FILE):
        save_config(default_cfg)
        return default_cfg
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    default_cfg.update(data)
    return default_cfg


def save_config(cfg: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def load_session_string() -> str:
    env_sess = os.getenv("SESSION_STRING", "").strip()
    if env_sess:
        return env_sess
    if os.path.exists(SESSION_FILE):
        with open(SESSION_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_session_string(session_str: str) -> None:
    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        f.write(session_str.strip())


def normalize_channel(val: str) -> str:
    val = val.strip()
    private_match = re.search(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)?", val)
    if private_match:
        return f"-100{private_match.group(1)}"
    if val.startswith("https://t.me/"):
        slug = val.split("https://t.me/", 1)[1].split("/", 1)[0]
        return val if slug.startswith("+") else "@" + slug
    if val.startswith("t.me/"):
        slug = val.split("t.me/", 1)[1].split("/", 1)[0]
        return val if slug.startswith("+") else "@" + slug
    return val


def parse_target_entity(val: str):
    val = normalize_channel(val)
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def is_admin(update: Update) -> bool:
    if ADMIN_ID == 0:
        return True
    return bool(update.effective_user and update.effective_user.id == ADMIN_ID)


async def attach_userbot_handlers(client: TelegramClient) -> None:
    @client.on(events.NewMessage)
    async def on_new_message(event):
        cfg = load_config()
        if not runtime_running and not cfg.get("is_running"):
            return
        relay_bot = cfg.get("relay_bot", "").strip()
        sources = [normalize_channel(s) for s in cfg.get("source_channels", [])]
        if not relay_bot or not sources:
            return

        chat = await event.get_chat()
        chat_id_str = str(event.chat_id)
        chat_user = f"@{chat.username}".lower() if getattr(chat, "username", None) else ""
        sources_lower = {s.lower() for s in sources}

        if chat_id_str not in sources_lower and (not chat_user or chat_user not in sources_lower):
            return

        raw_text = event.raw_text or ""
        links = URL_REGEX.findall(raw_text)
        if cfg.get("only_with_links", True) and not links:
            return

        await relay_queue.put({
            "source": chat_user or chat_id_str,
            "text": raw_text,
            "links": links,
        })


async def relay_worker() -> None:
    while True:
        item = await relay_queue.get()
        try:
            cfg = load_config()
            relay_bot = cfg.get("relay_bot", "").strip()
            if (not runtime_running and not cfg.get("is_running")) or not userbot_ready or not userbot or not relay_bot:
                continue

            links_text = "\n".join(item["links"])
            msg = (
                f"Source: {item['source']}\n"
                f"Links:\n{links_text if links_text else '(no link)'}\n\n"
                f"{item['text']}".strip()
            )
            target = parse_target_entity(relay_bot)
            await userbot.send_message(target, msg)
            await asyncio.sleep(max(1, int(cfg.get("delay_seconds", 2))))
        except Exception as e:
            print(f"Relay error: {e}")
        finally:
            relay_queue.task_done()


async def init_saved_userbot() -> None:
    global userbot, userbot_ready
    sess = load_session_string()
    if not sess or not API_ID or not API_HASH:
        userbot_ready = False
        return

    client = TelegramClient(StringSession(sess), API_ID, API_HASH)
    await client.connect()
    if await client.is_user_authorized():
        await attach_userbot_handlers(client)
        userbot = client
        userbot_ready = True
    else:
        userbot_ready = False
        await client.disconnect()


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    login_state[update.effective_user.id] = {"step": "phone"}
    await update.message.reply_text("Mobile number bhejo (jaise +919876543210).")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global runtime_running
    if not is_admin(update):
        return
    if not userbot_ready:
        await update.message.reply_text("Pehle /login karke account connect karo (ya SESSION_STRING set karo).")
        return
    runtime_running = True
    cfg = load_config()
    cfg["is_running"] = True
    save_config(cfg)
    await update.message.reply_text("Relay STARTED.")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global runtime_running
    if not is_admin(update):
        return
    runtime_running = False
    cfg = load_config()
    cfg["is_running"] = False
    save_config(cfg)
    await update.message.reply_text("Relay STOPPED.")


async def cmd_setrelaybot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    cfg = load_config()
    cfg["relay_bot"] = normalize_channel(context.args[0])
    save_config(cfg)
    await update.message.reply_text(f"Relay bot set: {cfg['relay_bot']}")


async def cmd_addsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    cfg = load_config()
    max_src = int(cfg.get("max_sources", 10))
    src = normalize_channel(context.args[0])
    if src in cfg["source_channels"]:
        await update.message.reply_text("Already added.")
        return
    if len(cfg["source_channels"]) >= max_src:
        await update.message.reply_text(f"Limit reached ({max_src} channels).")
        return
    cfg["source_channels"].append(src)
    save_config(cfg)
    await update.message.reply_text(f"Added ({len(cfg['source_channels'])}/{max_src}): {src}")


async def cmd_removesource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    cfg = load_config()
    src = normalize_channel(context.args[0])
    if src in cfg["source_channels"]:
        cfg["source_channels"].remove(src)
        save_config(cfg)
    await update.message.reply_text(f"Removed: {src}")


async def cmd_setlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    cfg = load_config()
    cfg["max_sources"] = max(1, int(context.args[0]))
    save_config(cfg)
    await update.message.reply_text(f"Max sources set: {cfg['max_sources']}")


async def cmd_onlylinks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not context.args:
        return
    cfg = load_config()
    val = context.args[0].lower() in ("on", "true", "1", "yes")
    cfg["only_with_links"] = val
    save_config(cfg)
    await update.message.reply_text(f"only_with_links = {val}")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    msg = update.message
    if msg and msg.forward_origin:
        origin = msg.forward_origin
        chat = getattr(origin, "chat", None)
        if chat:
            await update.message.reply_text(
                f"Title: {chat.title}\nID: `{chat.id}`\nUse: `/addsource {chat.id}`",
                parse_mode="Markdown",
            )
            return
    await update.message.reply_text(
        "Private channel ki ID nikalne ke liye us channel ka koi bhi message is bot ko forward karo."
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    cfg = load_config()
    running = runtime_running or bool(cfg.get("is_running"))
    sources = "\n".join(f"- {s}" for s in cfg.get("source_channels", [])) or "None"
    status_msg = (
        f"Login: {'READY' if userbot_ready else 'NOT LOGGED IN'}\n"
        f"Running: {'YES' if running else 'NO'}\n"
        f"Relay Bot: {cfg.get('relay_bot') or 'None'}\n"
        f"Sources ({len(cfg.get('source_channels', []))}/{cfg.get('max_sources', 10)}):\n{sources}\n"
        f"Only with links: {cfg.get('only_with_links')}"
    )
    await update.message.reply_text(status_msg)


async def handle_text_or_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    msg = update.message
    if not msg:
        return

    # Agar private channel se message forward kiya gaya hai to ID dikhao
    if msg.forward_origin:
        chat = getattr(msg.forward_origin, "chat", None)
        if chat:
            await msg.reply_text(
                f"Channel: {chat.title}\nID: `{chat.id}`\nAdd karne ke liye: `/addsource {chat.id}`",
                parse_mode="Markdown",
            )
            return

    uid = update.effective_user.id
    state = login_state.get(uid)
    if not state:
        return

    text = (msg.text or "").strip()
    step = state.get("step")

    if step == "phone":
        client = TelegramClient(StringSession(), API_ID, API_HASH)
        await client.connect()
        sent = await client.send_code_request(text)
        login_state[uid] = {
            "step": "code",
            "client": client,
            "phone": text,
            "phone_code_hash": sent.phone_code_hash,
        }
        await msg.reply_text("OTP bhej diya hai. Code bhejo.")

    elif step == "code":
        client: TelegramClient = state["client"]
        try:
            await client.sign_in(
                phone=state["phone"],
                code=text.replace(" ", ""),
                phone_code_hash=state["phone_code_hash"],
            )
            save_session_string(client.session.save())
            await finish_login(update, uid, client)
        except SessionPasswordNeededError:
            state["step"] = "password"
            await msg.reply_text("2FA password bhejo.")
        except Exception as e:
            await msg.reply_text(f"Login error: {e}")

    elif step == "password":
        client: TelegramClient = state["client"]
        try:
            await client.sign_in(password=text)
            save_session_string(client.session.save())
            await finish_login(update, uid, client)
        except Exception as e:
            await msg.reply_text(f"2FA error: {e}")


async def finish_login(update: Update, uid: int, client: TelegramClient):
    global userbot, userbot_ready
    await attach_userbot_handlers(client)
    userbot = client
    userbot_ready = True
    login_state.pop(uid, None)
    await update.message.reply_text("Connected! Abhi paused hai — /start se chalao.")


async def main():
    start_health_server()
    load_config()
    await init_saved_userbot()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("setrelaybot", cmd_setrelaybot))
    app.add_handler(CommandHandler("addsource", cmd_addsource))
    app.add_handler(CommandHandler("removesource", cmd_removesource))
    app.add_handler(CommandHandler("setlimit", cmd_setlimit))
    app.add_handler(CommandHandler("onlylinks", cmd_onlylinks))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_or_forward))

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    asyncio.create_task(relay_worker())
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
