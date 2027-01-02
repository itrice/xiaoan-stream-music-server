"""SQLite 访问层与设备队列状态管理。"""
from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from config import (
    DB_PATH, DEVICES_PATH, FIXED_CATEGORIES, MUSIC_DIR,
    TRACK_ID_RE, now_iso,
)

TRACK_FIELDS = (
    "id", "title", "artist", "album", "category", "filename",
    "duration", "size", "status", "error", "source_name", "source_sha256",
    "esp32_size", "esp32_updated_at",
    "created_at", "updated_at", "deleted_at",
)


def track_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = {k: row[k] for k in TRACK_FIELDS}
    d["stream_url"] = f"/stream/{d['id']}"
    d["esp32_stream_url"] = f"/stream/{d['id']}/esp32"
    return d


class Store:
    def __init__(self, db_path: Path = DB_PATH, music_dir: Path = MUSIC_DIR):
        self.db_path = db_path
        self.music_dir = music_dir

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS tracks (
              id          TEXT PRIMARY KEY,
              title       TEXT NOT NULL DEFAULT '',
              artist      TEXT NOT NULL DEFAULT '',
              album       TEXT NOT NULL DEFAULT '',
              category    TEXT NOT NULL DEFAULT 'other',
              filename    TEXT NOT NULL,
              duration    REAL NOT NULL DEFAULT 0,
              size        INTEGER NOT NULL DEFAULT 0,
              status      TEXT NOT NULL DEFAULT 'ready',
              error       TEXT,
              source_name TEXT,
              source_sha256 TEXT,
              esp32_size INTEGER,
              esp32_updated_at TEXT,
              created_at  TEXT NOT NULL,
              updated_at  TEXT NOT NULL,
              deleted_at  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_tracks_cat ON tracks(category);
            CREATE INDEX IF NOT EXISTS idx_tracks_del ON tracks(deleted_at);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tracks_file
              ON tracks(category, filename) WHERE deleted_at IS NULL;
            """)
            # 兼容已有数据库
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)")}
            if "source_sha256" not in cols:
                conn.execute("ALTER TABLE tracks ADD COLUMN source_sha256 TEXT")
            if "esp32_size" not in cols:
                conn.execute("ALTER TABLE tracks ADD COLUMN esp32_size INTEGER")
            if "esp32_updated_at" not in cols:
                conn.execute("ALTER TABLE tracks ADD COLUMN esp32_updated_at TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_sha "
                "ON tracks(source_sha256) WHERE deleted_at IS NULL AND source_sha256 IS NOT NULL"
            )

    def next_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT COALESCE(MAX(CAST(substr(id,5) AS INTEGER)),0)+1 AS n FROM tracks"
        ).fetchone()
        return f"trk_{int(row['n']):04d}"

    def add_track(
        self, *, title: str, artist: str, album: str, category: str,
        filename: str, status: str = "pending", duration: float = 0.0,
        size: int = 0, error: str | None = None, source_name: str | None = None,
        source_sha256: str | None = None, track_id: str | None = None,
    ) -> dict[str, Any]:
        with self._conn() as conn:
            tid = track_id or self.next_id(conn)
            ts = now_iso()
            conn.execute(
                """INSERT INTO tracks
                   (id,title,artist,album,category,filename,duration,size,status,
                    error,source_name,source_sha256,created_at,updated_at,deleted_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)""",
                (tid, title, artist, album, category, filename, duration, size,
                 status, error, source_name, source_sha256, ts, ts),
            )
            row = conn.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        return track_to_dict(row)

    def find_by_sha256(self, sha: str) -> dict[str, Any] | None:
        """按源文件 SHA-256 查找未删除的已有曲目，用于上传幂等去重。"""
        if not sha:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tracks WHERE source_sha256=? AND deleted_at IS NULL "
                "ORDER BY created_at LIMIT 1", (sha,)
            ).fetchone()
        return track_to_dict(row) if row else None

    def find_legacy_duplicate(
        self, *, source_name: str, title: str, artist: str, duration: float,
    ) -> dict[str, Any] | None:
        """兼容升级前无 SHA-256 指纹的旧曲目：按来源名+元数据+时长兜底查重。"""
        if not source_name:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """SELECT * FROM tracks
                   WHERE deleted_at IS NULL AND source_sha256 IS NULL
                     AND source_name=? AND title=? AND artist=?
                     AND ABS(duration - ?) <= 1.0
                   ORDER BY created_at LIMIT 1""",
                (source_name, title, artist, duration),
            ).fetchone()
        return track_to_dict(row) if row else None

    def get_track(self, track_id: str, include_deleted: bool = False) -> dict[str, Any] | None:
        if not TRACK_ID_RE.fullmatch(track_id or ""):
            return None
        sql = "SELECT * FROM tracks WHERE id=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self._conn() as conn:
            row = conn.execute(sql, (track_id,)).fetchone()
        return track_to_dict(row) if row else None

    def update_track(self, track_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = set(TRACK_FIELDS) - {"id", "created_at", "deleted_at"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_track(track_id)
        updates["updated_at"] = now_iso()
        set_sql = ", ".join(f"{k}=?" for k in updates)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE tracks SET {set_sql} WHERE id=? AND deleted_at IS NULL",
                (*updates.values(), track_id),
            )
            row = conn.execute(
                "SELECT * FROM tracks WHERE id=? AND deleted_at IS NULL", (track_id,)
            ).fetchone()
        return track_to_dict(row) if row else None

    def mark_deleted(self, track_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE tracks SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (now_iso(), now_iso(), track_id),
            )
            return cur.rowcount > 0

    def healthy_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM tracks WHERE deleted_at IS NULL AND status='ready'"
            ).fetchone()
        return int(row["n"])

    def list_tracks(
        self, q: str = "", category: str | None = None,
        status: str = "ready", limit: int = 50, offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        limit = max(1, min(500, limit))
        offset = max(0, offset)
        clauses = ["deleted_at IS NULL"]
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
        if category:
            clauses.append("category=?")
            params.append(category)
        for word in (q or "").split():
            esc = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc}%"
            clauses.append(
                "(title LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                " artist LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                " album LIKE ? ESCAPE '\\' COLLATE NOCASE OR "
                " category LIKE ? ESCAPE '\\' COLLATE NOCASE)"
            )
            params.extend([like] * 4)
        where = " AND ".join(clauses)
        with self._conn() as conn:
            total = int(conn.execute(
                f"SELECT COUNT(*) AS n FROM tracks WHERE {where}", params
            ).fetchone()["n"])
            rows = conn.execute(
                f"SELECT * FROM tracks WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return total, [track_to_dict(r) for r in rows]

    def category_counts(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT category, COUNT(*) AS n FROM tracks
                   WHERE deleted_at IS NULL AND status='ready' GROUP BY category"""
            ).fetchall()
        counts = {r["category"]: int(r["n"]) for r in rows}
        items = [{"name": c, "count": counts.get(c, 0)} for c in FIXED_CATEGORIES]
        for name, n in sorted(counts.items()):
            if name not in FIXED_CATEGORIES:
                items.append({"name": name, "count": n})
        return items

    def active_filename_exists(self, category: str, filename: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM tracks WHERE category=? AND filename=? AND deleted_at IS NULL LIMIT 1",
                (category, filename),
            ).fetchone()
        return row is not None

    def unique_filename(self, category: str, filename: str, exclude_id: str | None = None) -> str:
        """目标重名时按 §6.3 追加 ' (2)'、' (3)'…"""
        stem, ext = os.path.splitext(filename)
        candidate = filename
        n = 2
        while True:
            with self._conn() as conn:
                sql = ("SELECT 1 FROM tracks WHERE category=? AND filename=? "
                       "AND deleted_at IS NULL")
                args: list[Any] = [category, candidate]
                if exclude_id:
                    sql += " AND id<>?"
                    args.append(exclude_id)
                row = conn.execute(sql + " LIMIT 1", args).fetchone()
            if not row:
                return candidate
            candidate = f"{stem} ({n}){ext}"
            n += 1

    def pending_or_converting(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tracks WHERE deleted_at IS NULL AND status IN ('pending','converting')"
            ).fetchall()
        return [track_to_dict(r) for r in rows]

    def all_active(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM tracks WHERE deleted_at IS NULL").fetchall()
        return [track_to_dict(r) for r in rows]

    def max_id_number(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(id,5) AS INTEGER)),0) AS n FROM tracks"
            ).fetchone()
        return int(row["n"])


class DeviceState:
    """单进程设备队列状态；内存常驻，变更时原子落盘，由 asyncio.Lock 串行化。"""

    def __init__(self, store: Store, path: Path = DEVICES_PATH):
        self.store = store
        self.path = path
        self.devices: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    def load(self) -> None:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.devices = data
            except (ValueError, OSError):
                self.devices = {}
        for dev, st in self.devices.items():
            st.setdefault("seq", 0)
            st.setdefault("state", "stopped")
            st.setdefault("volume", 70)
            st.setdefault("queue", [])
            st.setdefault("index", 0)
            st.setdefault("updated_at", now_iso())

    async def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.devices, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.path)

    def _empty(self) -> dict[str, Any]:
        return {
            "seq": 0, "state": "stopped", "volume": 70,
            "queue": [], "index": 0, "updated_at": now_iso(),
        }

    def _normalize(self, dev: str, st: dict[str, Any]) -> None:
        """跳过队列中已删除的曲目；若发生推进则 seq+=1。"""
        queue = st.get("queue", [])
        idx = int(st.get("index", 0))
        changed = False
        while idx < len(queue) and self.store.get_track(queue[idx]) is None:
            idx += 1
            changed = True
        if idx >= len(queue):
            idx = max(0, len(queue) - 1)
            if st.get("state") != "stopped":
                st["state"] = "stopped"
                changed = True
        elif changed and st.get("state") != "playing":
            st["state"] = "playing"
        if changed:
            st["seq"] = int(st.get("seq", 0)) + 1
            st["updated_at"] = now_iso()
        st["index"] = idx

    def _now(self, dev: str, st: dict[str, Any], host: str) -> dict[str, Any]:
        self._normalize(dev, st)
        queue = st["queue"]
        idx = st["index"]
        state = st["state"]
        track = None
        url = None
        if state == "playing" and queue and idx < len(queue):
            t = self.store.get_track(queue[idx])
            if t is not None:
                track = {
                    "id": t["id"], "title": t["title"],
                    "artist": t["artist"], "duration": t["duration"],
                }
                # 设备队列面向 ESP32-S3，直接下发预生成的单声道 Ogg/Opus 流
                url = f"http://{host}/stream/{t['id']}/esp32"
        return {
            "device": dev, "seq": st["seq"], "state": state,
            "volume": st["volume"], "index": idx, "total": len(queue),
            "track": track, "url": url,
        }

    async def get_now(self, dev: str, host: str) -> dict[str, Any]:
        async with self._lock:
            created = dev not in self.devices
            st = self.devices.setdefault(dev, self._empty())
            if created:
                await self._save()
            return self._now(dev, st, host)

    async def play(self, dev: str, ids: list[str], shuffle: bool = False,
                   host: str = "localhost") -> dict[str, Any]:
        async with self._lock:
            st = self.devices.setdefault(dev, self._empty())
            ids = [i for i in ids if self.store.get_track(i) is not None]
            if shuffle:
                random.shuffle(ids)
            st["queue"] = ids
            st["index"] = 0
            st["state"] = "playing" if ids else "stopped"
            st["seq"] = int(st["seq"]) + 1
            st["updated_at"] = now_iso()
            await self._save()
            return self._now(dev, st, host)

    async def control(self, dev: str, action: str, value: Any,
                      host: str = "localhost") -> dict[str, Any]:
        async with self._lock:
            st = self.devices.get(dev)
            if st is None or not st.get("queue"):
                raise ValueError("EMPTY_QUEUE")
            self._normalize(dev, st)
            if action in ("pause", "resume"):
                st["state"] = "paused" if action == "pause" else "playing"
            elif action == "volume":
                try:
                    v = int(value)
                except (TypeError, ValueError):
                    v = st.get("volume", 70)
                st["volume"] = max(0, min(100, v))
            elif action in ("next", "prev"):
                idx = int(st["index"])
                last = len(st["queue"]) - 1
                if action == "next":
                    st["index"] = min(idx + 1, last)
                    st["state"] = "playing" if idx < last else "stopped"
                else:
                    st["index"] = max(0, idx - 1)
                    st["state"] = "playing"
                st["seq"] = int(st["seq"]) + 1
            elif action == "stop":
                st["state"] = "stopped"
                st["seq"] = int(st["seq"]) + 1
            else:
                raise ValueError("UNKNOWN_ACTION")
            st["updated_at"] = now_iso()
            await self._save()
            return self._now(dev, st, host)

    async def ended(self, dev: str, host: str = "localhost") -> dict[str, Any]:
        async with self._lock:
            st = self.devices.get(dev)
            if st is None or not st.get("queue"):
                raise ValueError("EMPTY_QUEUE")
            last = len(st["queue"]) - 1
            if st["index"] >= last:
                st["index"] = last
                st["state"] = "stopped"
            else:
                st["index"] = int(st["index"]) + 1
                st["state"] = "playing"
            st["seq"] = int(st["seq"]) + 1
            st["updated_at"] = now_iso()
            await self._save()
            return self._now(dev, st, host)

    async def snapshot(self) -> list[dict[str, Any]]:
        async with self._lock:
            result = []
            for dev, st in self.devices.items():
                self._normalize(dev, st)
                queue = st["queue"]
                idx = st["index"]
                tid = queue[idx] if st["state"] == "playing" and idx < len(queue) else None
                result.append({
                    "device": dev, "state": st["state"], "seq": st["seq"],
                    "index": idx, "total": len(queue), "volume": st["volume"],
                    "track_id": tid,
                })
            return result
