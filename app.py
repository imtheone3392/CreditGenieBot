import os
import re
import asyncio
import base64
import binascii
import json
import hmac
import hashlib
import sqlite3
import logging
import time
import uuid
from pathlib import Path
from typing import Literal

from datetime import datetime, timezone
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from telegram.error import Forbidden, BadRequest, RetryAfter, TimedOut, NetworkError, TelegramError

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)


# -------------------------------------------------
# ENVIRONMENT
# -------------------------------------------------

load_dotenv()

BOT_TOKEN = os.getenv(
    "BOT_TOKEN",
    ""
).strip()

MINI_APP_URL = os.getenv(
    "MINI_APP_URL",
    ""
).strip()

DB_PATH = os.getenv(
    "DB_PATH",
    "creditgenie.db"
).strip()

# Accept the specific copied form-label typo without mutating the environment.
if DB_PATH.startswith("VALUE") and DB_PATH[5:].strip() == "/var/data/creditgenie.db":
    DB_PATH = "/var/data/creditgenie.db"


SUPPORT_USERNAME = os.getenv(
    "SUPPORT_USERNAME",
    "@YourSupport"
).strip()

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv(
        "ADMIN_IDS",
        ""
    ).split(",")
    if x.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN is missing"
    )


# -------------------------------------------------
# LOGGING
# -------------------------------------------------

logging.basicConfig(
    level=logging.INFO
)

# Telegram request URLs contain the bot credential; never log them.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(
    "creditgenie"
)


# -------------------------------------------------
# HELPERS
# -------------------------------------------------

def now_iso():

    return datetime.now(
        timezone.utc
    ).isoformat(
        timespec="seconds"
    )


def money(cents):

    return (
        f"${cents / 100:,.2f}"
    )


def db():

    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(
        DB_PATH
    )

    con.row_factory = (
        sqlite3.Row
    )

    return con


def is_admin(
    telegram_id
):

    try:

        return int(
            telegram_id
        ) in ADMIN_IDS

    except (
        TypeError,
        ValueError
    ):

        return False


# -------------------------------------------------
# DATABASE
# -------------------------------------------------

def init_db():

    with db() as con:

        con.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS post_comments(id INTEGER PRIMARY KEY,post_id INTEGER NOT NULL,user_id INTEGER NOT NULL,body TEXT NOT NULL,request_id TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(user_id,request_id));
            CREATE INDEX IF NOT EXISTS idx_comments_post ON post_comments(post_id,id);
            CREATE TABLE IF NOT EXISTS member_private_phones(user_id INTEGER PRIMARY KEY,phone TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS friendships(id INTEGER PRIMARY KEY,requester INTEGER NOT NULL,recipient INTEGER NOT NULL,low_id INTEGER NOT NULL,high_id INTEGER NOT NULL,status TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(low_id,high_id));
            CREATE TABLE IF NOT EXISTS notification_preferences(user_id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE IF NOT EXISTS phone_notifications(
                id INTEGER PRIMARY KEY,event_key TEXT NOT NULL,user_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,kind TEXT NOT NULL,context_id INTEGER NOT NULL DEFAULT 0,
                text TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0,created_at TEXT NOT NULL,
                UNIQUE(event_key,user_id));
            CREATE INDEX IF NOT EXISTS idx_phone_pending ON phone_notifications(status,next_attempt);

            CREATE TABLE IF NOT EXISTS direct_messages(id INTEGER PRIMARY KEY,sender_id INTEGER NOT NULL,recipient_id INTEGER NOT NULL,body TEXT NOT NULL,request_id TEXT NOT NULL,created_at TEXT NOT NULL,read_at TEXT,UNIQUE(sender_id,request_id));
            CREATE INDEX IF NOT EXISTS idx_dm_pair ON direct_messages(sender_id,recipient_id,id);
            CREATE INDEX IF NOT EXISTS idx_dm_recipient ON direct_messages(recipient_id,id);

            CREATE TABLE IF NOT EXISTS chat_read_state(group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,last_id INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(group_id,user_id));

            CREATE TABLE IF NOT EXISTS removed_members(telegram_id INTEGER PRIMARY KEY,removed_by INTEGER NOT NULL,reason TEXT NOT NULL,removed_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS moderation_events(id INTEGER PRIMARY KEY,telegram_id INTEGER NOT NULL,actor_id INTEGER NOT NULL,action TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL);

            CREATE TABLE IF NOT EXISTS chat_groups(id INTEGER PRIMARY KEY,name TEXT NOT NULL,owner_id INTEGER NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_members(group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('invited','active')),PRIMARY KEY(group_id,user_id));
            CREATE TABLE IF NOT EXISTS chat_messages(id INTEGER PRIMARY KEY,group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,body TEXT NOT NULL,request_id TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(user_id,request_id));
            CREATE INDEX IF NOT EXISTS idx_chat_history ON chat_messages(group_id,id);

            CREATE TABLE IF NOT EXISTS profile_posts(
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                body TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_profile_posts ON profile_posts(user_id,id DESC);
            CREATE TABLE IF NOT EXISTS profile_likes(
                post_id INTEGER NOT NULL REFERENCES profile_posts(id),
                user_id INTEGER NOT NULL REFERENCES users(id), PRIMARY KEY(post_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS post_activity(
                user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL, kind TEXT NOT NULL,
                post_id INTEGER NOT NULL, event_key TEXT NOT NULL, created_at TEXT NOT NULL,
                read_at TEXT, PRIMARY KEY(user_id,event_key)
            );
            CREATE INDEX IF NOT EXISTS idx_post_activity_user ON post_activity(user_id,read_at,created_at DESC);
            CREATE TABLE IF NOT EXISTS saved_posts(
                user_id INTEGER NOT NULL, post_id INTEGER NOT NULL, saved_at TEXT NOT NULL,
                PRIMARY KEY(user_id,post_id)
            );
            CREATE TABLE IF NOT EXISTS member_stories(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                caption TEXT NOT NULL DEFAULT '', image TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_story_expiry ON member_stories(expires_at,id);
            CREATE TABLE IF NOT EXISTS social_profiles(
                user_id INTEGER PRIMARY KEY REFERENCES users(id),
                display_name TEXT NOT NULL, bio TEXT NOT NULL DEFAULT '',
                interests TEXT NOT NULL DEFAULT '', theme TEXT NOT NULL DEFAULT 'pink',
                photo TEXT NOT NULL DEFAULT '', published INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS member_messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id),
                direction TEXT NOT NULL CHECK(direction IN ('incoming','outgoing')),
                body TEXT NOT NULL,
                telegram_message_id INTEGER,
                created_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE(user_id,direction,telegram_message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_messages_user ON member_messages(user_id,id);

            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                first_name TEXT,
                balance_cents INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );









            """
        )

        con.execute("BEGIN IMMEDIATE")
        for table in ('direct_messages', 'chat_messages'):
            columns = {row['name'] for row in con.execute(f'PRAGMA table_info({table})')}
            if 'image' not in columns:
                con.execute(f"ALTER TABLE {table} ADD COLUMN image TEXT NOT NULL DEFAULT ''")

        post_columns = {row['name'] for row in con.execute('PRAGMA table_info(profile_posts)')}
        if 'image' not in post_columns:
            con.execute("ALTER TABLE profile_posts ADD COLUMN image TEXT NOT NULL DEFAULT ''")
        if 'edited_at' not in post_columns:
            con.execute("ALTER TABLE profile_posts ADD COLUMN edited_at TEXT")
        like_columns = {row['name'] for row in con.execute('PRAGMA table_info(profile_likes)')}
        if 'reaction' not in like_columns:
            con.execute("ALTER TABLE profile_likes ADD COLUMN reaction TEXT NOT NULL DEFAULT 'like'")
        message_columns = {row['name'] for row in con.execute('PRAGMA table_info(member_messages)')}
        if 'attachment_json' not in message_columns:
            con.execute("ALTER TABLE member_messages ADD COLUMN attachment_json TEXT")
# -------------------------------------------------
# TELEGRAM MINI APP AUTH
# -------------------------------------------------

def verify_init_data(
    init_data: str, require_phone: bool = True
):

    if not init_data:

        raise HTTPException(
            status_code=401,
            detail=(
                "Open this page "
                "from Telegram."
            )
        )

    pairs = dict(
        parse_qsl(
            init_data,
            keep_blank_values=True
        )
    )

    received_hash = pairs.pop(
        "hash",
        None
    )

    if not received_hash:

        raise HTTPException(
            status_code=401,
            detail=(
                "Missing Telegram signature."
            )
        )

    data_check_string = "\n".join(
        f"{key}={pairs[key]}"
        for key in sorted(
            pairs
        )
    )

    secret_key = hmac.new(
        b"WebAppData",
        BOT_TOKEN.encode(),
        hashlib.sha256
    ).digest()

    calculated_hash = hmac.new(
        secret_key,
        data_check_string.encode(),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(
        calculated_hash,
        received_hash
    ):

        raise HTTPException(
            status_code=401,
            detail=(
                "Invalid Telegram signature."
            )
        )

    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Telegram session.")
    age = time.time() - auth_date
    if auth_date <= 0 or age < -60 or age > 86400:
        raise HTTPException(status_code=401, detail="Session expired. Reopen the Mini App from Telegram.")

    try:

        user = json.loads(
            pairs.get(
                "user",
                "{}"
            )
        )

    except Exception:

        raise HTTPException(
            status_code=401,
            detail=(
                "Invalid Telegram user data."
            )
        )

    if not isinstance(user, dict) or not isinstance(user.get("id"), int) or user["id"] <= 0:

        raise HTTPException(
            status_code=401,
            detail=(
                "Telegram user not found."
            )
        )

    check_member_access(user["id"])
    if require_phone and not is_admin(user['id']):
        with db() as c:
            found=c.execute('SELECT 1 FROM member_private_phones p JOIN users u ON u.id=p.user_id WHERE u.telegram_id=?',(user['id'],)).fetchone()
        if not found:raise HTTPException(403,'Add your phone number to finish joining. Reopen the app to continue.')
    return user


# -------------------------------------------------
# REQUIRE ADMIN
# -------------------------------------------------

def require_admin(
    init_data: str
):

    tg = verify_init_data(
        init_data
    )

    if not is_admin(
        tg.get("id")
    ):

        raise HTTPException(
            status_code=403,
            detail=(
                "Admin access required."
            )
        )

    return tg


# -------------------------------------------------
# USER DATABASE
# -------------------------------------------------

def check_member_access(telegram_id):
    with db() as con:
        if con.execute('SELECT 1 FROM removed_members WHERE telegram_id=?',(telegram_id,)).fetchone():
            raise HTTPException(403,'Your access to this platform has been removed. Contact an admin.')


def get_or_create_user(
    tg
):
    check_member_access(tg['id'])

    telegram_id = int(
        tg["id"]
    )

    with db() as con:

        con.execute(
            """
            INSERT INTO users(
                telegram_id,
                username,
                first_name,
                created_at
            )

            VALUES(
                ?, ?, ?, ?
            )

            ON CONFLICT(telegram_id)
            DO UPDATE SET
                username =
                    excluded.username,

                first_name =
                    excluded.first_name
            """,
            (
                telegram_id,

                tg.get(
                    "username"
                ),

                tg.get(
                    "first_name",
                    ""
                ),

                now_iso()
            )
        )

        return con.execute(
            """
            SELECT *
            FROM users
            WHERE telegram_id=?
            """,
            (
                telegram_id,
            )
        ).fetchone()


# -------------------------------------------------
# MODELS
# -------------------------------------------------


# -------------------------------------------------
# TELEGRAM /start
# -------------------------------------------------

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    get_or_create_user(update.effective_user.to_dict())

    if not MINI_APP_URL:

        await update.message.reply_text(
            "TMG CLUB is online, but "
            "MINI_APP_URL is not configured yet."
        )

        return

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Open TMG CLUB",
                    web_app=WebAppInfo(
                        url=MINI_APP_URL
                    )
                )
            ]
        ]
    )

    await update.message.reply_text(
        "TMG CLUB\n\n"
        "Open the Mini App to manage "
        "your profile and community.",
        reply_markup=keyboard
    )


# -------------------------------------------------
# TELEGRAM /admin
# -------------------------------------------------

async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Admin access required.")
        return
    with db() as con:
        users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    await update.message.reply_text(
        f"🛠 TMG CLUB Admin\n\nMembers: {users}\n\n"
        "Open the Mini App's Admin Control Center to view members, send individual messages, and manage the community."
    )


# -------------------------------------------------
# TELEGRAM BOT
# -------------------------------------------------

telegram_bot = (
    Application
    .builder()
    .token(BOT_TOKEN)
    .build()
)

telegram_bot.add_handler(
    CommandHandler(
        "start",
        start
    )
)

telegram_bot.add_handler(
    CommandHandler(
        "admin",
        admin
    )
)


# Durable phone alert outbox: event and notification commit together.
def queue_phone_alert(con,event_key,user_id,actor_id,kind,text,context_id=0):
    if user_id==actor_id:return
    if kind in ('like','comment'):
        con.execute('INSERT OR IGNORE INTO post_activity(user_id,actor_id,kind,post_id,event_key,created_at) VALUES(?,?,?,?,?,?)',
                    (user_id,actor_id,kind,context_id,event_key,now_iso()))
    pref=con.execute('SELECT enabled FROM notification_preferences WHERE user_id=?',(user_id,)).fetchone()
    if pref and not pref['enabled']:return
    con.execute('INSERT OR IGNORE INTO phone_notifications(event_key,user_id,actor_id,kind,context_id,text,created_at) VALUES(?,?,?,?,?,?,?)',
                (event_key,user_id,actor_id,kind,context_id,text,now_iso()))

async def deliver_phone_alert(row):
    with db() as con:
        recipient=con.execute('SELECT telegram_id FROM users WHERE id=?',(row['user_id'],)).fetchone()
        blocked=con.execute('SELECT 1 FROM removed_members r JOIN users u ON u.telegram_id=r.telegram_id WHERE u.id IN (?,?)',(row['user_id'],row['actor_id'])).fetchone()
        pref=con.execute('SELECT enabled FROM notification_preferences WHERE user_id=?',(row['user_id'],)).fetchone()
        eligible=recipient and not blocked and (not pref or pref['enabled'])
        if eligible and row['kind'] in ('group','invite'):
            member=con.execute('SELECT status FROM chat_members WHERE group_id=? AND user_id=?',(row['context_id'],row['user_id'])).fetchone()
            eligible=member and member['status']==('active' if row['kind']=='group' else 'invited')
        if eligible and row['kind']=='direct':
            eligible=con.execute('SELECT 1 FROM direct_messages WHERE id=? AND read_at IS NULL',(row['context_id'],)).fetchone()
    status='skipped';delay=0
    if eligible:
        try:
            keyboard=InlineKeyboardMarkup([[InlineKeyboardButton('Open TMG CLUB',web_app=WebAppInfo(url=MINI_APP_URL))]]) if MINI_APP_URL else None
            await telegram_bot.bot.send_message(chat_id=recipient['telegram_id'],text=row['text'],parse_mode=None,disable_notification=False,reply_markup=keyboard)
            status='sent'
        except (Forbidden,BadRequest):
            status='unavailable'
        except RetryAfter as exc:
            value=exc.retry_after
            delay=float(value.total_seconds() if hasattr(value,'total_seconds') else value)+1
            status='pending'
        except (TimedOut,NetworkError):
            delay=min(300,2**(row['attempts']+2));status='pending' if row['attempts']<5 else 'failed'
        except TelegramError:
            status='failed'
    with db() as con:
        con.execute('UPDATE phone_notifications SET status=?,attempts=attempts+1,next_attempt=? WHERE id=?',(status,time.time()+delay,row['id']))
    return delay

async def phone_notification_worker():
    while True:
        try:
            with db() as con:
                row=con.execute("SELECT * FROM phone_notifications WHERE status='pending' AND next_attempt<=? ORDER BY id LIMIT 1",(time.time(),)).fetchone()
            if row:
                delay=await deliver_phone_alert(row)
                # Respect Telegram's per-chat limit and server-provided retry delays.
                await asyncio.sleep(max(1.1,delay))
            else:await asyncio.sleep(2)
        except asyncio.CancelledError:raise
        except Exception:
            logger.exception('Phone notification worker will retry')
            await asyncio.sleep(5)


# -------------------------------------------------
# FASTAPI STARTUP
# -------------------------------------------------

@asynccontextmanager
async def lifespan(
    app: FastAPI
):

    init_db()

    for attempt in range(4):
        try:
            await telegram_bot.initialize()
            break
        except NetworkError:
            if attempt == 3:
                raise
            logger.warning('Telegram initialization delayed; retrying connection')
            await asyncio.sleep(2 ** attempt)

    try:
        await telegram_bot.bot.set_my_name(name="TMG CLUB")
    except TelegramError:
        logger.warning("Could not update Telegram bot display name")

    await telegram_bot.start()

    if telegram_bot.updater:

        await telegram_bot.updater.start_polling(
            drop_pending_updates=False
        )

    notification_task=asyncio.create_task(phone_notification_worker())
    try:

        yield

    finally:
        notification_task.cancel()
        try:
            await notification_task
        except asyncio.CancelledError:
            pass

        if telegram_bot.updater:

            await telegram_bot.updater.stop()

        await telegram_bot.stop()

        await telegram_bot.shutdown()


# -------------------------------------------------
# FASTAPI
# -------------------------------------------------

api = FastAPI(
    title="TMG CLUB",
    lifespan=lifespan
)


# -------------------------------------------------
# ROOT
# -------------------------------------------------

@api.get("/")
async def root():

    return {
        "ok": True,
        "service": "TMG CLUB"
    }


# -------------------------------------------------
# HEALTH
# -------------------------------------------------

@api.get("/health")
async def health():

    with db() as con:
        con.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return {"ok": True}


# -------------------------------------------------
# MINI APP
# -------------------------------------------------

@api.get("/app")
async def mini_app():

    return FileResponse(
        "index.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"}
    )


# -------------------------------------------------
# CURRENT USER
# -------------------------------------------------

@api.get("/api/me")
async def me(
    x_telegram_init_data: str = Header(
        default=""
    )
):

    tg = verify_init_data(
        x_telegram_init_data, require_phone=False
    )

    user = get_or_create_user(
        tg
    )

    with db() as c:
        has_phone=bool(c.execute("SELECT 1 FROM member_private_phones WHERE user_id=?",(user["id"],)).fetchone())
    return {
        "phone_required": not has_phone and not is_admin(tg["id"]),
        "member_id": user["id"],
        "first_name":
            user["first_name"],

        "support":
            SUPPORT_USERNAME,

        "is_admin":
            is_admin(
                tg["id"]
            )
    }


# =================================================
# BITCOIN WALLET API
# =================================================


# -------------------------------------------------
# WALLET
# -------------------------------------------------

@api.get("/api/admin/stats")
async def admin_stats(x_telegram_init_data: str = Header(default="")):
    require_admin(x_telegram_init_data)
    with db() as con:
        users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return {"ok": True, "users": users}


# -------------------------------------------------
# ADMIN BITCOIN DEPOSIT QUEUE
# -------------------------------------------------

class MemberResponse(BaseModel):
    phone: str | None = None
    id: int
    first_name: str | None
    username: str | None
    joined_at: str
    removed: bool = False
    protected: bool = False


class MembersResponse(BaseModel):
    members: list[MemberResponse]
    total: int
    page: int
    page_size: int


class AdminMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4096)

    @field_validator("message")
    @classmethod
    def clean_message(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Enter a message before sending.")
        # Telegram counts UTF-16 units for its message length limit.
        if len(value.encode("utf-16-le")) // 2 > 4096:
            raise ValueError("Message is too long (maximum 4096 characters).")
        return value


class AdminMessageResponse(BaseModel):
    ok: bool
    member_id: int
    message_id: int


@api.get("/api/admin/members", response_model=MembersResponse)
async def admin_members(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    x_telegram_init_data: str = Header(default=""),
):
    require_admin(x_telegram_init_data)
    with db() as con:
        total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        rows = con.execute(
            "SELECT u.id, u.telegram_id, u.first_name, u.username, (SELECT phone FROM member_private_phones p WHERE p.user_id=u.id) AS phone, u.created_at AS joined_at, EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id) AS removed "
            "FROM users u ORDER BY u.id DESC LIMIT ? OFFSET ?",
            (page_size, (page - 1) * page_size),
        ).fetchall()
    return {
        "members": [{**{k:row[k] for k in row.keys() if k!='telegram_id'}, "protected":is_admin(row["telegram_id"])} for row in rows],
        "total": total, "page": page, "page_size": page_size,
    }


@api.post("/api/admin/members/{member_id}/message", response_model=AdminMessageResponse)
async def admin_message_member(
    member_id: int,
    req: AdminMessageRequest,
    x_telegram_init_data: str = Header(default=""),
):
    admin_tg = require_admin(x_telegram_init_data)
    with db() as con:
        member = con.execute("SELECT telegram_id FROM users WHERE id=?", (member_id,)).fetchone()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found.")
    try:
        sent = await telegram_bot.bot.send_message(
            chat_id=member["telegram_id"], text=req.message, parse_mode=None,
        )
    except Forbidden:
        raise HTTPException(status_code=409, detail="This member blocked the bot or has not allowed messages. Ask them to open TMG CLUB and press Start.")
    except BadRequest:
        raise HTTPException(status_code=400, detail="Telegram could not accept this message. Check the message and ask the member to press Start in the bot.")
    except RetryAfter as exc:
        delay = exc.retry_after
        seconds = int(delay.total_seconds() if hasattr(delay, "total_seconds") else delay) + 1
        raise HTTPException(status_code=429, detail=f"Telegram rate limit reached. Wait {seconds} seconds before trying again.", headers={"Retry-After": str(seconds)})
    except (TimedOut, NetworkError):
        raise HTTPException(status_code=502, detail="Telegram did not confirm delivery. The message may have arrived; check with the member before resending.")
    except TelegramError:
        raise HTTPException(status_code=502, detail="Telegram could not send the message. Try again later.")
    logger.info("Admin %s sent a message to member %s", admin_tg["id"], member_id)
    with db() as con:
        con.execute("INSERT INTO member_messages(user_id,direction,body,telegram_message_id,created_at) VALUES(?,'outgoing',?,?,?)",
                    (member_id, req.message, sent.message_id, now_iso()))
    return {"ok": True, "member_id": member_id, "message_id": sent.message_id}


async def receive_member_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.message or update.effective_chat.type != 'private':
        return
    try:
        user = get_or_create_user(update.effective_user.to_dict())
    except HTTPException:
        return
    message = update.message
    attachment = None
    photos = getattr(message, 'photo', None)
    kind, media = ('photo', photos[-1]) if photos else (None, None)
    if media is None:
        for candidate in ('document', 'video', 'animation', 'audio', 'voice', 'video_note', 'sticker'):
            media = getattr(message, candidate, None)
            if media:
                kind = candidate
                break
    if media:
        attachment = {'file_id': media.file_id, 'kind': kind,
                      'name': getattr(media, 'file_name', None) or {'photo':'photo.jpg','voice':'voice.ogg','video_note':'video.mp4'}.get(kind, kind),
                      'mime_type': getattr(media, 'mime_type', None),
                      'size': getattr(media, 'file_size', None)}
    body = message.text or message.caption or (f'[{kind} attachment]' if attachment else '[Unsupported message]')
    with db() as con:
        con.execute("INSERT OR IGNORE INTO member_messages(user_id,direction,body,telegram_message_id,created_at,attachment_json) VALUES(?,'incoming',?,?,?,?)",
                    (user['id'], body, update.message.message_id, now_iso(), json.dumps(attachment) if attachment else None))


telegram_bot.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, receive_member_message))


@api.get('/api/admin/inbox')
async def admin_inbox(page: int = Query(default=1, ge=1), x_telegram_init_data: str = Header(default='')):
    require_admin(x_telegram_init_data)
    with db() as con:
        total = con.execute('SELECT COUNT(DISTINCT user_id) FROM member_messages').fetchone()[0]
        rows = con.execute("""SELECT u.id,u.first_name,u.username,m.body,m.created_at,
            (SELECT COUNT(*) FROM member_messages unread WHERE unread.user_id=u.id AND unread.direction='incoming' AND unread.read_at IS NULL) AS unread
            FROM users u JOIN member_messages m ON m.id=(SELECT MAX(id) FROM member_messages WHERE user_id=u.id)
            ORDER BY m.id DESC LIMIT 50 OFFSET ?""", ((page-1)*50,)).fetchall()
    return {'threads': [dict(row) for row in rows], 'total': total, 'page': page}


@api.get('/api/admin/members/{member_id}/messages')
async def admin_conversation(member_id: int, before_id: int = Query(default=0, ge=0), x_telegram_init_data: str = Header(default='')):
    require_admin(x_telegram_init_data)
    with db() as con:
        member = con.execute('SELECT id,first_name,username FROM users WHERE id=?', (member_id,)).fetchone()
        if not member:
            raise HTTPException(404, 'Member not found.')
        rows = con.execute('SELECT * FROM member_messages WHERE user_id=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT 100',
                           (member_id, before_id, before_id)).fetchall()
    messages = []
    for row in reversed(rows):
        item = dict(row)
        attachment = json.loads(item.pop('attachment_json') or 'null')
        item['attachment'] = {k: v for k, v in attachment.items() if k != 'file_id'} if attachment else None
        messages.append(item)
    return {'member': dict(member), 'messages': messages, 'has_more': len(rows)==100}


@api.get('/api/admin/members/{member_id}/messages/{message_id}/attachment')
async def admin_attachment(member_id: int, message_id: int, x_telegram_init_data: str = Header(default='')):
    require_admin(x_telegram_init_data)
    with db() as con:
        row = con.execute('SELECT attachment_json FROM member_messages WHERE id=? AND user_id=?',
                          (message_id, member_id)).fetchone()
    if not row or not row['attachment_json']:
        raise HTTPException(404, 'Attachment not found. Older attachments must be resent to the bot.')
    attachment = json.loads(row['attachment_json'])
    max_bytes = 20 * 1024 * 1024
    if (attachment.get('size') or 0) > max_bytes:
        raise HTTPException(413, 'This attachment exceeds the 20 MB viewing limit. Ask the member to send a smaller file.')
    try:
        remote = await telegram_bot.bot.get_file(attachment['file_id'], connect_timeout=5, read_timeout=20)
        if (remote.file_size or 0) > max_bytes:
            raise HTTPException(413, 'This attachment exceeds the 20 MB viewing limit.')
        content = await remote.download_as_bytearray(connect_timeout=5, read_timeout=30)
    except TelegramError:
        raise HTTPException(502, 'Attachment unavailable from Telegram. Try again or ask the member to resend it.') from None
    if len(content) > max_bytes:
        raise HTTPException(413, 'This attachment exceeds the 20 MB viewing limit.')
    mime = attachment.get('mime_type')
    if attachment['kind'] == 'photo':
        mime = 'image/jpeg'
    safe_types = {'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'video/mp4', 'audio/mpeg', 'audio/ogg', 'audio/mp4', 'audio/wav'}
    return Response(bytes(content), media_type=mime if mime in safe_types else 'application/octet-stream',
                    headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                             'Content-Disposition': 'attachment', 'Content-Security-Policy': "default-src 'none'; sandbox"})


class ReadMessages(BaseModel):
    through_id: int = Field(gt=0)


@api.post('/api/admin/members/{member_id}/messages/read')
async def read_conversation(member_id: int, req: ReadMessages, x_telegram_init_data: str = Header(default='')):
    require_admin(x_telegram_init_data)
    with db() as con:
        con.execute("UPDATE member_messages SET read_at=? WHERE user_id=? AND id<=? AND direction='incoming' AND read_at IS NULL",
                    (now_iso(), member_id, req.through_id))
    return {'ok': True}



# Never cache authenticated member and withdrawal responses.
@api.middleware('http')
async def private_response_no_cache(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    return response


# Member-owned social pages. Wallet and Telegram identifiers are never exposed.
class SocialProfileInput(BaseModel):
    model_config = {'extra': 'forbid'}
    display_name: str = Field(min_length=1, max_length=60)
    bio: str = Field(default='', max_length=1000)
    interests: str = Field(default='', max_length=200)
    theme: Literal['pink', 'violet', 'ocean', 'midnight'] = 'pink'
    photo: str = Field(default='', max_length=410000)
    published: bool = False

    @field_validator('display_name')
    @classmethod
    def profile_name(cls, value):
        if not value.strip(): raise ValueError('Enter your display name.')
        return value.strip()

    @field_validator('photo')
    @classmethod
    def profile_photo(cls, value):
        if not value: return value
        prefix = 'data:image/jpeg;base64,'
        if not value.startswith(prefix): raise ValueError('Upload a JPEG profile photo.')
        try: data = base64.b64decode(value[len(prefix):], validate=True)
        except (ValueError, binascii.Error): raise ValueError('Invalid photo.')
        if len(data)>300000 or not data.startswith(b'\xff\xd8\xff') or not data.endswith(b'\xff\xd9'):
            raise ValueError('Invalid photo or photo is too large.')
        return value


def social_view(row):
    return {k: row[k] for k in ('user_id','display_name','bio','interests','theme','photo','published')}


@api.get('/api/profiles/me')
async def own_profile(x_telegram_init_data: str = Header(default='')):
    user = get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        row = con.execute('SELECT * FROM social_profiles WHERE user_id=?',(user['id'],)).fetchone()
    return social_view(row) if row else {'user_id':user['id'],'display_name':user['first_name'] or 'New member','bio':'','interests':'','theme':'pink','photo':'','published':False}


@api.put('/api/profiles/me')
async def save_profile(req: SocialProfileInput, x_telegram_init_data: str = Header(default='')):
    user = get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute("""INSERT INTO social_profiles(user_id,display_name,bio,interests,theme,photo,published,updated_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            display_name=excluded.display_name,bio=excluded.bio,interests=excluded.interests,
            theme=excluded.theme,photo=excluded.photo,published=excluded.published,updated_at=excluded.updated_at""",
            (user['id'],req.display_name,req.bio,req.interests,req.theme,req.photo,int(req.published),now_iso()))
    return {'ok':True}


@api.get('/api/profiles')
async def browse_profiles(page: int = Query(default=1,ge=1,le=1000000),q:str=Query(default='',max_length=60),x_telegram_init_data: str = Header(default='')):
    verify_init_data(x_telegram_init_data)
    with db() as con:
        where='WHERE published=1 AND instr(lower(display_name),lower(?))>0'
        rows=con.execute('SELECT * FROM social_profiles '+where+' ORDER BY updated_at DESC,user_id LIMIT 12 OFFSET ?',(q.strip(),(page-1)*12)).fetchall()
        total=con.execute('SELECT COUNT(*) FROM social_profiles '+where,(q.strip(),)).fetchone()[0]
    return {'profiles':[social_view(r) for r in rows],'total':total,'page':page}


@api.get('/api/profiles/{member_id}')
async def view_profile(member_id: int,x_telegram_init_data: str = Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        row=con.execute('SELECT * FROM social_profiles WHERE user_id=? AND (published=1 OR user_id=?)',(member_id,user['id'])).fetchone()
    if not row: raise HTTPException(404,'This profile is not available.')
    return social_view(row)


# Social feed upgrades are additive; existing text posts and likes remain valid.
def valid_social_image(value):
    if not value:
        return ''
    prefix = 'data:image/jpeg;base64,'
    if not value.startswith(prefix):
        raise ValueError('Choose a JPEG photo.')
    try:
        data = base64.b64decode(value[len(prefix):], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('Invalid photo.')
    if len(data) > 300000 or not data.startswith(b'\xff\xd8\xff') or not data.endswith(b'\xff\xd9'):
        raise ValueError('Photo is invalid or too large.')
    return value


Reaction = Literal['like', 'love', 'laugh', 'wow', 'sad', 'support']


class TextOrPhoto(BaseModel):
    model_config = {'extra':'forbid'}
    body: str = Field(default='', max_length=2000)
    image: str = Field(default='', max_length=410000)

    @field_validator('image')
    @classmethod
    def photo(cls, value):
        return valid_social_image(value)

    @model_validator(mode='after')
    def nonblank(self):
        self.body = self.body.strip()
        if not self.body and not self.image:
            raise ValueError('Write something or add a photo.')
        return self


class ProfilePostInput(TextOrPhoto):
    pass


class PostEditInput(BaseModel):
    model_config = {'extra':'forbid'}
    body: str = Field(max_length=2000)


class ProfileLikeInput(BaseModel):
    liked: bool
    model_config = {'extra':'forbid'}


class ReactionInput(BaseModel):
    model_config = {'extra':'forbid'}
    reaction: Reaction | None


class SavedInput(BaseModel):
    model_config = {'extra':'forbid'}
    saved: bool


def require_visible_profile(con,owner,viewer):
    if owner==viewer:
        return
    if not con.execute("""SELECT 1 FROM social_profiles s JOIN users u ON u.id=s.user_id
        WHERE s.user_id=? AND s.published=1
        AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)""",(owner,)).fetchone():
        raise HTTPException(404,'This page is private or unavailable.')


def post_view(con, row, viewer_id):
    result = dict(row)
    counts = con.execute("""SELECT l.reaction,COUNT(*) AS n FROM profile_likes l
        JOIN users u ON u.id=l.user_id WHERE l.post_id=?
        AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)
        GROUP BY l.reaction""", (row['id'],)).fetchall()
    reactions = {r['reaction']:r['n'] for r in counts}
    mine = con.execute('SELECT reaction FROM profile_likes WHERE post_id=? AND user_id=?',(row['id'],viewer_id)).fetchone()
    result.update(reactions=reactions, likes=sum(reactions.values()), liked=bool(mine),
        reaction=mine['reaction'] if mine else None,
        saved=bool(con.execute('SELECT 1 FROM saved_posts WHERE post_id=? AND user_id=?',(row['id'],viewer_id)).fetchone()),
        comment_count=con.execute("""SELECT COUNT(*) FROM post_comments c JOIN users u ON u.id=c.user_id
            WHERE c.post_id=? AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)""",(row['id'],)).fetchone()[0])
    return result


@api.get('/api/profiles/{member_id}/posts')
async def profile_posts(member_id:int,page:int=Query(default=1,ge=1,le=1000000),x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        require_visible_profile(con,member_id,user['id'])
        rows=con.execute('SELECT * FROM profile_posts WHERE user_id=? ORDER BY id DESC LIMIT 20 OFFSET ?', (member_id,(page-1)*20)).fetchall()
        total=con.execute('SELECT COUNT(*) FROM profile_posts WHERE user_id=?',(member_id,)).fetchone()[0]
        posts=[post_view(con,r,user['id']) for r in rows]
    return {'posts':posts,'total':total,'page':page}


@api.post('/api/profiles/me/posts')
async def publish_profile_post(req:ProfilePostInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        cur=con.execute('INSERT INTO profile_posts(user_id,body,image,created_at) VALUES(?,?,?,?)',(user['id'],req.body,req.image,now_iso()))
    return {'ok':True,'id':cur.lastrowid}


@api.patch('/api/profile-posts/{post_id}')
async def edit_profile_post(post_id:int,req:PostEditInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute('SELECT * FROM profile_posts WHERE id=? AND user_id=?',(post_id,user['id'])).fetchone()
        if not row:raise HTTPException(404,'Post not found.')
        body=req.body.strip()
        if not body and not row['image']:raise HTTPException(422,'Write something first.')
        con.execute('UPDATE profile_posts SET body=?,edited_at=? WHERE id=?',(body,now_iso(),post_id))
    return {'ok':True}


@api.delete('/api/profile-posts/{post_id}')
async def delete_profile_post(post_id:int,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        if not con.execute('SELECT 1 FROM profile_posts WHERE id=? AND user_id=?',(post_id,user['id'])).fetchone():raise HTTPException(404,'Post not found.')
        con.execute('DELETE FROM post_comments WHERE post_id=?',(post_id,))
        con.execute('DELETE FROM profile_likes WHERE post_id=?',(post_id,))
        con.execute('DELETE FROM saved_posts WHERE post_id=?',(post_id,))
        con.execute('DELETE FROM post_activity WHERE post_id=?',(post_id,))
        con.execute('DELETE FROM profile_posts WHERE id=?',(post_id,))
    return {'ok':True}


def set_post_reaction(con, post_id, uid, reaction):
    post=visible_comment_post(con,post_id,uid)
    if reaction is None:
        con.execute('DELETE FROM profile_likes WHERE post_id=? AND user_id=?',(post_id,uid))
    else:
        exists=con.execute('SELECT 1 FROM profile_likes WHERE post_id=? AND user_id=?',(post_id,uid)).fetchone()
        con.execute("""INSERT INTO profile_likes(post_id,user_id,reaction) VALUES(?,?,?)
            ON CONFLICT(post_id,user_id) DO UPDATE SET reaction=excluded.reaction""",(post_id,uid,reaction))
        if not exists:
            queue_phone_alert(con,f'like:{post_id}:{uid}',post['user_id'],uid,'like',
                'TMG CLUB: Someone reacted to your post. Open your profile to see it.',post_id)
    row=con.execute('SELECT * FROM profile_posts WHERE id=?',(post_id,)).fetchone()
    view=post_view(con,row,uid)
    return {key:view[key] for key in ('likes','liked','reaction','reactions')}


@api.put('/api/profile-posts/{post_id}/like')
async def like_profile_post(post_id:int,req:ProfileLikeInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        result=set_post_reaction(con,post_id,user['id'],'like' if req.liked else None)
    return {'ok':True,**result}


@api.put('/api/profile-posts/{post_id}/reaction')
async def react_to_post(post_id:int,req:ReactionInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        result=set_post_reaction(con,post_id,user['id'],req.reaction)
    return {'ok':True,**result}


@api.put('/api/profile-posts/{post_id}/save')
async def save_post(post_id:int,req:SavedInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        if req.saved:
            visible_comment_post(con,post_id,user['id'])
            con.execute('INSERT OR IGNORE INTO saved_posts(user_id,post_id,saved_at) VALUES(?,?,?)',(user['id'],post_id,now_iso()))
        else:
            con.execute('DELETE FROM saved_posts WHERE user_id=? AND post_id=?',(user['id'],post_id))
    return {'ok':True,'saved':req.saved}


class GroupCreate(BaseModel):
    name: str = Field(min_length=1,max_length=60)
    @field_validator('name')
    @classmethod
    def clean(cls,v):
        if not v.strip():raise ValueError('Enter a group name.')
        return v.strip()

class GroupCreateWithMembers(GroupCreate):
    member_ids: list[int] = Field(default_factory=list,max_length=99)

class GroupInvite(BaseModel):
    member_id:int=Field(gt=0)

class GroupMessage(TextOrPhoto):
    request_id: uuid.UUID


def group_access(con,gid,uid,owner=False):
    row=con.execute("SELECT g.* FROM chat_groups g JOIN chat_members m ON m.group_id=g.id WHERE g.id=? AND m.user_id=? AND m.status='active'",(gid,uid)).fetchone()
    if not row:raise HTTPException(404,'Group not available.')
    if owner and row['owner_id']!=uid:raise HTTPException(403,'Only the group creator can invite members.')
    return row


@api.get('/api/groups')
async def list_groups(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute("SELECT g.*,m.status,(SELECT COUNT(*) FROM chat_members a WHERE a.group_id=g.id AND a.status='active') AS member_count FROM chat_groups g JOIN chat_members m ON m.group_id=g.id WHERE m.user_id=? ORDER BY g.id DESC",(u['id'],)).fetchall()
    return {'groups':[dict(r) for r in rows]}


@api.post('/api/groups')
async def create_group(req:GroupCreateWithMembers,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if c.execute('SELECT COUNT(*) FROM chat_groups WHERE owner_id=?',(u['id'],)).fetchone()[0]>=20:raise HTTPException(409,'You can create up to 20 groups.')
        gid=c.execute('INSERT INTO chat_groups(name,owner_id,created_at) VALUES(?,?,?)',(req.name,u['id'],now_iso())).lastrowid
        c.execute("INSERT INTO chat_members VALUES(?,?,'active')",(gid,u['id']))
        for member_id in set(req.member_ids)-{u['id']}:
            if not c.execute('SELECT 1 FROM social_profiles WHERE user_id=? AND published=1',(member_id,)).fetchone():raise HTTPException(404,'Choose members with published profiles.')
            c.execute("INSERT INTO chat_members VALUES(?,?,'invited')",(gid,member_id))
            queue_phone_alert(c,'invite:'+str(uuid.uuid4()),member_id,u['id'],'invite','TMG CLUB: You have a new group invitation. Open Alerts to respond.',gid)
    return {'id':gid}


@api.patch('/api/groups/{gid}')
async def rename_group(gid:int,req:GroupCreate,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        group=group_access(c,gid,u['id'])
        if group['owner_id']!=u['id']:raise HTTPException(403,'Only the group creator can rename this chat.')
        c.execute('UPDATE chat_groups SET name=? WHERE id=?',(req.name,gid))
    return {'ok':True,'id':gid,'name':req.name}


@api.post('/api/groups/{gid}/invite')
async def invite_group(gid:int,req:GroupInvite,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');group_access(c,gid,u['id'],True)
        if c.execute('SELECT COUNT(*) FROM chat_members WHERE group_id=?',(gid,)).fetchone()[0]>=100:raise HTTPException(409,'Group limit reached (100 members and invitations).')
        if not c.execute('SELECT 1 FROM social_profiles WHERE user_id=? AND published=1',(req.member_id,)).fetchone():raise HTTPException(404,'Choose a member with a published profile.')
        added=c.execute("INSERT OR IGNORE INTO chat_members VALUES(?,?,'invited')",(gid,req.member_id))
        if added.rowcount:
            queue_phone_alert(c,'invite:'+str(uuid.uuid4()),req.member_id,u['id'],'invite','TMG CLUB: You have a new group invitation. Open Alerts to respond.',gid)
    return {'ok':True}


@api.post('/api/groups/{gid}/join')
async def join_group(gid:int,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        result=c.execute("UPDATE chat_members SET status='active' WHERE group_id=? AND user_id=?",(gid,u['id']))
        if result.rowcount!=1:raise HTTPException(404,'Invitation not found.')
    return {'ok':True}


@api.delete('/api/groups/{gid}/membership')
async def leave_group(gid:int,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        group=c.execute('SELECT * FROM chat_groups WHERE id=?',(gid,)).fetchone()
        if group and group['owner_id']==u['id']:
            raise HTTPException(409,'The creator must delete the group instead of leaving.')
        c.execute('DELETE FROM chat_members WHERE group_id=? AND user_id=?',(gid,u['id']))
    return {'ok':True}


@api.delete('/api/groups/{gid}')
async def delete_group(gid:int,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');group_access(c,gid,u['id'],True)
        for table in ['chat_messages','chat_members']:c.execute('DELETE FROM '+table+' WHERE group_id=?',(gid,))
        c.execute('DELETE FROM chat_groups WHERE id=?',(gid,))
    return {'ok':True}


@api.get('/api/groups/{gid}/messages')
async def group_messages(gid:int,before:int=Query(default=0,ge=0),x_telegram_init_data:str=Header(default=''),images_after:int=Query(default=0,ge=0,le=9223372036854775807)):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        group_access(c,gid,u['id'])
        rows=c.execute("SELECT m.id,m.user_id,m.body,CASE WHEN m.id>? THEN m.image END AS image,m.created_at,COALESCE(p.display_name,u.first_name,'Member') AS name FROM chat_messages m JOIN users u ON u.id=m.user_id LEFT JOIN social_profiles p ON p.user_id=m.user_id WHERE m.group_id=? AND (?=0 OR m.id<?) ORDER BY m.id DESC LIMIT 50",(images_after,gid,before,before)).fetchall()
    return {'messages':[dict(r) for r in reversed(rows)]}


@api.post('/api/groups/{gid}/messages')
async def send_group_message(gid:int,req:GroupMessage,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');group_access(c,gid,u['id'])
        old=c.execute('SELECT * FROM chat_messages WHERE user_id=? AND request_id=?',(u['id'],str(req.request_id))).fetchone()
        if old:
            if old['group_id']!=gid or old['body']!=req.body or old['image']!=req.image:raise HTTPException(409,'Message reference already used.')
            return {'ok':True,'id':old['id']}
        mid=c.execute('INSERT INTO chat_messages(group_id,user_id,body,image,request_id,created_at) VALUES(?,?,?,?,?,?)',(gid,u['id'],req.body,req.image,str(req.request_id),now_iso())).lastrowid
        for member in c.execute("SELECT user_id FROM chat_members WHERE group_id=? AND status='active'",(gid,)).fetchall():
            queue_phone_alert(c,'group:'+str(mid),member['user_id'],u['id'],'group','TMG CLUB: You have a new group message. Open Chats to read it.',gid)
    return {'ok':True,'id':mid}



class MemberModeration(BaseModel):
    action: Literal['remove','restore']
    reason: str = Field(min_length=1,max_length=500)
    @field_validator('reason')
    @classmethod
    def clean(cls,v):
        if not v.strip():raise ValueError('Enter a reason.')
        return v.strip()


@api.post('/api/admin/members/{member_id}/access')
async def moderate_member(member_id:int,req:MemberModeration,x_telegram_init_data:str=Header(default='')):
    actor=require_admin(x_telegram_init_data)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        target=c.execute('SELECT telegram_id FROM users WHERE id=?',(member_id,)).fetchone()
        if not target:raise HTTPException(404,'Member not found.')
        if is_admin(target['telegram_id']):raise HTTPException(403,'Admin accounts cannot be removed here.')
        if req.action=='remove':
            c.execute('INSERT INTO removed_members VALUES(?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET removed_by=excluded.removed_by,reason=excluded.reason,removed_at=excluded.removed_at',(target['telegram_id'],actor['id'],req.reason,now_iso()))
            c.execute('UPDATE social_profiles SET published=0 WHERE user_id=?',(member_id,))
            c.execute('DELETE FROM chat_members WHERE user_id=?',(member_id,))
        else:
            c.execute('DELETE FROM removed_members WHERE telegram_id=?',(target['telegram_id'],))
            # Restore ownership access for groups still owned by this member.
            c.execute("INSERT OR IGNORE INTO chat_members(group_id,user_id,status) SELECT id,owner_id,'active' FROM chat_groups WHERE owner_id=?",(member_id,))
        c.execute('INSERT INTO moderation_events(telegram_id,actor_id,action,reason,created_at) VALUES(?,?,?,?,?)',(target['telegram_id'],actor['id'],req.action,req.reason,now_iso()))
    return {'ok':True,'removed':req.action=='remove'}



class ChatReadInput(BaseModel):
    through_id:int=Field(ge=0)

@api.post('/api/groups/{gid}/read')
async def mark_chat_read(gid:int,req:ChatReadInput,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');group_access(c,gid,u['id'])
        latest=c.execute('SELECT COALESCE(MAX(id),0) FROM chat_messages WHERE group_id=?',(gid,)).fetchone()[0]
        cursor=min(req.through_id,latest)
        c.execute('INSERT INTO chat_read_state VALUES(?,?,?) ON CONFLICT(group_id,user_id) DO UPDATE SET last_id=MAX(last_id,excluded.last_id)',(gid,u['id'],cursor))
    return {'ok':True}

@api.get('/api/alerts')
async def social_alerts(x_telegram_init_data:str=Header(default='')):
    tg=verify_init_data(x_telegram_init_data);u=get_or_create_user(tg)
    with db() as c:
        rows=c.execute("SELECT g.id,g.name,m.status,(SELECT COUNT(*) FROM chat_messages x WHERE x.group_id=g.id AND x.user_id!=? AND x.id>COALESCE(r.last_id,0)) AS unread FROM chat_groups g JOIN chat_members m ON m.group_id=g.id LEFT JOIN chat_read_state r ON r.group_id=g.id AND r.user_id=m.user_id WHERE m.user_id=? ORDER BY g.id DESC",(u['id'],u['id'])).fetchall()
        alerts=[{'kind':'invite' if r['status']=='invited' else 'group','group_id':r['id'],'title':r['name'],'count':1 if r['status']=='invited' else r['unread']} for r in rows if r['status']=='invited' or r['unread']]
        if is_admin(tg['id']):
            unread=c.execute("SELECT COUNT(*) FROM member_messages WHERE direction='incoming' AND read_at IS NULL").fetchone()[0]
            if unread:alerts.append({'kind':'admin','title':'Member inbox','count':unread})
        friends=c.execute("SELECT COUNT(*) FROM friendships f JOIN users u ON u.id=f.requester WHERE f.recipient=? AND f.status='pending' AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)",(u['id'],)).fetchone()[0]
        if friends:alerts.append({'kind':'friend','title':'Friend requests','count':friends})
        direct=c.execute('SELECT COUNT(*) FROM direct_messages WHERE recipient_id=? AND read_at IS NULL',(u['id'],)).fetchone()[0]
        if direct:alerts.append({'kind':'direct','title':'Direct messages','count':direct})
        activity=c.execute("""SELECT COUNT(*) FROM post_activity a JOIN users u ON u.id=a.actor_id
            JOIN profile_posts p ON p.id=a.post_id AND p.user_id=a.user_id
            WHERE a.user_id=? AND a.read_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)""",(u['id'],)).fetchone()[0]
        if activity:alerts.append({'kind':'post','title':'Post activity','count':activity})
    return {'alerts':alerts,'total':sum(a['count'] for a in alerts)}


@api.get('/api/post-activity')
async def list_post_activity(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute("""SELECT a.kind,a.post_id,a.created_at,a.read_at,
            COALESCE(s.display_name,v.first_name,'Member') AS name
            FROM post_activity a JOIN users v ON v.id=a.actor_id
            JOIN profile_posts p ON p.id=a.post_id AND p.user_id=a.user_id
            LEFT JOIN social_profiles s ON s.user_id=a.actor_id
            WHERE a.user_id=? AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=v.telegram_id)
            ORDER BY a.created_at DESC,a.event_key DESC LIMIT 50""",(u['id'],)).fetchall()
    return {'activity':[dict(r) for r in rows]}


@api.post('/api/post-activity/read')
async def read_post_activity(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('UPDATE post_activity SET read_at=? WHERE user_id=? AND read_at IS NULL',(now_iso(),u['id']))
    return {'ok':True}


@api.get('/api/feed')
async def social_feed(page:int=Query(default=1,ge=1,le=1000000),mode:Literal['community','friends','saved']='community',x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    uid=user['id']
    with db() as c:
        sql="""SELECT p.*, COALESCE(s.display_name,u.first_name,'Member') AS display_name,
            COALESCE(s.photo,'') AS photo, COALESCE(s.published,0) AS published
            FROM profile_posts p JOIN users u ON u.id=p.user_id
            LEFT JOIN social_profiles s ON s.user_id=p.user_id
            WHERE (s.published=1 OR p.user_id=?)
            AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)"""
        params=[uid]
        if mode=='friends':
            sql+=" AND (p.user_id=? OR EXISTS(SELECT 1 FROM friendships f WHERE f.status='accepted' AND ((f.requester=? AND f.recipient=p.user_id) OR (f.recipient=? AND f.requester=p.user_id))))"
            params.extend([uid,uid,uid])
        elif mode=='saved':
            sql+=" AND EXISTS(SELECT 1 FROM saved_posts b WHERE b.user_id=? AND b.post_id=p.id)"
            params.append(uid)
        rows=c.execute(sql+' ORDER BY p.id DESC LIMIT 21 OFFSET ?',(*params,(page-1)*20)).fetchall()
        posts=[post_view(c,r,uid) for r in rows[:20]]
    return {'posts':posts,'page':page,'has_more':len(rows)>20}


class StoryInput(BaseModel):
    model_config = {'extra':'forbid'}
    caption: str = Field(default='',max_length=300)
    image: str = Field(default='',max_length=410000)
    @field_validator('image')
    @classmethod
    def photo(cls,value):
        return valid_social_image(value)
    @model_validator(mode='after')
    def nonblank(self):
        self.caption=self.caption.strip()
        if not self.caption and not self.image:
            raise ValueError('Write a story or add a photo.')
        return self


@api.get('/api/stories')
async def list_stories(page:int=Query(default=1,ge=1,le=1000000),x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute("""SELECT st.*,COALESCE(s.display_name,u.first_name,'Member') AS display_name,
            COALESCE(s.photo,'') AS photo FROM member_stories st JOIN users u ON u.id=st.user_id
            LEFT JOIN social_profiles s ON s.user_id=st.user_id
            WHERE st.expires_at>? AND (s.published=1 OR st.user_id=?)
            AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)
            ORDER BY st.id DESC LIMIT 13 OFFSET ?""",(time.time(),user['id'],(page-1)*12)).fetchall()
    return {'stories':[dict(r) for r in rows[:12]],'has_more':len(rows)>12}


@api.post('/api/stories')
async def create_story(req:StoryInput,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('DELETE FROM member_stories WHERE expires_at<=?',(time.time(),))
        count=c.execute('SELECT COUNT(*) FROM member_stories WHERE user_id=?',(user['id'],)).fetchone()[0]
        if count>=10:raise HTTPException(429,'You can have up to 10 active stories.')
        sid=c.execute('INSERT INTO member_stories(user_id,caption,image,created_at,expires_at) VALUES(?,?,?,?,?)',
            (user['id'],req.caption,req.image,now_iso(),time.time()+86400)).lastrowid
    return {'ok':True,'id':sid}


@api.delete('/api/stories/{story_id}')
async def delete_story(story_id:int,x_telegram_init_data:str=Header(default='')):
    user=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        result=c.execute('DELETE FROM member_stories WHERE id=? AND user_id=?',(story_id,user['id']))
        if not result.rowcount:raise HTTPException(404,'Story not found.')
    return {'ok':True}


@api.get('/api/direct')
async def direct_inbox(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute("SELECT d.id,d.body,d.created_at,CASE WHEN d.sender_id=? THEN d.recipient_id ELSE d.sender_id END AS peer_id FROM direct_messages d WHERE d.id IN (SELECT MAX(id) FROM direct_messages WHERE sender_id=? OR recipient_id=? GROUP BY CASE WHEN sender_id=? THEN recipient_id ELSE sender_id END) ORDER BY d.id DESC LIMIT 100",(u['id'],u['id'],u['id'],u['id'])).fetchall()
        result=[]
        for r in rows:
            peer=c.execute("SELECT COALESCE(p.display_name,u.first_name,'Member') AS name FROM users u LEFT JOIN social_profiles p ON p.user_id=u.id WHERE u.id=?",(r['peer_id'],)).fetchone()
            unread=c.execute('SELECT COUNT(*) FROM direct_messages WHERE sender_id=? AND recipient_id=? AND read_at IS NULL',(r['peer_id'],u['id'])).fetchone()[0]
            result.append({'peer_id':r['peer_id'],'name':peer['name'] if peer else 'Member','body':r['body'] or '📷 Photo','created_at':r['created_at'],'unread':unread})
    return {'threads':result}

@api.get('/api/direct/{peer_id}')
async def direct_history(peer_id:int,before:int=Query(default=0,ge=0),x_telegram_init_data:str=Header(default=''),images_after:int=Query(default=0,ge=0,le=9223372036854775807)):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute('SELECT id,sender_id,body,CASE WHEN id>? THEN image END AS image,created_at,read_at FROM direct_messages WHERE ((sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)) AND (?=0 OR id<?) ORDER BY id DESC LIMIT 50',(images_after,u['id'],peer_id,peer_id,u['id'],before,before)).fetchall()
    return {'messages':[dict(r) for r in reversed(rows)]}

@api.post('/api/direct/{peer_id}')
async def direct_send(peer_id:int,req:GroupMessage,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    if peer_id==u['id']:raise HTTPException(422,'Choose another member.')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        peer=c.execute('SELECT telegram_id FROM users WHERE id=?',(peer_id,)).fetchone()
        if not peer or c.execute('SELECT 1 FROM removed_members WHERE telegram_id=?',(peer['telegram_id'],)).fetchone():raise HTTPException(404,'Member unavailable.')
        known=c.execute('SELECT 1 FROM direct_messages WHERE sender_id=? AND recipient_id=?',(peer_id,u['id'])).fetchone()
        if not known and not c.execute('SELECT 1 FROM social_profiles WHERE user_id=? AND published=1',(peer_id,)).fetchone():raise HTTPException(404,'Choose a published member profile.')
        old=c.execute('SELECT * FROM direct_messages WHERE sender_id=? AND request_id=?',(u['id'],str(req.request_id))).fetchone()
        if old:
            if old['recipient_id']!=peer_id or old['body']!=req.body or old['image']!=req.image:raise HTTPException(409,'Message reference already used.')
            return {'ok':True}
        mid=c.execute('INSERT INTO direct_messages(sender_id,recipient_id,body,image,request_id,created_at) VALUES(?,?,?,?,?,?)',(u['id'],peer_id,req.body,req.image,str(req.request_id),now_iso())).lastrowid
        queue_phone_alert(c,'direct:'+str(mid),peer_id,u['id'],'direct','TMG CLUB: You have a new private message. Open Chats to read it.',mid)
    return {'ok':True}

@api.post('/api/direct/{peer_id}/read')
async def direct_read(peer_id:int,req:ChatReadInput,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:c.execute('UPDATE direct_messages SET read_at=? WHERE sender_id=? AND recipient_id=? AND id<=? AND read_at IS NULL',(now_iso(),peer_id,u['id'],req.through_id))
    return {'ok':True}



class PhoneAlertPreference(BaseModel):
    enabled: bool

@api.get('/api/notifications/preferences')
async def phone_alert_preferences(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        pref=c.execute('SELECT enabled FROM notification_preferences WHERE user_id=?',(u['id'],)).fetchone()
    return {'enabled':bool(pref['enabled']) if pref else True}

@api.put('/api/notifications/preferences')
async def set_phone_alert_preferences(req:PhoneAlertPreference,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('INSERT INTO notification_preferences VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled',(u['id'],int(req.enabled)))
        if not req.enabled:c.execute("UPDATE phone_notifications SET status='skipped' WHERE user_id=? AND status='pending'",(u['id'],))
    return {'enabled':req.enabled}




@api.get('/api/invite-link')
async def member_invite_link(x_telegram_init_data:str=Header(default='')):
    verify_init_data(x_telegram_init_data)
    return {'url':'https://t.me/'+telegram_bot.bot.username+'?start=invite'}

@api.get('/api/friends')
async def friends_list(x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        rows=c.execute("SELECT f.*,CASE WHEN requester=? THEN recipient ELSE requester END AS peer_id,COALESCE(p.display_name,v.first_name,'Member') AS name FROM friendships f JOIN users v ON v.id=CASE WHEN requester=? THEN recipient ELSE requester END LEFT JOIN social_profiles p ON p.user_id=v.id WHERE (requester=? OR recipient=?) AND f.status IN ('pending','accepted') AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=v.telegram_id) ORDER BY f.id DESC",(u['id'],u['id'],u['id'],u['id'])).fetchall()
    return {'friends':[dict(r) for r in rows]}

@api.post('/api/friends/{peer_id}')
async def request_friend(peer_id:int,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    if peer_id==u['id']:raise HTTPException(422,'Choose another member.')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        peer=c.execute('SELECT u.id FROM users u JOIN social_profiles p ON p.user_id=u.id WHERE u.id=? AND p.published=1 AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=u.telegram_id)',(peer_id,)).fetchone()
        if not peer:raise HTTPException(404,'Member unavailable.')
        lo,hi=sorted([u['id'],peer_id])
        old=c.execute('SELECT * FROM friendships WHERE low_id=? AND high_id=?',(lo,hi)).fetchone()
        if old and old['status'] in ('pending','accepted'):return {'status':old['status']}
        if old and (datetime.now(timezone.utc)-datetime.fromisoformat(old['updated_at'])).total_seconds()<86400:raise HTTPException(429,'Please wait a day before sending another request.')
        if c.execute("SELECT COUNT(*) FROM friendships WHERE requester=? AND status='pending'",(u['id'],)).fetchone()[0]>=50:raise HTTPException(429,'You have 50 pending requests. Cancel some before adding more.')
        c.execute("INSERT INTO friendships(requester,recipient,low_id,high_id,status,updated_at) VALUES(?,?,?,?,'pending',?) ON CONFLICT(low_id,high_id) DO UPDATE SET requester=excluded.requester,recipient=excluded.recipient,status='pending',updated_at=excluded.updated_at",(u['id'],peer_id,lo,hi,now_iso()))
        queue_phone_alert(c,'friend:'+str(uuid.uuid4()),peer_id,u['id'],'friend','TMG CLUB: You have a new friend request. Open People to respond.')
    return {'status':'pending'}

class FriendAction(BaseModel):
    action:Literal['accept','decline','cancel','remove']

@api.post('/api/friend-requests/{request_id}')
async def respond_friend(request_id:int,req:FriendAction,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT * FROM friendships WHERE id=?',(request_id,)).fetchone()
        if not row or u['id'] not in (row['requester'],row['recipient']):raise HTTPException(404,'Request unavailable.')
        other=row['recipient'] if u['id']==row['requester'] else row['requester']
        if c.execute('SELECT 1 FROM removed_members r JOIN users v ON v.telegram_id=r.telegram_id WHERE v.id=?',(other,)).fetchone():raise HTTPException(404,'Member unavailable.')
        if req.action in ('accept','decline') and (u['id']!=row['recipient'] or row['status']!='pending'):raise HTTPException(409,'Only the recipient can respond to a pending request.')
        if req.action=='cancel' and (u['id']!=row['requester'] or row['status']!='pending'):raise HTTPException(409,'Only the sender can cancel a pending request.')
        if req.action=='remove' and row['status']!='accepted':raise HTTPException(409,'This member is not on your friends list.')
        status='accepted' if req.action=='accept' else 'closed'
        c.execute('UPDATE friendships SET status=?,updated_at=? WHERE id=?',(status,now_iso(),request_id))
        if req.action=='accept':queue_phone_alert(c,'friend-accepted:'+str(uuid.uuid4()),other,u['id'],'friend','TMG CLUB: Your friend request was accepted. Open People to see your friends.')
    return {'status':status}



class MemberPhoneInput(BaseModel):
    phone:str=Field(min_length=7,max_length=40)
    @field_validator('phone')
    @classmethod
    def normalize(cls,v):
        v=re.sub(r'[\s().-]','',v)
        if re.fullmatch(r'[2-9][0-9]{9}', v):
            v = '+1' + v
        elif v.startswith('00'):
            v = '+' + v[2:]
        elif not v.startswith('+'):
            v = '+' + v
        if not re.fullmatch(r'\+[1-9][0-9]{6,14}', v):
            raise ValueError('Enter a valid phone number including the country code. The + is optional.')
        return v

@api.put('/api/me/phone')
async def save_member_phone(req:MemberPhoneInput,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data,require_phone=False))
    with db() as c:
        c.execute('INSERT INTO member_private_phones VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET phone=excluded.phone,updated_at=excluded.updated_at',(u['id'],req.phone,now_iso()))
    return {'ok':True}



def visible_comment_post(c,post_id,uid):
    post=c.execute('SELECT user_id FROM profile_posts WHERE id=?',(post_id,)).fetchone()
    if not post:raise HTTPException(404,'Post not found.')
    require_visible_profile(c,post['user_id'],uid)
    return post

@api.get('/api/posts/{post_id}/comments')
async def list_comments(post_id:int,page:int=Query(default=1,ge=1),x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        post=visible_comment_post(c,post_id,u['id'])
        rows=c.execute("SELECT m.id,m.user_id,m.body,m.created_at,COALESCE(p.display_name,v.first_name,'Member') AS name FROM post_comments m JOIN users v ON v.id=m.user_id LEFT JOIN social_profiles p ON p.user_id=v.id WHERE m.post_id=? AND NOT EXISTS(SELECT 1 FROM removed_members r WHERE r.telegram_id=v.telegram_id) ORDER BY m.id DESC LIMIT 21 OFFSET ?",(post_id,(page-1)*20)).fetchall()
    return {'comments':[{**dict(r),'can_delete':r['user_id']==u['id'] or post['user_id']==u['id']} for r in rows[:20]],'has_more':len(rows)>20}

@api.post('/api/posts/{post_id}/comments')
async def add_comment(post_id:int,req:GroupMessage,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');post=visible_comment_post(c,post_id,u['id'])
        old=c.execute('SELECT * FROM post_comments WHERE user_id=? AND request_id=?',(u['id'],str(req.request_id))).fetchone()
        if old:
            if old['post_id']!=post_id or old['body']!=req.body:raise HTTPException(409,'Comment reference already used.')
            return {'ok':True,'id':old['id']}
        mid=c.execute('INSERT INTO post_comments(post_id,user_id,body,request_id,created_at) VALUES(?,?,?,?,?)',(post_id,u['id'],req.body,str(req.request_id),now_iso())).lastrowid
        queue_phone_alert(c,'comment:'+str(mid),post['user_id'],u['id'],'comment','TMG CLUB: Someone commented on your post. Open your profile to read it.',post_id)
    return {'ok':True,'id':mid}

@api.delete('/api/posts/{post_id}/comments/{comment_id}')
async def delete_comment(post_id:int,comment_id:int,x_telegram_init_data:str=Header(default='')):
    u=get_or_create_user(verify_init_data(x_telegram_init_data))
    with db() as c:
        c.execute('BEGIN IMMEDIATE');post=visible_comment_post(c,post_id,u['id'])
        row=c.execute('SELECT user_id FROM post_comments WHERE id=? AND post_id=?',(comment_id,post_id)).fetchone()
        if not row:raise HTTPException(404,'Comment not found.')
        if u['id'] not in (row['user_id'],post['user_id']):raise HTTPException(403,'Only the author or post owner can delete this comment.')
        c.execute('DELETE FROM post_comments WHERE id=?',(comment_id,))
    return {'ok':True}
