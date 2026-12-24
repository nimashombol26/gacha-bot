import threading
from webapp import app as web_app
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from io import BytesIO
import hashlib
import os
import sqlite3
import random
import logging
import re
import html
import asyncio
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import jdatetime
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo,
    InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo
)
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    InlineQueryHandler,
    ChosenInlineResultHandler,
    ContextTypes,
    filters
)

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("TOKEN")
OWNER_ID = 8352844267

db = sqlite3.connect("gacha.db", check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")

db.executescript("""
CREATE TABLE IF NOT EXISTS characters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    photo TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups_data (
    chat_id INTEGER PRIMARY KEY,
    counter INTEGER DEFAULT 0,
    active_id INTEGER DEFAULT NULL,
    remaining INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS collections (
    chat_id INTEGER,
    user_id INTEGER,
    character_id INTEGER,
    PRIMARY KEY (chat_id, user_id, character_id)
);

CREATE TABLE IF NOT EXISTS spawns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    claimed_by INTEGER DEFAULT NULL
);
CREATE TABLE IF NOT EXISTS players (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL,
    username TEXT
);
""")
db.commit()


# AUTO DATABASE MIGRATION
def migrate_database():
    columns = {
        row[1] for row in db.execute("PRAGMA table_info(characters)").fetchall()
    }

    if "rarity" not in columns:
        db.execute("ALTER TABLE characters ADD COLUMN rarity TEXT DEFAULT 'Common'")
    if "item_type" not in columns:
        db.execute("ALTER TABLE characters ADD COLUMN item_type TEXT DEFAULT 'character'")
    if "media_type" not in columns:
        db.execute("ALTER TABLE characters ADD COLUMN media_type TEXT DEFAULT 'photo'")

    
    if "source_type" not in columns:
        db.execute("ALTER TABLE characters ADD COLUMN source_type TEXT DEFAULT 'GAME'")
    if "source_name" not in columns:
        db.execute("ALTER TABLE characters ADD COLUMN source_name TEXT DEFAULT ''")

    source_groups = {
        "Mobile Legends": [1,2,3,4,5,6,7,8,9,10,11,12,13,14,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,52,53,54,55,56,58,59,60,61],
        "Genshin Impact": [15,16],
        "Honor of Kings": [47,48,49,50,51],
        "Wuthering Waves": [57],
        "Bloodborne": [62,66],
        "Sekiro": [63,64,65],
    }
    for source_name, ids in source_groups.items():
        marks = ",".join("?" for _ in ids)
        db.execute(
            f"UPDATE characters SET source_type='GAME', source_name=? WHERE id IN ({marks}) AND (source_name IS NULL OR source_name='')",
            [source_name, *ids]
        )

    source_fixes = [
        (9, 'Dori', 'GAME', 'Mobile Legends'),
        (69, 'Ichigo', 'ANIME', 'Bleach'),
        (70, 'David & Lucy', 'ANIME', 'Cyberpunk'),
        (71, 'Light Yagami & Misa', 'ANIME', 'Death Note'),
        (72, 'Albert Wesker', 'GAME', 'Resident Evil'),
        (73, 'Natsuki', 'GAME', 'Doki Doki Literature Club'),
        (74, 'Naoya Zenin', 'ANIME', 'Jujutsu Kaisen'),
        (75, 'Toji Zenin', 'ANIME', 'Jujutsu Kaisen'),
    ]

    db.executemany(
        "UPDATE characters SET source_type=?, source_name=? WHERE id=? AND name=?",
        [(kind, source, code, name) for code, name, kind, source in source_fixes]
    )

    db.execute("""
        UPDATE characters
        SET source_type='ANIME', source_name='Bleach'
        WHERE id=67 AND (source_name IS NULL OR source_name='')
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rarity_weights (
            rarity TEXT PRIMARY KEY,
            weight REAL NOT NULL
        )
    """)

    default_weights = [
        ("Common", 49.9),
        ("Uncommon", 25.0),
        ("Rare", 13.0),
        ("Epic", 7.0),
        ("Legendary", 3.5),
        ("Mythical", 1.2),
        ("Secret", 0.3),
        ("Ultra", 0.1),
    ]
    db.executemany(
        "INSERT OR IGNORE INTO rarity_weights (rarity, weight) VALUES (?, ?)",
        default_weights
    )
    db.commit()


migrate_database()


# LIMITED EVENTS DATABASE
db.executescript("""
CREATE TABLE IF NOT EXISTS event_characters (
    character_id INTEGER PRIMARY KEY,
    event_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_sessions (
    chat_id INTEGER PRIMARY KEY,
    event_name TEXT NOT NULL,
    started_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    spawned_count INTEGER DEFAULT 0,
    message_count INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS event_spawns (
    spawn_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    event_name TEXT NOT NULL
);
""")
db.commit()

cols = [r[1] for r in db.execute("PRAGMA table_info(event_spawns)")]
if "session_started_at" not in cols:
    db.execute("ALTER TABLE event_spawns ADD COLUMN session_started_at REAL")
db.commit()


def migrate_collection_tables():
    db.execute("BEGIN IMMEDIATE")
    try:
        collection_info = db.execute("PRAGMA table_info(collections)").fetchall()
        collection_pk = [
            row[1] for row in sorted(collection_info, key=lambda row: row[5]) if row[5]
        ]
        collection_columns = {row[1] for row in collection_info}

        if collection_pk != ["user_id", "character_id"] or "quantity" not in collection_columns:
            quantity_expr = (
                "SUM(COALESCE(quantity, 1))"
                if "quantity" in collection_columns else "COUNT(*)"
            )
            db.execute(
                "CREATE TABLE collections_new ("
                "chat_id INTEGER NOT NULL DEFAULT 0, "
                "user_id INTEGER NOT NULL, "
                "character_id INTEGER NOT NULL, "
                "quantity INTEGER NOT NULL DEFAULT 1, "
                "PRIMARY KEY (user_id, character_id))"
            )
            db.execute(
                "INSERT INTO collections_new "
                "(chat_id, user_id, character_id, quantity) "
                "SELECT 0, user_id, character_id, " + quantity_expr +
                " FROM collections "
                "WHERE user_id IS NOT NULL AND character_id IS NOT NULL "
                "GROUP BY user_id, character_id"
            )
            db.execute("DROP TABLE collections")
            db.execute("ALTER TABLE collections_new RENAME TO collections")

        favorite_exists = db.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='favorites'
        """).fetchone()

        if not favorite_exists:
            db.execute("""
                CREATE TABLE favorites (
                    user_id INTEGER PRIMARY KEY,
                    character_id INTEGER NOT NULL
                )
            """)
        else:
            favorite_info = db.execute("PRAGMA table_info(favorites)").fetchall()
            favorite_pk = [row[1] for row in sorted(favorite_info, key=lambda row: row[5]) if row[5]]
            if favorite_pk != ["user_id"]:
                db.execute("""
                    CREATE TABLE favorites_new (
                        user_id INTEGER PRIMARY KEY,
                        character_id INTEGER NOT NULL
                    )
                """)
                db.execute("""
                    INSERT OR REPLACE INTO favorites_new (user_id, character_id)
                    SELECT user_id, character_id
                    FROM favorites
                    ORDER BY rowid
                """)
                db.execute("DROP TABLE favorites")
                db.execute("ALTER TABLE favorites_new RENAME TO favorites")

        db.commit()
        print("Collection and favorites migration checked successfully.")
    except Exception:
        db.rollback()
        raise

migrate_collection_tables()

# Shombol Pass database tables
db.executescript("""
CREATE TABLE IF NOT EXISTS pass_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    starts_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    film_awarded INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pass_daily_claims (
    user_id INTEGER NOT NULL,
    claim_date TEXT NOT NULL,
    cycle_id INTEGER NOT NULL,
    character_id INTEGER NOT NULL,
    claimed_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, claim_date)
);

CREATE TABLE IF NOT EXISTS pass_films (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    file_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pass_film_awards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    cycle_id INTEGER NOT NULL,
    film_id INTEGER NOT NULL,
    awarded_at INTEGER NOT NULL,
    UNIQUE (user_id, cycle_id)
);

CREATE TABLE IF NOT EXISTS pass_payment_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    provider_reference TEXT,
    created_at INTEGER NOT NULL
);
""")
db.commit()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🌸 WELCOME TO GACHA! 🌸\n\n"
        "Every 60 group messages, a character appears automatically.\n"
        "Use /claim CharacterName to catch a character.\n"
        "Use /collection to see your collection."
    )



async def vip_command(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text(
            "⛔ فقط مدیر ربات اجازه استفاده از این دستور را دارد."
        )
        return

    if len(context.args) != 1:
        await update.effective_message.reply_text(
            "نحوه استفاده:\\n/Vip 8352844267\\n/Vip @username"
        )
        return

    target = context.args[0].strip()

    if target.isdigit():
        target_id = int(target)
    else:
        username = target.lstrip("@").lower()
        row = db.execute(
            """
            SELECT user_id FROM players
            WHERE lower(ltrim(username, '@'))=?
            LIMIT 1
            """,
            (username,)
        ).fetchone()

        if not row:
            await update.effective_message.reply_text(
                "❌ کاربر پیدا نشد. شناسه عددی او را وارد کن."
            )
            return

        target_id = row[0]

    now = int(datetime.now().timestamp())

    try:
        active_cycle = db.execute(
            """
            SELECT id, expires_at FROM pass_cycles
            WHERE user_id=? AND starts_at<=? AND expires_at>?
            ORDER BY expires_at DESC
            LIMIT 1
            """,
            (target_id, now, now)
        ).fetchone()

        was_active = active_cycle is not None

        if active_cycle:
            cycle_id, old_expiry = active_cycle
            expires_at = old_expiry + 7 * 24 * 60 * 60
            db.execute(
                "UPDATE pass_cycles SET expires_at=? WHERE id=?",
                (expires_at, cycle_id)
            )
        else:
            expires_at = now + 7 * 24 * 60 * 60
            db.execute(
                """
                INSERT INTO pass_cycles
                (user_id, starts_at, expires_at, film_awarded)
                VALUES (?, ?, ?, 0)
                """,
                (target_id, now, expires_at)
            )

        db.commit()

    except Exception:
        db.rollback()
        logging.exception("VIP activation failed")
        await update.effective_message.reply_text(
            "⚠️ فعال‌سازی شومبول پس ناموفق بود."
        )
        return

    expiry_gregorian = datetime.fromtimestamp(
        expires_at, ZoneInfo("Asia/Tehran")
    )
    expiry = jdatetime.datetime.fromgregorian(
        datetime=expiry_gregorian
    )
    expiry_text = expiry.strftime("%Y/%m/%d")

    await update.effective_message.reply_text(
        "✅ ۷ روز به شومبول پس کاربر اضافه شد.\n"
        f"شناسه کاربر: {target_id}\\n"
        f"تاریخ انقضا: {expiry_text}"
    )

    try:
        await context.bot.send_message(
            chat_id=target_id,
            text=(
                ("🌸 شومبول پس شما تمدید شد!\n" if was_active
                 else "🌸 شومبول پس شما فعال شد!\n")
                + f"تاریخ انقضا: {expiry_text}"
            )
        )
    except Exception:
        await update.effective_message.reply_text(
            "⚠️ اشتراک تمدید شد، اما پیام خصوصی به کاربر ارسال نشد."
        )


async def admin_panel(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("⛔ Access denied!")
        return

    await update.message.reply_text(
        "👑 OWNER ADMIN PANEL\n\n"
        "/characters - View characters\n"
        "/stats - Bot statistics\n"
        "/Spawn 50 - Spawn 50 characters"
    )



async def gallery_inline_query(update, context):
    query = update.inline_query
    search = (query.query or "").strip().casefold()

    rows = db.execute("""
        SELECT id, name, photo, rarity, item_type, media_type, source_type, source_name
        FROM characters
        ORDER BY id
    """).fetchall()

    results = []

    for item_id, name, file_id, rarity, item_type, media_type, source_type, source_name in rows:
        if search and search not in name.casefold():
            continue

        kind = "edit" if item_type == "edit" else "photo"

        owners = db.execute("""
            SELECT c.user_id, p.first_name, p.username, c.quantity
            FROM collections c
            LEFT JOIN players p ON p.user_id = c.user_id
            WHERE c.character_id = ?
            ORDER BY c.user_id
        """, (item_id,)).fetchall()

        item_label = "EDIT" if item_type == "edit" else "CHARACTER"
        item_icon = "🎞️" if item_type == "edit" else "🖼️"

        caption = (
            "┏━━━━━━━━━━━━━━━━━━┓\n"
            f"     ⚔️ {html.escape(name.upper())} ⚔️\n"
            "┗━━━━━━━━━━━━━━━━━━┛\n\n"
            f"💠 RARITY\n"
            f"   └ {html.escape(rarity.upper())}\n\n"
            f"{item_icon} CATEGORY\n"
            f"   └ {item_label}\n\n"
            f"{'🌸 ANIME' if source_type == 'ANIME' else '🎮 GAME'}\n"
            f"   └ {html.escape(source_name or 'Unknown')}\n\n"
            "🆔 CODE\n"
            f"   └ {item_id}\n\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "👑 OWNED BY\n"
        )

        if owners:
            for uid, first_name, username, quantity in owners:
                display = "@" + username if username else (
                    first_name or f"User {uid}"
                )
                line = (
                    f'• <a href="tg://user?id={uid}">'
                    f'{html.escape(display)}</a> {quantity}x\n'
                )
                if len(caption) + len(line) > 950:
                    caption += "• ...\n"
                    break
                caption += line
        else:
            caption += "Nobody yet"

        result_id = f"gallery_{item_id}"
        title = name[:64]
        description = f"ID: {item_id} | {rarity} | {kind}"

        if media_type == "video":
            result = InlineQueryResultCachedVideo(
                id=result_id,
                video_file_id=file_id,
                title=title,
                description=description,
                caption=caption,
                parse_mode="HTML"
            )
        else:
            result = InlineQueryResultCachedPhoto(
                id=result_id,
                photo_file_id=file_id,
                title=title,
                description=description,
                caption=caption,
                parse_mode="HTML"
            )

        results.append(result)
        if len(results) >= 50:
            break

    await query.answer(
        results=results,
        cache_time=0,
        is_personal=True
    )


async def gallery_chosen_result(update, context):
    chosen = update.chosen_inline_result
    try:
        item_id = int(chosen.result_id.split("_", 1)[1])
    except (ValueError, IndexError):
        return

    row = db.execute(
        "SELECT name, rarity, item_type FROM characters WHERE id = ?",
        (item_id,)
    ).fetchone()
    if not row:
        return

    name, rarity, item_type = row
    kind = "edit" if item_type == "edit" else "photo"

    owners = db.execute("""
        SELECT c.user_id, p.first_name, p.username, c.quantity
        FROM collections c
        LEFT JOIN players p ON p.user_id = c.user_id
        WHERE c.character_id = ?
        ORDER BY c.user_id
    """, (item_id,)).fetchall()

    info = (
        f"Name: {html.escape(name)}\n"
        f"Rarity: {html.escape(rarity)}\n"
        f"Type: {kind}\n\n"
        "Who own this:\n"
    )

    if owners:
        for uid, first_name, username, quantity in owners:
            display = "@" + username if username else (
                first_name or f"User {uid}"
            )
            info += (
                f'• <a href="tg://user?id={uid}">'
                f'{html.escape(display)}</a> {quantity}x\n'
            )
    else:
        info += "Nobody yet"

    try:
        await context.bot.send_message(
            chat_id=chosen.from_user.id,
            text=info,
            parse_mode="HTML",
            disable_web_page_preview=True
        )
    except Exception as e:
        print(f"Gallery info message failed: {e}")


async def gallery_info_callback(update, context):
    query = update.callback_query

    try:
        item_id = int(query.data.split(":")[1])
    except (ValueError, IndexError):
        await query.answer("Invalid item ID.")
        return

    row = db.execute("""
        SELECT id, name, rarity, item_type
        FROM characters WHERE id = ?
    """, (item_id,)).fetchone()

    if not row:
        await query.answer("Item not found.")
        return

    item_id, name, rarity, item_type = row
    is_edit = item_type == "edit"

    owners = db.execute("""
        SELECT c.user_id, p.first_name, p.username, c.quantity
        FROM collections c
        LEFT JOIN players p ON p.user_id = c.user_id
        WHERE c.character_id = ?
        ORDER BY c.user_id
    """, (item_id,)).fetchall()

    kind = "Edit" if is_edit else "Photo"
    heading = "🎬 Edit Information" if is_edit else "🖼 Character Information"

    info = (
        f"{heading}\n\n"
        f"Name: {html.escape(name)}\n"
        f"Rarity: {html.escape(rarity)}\n"
        f"Type: {kind}\n\n"
        "Who owns this:\n"
    )

    if owners:
        for uid, first_name, username, quantity in owners:
            display = "@" + username if username else (first_name or f"User {uid}")
            info += f'• <a href="tg://user?id={uid}">{html.escape(display)}</a> {quantity}x\n'
    else:
        info += "Nobody yet"

    try:
        await context.bot.send_message(
            chat_id=query.from_user.id,
            text=info,
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        await query.answer("Information sent to your private messages.")
    except Exception:
        await query.answer(
            "Please start the bot privately first, then try again.",
            show_alert=True
        )



async def show_characters(update, context):
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "🔎 باز کردن گالری",
            switch_inline_query_current_chat=""
        )
    ]])

    await update.message.reply_text(
        "🌸 برای جست‌وجوی Characters و Edits روی دکمه زیر بزن:",
        reply_markup=keyboard
    )



async def leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute("""
        SELECT
            c.user_id,
            COALESCE(p.username, p.first_name, CAST(c.user_id AS TEXT)),
            COUNT(DISTINCT c.character_id)
        FROM collections c
        LEFT JOIN players p ON p.user_id = c.user_id
        GROUP BY c.user_id
        ORDER BY COUNT(DISTINCT c.character_id) DESC
        LIMIT 10
    """).fetchall()

    if not rows:
        await update.message.reply_text("🏆 Leaderboard is empty!")
        return

    message = "🏆 GLOBAL LEADERBOARD 🏆\n\n"

    medals = ["🥇", "🥈", "🥉"]

    for i, (user_id, name, total) in enumerate(rows):
        medal = medals[i] if i < 3 else f"{i + 1}."
        display_name = f"@{name}" if name and name != str(user_id) and name != "Unknown" else name
        message += f"{medal} {display_name} — {total} characters\n"

    await update.message.reply_text(message)
async def bot_stats(update, context):
    if update.effective_user.id != OWNER_ID:
        return

    total = db.execute(
        "SELECT COUNT(*) FROM characters"
    ).fetchone()[0]

    groups = db.execute(
        "SELECT COUNT(DISTINCT chat_id) FROM groups_data"
    ).fetchone()[0]

    owners = db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM collections"
    ).fetchone()[0]

    pending = db.execute(
        "SELECT COUNT(*) FROM spawns WHERE claimed_by IS NULL"
    ).fetchone()[0]

    await update.message.reply_text(
        f"👑 BOT STATISTICS\n\n"
        f"Characters: {total}\n"
        f"Groups: {groups}\n"
        f"Collectors: {owners}\n"
        f"Unclaimed characters: {pending}"
    )



async def give_character(update, context):
    user = update.effective_user
    msg = update.effective_message

    if not user or user.id != OWNER_ID or not msg:
        return

    if not msg.reply_to_message or not msg.reply_to_message.from_user:
        await msg.reply_text("Reply to the target player's message.")
        return

    if len(context.args) < 2:
        await msg.reply_text("Usage: Reply to player, then /give 100 Character Name")
        return

    try:
        amount = int(context.args[0])
    except ValueError:
        await msg.reply_text("Amount must be a positive number.")
        return

    if amount <= 0:
        await msg.reply_text("Amount must be greater than zero.")
        return

    target = msg.reply_to_message.from_user
    character_name = " ".join(context.args[1:]).strip()

    character = db.execute(
        "SELECT id, name FROM characters WHERE name = ? COLLATE NOCASE",
        (character_name,)
    ).fetchone()

    if not character:
        await msg.reply_text(f"Character not found: {character_name}")
        return

    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            INSERT INTO collections (chat_id, user_id, character_id, quantity)
            VALUES (0, ?, ?, ?)
            ON CONFLICT(user_id, character_id)
            DO UPDATE SET quantity = collections.quantity + excluded.quantity
            """,
            (target.id, character[0], amount)
        )
        db.execute(
            """
            INSERT INTO players (user_id, first_name, username)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                first_name = excluded.first_name,
                username = excluded.username
            """,
            (target.id, target.first_name or "Unknown", target.username)
        )
        db.commit()
    except Exception:
        db.rollback()
        logging.exception("Give character failed")
        await msg.reply_text("❌ Could not give the character. Check bot logs.")
        return

    await msg.reply_text(
        f"✅ Gave {amount} × {character[1]} to {target.first_name}."
    )


async def add_character(update, context):
    user = update.effective_user
    msg = update.message

    if user.id != OWNER_ID:
        return

    match = re.match(r"/add(?:@\w+)?\s+(.+)", msg.caption or "", re.IGNORECASE)
    if not match:
        await msg.reply_text("Format: /add Name | GAME/ANIME | Source")
        return

    parts = [x.strip() for x in match.group(1).split("|")]
    if len(parts) == 3:
        name, source_type, source_name = parts
        source_type = source_type.upper()
        if source_type not in ("GAME", "ANIME") or not name or not source_name:
            await msg.reply_text("Use: /add Name | GAME/ANIME | Source")
            return
    elif len(parts) == 1:
        name, source_type, source_name = parts[0], "GAME", ""
    else:
        await msg.reply_text("Use: /add Name | GAME/ANIME | Source")
        return

    valid_rarities = ["Common", "Uncommon", "Rare", "Epic", "Legendary", "Mythical", "Secret", "Ultra"]
    name_parts = name.rsplit(maxsplit=1)
    rarity = "Common"
    if len(name_parts) == 2 and name_parts[-1].lower() in [r.lower() for r in valid_rarities]:
        name = name_parts[0]
        rarity = next(r for r in valid_rarities if r.lower() == name_parts[-1].lower())

    photo = msg.photo[-1].file_id
    db.execute("""
        INSERT INTO characters (name, photo, rarity, source_type, source_name)
        VALUES (?, ?, ?, ?, ?)
    """, (name, photo, rarity, source_type, source_name))
    db.commit()

    await msg.reply_text(
        f"✅ Character added: {name}\n"
        f"🌟 Rarity: {rarity}\n"
        f"{'🌸 ANIME' if source_type == 'ANIME' else '🎮 GAME'}: {source_name or 'Unknown'}"
    )




EVENT_NAMES = {
    "christmas": ("Christmas", "Christmas Limited"),
    "yalda": ("Yalda", "Yalda Limited"),
    "halloween": ("Halloween", "Halloween Limited"),
    "lunar new year": ("Lunar New Year", "Lunar New Year Limited"),
    "valentine": ("Valentine", "Valentine Limited"),
}


async def add_event_character(update, context):
    msg = update.effective_message
    user = update.effective_user

    if not user or user.id != OWNER_ID or not msg:
        return

    if not msg.photo and not msg.video:
        return

    match = re.match(
        r"/Addevent(?:@\w+)?\s+(.+)",
        msg.caption or "",
        re.IGNORECASE
    )
    if not match:
        await msg.reply_text(
            "Format:\n"
            "/Addevent Name | Event Name | ANIME/GAME | Source"
        )
        return

    parts = [x.strip() for x in match.group(1).split("|")]
    if len(parts) != 4:
        await msg.reply_text(
            "Format:\n"
            "/Addevent Name | Event Name | ANIME/GAME | Source"
        )
        return

    name, event_input, source_type, source_name = parts
    event_data = EVENT_NAMES.get(event_input.lower())

    if not event_data:
        await msg.reply_text(
            "Invalid event. Choose: Christmas, Yalda, Halloween, "
            "Lunar New Year, Valentine."
        )
        return

    event_name, rarity = event_data
    source_type = source_type.upper()

    if not name or not source_name or source_type not in ("ANIME", "GAME"):
        await msg.reply_text("Invalid name, source type, or source.")
        return

    if msg.photo:
        file_id = msg.photo[-1].file_id
        media_type = "photo"
        item_type = "character"
    else:
        file_id = msg.video.file_id
        media_type = "video"
        item_type = "edit"

    db.execute("""
        INSERT INTO characters
        (name, photo, rarity, item_type, media_type, source_type, source_name)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        name, file_id, rarity, item_type,
        media_type, source_type, source_name
    ))

    character_id = db.execute(
        "SELECT last_insert_rowid()"
    ).fetchone()[0]

    db.execute("""
        INSERT INTO event_characters (character_id, event_name)
        VALUES (?, ?)
    """, (character_id, event_name))

    db.commit()

    await msg.reply_text(
        f"✅ Event reward added!\n"
        f"Name: {name}\n"
        f"Event: {event_name}\n"
        f"Rarity: {rarity}\n"
        f"Type: {item_type.title()}\n"
        f"Source: {source_type} - {source_name}"
    )



EVENT_THEMES = {
    "Christmas": ("🎄", "🎅", "🎁", "❄️"),
    "Yalda": ("🍉", "❤️", "🌙", "✨"),
    "Halloween": ("🎃", "👻", "🕸️", "🦇"),
    "Lunar New Year": ("🧧", "🐉", "🏮", "🧨"),
    "Valentine": ("💝", "💌", "🌹", "❤️"),
}

def event_start_text(name):
    a, b, c, d = EVENT_THEMES[name]
    return (
        f"{a} {name.upper()} LIMITED EVENT {a}\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{d} A special event has arrived!\n"
        f"{c} Exclusive limited characters and edits await!\n"
        f"{b} Don't miss your chance to collect them!\n\n"
        "🌟 STATUS: ACTIVE\n"
        f"{a} EVENT: {name}\n"
        "🎁 AVAILABILITY: ALL PLAYERS\n\n"
        "• Only 5 rewards will spawn!\n"
        "• Every 10 messages spawn 1 event reward!\n"
        "• The event ends after 5 spawns.\n"
        "• You have 30 MINUTES to claim rewards!\n\n"
        f"{d} Good luck, collectors!"
    )

def event_end_text(name):
    a, b, c, d = EVENT_THEMES[name]
    return (
        f"{a} {name.upper()} EVENT ENDED {a}\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{d} The {name} Limited Event has officially ended!\n"
        f"{c} All event rewards are no longer available.\n"
        "🌟 EVENT STATUS: ENDED\n"
        f"{b} EVENT: {name}\n\n"
        "Thank you for participating!\n"
        "✨ Stay tuned for the next Limited Event!"
    )

async def end_event_session(bot, chat_id, started_at=None):
    row = db.execute(
        "SELECT event_name, started_at FROM event_sessions WHERE chat_id=? AND active=1",
        (chat_id,)
    ).fetchone()
    if not row:
        return False
    name, current_start = row
    if started_at is not None and current_start != started_at:
        return False

    db.execute(
        "UPDATE event_sessions SET active=0 WHERE chat_id=? AND started_at=?",
        (chat_id, current_start)
    )
    db.execute("""
        DELETE FROM spawns
        WHERE id IN (
            SELECT spawn_id FROM event_spawns
            WHERE chat_id=? AND session_started_at=?
        ) AND claimed_by IS NULL
    """, (chat_id, current_start))
    db.commit()

    try:
        await bot.send_message(chat_id, event_end_text(name))
    except Exception:
        logging.exception("Could not send event end message")
    return True

async def spawn_event_character(context, chat_id, name, started_at):
    session = db.execute(
        "SELECT active FROM event_sessions WHERE chat_id=? AND started_at=?",
        (chat_id, started_at)
    ).fetchone()
    if not session or not session[0]:
        return

    spawned_count = db.execute(
        "SELECT spawned_count FROM event_sessions WHERE chat_id=? AND started_at=?",
        (chat_id, started_at)
    ).fetchone()

    if not spawned_count or spawned_count[0] >= 5:
        return

    candidates = db.execute("""
        SELECT c.id, c.name, c.photo, c.media_type
        FROM event_characters ec
        JOIN characters c ON c.id=ec.character_id
        WHERE ec.event_name=?
    """, (name,)).fetchall()

    if not candidates:
        return

    used = {r[0] for r in db.execute("""
        SELECT s.character_id
        FROM event_spawns e JOIN spawns s ON s.id=e.spawn_id
        WHERE e.chat_id=? AND e.session_started_at=?
    """, (chat_id, started_at)).fetchall()}

    chosen = random.choice([x for x in candidates if x[0] not in used] or candidates)
    spawn_id = await send_character(context, chat_id, chosen)
    if not spawn_id:
        return

    db.execute("""
        INSERT INTO event_spawns (spawn_id, chat_id, event_name, session_started_at)
        VALUES (?, ?, ?, ?)
    """, (spawn_id, chat_id, name, started_at))
    db.execute("""
        UPDATE event_sessions SET spawned_count=spawned_count+1
        WHERE chat_id=? AND started_at=? AND active=1
    """, (chat_id, started_at))
    db.commit()


async def start_event(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not user or user.id != OWNER_ID or not msg or not chat:
        return

    args = list(context.args or [])
    if len(args) < 2 or args[-1].lower() != "all":
        await msg.reply_text("Format: /event EventName all")
        return

    data = EVENT_NAMES.get(" ".join(args[:-1]).lower())
    if not data:
        await msg.reply_text("Choose: Christmas, Yalda, Halloween, Lunar New Year, Valentine.")
        return

    name = data[0]
    if chat.type == "private":
        targets = [r[0] for r in db.execute(
            "SELECT chat_id FROM groups_data WHERE chat_id < 0"
        ).fetchall()]
    else:
        targets = [chat.id]

    if not targets:
        await msg.reply_text("No registered groups found.")
        return

    now = time.time()
    started = failed = 0

    for target in targets:
        old = db.execute(
            "SELECT started_at FROM event_sessions WHERE chat_id=? AND active=1",
            (target,)
        ).fetchone()
        if old:
            await end_event_session(context.bot, target, old[0])

        db.execute("""
            DELETE FROM spawns WHERE id IN
            (SELECT spawn_id FROM event_spawns WHERE chat_id=?)
            AND claimed_by IS NULL
        """, (target,))
        db.execute("DELETE FROM event_spawns WHERE chat_id=?", (target,))
        db.execute("""
            INSERT INTO event_sessions
            (chat_id,event_name,started_at,expires_at,spawned_count,message_count,active)
            VALUES (?,?,?,?,0,0,1)
            ON CONFLICT(chat_id) DO UPDATE SET
            event_name=excluded.event_name, started_at=excluded.started_at,
            expires_at=excluded.expires_at, spawned_count=0,
            message_count=0, active=1
        """, (target, name, now, now + 1800))
        db.commit()

        try:
            await context.bot.send_message(target, event_start_text(name))
            started += 1
        except Exception:
            logging.exception("Could not start event in group")
            db.execute(
                "UPDATE event_sessions SET active=0 WHERE chat_id=? AND started_at=?",
                (target, now)
            )
            db.commit()
            failed += 1

    await msg.reply_text(f"Event started in {started} group(s). Failed: {failed}.")

async def endevent(update, context):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not user or user.id != OWNER_ID or not msg or not chat:
        return

    if chat.type == "private":
        rows = db.execute(
            "SELECT chat_id,started_at FROM event_sessions WHERE active=1"
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT chat_id,started_at FROM event_sessions WHERE chat_id=? AND active=1",
            (chat.id,)
        ).fetchall()

    ended = 0
    for cid, started in rows:
        ended += bool(await end_event_session(context.bot, cid, started))
    await msg.reply_text(f"Ended {ended} active event(s).")

async def eventinfo(update, context):
    chat = update.effective_chat
    if chat.type == "private":
        rows = db.execute(
            "SELECT chat_id,event_name,expires_at,spawned_count FROM event_sessions WHERE active=1"
        ).fetchall()
        if not rows:
            await update.effective_message.reply_text("There are no active events.")
            return
        lines = [
            f"{name} — group {cid} — {count}/5 rewards — {max(0,int(exp-time.time()))}s left"
            for cid, name, exp, count in rows
        ]
    else:
        row = db.execute(
            "SELECT event_name,expires_at,spawned_count FROM event_sessions WHERE chat_id=? AND active=1",
            (chat.id,)
        ).fetchone()
        if not row:
            await update.effective_message.reply_text("There is no active event in this chat.")
            return
        name, exp, count = row
        lines = [f"{name} — {count}/5 rewards — {max(0,int(exp-time.time()))}s left"]

    await update.effective_message.reply_text("🎉 ACTIVE EVENTS\n" + "\n".join(lines))

async def event_expiry_watcher(app):
    while True:
        try:
            rows = db.execute(
                "SELECT chat_id,started_at FROM event_sessions WHERE active=1 AND expires_at<=?",
                (time.time(),)
            ).fetchall()
            for cid, started in rows:
                await end_event_session(app.bot, cid, started)
        except Exception:
            logging.exception("Event expiry watcher failed")
        await asyncio.sleep(5)


def choose_character(item_type=None):
    rarities = db.execute("""
        SELECT rarity, weight FROM rarity_weights
        WHERE weight > 0
    """).fetchall()

    available = []
    for rarity, weight in rarities:
        rows = db.execute("""
            SELECT id, name, photo, media_type
            FROM characters
            WHERE rarity = ?
            AND (? IS NULL OR item_type = ?)
        """, (rarity, item_type, item_type)).fetchall()

        if rows:
            available.append((weight, rows))

    if not available:
        return None

    selected = random.choices(
        available, weights=[x[0] for x in available], k=1
    )[0]
    return random.choice(selected[1])

async def send_character(context, chat_id, character):
    char_id, name, photo, media_type = character

    rarity_row = db.execute(
        "SELECT rarity FROM characters WHERE id=?",
        (char_id,)
    ).fetchone()

    rarity = rarity_row[0] if rarity_row else "Common"

    columns = [
        row[1] for row in db.execute(
            "PRAGMA table_info(spawns)"
        ).fetchall()
    ]

    if "message_id" not in columns:
        db.execute(
            "ALTER TABLE spawns ADD COLUMN message_id INTEGER"
        )
        db.commit()

    cursor = db.execute(
        "INSERT INTO spawns (chat_id, character_id) VALUES (?, ?)",
        (chat_id, char_id)
    )
    spawn_id = cursor.lastrowid
    db.commit()

    try:
        while True:
            try:
                caption = (
                    "✨ A NEW CHARACTER APPEARED! ✨\n\n"
                    "🌸 A mysterious character has appeared!\n\n"
                    f"Rarity: {rarity if rarity.endswith(chr(76) + chr(105) + chr(109) + chr(105) + chr(116) + chr(101) + chr(100)) else rarity.lower()}\n"
                    f"🆔 CODE: {char_id}\n\n"
                    "Use /claim YourGuess to catch it!"
                )

                if media_type == "video":
                    sent_message = await context.bot.send_video(
                        chat_id=chat_id,
                        video=photo,
                        caption=caption
                    )
                else:
                    sent_message = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo,
                        caption=caption
                    )

                db.execute(
                    "UPDATE spawns SET message_id=? WHERE id=?",
                    (sent_message.message_id, spawn_id)
                )
                db.commit()

                return spawn_id

            except RetryAfter as error:
                wait = error.retry_after
                if hasattr(wait, "total_seconds"):
                    wait = wait.total_seconds()
                await asyncio.sleep(float(wait) + 1)

    except Exception:
        logging.exception("Could not send character")
        db.execute("DELETE FROM spawns WHERE id=?", (spawn_id,))
        db.commit()
        return False
async def spawn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if user.id != OWNER_ID:
        await msg.reply_text("⛔ Only the bot owner can use Spawn.")
        return

    if chat.type == "private":
        if len(context.args) != 2 or context.args[0].lower() != "all":
            await msg.reply_text("Example: /spawn all 1")
            return

        try:
            amount = int(context.args[1])
        except ValueError:
            await msg.reply_text("Please enter a valid number.")
            return

        if not 1 <= amount <= 20:
            await msg.reply_text("Amount must be between 1 and 20.")
            return

        groups = db.execute(
            "SELECT chat_id FROM groups_data"
        ).fetchall()

        if not groups:
            await msg.reply_text("No registered groups found.")
            return

        await msg.reply_text(
            f"🌸 Spawning {amount} character(s) in {len(groups)} groups..."
        )

        total = 0
        for (chat_id,) in groups:
            for _ in range(amount):
                chosen = choose_character()
                if chosen is None:
                    await msg.reply_text("No characters available!")
                    return

                if await send_character(context, chat_id, chosen):
                    total += 1

        await msg.reply_text(
            f"✅ SPAWN COMPLETE!\nCharacters spawned: {total}"
        )
        return

    if chat.type not in ("group", "supergroup"):
        return

    if len(context.args) != 1:
        await msg.reply_text("Example: /spawn 1")
        return

    try:
        amount = int(context.args[0])
    except ValueError:
        await msg.reply_text("Please enter a valid number.")
        return

    if not 1 <= amount <= 20:
        await msg.reply_text("Amount must be between 1 and 20.")
        return

    sent = 0
    for _ in range(amount):
        chosen = choose_character()
        if chosen is None:
            await msg.reply_text("No characters available!")
            return

        if await send_character(context, chat.id, chosen):
            sent += 1

    await msg.reply_text(
        f"✅ SPAWN COMPLETE!\nCharacters spawned: {sent}/{amount}"
    )



async def spawnfilm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if user.id != OWNER_ID:
        await msg.reply_text("Only the bot owner can use this command.")
        return

    args = context.args
    broadcast = bool(args and args[0].lower() == "all")

    if broadcast:
        if chat.type != "private" or len(args) != 2:
            await msg.reply_text("Usage: /spawnfilm all 1 OR /spawnfilm all ichigo")
            return
        target = args[1]
    else:
        if chat.type not in ("group", "supergroup") or len(args) != 1:
            await msg.reply_text("Usage: /spawnfilm 1 OR /spawnfilm ichigo")
            return
        target = args[0]

    try:
        amount = int(target)
        if not 1 <= amount <= 20:
            await msg.reply_text("Amount must be between 1 and 20.")
            return
        named_edit = None
    except ValueError:
        named_edit = db.execute("""
            SELECT id, name, photo, media_type
            FROM characters
            WHERE item_type = 'edit' AND lower(name) = lower(?)
            LIMIT 1
        """, (target,)).fetchone()

        if not named_edit:
            named_edit = db.execute("""
                SELECT id, name, photo, media_type
                FROM characters
                WHERE item_type = 'edit' AND lower(name) LIKE lower(?)
                ORDER BY id LIMIT 1
            """, (f"%{target}%",)).fetchone()

        if not named_edit:
            await msg.reply_text(f"Edit not found: {target}\nAdd it first using /addfilm.")
            return
        amount = 1

    groups = (
        [row[0] for row in db.execute("SELECT chat_id FROM groups_data").fetchall()]
        if broadcast else [chat.id]
    )

    total = 0
    for chat_id in groups:
        for _ in range(amount):
            chosen = named_edit if named_edit else choose_character("edit")
            if chosen and await send_character(context, chat_id, chosen):
                total += 1

    await msg.reply_text(f"🎬 Edit spawn complete! Sent: {total}")

def claim_name_matches(typed_name, character_name):
    typed_tokens = re.findall(r"\w+", typed_name.casefold())
    name_tokens = re.findall(r"\w+", character_name.casefold())

    if not typed_tokens or not name_tokens:
        return False

    return typed_tokens == name_tokens or (
        len(typed_tokens) == 1 and typed_tokens[0] in name_tokens
    )


async def claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id

    # Expire event rewards before processing any claim.
    event = db.execute(
        "SELECT started_at, expires_at FROM event_sessions WHERE chat_id=? AND active=1",
        (chat_id,)
    ).fetchone()
    if event and time.time() >= event[1]:
        await end_event_session(context.bot, chat_id, event[0])


    if not context.args:
        await update.message.reply_text(
            "🌸 Type the character name after /claim.\n"
            "Example: /claim Miya"
        )
        return

    typed_name = " ".join(context.args).strip()

    pending = db.execute(
        """
        SELECT spawns.id, characters.id, characters.name
        FROM spawns
        JOIN characters ON characters.id = spawns.character_id
        WHERE spawns.chat_id = ?
        AND spawns.claimed_by IS NULL
        ORDER BY spawns.id
        """,
        (chat_id,)
    ).fetchall()

    selected = None

    for spawn_id, character_id, name in pending:
        if claim_name_matches(typed_name, name):
            selected = (spawn_id, character_id, name)
            break

    if selected is None:
        await update.message.reply_text(
            "❌ No available character with that name!"
        )
        return

    spawn_id, character_id, name = selected

    db.execute(
        """
        INSERT INTO collections (chat_id, user_id, character_id, quantity)
        VALUES (0, ?, ?, 1)
        ON CONFLICT(user_id, character_id)
        DO UPDATE SET quantity = collections.quantity + 1
        """,
        (user.id, character_id)
    )

    db.execute(
        "UPDATE spawns SET claimed_by=? WHERE id=?",
        (user.id, spawn_id)
    )
    db.execute(
        "UPDATE groups_data SET active_id=NULL, remaining=0 WHERE chat_id=? AND active_id=?",
        (chat_id, spawn_id)
    )
    db.execute(
        """
        INSERT INTO players (user_id, first_name, username)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            first_name=excluded.first_name,
            username=excluded.username
        """,
        (user.id, user.first_name or "Unknown", user.username)
    )
    event_spawn = db.execute(
        "SELECT chat_id, session_started_at FROM event_spawns WHERE spawn_id=?",
        (spawn_id,)
    ).fetchone()

    db.commit()

    if event_spawn:
        event_chat_id, event_started_at = event_spawn
        claimed_count = db.execute("""
            SELECT COUNT(*)
            FROM event_spawns e
            JOIN spawns sp ON sp.id=e.spawn_id
            WHERE e.chat_id=?
              AND e.session_started_at=?
              AND sp.claimed_by IS NOT NULL
        """, (event_chat_id, event_started_at)).fetchone()[0]

        if claimed_count >= 5:
            await end_event_session(
                context.bot, event_chat_id, event_started_at
            )

    await update.message.reply_text(
        f"🎉 {user.first_name} caught {name}!\n"
        "✨ Added to your collection!"
    )




def collection_home_text(user_id):
    total = db.execute(
        'SELECT COUNT(*) FROM characters'
    ).fetchone()[0]

    owned = db.execute(
        'SELECT COUNT(DISTINCT character_id) FROM collections WHERE user_id=?',
        (user_id,)
    ).fetchone()[0]

    percent = round(owned * 100 / total) if total else 0

    text = (
        "🌸 YOUR GACHA COLLECTION 🌸\n\n"
        f"📦 Owned: {owned} / {total}\n"
        f"🏆 Completion: {percent}%\n\n"
        "Choose a category:"
    )

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎮 GAME", callback_data="colcat|GAME")],
        [InlineKeyboardButton("🎌 ANIME", callback_data="colcat|ANIME")]
    ])
    return text, keyboard


def collection_home_cover(user_id):
    favorite = db.execute("""
        SELECT c.id, c.name, c.photo, c.media_type, c.rarity,
               c.source_type, c.source_name
        FROM favorites f
        JOIN characters c ON c.id=f.character_id
        WHERE f.user_id=?
    """, (user_id,)).fetchone()

    if favorite and favorite[2]:
        return favorite, favorite

    cover = db.execute("""
        SELECT c.id, c.name, c.photo, c.media_type, c.rarity,
               c.source_type, c.source_name
        FROM characters c
        JOIN collections col ON col.character_id=c.id
        WHERE col.user_id=? AND c.photo IS NOT NULL AND c.photo != ''
        ORDER BY c.id
        LIMIT 1
    """, (user_id,)).fetchone()

    return cover, favorite


def collection_media(media_type, file_id, caption):
    if media_type == "video":
        return InputMediaVideo(media=file_id, caption=caption)
    return InputMediaPhoto(media=file_id, caption=caption)


async def collection_update(query, context, text, markup, media=None):
    current = context.user_data.get("collection_current_media")

    if media and media[1]:
        target_type, target_file = media
        target = (target_type or "photo", target_file)

        if current != target:
            await query.edit_message_media(
                media=collection_media(target[0], target[1], text),
                reply_markup=markup
            )
            context.user_data["collection_current_media"] = target
        else:
            await query.edit_message_caption(
                caption=text[:1024],
                reply_markup=markup
            )
        return

    if current:
        await query.edit_message_caption(
            caption=text[:1024],
            reply_markup=markup
        )
    else:
        await query.edit_message_text(
            text=text,
            reply_markup=markup
        )


async def collection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text, keyboard = collection_home_text(user_id)
    cover, favorite = collection_home_cover(user_id)

    caption = text

    if favorite:
        caption = (
            "⭐ ACTIVE FAVORITE\n"
            f"🌸 {favorite[1]} · #{favorite[0]}\n"
            f"⭐ Rarity: {favorite[4]}\n\n"
            f"{text}"
        )
    elif cover:
        caption = (
            "🌸 YOUR COLLECTION\n"
            f"⭐ Featured item: {cover[1]} · #{cover[0]}\n\n"
            f"{text}"
        )

    if cover and cover[2]:
        media_type = cover[3] or "photo"

        if media_type == "video":
            message = await update.message.reply_video(
                video=cover[2],
                caption=caption[:1024],
                reply_markup=keyboard
            )
        else:
            message = await update.message.reply_photo(
                photo=cover[2],
                caption=caption[:1024],
                reply_markup=keyboard
            )

        context.user_data["collection_current_media"] = (
            media_type, cover[2]
        )
    else:
        message = await update.message.reply_text(
            text,
            reply_markup=keyboard
        )
        context.user_data["collection_current_media"] = None

    context.user_data["collection_message_id"] = message.message_id
    context.user_data["collection_category"] = None
    context.user_data["collection_source"] = None
    context.user_data["collection_page"] = 0


async def collection_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    category = query.data.split("|", 1)[1]
    context.user_data["collection_category"] = category
    context.user_data["collection_page"] = 0

    sources = db.execute("""
        SELECT c.source_name, COUNT(DISTINCT c.id)
        FROM characters c
        JOIN collections col ON col.character_id=c.id
        WHERE col.user_id=? AND UPPER(c.source_type)=?
        GROUP BY c.source_name
        HAVING COUNT(DISTINCT c.id)>0
        ORDER BY c.source_name COLLATE NOCASE
    """, (query.from_user.id, category)).fetchall()

    context.user_data["collection_sources"] = [
        row[0] for row in sources
    ]

    if not sources:
        await collection_update(
            query, context,
            f"🌸 {category} COLLECTION\n\nNo items in this category yet.",
            InlineKeyboardMarkup([[
                InlineKeyboardButton("🏠 Home", callback_data="colhome")
            ]])
        )
        return

    buttons = [
        [InlineKeyboardButton(
            f"📚 {name} · {count}",
            callback_data=f"colsource|{i}"
        )]
        for i, (name, count) in enumerate(sources)
    ]

    buttons.append([
        InlineKeyboardButton("⬅️ Back", callback_data="colhome"),
        InlineKeyboardButton("🏠 Home", callback_data="colhome")
    ])

    await collection_update(
        query, context,
        f"🌸 {category} COLLECTION\n\nChoose a source:",
        InlineKeyboardMarkup(buttons)
    )


async def collection_source_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        index = int(query.data.split("|")[1])
        sources = context.user_data.get("collection_sources", [])
        source_name = sources[index]
    except (ValueError, IndexError):
        await collection_update(
            query, context,
            "Please open Collection again.",
            InlineKeyboardMarkup([[
                InlineKeyboardButton("🏠 Home", callback_data="colhome")
            ]])
        )
        return

    context.user_data["collection_source"] = source_name
    context.user_data["collection_page"] = 0
    await collection_show_items(query, context)


async def collection_show_items(query, context):
    user_id = query.from_user.id
    category = context.user_data.get("collection_category", "GAME")
    source_name = context.user_data.get("collection_source")

    if not source_name:
        return

    items = db.execute("""
        SELECT c.id, c.name, c.rarity, col.quantity
        FROM characters c
        JOIN collections col ON col.character_id=c.id
        WHERE col.user_id=?
          AND UPPER(c.source_type)=?
          AND c.source_name=?
        ORDER BY c.id
    """, (user_id, category, source_name)).fetchall()

    per_page = 15
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(
        context.user_data.get("collection_page", 0),
        total_pages - 1
    ))
    context.user_data["collection_page"] = page

    selected = items[page * per_page:(page + 1) * per_page]

    lines = [
        f"📚 {source_name}",
        f"🌸 {category} · {len(items)} owned",
        f"📄 Page {page + 1}/{total_pages}",
        "",
        "Select an item:"
    ]

    buttons = []
    for item_id, name, rarity, quantity in selected:
        safe_name = str(name)[:32]
        lines.append(f"#{item_id} · {safe_name} · {rarity} · {quantity}x")
        buttons.append([
            InlineKeyboardButton(
                f"#{item_id} · {safe_name} · {quantity}x",
                callback_data=f"colitem|{item_id}"
            )
        ])

    navigation = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton("⬅️ Previous", callback_data="colpage|prev")
        )
    if page < total_pages - 1:
        navigation.append(
            InlineKeyboardButton("Next ➡️", callback_data="colpage|next")
        )
    if navigation:
        buttons.append(navigation)

    buttons.append([
        InlineKeyboardButton("⬅️ Sources", callback_data="colback"),
        InlineKeyboardButton("🏠 Home", callback_data="colhome")
    ])

    await collection_update(
        query, context,
        "\n".join(lines),
        InlineKeyboardMarkup(buttons)
    )


async def collection_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    page = context.user_data.get("collection_page", 0)

    if query.data.endswith("next"):
        page += 1
    else:
        page = max(0, page - 1)

    context.user_data["collection_page"] = page
    await collection_show_items(query, context)


async def collection_item_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        item_id = int(query.data.split("|")[1])
    except (ValueError, IndexError):
        await query.answer("Invalid item.", show_alert=True)
        return

    item = db.execute("""
        SELECT c.id, c.name, c.photo, c.media_type, c.rarity,
               c.source_type, c.source_name, col.quantity
        FROM characters c
        JOIN collections col ON col.character_id=c.id
        WHERE c.id=? AND col.user_id=?
    """, (item_id, query.from_user.id)).fetchone()

    if not item:
        await query.answer("You don't own this item.", show_alert=True)
        return

    await query.answer()
    item_id, name, file_id, media_type, rarity, category, source, quantity = item

    caption = (
        f"🌸 {name}\n\n"
        f"🔢 Code: #{item_id}\n"
        f"📦 Copies: {quantity}x\n"
        f"⭐ Rarity: {rarity}\n"
        f"📂 Category: {category}\n"
        f"📚 Source: {source}"
    )

    if not file_id:
        caption += "\n\n🖼 Media unavailable"

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("⬅️ Back to items", callback_data="colitemback")
    ]])

    media = (media_type or "photo", file_id) if file_id else None
    await collection_update(query, context, caption, keyboard, media)

async def collection_item_back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await collection_show_items(query, context)


async def collection_back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    category = context.user_data.get("collection_category", "GAME")

    sources = db.execute("""
        SELECT c.source_name, COUNT(DISTINCT c.id)
        FROM characters c
        JOIN collections col ON col.character_id=c.id
        WHERE col.user_id=? AND UPPER(c.source_type)=?
        GROUP BY c.source_name
        HAVING COUNT(DISTINCT c.id)>0
        ORDER BY c.source_name COLLATE NOCASE
    """, (query.from_user.id, category)).fetchall()

    context.user_data["collection_sources"] = [
        row[0] for row in sources
    ]

    buttons = [
        [InlineKeyboardButton(
            f"📚 {name} · {count}",
            callback_data=f"colsource|{i}"
        )]
        for i, (name, count) in enumerate(sources)
    ]

    buttons.append([
        InlineKeyboardButton("🏠 Home", callback_data="colhome")
    ])

    await collection_update(
        query, context,
        f"🌸 {category} COLLECTION\n\nChoose a source:",
        InlineKeyboardMarkup(buttons)
    )


async def collection_home_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    text, keyboard = collection_home_text(query.from_user.id)
    cover, favorite = collection_home_cover(query.from_user.id)

    caption = text
    if favorite:
        caption = (
            "⭐ ACTIVE FAVORITE\n"
            f"🌸 {favorite[1]} · #{favorite[0]}\n"
            f"⭐ Rarity: {favorite[4]}\n\n{text}"
        )
    elif cover:
        caption = (
            f"🌸 YOUR COLLECTION\n"
            f"⭐ Featured item: {cover[1]} · #{cover[0]}\n\n{text}"
        )

    media = None
    if cover and cover[2]:
        media = (cover[3] or "photo", cover[2])

    await collection_update(query, context, caption, keyboard, media)
    context.user_data["collection_category"] = None
    context.user_data["collection_source"] = None
    context.user_data["collection_page"] = 0


async def count_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    chat_id = update.effective_chat.id

    if not msg or not msg.from_user or msg.from_user.is_bot:
        return
    if (msg.caption or "").lower().startswith("/add"):
        return

    # Independent limited-event counter
    event = db.execute("""
        SELECT event_name, started_at, expires_at, message_count
        FROM event_sessions
        WHERE chat_id=? AND active=1
    """, (chat_id,)).fetchone()

    if event:
        event_name, event_started, event_expires, event_messages = event

        if time.time() >= event_expires:
            await end_event_session(context.bot, chat_id, event_started)
        else:
            event_messages += 1
            if event_messages >= 10:
                db.execute("""
                    UPDATE event_sessions SET message_count=0
                    WHERE chat_id=? AND started_at=?
                """, (chat_id, event_started))
                db.commit()
                await spawn_event_character(
                    context, chat_id, event_name, event_started
                )
            else:
                db.execute("""
                    UPDATE event_sessions SET message_count=?
                    WHERE chat_id=? AND started_at=?
                """, (event_messages, chat_id, event_started))
                db.commit()

    db.execute(
        "INSERT OR IGNORE INTO groups_data (chat_id) VALUES (?)",
        (chat_id,)
    )

    counter, active_id, remaining = db.execute(
        "SELECT counter, active_id, remaining FROM groups_data WHERE chat_id=?",
        (chat_id,)
    ).fetchone()

    if active_id is not None and remaining > 0:
        if remaining <= 1:
            spawn_row = db.execute(
                """
                SELECT s.message_id, c.item_type
                FROM spawns s
                JOIN characters c ON c.id = s.character_id
                WHERE s.id=? AND s.claimed_by IS NULL
                """,
                (active_id,)
            ).fetchone()

            if spawn_row and spawn_row[0]:
                item_label = "Edit" if spawn_row[1] == "edit" else "Character"
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"💨 This {item_label} has fled!",
                        reply_to_message_id=spawn_row[0]
                    )
                except Exception:
                    logging.exception("Could not update expired spawn message")

            db.execute(
                "DELETE FROM spawns WHERE id=? AND claimed_by IS NULL",
                (active_id,)
            )
            db.execute(
                "UPDATE groups_data SET active_id=NULL, remaining=0 WHERE chat_id=?",
                (chat_id,)
            )
        else:
            db.execute(
                "UPDATE groups_data SET remaining=? WHERE chat_id=?",
                (remaining - 1, chat_id)
            )

    counter += 1

    if counter >= 60:
        db.execute(
            "UPDATE groups_data SET counter=0 WHERE chat_id=?",
            (chat_id,)
        )
        db.commit()

        chosen = choose_character()
        if chosen is None:
            await msg.reply_text("📦 No characters added yet!")
            return

        spawn_id = await send_character(context, chat_id, chosen)
        if spawn_id:
            db.execute(
                "UPDATE groups_data SET active_id=?, remaining=10 WHERE chat_id=?",
                (spawn_id, chat_id)
            )
            db.commit()
    else:
        db.execute(
            "UPDATE groups_data SET counter=? WHERE chat_id=?",
            (counter, chat_id)
        )
        db.commit()

RARITIES = [
    "Common",
    "Uncommon",
    "Rare",
    "Epic",
    "Legendary",
    "Mythical",
    "Secret",
    "Ultra"
]


async def rarity_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message

    if user.id != OWNER_ID:
        await msg.reply_text("⛔ Only the owner can change rarity.")
        return

    if not msg.reply_to_message:
        await msg.reply_text(
            "Reply to a spawned character with /rarity."
        )
        return

    spawn_message_id = msg.reply_to_message.message_id
    chat_id = msg.chat_id

    result = db.execute(
        """
        SELECT characters.id, characters.name
        FROM spawns
        JOIN characters ON characters.id = spawns.character_id
        WHERE spawns.chat_id = ? AND spawns.message_id = ?
        ORDER BY spawns.id DESC
        LIMIT 1
        """,
        (chat_id, spawn_message_id)
    ).fetchone()

    if not result:
        await msg.reply_text("❌ Spawned character not found.")
        return

    character_id, name = result

    keyboard = [
        [
            InlineKeyboardButton(
                rarity,
                callback_data=f"set_rarity:{character_id}:{rarity}"
            )
        ]
        for rarity in RARITIES
    ]

    await msg.reply_text(
        f"Choose rarity for {name}:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def set_rarity_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    if query.from_user.id != OWNER_ID:
        await query.answer("Only the owner can do this!", show_alert=True)
        return

    _, character_id, rarity = query.data.split(":", 2)

    if rarity not in RARITIES:
        await query.answer("Invalid rarity!", show_alert=True)
        return

    db.execute(
        "UPDATE characters SET rarity=? WHERE id=?",
        (rarity, int(character_id))
    )
    db.commit()

    await query.answer("Rarity updated!")
    await query.edit_message_text(
        f"✅ Character rarity changed to {rarity}!"
    )

async def add_film(update, context):
    msg = update.effective_message
    user = update.effective_user

    if not user or user.id != OWNER_ID:
        return
    if not msg or not msg.video:
        return

    match = re.match(r"/addfilm(?:@\w+)?\s+(.+)", msg.caption or "", re.IGNORECASE)
    if not match:
        await msg.reply_text("Format: /addfilm Title | GAME/ANIME | Source")
        return

    parts = [x.strip() for x in match.group(1).split("|")]
    if len(parts) == 3:
        title, source_type, source_name = parts
        source_type = source_type.upper()
        if source_type not in ("GAME", "ANIME") or not title or not source_name:
            await msg.reply_text("Use: /addfilm Title | GAME/ANIME | Source")
            return
    elif len(parts) == 1:
        title, source_type, source_name = parts[0], "GAME", ""
    else:
        await msg.reply_text("Use: /addfilm Title | GAME/ANIME | Source")
        return

    file_id = msg.video.file_id
    exists = db.execute("""
        SELECT id FROM characters
        WHERE name = ? AND item_type = 'edit'
    """, (title,)).fetchone()

    if exists:
        await msg.reply_text("An edit with this name already exists.")
        return

    db.execute("""
        INSERT INTO characters
        (name, photo, rarity, item_type, media_type, source_type, source_name)
        VALUES (?, ?, 'Common', 'edit', 'video', ?, ?)
    """, (title, file_id, source_type, source_name))

    db.execute(
        "INSERT INTO pass_films (title, file_id) VALUES (?, ?)",
        (title, file_id)
    )
    db.commit()

    await msg.reply_text(
        f"🎬 Edit added successfully: {title}\n"
        f"{'🌸 ANIME' if source_type == 'ANIME' else '🎮 GAME'}: {source_name or 'Unknown'}"
    )


async def rename_item(update, context):
    msg = update.effective_message
    user = update.effective_user

    if not user or user.id != OWNER_ID:
        return

    if not msg.reply_to_message:
        await msg.reply_text("Reply to an item's gallery card with /rename New Name")
        return

    new_name = " ".join(context.args).strip()
    if not new_name:
        await msg.reply_text("Usage: /rename New Name")
        return

    replied = msg.reply_to_message
    card_text = replied.caption or replied.text or ""

    match = re.search(
        r"(?:🆔\s*)?CODE\s*\n\s*└\s*(\d+)",
        card_text,
        re.IGNORECASE
    )

    if not match:
        await msg.reply_text("Could not find the item's CODE in the replied message.")
        return

    item_id = int(match.group(1))

    item = db.execute(
        "SELECT name, item_type FROM characters WHERE id = ?",
        (item_id,)
    ).fetchone()

    if not item:
        await msg.reply_text("Item code not found in the database.")
        return

    old_name, item_type = item

    db.execute(
        "UPDATE characters SET name = ? WHERE id = ?",
        (new_name, item_id)
    )

    if item_type == "edit":
        db.execute(
            "UPDATE pass_films SET title = ? WHERE title = ?",
            (new_name, old_name)
        )

    db.commit()

    await msg.reply_text(
        f"✅ Item renamed successfully!\\n"
        f"Old name: {old_name}\\n"
        f"New name: {new_name}\\n"
        f"Code: {item_id}"
    )


async def shombol_info(update, context):
    msg = update.effective_message

    text = (
        "🌸 Shombol Pass 🌸\n\n"
        "با خرید شومبول پس، به مدت ۷ روز از جوایز ویژه بهره‌مند شو!\n\n"
        "🎁 هر روز: یک کاراکتر تصادفی Secret یا Mythical\n"
        "🎬 جایزه فیلم: شانس روزانه ۵٪ و تضمین در روز هفتم، "
        "در صورت موجود بودن فیلم\n"
        "⏳ مدت اعتبار: ۷ روز\n"
        "💰 قیمت: ۶۰٬۰۰۰ تومان\n\n"
        "برای دریافت جایزه روزانه بنویس: شانس شومبولی"
    )

    keyboard = [[
        InlineKeyboardButton(
            "💳 خرید شومبول پس",
            callback_data="buy_shombol_pass"
        )
    ]]

    await msg.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def buy_shombol_pass_callback(update, context):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(
        "🌸 درگاه پرداخت شومبول پس هنوز فعال نشده است.\n"
        "به‌زودی امکان خرید فراهم می‌شود."
    )


async def shombol_daily(update, context):
    user = update.effective_user
    msg = update.effective_message

    now = int(datetime.now().timestamp())

    cycle = db.execute(
        """
        SELECT id, starts_at, expires_at, film_awarded
        FROM pass_cycles
        WHERE user_id=? AND starts_at<=? AND expires_at>?
        ORDER BY expires_at DESC LIMIT 1
        """,
        (user.id, now, now)
    ).fetchone()

    if not cycle:
        await msg.reply_text(
            "🌸 You don't have an active Shombol Pass!\n"
            "Type شومبول پس to learn more."
        )
        return

    cycle_id, starts_at, expires_at, film_awarded = cycle

    tehran = ZoneInfo("Asia/Tehran")
    today = datetime.now(tehran).date()
    start_day = datetime.fromtimestamp(starts_at, tehran).date()
    pass_day = (today - start_day).days + 1
    claim_date = today.isoformat()

    if pass_day < 1 or pass_day > 7:
        await msg.reply_text("Your Shombol Pass is not in a valid claim period.")
        return

    already_claimed = db.execute(
        "SELECT 1 FROM pass_daily_claims WHERE user_id=? AND claim_date=?",
        (user.id, claim_date)
    ).fetchone()

    if already_claimed:
        await msg.reply_text("🎁 You already claimed today's Shombol reward!")
        return

    available = db.execute("""
        SELECT id, name, photo
        FROM characters
        WHERE rarity IN ('Secret', 'Mythical')
    """).fetchall()

    if not available:
        await msg.reply_text(
            "🌸 No Secret or Mythical characters are available right now."
        )
        return

    character = random.choice(available)
    char_id, name, photo = character

    film = None
    db.execute("BEGIN")

    try:
        db.execute(
            """
            INSERT INTO pass_daily_claims
            (user_id, claim_date, cycle_id, character_id, claimed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user.id, claim_date, cycle_id, char_id, now)
        )

        db.execute(
            """
            INSERT INTO collections (chat_id, user_id, character_id, quantity)
            VALUES (0, ?, ?, 1)
            ON CONFLICT(user_id, character_id)
            DO UPDATE SET quantity = collections.quantity + 1
            """,
            (user.id, char_id)
        )

        should_get_film = (
            film_awarded == 0 and
            (pass_day == 7 or (pass_day <= 6 and random.random() < 0.05))
        )

        if should_get_film:
            films = db.execute(
                "SELECT id, title, file_id FROM pass_films"
            ).fetchall()

            if films:
                film = random.choice(films)
                db.execute(
                    """
                    INSERT INTO pass_film_awards
                    (user_id, cycle_id, film_id, awarded_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user.id, cycle_id, film[0], now)
                )
                db.execute(
                    "UPDATE pass_cycles SET film_awarded=1 WHERE id=?",
                    (cycle_id,)
                )

        db.commit()

    except Exception:
        db.rollback()
        logging.exception("Shombol daily reward failed")
        await msg.reply_text("⚠️ Something went wrong. Please try again later.")
        return

    await msg.reply_photo(
        photo=photo,
        caption=(
            f"🎉 Shombol daily reward!\n"
            f"🌟 {name}\n"
            f"Rarity: {db.execute('SELECT rarity FROM characters WHERE id=?', (char_id,)).fetchone()[0]}\n"
            f"Pass day: {pass_day}/7"
        )
    )

    if film:
        await msg.reply_video(
            video=film[2],
            caption=f"🎬 Congratulations! Your pass film reward: {film[1]}"
        )


async def set_bot_commands(app):
    from telegram import (
        BotCommand,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeAllGroupChats
    )

    commands = [
        BotCommand("start", "Start the bot"),
        BotCommand("claim", "Claim a character"),
        BotCommand("collection", "View your collection"),
        BotCommand("characters", "Browse characters and edits"),
        BotCommand("leaderboard", "Global leaderboard"),
        BotCommand("stats", "View bot statistics"),
        BotCommand("fav", "Add an item to your favorites"),
        BotCommand("event", "Start a limited event"),
        BotCommand("endevent", "End a limited event"),
        BotCommand("eventinfo", "View active events"),

    ]

    await app.bot.set_my_commands(
        commands,
        scope=BotCommandScopeAllPrivateChats()
    )

    await app.bot.set_my_commands(
        commands,
        scope=BotCommandScopeAllGroupChats()
    )
    app.create_task(event_expiry_watcher(app))

async def favorite_command(update, context):
    user = update.effective_user
    msg = update.effective_message

    if not user or not msg:
        return

    if len(context.args) != 1:
        await msg.reply_text("Usage: /fav CODE")
        return

    try:
        character_id = int(context.args[0])
    except ValueError:
        await msg.reply_text("Please enter a valid item code.")
        return

    item = db.execute(
        "SELECT id, name FROM characters WHERE id = ?",
        (character_id,)
    ).fetchone()

    if not item:
        await msg.reply_text(
            f"No character or edit was found with code {character_id}."
        )
        return

    db.execute("""
        CREATE TABLE IF NOT EXISTS favorites (
            user_id INTEGER PRIMARY KEY,
            character_id INTEGER NOT NULL
        )
    """)

    result = db.execute(
        """INSERT INTO favorites (user_id, character_id)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            character_id=excluded.character_id""",
        (user.id, character_id)
    )
    db.commit()

    if result.rowcount:
        await msg.reply_text(
            f"⭐ {item[1]} is now your active favorite!"
        )
    else:
        await msg.reply_text(
            f"⭐ {item[1]} is already in your favorites."
        )


def main():
    app = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(60)
        .read_timeout(60)
        .write_timeout(60)
        .pool_timeout(60)
        .post_init(set_bot_commands)
        .build()
    )

    app.add_handler(InlineQueryHandler(gallery_inline_query))
    app.add_handler(ChosenInlineResultHandler(gallery_chosen_result))



    app.add_handler(MessageHandler(filters.VIDEO & filters.CaptionRegex(r"^/addfilm(?:@\w+)?(?:\s|$)"), add_film), group=0)
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(r"^\s*شانس شومبولی\s*$"),
            shombol_daily
        ),
        group=0
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(r"^\s*شومبول پس\s*$"),
            shombol_info
        ),
        group=0
    )
    app.add_handler(
        CallbackQueryHandler(
            buy_shombol_pass_callback,
            pattern=r"^buy_shombol_pass$"
        )
    )

    app.add_handler(CommandHandler("give", give_character))
    app.add_handler(CommandHandler("rename", rename_item))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("event", start_event))
    app.add_handler(CommandHandler("endevent", endevent))
    app.add_handler(CommandHandler("eventcancel", endevent))
    app.add_handler(CommandHandler("eventinfo", eventinfo))

    app.add_handler(CommandHandler("claim", claim))
    app.add_handler(CommandHandler("rarity", rarity_command))
    app.add_handler(CommandHandler("vip", vip_command))
    app.add_handler(
        CallbackQueryHandler(
            set_rarity_callback,
            pattern=r"^set_rarity:"
        )
    )
    app.add_handler(CommandHandler("collection", collection))
    app.add_handler(CommandHandler("fav", favorite_command))

    app.add_handler(
        CallbackQueryHandler(
            collection_category_callback,
            pattern=r"^colcat\|(GAME|ANIME)$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_source_callback,
            pattern=r"^colsource\|\d+$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_page_callback,
            pattern=r"^colpage\|(prev|next)$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_item_callback,
            pattern=r"^colitem\|\d+$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_back_callback,
            pattern=r"^colback$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_home_callback,
            pattern=r"^colhome$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            collection_item_back_callback,
            pattern=r"^colitemback$"
        )
    )

    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.VIDEO)
            & filters.CaptionRegex(r"^/Addevent(?:@\w+)?(?:\s|$)"),
            add_event_character
        ),
        group=0
    )

    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("characters", show_characters))
    app.add_handler(CommandHandler("stats", bot_stats))
    app.add_handler(CommandHandler("spawn", spawn))
    app.add_handler(CommandHandler("spawnfilm", spawnfilm))
    app.add_handler(CommandHandler("leaderboard", leaderboard))

    app.add_handler(
        MessageHandler(filters.PHOTO & filters.CaptionRegex(r"^/add(?:@\w+)?(?:\s|$)"), add_character),
        group=0
    )

    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND,
            count_messages
        ),
        group=1
    )

    print("Gacha Bot is running!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
