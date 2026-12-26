"""基于 SQLite 的持久化存储层（保存在 context['data_dir'] 中）。"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from tgto_client import normalize_title


ACTIVE_STATUSES = ("requested", "transferred", "watching")


class BotStorage:
    """管理 Telegram 游标、入库去重记录、用户订阅与回调短码缓存。"""

    def __init__(self, data_dir: str | Path) -> None:
        self._db_path = Path(data_dir) / "bot_state.sqlite3"
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv_state (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                tg_user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                last_chat_id TEXT NOT NULL DEFAULT '',
                dm_unreachable INTEGER NOT NULL DEFAULT 0,
                last_seen_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS whitelist (
                tg_user_id TEXT PRIMARY KEY,
                note TEXT NOT NULL DEFAULT '',
                added_by TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS seen_ingests (
                unique_key TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                title_fingerprint TEXT NOT NULL DEFAULT '',
                origin TEXT NOT NULL,
                title TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_seen_ingests_fp ON seen_ingests(fingerprint);
            CREATE INDEX IF NOT EXISTS idx_seen_ingests_tfp ON seen_ingests(title_fingerprint);

            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_user_id TEXT NOT NULL,
                tg_username TEXT NOT NULL DEFAULT '',
                tg_chat_id TEXT NOT NULL,
                tmdb_id INTEGER,
                media_type TEXT NOT NULL DEFAULT 'movie',
                title TEXT NOT NULL,
                normalized_title TEXT NOT NULL,
                year TEXT NOT NULL DEFAULT '',
                poster_url TEXT NOT NULL DEFAULT '',
                season INTEGER,
                status TEXT NOT NULL DEFAULT 'watching',
                last_checked_at INTEGER NOT NULL DEFAULT 0,
                last_notified_fp TEXT NOT NULL DEFAULT '',
                last_note TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_subs_status ON subscriptions(status);
            CREATE INDEX IF NOT EXISTS idx_subs_user ON subscriptions(tg_user_id);
            CREATE INDEX IF NOT EXISTS idx_subs_tmdb ON subscriptions(tmdb_id);

            CREATE TABLE IF NOT EXISTS action_cache (
                token TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                owner_user_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_cache_exp ON action_cache(expires_at);
            """
        )
        self._conn.commit()

    # ---------- KV State ----------

    def get_kv(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT v FROM kv_state WHERE k = ?", (key,)).fetchone()
        return str(row["v"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        now = int(time.time())
        self._conn.execute(
            "INSERT INTO kv_state(k, v, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at",
            (key, str(value), now),
        )
        self._conn.commit()

    def get_update_offset(self) -> int | None:
        val = self.get_kv("tg_update_offset", "")
        return int(val) if val.isdigit() else None

    def set_update_offset(self, offset: int) -> None:
        self.set_kv("tg_update_offset", str(int(offset)))

    # ---------- Users & Dynamic Whitelist ----------

    def touch_user(self, tg_user_id: str, username: str, first_name: str, chat_id: str) -> None:
        now = int(time.time())
        self._conn.execute(
            """
            INSERT INTO users(tg_user_id, username, first_name, last_chat_id, dm_unreachable, last_seen_at)
            VALUES(?, ?, ?, ?, 0, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_chat_id = excluded.last_chat_id,
                dm_unreachable = 0,
                last_seen_at = excluded.last_seen_at
            """,
            (str(tg_user_id), username or "", first_name or "", str(chat_id), now),
        )
        self._conn.commit()

    def mark_user_dm_unreachable(self, tg_user_id: str) -> None:
        now = int(time.time())
        self._conn.execute(
            """
            INSERT INTO users(tg_user_id, username, first_name, last_chat_id, dm_unreachable, last_seen_at)
            VALUES(?, '', '', ?, 1, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET dm_unreachable = 1
            """,
            (str(tg_user_id), str(tg_user_id), now),
        )
        self._conn.commit()

    def is_user_dm_unreachable(self, tg_user_id: str) -> bool:
        row = self._conn.execute(
            "SELECT dm_unreachable FROM users WHERE tg_user_id = ?",
            (str(tg_user_id),),
        ).fetchone()
        return bool(row and int(row["dm_unreachable"]) == 1)

    def get_user(self, tg_user_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM users WHERE tg_user_id = ?", (str(tg_user_id),)).fetchone()
        return dict(row) if row else None

    def is_whitelisted(self, tg_user_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM whitelist WHERE tg_user_id = ? LIMIT 1",
            (str(tg_user_id),),
        ).fetchone()
        return row is not None

    def add_whitelist(self, tg_user_id: str, added_by: str = "", note: str = "") -> bool:
        now = int(time.time())
        cur = self._conn.execute(
            """
            INSERT INTO whitelist(tg_user_id, note, added_by, created_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(tg_user_id) DO UPDATE SET
                note = CASE WHEN excluded.note != '' THEN excluded.note ELSE whitelist.note END,
                added_by = excluded.added_by
            """,
            (str(tg_user_id), note[:200], str(added_by), now),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def remove_whitelist(self, tg_user_id: str) -> bool:
        cur = self._conn.execute("DELETE FROM whitelist WHERE tg_user_id = ?", (str(tg_user_id),))
        self._conn.commit()
        return cur.rowcount > 0

    def list_whitelist(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT w.tg_user_id, w.note, w.added_by, w.created_at,
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.first_name, '') AS first_name
            FROM whitelist w
            LEFT JOIN users u ON u.tg_user_id = w.tg_user_id
            ORDER BY w.created_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- Seen Ingests (Dual Fingerprint) ----------

    def is_ingest_seen(self, unique_key: str, fingerprint: str, title_fingerprint: str = "") -> bool:
        if title_fingerprint:
            row = self._conn.execute(
                """
                SELECT 1 FROM seen_ingests
                WHERE unique_key = ? OR fingerprint = ? OR title_fingerprint = ? OR fingerprint = ?
                LIMIT 1
                """,
                (unique_key, fingerprint, title_fingerprint, title_fingerprint),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT 1 FROM seen_ingests WHERE unique_key = ? OR fingerprint = ? LIMIT 1",
                (unique_key, fingerprint),
            ).fetchone()
        return row is not None

    def mark_ingest_seen(
        self,
        unique_key: str,
        fingerprint: str,
        origin: str,
        title: str,
        title_fingerprint: str = "",
    ) -> None:
        now = int(time.time())
        self._conn.execute(
            """
            INSERT OR IGNORE INTO seen_ingests(unique_key, fingerprint, title_fingerprint, origin, title, created_at)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (unique_key, fingerprint, title_fingerprint or fingerprint, origin, title, now),
        )
        self._conn.commit()

    def prune_old_seen(self, max_rows: int = 5000) -> None:
        count_row = self._conn.execute("SELECT COUNT(*) AS c FROM seen_ingests").fetchone()
        if count_row and int(count_row["c"]) > max_rows:
            self._conn.execute(
                """
                DELETE FROM seen_ingests WHERE unique_key IN (
                    SELECT unique_key FROM seen_ingests ORDER BY created_at ASC LIMIT ?
                )
                """,
                (int(count_row["c"]) - max_rows,),
            )
            self._conn.commit()

    # ---------- Subscriptions ----------

    def find_user_subscription(
        self,
        tg_user_id: str,
        tmdb_id: int | None,
        media_type: str,
        title: str,
        season: int | None = None,
    ) -> dict[str, Any] | None:
        if tmdb_id is not None:
            row = self._conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE tg_user_id = ? AND tmdb_id = ? AND media_type = ?
                  AND COALESCE(season, 0) = COALESCE(?, 0)
                  AND status != 'cancelled'
                ORDER BY id DESC LIMIT 1
                """,
                (str(tg_user_id), int(tmdb_id), media_type, season),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE tg_user_id = ? AND normalized_title = ? AND media_type = ?
                  AND COALESCE(season, 0) = COALESCE(?, 0)
                  AND status != 'cancelled'
                ORDER BY id DESC LIMIT 1
                """,
                (str(tg_user_id), normalize_title(title), media_type, season),
            ).fetchone()
        return dict(row) if row else None

    def create_subscription(
        self,
        tg_user_id: str,
        tg_username: str,
        tg_chat_id: str,
        tmdb_id: int | None,
        media_type: str,
        title: str,
        year: str = "",
        poster_url: str = "",
        season: int | None = None,
        status: str = "watching",
    ) -> tuple[dict[str, Any], bool]:
        """创建订阅；若已存在未取消的相同订阅则返回 (现有记录, False)。"""
        existing = self.find_user_subscription(tg_user_id, tmdb_id, media_type, title, season)
        if existing:
            return existing, False
        now = int(time.time())
        cur = self._conn.execute(
            """
            INSERT INTO subscriptions(
                tg_user_id, tg_username, tg_chat_id, tmdb_id, media_type,
                title, normalized_title, year, poster_url, season,
                status, last_checked_at, last_notified_fp, last_note, created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, ?)
            """,
            (
                str(tg_user_id),
                tg_username or "",
                str(tg_chat_id),
                tmdb_id,
                media_type,
                title,
                normalize_title(title),
                year or "",
                poster_url or "",
                season,
                status,
                now,
                now,
            ),
        )
        self._conn.commit()
        sub = self.get_subscription(int(cur.lastrowid))
        return sub or {}, True

    def get_subscription(self, sub_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM subscriptions WHERE id = ?", (int(sub_id),)).fetchone()
        return dict(row) if row else None

    def list_user_subscriptions(self, tg_user_id: str, include_done: bool = True, limit: int = 30) -> list[dict[str, Any]]:
        if include_done:
            rows = self._conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE tg_user_id = ? AND status != 'cancelled'
                ORDER BY updated_at DESC LIMIT ?
                """,
                (str(tg_user_id), int(limit)),
            ).fetchall()
        else:
            placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
            rows = self._conn.execute(
                f"""
                SELECT * FROM subscriptions
                WHERE tg_user_id = ? AND status IN ({placeholders})
                ORDER BY updated_at DESC LIMIT ?
                """,
                (str(tg_user_id), *ACTIVE_STATUSES, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_subscriptions_by_statuses(self, statuses: tuple[str, ...], limit: int = 100) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        rows = self._conn.execute(
            f"""
            SELECT * FROM subscriptions
            WHERE status IN ({placeholders})
            ORDER BY updated_at DESC LIMIT ?
            """,
            (*statuses, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def find_recent_transferred(
        self,
        tmdb_id: int | None,
        media_type: str,
        title: str,
        within_seconds: int = 86400,
    ) -> dict[str, Any] | None:
        """查询最近是否已有任一用户提交过同作品的转存/离线（正在整理待入库），防止跨用户重复转存扣分。"""
        cutoff = int(time.time()) - max(60, int(within_seconds))
        norm = normalize_title(title)
        if tmdb_id is not None:
            row = self._conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE status = 'transferred'
                  AND updated_at >= ?
                  AND (tmdb_id = ? OR (normalized_title = ? AND media_type = ?))
                ORDER BY updated_at DESC LIMIT 1
                """,
                (cutoff, int(tmdb_id), norm, media_type),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE status = 'transferred'
                  AND updated_at >= ?
                  AND normalized_title = ? AND media_type = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (cutoff, norm, media_type),
            ).fetchone()
        return dict(row) if row else None

    def find_matching_active_subscriptions(
        self,
        tmdb_id: int | None,
        media_type: str,
        title: str,
    ) -> list[dict[str, Any]]:
        norm = normalize_title(title)
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        if tmdb_id is not None:
            rows = self._conn.execute(
                f"""
                SELECT * FROM subscriptions
                WHERE status IN ({placeholders})
                  AND (tmdb_id = ? OR (normalized_title = ? AND media_type = ?))
                """,
                (*ACTIVE_STATUSES, int(tmdb_id), norm, media_type),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"""
                SELECT * FROM subscriptions
                WHERE status IN ({placeholders})
                  AND normalized_title = ?
                """,
                (*ACTIVE_STATUSES, norm),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_subscription(
        self,
        sub_id: int,
        status: str | None = None,
        last_checked_at: int | None = None,
        last_notified_fp: str | None = None,
        last_note: str | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [int(time.time())]
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if last_checked_at is not None:
            fields.append("last_checked_at = ?")
            values.append(int(last_checked_at))
        if last_notified_fp is not None:
            fields.append("last_notified_fp = ?")
            values.append(last_notified_fp)
        if last_note is not None:
            fields.append("last_note = ?")
            values.append(last_note[:500])
        values.append(int(sub_id))
        self._conn.execute(
            f"UPDATE subscriptions SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        self._conn.commit()

    def get_stats(self) -> dict[str, int]:
        def _count(sql: str, params: tuple[Any, ...] = ()) -> int:
            row = self._conn.execute(sql, params).fetchone()
            return int(row[0]) if row else 0

        return {
            "users": _count("SELECT COUNT(*) FROM users"),
            "seen_ingests": _count("SELECT COUNT(*) FROM seen_ingests"),
            "requested": _count("SELECT COUNT(*) FROM subscriptions WHERE status = 'requested'"),
            "transferred": _count("SELECT COUNT(*) FROM subscriptions WHERE status = 'transferred'"),
            "watching": _count("SELECT COUNT(*) FROM subscriptions WHERE status = 'watching'"),
            "in_library": _count("SELECT COUNT(*) FROM subscriptions WHERE status = 'in_library'"),
        }

    # ---------- Action Callback Cache ----------

    def put_action(
        self,
        kind: str,
        owner_user_id: str,
        payload: dict[str, Any],
        ttl_seconds: int = 86400,
    ) -> str:
        token = secrets.token_hex(5)
        now = int(time.time())
        self._conn.execute(
            """
            INSERT INTO action_cache(token, kind, owner_user_id, payload_json, expires_at)
            VALUES(?, ?, ?, ?, ?)
            """,
            (token, kind, str(owner_user_id), json.dumps(payload, ensure_ascii=False), now + int(ttl_seconds)),
        )
        self._conn.commit()
        return token

    def get_action(self, token: str) -> dict[str, Any] | None:
        now = int(time.time())
        row = self._conn.execute(
            "SELECT * FROM action_cache WHERE token = ? AND expires_at >= ?",
            (token, now),
        ).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            payload = {}
        return {
            "token": str(row["token"]),
            "kind": str(row["kind"]),
            "owner_user_id": str(row["owner_user_id"]),
            "payload": payload,
        }

    def consume_action(self, token: str) -> bool:
        """删除一次性操作缓存（如转存/离线按钮），防止连续双击重复提交。"""
        cur = self._conn.execute("DELETE FROM action_cache WHERE token = ?", (token,))
        self._conn.commit()
        return cur.rowcount > 0

    def prune_expired_actions(self) -> None:
        self._conn.execute("DELETE FROM action_cache WHERE expires_at < ?", (int(time.time()),))
        self._conn.commit()
