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


def test_thread_preferences_and_google_policy(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = StateStore(db_path)

    assert store.get_google_allowed() is False
    assert store.get_thread_preference("C1", "200.01") is None

    store.set_thread_model("C1", "200.01", "claude-opus-5-5-high")
    store.set_pending_prompt("C1", "200.01", "build api")
    pref = store.get_thread_preference("C1", "200.01")
    assert pref is not None
    assert pref.preferred_model == "claude-opus-5-5-high"
    assert pref.pending_prompt == "build api"

    store.set_thread_model("C1", "200.01", None)
    pref_after_clear_model = store.get_thread_preference("C1", "200.01")
    assert pref_after_clear_model is not None
    assert pref_after_clear_model.preferred_model is None
    assert pref_after_clear_model.pending_prompt == "build api"

    store.set_google_allowed(True)
    reopened = StateStore(db_path)
    assert reopened.get_google_allowed() is True
    reopened.set_google_allowed(False)
    assert reopened.get_google_allowed() is False


def test_quota_watchers_crud(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    assert store.list_quota_watchers() == []

    w = store.upsert_quota_watcher("C1", "100.01", "U1", "2026-12-15T18:00:00Z")
    assert w.user_id == "U1"
    watchers = store.list_quota_watchers()
    assert len(watchers) == 1
    assert watchers[0].reset_at == "2026-12-15T18:00:00Z"

    assert store.delete_quota_watcher("C1", "100.01") is True
    assert store.delete_quota_watcher("C1", "100.01") is False
    assert store.list_quota_watchers() == []
