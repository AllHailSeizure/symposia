"""SQLite storage for rooms, seats, and messages."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from symposium.storage import Storage, default_db_path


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
    monkeypatch.delenv("SYMPOSIUM_DB_PATH", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_db_path() == tmp_path / ".symposium" / "symposium.db"

    custom = tmp_path / "custom" / "rooms.db"
    monkeypatch.setenv("SYMPOSIUM_DB_PATH", str(custom))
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
    with Storage(tmp_path / "symposium.db") as storage:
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
    with Storage(tmp_path / "symposium.db") as storage:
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
    with Storage(tmp_path / "symposium.db") as storage:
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
    with Storage(tmp_path / "symposium.db") as storage:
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


def test_missing_room_raises(tmp_path: Path) -> None:
    with Storage(tmp_path / "symposium.db") as storage:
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
