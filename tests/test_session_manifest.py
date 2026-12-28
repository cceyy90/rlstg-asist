import hashlib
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
    session = store.approve_text(session["session_id"], session["revision"], session["input_hash"])

    approval = session["approvals"]["text"]
    assert approval["revision"] == session["revision"]
    assert approval["input_hash"] == session["input_hash"]

    session = store.transition(session["session_id"], session["revision"], "C_KUYRUKTA")
    assert session["status"] == "C_KUYRUKTA"


def test_metadata_revision_invalidates_old_text_approval(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(42, source_path=source)
    session = _session_to_text_approval(store, session)
    session = store.approve_text(session["session_id"], session["revision"])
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
    session = store.approve_text(session["session_id"], session["revision"])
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
    session = store.approve_text(session["session_id"], session["revision"])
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
        "token=secret-value API_KEY:abc123 "
        "Authorization: Bearer abc.def "
        "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef "
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345678"
    )
    safe = _safe_error_text(raw)
    assert "secret-value" not in safe
    assert "abc123" not in safe
    assert "abc.def" not in safe
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef" not in safe
    assert "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345678" not in safe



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



def test_user_activity_touch_keeps_unchanged_approval_valid(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    store = SessionManifestStore(tmp_path / "sessions")
    session = store.create_session(93, source_path=source)
    session = _session_to_text_approval(store, session)
    session = store.approve_text(session["session_id"], session["revision"])
    session = store.touch_user_activity(session["session_id"], session["revision"])

    session = store.transition(session["session_id"], session["revision"], "C_KUYRUKTA")
    assert session["status"] == "C_KUYRUKTA"
