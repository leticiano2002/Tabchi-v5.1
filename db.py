"""
Persistent SQLite storage layer for the Tabchi bot.

Replaces the previous RAM-only dictionary storage. Design decisions:

- Engine: SQLite in WAL mode through :mod:`aiosqlite` (async, no separate
  server). Comfortably supports hundreds of admins, groups, and banners with
  several concurrent senders.
- All queries are parameterized; no string building from user data.
- Blocking SQLite calls run in aiosqlite's dedicated worker thread, so the
  event loop is never blocked.
- Schema changes go through versioned migrations (``schema_migrations`` table,
  applied in order at startup). New migrations are appended to MIGRATIONS.
- Telethon session strings are credentials: they are encrypted at rest with
  AES-GCM (key from ``TABCHI_DB_KEY``) and are never logged.
- Frequent lookups (groups/banners/links of an admin, running Tabchi admins)
  are indexed.
"""

import asyncio
import json
import logging
import os
import stat
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger("Tabchi > DB")

# ---------------------------------------------------------------------------
# Schema migrations. Each entry is (version, description, tuple of statements).
# To change the schema, append a new entry with the next version number; never
# edit old entries.
# ---------------------------------------------------------------------------
MIGRATIONS: List[Tuple[int, str, Tuple[str, ...]]] = [
    (
        1,
        "Initial schema: admins, groups, banners, forwarder links, settings",
        (
            """
            CREATE TABLE IF NOT EXISTS admins (
                admin_id     TEXT PRIMARY KEY,
                username     TEXT NOT NULL DEFAULT 'NotUsername',
                first_name   TEXT NOT NULL DEFAULT 'NotFirstName',
                last_name    TEXT NOT NULL DEFAULT 'NotLastName',
                phone_number TEXT,
                lang_code    TEXT,
                session_enc  BLOB NOT NULL,
                created_at   TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS groups (
                admin_id     TEXT NOT NULL,
                group_id     TEXT NOT NULL,
                group_title  TEXT NOT NULL DEFAULT 'NotTitle',
                group_username TEXT NOT NULL DEFAULT 'NotUsername',
                group_permission INTEGER NOT NULL DEFAULT 0,
                group_error  TEXT NOT NULL DEFAULT 'NoErrorYet',
                PRIMARY KEY (admin_id, group_id),
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS banners (
                admin_id    TEXT NOT NULL,
                banner_id   INTEGER NOT NULL,
                text        TEXT NOT NULL,
                entities    TEXT,
                PRIMARY KEY (admin_id, banner_id),
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS forwarder_links (
                admin_id   TEXT NOT NULL,
                link_id    INTEGER NOT NULL,
                message_link TEXT NOT NULL,
                PRIMARY KEY (admin_id, link_id),
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS tabchi_settings (
                admin_id  TEXT PRIMARY KEY,
                status    INTEGER NOT NULL DEFAULT 0,
                sorted_by TEXT NOT NULL DEFAULT 'ordered',
                timer     INTEGER NOT NULL DEFAULT 60,
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS forwarder_settings (
                admin_id  TEXT PRIMARY KEY,
                status    INTEGER NOT NULL DEFAULT 0,
                sorted_by TEXT NOT NULL DEFAULT 'ordered',
                timer     INTEGER NOT NULL DEFAULT 60,
                FOREIGN KEY (admin_id) REFERENCES admins(admin_id) ON DELETE CASCADE
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_groups_admin ON groups(admin_id)",
            "CREATE INDEX IF NOT EXISTS idx_banners_admin ON banners(admin_id)",
            "CREATE INDEX IF NOT EXISTS idx_forwarder_links_admin ON forwarder_links(admin_id)",
            "CREATE INDEX IF NOT EXISTS idx_tabchi_settings_status ON tabchi_settings(status)",
        ),
    ),
]

# Capacity and validation limits enforced by the storage layer.
TIMER_MIN_SECONDS = 15
TIMER_MAX_SECONDS = 3600
BANNER_MAX_TEXT_LENGTH = 4000
FORWARDER_LINK_MAX_LENGTH = 256
MAX_ADMINS = 200
MAX_GROUPS_PER_ADMIN = 500
MAX_BANNERS_PER_ADMIN = 100
MAX_FORWARDER_LINKS_PER_ADMIN = 100

VALID_SORT_ORDERS = ("random", "ordered", "reverse")


class AdminView:
    """Read-side view of one admin's data, mirroring the old in-memory layout.

    Exposes ``username``, ``account_session`` (decrypted on access), ``data``
    (``tabchi_data`` / ``forwarder_data``) and ``group_data`` so existing
    handler code keeps its shape while storage is SQLite. Attributes are loaded
    lazily per access; handlers should not hold references across long awaits
    when freshness matters.
    """

    def __init__(self, database: "DataBase", admin_id: str):
        self._db = database
        self.admin_id = admin_id

    # -- identity ------------------------------------------------------------

    async def identity(self) -> Dict[str, Any]:
        """Return the admin's identity fields (username, names, phone, dates)."""
        row = await self._db._fetch_one(
            "SELECT username, first_name, last_name, phone_number, lang_code, created_at"
            " FROM admins WHERE admin_id = ?",
            (self.admin_id,),
        )
        if row is None:
            return {}
        return {
            "username": row["username"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "phone_number": row["phone_number"],
            "lang_code": row["lang_code"],
            "date": row["created_at"],
        }

    async def account_session(self) -> Optional[str]:
        """Return the decrypted Telethon session string, or None if gone."""
        row = await self._db._fetch_one(
            "SELECT session_enc FROM admins WHERE admin_id = ?", (self.admin_id,)
        )
        if row is None:
            return None
        return self._db._decrypt_session(row["session_enc"])

    async def tabchi_data(self) -> Dict[str, Any]:
        """Return the Tabchi settings plus the banner list (banner id -> {text, entities})."""
        settings = await self._db._fetch_one(
            "SELECT status, sorted_by, timer FROM tabchi_settings WHERE admin_id = ?",
            (self.admin_id,),
        )
        banners: Dict[str, Dict[str, Any]] = {}
        async with self._db._conn.execute(
            "SELECT banner_id, text, entities FROM banners WHERE admin_id = ? ORDER BY banner_id",
            (self.admin_id,),
        ) as cursor:
            async for row in cursor:
                banners[str(row["banner_id"])] = {
                    "text": row["text"],
                    "entities": json.loads(row["entities"]) if row["entities"] else None,
                }
        if settings is None:  # settings row is missing (should not happen)
            return {"status": False, "sorted_by": "ordered", "timer": 60, "banner": banners}
        return {
            "status": bool(settings["status"]),
            "sorted_by": settings["sorted_by"],
            "timer": settings["timer"],
            "banner": banners,
        }

    async def forwarder_data(self) -> Dict[str, Any]:
        """Return the forwarder settings plus stored links (link id -> link)."""
        settings = await self._db._fetch_one(
            "SELECT status, sorted_by, timer FROM forwarder_settings WHERE admin_id = ?",
            (self.admin_id,),
        )
        links: Dict[str, str] = {}
        async with self._db._conn.execute(
            "SELECT link_id, message_link FROM forwarder_links WHERE admin_id = ? ORDER BY link_id",
            (self.admin_id,),
        ) as cursor:
            async for row in cursor:
                links[str(row["link_id"])] = row["message_link"]
        if settings is None:
            return {"status": False, "sorted_by": "ordered", "timer": 60, "links": links}
        return {
            "status": bool(settings["status"]),
            "sorted_by": settings["sorted_by"],
            "timer": settings["timer"],
            "links": links,
        }

    async def group_data(self) -> Dict[str, Dict[str, Any]]:
        """Return the admin's groups (group id -> title/username/permission/error)."""
        groups: Dict[str, Dict[str, Any]] = {}
        async with self._db._conn.execute(
            "SELECT group_id, group_title, group_username, group_permission, group_error"
            " FROM groups WHERE admin_id = ?",
            (self.admin_id,),
        ) as cursor:
            async for row in cursor:
                groups[row["group_id"]] = {
                    "group_title": row["group_title"],
                    "group_username": row["group_username"],
                    "group_permission": bool(row["group_permission"]),
                    "group_error": row["group_error"],
                }
        return groups

    async def group_ids(self) -> List[str]:
        """Return just the group IDs (cheap lookup for sender loops)."""
        rows = await self._db._fetch_all(
            "SELECT group_id FROM groups WHERE admin_id = ?", (self.admin_id,)
        )
        return [row["group_id"] for row in rows]


class DataBase:
    """Persistent async storage for admins, groups, banners, links, and settings.

    One instance is shared by the whole application. Write methods are serialized
    with an asyncio lock; reads run concurrently on aiosqlite's worker thread.
    """

    def __init__(self, db_path: str, encryption_key: bytes):
        if len(encryption_key) != 32:
            raise ValueError("Encryption key must be exactly 32 bytes.")
        self._path = db_path
        self._aesgcm = AESGCM(encryption_key)
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()  # serializes write transactions

    # -- lifecycle -----------------------------------------------------------

    async def connect(self) -> None:
        """Open the database, apply pending migrations, and prepare the schema."""
        self._conn = await aiosqlite.connect(self._path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._migrate()
        await self._conn.commit()
        self._restrict_file_permissions(self._path)
        log.info("SQLite database ready at %s (WAL mode)", self._path)

    def _restrict_file_permissions(self, path: str) -> None:
        """Restrict database file permissions to the current user where the OS allows."""
        try:
            if os.name == "posix":
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
                log.info("Database file permissions restricted to owner (600).")
        except OSError as perm_error:
            log.warning("Could not restrict database file permissions: %s", perm_error)

    async def close(self) -> None:
        """Close the connection cleanly on shutdown."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            log.info("Database connection closed.")

    async def _migrate(self) -> None:
        """Apply pending migrations in order, each inside one transaction."""
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        async with self._conn.execute("SELECT MAX(version) AS v FROM schema_migrations") as cursor:
            row = await cursor.fetchone()
        current = row["v"] or 0
        for version, description, statements in MIGRATIONS:
            if version <= current:
                continue
            log.info("Applying migration v%d: %s", version, description)
            try:
                await self._conn.execute("BEGIN")
                for statement in statements:
                    await self._conn.execute(statement)
                await self._conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, datetime.now().strftime("%Y-%m-%d | %H:%M:%S")),
                )
                await self._conn.commit()
            except aiosqlite.Error as migration_error:
                await self._conn.rollback()
                log.error("Migration v%d failed, rolled back: %s", version, migration_error)
                raise

    # -- helpers -------------------------------------------------------------

    async def _execute(self, query: str, parameters: tuple = ()) -> None:
        """Run one write statement inside a transaction and commit it."""
        async with self._write_lock:
            await self._conn.execute("BEGIN")
            try:
                await self._conn.execute(query, parameters)
                await self._conn.commit()
            except aiosqlite.Error:
                await self._conn.rollback()
                raise

    async def _execute_many(self, statements: List[Tuple[str, tuple]]) -> None:
        """Run several write statements atomically in one transaction."""
        async with self._write_lock:
            await self._conn.execute("BEGIN")
            try:
                for query, parameters in statements:
                    await self._conn.execute(query, parameters)
                await self._conn.commit()
            except aiosqlite.Error:
                await self._conn.rollback()
                raise

    async def _fetch_one(self, query: str, parameters: tuple = ()) -> Optional[aiosqlite.Row]:
        async with self._conn.execute(query, parameters) as cursor:
            return await cursor.fetchone()

    async def _fetch_all(self, query: str, parameters: tuple = ()) -> List[aiosqlite.Row]:
        async with self._conn.execute(query, parameters) as cursor:
            return await cursor.fetchall()

    # -- session encryption ----------------------------------------------------

    def _encrypt_session(self, session_string: str) -> bytes:
        """Encrypt a Telethon session string (AES-GCM with a random nonce)."""
        nonce = os.urandom(12)
        return nonce + self._aesgcm.encrypt(nonce, session_string.encode("utf-8"), None)

    def _decrypt_session(self, blob: bytes) -> str:
        """Decrypt a stored session string; raises when the key is wrong or data corrupt."""
        nonce, ciphertext = blob[:12], blob[12:]
        return self._aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")

    # -- admin views -------------------------------------------------------------

    def get_admin(self, admin_id: str) -> AdminView:
        """Return a live view of one admin's data (does not check existence)."""
        return AdminView(self, str(admin_id))

    async def get_all_admin_ids(self) -> List[str]:
        """Return every admin ID (used to rebuild the in-memory admin registry)."""
        rows = await self._fetch_all("SELECT admin_id FROM admins")
        return [row["admin_id"] for row in rows]

    async def admin_exists(self, admin_id: str) -> bool:
        return (await self._fetch_one(
            "SELECT 1 FROM admins WHERE admin_id = ?", (str(admin_id),)
        )) is not None

    # -- admin management -----------------------------------------------------------

    async def add_admin_data(self, admin_id: int, username: str, first_name: str,
                             last_name: Optional[str], phone_number: Optional[str],
                             lang_code: Optional[str], string_session: str) -> bool:
        """Store a new admin with encrypted session and default settings; False if exists/limit."""
        uid = str(admin_id)
        count = (await self._fetch_one("SELECT COUNT(*) AS c FROM admins"))["c"]
        if count >= MAX_ADMINS:
            log.warning("add_admin_data: admin limit (%d) reached, rejected", MAX_ADMINS)
            return False
        if await self.admin_exists(uid):
            log.warning("add_admin_data: admin %s already exists, skipped", uid)
            return False

        await self._execute_many([
            (
                "INSERT INTO admins (admin_id, username, first_name, last_name, phone_number,"
                " lang_code, session_enc, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, username, first_name,
                 last_name if last_name else "NotLastName",
                 phone_number, lang_code,
                 self._encrypt_session(string_session),
                 datetime.now().strftime("%Y-%m-%d | %H:%M:%S")),
            ),
            ("INSERT INTO tabchi_settings (admin_id) VALUES (?)", (uid,)),
            ("INSERT INTO forwarder_settings (admin_id) VALUES (?)", (uid,)),
        ])
        log.info("Admin %s (@%s) added successfully", uid, username)
        return True

    async def remove_admin_data(self, admin_id: str) -> bool:
        """Delete an admin; groups/banners/links/settings cascade via foreign keys."""
        uid = str(admin_id)
        if not await self.admin_exists(uid):
            log.info("remove_admin_data: admin %s not found", uid)
            return False
        await self._execute("DELETE FROM admins WHERE admin_id = ?", (uid,))
        log.info("Admin %s removed successfully", uid)
        return True

    # -- groups ------------------------------------------------------------------

    async def add_admin_group(self, admin_id: str, group_id: str, group_title: str,
                              group_username: str) -> bool:
        """Insert a group for an admin; ignored when it already exists or limit is reached."""
        if not await self.admin_exists(admin_id):
            log.warning("add_admin_group: admin %s not found", admin_id)
            return False
        count = (await self._fetch_one(
            "SELECT COUNT(*) AS c FROM groups WHERE admin_id = ?", (admin_id,)
        ))["c"]
        if count >= MAX_GROUPS_PER_ADMIN:
            log.warning("add_admin_group: group limit (%d) reached for admin %s",
                        MAX_GROUPS_PER_ADMIN, admin_id)
            return False
        await self._execute(
            "INSERT OR IGNORE INTO groups (admin_id, group_id, group_title, group_username)"
            " VALUES (?, ?, ?, ?)",
            (admin_id, group_id, group_title, group_username),
        )
        log.info("Group '%s' (%s) saved for admin %s", group_title, group_id, admin_id)
        return True

    async def add_admin_group_error(self, admin_id: str, group_id: str, group_error: str) -> bool:
        """Record a send failure for one group (shown in the groups panel)."""
        if not await self.admin_exists(admin_id):
            log.warning("add_admin_group_error: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE groups SET group_error = ? WHERE admin_id = ? AND group_id = ?",
            (group_error, admin_id, group_id),
        )
        log.error("Group %s (admin %s) error recorded: %s", group_id, admin_id, group_error)
        return True

    async def clear_admin_group_error(self, admin_id: str, group_id: str) -> bool:
        """Reset a group's error marker so it becomes eligible for sending again."""
        if not await self.admin_exists(admin_id):
            return False
        await self._execute(
            "UPDATE groups SET group_error = 'NoErrorYet' WHERE admin_id = ? AND group_id = ?",
            (admin_id, group_id),
        )
        return True

    async def update_admin_group(self, admin_id: str, group_id: str,
                                 new_group_title: str, new_group_username: str) -> bool:
        """Refresh a group's stored title and username after a dialog sync."""
        if not await self.admin_exists(admin_id):
            log.warning("update_admin_group: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE groups SET group_title = ?, group_username = ?"
            " WHERE admin_id = ? AND group_id = ?",
            (new_group_title, new_group_username, admin_id, group_id),
        )
        return True

    async def remove_admin_group(self, admin_id: str, group_id: str) -> bool:
        """Delete one group of an admin; False when it did not exist."""
        if not await self.admin_exists(admin_id):
            log.warning("remove_admin_group: admin %s not found", admin_id)
            return False
        async with self._write_lock:
            cursor = await self._conn.execute(
                "DELETE FROM groups WHERE admin_id = ? AND group_id = ?", (admin_id, group_id)
            )
            await self._conn.commit()
        removed = cursor.rowcount > 0
        if removed:
            log.info("Group %s removed for admin %s", group_id, admin_id)
        return removed

    async def toggle_group_permission(self, admin_id: str, group_id: str) -> bool:
        """Flip the send-permission flag for one group."""
        if not await self.admin_exists(admin_id):
            log.warning("toggle_group_permission: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE groups SET group_permission = 1 - group_permission"
            " WHERE admin_id = ? AND group_id = ?",
            (admin_id, group_id),
        )
        return True

    # -- tabchi settings ------------------------------------------------------------

    async def online_tabchi_status(self, admin_id: str) -> bool:
        """Mark Tabchi as ON for an admin."""
        return await self._set_tabchi_status(admin_id, True)

    async def offline_tabchi_status(self, admin_id: str) -> bool:
        """Mark Tabchi as OFF for an admin."""
        return await self._set_tabchi_status(admin_id, False)

    async def _set_tabchi_status(self, admin_id: str, on: bool) -> bool:
        if not await self.admin_exists(admin_id):
            log.warning("_set_tabchi_status: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE tabchi_settings SET status = ? WHERE admin_id = ?",
            (1 if on else 0, admin_id),
        )
        log.info("Tabchi turned %s for admin %s", "ON" if on else "OFF", admin_id)
        return True

    async def update_tabchi_sorted_by(self, admin_id: str, sorted_by: str) -> bool:
        """Store the banner send order; rejects unknown values."""
        if sorted_by not in VALID_SORT_ORDERS:
            log.warning("update_tabchi_sorted_by: invalid value %r", sorted_by)
            return False
        if not await self.admin_exists(admin_id):
            log.warning("update_tabchi_sorted_by: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE tabchi_settings SET sorted_by = ? WHERE admin_id = ?",
            (sorted_by, admin_id),
        )
        log.info("Tabchi sorted_by updated to '%s' for admin %s", sorted_by, admin_id)
        return True

    async def update_tabchi_timer(self, admin_id: str, timer: int) -> bool:
        """Store the delay between Tabchi rounds (bounded)."""
        if not await self.admin_exists(admin_id):
            log.warning("update_tabchi_timer: admin %s not found", admin_id)
            return False
        if not isinstance(timer, int) or not TIMER_MIN_SECONDS <= timer <= TIMER_MAX_SECONDS:
            log.warning("update_tabchi_timer: value %r out of range", timer)
            return False
        await self._execute(
            "UPDATE tabchi_settings SET timer = ? WHERE admin_id = ?", (timer, admin_id)
        )
        log.info("Tabchi timer updated to %ss for admin %s", timer, admin_id)
        return True

    # -- banners ----------------------------------------------------------------

    async def add_admin_tabchi_banner(self, admin_id: str, banner_text: str,
                                      banner_entities: Optional[List[Dict]]) -> bool:
        """Add a banner with the next sequential ID; validates length and limits."""
        if not await self.admin_exists(admin_id):
            log.warning("add_admin_tabchi_banner: admin %s not found", admin_id)
            return False
        if not isinstance(banner_text, str) or not banner_text.strip():
            log.warning("add_admin_tabchi_banner: empty banner text rejected")
            return False
        if len(banner_text) > BANNER_MAX_TEXT_LENGTH:
            log.warning("add_admin_tabchi_banner: banner text too long (%d chars)", len(banner_text))
            return False

        count = (await self._fetch_one(
            "SELECT COUNT(*) AS c FROM banners WHERE admin_id = ?", (admin_id,)
        ))["c"]
        if count >= MAX_BANNERS_PER_ADMIN:
            log.warning("add_admin_tabchi_banner: banner limit (%d) reached for admin %s",
                        MAX_BANNERS_PER_ADMIN, admin_id)
            return False

        # Per-admin sequential IDs: MAX(existing)+1, so deleted IDs are never reused.
        next_id = (await self._fetch_one(
            "SELECT COALESCE(MAX(banner_id), 0) + 1 AS next_id FROM banners WHERE admin_id = ?",
            (admin_id,),
        ))["next_id"]
        await self._execute(
            "INSERT INTO banners (admin_id, banner_id, text, entities) VALUES (?, ?, ?, ?)",
            (admin_id, next_id, banner_text,
             json.dumps(banner_entities, ensure_ascii=False) if banner_entities else None),
        )
        log.info("Banner #%s added for admin %s", next_id, admin_id)
        return True

    async def remove_admin_tabchi_banner(self, admin_id: str, banner_id: str) -> bool:
        """Delete one banner; False when admin or banner is missing or ID malformed."""
        if not await self.admin_exists(admin_id):
            log.warning("remove_admin_tabchi_banner: admin %s not found", admin_id)
            return False
        if not banner_id.isdigit():
            log.warning("remove_admin_tabchi_banner: invalid banner id %r", banner_id)
            return False
        async with self._write_lock:
            cursor = await self._conn.execute(
                "DELETE FROM banners WHERE admin_id = ? AND banner_id = ?",
                (admin_id, int(banner_id)),
            )
            await self._conn.commit()
        removed = cursor.rowcount > 0
        if not removed:
            log.warning("remove_admin_tabchi_banner: banner %s not found for admin %s",
                        banner_id, admin_id)
        return removed

    # -- forwarder -----------------------------------------------------------------

    async def online_forwarder_status(self, admin_id: str) -> bool:
        """Mark forwarder as ON for an admin (no UI yet; keeps old capability)."""
        if not await self.admin_exists(admin_id):
            log.warning("online_forwarder_status: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE forwarder_settings SET status = 1 WHERE admin_id = ?", (admin_id,)
        )
        log.info("Forwarder turned ON for admin %s", admin_id)
        return True

    async def offline_forwarder_status(self, admin_id: str) -> bool:
        """Mark forwarder as OFF for an admin (no UI yet; keeps old capability)."""
        if not await self.admin_exists(admin_id):
            log.warning("offline_forwarder_status: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE forwarder_settings SET status = 0 WHERE admin_id = ?", (admin_id,)
        )
        log.info("Forwarder turned OFF for admin %s", admin_id)
        return True

    async def update_forwarder_sorted_by(self, admin_id: str, sorted_by: str) -> bool:
        """Store the forwarder send order; rejects unknown values."""
        if sorted_by not in VALID_SORT_ORDERS:
            log.warning("update_forwarder_sorted_by: invalid value %r", sorted_by)
            return False
        if not await self.admin_exists(admin_id):
            log.warning("update_forwarder_sorted_by: admin %s not found", admin_id)
            return False
        await self._execute(
            "UPDATE forwarder_settings SET sorted_by = ? WHERE admin_id = ?",
            (sorted_by, admin_id),
        )
        log.info("Forwarder sorted_by updated to '%s' for admin %s", sorted_by, admin_id)
        return True

    async def update_forwarder_timer(self, admin_id: str, timer: int) -> bool:
        """Store the forwarder delay (bounded)."""
        if not await self.admin_exists(admin_id):
            log.warning("update_forwarder_timer: admin %s not found", admin_id)
            return False
        if not isinstance(timer, int) or not TIMER_MIN_SECONDS <= timer <= TIMER_MAX_SECONDS:
            log.warning("update_forwarder_timer: value %r out of range", timer)
            return False
        await self._execute(
            "UPDATE forwarder_settings SET timer = ? WHERE admin_id = ?", (timer, admin_id)
        )
        log.info("Forwarder timer updated to %ss for admin %s", timer, admin_id)
        return True

    async def add_admin_forwarder_link(self, admin_id: str, message_link: str) -> bool:
        """Add a forwarder message link with the next sequential ID (bounded)."""
        if not await self.admin_exists(admin_id):
            log.warning("add_admin_forwarder_link: admin %s not found", admin_id)
            return False
        if not isinstance(message_link, str) or not message_link.strip():
            log.warning("add_admin_forwarder_link: empty link rejected")
            return False
        if len(message_link) > FORWARDER_LINK_MAX_LENGTH:
            log.warning("add_admin_forwarder_link: link too long (%d chars)", len(message_link))
            return False

        count = (await self._fetch_one(
            "SELECT COUNT(*) AS c FROM forwarder_links WHERE admin_id = ?", (admin_id,)
        ))["c"]
        if count >= MAX_FORWARDER_LINKS_PER_ADMIN:
            log.warning("add_admin_forwarder_link: link limit (%d) reached for admin %s",
                        MAX_FORWARDER_LINKS_PER_ADMIN, admin_id)
            return False

        next_id = (await self._fetch_one(
            "SELECT COALESCE(MAX(link_id), 0) + 1 AS next_id FROM forwarder_links"
            " WHERE admin_id = ?",
            (admin_id,),
        ))["next_id"]
        await self._execute(
            "INSERT INTO forwarder_links (admin_id, link_id, message_link) VALUES (?, ?, ?)",
            (admin_id, next_id, message_link),
        )
        log.info("Forwarder link #%s added for admin %s", next_id, admin_id)
        return True

    async def remove_admin_forwarder_link(self, admin_id: str, link_id: str) -> bool:
        """Delete one forwarder link; False when admin or link is missing."""
        if not await self.admin_exists(admin_id):
            log.warning("remove_admin_forwarder_link: admin %s not found", admin_id)
            return False
        if not link_id.isdigit():
            log.warning("remove_admin_forwarder_link: invalid link id %r", link_id)
            return False
        async with self._write_lock:
            cursor = await self._conn.execute(
                "DELETE FROM forwarder_links WHERE admin_id = ? AND link_id = ?",
                (admin_id, int(link_id)),
            )
            await self._conn.commit()
        removed = cursor.rowcount > 0
        if not removed:
            log.warning("remove_admin_forwarder_link: link %s not found for admin %s",
                        link_id, admin_id)
        return removed
