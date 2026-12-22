import os
import sqlite3
import random
import logging
import re
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import jdatetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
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
        "Every 100 group messages, a character appears automatically.\n"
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
        "✅ ۷ روز به شومبول پس کاربر اضافه شد.\\n"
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


async def show_characters(update, context):
    if update.effective_user.id != OWNER_ID:
        return

    rows = db.execute(
        "SELECT id, name FROM characters ORDER BY id"
    ).fetchall()

    if not rows:
        await update.message.reply_text("No characters yet!")
        return

    result = "👑 CHARACTER DATABASE\n\n"
    for char_id, name in rows:
        result += f"ID: {char_id} | {name}\n"

    await update.message.reply_text(result)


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


async def add_character(update, context):
    user = update.effective_user
    msg = update.message

    if user.id != OWNER_ID:

        return

    match = re.match(
        r"/add(?:@\w+)?\s+(.+)",
        msg.caption or "",
        re.IGNORECASE
    )

    if not match:
        await msg.reply_text(
            "Send a photo with caption:\n/add CharacterName [Rarity]"
        )
        return

    parts = match.group(1).strip().rsplit(maxsplit=1)

    valid_rarities = [
        "Common",
        "Uncommon",
        "Rare",
        "Epic",
        "Legendary",
        "Mythical",
        "Secret"
    ]

    if len(parts) == 2 and parts[-1].lower() in [
        r.lower() for r in valid_rarities
    ]:
        name = parts[0]
        rarity = next(
            r for r in valid_rarities
            if r.lower() == parts[-1].lower()
        )
    else:
        name = match.group(1).strip()
        rarity = "Common"

    photo = msg.photo[-1].file_id

    db.execute(
        "INSERT INTO characters (name, photo, rarity) VALUES (?, ?, ?)",
        (name, photo, rarity)
    )
    db.commit()

    await msg.reply_text(
        f"✅ Character added: {name}\n"
        f"🌟 Rarity: {rarity}"
    )

def choose_character():
    rarities = db.execute("""
        SELECT rarity, weight
        FROM rarity_weights
        WHERE weight > 0
    """).fetchall()

    available = []

    for rarity, weight in rarities:
        characters = db.execute(
            "SELECT id, name, photo FROM characters WHERE rarity = ?",
            (rarity,)
        ).fetchall()

        if characters:
            available.append((rarity, weight, characters))

    if not available:
        return None

    selected = random.choices(
        available,
        weights=[item[1] for item in available],
        k=1
    )[0]

    return random.choice(selected[2])
    if not rows:
        return None

    chosen = random.choices(
        rows,
        weights=[row[3] for row in rows],
        k=1
    )[0]

    return chosen[0], chosen[1], chosen[2]
async def send_character(context, chat_id, character):
    char_id, name, photo = character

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
                sent_message = await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=(
                        "✨ A NEW CHARACTER APPEARED! ✨\n\n"
                        "🌸 A mysterious character has appeared!\n\n"
                        f"Rarity: {rarity.lower()}\n\n"
                        "Use /claim YourGuess to catch it!"
                    )
                )

                db.execute(
                    "UPDATE spawns SET message_id=? WHERE id=?",
                    (sent_message.message_id, spawn_id)
                )
                db.commit()

                return True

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


async def claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id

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
        if typed_name.casefold() == name.casefold():
            selected = (spawn_id, character_id, name)
            break

    if selected is None:
        await update.message.reply_text(
            "❌ No available character with that name!"
        )
        return

    spawn_id, character_id, name = selected

    result = db.execute(
        """
        INSERT OR IGNORE INTO collections
        (chat_id, user_id, character_id)
        VALUES (?, ?, ?)
        """,
        (chat_id, user.id, character_id)
    )

    if result.rowcount == 0:
        await update.message.reply_text(
            "🌸 You already own this character!"
        )
        return

    db.execute(
        "UPDATE spawns SET claimed_by=? WHERE id=?",
        (user.id, spawn_id)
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
    db.commit()

    await update.message.reply_text(
        f"🎉 {user.first_name} caught {name}!\n"
        "✨ Added to your collection!"
    )


async def collection(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user_id = update.effective_user.id

    rows = db.execute("""
        SELECT DISTINCT characters.id, characters.name
        FROM collections
        JOIN characters
        ON characters.id = collections.character_id
        WHERE collections.user_id=?
        ORDER BY characters.name
    """, (user_id,)).fetchall()

    if not rows:
        await update.message.reply_text("📦 Your collection is empty!")
        return

    keyboard = [
        [InlineKeyboardButton("CHARACTERS", callback_data="my_characters")]
    ]

    text = (
        "🌸 YOUR GACHA COLLECTION 🌸\n\n"
        f"Total characters: {len(rows)}\n\n"
        "Press CHARACTERS to view your characters."
    )

    await update.message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def show_collection_characters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id

    rows = db.execute("""
        SELECT DISTINCT characters.name, characters.photo
        FROM collections
        JOIN characters
        ON characters.id = collections.character_id
        WHERE collections.user_id=?
        ORDER BY characters.name
    """, (user_id,)).fetchall()

    if not rows:
        await query.message.reply_text("📦 Your collection is empty!")
        return

    context.user_data["collection_rows"] = rows
    context.user_data["collection_index"] = 0

    await show_collection_page(query.message, context, user_id)

async def count_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    chat_id = update.effective_chat.id

    if not msg or not msg.from_user:
        return

    if msg.from_user.is_bot:
        return

    if (msg.caption or "").lower().startswith("/add"):
        return

    db.execute(
        "INSERT OR IGNORE INTO groups_data (chat_id) VALUES (?)",
        (chat_id,)
    )

    row = db.execute(
        "SELECT counter FROM groups_data WHERE chat_id=?",
        (chat_id,)
    ).fetchone()

    counter = row[0] + 1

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

        await send_character(context, chat_id, chosen)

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
    "Secret"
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
    msg = update.message
    user = update.effective_user

    if user.id != OWNER_ID:
        return

    if not msg or not msg.video:
        return

    match = re.match(
        r"/addfilm(?:@\w+)?\s+(.+)",
        msg.caption or "",
        re.IGNORECASE
    )

    if not match:
        await msg.reply_text("Send a video with caption:\n/addfilm FilmName")
        return

    title = match.group(1).strip()

    file_id = msg.video.file_id

    db.execute(
        "INSERT INTO pass_films (title, file_id) VALUES (?, ?)",
        (title, file_id)
    )
    db.commit()

    await msg.reply_text(f"🎬 Film added successfully: {title}")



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

    available = db.execute(
        """
        SELECT id, name, photo
        FROM characters c
        WHERE c.rarity IN ('Secret', 'Mythical')
        AND NOT EXISTS (
            SELECT 1 FROM collections col
            WHERE col.user_id=? AND col.character_id=c.id
        )
        """,
        (user.id,)
    ).fetchall()

    if not available:
        await msg.reply_text(
            "🌸 You already own every Secret and Mythical character! "
            "Please wait until new characters are added."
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
            INSERT INTO collections (chat_id, user_id, character_id)
            VALUES (0, ?, ?)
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
        BotCommand("characters", "View all characters"),
        BotCommand("leaderboard", "Global leaderboard"),
        BotCommand("stats", "View bot statistics"),
    ]

    await app.bot.set_my_commands(
        commands,
        scope=BotCommandScopeAllPrivateChats()
    )

    await app.bot.set_my_commands(
        commands,
        scope=BotCommandScopeAllGroupChats()
    )
def main():
    app = Application.builder().token(TOKEN).post_init(set_bot_commands).build()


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

    app.add_handler(CommandHandler("start", start))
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

    app.add_handler(
        CallbackQueryHandler(
            show_collection_characters,
            pattern="^my_characters$"
        )
    )

    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CommandHandler("characters", show_characters))
    app.add_handler(CommandHandler("stats", bot_stats))
    app.add_handler(CommandHandler("spawn", spawn))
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
    app.run_polling()


if __name__ == "__main__":
    main()
