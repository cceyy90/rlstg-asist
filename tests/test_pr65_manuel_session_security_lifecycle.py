"""PR #65 — MANUEL session ownership, safe expiry and render preflight."""
import pytest

from core.controlled_pipeline import ControlledPipeline
from core.session_manifest import SessionError, SessionManifestStore
from telegram import vds_bot


def test_pr65_controlled_session_persists_telegram_owner(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = ControlledPipeline(store).create_session(
        42, source, sure_saniye=30, owner_user_id=1001, reserve_bytes=0,
    )
    assert session["metadata"]["owner_user_id"] == "1001"


def test_pr65_empty_hash_valid_tts_artifact_is_rejected_before_render(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)
    audio = store._session_dir(session["session_id"]) / "empty.wav"
    audio.write_bytes(b"")
    session = store.register_artifact(
        session["session_id"], session["revision"], "tts_audio", audio,
    )

    with pytest.raises(SessionError, match="boş veya eksik"):
        ControlledPipeline(store)._verified_render_audio_path(session)


def test_pr65_manual_worker_receives_session_owner_id(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        vds_bot, "_worker_calistir",
        lambda env, **kwargs: captured.update(env) or 0,
    )
    vds_bot._manual_job_calistir({
        "chat_id": 42, "user_id": "1001", "stage": "B",
        "action": "script_ai", "session_id": "session-pr65",
    })
    assert captured["TELEGRAM_USER_ID"] == "1001"


def test_pr65_group_owner_is_explicit_but_private_chat_can_use_telegram_identity():
    assert vds_bot._telegram_user_matches_owner(1001, 42, "group", "1001") is True
    assert vds_bot._telegram_user_matches_owner(1002, 42, "group", "1001") is False
    assert vds_bot._telegram_user_matches_owner(42, 42, "private", "") is True
    assert vds_bot._telegram_user_matches_owner(1001, 42, "group", "") is False


def test_pr65_sender_identity_is_enforced_for_real_group_updates():
    assert vds_bot._telegram_user_matches_owner(1001, 42, "group", "1001") is True
    assert vds_bot._telegram_user_matches_owner(1002, 42, "group", "1001") is False
    assert vds_bot._telegram_user_matches_owner(None, 42, "group", "1001") is False
    # Missing Telegram sender identity is never sufficient for authorization,
    # including legacy sessions that do not have a recorded owner.
    assert vds_bot._telegram_user_matches_owner(None, 42, "group", "") is False
    assert vds_bot._telegram_user_matches_owner(None, 42, "private", "") is False
