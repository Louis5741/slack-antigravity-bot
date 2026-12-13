"""Tests for SQLite thread session persistence."""

from pathlib import Path

from slack_agy_bot.state_store import StateStore


def test_state_store_crud_and_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "state.db"
    store = StateStore(db_path)

    assert store.get_session("C1", "100.01") is None

    created = store.upsert_session("C1", "100.01", "conv-abc", "100.02")
    assert created.conversation_id == "conv-abc"
    assert created.last_seen_ts == "100.02"

    # Re-open from a fresh StateStore instance to ensure disk persistence.
    reopened = StateStore(db_path)
    loaded = reopened.get_session("C1", "100.01")
    assert loaded is not None
    assert loaded.conversation_id == "conv-abc"
    assert loaded.last_seen_ts == "100.02"

    reopened.upsert_session("C1", "100.01", "conv-abc", "105.99")
    updated = reopened.get_session("C1", "100.01")
    assert updated is not None
    assert updated.last_seen_ts == "105.99"

    assert reopened.delete_session("C1", "100.01") is True
    assert reopened.delete_session("C1", "100.01") is False
    assert reopened.get_session("C1", "100.01") is None
