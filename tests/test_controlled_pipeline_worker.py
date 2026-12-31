import sys
from types import SimpleNamespace

import pytest

from telegram import controlled_pipeline_worker as worker


def test_worker_main_persists_redacted_child_error_for_parent(monkeypatch):
    manifest = {"session_id": "a" * 32, "revision": 4, "status": "METIN_ONAYI_BEKLIYOR"}

    class Store:
        def read(self, _session_id):
            return dict(manifest)

        def _write_update(self, _session_id, _revision, mutate):
            mutate(manifest)
            manifest["revision"] += 1
            return dict(manifest)

    from core import session_manifest
    monkeypatch.setattr(session_manifest, "SessionManifestStore", Store)
    monkeypatch.setenv("CONTROLLED_SESSION_ID", manifest["session_id"])
    monkeypatch.setattr(worker, "_main", lambda: (_ for _ in ()).throw(RuntimeError("API_KEY=private-value")))

    with pytest.raises(RuntimeError, match="API_KEY"):
        worker.main()
    assert "private-value" not in manifest["last_error"]
    assert "[REDACTED]" in manifest["last_error"]


def test_send_cover_uses_the_active_session_store_root(tmp_path, monkeypatch):
    import hashlib

    session_id = "b" * 32
    session_dir = tmp_path / session_id
    session_dir.mkdir()
    image = session_dir / "cover.jpg"
    image.write_bytes(b"jpeg")
    layer = session_dir / "katman.png"
    layer.write_bytes(b"png-layer")
    jpg_hash = hashlib.sha256(b"jpeg").hexdigest()
    png_hash = hashlib.sha256(b"png-layer").hexdigest()

    class Store:
        def _session_dir(self, _session_id):
            assert _session_id == session_id
            return session_dir

        def read(self, _session_id):
            assert _session_id == session_id
            return {"artifacts": {
                "cover": {"sha256": "c" * 64},
                "cover_preview_jpg": {"path": "cover.jpg", "sha256": jpg_hash},
                "cover_preview_png": {"path": "katman.png", "sha256": png_hash},
            }}

    sent = []
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
        _delivery_initialize_assets=lambda *_a, **_k: None,
        _tracked_telegram_request=lambda *_a, **_k: None,
        _tracked_send=lambda *_a, **_k: None,
    ))
    monkeypatch.setattr(worker, "_api", lambda method, **kwargs: sent.append((method, kwargs)))
    sent_preview = worker._send_cover(
        42,
        {"cover": {"selected": {"ust": "Başlık"},
                   "visual_preview": {"jpg_sha256": jpg_hash, "png_sha256": png_hash}},
         "manifest": {"artifacts": {"cover_preview_jpg": {"path": "cover.jpg"}}}},
        session_id,
        store=Store(),
    )
    assert sent and sent[0][0] == "sendPhoto"
    assert sent_preview == {"jpg_sha256": jpg_hash, "png_sha256": png_hash}
    assert f"ctl:cov_ok:{session_id}:{'c' * 16}" in sent[0][1]["data"]["reply_markup"]



def test_send_cover_initializes_default_store_before_reading_manifest(monkeypatch):
    from core import session_manifest

    session_id = "e" * 32
    calls = []

    class Store:
        def read(self, requested_session_id):
            assert requested_session_id == session_id
            return {"artifacts": {"cover": {"sha256": "f" * 64}}}

        def _session_dir(self, requested_session_id):
            assert requested_session_id == session_id
            return __import__("pathlib").Path("/nonexistent-controlled-session")

    monkeypatch.setattr(session_manifest, "SessionManifestStore", Store)
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
        _delivery_initialize_assets=lambda *_a, **_k: None,
        _tracked_telegram_request=lambda *_a, **_k: None,
    ))
    monkeypatch.setattr(worker, "_api", lambda method, **kwargs: calls.append((method, kwargs)))

    # PR #49: without a real visual preview there is no text-only approval
    # path; nothing is sent (and therefore no approval button exists).
    with pytest.raises(RuntimeError, match="önizleme"):
        worker._send_cover(
            42,
            {"cover": {"selected": {"ust": "Başlık"}}, "manifest": {"artifacts": {}}},
            session_id,
            store=None,
        )

    assert calls == []

def test_stage_e_delivery_retry_reuses_existing_final_video_without_rendering(tmp_path):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"valid-render")

    transitions = []

    class Store:
        def transition(self, _session_id, _revision, status):
            transitions.append(status)
            return {"status": status}

    class Flow:
        store = Store()

        def _artifact_path(self, _manifest, name):
            assert name == "final_video"
            return final_video

        def _load_json(self, _session_id, name):
            if name == "payload":
                return {"caption_state": {"reels_aciklamasi": "approved"}}
            if name == "story":
                return {"editorial_state": {}}
            if name == "qa_state":
                return {"overall": "PASS"}
            raise AssertionError(f"Unexpected artifact: {name}")

        def _require_artifact_approval(self, *_args):
            return None

        def _verify_cover_binding(self, *_args, **_kwargs):
            return None

        def _legacy_cover_continuation_ok(self, _manifest):
            return False

        def _verify_story_context(self, *_args):
            return None

        def _qa_state_passed(self, _state):
            return True

        def _render_used_approved_cover(self, _manifest, _payload):
            return True

        def run_render(self, *_args, **_kwargs):
            raise AssertionError("A delivery-only retry must not render again")

    logs = []
    reused = worker._existing_render_package(
        Flow(), "c" * 32, {"status": "E_CALISIYOR", "revision": 1}, logs.append,
    )
    assert reused == (final_video, {"caption_state": {"reels_aciklamasi": "approved"}})
    assert any("render tekrarlanmıyor" in line for line in logs)
    assert transitions == ["TESLIM_HAZIR"]


def test_stage_e_first_attempt_does_not_reuse_previous_render(tmp_path):
    class Flow:
        def _artifact_path(self, *_args):
            raise AssertionError("No artifact lookup for a fresh queue stage")

    assert worker._existing_render_package(
        Flow(), "d" * 32, {"status": "E_KUYRUKTA"}, lambda *_: None,
    ) is None


def test_stage_e_reuse_transitions_real_manifest_to_delivery_ready(tmp_path):
    from core.controlled_pipeline import ControlledPipeline
    from core.session_manifest import SessionManifestStore

    store = SessionManifestStore(tmp_path / "sessions")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    manifest = store.create_session(42, source_path=source, metadata={"controlled_pipeline": True}, reserve_bytes=0)
    sid = manifest["session_id"]
    manifest = store._write_update(
        sid, manifest["revision"], lambda current: current.update(status="E_CALISIYOR")
    )
    final_video = store._session_dir(sid) / "final.mp4"
    final_video.write_bytes(b"rendered")
    manifest = store.register_artifact(sid, manifest["revision"], "final_video", final_video)
    payload_path = store._session_dir(sid) / "payload.json"
    payload_path.write_text('{"caption_state":{"reels_aciklamasi":"approved"}}', encoding="utf-8")
    manifest = store.register_artifact(sid, manifest["revision"], "payload", payload_path)

    flow = ControlledPipeline(store)
    flow._require_artifact_approval = lambda *_args: None
    flow._verify_cover_binding = lambda *_args, **_kwargs: None
    flow._legacy_cover_continuation_ok = lambda _manifest: False
    flow._verify_story_context = lambda *_args: None
    flow._qa_state_passed = lambda _state: True
    flow._load_json = lambda _session_id, name: (
        {"editorial_state": {}} if name == "story"
        else {"overall": "PASS"} if name == "qa_state"
        else __import__("json").loads(payload_path.read_text(encoding="utf-8"))
    )

    result = worker._existing_render_package(flow, sid, store.read(sid), lambda *_: None)
    assert result == (final_video, {"caption_state": {"reels_aciklamasi": "approved"}})
    assert store.read(sid)["status"] == "TESLIM_HAZIR"


def test_worker_redaction_masks_telegram_urls_bearer_and_query_keys():
    value = (
        "https://api.telegram.org/bot123456:telegram-secret-token/sendMessage "
        "Authorization: Bearer bearer-secret ?key=query-secret API_KEY=plain-secret"
    )
    redacted = worker._redact_error(value)
    for secret in ("telegram-secret-token", "bearer-secret", "query-secret", "plain-secret"):
        assert secret not in redacted
    assert "[REDACTED]" in redacted



def test_manual_retry_rejects_a_different_incoming_video(tmp_path):
    from core.session_manifest import sha256_file

    original = tmp_path / "original.mp4"
    replacement = tmp_path / "replacement.mp4"
    original.write_bytes(b"video-A")
    replacement.write_bytes(b"video-B")
    existing = {"input_hash": sha256_file(original)}

    with pytest.raises(RuntimeError, match="başka bir MANUEL videonun oturumu açık"):
        worker._verify_existing_source(existing, replacement)


def test_manual_retry_accepts_the_same_incoming_video(tmp_path):
    from core.session_manifest import sha256_file

    original = tmp_path / "original.mp4"
    retry = tmp_path / "retry.mp4"
    original.write_bytes(b"same-video")
    retry.write_bytes(b"same-video")
    worker._verify_existing_source({"input_hash": sha256_file(original)}, retry)


def test_script_approval_callback_token_is_bound_to_structured_checkpoint_hash():
    text_digest = "a" * 64
    checkpoint_digest = "b" * 64
    manifest = {"artifacts": {
        "text": {"sha256": text_digest},
        "script_checkpoint": {"sha256": checkpoint_digest},
    }}
    token = worker._approval_token(manifest, "script_checkpoint")
    button = worker._button("Onayla", "script_ok", "b" * 32, token)

    assert token == checkpoint_digest[:16]
    assert token != text_digest[:16]
    assert button["callback_data"] == f"ctl:script_ok:{'b' * 32}:{checkpoint_digest[:16]}"
    assert len(button["callback_data"].encode("utf-8")) <= 64


def test_controlled_text_chunks_preserve_content_with_utf16_safe_boundaries():
    text = ("Başlık ve içerik 🙂 " * 260) + ("🚀" * 2300) + " son."
    chunks = worker._controlled_text_chunks(text)

    assert "".join(chunks) == text
    assert len(chunks) > 1
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3500 for chunk in chunks)


def test_long_story_text_uses_utf16_safe_chunks_and_keeps_keyboard_on_last_part(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
        _delivery_initialize_assets=lambda *_a, **_k: None,
    ))
    monkeypatch.setattr(
        worker, "_tracked_send",
        lambda chat, text, keyboard, key, **kwargs: calls.append((chat, text, keyboard, key, kwargs)),
    )
    text = "Hikâye 🙂 " * 500
    keyboard = {"inline_keyboard": [[{"text": "Onayla"}]]}

    worker._send_long_text(42, text, keyboard, delivery_key="controlled_stage_A")

    assert "".join(item[1] for item in calls) == text
    assert len(calls) > 1
    assert all(len(item[1].encode("utf-16-le")) // 2 <= 3500 for item in calls)
    assert all(item[2] is None for item in calls[:-1])
    assert calls[-1][2] == keyboard
    assert all(item[3] == "controlled_stage_A" for item in calls)
