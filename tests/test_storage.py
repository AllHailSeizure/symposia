"""SQLite storage for rooms, seats, and messages."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from symposia.storage import PendingTurnError, Storage, default_db_path, hash_turn_token


def _seat(seat_id: str, name: str, position: int = 0, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": seat_id,
        "position": position,
        "name": name,
        "kind": "agent",
        "agent_name": name,
        "backend": "codex",
        "model": "gpt-5.3-codex",
        "effort": "high",
        "network": False,
        "instructions": "Be brief.",
        "timeout_seconds": 300,
    }
    payload.update(extra)
    return payload


def _room(storage: Storage, room_id: str = "room-1", **extra: object) -> None:
    fields: dict[str, object] = {
        "room_id": room_id,
        "topic": "Ship the design",
        "rule": "turn-based",
        "status": "active",
        "max_rounds": None,
        "rounds_mode": "sequential",
        "temporary": False,
        "seats": [_seat("seat-1", "skeptic")],
    }
    fields.update(extra)
    storage.create_room(**fields)  # type: ignore[arg-type]


def test_default_path_uses_home_and_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SYMPOSIA_DB_PATH", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_db_path() == tmp_path / ".symposia" / "symposia.db"

    custom = tmp_path / "custom" / "rooms.db"
    monkeypatch.setenv("SYMPOSIA_DB_PATH", str(custom))
    assert default_db_path() == custom

    with Storage() as storage:
        assert storage.db_path == custom
        assert custom.exists()

    explicit = tmp_path / "explicit.db"
    with Storage(explicit) as storage:
        assert storage.db_path == explicit
        assert explicit.exists()


def test_memory_database_does_not_create_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with Storage(":memory:") as storage:
        assert storage.db_path is None
        _room(storage)
        assert storage.get_room("room-1").topic == "Ship the design"
    assert not (tmp_path / ":memory:").exists()


def test_rooms_seats_messages_and_since_filter(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        _room(
            storage,
            seats=[
                _seat("seat-1", "human", 0, kind="human", backend=None, agent_name=None),
                _seat("seat-2", "skeptic", 1),
            ],
        )
        room = storage.get_room("room-1")
        assert room.status == "active"
        assert room.temporary is False
        assert room.rounds_completed == 0
        assert room.round_cursor == 0
        seats = storage.list_seats("room-1")
        assert [seat.name for seat in seats] == ["human", "skeptic"]
        assert seats[0].backend is None
        assert seats[1].network is False
        assert seats[1].last_seen_message_id == 0
        assert seats[1].session_id is None

        first = storage.add_message(
            room_id="room-1",
            seat_id="seat-1",
            sender="human",
            role="human",
            content="Opening point",
            round_number=None,
        )
        second = storage.add_message(
            room_id="room-1",
            seat_id="seat-2",
            sender="skeptic",
            role="agent",
            content="Challenge it",
            round_number=None,
        )
        third = storage.add_message(
            room_id="room-1",
            seat_id=None,
            sender="system",
            role="system",
            content="Noted",
            round_number=1,
        )
        assert [first.id, second.id, third.id] == [1, 2, 3]
        assert storage.get_room("room-1").updated_at >= first.created_at

        assert [message.id for message in storage.list_messages("room-1")] == [1, 2, 3]
        assert [message.id for message in storage.list_messages("room-1", since_message_id=0)] == [1, 2, 3]
        assert [message.id for message in storage.list_messages("room-1", since_message_id=2)] == [3]
        assert storage.list_messages("room-1", since_message_id=3) == []
        assert storage.count_messages("room-1") == 3

        storage.update_seat_runtime("seat-2", session_id="sess-9", last_seen_message_id=2)
        updated = storage.get_seat("seat-2")
        assert updated.session_id == "sess-9"
        assert updated.last_seen_message_id == 2

        storage.update_room("room-1", status="waiting_for_human", rounds_completed=1, next_seat_index=1)
        waiting = storage.get_room("room-1")
        assert waiting.status == "waiting_for_human"
        assert waiting.rounds_completed == 1
        assert waiting.next_seat_index == 1


def test_message_ids_stay_monotonic_after_deletes(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        _room(storage, room_id="room-1")
        storage.add_message(
            room_id="room-1",
            seat_id="seat-1",
            sender="skeptic",
            role="agent",
            content="one",
            round_number=None,
        )
        storage.add_message(
            room_id="room-1",
            seat_id="seat-1",
            sender="skeptic",
            role="agent",
            content="two",
            round_number=None,
        )
        storage.delete_room("room-1")
        _room(storage, room_id="room-2", seats=[_seat("seat-2", "skeptic")])
        message = storage.add_message(
            room_id="room-2",
            seat_id="seat-2",
            sender="skeptic",
            role="agent",
            content="three",
            round_number=None,
        )
        assert message.id == 3


def test_list_rooms_filters_status_and_temporary(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        _room(storage, room_id="active-room", status="active")
        _room(storage, room_id="waiting-room", status="waiting_for_human", seats=[_seat("seat-w", "human", kind="human", backend=None)])
        _room(
            storage,
            room_id="temp-room",
            temporary=True,
            status="waiting_for_human",
            seats=[_seat("seat-temp", "skeptic")],
        )
        storage.add_message(
            room_id="waiting-room",
            seat_id=None,
            sender="human",
            role="human",
            content="later activity",
            round_number=None,
        )

        visible = storage.list_rooms()
        assert [room["id"] for room in visible] == ["waiting-room", "active-room"]
        assert visible[0]["message_count"] == 1
        assert visible[0]["last_activity"] == visible[0]["updated_at"]
        assert all(room["temporary"] is False for room in visible)

        waiting = storage.list_rooms(status="waiting_for_human")
        assert [room["id"] for room in waiting] == ["waiting-room"]

        with_temp = storage.list_rooms(include_temporary=True)
        assert {room["id"] for room in with_temp} == {"active-room", "waiting-room", "temp-room"}
        temp = next(room for room in with_temp if room["id"] == "temp-room")
        assert temp["temporary"] is True
        assert temp["message_count"] == 0


def test_close_room_prunes_temporary_and_keeps_permanent(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        _room(storage, room_id="keep")
        storage.add_message(
            room_id="keep",
            seat_id="seat-1",
            sender="skeptic",
            role="agent",
            content="stay",
            round_number=None,
        )
        kept = storage.close_room("keep")
        assert kept == {
            "room_id": "keep",
            "status": "closed",
            "message_count": 1,
            "pruned": False,
        }
        assert storage.get_room("keep").status == "closed"
        assert storage.count_messages("keep") == 1
        assert storage.count_seats("keep") == 1
        again = storage.close_room("keep")
        assert again["pruned"] is False
        assert again["message_count"] == 1

        _room(storage, room_id="drop", temporary=True, seats=[_seat("seat-t", "skeptic")])
        storage.add_message(
            room_id="drop",
            seat_id="seat-t",
            sender="skeptic",
            role="agent",
            content="gone",
            round_number=1,
        )
        storage.add_message(
            room_id="drop",
            seat_id=None,
            sender="human",
            role="human",
            content="prompt",
            round_number=0,
        )
        pruned = storage.close_room("drop")
        assert pruned == {
            "room_id": "drop",
            "status": "closed",
            "message_count": 2,
            "pruned": True,
        }
        with pytest.raises(KeyError):
            storage.get_room("drop")
        assert storage.count_messages("drop") == 0
        assert storage.count_seats("drop") == 0
        assert storage.list_messages("drop") == []


def test_existing_database_gains_round_cursor(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE rooms (
            id TEXT PRIMARY KEY,
            topic TEXT NOT NULL,
            rule TEXT NOT NULL,
            status TEXT NOT NULL,
            max_rounds INTEGER,
            rounds_completed INTEGER NOT NULL DEFAULT 0,
            rounds_mode TEXT NOT NULL,
            next_seat_index INTEGER NOT NULL DEFAULT 0,
            temporary INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT INTO rooms (
            id, topic, rule, status, max_rounds, rounds_completed,
            rounds_mode, next_seat_index, temporary, created_at, updated_at
        ) VALUES ('room-1', 'Old', 'rounds', 'active', 1, 0, 'sequential', 0, 0, 't0', 't0')
        """
    )
    connection.commit()
    connection.close()

    with Storage(path) as storage:
        room = storage.get_room("room-1")
        assert room.round_cursor == 0
        updated = storage.update_room("room-1", round_cursor=1)
        assert updated.round_cursor == 1


V010_SCHEMA = """
CREATE TABLE rooms (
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

CREATE TABLE seats (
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

CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    seat_id TEXT REFERENCES seats(id) ON DELETE SET NULL,
    sender TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('human', 'host', 'agent', 'system')),
    content TEXT NOT NULL,
    round_number INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_seats_room ON seats(room_id, position);
CREATE INDEX idx_messages_room ON messages(room_id, id);
"""


def test_file_database_enables_wal_and_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "symposia.db"
    with Storage(path) as storage:
        journal = storage._conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = storage._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        foreign_keys = storage._conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert str(journal).lower() == "wal"
        assert int(busy) == 5000
        assert int(foreign_keys) == 1

    connection = sqlite3.connect(path)
    try:
        journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"
    finally:
        connection.close()

    with Storage(path) as reopened:
        busy = reopened._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        journal = reopened._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert int(busy) == 5000
        assert str(journal).lower() == "wal"


def test_v010_database_rebuilds_checks_and_keeps_rows(tmp_path: Path) -> None:
    path = tmp_path / "v010.db"
    connection = sqlite3.connect(path)
    connection.executescript(V010_SCHEMA)
    connection.execute(
        """
        INSERT INTO rooms (
            id, topic, rule, status, max_rounds, rounds_completed, rounds_mode,
            next_seat_index, round_cursor, temporary, created_at, updated_at
        ) VALUES (
            'room-1', 'Keep history', 'rounds', 'waiting_for_human', 3, 1, 'parallel',
            0, 0, 0, '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00'
        )
        """
    )
    connection.execute(
        """
        INSERT INTO seats (
            id, room_id, position, name, kind, agent_name, backend, model, effort,
            network, instructions, timeout_seconds, session_id, last_seen_message_id
        ) VALUES (
            'seat-1', 'room-1', 0, 'skeptic', 'agent', 'skeptic', 'codex', 'gpt', 'high',
            0, 'Be brief.', 300, 'sess-1', 1
        )
        """
    )
    connection.execute(
        """
        INSERT INTO messages (
            room_id, seat_id, sender, role, content, round_number, created_at
        ) VALUES (
            'room-1', 'seat-1', 'skeptic', 'agent', 'kept reply', 1, '2026-01-02T00:00:00+00:00'
        )
        """
    )
    connection.commit()
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE rooms SET status = 'waiting_for_agent' WHERE id = 'room-1'")
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE seats SET backend = 'grokbot' WHERE id = 'seat-1'")
    connection.close()

    with Storage(path) as storage:
        room = storage.get_room("room-1")
        assert room.topic == "Keep history"
        assert room.status == "waiting_for_human"
        assert room.created_at == "2026-01-01T00:00:00+00:00"
        assert room.updated_at == "2026-01-02T00:00:00+00:00"
        assert room.rounds_completed == 1
        assert room.rounds_mode == "parallel"
        seat = storage.get_seat("seat-1")
        assert seat.backend == "codex"
        assert seat.session_id == "sess-1"
        assert seat.last_seen_message_id == 1
        messages = storage.list_messages("room-1")
        assert len(messages) == 1
        assert messages[0].content == "kept reply"
        assert messages[0].created_at == "2026-01-02T00:00:00+00:00"

        updated = storage.update_room("room-1", status="waiting_for_agent")
        assert updated.status == "waiting_for_agent"
        storage._conn.execute("UPDATE seats SET backend = 'grokbot' WHERE id = 'seat-1'")
        storage._conn.commit()
        assert storage.get_seat("seat-1").backend == "grokbot"

        indexes = {
            row[0]
            for row in storage._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_seats_room" in indexes
        assert "idx_messages_room" in indexes
        tables = {
            row[0]
            for row in storage._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "pending_turns" in tables
        assert "room_leases" in tables

    with Storage(path) as again:
        assert again.get_room("room-1").status == "waiting_for_agent"
        assert again.get_seat("seat-1").backend == "grokbot"
        assert again.list_messages("room-1")[0].content == "kept reply"


def test_room_leases_serialize_connections_and_recover_after_expiry(tmp_path: Path) -> None:
    path = tmp_path / "symposia.db"
    with Storage(path) as first, Storage(path) as second:
        _room(first)
        held = first.try_acquire_room_lease("room-1", "owner-a", ttl_seconds=30)
        assert held is not None
        assert held.owner_token == "owner-a"
        blocked = second.try_acquire_room_lease("room-1", "owner-b", ttl_seconds=30)
        assert blocked is None
        renewed = first.renew_room_lease("room-1", "owner-a", ttl_seconds=30)
        assert renewed.owner_token == "owner-a"
        first.release_room_lease("room-1", "owner-a")
        taken = second.try_acquire_room_lease("room-1", "owner-b", ttl_seconds=30)
        assert taken is not None
        assert taken.owner_token == "owner-b"
        second.release_room_lease("room-1", "owner-b")

        stale = first.try_acquire_room_lease("room-1", "owner-a", ttl_seconds=0.15)
        assert stale is not None
        import time

        time.sleep(0.25)
        recovered = second.try_acquire_room_lease("room-1", "owner-b", ttl_seconds=30)
        assert recovered is not None
        assert recovered.owner_token == "owner-b"
        with pytest.raises(RuntimeError, match="not held"):
            first.renew_room_lease("room-1", "owner-a", ttl_seconds=30)
        first.release_room_lease("room-1", "owner-a")
        still = second.get_room_lease("room-1")
        assert still is not None
        assert still.owner_token == "owner-b"


def test_pending_turns_lifecycle_and_atomic_consume(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        _room(storage)
        turn, token = storage.create_pending_turn(
            room_id="room-1",
            seat_id="seat-1",
            round_number=1,
            snapshot_message_id=0,
            remaining_rounds=2,
            ttl_seconds=30,
        )
        assert turn.status == "pending"
        assert turn.token_hash == hash_turn_token(token)
        assert turn.remaining_rounds == 2
        listed = storage.list_pending_turns("room-1")
        assert [item.turn_id for item in listed] == [turn.turn_id]
        loaded = storage.get_pending_turn(turn.turn_id)
        assert loaded is not None
        assert loaded.seat_id == "seat-1"

        with pytest.raises(PendingTurnError, match="already"):
            storage.create_pending_turn(
                room_id="room-1",
                seat_id="seat-1",
                round_number=1,
                snapshot_message_id=0,
            )
        with pytest.raises(PendingTurnError, match="token"):
            storage.consume_pending_turn(
                room_id="room-1",
                seat_id="seat-1",
                turn_id=turn.turn_id,
                token_hash=hash_turn_token("wrong-token"),
            )

        consumed = storage.consume_pending_turn(
            room_id="room-1",
            seat_id="seat-1",
            turn_id=turn.turn_id,
            token_hash=hash_turn_token(token),
        )
        assert consumed.status == "completed"
        assert storage.list_pending_turns("room-1") == []
        with pytest.raises(PendingTurnError, match="already completed"):
            storage.consume_pending_turn(
                room_id="room-1",
                seat_id="seat-1",
                turn_id=turn.turn_id,
                token_hash=hash_turn_token(token),
            )

        expired, expired_token = storage.create_pending_turn(
            room_id="room-1",
            seat_id="seat-1",
            round_number=2,
            snapshot_message_id=0,
            ttl_seconds=0.05,
        )
        import time

        time.sleep(0.12)
        marked = storage.expire_pending_turns("room-1")
        assert [item.turn_id for item in marked] == [expired.turn_id]
        assert storage.get_pending_turn(expired.turn_id).status == "expired"
        with pytest.raises(PendingTurnError, match="already expired"):
            storage.consume_pending_turn(
                room_id="room-1",
                seat_id="seat-1",
                turn_id=expired.turn_id,
                token_hash=hash_turn_token(expired_token),
            )

        failed, failed_token = storage.create_pending_turn(
            room_id="room-1",
            seat_id="seat-1",
            round_number=3,
            snapshot_message_id=0,
            ttl_seconds=30,
        )
        storage.fail_pending_turn(
            room_id="room-1",
            seat_id="seat-1",
            turn_id=failed.turn_id,
            token_hash=hash_turn_token(failed_token),
        )
        assert storage.get_pending_turn(failed.turn_id).status == "failed"


def test_missing_room_raises(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposia.db") as storage:
        with pytest.raises(KeyError):
            storage.get_room("missing")
        with pytest.raises(KeyError):
            storage.add_message(
                room_id="missing",
                seat_id=None,
                sender="human",
                role="human",
                content="hi",
                round_number=None,
            )
