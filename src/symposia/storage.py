"""Local SQLite storage for rooms, seats, messages, leases, and pending turns."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from symposia.models import Message, PendingTurn, Room, RoomLease, Seat

BUSY_TIMEOUT_MS = 5000
DEFAULT_LEASE_TTL_SECONDS = 30.0
SCHEMA_VERSION = 3
TURN_TTL_SECONDS = 20 * 60

ROOMS_TABLE_SQL = """
CREATE TABLE rooms (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    rule TEXT NOT NULL CHECK (rule IN ('turn-based', 'rounds', 'open-brainstorm', 'second-opinion')),
    status TEXT NOT NULL CHECK (status IN ('active', 'waiting_for_human', 'waiting_for_agent', 'closed')),
    max_rounds INTEGER CHECK (max_rounds IS NULL OR max_rounds >= 1),
    rounds_completed INTEGER NOT NULL DEFAULT 0 CHECK (rounds_completed >= 0),
    rounds_mode TEXT NOT NULL CHECK (rounds_mode IN ('sequential', 'parallel')),
    next_seat_index INTEGER NOT NULL DEFAULT 0 CHECK (next_seat_index >= 0),
    round_cursor INTEGER NOT NULL DEFAULT 0 CHECK (round_cursor >= 0),
    temporary INTEGER NOT NULL CHECK (temporary IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error TEXT
)
"""

SEATS_TABLE_SQL = """
CREATE TABLE seats (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('human', 'host', 'agent')),
    agent_name TEXT,
    backend TEXT CHECK (backend IS NULL OR backend IN ('codex', 'cursor', 'grokbot')),
    model TEXT,
    effort TEXT,
    network INTEGER NOT NULL CHECK (network IN (0, 1)),
    instructions TEXT,
    timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0),
    session_id TEXT,
    last_seen_message_id INTEGER NOT NULL DEFAULT 0 CHECK (last_seen_message_id >= 0),
    UNIQUE (room_id, position),
    UNIQUE (room_id, name)
)
"""

MESSAGES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    seat_id TEXT REFERENCES seats(id) ON DELETE SET NULL,
    sender TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('human', 'host', 'agent', 'system')),
    content TEXT NOT NULL,
    round_number INTEGER,
    created_at TEXT NOT NULL
)
"""

PENDING_TURNS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS pending_turns (
    turn_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    seat_id TEXT NOT NULL REFERENCES seats(id) ON DELETE CASCADE,
    round_number INTEGER,
    snapshot_message_id INTEGER NOT NULL CHECK (snapshot_message_id >= 0),
    token_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed', 'expired')),
    expires_at TEXT NOT NULL,
    remaining_rounds INTEGER NOT NULL DEFAULT 0 CHECK (remaining_rounds >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

ROOM_LEASES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS room_leases (
    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
    owner_token TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    renewed_at TEXT NOT NULL
)
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_seats_room ON seats(room_id, position);
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(room_id, id);
CREATE INDEX IF NOT EXISTS idx_pending_turns_room ON pending_turns(room_id, status);
CREATE INDEX IF NOT EXISTS idx_pending_turns_seat ON pending_turns(room_id, seat_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_turns_active_seat
    ON pending_turns(room_id, seat_id) WHERE status = 'pending';
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    rule TEXT NOT NULL CHECK (rule IN ('turn-based', 'rounds', 'open-brainstorm', 'second-opinion')),
    status TEXT NOT NULL CHECK (status IN ('active', 'waiting_for_human', 'waiting_for_agent', 'closed')),
    max_rounds INTEGER CHECK (max_rounds IS NULL OR max_rounds >= 1),
    rounds_completed INTEGER NOT NULL DEFAULT 0 CHECK (rounds_completed >= 0),
    rounds_mode TEXT NOT NULL CHECK (rounds_mode IN ('sequential', 'parallel')),
    next_seat_index INTEGER NOT NULL DEFAULT 0 CHECK (next_seat_index >= 0),
    round_cursor INTEGER NOT NULL DEFAULT 0 CHECK (round_cursor >= 0),
    temporary INTEGER NOT NULL CHECK (temporary IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS seats (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('human', 'host', 'agent')),
    agent_name TEXT,
    backend TEXT CHECK (backend IS NULL OR backend IN ('codex', 'cursor', 'grokbot')),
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

{MESSAGES_TABLE_SQL};

{PENDING_TURNS_TABLE_SQL};

{ROOM_LEASES_TABLE_SQL};

{INDEX_SQL}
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
        "last_error",
    }
)

_ROOM_COLUMNS = (
    "id",
    "topic",
    "rule",
    "status",
    "max_rounds",
    "rounds_completed",
    "rounds_mode",
    "next_seat_index",
    "round_cursor",
    "temporary",
    "created_at",
    "updated_at",
    "last_error",
)

_SEAT_COLUMNS = (
    "id",
    "room_id",
    "position",
    "name",
    "kind",
    "agent_name",
    "backend",
    "model",
    "effort",
    "network",
    "instructions",
    "timeout_seconds",
    "session_id",
    "last_seen_message_id",
)


class PendingTurnError(ValueError):
    """A pending turn could not be verified, consumed, or updated."""


def default_db_path() -> Path:
    override = os.environ.get("SYMPOSIA_DB_PATH")
    if override:
        return Path(override)
    return Path.home() / ".symposia" / "symposia.db"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_turn_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _expiry_after(seconds: float, *, now: datetime | None = None) -> str:
    current = now or datetime.now(timezone.utc)
    return (current + timedelta(seconds=seconds)).isoformat()


class Storage:
    """One local database. ``db_path`` overrides ``SYMPOSIA_DB_PATH``."""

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
        self._conn = sqlite3.connect(
            location,
            timeout=BUSY_TIMEOUT_MS / 1000,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._configure_connection()
            self._migrate()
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
            self._conn.execute("DELETE FROM pending_turns WHERE room_id = ?", (room_id,))
            self._conn.execute("DELETE FROM room_leases WHERE room_id = ?", (room_id,))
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
        self.expire_pending_turns(room_id, force=True)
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

    def try_acquire_room_lease(
        self,
        room_id: str,
        owner_token: str,
        *,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> RoomLease | None:
        """Take the room lease when it is free or expired. Return None on contention."""

        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        expires_at = _expiry_after(ttl_seconds, now=now)
        with self._immediate():
            if self._conn.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone() is None:
                raise KeyError(room_id)
            row = self._conn.execute(
                "SELECT * FROM room_leases WHERE room_id = ?",
                (room_id,),
            ).fetchone()
            if row is not None and row["expires_at"] > now_text and row["owner_token"] != owner_token:
                return None
            self._conn.execute(
                """
                INSERT INTO room_leases (room_id, owner_token, expires_at, acquired_at, renewed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(room_id) DO UPDATE SET
                    owner_token = excluded.owner_token,
                    expires_at = excluded.expires_at,
                    acquired_at = excluded.acquired_at,
                    renewed_at = excluded.renewed_at
                """,
                (room_id, owner_token, expires_at, now_text, now_text),
            )
            stored = self._conn.execute(
                "SELECT * FROM room_leases WHERE room_id = ?",
                (room_id,),
            ).fetchone()
        if stored is None:
            raise RuntimeError(f"Lease for room {room_id} was not readable")
        return _lease_from_row(stored)

    def renew_room_lease(
        self,
        room_id: str,
        owner_token: str,
        *,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> RoomLease:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        expires_at = _expiry_after(ttl_seconds, now=now)
        with self._immediate():
            cursor = self._conn.execute(
                """
                UPDATE room_leases
                SET expires_at = ?, renewed_at = ?
                WHERE room_id = ? AND owner_token = ? AND expires_at > ?
                """,
                (expires_at, now_text, room_id, owner_token, now_text),
            )
            if cursor.rowcount == 0:
                raise RuntimeError(f"Room lease for {room_id} is not held by this owner")
            stored = self._conn.execute(
                "SELECT * FROM room_leases WHERE room_id = ?",
                (room_id,),
            ).fetchone()
        if stored is None:
            raise RuntimeError(f"Lease for room {room_id} was not readable")
        return _lease_from_row(stored)

    def release_room_lease(self, room_id: str, owner_token: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM room_leases WHERE room_id = ? AND owner_token = ?",
                (room_id, owner_token),
            )

    def get_room_lease(self, room_id: str) -> RoomLease | None:
        row = self._one("SELECT * FROM room_leases WHERE room_id = ?", (room_id,))
        if row is None:
            return None
        return _lease_from_row(row)

    def create_pending_turn(
        self,
        *,
        room_id: str,
        seat_id: str,
        round_number: int | None,
        snapshot_message_id: int,
        remaining_rounds: int = 0,
        ttl_seconds: float = TURN_TTL_SECONDS,
        turn_id: str | None = None,
        token: str | None = None,
    ) -> tuple[PendingTurn, str]:
        """Insert a pending turn and return it with the raw callback token."""

        if snapshot_message_id < 0:
            raise ValueError("snapshot_message_id must be a non-negative integer")
        if remaining_rounds < 0:
            raise ValueError("remaining_rounds must be a non-negative integer")
        raw_token = token or secrets.token_urlsafe(32)
        token_hash = hash_turn_token(raw_token)
        assigned_id = turn_id or str(uuid.uuid4())
        now = utc_now()
        expires_at = _expiry_after(ttl_seconds)
        with self._immediate():
            if self._conn.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone() is None:
                raise KeyError(room_id)
            seat = self._conn.execute(
                "SELECT room_id FROM seats WHERE id = ?",
                (seat_id,),
            ).fetchone()
            if seat is None or seat["room_id"] != room_id:
                raise KeyError(seat_id)
            self._expire_pending_locked(room_id)
            existing = self._conn.execute(
                """
                SELECT turn_id FROM pending_turns
                WHERE room_id = ? AND seat_id = ? AND status = 'pending'
                """,
                (room_id, seat_id),
            ).fetchone()
            if existing is not None:
                raise PendingTurnError(
                    f"Seat {seat_id} already has a pending turn in room {room_id}"
                )
            self._conn.execute(
                """
                INSERT INTO pending_turns (
                    turn_id, room_id, seat_id, round_number, snapshot_message_id,
                    token_hash, status, expires_at, remaining_rounds, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    assigned_id,
                    room_id,
                    seat_id,
                    round_number,
                    snapshot_message_id,
                    token_hash,
                    expires_at,
                    remaining_rounds,
                    now,
                    now,
                ),
            )
            stored = self._conn.execute(
                "SELECT * FROM pending_turns WHERE turn_id = ?",
                (assigned_id,),
            ).fetchone()
        if stored is None:
            raise RuntimeError(f"Pending turn {assigned_id} was not readable")
        return _pending_turn_from_row(stored), raw_token

    def get_pending_turn(self, turn_id: str) -> PendingTurn | None:
        row = self._one("SELECT * FROM pending_turns WHERE turn_id = ?", (turn_id,))
        if row is None:
            return None
        return _pending_turn_from_row(row)

    def list_pending_turns(
        self,
        room_id: str,
        *,
        status: str | None = "pending",
    ) -> list[PendingTurn]:
        if status is None:
            rows = self._all(
                "SELECT * FROM pending_turns WHERE room_id = ? ORDER BY created_at ASC, turn_id ASC",
                (room_id,),
            )
        else:
            rows = self._all(
                """
                SELECT * FROM pending_turns
                WHERE room_id = ? AND status = ?
                ORDER BY created_at ASC, turn_id ASC
                """,
                (room_id, status),
            )
        return [_pending_turn_from_row(row) for row in rows]

    def consume_pending_turn(
        self,
        *,
        room_id: str,
        seat_id: str,
        turn_id: str,
        token_hash: str,
    ) -> PendingTurn:
        """Verify and complete a pending turn atomically."""

        return self._finish_pending_turn(
            room_id=room_id,
            seat_id=seat_id,
            turn_id=turn_id,
            token_hash=token_hash,
            status="completed",
        )

    def commit_callback_reply(
        self,
        *,
        room_id: str,
        seat_id: str,
        turn_id: str,
        token: str,
        content: str,
        sender: str,
        role: str,
        round_number: int | None,
        snapshot_message_id: int,
    ) -> tuple[PendingTurn, Message]:
        """Validate a callback token and commit the reply in one transaction."""

        if not isinstance(token, str) or not token:
            raise PendingTurnError("Pending turn token is invalid")
        text = content.strip()
        if not text:
            raise ValueError("content is required")
        token_hash = hash_turn_token(token)
        now = utc_now()
        with self._immediate():
            room = self._conn.execute(
                "SELECT status FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            if room is None:
                raise PendingTurnError(f"Room not found: {room_id}")
            if room["status"] == "closed":
                raise PendingTurnError("Room is closed")
            self._expire_pending_locked(room_id)
            row = self._conn.execute(
                "SELECT * FROM pending_turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            if row is None:
                raise PendingTurnError(f"Pending turn not found: {turn_id}")
            if row["room_id"] != room_id or row["seat_id"] != seat_id:
                raise PendingTurnError("Pending turn does not match room and seat")
            stored_hash = str(row["token_hash"])
            if len(stored_hash) != len(token_hash) or not hmac.compare_digest(stored_hash, token_hash):
                raise PendingTurnError("Pending turn token is invalid")
            if row["status"] != "pending":
                raise PendingTurnError(f"Pending turn is already {row['status']}")
            cursor = self._conn.execute(
                """
                INSERT INTO messages (
                    room_id, seat_id, sender, role, content, round_number, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, seat_id, sender, role, text, round_number, now),
            )
            message_id = int(cursor.lastrowid)
            self._conn.execute(
                """
                UPDATE seats
                SET last_seen_message_id = ?
                WHERE id = ?
                """,
                (snapshot_message_id, seat_id),
            )
            self._conn.execute(
                """
                UPDATE pending_turns
                SET status = 'completed', updated_at = ?
                WHERE turn_id = ? AND status = 'pending'
                """,
                (now, turn_id),
            )
            self._conn.execute(
                "UPDATE rooms SET updated_at = ?, last_error = NULL WHERE id = ?",
                (now, room_id),
            )
            stored_turn = self._conn.execute(
                "SELECT * FROM pending_turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            stored_message = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
        if stored_turn is None or stored_message is None:
            raise RuntimeError(f"Callback reply for turn {turn_id} was not readable")
        if stored_turn["status"] != "completed":
            raise PendingTurnError(f"Pending turn is already {stored_turn['status']}")
        return _pending_turn_from_row(stored_turn), _message_from_row(stored_message)

    def fail_pending_turn(
        self,
        *,
        room_id: str,
        seat_id: str,
        turn_id: str,
        token_hash: str,
    ) -> PendingTurn:
        return self._finish_pending_turn(
            room_id=room_id,
            seat_id=seat_id,
            turn_id=turn_id,
            token_hash=token_hash,
            status="failed",
        )

    def expire_pending_turns(self, room_id: str, *, force: bool = False) -> list[PendingTurn]:
        with self._immediate():
            expired_ids = self._expire_pending_locked(room_id, force=force)
            if not expired_ids:
                return []
            placeholders = ", ".join("?" for _ in expired_ids)
            rows = self._conn.execute(
                f"SELECT * FROM pending_turns WHERE turn_id IN ({placeholders})",
                tuple(expired_ids),
            ).fetchall()
        return [_pending_turn_from_row(row) for row in rows]

    def _finish_pending_turn(
        self,
        *,
        room_id: str,
        seat_id: str,
        turn_id: str,
        token_hash: str,
        status: str,
    ) -> PendingTurn:
        now = utc_now()
        with self._immediate():
            self._expire_pending_locked(room_id)
            row = self._conn.execute(
                "SELECT * FROM pending_turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            if row is None:
                raise PendingTurnError(f"Pending turn not found: {turn_id}")
            if row["room_id"] != room_id or row["seat_id"] != seat_id:
                raise PendingTurnError("Pending turn does not match room and seat")
            if row["status"] != "pending":
                raise PendingTurnError(f"Pending turn is already {row['status']}")
            stored_hash = str(row["token_hash"])
            if len(stored_hash) != len(token_hash) or not hmac.compare_digest(stored_hash, token_hash):
                raise PendingTurnError("Pending turn token is invalid")
            self._conn.execute(
                """
                UPDATE pending_turns
                SET status = ?, updated_at = ?
                WHERE turn_id = ? AND status = 'pending'
                """,
                (status, now, turn_id),
            )
            stored = self._conn.execute(
                "SELECT * FROM pending_turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
        if stored is None:
            raise RuntimeError(f"Pending turn {turn_id} was not readable")
        if stored["status"] != status:
            raise PendingTurnError(f"Pending turn is already {stored['status']}")
        return _pending_turn_from_row(stored)

    def _expire_pending_locked(self, room_id: str, *, force: bool = False) -> list[str]:
        now = utc_now()
        if force:
            rows = self._conn.execute(
                """
                SELECT turn_id FROM pending_turns
                WHERE room_id = ? AND status = 'pending'
                """,
                (room_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT turn_id FROM pending_turns
                WHERE room_id = ? AND status = 'pending' AND expires_at <= ?
                """,
                (room_id, now),
            ).fetchall()
        turn_ids = [str(row["turn_id"]) for row in rows]
        if turn_ids:
            placeholders = ", ".join("?" for _ in turn_ids)
            self._conn.execute(
                f"""
                UPDATE pending_turns
                SET status = 'expired', updated_at = ?
                WHERE turn_id IN ({placeholders}) AND status = 'pending'
                """,
                (now, *turn_ids),
            )
        return turn_ids

    def _configure_connection(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA journal_mode = WAL")

    def _migrate(self) -> None:
        tables = {
            row["name"]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "rooms" not in tables:
            self._conn.executescript(SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        self._rebuild_constrained_tables()
        self._conn.executescript(MESSAGES_TABLE_SQL)
        self._conn.executescript(PENDING_TURNS_TABLE_SQL)
        self._conn.executescript(ROOM_LEASES_TABLE_SQL)
        self._ensure_round_cursor()
        self._ensure_last_error()
        self._conn.executescript(INDEX_SQL)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _rebuild_constrained_tables(self) -> None:
        rooms_sql = self._table_sql("rooms")
        seats_sql = self._table_sql("seats")
        rebuild_rooms = rooms_sql is not None and "waiting_for_agent" not in rooms_sql
        rebuild_seats = seats_sql is not None and "grokbot" not in seats_sql
        if not rebuild_rooms and not rebuild_seats:
            if "seats" not in self._table_names():
                self._conn.execute(SEATS_TABLE_SQL)
            return
        self._conn.commit()
        self._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if rebuild_rooms:
                self._rebuild_table("rooms", ROOMS_TABLE_SQL, _ROOM_COLUMNS)
            if "seats" not in self._table_names():
                self._conn.execute(SEATS_TABLE_SQL)
            elif rebuild_seats:
                self._rebuild_table("seats", SEATS_TABLE_SQL, _SEAT_COLUMNS)
            violations = list(self._conn.execute("PRAGMA foreign_key_check"))
            if violations:
                raise RuntimeError(f"Foreign key check failed after migration: {violations}")
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        finally:
            self._conn.execute("PRAGMA foreign_keys = ON")

    def _rebuild_table(self, name: str, create_sql: str, columns: tuple[str, ...]) -> None:
        existing = self._column_names(name)
        tmp = f"{name}_v2"
        self._conn.execute(f"DROP TABLE IF EXISTS {tmp}")
        self._conn.execute(create_sql.replace(f"CREATE TABLE {name}", f"CREATE TABLE {tmp}", 1))
        select_parts: list[str] = []
        insert_parts: list[str] = []
        for column in columns:
            if column in existing:
                insert_parts.append(column)
                select_parts.append(column)
            elif column == "round_cursor":
                insert_parts.append(column)
                select_parts.append("0")
        self._conn.execute(
            f"INSERT INTO {tmp} ({', '.join(insert_parts)}) SELECT {', '.join(select_parts)} FROM {name}"
        )
        self._conn.execute(f"DROP TABLE {name}")
        self._conn.execute(f"ALTER TABLE {tmp} RENAME TO {name}")

    def _ensure_round_cursor(self) -> None:
        if "rooms" not in self._table_names():
            return
        columns = self._column_names("rooms")
        if "round_cursor" not in columns:
            self._conn.execute(
                "ALTER TABLE rooms ADD COLUMN round_cursor INTEGER NOT NULL DEFAULT 0"
            )

    def _ensure_last_error(self) -> None:
        if "rooms" not in self._table_names():
            return
        columns = self._column_names("rooms")
        if "last_error" not in columns:
            self._conn.execute("ALTER TABLE rooms ADD COLUMN last_error TEXT")

    def _table_sql(self, name: str) -> str | None:
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        if row is None or row["sql"] is None:
            return None
        return str(row["sql"])

    def _table_names(self) -> set[str]:
        return {
            row["name"]
            for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    def _column_names(self, table: str) -> set[str]:
        return {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}

    @contextlib.contextmanager
    def _immediate(self) -> Iterator[None]:
        with self._lock:
            self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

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
        last_error=row["last_error"] if "last_error" in row.keys() else None,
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


def _pending_turn_from_row(row: sqlite3.Row) -> PendingTurn:
    return PendingTurn(
        turn_id=row["turn_id"],
        room_id=row["room_id"],
        seat_id=row["seat_id"],
        round_number=row["round_number"],
        snapshot_message_id=row["snapshot_message_id"],
        token_hash=row["token_hash"],
        status=row["status"],
        expires_at=row["expires_at"],
        remaining_rounds=row["remaining_rounds"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _lease_from_row(row: sqlite3.Row) -> RoomLease:
    return RoomLease(
        room_id=row["room_id"],
        owner_token=row["owner_token"],
        expires_at=row["expires_at"],
        acquired_at=row["acquired_at"],
        renewed_at=row["renewed_at"],
    )
