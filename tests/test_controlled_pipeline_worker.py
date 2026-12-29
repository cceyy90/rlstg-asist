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
    session_id = "b" * 32
    session_dir = tmp_path / session_id
    session_dir.mkdir()
    image = session_dir / "cover.jpg"
    image.write_bytes(b"jpeg")

    class Store:
        def _session_dir(self, _session_id):
            assert _session_id == session_id
            return session_dir

    sent = []
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
        _delivery_initialize_assets=lambda *_a, **_k: None,
        _tracked_telegram_request=lambda *_a, **_k: None,
        _tracked_send=lambda *_a, **_k: None,
    ))
    monkeypatch.setattr(worker, "_api", lambda method, **kwargs: sent.append((method, kwargs)))
    worker._send_cover(
        42,
        {"cover": {"selected": {"ust": "Başlık"}, "visual_preview": {"ok": True}},
         "manifest": {"artifacts": {"cover_preview_jpg": {"path": "cover.jpg"}}}},
        session_id,
        store=Store(),
    )
    assert sent and sent[0][0] == "sendPhoto"


def test_stage_e_delivery_retry_reuses_existing_final_video_without_rendering(tmp_path):
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"valid-render")

    class Flow:
        def _artifact_path(self, _manifest, name):
            assert name == "final_video"
            return final_video

        def _load_json(self, _session_id, name):
            assert name == "payload"
            return {"caption_state": {"reels_aciklamasi": "approved"}}

        def run_render(self, *_args, **_kwargs):
            raise AssertionError("A delivery-only retry must not render again")

    logs = []
    reused = worker._existing_render_package(
        Flow(), "c" * 32, {"status": "E_CALISIYOR"}, logs.append,
    )
    assert reused == (final_video, {"caption_state": {"reels_aciklamasi": "approved"}})
    assert any("render tekrarlanmıyor" in line for line in logs)


def test_stage_e_first_attempt_does_not_reuse_previous_render(tmp_path):
    class Flow:
        def _artifact_path(self, *_args):
            raise AssertionError("No artifact lookup for a fresh queue stage")

    assert worker._existing_render_package(
        Flow(), "d" * 32, {"status": "E_KUYRUKTA"}, lambda *_: None,
    ) is None
