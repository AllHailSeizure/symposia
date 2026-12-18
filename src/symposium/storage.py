"""Local SQLite storage for rooms, seats, and messages."""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from symposium.models import Message, Room, Seat

SCHEMA = """
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    rule TEXT NOT NULL CHECK (rule IN ('turn-based', 'rounds', 'open-brainstorm', 'second-opinion')),
    status TEXT NOT NULL CHECK (status IN ('active', 'waiting_for_human', 'closed')),
    max_rounds INTEGER CHECK (max_rounds IS NULL OR max_rounds >= 1),
    rounds_completed INTEGER NOT NULL DEFAULT 0 CHECK (rounds_completed >= 0),
    rounds_mode TEXT NOT NULL CHECK (rounds_mode IN ('sequential', 'parallel')),
    next_seat_index INTEGER NOT NULL DEFAULT 0 CHECK (next_seat_index >= 0),
    round_cursor INTEGER NOT NULL DEFAULT 0 CHECK (round_cursor >= 0),
    temporary INTEGER NOT NULL CHECK (temporary IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seats (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('human', 'host', 'agent')),
    agent_name TEXT,
    backend TEXT CHECK (backend IS NULL OR backend IN ('codex', 'cursor')),
    model TEXT,
    effort TEXT,
    network INTEGER NOT NULL CHECK (network IN (0, 1)),
    instructions TEXT,
    timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0),
    session_id TEXT,
    last_seen_message_id INTEGER NOT NULL DEFAULT 0 CHECK (last_seen_message_id >= 0),
    UNIQUE (room_id, position),
    UNIQUE (room_id, name)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    seat_id TEXT REFERENCES seats(id) ON DELETE SET NULL,
    sender TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('human', 'host', 'agent', 'system')),
    content TEXT NOT NULL,
    round_number INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_seats_room ON seats(room_id, position);
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(room_id, id);
"""

_ROOM_FIELDS = frozenset(
    {
        "topic",
        "rule",
        "status",
        "max_rounds",
        "rounds_completed",
        "rounds_mode",
        "next_seat_index",
        "round_cursor",
        "temporary",
    }
)


def default_db_path() -> Path:
    override = os.environ.get("SYMPOSIUM_DB_PATH")
    if override:
        return Path(override)
    return Path.home() / ".symposium" / "symposium.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Storage:
    """One local database. ``db_path`` overrides ``SYMPOSIUM_DB_PATH``."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            db_path = default_db_path()
        self._memory = str(db_path) == ":memory:"
        if self._memory:
            self.db_path: Path | None = None
            location = ":memory:"
        else:
            self.db_path = Path(db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            location = str(self.db_path)
        self._conn = sqlite3.connect(location, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            if not self._memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(SCHEMA)
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(rooms)")}
            if "round_cursor" not in columns:
                self._conn.execute(
                    "ALTER TABLE rooms ADD COLUMN round_cursor INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def create_room(
        self,
        *,
        room_id: str,
        topic: str,
        rule: str,
        status: str,
        max_rounds: int | None,
        rounds_mode: str,
        temporary: bool,
        seats: list[dict[str, Any]],
    ) -> Room:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO rooms (
                    id, topic, rule, status, max_rounds, rounds_completed,
                    rounds_mode, next_seat_index, round_cursor, temporary, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?, ?)
                """,
                (
                    room_id,
                    topic,
                    rule,
                    status,
                    max_rounds,
                    rounds_mode,
                    1 if temporary else 0,
                    now,
                    now,
                ),
            )
            for seat in seats:
                self._conn.execute(
                    """
                    INSERT INTO seats (
                        id, room_id, position, name, kind, agent_name, backend,
                        model, effort, network, instructions, timeout_seconds,
                        session_id, last_seen_message_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
                    """,
                    (
                        seat["id"],
                        room_id,
                        seat["position"],
                        seat["name"],
                        seat["kind"],
                        seat.get("agent_name"),
                        seat.get("backend"),
                        seat.get("model"),
                        seat.get("effort"),
                        1 if seat.get("network") else 0,
                        seat.get("instructions"),
                        seat["timeout_seconds"],
                    ),
                )
        return self.get_room(room_id)

    def get_room(self, room_id: str) -> Room:
        row = self._one("SELECT * FROM rooms WHERE id = ?", (room_id,))
        if row is None:
            raise KeyError(room_id)
        return _room_from_row(row)

    def update_room(self, room_id: str, **fields: Any) -> Room:
        unknown = set(fields) - _ROOM_FIELDS
        if unknown:
            raise ValueError(f"Cannot update room fields: {sorted(unknown)}")
        if not fields:
            return self.get_room(room_id)
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key == "temporary":
                value = 1 if value else 0
            assignments.append(f"{key} = ?")
            values.append(value)
        assignments.append("updated_at = ?")
        values.append(utc_now())
        values.append(room_id)
        sql = f"UPDATE rooms SET {', '.join(assignments)} WHERE id = ?"
        with self._lock, self._conn:
            cursor = self._conn.execute(sql, values)
            if cursor.rowcount == 0:
                raise KeyError(room_id)
        return self.get_room(room_id)

    def list_rooms(
        self,
        *,
        status: str | None = None,
        include_temporary: bool = False,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT
                r.*,
                (SELECT COUNT(*) FROM messages m WHERE m.room_id = r.id) AS message_count,
                (SELECT MAX(m.created_at) FROM messages m WHERE m.room_id = r.id) AS last_message_at
            FROM rooms r
            WHERE (? IS NULL OR r.status = ?)
              AND (? = 1 OR r.temporary = 0)
        """
        flag = 1 if include_temporary else 0
        rows = self._all(sql, (status, status, flag))
        summaries = []
        for row in rows:
            last_activity = row["last_message_at"] or row["updated_at"]
            summaries.append(
                {
                    "id": row["id"],
                    "topic": row["topic"],
                    "rule": row["rule"],
                    "status": row["status"],
                    "temporary": bool(row["temporary"]),
                    "max_rounds": row["max_rounds"],
                    "rounds_completed": row["rounds_completed"],
                    "rounds_mode": row["rounds_mode"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "last_activity": last_activity,
                    "message_count": row["message_count"],
                }
            )
        summaries.sort(key=lambda item: (item["last_activity"], item["created_at"]), reverse=True)
        return summaries

    def delete_room(self, room_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            self._conn.execute("DELETE FROM seats WHERE room_id = ?", (room_id,))
            cursor = self._conn.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
            if cursor.rowcount == 0:
                raise KeyError(room_id)

    def close_room(self, room_id: str) -> dict[str, Any]:
        """Close a room. Temporary rooms are deleted with their seats and messages."""

        room = self.get_room(room_id)
        message_count = self.count_messages(room_id)
        if room.temporary:
            self.delete_room(room_id)
            return {
                "room_id": room_id,
                "status": "closed",
                "message_count": message_count,
                "pruned": True,
            }
        self.update_room(room_id, status="closed")
        return {
            "room_id": room_id,
            "status": "closed",
            "message_count": message_count,
            "pruned": False,
        }

    def list_seats(self, room_id: str) -> list[Seat]:
        rows = self._all(
            "SELECT * FROM seats WHERE room_id = ? ORDER BY position ASC, name ASC",
            (room_id,),
        )
        return [_seat_from_row(row) for row in rows]

    def get_seat(self, seat_id: str) -> Seat:
        row = self._one("SELECT * FROM seats WHERE id = ?", (seat_id,))
        if row is None:
            raise KeyError(seat_id)
        return _seat_from_row(row)

    def update_seat_runtime(
        self,
        seat_id: str,
        *,
        session_id: str | None,
        last_seen_message_id: int,
    ) -> Seat:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE seats
                SET session_id = ?, last_seen_message_id = ?
                WHERE id = ?
                """,
                (session_id, last_seen_message_id, seat_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(seat_id)
        return self.get_seat(seat_id)

    def add_message(
        self,
        *,
        room_id: str,
        seat_id: str | None,
        sender: str,
        role: str,
        content: str,
        round_number: int | None,
    ) -> Message:
        now = utc_now()
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone() is None:
                raise KeyError(room_id)
            cursor = self._conn.execute(
                """
                INSERT INTO messages (
                    room_id, seat_id, sender, role, content, round_number, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, seat_id, sender, role, content, round_number, now),
            )
            self._conn.execute("UPDATE rooms SET updated_at = ? WHERE id = ?", (now, room_id))
            message_id = int(cursor.lastrowid)
        message = self.get_message(message_id)
        if message is None:
            raise RuntimeError(f"Inserted message {message_id} was not readable")
        return message

    def get_message(self, message_id: int) -> Message | None:
        row = self._one("SELECT * FROM messages WHERE id = ?", (message_id,))
        if row is None:
            return None
        return _message_from_row(row)

    def list_messages(self, room_id: str, since_message_id: int | None = None) -> list[Message]:
        if since_message_id is None:
            rows = self._all(
                "SELECT * FROM messages WHERE room_id = ? ORDER BY id ASC",
                (room_id,),
            )
        else:
            rows = self._all(
                "SELECT * FROM messages WHERE room_id = ? AND id > ? ORDER BY id ASC",
                (room_id, since_message_id),
            )
        return [_message_from_row(row) for row in rows]

    def count_messages(self, room_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM messages WHERE room_id = ?", (room_id,))
        if row is None:
            return 0
        return int(row["n"])

    def count_seats(self, room_id: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM seats WHERE room_id = ?", (room_id,))
        if row is None:
            return 0
        return int(row["n"])

    def _one(self, sql: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())


def _room_from_row(row: sqlite3.Row) -> Room:
    return Room(
        id=row["id"],
        topic=row["topic"],
        rule=row["rule"],
        status=row["status"],
        max_rounds=row["max_rounds"],
        rounds_completed=row["rounds_completed"],
        rounds_mode=row["rounds_mode"],
        next_seat_index=row["next_seat_index"],
        round_cursor=row["round_cursor"] if "round_cursor" in row.keys() else 0,
        temporary=bool(row["temporary"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _seat_from_row(row: sqlite3.Row) -> Seat:
    return Seat(
        id=row["id"],
        room_id=row["room_id"],
        position=row["position"],
        name=row["name"],
        kind=row["kind"],
        agent_name=row["agent_name"],
        backend=row["backend"],
        model=row["model"],
        effort=row["effort"],
        network=bool(row["network"]),
        instructions=row["instructions"],
        timeout_seconds=row["timeout_seconds"],
        session_id=row["session_id"],
        last_seen_message_id=row["last_seen_message_id"],
    )


def _message_from_row(row: sqlite3.Row) -> Message:
    return Message(
        id=row["id"],
        room_id=row["room_id"],
        seat_id=row["seat_id"],
        sender=row["sender"],
        role=row["role"],
        content=row["content"],
        round_number=row["round_number"],
        created_at=row["created_at"],
    )
