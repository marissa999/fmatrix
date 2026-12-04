"""
Database management for Matrix <-> ListenBrainz/Discogs account links
"""

import logging
from typing import Optional
import aiosqlite

logger = logging.getLogger(__name__)


class Database:
    """SQLite database for storing user mappings."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.db: aiosqlite.Connection = None

    async def init(self):
        """Initialize the database with required tables."""
        self.db = await aiosqlite.connect(self.db_path)

        await self.db.execute("PRAGMA journal_mode = WAL")
        await self.db.execute("PRAGMA synchronous = NORMAL")
        await self.db.execute("PRAGMA temp_store = MEMORY")

        await self.db.executescript("""
            CREATE TABLE IF NOT EXISTS listenbrainz_users (
                matrix_user_id TEXT PRIMARY KEY,
                listenbrainz_username TEXT UNIQUE NOT NULL COLLATE NOCASE,
                listenbrainz_token TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS discogs_mappings (
                matrix_user_id TEXT PRIMARY KEY,
                discogs_username TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS room_settings (
                room_id TEXT PRIMARY KEY,
                setting_name TEXT NOT NULL,
                setting_value TEXT,
                UNIQUE(room_id, setting_name)
            );

            CREATE INDEX IF NOT EXISTS idx_discogs_mappings_username
                ON discogs_mappings(discogs_username);

            -- Caches and pending auth tokens from earlier versions of the
            -- bot are no longer used; drop them if they are still around.
            DROP TABLE IF EXISTS stats_cache;
            DROP TABLE IF EXISTS playcount_cache;
            DROP TABLE IF EXISTS auth_tokens;
        """)

        await self.db.commit()
        logger.info(f"Database initialized at {self.db_path}")

    async def close(self):
        """Close the database connection."""
        if self.db:
            await self.db.close()

    async def link_user(
        self, matrix_user_id: str, username: str, token: Optional[str] = None
    ) -> bool:
        """Link a Matrix user to a ListenBrainz account.

        A stored token is kept when re-linking to the same account and
        cleared when linking to a different one (it would belong to the old
        account). If token is given, it is stored.
        """
        try:
            # Enforce one-to-one: displace any other Matrix user linked to this account.
            cursor = await self.db.execute(
                "SELECT matrix_user_id FROM listenbrainz_users "
                "WHERE listenbrainz_username = ? AND matrix_user_id != ?",
                (username, matrix_user_id)
            )
            displaced = await cursor.fetchone()
            if displaced:
                logger.warning(
                    "Displacing existing link: matrix_user=%s was linked to listenbrainz=%s",
                    displaced[0], username
                )
                await self.db.execute(
                    "DELETE FROM listenbrainz_users WHERE matrix_user_id = ?",
                    (displaced[0],)
                )
            await self.db.execute(
                """
                INSERT INTO listenbrainz_users
                (matrix_user_id, listenbrainz_username, listenbrainz_token, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(matrix_user_id) DO UPDATE SET
                    listenbrainz_token = CASE
                        WHEN excluded.listenbrainz_token IS NOT NULL
                            THEN excluded.listenbrainz_token
                        WHEN listenbrainz_username = excluded.listenbrainz_username
                            THEN listenbrainz_token
                        ELSE NULL
                    END,
                    listenbrainz_username = excluded.listenbrainz_username,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (matrix_user_id, username, token)
            )
            await self.db.commit()
            return True
        except Exception as e:
            logger.error(f"Error linking user: {e}")
            await self.db.rollback()
            return False

    async def get_listenbrainz_username(self, matrix_user_id: str) -> Optional[str]:
        """Get the ListenBrainz username for a Matrix user."""
        cursor = await self.db.execute(
            "SELECT listenbrainz_username FROM listenbrainz_users WHERE matrix_user_id = ?",
            (matrix_user_id,)
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def get_listenbrainz_token(self, matrix_user_id: str) -> Optional[str]:
        """Get the stored ListenBrainz user token for a Matrix user."""
        cursor = await self.db.execute(
            "SELECT listenbrainz_token FROM listenbrainz_users WHERE matrix_user_id = ?",
            (matrix_user_id,)
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def clear_listenbrainz_token(self, matrix_user_id: str) -> bool:
        """Forget the stored ListenBrainz user token for a Matrix user."""
        try:
            await self.db.execute(
                "UPDATE listenbrainz_users SET listenbrainz_token = NULL, "
                "updated_at = CURRENT_TIMESTAMP WHERE matrix_user_id = ?",
                (matrix_user_id,)
            )
            await self.db.commit()
            return True
        except Exception as e:
            logger.error(f"Error clearing token: {e}")
            return False

    async def get_all_users_in_room(self, room_id: str, matrix_users: list) -> dict:
        """Get ListenBrainz usernames for the given Matrix users."""
        if not matrix_users:
            return {}
        placeholders = ','.join(['?' for _ in matrix_users])
        query = (
            "SELECT matrix_user_id, listenbrainz_username FROM listenbrainz_users "
            f"WHERE matrix_user_id IN ({placeholders})"
        )
        cursor = await self.db.execute(query, matrix_users)
        rows = await cursor.fetchall()
        return {row[0]: row[1] for row in rows}

    async def optimize(self):
        """Run SQLite maintenance to reduce bloat and improve query planning."""
        await self.db.execute("PRAGMA optimize")
        await self.db.execute("ANALYZE")
        await self.db.commit()
        # VACUUM cannot run inside a transaction; commit first then execute outside one.
        await self.db.execute("VACUUM")

    # Discogs-related methods
    async def link_discogs_user(self, matrix_user_id: str, discogs_username: str) -> bool:
        """Link a Matrix user to a Discogs account."""
        try:
            await self.db.execute(
                """
                INSERT OR REPLACE INTO discogs_mappings
                (matrix_user_id, discogs_username, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                """,
                (matrix_user_id, discogs_username)
            )
            await self.db.commit()
            return True
        except Exception as e:
            logger.error(f"Error linking Discogs user: {e}")
            return False

    async def get_discogs_username(self, matrix_user_id: str) -> Optional[str]:
        """Get the Discogs username for a Matrix user."""
        cursor = await self.db.execute(
            "SELECT discogs_username FROM discogs_mappings WHERE matrix_user_id = ?",
            (matrix_user_id,)
        )
        row = await cursor.fetchone()
        return row[0] if row else None

    async def unlink_discogs_user(self, matrix_user_id: str) -> bool:
        """Unlink a Matrix user from their Discogs account."""
        try:
            await self.db.execute(
                "DELETE FROM discogs_mappings WHERE matrix_user_id = ?",
                (matrix_user_id,)
            )
            await self.db.commit()
            return True
        except Exception as e:
            logger.error(f"Error unlinking Discogs user: {e}")
            return False
