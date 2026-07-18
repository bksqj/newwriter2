import aiosqlite

DB_PATH = "news_bot.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    username TEXT PRIMARY KEY,
    added_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS processed_posts (
    channel_username TEXT NOT NULL,
    post_key TEXT NOT NULL,
    PRIMARY KEY (channel_username, post_key)
);

CREATE TABLE IF NOT EXISTS gemini_usage (
    day TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    warned INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(_SCHEMA)
        await db.commit()


async def add_channel(username: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute("INSERT INTO channels (username) VALUES (?)", (username,))
            await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False


async def remove_channel(username: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("DELETE FROM channels WHERE username = ?", (username,))
        await db.commit()
        return cursor.rowcount > 0


async def list_channels() -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT username FROM channels ORDER BY added_at")
        rows = await cursor.fetchall()
        return [row[0] for row in rows]


async def is_processed(channel_username: str, post_key: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT 1 FROM processed_posts WHERE channel_username = ? AND post_key = ?",
            (channel_username, post_key),
        )
        return await cursor.fetchone() is not None


async def mark_processed(channel_username: str, post_key: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO processed_posts (channel_username, post_key) VALUES (?, ?)",
            (channel_username, post_key),
        )
        await db.commit()


async def count_by_channel() -> list[tuple[str, int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT channel_username, COUNT(*) FROM processed_posts "
            "GROUP BY channel_username ORDER BY COUNT(*) DESC"
        )
        return await cursor.fetchall()


async def increment_gemini_usage(day: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO gemini_usage (day, count) VALUES (?, 1) "
            "ON CONFLICT(day) DO UPDATE SET count = count + 1",
            (day,),
        )
        await db.commit()
        cursor = await db.execute("SELECT count FROM gemini_usage WHERE day = ?", (day,))
        row = await cursor.fetchone()
        return row[0]


async def get_gemini_usage(day: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT count FROM gemini_usage WHERE day = ?", (day,))
        row = await cursor.fetchone()
        return row[0] if row else 0


async def is_paused() -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT value FROM bot_state WHERE key = 'paused'")
        row = await cursor.fetchone()
        return bool(row and row[0] == "1")


async def set_paused(value: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO bot_state (key, value) VALUES ('paused', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("1" if value else "0",),
        )
        await db.commit()
