import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.session_manifest import (
    ActiveSessionExists,
    InsufficientDiskSpace,
    InvalidTransition,
    RevisionConflict,
    SessionManifestStore,
    SessionNotFound,
    check_disk_space,
)


def _session_to_text_approval(store, session):
    for status in (
        "A_CALISIYOR",
        "HIKAYE_BEKLIYOR",
        "B_KUYRUKTA",
        "B_CALISIYOR",
        "SENARYO_BEKLIYOR",
        "METIN_ONAYI_BEKLIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    return session


def _register_and_approve_text(store, session):
    if (session.get("metadata") or {}).get("controlled_pipeline") is True:
        checkpoint_path = store._session_dir(session["session_id"]) / "script_checkpoint.json"
        checkpoint_path.write_text('{"script_state":{},"critic":{"status":"approved"}}', encoding="utf-8")
        session = store.register_artifact(
            session["session_id"], session["revision"], "script_checkpoint", checkpoint_path,
            session["input_hash"],
        )
    text_path = store._session_dir(session["session_id"]) / "approved.txt"
    text_path.write_text("approved script", encoding="utf-8")
    session = store.register_artifact(
        session["session_id"], session["revision"], "text", text_path,
        session["input_hash"],
    )
    text_hash = hashlib.sha256(text_path.read_bytes()).hexdigest()
    return store.approve_text(session["session_id"], session["revision"], text_hash)


def test_session_manifest_persists_schema_revision_and_source(tmp_path):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"original-video")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)

    assert session["schema_version"] == 1
    assert session["session_id"]
    assert session["revision"] == 1
    assert session["status"] == "A_KUYRUKTA"
    assert session["updated_at"] == session["last_user_activity_at"]
    assert session["input_hash"] == hashlib.sha256(b"original-video").hexdigest()
    saved = store.read(session["session_id"])
    copied = Path(store._session_dir(session["session_id"])) / saved["source_video"]["path"]
    assert copied.read_bytes() == b"original-video"


def test_only_one_nonterminal_session_per_chat(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    store.create_session(42)
    with pytest.raises(ActiveSessionExists):
        store.create_session(42)


def test_interaction_state_binds_and_clears_exact_prompt_message_id(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)

    waiting = store.set_interaction_state(
        session["session_id"], session["revision"], "script_feedback",
        prompt_message_id="12345",
    )
    assert waiting["metadata"]["awaiting_input"] == "script_feedback"
    assert waiting["metadata"]["awaiting_input_message_id"] == 12345

    cleared = store.set_interaction_state(
        session["session_id"], waiting["revision"], None,
    )
    assert "awaiting_input" not in cleared["metadata"]
    assert "awaiting_input_message_id" not in cleared["metadata"]

    with pytest.raises(ValueError, match="message ID"):
        store.set_interaction_state(
            session["session_id"], cleared["revision"], "script_feedback",
            prompt_message_id=0,
        )


def test_revision_compare_and_swap_rejects_stale_writer(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)
    updated = store.touch_user_activity(session["session_id"], session["revision"])
    with pytest.raises(RevisionConflict):
        store.update_metadata(session["session_id"], session["revision"], {"x": 1})
    assert store.read(session["session_id"])["revision"] == updated["revision"]


def test_text_approval_is_bound_to_current_revision_and_input_hash(tmp_path):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"video-v1")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)
    session = _session_to_text_approval(store, session)
    session = _register_and_approve_text(store, session)

    approval = session["approvals"]["text"]
    assert approval["revision"] == session["revision"]
    assert approval["input_hash"] == session["input_hash"]
    assert approval["text_hash"] == hashlib.sha256(b"approved script").hexdigest()
    assert approval["artifact_name"] == "text"

    session = store.transition(session["session_id"], session["revision"], "C_KUYRUKTA")
    assert session["status"] == "C_KUYRUKTA"


def test_metadata_revision_invalidates_old_text_approval(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)
    session = _session_to_text_approval(store, session)
    session = _register_and_approve_text(store, session)
    session = store.update_metadata(session["session_id"], session["revision"], {"note": "changed"})

    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "C_KUYRUKTA")


def test_artifact_recovery_requires_manifest_entry_hash_and_input_hash(tmp_path):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)
    artifact = store._session_dir(session["session_id"]) / "story.json"
    artifact.write_text('{"story":"valid"}', encoding="utf-8")

    session = store.register_artifact(
        session["session_id"], session["revision"], "story", artifact, session["input_hash"]
    )
    assert store.recover_artifacts(session["session_id"])["story"] == artifact

    artifact.write_text('{"story":"tampered"}', encoding="utf-8")
    assert store.recover_artifacts(session["session_id"]) == {}


def test_replacing_source_invalidates_approvals_and_derived_artifacts(tmp_path):
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    first.write_bytes(b"source-one")
    second.write_bytes(b"source-two")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=first)
    artifact = store._session_dir(session["session_id"]) / "result.json"
    artifact.write_text("result", encoding="utf-8")
    session = store.register_artifact(
        session["session_id"], session["revision"], "result", artifact
    )
    old_hash = session["input_hash"]

    session = store.replace_source(session["session_id"], session["revision"], second)
    assert session["input_hash"] != old_hash
    assert session["artifacts"] == {}
    assert session["approvals"] == {}
    assert store.recover_artifacts(session["session_id"]) == {}
    assert (store._session_dir(session["session_id"]) / session["source_video"]["path"]).read_bytes() == b"source-two"


def test_recoverable_failure_resumes_only_recorded_state(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)
    session = store.transition(session["session_id"], session["revision"], "A_CALISIYOR")
    session = store.transition(session["session_id"], session["revision"], "HATA_KURTARILABILIR")
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "HATA_KURTARILABILIR")
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "B_KUYRUKTA")
    session = store.transition(session["session_id"], session["revision"], "A_CALISIYOR")
    assert session["status"] == "A_CALISIYOR"
    assert session["resume_state"] is None


def test_delivery_uncertain_retains_artifacts_and_blocks_second_session(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)
    for status in (
        "A_CALISIYOR", "HIKAYE_BEKLIYOR", "B_KUYRUKTA", "B_CALISIYOR",
        "SENARYO_BEKLIYOR", "METIN_ONAYI_BEKLIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    session = _register_and_approve_text(store, session)
    for status in (
        "C_KUYRUKTA", "C_CALISIYOR", "KAPAK_BEKLIYOR", "E_KUYRUKTA",
        "E_CALISIYOR", "TESLIM_HAZIR", "GONDERILIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    media = store._session_dir(session["session_id"]) / "final.mp4"
    media.write_bytes(b"final")
    session = store.transition(session["session_id"], session["revision"], "TESLIM_BELIRSIZ")
    assert media.exists()
    assert store.active_session(42)["session_id"] == session["session_id"]
    with pytest.raises(ActiveSessionExists):
        store.create_session(42)


def test_expiry_never_marks_queued_work_states_stale(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions", ttl_seconds=1)
    session = store.create_session(42)
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    manifest = store.read(sid)
    manifest["last_user_activity_at"] = time.time() - 100
    from core.session_manifest import _atomic_json
    _atomic_json(store._manifest_path(sid), manifest)

    assert store.expire_stale_sessions(now=time.time()) == []
    assert store.read(sid)["status"] == "B_KUYRUKTA"


def test_expiry_preserves_scheduler_owned_session_ids(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions", ttl_seconds=1)
    session = store.create_session(42)
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    manifest = store.read(sid)
    manifest["last_user_activity_at"] = time.time() - 100
    from core.session_manifest import _atomic_json
    _atomic_json(store._manifest_path(sid), manifest)

    assert store.expire_stale_sessions(
        now=time.time(), preserve_session_ids={sid},
    ) == []
    assert store.read(sid)["status"] == "HIKAYE_BEKLIYOR"


def test_expiry_marks_session_and_cleans_media_but_keeps_manifest(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions", ttl_seconds=100)
    session = store.create_session(42)
    session_dir = store._session_dir(session["session_id"])
    media = session_dir / "source.mp4"
    media.write_bytes(b"media")
    old = time.time() - 101
    os.utime(session_dir / "manifest.json", (old, old))
    # Set the persisted activity timestamp to an expired value.
    manifest = store.read(session["session_id"])
    manifest["last_user_activity_at"] = old
    from core.session_manifest import _atomic_json
    _atomic_json(session_dir / "manifest.json", manifest)

    assert store.expire_stale_sessions(now=time.time()) == [session["session_id"]]
    assert store.read(session["session_id"])["status"] == "SURESI_DOLDU"
    assert (session_dir / "manifest.json").exists()
    assert not media.exists()
    assert store.active_session(42) is None


def test_uncertain_delivery_never_expires_or_deletes_media(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions", ttl_seconds=10)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    session = store.create_session(94, source_path=source)
    for status in (
        "A_CALISIYOR", "HIKAYE_BEKLIYOR", "B_KUYRUKTA", "B_CALISIYOR",
        "SENARYO_BEKLIYOR", "METIN_ONAYI_BEKLIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    session = _register_and_approve_text(store, session)
    for status in (
        "C_KUYRUKTA", "C_CALISIYOR", "KAPAK_BEKLIYOR", "E_KUYRUKTA",
        "E_CALISIYOR", "TESLIM_HAZIR", "GONDERILIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    session = store.transition(session["session_id"], session["revision"], "TESLIM_BELIRSIZ")
    media = store._session_dir(session["session_id"]) / "final.mp4"
    media.write_bytes(b"final")
    manifest = store.read(session["session_id"])
    old = time.time() - 100
    manifest["last_user_activity_at"] = old
    from core.session_manifest import _atomic_json
    _atomic_json(store._manifest_path(session["session_id"]), manifest)

    assert store.expire_stale_sessions(now=time.time()) == []
    assert media.exists()
    assert store.read(session["session_id"])["status"] == "TESLIM_BELIRSIZ"
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], manifest["revision"], "SURESI_DOLDU")


def test_terminal_state_cleans_media_and_releases_chat(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)
    media = store._session_dir(session["session_id"]) / "scratch.mp4"
    media.write_bytes(b"scratch")
    session = store.transition(session["session_id"], session["revision"], "IPTAL")
    assert session["status"] == "IPTAL"
    assert not media.exists()
    assert store.active_session(42) is None
    assert store.create_session(42)["status"] == "A_KUYRUKTA"


def test_disk_space_guard_uses_explicit_reserve(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "core.session_manifest.shutil.disk_usage",
        lambda _path: SimpleNamespace(free=1000),
    )
    assert check_disk_space(tmp_path / "not-created", required_bytes=400, reserve_bytes=500) == 1000
    with pytest.raises(InsufficientDiskSpace):
        check_disk_space(tmp_path, required_bytes=600, reserve_bytes=500)


def test_state_machine_rejects_skipped_stage(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42)
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "B_KUYRUKTA")



def test_restart_reads_same_active_session_and_revision(tmp_path):
    root = tmp_path / "sessions"
    first_process = SessionManifestStore(root)
    created = first_process.create_session(777)
    updated = first_process.touch_user_activity(created["session_id"], created["revision"])

    restarted_process = SessionManifestStore(root)
    recovered = restarted_process.active_session(777)
    assert recovered["session_id"] == created["session_id"]
    assert recovered["revision"] == updated["revision"]


def test_register_artifact_rejects_path_traversal_and_symlink_escape(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(97)
    session_dir = store._session_dir(session["session_id"])
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    with pytest.raises(Exception):
        store.register_artifact(
            session["session_id"], session["revision"], "outside", outside
        )

    link_dir = session_dir / "linked"
    link_dir.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(Exception):
        store.register_artifact(
            session["session_id"], session["revision"], "linked",
            link_dir / "outside.txt",
        )


def test_verify_source_rejects_path_traversal_and_symlink(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(98, source_path=source)
    from core.session_manifest import _atomic_json
    manifest_path = store._manifest_path(session["session_id"])
    manifest = store.read(session["session_id"])
    manifest["source_video"]["path"] = "../source.mp4"
    _atomic_json(manifest_path, manifest)
    assert store.verify_source(session["session_id"]) is None

    manifest = store.read(session["session_id"])
    link = store._session_dir(session["session_id"]) / "source-link.mp4"
    link.symlink_to(source)
    manifest["source_video"]["path"] = link.name
    _atomic_json(manifest_path, manifest)
    assert store.verify_source(session["session_id"]) is None


def test_source_verification_rejects_tampered_input(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-content")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(88, source_path=source)

    assert store.verify_source(session["session_id"]).read_bytes() == b"source-content"
    copied = store.verify_source(session["session_id"])
    copied.write_bytes(b"changed-content")
    assert store.verify_source(session["session_id"]) is None


def test_uncertain_delivery_cannot_be_automatically_retried_or_cancelled(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(90, source_path=source)
    for status in (
        "A_CALISIYOR", "HIKAYE_BEKLIYOR", "B_KUYRUKTA", "B_CALISIYOR",
        "SENARYO_BEKLIYOR", "METIN_ONAYI_BEKLIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    session = _register_and_approve_text(store, session)
    for status in (
        "C_KUYRUKTA", "C_CALISIYOR", "KAPAK_BEKLIYOR", "E_KUYRUKTA",
        "E_CALISIYOR", "TESLIM_HAZIR", "GONDERILIYOR",
    ):
        session = store.transition(session["session_id"], session["revision"], status)
    session = store.transition(session["session_id"], session["revision"], "TESLIM_BELIRSIZ")

    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "HATA_KURTARILABILIR")
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "IPTAL")
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "HATA_KALICI")



def test_ttl_never_deletes_media_while_worker_stage_is_running(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions", ttl_seconds=10)
    session = store.create_session(91)
    session = store.transition(session["session_id"], session["revision"], "A_CALISIYOR")
    session_dir = store._session_dir(session["session_id"])
    media = session_dir / "working.mp4"
    media.write_bytes(b"active")
    old = time.time() - 20
    manifest = store.read(session["session_id"])
    manifest["last_user_activity_at"] = old
    from core.session_manifest import _atomic_json
    _atomic_json(session_dir / "manifest.json", manifest)

    assert store.expire_stale_sessions(now=time.time()) == []
    assert media.exists()
    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], manifest["revision"], "SURESI_DOLDU")



def test_corrupt_active_index_is_rebuilt_from_durable_manifests(tmp_path):
    root = tmp_path / "sessions"
    store = SessionManifestStore(root)
    created = store.create_session(1233)
    (root / "active_by_chat.json").write_text('{"broken":', encoding="utf-8")

    restarted = SessionManifestStore(root)
    recovered = restarted.active_session(1233)
    assert recovered["session_id"] == created["session_id"]
    assert json.loads((root / "active_by_chat.json").read_text(encoding="utf-8"))["active_by_chat"]["1233"] == created["session_id"]
    with pytest.raises(ActiveSessionExists):
        restarted.create_session(1233)


def test_missing_session_read_and_update_do_not_create_orphan_directory(tmp_path):
    root = tmp_path / "sessions"
    store = SessionManifestStore(root)
    missing_id = "12345678123456781234567812345678"

    with pytest.raises(SessionNotFound):
        store.read(missing_id)
    with pytest.raises(SessionNotFound):
        store.touch_user_activity(missing_id, 1)

    assert not (root / missing_id).exists()


def test_missing_active_index_is_rebuilt_from_manifest_after_restart(tmp_path):
    root = tmp_path / "sessions"
    store = SessionManifestStore(root)
    created = store.create_session(1234)
    (root / "active_by_chat.json").unlink()

    restarted = SessionManifestStore(root)
    recovered = restarted.active_session(1234)
    assert recovered["session_id"] == created["session_id"]
    assert (root / "active_by_chat.json").exists()
    with pytest.raises(ActiveSessionExists):
        restarted.create_session(1234)



def test_persisted_error_redacts_common_credentials():
    from core.session_manifest import _safe_error_text

    raw = (
        'token=secret-value API_KEY:abc123 '
        'Authorization: Bearer abc.def '
        '123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef '
        'AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345678 '
        '{"api_key": "json-secret"} '
        "{'token': 'dict-secret'} "
        "https://example.test/models?key=url-secret&alt=json"
    )
    safe = _safe_error_text(raw)
    for secret in (
        "secret-value", "abc123", "abc.def",
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345678",
        "json-secret", "dict-secret", "url-secret",
    ):
        assert secret not in safe



def test_user_cancel_cannot_delete_media_while_worker_is_active(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(92)
    session = store.transition(session["session_id"], session["revision"], "A_CALISIYOR")
    media = store._session_dir(session["session_id"]) / "working.mp4"
    media.write_bytes(b"still-in-use")

    with pytest.raises(InvalidTransition):
        store.transition(session["session_id"], session["revision"], "IPTAL")
    assert media.exists()
    assert store.active_session(92)["session_id"] == session["session_id"]



def test_permanent_error_without_new_text_preserves_previous_error(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(95)
    session = store.transition(
        session["session_id"], session["revision"], "HATA_KURTARILABILIR",
        error="önceki tanı",
    )
    session = store.transition(session["session_id"], session["revision"], "A_KUYRUKTA")
    session = store.transition(session["session_id"], session["revision"], "HATA_KALICI")
    assert session["last_error"] == "önceki tanı"


def test_text_approval_rejects_tampered_registered_artifact(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(96, source_path=source)
    session = _session_to_text_approval(store, session)
    text_path = store._session_dir(session["session_id"]) / "approved.txt"
    text_path.write_text("approved script", encoding="utf-8")
    session = store.register_artifact(
        session["session_id"], session["revision"], "text", text_path,
        session["input_hash"],
    )
    text_hash = hashlib.sha256(text_path.read_bytes()).hexdigest()
    text_path.write_text("tampered script", encoding="utf-8")
    with pytest.raises(InvalidTransition):
        store.approve_text(session["session_id"], session["revision"], text_hash)


def test_user_activity_touch_keeps_unchanged_approval_valid(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(93, source_path=source)
    session = _session_to_text_approval(store, session)
    session = _register_and_approve_text(store, session)
    session = store.touch_user_activity(session["session_id"], session["revision"])

    session = store.transition(session["session_id"], session["revision"], "C_KUYRUKTA")
    assert session["status"] == "C_KUYRUKTA"


def test_controlled_session_requires_hash_bound_story_text_and_cover_approvals(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"controlled-source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(
        501, source_path=source, metadata={"controlled_pipeline": True}
    )
    sid = session["session_id"]

    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    with pytest.raises(InvalidTransition):
        store.transition(sid, session["revision"], "B_KUYRUKTA")

    story_path = store._session_dir(sid) / "story.json"
    story_path.write_text('{"story":"approved"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", story_path)
    session = store.approve_story(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")
    session = _register_and_approve_text(store, session)
    session = store.transition(sid, session["revision"], "C_KUYRUKTA")
    session = store.transition(sid, session["revision"], "C_CALISIYOR")
    with pytest.raises(InvalidTransition):
        store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")
    threads_path = store._session_dir(sid) / "threads_state.json"
    threads_path.write_text('{"threads_aciklamasi":"Threads"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "threads_state", threads_path)
    qa_path = store._session_dir(sid) / "qa_state.json"
    qa_path.write_text('{"overall":"PASS"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "qa_state", qa_path)
    session = store.transition(sid, session["revision"], "THREADS_BEKLIYOR")
    with pytest.raises(InvalidTransition):
        store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")
    session = store.approve_threads(sid, session["revision"])
    session = store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")

    with pytest.raises(InvalidTransition):
        store.transition(sid, session["revision"], "E_KUYRUKTA")
    cover_path = store._session_dir(sid) / "cover.json"
    cover_path.write_text('{"cover":"approved"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "cover", cover_path)
    session = store.approve_cover(sid, session["revision"])
    session = store.transition(sid, session["revision"], "E_KUYRUKTA")
    assert session["status"] == "E_KUYRUKTA"


def test_controlled_story_approval_rejects_tampered_artifact(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(502, source_path=source, metadata={"controlled_pipeline": True})
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    story_path = store._session_dir(sid) / "story.json"
    story_path.write_text('{"story":"original"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", story_path)
    story_path.write_text('{"story":"tampered"}', encoding="utf-8")
    with pytest.raises(InvalidTransition):
        store.approve_story(sid, session["revision"])


def test_uncontrolled_legacy_session_keeps_existing_transition_contract(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(503)
    session = store.transition(session["session_id"], session["revision"], "A_CALISIYOR")
    session = store.transition(session["session_id"], session["revision"], "HIKAYE_BEKLIYOR")
    session = store.transition(session["session_id"], session["revision"], "B_KUYRUKTA")
    assert session["status"] == "B_KUYRUKTA"


def test_story_and_cover_approvals_survive_harmless_activity_touches(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(504, source_path=source, metadata={"controlled_pipeline": True})
    sid = session["session_id"]

    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    story_path = store._session_dir(sid) / "story.json"
    story_path.write_text('{"story":"story"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", story_path)
    session = store.approve_story(sid, session["revision"])
    session = store.touch_user_activity(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")
    session = _register_and_approve_text(store, session)
    session = store.transition(sid, session["revision"], "C_KUYRUKTA")
    session = store.transition(sid, session["revision"], "C_CALISIYOR")
    threads_path = store._session_dir(sid) / "threads_state.json"
    threads_path.write_text('{"threads_aciklamasi":"Threads"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "threads_state", threads_path)
    qa_path = store._session_dir(sid) / "qa_state.json"
    qa_path.write_text('{"overall":"PASS"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "qa_state", qa_path)
    session = store.transition(sid, session["revision"], "THREADS_BEKLIYOR")
    session = store.approve_threads(sid, session["revision"])
    session = store.touch_user_activity(sid, session["revision"])
    session = store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")

    cover_path = store._session_dir(sid) / "cover.json"
    cover_path.write_text('{"cover":"cover"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "cover", cover_path)
    session = store.approve_cover(sid, session["revision"])
    session = store.touch_user_activity(sid, session["revision"])
    session = store.transition(sid, session["revision"], "E_KUYRUKTA")
    assert session["status"] == "E_KUYRUKTA"


def test_controlled_pipeline_holds_tts_and_render_behind_user_approvals(tmp_path):
    from unittest.mock import patch

    from core.controlled_pipeline import ControlledPipeline

    source = tmp_path / "source.mp4"
    source.write_bytes(b"original-video")
    store = SessionManifestStore(tmp_path / "sessions")
    flow = ControlledPipeline(store)
    session = flow.create_session(
        777, source, sure_saniye=30, reserve_bytes=0,
        production_notes="Kullanıcı notu", content_tone="dengeli",
    )
    sid = session["session_id"]
    router = object()
    video_state = {"video_identity": {"exact_model": "Test"}, "observed_facts": ["gözlem"]}
    fact_state = {"verified_facts": ["kanıt"]}
    editorial_state = {"story": "hikâye"}
    axis = {"eksen": "gözlem", "eksen_etiketi": "Gözlem", "gerekce": "test"}

    with patch("core.controlled_pipeline.pipeline_core._forensic_analiz_calistir", return_value=(video_state, "forensic")), \
         patch("core.controlled_pipeline.pipeline_core._research_calistir", return_value=(fact_state, "research")), \
         patch("core.controlled_pipeline.pipeline_core.bilgi_yogunlugunu_olc", return_value=axis), \
         patch("core.controlled_pipeline.pipeline_core._editorial_calistir", return_value=(editorial_state, "editorial")):
        story_result = flow.run_story(sid, router)
    assert story_result["manifest"]["status"] == "HIKAYE_BEKLIYOR"

    with pytest.raises(InvalidTransition):
        flow.run_script(sid, router)

    session = flow.approve_story(sid, story_result["manifest"]["revision"])
    assert session["status"] == "B_KUYRUKTA"

    reels_state = {
        "seslendirme_metni": "Onaylanacak senaryo metni.",
        "kapak_basliklari": [{"ust": "TEST KAPAK", "alt": "Alt başlık"}],
    }
    duo_plan = {"mode": "DUO"}
    duo_script = {"segments": [{"speaker": "female", "text": "Merhaba."}]}
    checkpoint = {
        "script_state": {"segments": [{"speaker": "female", "text": "Merhaba."}]},
        "critic": {"status": "approved"},
        "selection": None,
        "mode": "DUO",
        "detective_state": {},
        "hook_state": {},
        "tts_measurements": [],
    }
    wav = tmp_path / "tts.wav"

    def fake_cover(_router, _video_path, _duration, _reels, _video, _fact, _editorial,
                    _notes, _log, folder, kare_filtre=None):
        folder = Path(folder)
        jpg = folder / "kapak.jpg"
        png = folder / "katman.png"
        jpg.write_bytes(b"approved-cover-jpg")
        png.write_bytes(b"approved-cover-layer")
        return {
            "kapak_jpg": str(jpg), "katman_png": str(png),
            "genislik": 1080, "yukseklik": 1920, "saniye": 1.0,
            "kare_kaynagi": "test", "kare_gerekcesi": "test gerekçesi",
            "ust": "TEST KAPAK", "alt": "Alt başlık", "baslik_kaynagi": "hook",
        }

    def fake_agentic(*_args, **kwargs):
        if kwargs.get("defer_tts"):
            return (
                reels_state, "agentic", duo_plan, duo_script, False, None, "DUO", "",
                {"controlled_pending": True, "checkpoint": checkpoint},
            )
        wav.write_bytes(b"fake-wav")
        return (
            reels_state, "agentic", duo_plan, duo_script, True, "fake-tts", "DUO",
            str(wav), {"reels_aciklamasi": "Açıklama", "reels_baslik": "Başlık"},
        )

    with patch("core.controlled_pipeline.agentic_icerik_uretimi", side_effect=fake_agentic) as agentic:
        script_result = flow.run_script(sid, router)
        assert script_result["manifest"]["status"] == "METIN_ONAYI_BEKLIYOR"
        assert agentic.call_args_list[0].kwargs["defer_tts"] is True

        with pytest.raises(InvalidTransition):
            flow.run_audio_qa_cover(sid, router, reserve_bytes=0)

        session = flow.approve_script(
            sid, script_result["manifest"]["revision"], script_result["text_hash"],
        )
        assert session["status"] == "C_KUYRUKTA"
        approved_manifest = store.read(sid)
        assert approved_manifest["approvals"]["text"]["checkpoint_hash"] == approved_manifest["artifacts"]["script_checkpoint"]["sha256"]

        qa_state = {"overall": "PASS", "regeneration_targets": [], "qa_unavailable": False}
        caption_state = {"reels_aciklamasi": "Açıklama", "reels_hashtagleri": []}
        threads_state = {"threads_aciklamasi": "Threads"}

        # Simulate a worker interruption after TTS is durably stored but before QA.
        with patch("core.controlled_pipeline.pipeline_core._arka_planda", return_value=object()), \
             patch("core.controlled_pipeline.pipeline_core._caption_state_normalize", side_effect=RuntimeError("worker restart")):
            with pytest.raises(RuntimeError):
                flow.run_audio_qa_cover(sid, router, reserve_bytes=0)
        interrupted = store.read(sid)
        assert interrupted["status"] == "HATA_KURTARILABILIR"
        resumed_session = flow.resume(sid, interrupted["revision"])
        assert resumed_session["status"] == "C_CALISIYOR"
        tts_calls_before_resume = len(agentic.call_args_list)

        with patch("core.controlled_pipeline.pipeline_core._arka_planda", return_value=object()), \
             patch("core.controlled_pipeline.pipeline_core._threads_future_sonucu", return_value=(threads_state, "threads-model")), \
             patch("core.controlled_pipeline.pipeline_core._caption_state_normalize", return_value=caption_state), \
             patch("core.controlled_pipeline.pipeline_core._caption_eksikse_tamamla", return_value=(caption_state, "agentic")), \
             patch("core.controlled_pipeline.pipeline_core._otv_sosyal_kilitle", return_value=(caption_state, threads_state)), \
             patch("core.controlled_pipeline.pipeline_core._kapak_qa_icin_sec", return_value=reels_state), \
             patch("core.controlled_pipeline.pipeline_core._social_producer_info", return_value={"source": "test"}), \
             patch("core.controlled_pipeline.pipeline_core._qa_calistir", return_value=(qa_state, "qa-model")), \
             patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla", return_value=qa_state), \
             patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula", return_value=qa_state), \
             patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=("PASS", [], {})), \
             patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula", return_value=(reels_state, qa_state)), \
             patch("core.controlled_pipeline.pipeline_core._kapak_qa_adayi", return_value={"ust": "TEST KAPAK", "alt": "Alt başlık", "vurgu": ""}), \
             patch("core.controlled_pipeline.pipeline_core.KAPAK_AKTIF", True), \
             patch("core.controlled_pipeline.pipeline_core.kapak_hazirla", side_effect=fake_cover):
            threads_result = flow.run_audio_qa_cover(sid, router, reserve_bytes=0)
            assert threads_result["manifest"]["status"] == "THREADS_BEKLIYOR"
            assert threads_result["threads_review"] is True
            assert threads_result["threads_state"] == threads_state
            threads_hash = threads_result["manifest"]["artifacts"]["threads_state"]["sha256"]
            flow.approve_threads(sid, threads_result["manifest"]["revision"], threads_hash)
            cover_result = flow.prepare_cover_after_threads_approval(sid, router)
        assert len(agentic.call_args_list) == tts_calls_before_resume
        assert cover_result["manifest"]["status"] == "KAPAK_BEKLIYOR"
        assert cover_result["cover"]["reels_state_hash"] == cover_result["manifest"]["artifacts"]["reels_state"]["sha256"]
        assert cover_result["cover"]["visual_preview"]["jpg_sha256"] == cover_result["manifest"]["artifacts"]["cover_preview_jpg"]["sha256"]
        assert cover_result["cover"]["visual_preview"]["png_sha256"] == cover_result["manifest"]["artifacts"]["cover_preview_png"]["sha256"]
        resumed_checkpoint = agentic.call_args_list[1].kwargs["approved_checkpoint"]
        assert resumed_checkpoint["script_state"] == checkpoint["script_state"]
        assert resumed_checkpoint["_story_context_hashes"] == story_result["story"]["context_hashes"]

    with pytest.raises(InvalidTransition):
        flow.run_render(sid, router, reserve_bytes=0)

    # PR #49: final cover approval requires the delivered-preview record
    # and the hash-bound visual approval for this exact cover artifact.
    package = flow.cover_review_package(sid)
    flow.record_cover_preview_delivery(
        sid, package["preview_jpg_sha256"], package["preview_png_sha256"],
    )
    current = store.read(sid)
    flow.approve_cover_visual(
        sid, current["revision"], current["artifacts"]["cover"]["sha256"],
    )
    session = flow.approve_cover(sid, store.read(sid)["revision"])
    assert session["status"] == "E_KUYRUKTA"

    rendered = tmp_path / "rendered.mp4"

    def fake_render(**kwargs):
        prepared = kwargs["prepared_cover"]
        assert Path(prepared["kapak_jpg"]).read_bytes() == b"approved-cover-jpg"
        assert Path(prepared["katman_png"]).read_bytes() == b"approved-cover-layer"
        rendered.write_bytes(b"final-video")
        return {"final_video": str(rendered), "kapak": {"approved": True}}

    with patch("core.controlled_pipeline.pipeline_core._render_video_stage", side_effect=fake_render):
        result = flow.run_render(sid, router, reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"
    assert Path(result["final_video"]).read_bytes() == b"final-video"



def test_controlled_pipeline_qa_pass_is_strict_and_fail_closed():
    from core.controlled_pipeline import ControlledPipeline

    assert ControlledPipeline._qa_state_passed({
        "overall": "PASS", "regeneration_targets": [], "qa_unavailable": False,
    })
    for value in (None, True, "true", "false", 0, 1, "", [], {}):
        assert not ControlledPipeline._qa_state_passed({
            "overall": "PASS", "regeneration_targets": [], "qa_unavailable": value,
        })
    for targets in (None, (), {}, "[]", ["COVER_FAIL"]):
        assert not ControlledPipeline._qa_state_passed({
            "overall": "PASS", "regeneration_targets": targets, "qa_unavailable": False,
        })
    assert not ControlledPipeline._qa_state_passed({
        "overall": "PASS", "qa_unavailable": False,
    })


def test_controlled_json_artifact_write_is_immutable_when_registration_fails(tmp_path):
    from unittest.mock import patch

    from core.controlled_pipeline import ControlledPipeline

    store = SessionManifestStore(tmp_path / "sessions")
    flow = ControlledPipeline(store)
    session = store.create_session(778, metadata={"controlled_pipeline": True})
    sid = session["session_id"]
    first = flow._register_json(sid, "checkpoint", {"version": 1})
    old_record = first["artifacts"]["checkpoint"]
    old_path = store._session_dir(sid) / old_record["path"]
    old_bytes = old_path.read_bytes()

    with patch.object(store, "register_artifact", side_effect=RuntimeError("simulated CAS failure")):
        with pytest.raises(RuntimeError):
            flow._register_json(sid, "checkpoint", {"version": 2})

    current = store.read(sid)
    assert current["artifacts"]["checkpoint"] == old_record
    assert old_path.read_bytes() == old_bytes
    assert store._verified_named_artifact(
        current, "checkpoint", old_record["sha256"],
    ) == "checkpoint"



def test_controlled_pipeline_qa_unavailable_normalization_is_fail_closed():
    from core.controlled_pipeline import ControlledPipeline

    assert not ControlledPipeline._normalize_qa_unavailable({})
    assert not ControlledPipeline._normalize_qa_unavailable({"qa_unavailable": False})
    for value in (None, True, 0, 1, "", "false", "true", [], {}):
        assert ControlledPipeline._normalize_qa_unavailable({"qa_unavailable": value})


def test_stage_feedback_invalidates_only_its_own_approval(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    session = store.create_session(42, source_path=source, metadata={"controlled_pipeline": True})
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    # Register and approve the story artifact.
    story = store._session_dir(sid) / "story.json"
    story.write_text('{"story":"test"}', encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", story)
    session = store.approve_story(sid, session["revision"])
    # Feedback for the script must not invalidate the approved story.
    session = store.update_stage_feedback(sid, session["revision"], "script", "Fiyatı doğrula.")
    assert session["approvals"]["story"]["approved"] is True
    assert "text" not in session["approvals"]
    assert session["metadata"]["stage_feedback"]["script"] == "Fiyatı doğrula."


def test_controlled_manual_script_replaces_text_and_preserves_story_approval(tmp_path):
    from unittest.mock import patch
    from core.controlled_pipeline import ControlledPipeline

    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source, metadata={
        "controlled_pipeline": True, "sure_saniye": 60, "legacy_voice": "Autonoe",
    })
    sid = session["session_id"]
    # Walk through the existing controlled stages and register the story context.
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    for name, value in (
        ("video_state", {"video": "ok"}),
        ("fact_state", {"facts": []}),
        ("editorial_state", {"core_story": "test"}),
    ):
        path = store._session_dir(sid) / f"{name}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        session = store.register_artifact(sid, session["revision"], name, path)
    story = {"editorial_state": {"core_story": "test"}, "context_hashes": {
        name: session["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    path = store._session_dir(sid) / "story.json"
    path.write_text(json.dumps(story), encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", path)
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    session = store.approve_story(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")

    flow = ControlledPipeline(store)
    artifacts = {
        "duo_plan": {"mode": "DUO"},
        "reels_state": {"seslendirme_metni": "Eski metin"},
        "duo_script": {"segments": []},
        "script_checkpoint": {
            "script_state": {"segments": []}, "critic": {"status": "approved"},
            "selection": None, "mode": "DUO", "detective_state": {},
            "hook_state": {}, "tts_measurements": [],
        },
    }
    for name, value in artifacts.items():
        flow._register_json(sid, name, value)
    text_path = flow._store_bytes(sid, "text", b"Eski metin", ".txt")
    session = store.register_artifact(sid, store.read(sid)["revision"], "text", text_path)

    manual = "KADIN [meraklı]: Merhaba.\nERKEK [şaşırarak]: Gerçekten mi?\nSORU: Siz ne dersiniz"
    with patch("core.candidate_selection._fact_lock_contradiction", return_value=True), \
         patch("core.controlled_pipeline._duo_ritim_kontrolu", return_value={"passed": True, "reason": "ok"}):
        with pytest.raises(Exception, match="Fact Lock verileriyle çelişiyor"):
            flow.set_manual_script(sid, manual)
    with patch("core.controlled_pipeline._duo_ritim_kontrolu", return_value={"passed": False, "reason": "mechanical"}):
        with pytest.raises(Exception, match="ritim kapısından geçmedi"):
            flow.set_manual_script(sid, manual)
    with patch("core.controlled_pipeline.pipeline_core.bilgi_yogunlugunu_olc", return_value={"axis": "test"}), \
         patch("core.controlled_pipeline._duo_ritim_kontrolu", return_value={"passed": True, "reason": ""}):
        result = flow.set_manual_script(sid, manual)
    saved = store.read(sid)
    assert result["text"] == "Merhaba. Gerçekten mi? Siz ne dersiniz?"
    assert result["duo_script"]["segments"][0]["speaker"] == "female"
    assert result["duo_script"]["segments"][1]["speaker"] == "male"
    assert result["duo_script"]["segments"][0]["tts_tag"] == "meraklı"
    warning = result["manual_word_count_warning"]
    assert warning["word_count"] < warning["minimum"]
    assert warning["target"] > 0
    assert saved["approvals"]["story"]["approved"] is True
    assert "text" not in saved["approvals"]
    assert saved["status"] == "METIN_ONAYI_BEKLIYOR"

    revised_checkpoint = {
        "script_state": {"segments": [{"speaker": "female", "text": "Yeni fiyat doğrulandı."}]},
        "critic": {"status": "approved"}, "selection": None, "mode": "DUO",
        "detective_state": {}, "hook_state": {}, "tts_measurements": [],
    }
    revised_reels = {"seslendirme_metni": "Yeni fiyat doğrulandı."}
    revised_duo = {"mode": "DUO"}
    revised_script = {"segments": [{"speaker": "female", "tts_tag": "", "text": "Yeni fiyat doğrulandı."}]}
    fake_result = (revised_reels, "model-x", revised_duo, revised_script, False, None, "DUO", "",
                   {"controlled_pending": True, "checkpoint": revised_checkpoint})
    previous_checkpoint_hash = store.read(sid)["artifacts"]["script_checkpoint"]["sha256"]
    with patch("core.controlled_pipeline.agentic_icerik_uretimi", side_effect=RuntimeError("model unavailable")):
        with pytest.raises(RuntimeError, match="model unavailable"):
            flow.reevaluate_script(sid, object(), "Önceki metni koru; fiyatı düzelt.")
    failed_retry = store.read(sid)
    assert failed_retry["status"] == "METIN_ONAYI_BEKLIYOR"
    assert failed_retry["artifacts"]["script_checkpoint"]["sha256"] == previous_checkpoint_hash
    assert flow._load_json(sid, "script_checkpoint")["manual_user_supplied"] is True
    with patch("core.controlled_pipeline._duo_ritim_kontrolu", return_value={"passed": True, "reason": "ok"}):
        flow.set_manual_script(sid, manual)
    assert "script" not in (store.read(sid).get("metadata", {}).get("stage_feedback") or {})

    with patch("core.controlled_pipeline.agentic_icerik_uretimi", return_value=fake_result) as agentic:
        regenerated = flow.reevaluate_script(sid, object(), "Fiyatı güncelle ama tüm teknik bilgileri koru.")
    assert "Fiyatı güncelle ama tüm teknik bilgileri koru." in agentic.call_args.kwargs["production_notes"]
    assert agentic.call_args.kwargs["defer_tts"] is True
    assert regenerated["text"] == "Yeni fiyat doğrulandı."
    final_manifest = store.read(sid)
    assert final_manifest["approvals"]["story"]["approved"] is True
    assert "text" not in final_manifest["approvals"]
    assert "tts_audio" not in final_manifest["artifacts"]


def test_cover_note_regenerates_titles_and_rechecks_qa_without_rebuilding_audio(tmp_path):
    from unittest.mock import patch
    from core.controlled_pipeline import ControlledPipeline

    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source, metadata={
        "controlled_pipeline": True, "sure_saniye": 60, "legacy_voice": "Autonoe",
        "content_tone": "dengeli", "production_notes": "İlk video notu",
    })
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    for name, value in (("video_state", {"video": "ok"}),
                        ("fact_state", {"facts": []}),
                        ("editorial_state", {"core_story": "test"})):
        path = store._session_dir(sid) / f"{name}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        session = store.register_artifact(sid, session["revision"], name, path)
    story = {"editorial_state": {"core_story": "test"}, "context_hashes": {
        name: session["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    path = store._session_dir(sid) / "story.json"
    path.write_text(json.dumps(story), encoding="utf-8")
    session = store.register_artifact(sid, session["revision"], "story", path)
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    session = store.approve_story(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")
    checkpoint = {"script_state": {"segments": []}, "critic": {"status": "approved"},
                  "detective_state": {}, "hook_state": {}, "mode": "SOLO_FEMALE"}
    for name, value in (("script_checkpoint", checkpoint), ("text", "Approved text")):
        path = store._session_dir(sid) / f"{name}.json"
        path.write_text(json.dumps(value) if isinstance(value, dict) else value, encoding="utf-8")
        session = store.register_artifact(sid, session["revision"], name, path)
    session = store.approve_text(sid, session["revision"], session["artifacts"]["text"]["sha256"])
    session = store.transition(sid, session["revision"], "C_KUYRUKTA")
    session = store.transition(sid, session["revision"], "C_CALISIYOR")

    flow = ControlledPipeline(store)
    artifacts = {
        "reels_state": {"kapak_basliklari": [{"ust": "ESKİ", "alt": "Başlık"}]},
        "duo_plan": {"mode": "SOLO_FEMALE"},
        "duo_script": {"segments": [{"speaker": "female", "text": "Approved text"}]},
        "caption_state": {"reels_aciklamasi": "caption"},
        "threads_state": {"threads": []},
        "qa_state": {"overall": "PASS", "qa_unavailable": False},
    }
    for name, value in artifacts.items():
        flow._register_json(sid, name, value)
    audio = store._session_dir(sid) / "tts.mp3"
    audio.write_bytes(b"audio")
    session = store.register_artifact(sid, store.read(sid)["revision"], "tts_audio", audio)
    context = {"social_asset_provenance": {}, "qa_dependencies": {
        name: session["artifacts"][name]["sha256"]
        for name in ("tts_audio", "reels_state", "duo_plan", "duo_script", "caption_state", "threads_state")
    }}
    flow._register_json(sid, "production_context", context)
    session = store.transition(sid, store.read(sid)["revision"], "THREADS_BEKLIYOR")
    session = store.approve_threads(sid, session["revision"])
    session = store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")

    new_reels = {"kapak_basliklari": [{"ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı"}]}
    qa = {"overall": "PASS", "qa_unavailable": False}
    selected_reels = {
        **new_reels,
        "kapak_secim": {"status": "VERIFIED"},
        "secilen_kapak": new_reels["kapak_basliklari"][0],
    }
    generated_jpg = tmp_path / "generated-cover.jpg"
    generated_png = tmp_path / "generated-layer.png"
    generated_jpg.write_bytes(b"generated-cover-jpg")
    generated_png.write_bytes(b"generated-cover-layer")
    generated_asset = {
        "kapak_jpg": str(generated_jpg), "katman_png": str(generated_png),
        "genislik": 1080, "yukseklik": 1920, "saniye": 1.0,
        "kare_kaynagi": "test", "kare_gerekcesi": "test gerekçesi",
        "ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı", "baslik_kaynagi": "test",
    }
    with patch("core.controlled_pipeline.pipeline_core.kapaklari_yeniden_uret", return_value=new_reels) as cover_ai, \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_icin_sec", return_value=selected_reels) as cover_select, \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_adayi", return_value=new_reels["kapak_basliklari"][0]), \
         patch("core.controlled_pipeline.pipeline_core._qa_calistir", return_value=(qa, "qa-model")) as qa_run, \
         patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=("PASS", [], [])), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula", side_effect=lambda reels, state: (reels, state)), \
         patch.object(flow, "_generate_cover_asset", return_value=generated_asset):
        result = flow.reevaluate_cover(sid, object(), "Daha çarpıcı başlık; eski bilgileri koru.")

    assert result["qa_pass"] is True
    assert result["cover"]["selected"] == new_reels["kapak_basliklari"][0]
    assert result["cover"]["visual_preview"]["jpg_sha256"] == result["manifest"]["artifacts"]["cover_preview_jpg"]["sha256"]
    assert cover_ai.call_args.kwargs["qa_geri_bildirimi"] == "Daha çarpıcı başlık; eski bilgileri koru."
    assert cover_select.called
    expected_cover_note = "İlk video notu\n\nKULLANICININ KAPAK YENİDEN DEĞERLENDİRME NOTU:\nDaha çarpıcı başlık; eski bilgileri koru."
    assert cover_select.call_args.args[6] == expected_cover_note
    assert qa_run.call_args.kwargs["kullanici_notu"] == expected_cover_note
    assert qa_run.called
    saved = store.read(sid)
    assert saved["approvals"]["story"]["approved"] is True
    assert saved["approvals"]["text"]["approved"] is True
    assert "cover" not in saved["approvals"]
    assert saved["artifacts"]["reels_state"]["sha256"] != session["artifacts"]["reels_state"]["sha256"]

    preserved_names = ("reels_state", "qa_state", "production_context")
    preserved_hashes = {name: saved["artifacts"][name]["sha256"] for name in preserved_names}
    failed_reels = {"kapak_basliklari": [{"ust": "QA RED", "alt": "Bu paket kaydedilmemeli"}]}
    failed_selected = {**failed_reels, "kapak_secim": {"status": "VERIFIED"},
                       "secilen_kapak": failed_reels["kapak_basliklari"][0]}
    failed_qa = {"overall": "FAIL", "qa_unavailable": False}
    with patch("core.controlled_pipeline.pipeline_core.kapaklari_yeniden_uret", return_value=failed_reels), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_icin_sec", return_value=failed_selected), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_adayi", return_value=failed_reels["kapak_basliklari"][0]), \
         patch("core.controlled_pipeline.pipeline_core._qa_calistir", return_value=(failed_qa, "qa-model")), \
         patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=("FAIL", ["cover"], ["cover_not_approved"])):
        failed_result = flow.reevaluate_cover(sid, object(), "Bu kez farklı bir kapak dene.")
    assert failed_result["qa_pass"] is False
    after_failed_qa = store.read(sid)
    assert {name: after_failed_qa["artifacts"][name]["sha256"] for name in preserved_names} == preserved_hashes


def test_story_note_reuses_forensic_and_research_artifacts(tmp_path):
    from unittest.mock import patch
    from core.controlled_pipeline import ControlledPipeline

    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source, metadata={
        "controlled_pipeline": True, "sure_saniye": 60,
        "content_tone": "dengeli", "production_notes": "İlk video notu",
    })
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    flow = ControlledPipeline(store)
    for name, value in (("video_state", {"visuals": ["araç"]}),
                        ("fact_state", {"facts": ["doğrulanmış bilgi"]}),
                        ("editorial_state", {"core_story": "Eski açı"})):
        session = flow._register_json(sid, name, value)
    story = {"editorial_state": {"core_story": "Eski açı"}, "context_hashes": {
        name: session["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    session = flow._register_json(sid, "story", story)
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    original_editorial_hash = store.read(sid)["artifacts"]["editorial_state"]["sha256"]
    original_register = store.register_artifact
    failed_story_registration = {"done": False}

    def fail_story_once(session_id, revision, name, path):
        if name == "story" and not failed_story_registration["done"]:
            failed_story_registration["done"] = True
            raise OSError("story artifact commit failed")
        return original_register(session_id, revision, name, path)

    with patch("core.controlled_pipeline.pipeline_core._editorial_calistir",
               return_value=({"core_story": "Geçici yeni açı"}, "model-premium")), \
         patch("core.controlled_pipeline.pipeline_core.bilgi_yogunlugunu_olc", return_value={"axis": "reused"}), \
         patch.object(store, "register_artifact", side_effect=fail_story_once):
        with pytest.raises(OSError, match="story artifact commit failed"):
            flow.reevaluate_story(sid, object(), "Bu haberi kullanıcı maliyeti açısından ele al.")
    after_failed_commit = store.read(sid)
    assert after_failed_commit["artifacts"]["editorial_state"]["sha256"] == original_editorial_hash
    assert flow._load_json(sid, "editorial_state")["core_story"] == "Eski açı"
    assert flow._load_json(sid, "story")["context_hashes"]["editorial_state"] == original_editorial_hash

    with patch("core.controlled_pipeline.pipeline_core._editorial_calistir",
               return_value=({"core_story": "Yeni kullanıcı açısı"}, "model-premium")) as editorial, \
         patch("core.controlled_pipeline.pipeline_core.bilgi_yogunlugunu_olc", return_value={"axis": "reused"}):
        result = flow.reevaluate_story(sid, object(), "Bu haberi kullanıcı maliyeti açısından ele al.")

    notes = editorial.call_args.args[3]
    assert "İlk video notu" in notes
    assert "kullanıcı maliyeti açısından ele al" in notes
    assert result["model"] == "model-premium"
    assert result["story"]["editorial_state"]["core_story"] == "Yeni kullanıcı açısı"



def test_clear_stage_feedback_preserves_artifacts_and_approvals(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    manifest = store.create_session(42, source_path=source, metadata={"controlled_pipeline": True}, reserve_bytes=0)
    manifest = store.update_stage_feedback(manifest["session_id"], manifest["revision"], "script", "önceki not")
    manifest = store.clear_stage_feedback(manifest["session_id"], manifest["revision"], "script")
    assert "script" not in (manifest.get("metadata", {}).get("stage_feedback") or {})
    assert manifest["input_hash"]
    assert manifest["status"] == "A_KUYRUKTA"


def test_definite_telegram_rejection_keeps_session_media_recoverable(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    manifest = store.create_session(43, source_path=source, metadata={}, reserve_bytes=0)
    manifest = store._write_update(
        manifest["session_id"], manifest["revision"],
        lambda value: value.update(status="GONDERILIYOR"),
    )
    manifest = store.transition(
        manifest["session_id"], manifest["revision"], "HATA_KURTARILABILIR",
        error="Telegram teslimatı: HTTP 429",
    )
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert manifest["resume_state"] == "E_CALISIYOR"
    assert store.verify_source(manifest["session_id"]).is_file()
    resumed = store.transition(manifest["session_id"], manifest["revision"], "E_CALISIYOR")
    assert resumed["status"] == "E_CALISIYOR"
    assert store.verify_source(manifest["session_id"]).is_file()


def test_ambiguous_telegram_delivery_cannot_be_marked_recoverable(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    manifest = store.create_session(44, source_path=source, metadata={}, reserve_bytes=0)
    manifest = store._write_update(
        manifest["session_id"], manifest["revision"],
        lambda value: value.update(status="GONDERILIYOR"),
    )
    manifest = store.transition(manifest["session_id"], manifest["revision"], "TESLIM_BELIRSIZ")
    with pytest.raises(InvalidTransition):
        store.transition(manifest["session_id"], manifest["revision"], "HATA_KURTARILABILIR",
                         error="Telegram teslimatı: belirsiz")


def test_manual_story_removes_stale_ai_selection_fields_and_reuses_research(tmp_path):
    from core.controlled_pipeline import ControlledPipeline

    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    store = SessionManifestStore(tmp_path / "sessions")
    manifest = store.create_session(45, source_path=source, metadata={"controlled_pipeline": True}, reserve_bytes=0)
    sid = manifest["session_id"]
    manifest = store.transition(sid, manifest["revision"], "A_CALISIYOR")
    editorial = {
        "core_story": "Eski AI hikâyesi", "discussion_territory": "Eski açı",
        "selection_rationale": "Eski gerekçe", "why_it_matters": "Eski neden",
        "primary_facts": ["Eski gerçek"], "story_options": [{"title": "Eski"}],
        "selected_story_index": 0, "selected_story_category": "old",
        "audience_trigger": "Eski tetikleyici", "things_to_avoid": ["Eski"],
        "visual_moments": ["Videodaki kare"],
    }
    for name, value in (("video_state", {"video": "ok"}), ("fact_state", {"facts": ["verified"]}),
                        ("editorial_state", editorial)):
        path = store._session_dir(sid) / f"{name}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        manifest = store.register_artifact(sid, manifest["revision"], name, path)
    story = {"editorial_state": editorial, "context_hashes": {
        name: manifest["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    path = store._session_dir(sid) / "story.json"
    path.write_text(json.dumps(story), encoding="utf-8")
    manifest = store.register_artifact(sid, manifest["revision"], "story", path)
    manifest = store.transition(sid, manifest["revision"], "HIKAYE_BEKLIYOR")
    before = {name: manifest["artifacts"][name]["sha256"] for name in ("video_state", "fact_state")}

    result = ControlledPipeline(store).set_manual_story(sid, "Kullanıcının seçtiği yeni konu")
    updated = result["story"]["editorial_state"]
    assert updated["core_story"] == "Kullanıcının seçtiği yeni konu"
    assert updated["visual_moments"] == ["Videodaki kare"]
    for key in ("story_options", "selected_story_index", "selected_story_category", "why_it_matters",
                "primary_facts", "audience_trigger", "things_to_avoid"):
        assert key not in updated
    current = store.read(sid)
    assert {name: current["artifacts"][name]["sha256"] for name in before} == before


def test_safe_local_stage_e_failure_is_recoverable_but_not_mislabeled_as_telegram(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    manifest = store.create_session(46, source_path=source, metadata={}, reserve_bytes=0)
    manifest = store._write_update(
        manifest["session_id"], manifest["revision"],
        lambda value: value.update(status="GONDERILIYOR"),
    )
    manifest = store.transition(
        manifest["session_id"], manifest["revision"], "HATA_KURTARILABILIR",
        error="Kontrollü Stage E: FileNotFoundError",
    )
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert manifest["resume_state"] == "E_CALISIYOR"
    assert manifest["last_error"] == "Kontrollü Stage E: FileNotFoundError"


def test_unclassified_stage_e_failure_is_not_allowed_to_retry_from_sending(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    manifest = store.create_session(47, source_path=source, metadata={}, reserve_bytes=0)
    manifest = store._write_update(
        manifest["session_id"], manifest["revision"],
        lambda value: value.update(status="GONDERILIYOR"),
    )
    with pytest.raises(InvalidTransition):
        store.transition(
            manifest["session_id"], manifest["revision"], "HATA_KURTARILABILIR",
            error="UnexpectedError",
        )


def test_reevaluate_script_failure_keeps_qa_kaldi_until_replacement_is_ready(monkeypatch):
    from core.controlled_pipeline import ControlledPipeline

    class Store:
        def __init__(self):
            self.manifest = {
                "session_id": "c" * 32, "revision": 1, "status": "QA_KALDI",
                "metadata": {"controlled_pipeline": True, "sure_saniye": 30,
                             "content_tone": "dengeli", "legacy_voice": "Autonoe"},
                "artifacts": {"text": {"sha256": "old-text-hash"}},
                "approvals": {"story": {"approved": True}},
            }

        def read(self, _session_id):
            return dict(self.manifest)

        def update_stage_feedback(self, _session_id, revision, stage, note):
            assert revision == self.manifest["revision"]
            assert stage == "script"
            self.manifest["revision"] += 1
            self.manifest.setdefault("metadata", {}).setdefault("stage_feedback", {})[stage] = note
            return dict(self.manifest)

        def transition(self, _session_id, revision, status):
            assert revision == self.manifest["revision"]
            if self.manifest["status"] == "QA_KALDI" and status != "METIN_ONAYI_BEKLIYOR":
                raise AssertionError("Unexpected transition")
            self.manifest["revision"] += 1
            self.manifest["status"] = status
            return dict(self.manifest)

    store = Store()
    flow = ControlledPipeline(store)
    flow._require_controlled = lambda _manifest: None
    flow._require_artifact_approval = lambda *_args: None
    flow._verify_story_context = lambda *_args: None
    flow._load_json = lambda _sid, name: (
        {"editorial_state": {}} if name == "story" else {}
    )
    monkeypatch.setattr(
        "core.controlled_pipeline.agentic_icerik_uretimi",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("model unavailable")),
    )

    with pytest.raises(RuntimeError, match="model unavailable"):
        flow.reevaluate_script("c" * 32, object(), "Eski metni koru; yeniden dene.")

    assert store.manifest["status"] == "QA_KALDI"
    assert store.manifest["artifacts"]["text"]["sha256"] == "old-text-hash"
    assert store.manifest["metadata"]["stage_feedback"]["script"] == "Eski metni koru; yeniden dene."



def test_operator_resolves_ambiguous_delivery_as_delivered(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    manifest = store.create_session(42, source_path=source, reserve_bytes=0)
    session_id = manifest["session_id"]
    manifest = store._write_update(
        session_id, manifest["revision"],
        lambda current: current.update(status="TESLIM_BELIRSIZ"),
    )

    resolved = store.resolve_ambiguous_delivery(
        session_id, manifest["revision"], delivered=True,
    )

    assert resolved["status"] == "TESLIM_EDILDI"
    assert resolved["metadata"]["delivery_operator_resolution"]["outcome"] == "delivered"
    assert store.active_session(42) is None


def test_operator_resolves_ambiguous_delivery_as_not_delivered(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    manifest = store.create_session(42, source_path=source, reserve_bytes=0)
    session_id = manifest["session_id"]
    manifest = store._write_update(
        session_id, manifest["revision"],
        lambda current: current.update(status="TESLIM_BELIRSIZ"),
    )

    resolved = store.resolve_ambiguous_delivery(
        session_id, manifest["revision"], delivered=False,
    )

    assert resolved["status"] == "HATA_KALICI"
    assert resolved["metadata"]["delivery_operator_resolution"]["outcome"] == "not_delivered"
    assert store.active_session(42) is None


def test_operator_cannot_resolve_a_non_ambiguous_delivery(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    manifest = store.create_session(42, source_path=source, reserve_bytes=0)

    with pytest.raises(InvalidTransition, match="Yalnız belirsiz teslimat"):
        store.resolve_ambiguous_delivery(
            manifest["session_id"], manifest["revision"], delivered=True,
        )


def test_register_artifacts_atomic_commits_complete_package_and_clears_owned_revision(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(991)
    session_dir = store._session_dir(session["session_id"])
    first = session_dir / "caption.json"
    second = session_dir / "threads.json"
    first.write_text('{"caption":"ready"}', encoding="utf-8")
    second.write_text('{"threads":"ready"}', encoding="utf-8")

    feedback = store.update_stage_feedback(
        session["session_id"], session["revision"], "caption", "Yeni caption",
    )
    requested = store.request_stage_revision(
        session["session_id"], feedback["revision"], "caption",
        task_id="caption-task-1", kind="caption_manual",
    )
    committed = store.register_artifacts_atomic(
        session["session_id"], requested["revision"],
        {"caption_state": first, "threads_state": second},
        input_hash=session["input_hash"],
        stages=["caption"], stage_owner="caption-task-1",
        clear_feedback_stages=["caption"],
    )

    assert committed["revision"] == requested["revision"] + 1
    assert committed["artifacts"]["caption_state"]["sha256"] == hashlib.sha256(
        first.read_bytes(),
    ).hexdigest()
    assert committed["artifacts"]["threads_state"]["sha256"] == hashlib.sha256(
        second.read_bytes(),
    ).hexdigest()
    assert "caption" not in committed["metadata"].get("pending_revisions", {})
    assert "caption" not in committed["metadata"].get("stage_feedback", {})


def test_register_artifacts_atomic_rejects_stale_revision_without_partial_manifest_update(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(992)
    session_dir = store._session_dir(session["session_id"])
    first = session_dir / "one.json"
    second = session_dir / "two.json"
    first.write_text('{"one":1}', encoding="utf-8")
    second.write_text('{"two":2}', encoding="utf-8")
    advanced = store.touch_user_activity(session["session_id"], session["revision"])

    with pytest.raises(RevisionConflict):
        store.register_artifacts_atomic(
            session["session_id"], session["revision"],
            {"one": first, "two": second},
        )
    current = store.read(session["session_id"])
    assert current["revision"] == advanced["revision"]
    assert "one" not in current["artifacts"]
    assert "two" not in current["artifacts"]


def test_caption_feedback_stage_is_supported_and_clearable(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(993)
    updated = store.update_stage_feedback(
        session["session_id"], session["revision"], "caption", "Yeni açıklama",
    )
    assert updated["metadata"]["stage_feedback"]["caption"] == "Yeni açıklama"
    requested = store.request_stage_revision(
        session["session_id"], updated["revision"], "caption",
        task_id="caption-task-2", kind="caption_manual",
    )
    cleared = store.clear_stage_feedback(
        session["session_id"], requested["revision"], "caption",
    )
    assert "caption" not in cleared["metadata"].get("stage_feedback", {})


def test_register_artifacts_atomic_rejects_a_different_revision_owner(tmp_path):
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(994)
    session_dir = store._session_dir(session["session_id"])
    artifact = session_dir / "caption-owner.json"
    artifact.write_text('{"caption":"new"}', encoding="utf-8")
    requested = store.request_stage_revision(
        session["session_id"], session["revision"], "caption",
        task_id="owner-one", kind="caption_manual",
    )

    with pytest.raises(RevisionConflict, match="ownership"):
        store.register_artifacts_atomic(
            session["session_id"], requested["revision"],
            {"caption_state": artifact}, stages=["caption"],
            stage_owner="owner-two",
        )
    current = store.read(session["session_id"])
    assert "caption_state" not in current["artifacts"]
    assert current["metadata"]["pending_revisions"]["caption"]["task_id"] == "owner-one"
