"""Son remediation turu: B-01 (görselli legacy), B-03 (cover_prepare erken dönüşü), N-01 (fotoğraf gönderim hatası kurtarması).

B-01 fikstürü base commit (`cc4f461`) davranışının ürettiği manifest
şekliyle kurulur: base `_prepare_cover_approval` da
`cover_preview_jpg/png` artifact'lerini ve cover içindeki
`visual_preview` alanını üretmiş, base `approve_cover` da teslim kaydı /
`cover_visual` onayı olmadan final onayı yazıp `E_KUYRUKTA`ya geçmiştir.
Fark: oturumda `cover_preview_gate_version` işareti yoktur (base bunu
yazmaz). Onay zinciri store seviyesindeki değişmemiş API'lerle kurulur.
"""
import copy
import os
from pathlib import Path
from types import SimpleNamespace as _NS
from unittest.mock import patch

import pytest
import requests

from core.production_scheduler import ProductionScheduler
from core.session_manifest import SessionError
from telegram import controlled_pipeline_worker as worker
from telegram import telegram_pipeline_worker as tpw
from telegram import vds_bot
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore
from _kurgu_kapak import _fake_kapak_hazirla, _kapak_session, _run_parent_cover_task, _strip_gate_marker


def _mutate(store, sid, fn):
    manifest = store.read(sid)
    return store._write_update(sid, manifest["revision"], fn)


def _visual_legacy_e_session(tmp_path, *, variant="vlegacy", keep_gate=False,
                             final_video=False, e_calisi_yor=False):
    """Base şekli görselli legacy oturum: preview var, teslim kaydı yok,
    cover_visual yok, gate işareti yok (keep_gate=False), eski final onay var."""
    store, flow, sid = _kapak_session(tmp_path, preview=True, variant=variant)
    current = store.read(sid)
    current = store.approve_cover(sid, current["revision"])  # base usulü onay
    current = store.transition(sid, current["revision"], "E_KUYRUKTA")
    if not keep_gate:
        _strip_gate_marker(store, sid)
    if e_calisi_yor or final_video:
        current = store.read(sid)
        current = store.transition(sid, current["revision"], "E_CALISIYOR")
    if final_video:
        current = store.read(sid)
        video = store._session_dir(sid) / "final.mp4"
        video.write_bytes(b"already-rendered-final")
        current = store.register_artifact(sid, current["revision"], "final_video", video)
        payload_path = store._session_dir(sid) / "payload.json"
        payload_path.write_text('{"caption_state": {"reels_aciklamasi": "x"}}', encoding="utf-8")
        store.register_artifact(sid, current["revision"], "payload", payload_path)
    return store, flow, sid


def _rewrite_cover(store, flow, sid, mutate_cover):
    """Cover artifact'ini yeniden yazıp eski usul onay hash'ini günceller."""
    cover = flow._load_json(sid, "cover")
    mutate_cover(cover)
    manifest = flow._register_json(sid, "cover", cover)
    new_hash = manifest["artifacts"]["cover"]["sha256"]

    def fix(current):
        current["approvals"]["cover"]["artifact_hash"] = new_hash

    store._write_update(sid, manifest["revision"], fix)


def _fake_render_factory(captured, rendered_path):
    def fake_render(**kwargs):
        captured.update(kwargs)
        prepared = kwargs.get("prepared_cover") or {}
        if prepared.get("kapak_jpg"):
            captured["prepared_jpg_bytes"] = Path(prepared["kapak_jpg"]).read_bytes()
        return {"final_video": str(rendered_path), "kapak": {"ok": True}}

    return fake_render


# --- B-01 pozitif senaryolar -------------------------------------------------

def test_visual_legacy_e_queue_renders(tmp_path):
    store, flow, sid = _visual_legacy_e_session(tmp_path)
    assert flow._legacy_cover_continuation_ok(store.read(sid)) is True
    rendered = tmp_path / "rendered.mp4"
    rendered.write_bytes(b"legacy-final-video")
    captured = {}
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=_fake_render_factory(captured, rendered)):
        result = flow.run_render(sid, object(), reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"
    # Görselli legacy paketin gerçek JPG'si render'a bağlanır.
    assert captured["prepared_jpg_bytes"] == b"cover-jpg-v1"
    after = store.read(sid)
    # Sahte onay üretilmez: cover_visual yok, teslim kaydı yok.
    assert "cover_visual" not in after["approvals"]
    assert "cover_preview_delivery" not in (after["metadata"] or {})


def test_visual_legacy_resume_then_render(tmp_path):
    store, flow, sid = _visual_legacy_e_session(tmp_path, e_calisi_yor=True)
    current = store.read(sid)
    current = store.transition(sid, current["revision"], "HATA_KURTARILABILIR",
                               error="worker çöktü")
    resumed = flow.resume(sid, current["revision"])
    assert resumed["status"] == "E_CALISIYOR"
    rendered = tmp_path / "rendered2.mp4"
    rendered.write_bytes(b"resumed-final")
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=_fake_render_factory({}, rendered)):
        result = flow.run_render(sid, object(), reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"


def test_visual_legacy_existing_final_video_reused(tmp_path):
    store, flow, sid = _visual_legacy_e_session(tmp_path, final_video=True)
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("mevcut final video tekrar render edilmemeli")):
        result = flow.run_render(sid, object(), reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"
    assert result["final_video"].endswith(".mp4")


def test_visual_legacy_worker_reuse_without_rerender(tmp_path):
    store, flow, sid = _visual_legacy_e_session(
        tmp_path, variant="vlegacy2", final_video=True,
    )
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("render tekrarlanmamalı")):
        reused = worker._existing_render_package(
            flow, sid, store.read(sid), lambda *_a: None,
        )
    assert reused is not None
    final_video, payload = reused
    assert Path(final_video).is_file()
    assert payload["caption_state"]["reels_aciklamasi"] == "x"
    assert store.read(sid)["status"] == "TESLIM_HAZIR"


# --- B-01 negatif varyasyonlar (fail-closed, sahte onay yok) -----------------

def _mut_no_cover_approval(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"].pop("cover", None))


def _mut_cover_hash_mismatch(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"]["cover"].update(artifact_hash="0" * 64))


def _mut_cover_input_mismatch(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"]["cover"].update(input_hash="0" * 64))


def _mut_no_text_approval(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"].pop("text", None))


def _mut_text_checkpoint_mismatch(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"]["text"].update(checkpoint_hash="0" * 64))


def _mut_threads_stale_qa(store, flow, sid):
    _mutate(store, sid, lambda m: m["approvals"]["threads"].update(qa_state_hash="0" * 64))


def _mut_threads_bytes_tampered(store, flow, sid):
    flow._artifact_path(store.read(sid), "threads_state").write_bytes(b"tampered-threads")


def _mut_qa_fail(store, flow, sid):
    manifest = flow._register_json(sid, "qa_state", {
        "overall": "FAIL", "regeneration_targets": ["reels"],
        "qa_unavailable": False, "social_asset_provenance": {},
    })
    new_qa = manifest["artifacts"]["qa_state"]["sha256"]
    _rewrite_cover(store, flow, sid, lambda c: c.update(qa_state_hash=new_qa))


def _mut_qa_binding_mismatch(store, flow, sid):
    _rewrite_cover(store, flow, sid, lambda c: c.update(qa_state_hash="0" * 64))


def _mut_reels_binding_mismatch(store, flow, sid):
    _rewrite_cover(store, flow, sid, lambda c: c.update(reels_state_hash="0" * 64))


def _mut_selected_mismatch(store, flow, sid):
    _rewrite_cover(store, flow, sid, lambda c: c.update(
        selected={"ust": "BAŞKA BAŞLIK", "alt": "x", "vurgu": ""},
    ))


def _mut_jpg_hash_mismatch(store, flow, sid):
    def mutate(cover):
        cover["visual_preview"]["jpg_sha256"] = "0" * 64

    _rewrite_cover(store, flow, sid, mutate)


def _mut_png_hash_mismatch(store, flow, sid):
    def mutate(cover):
        cover["visual_preview"]["png_sha256"] = "0" * 64

    _rewrite_cover(store, flow, sid, mutate)


def _mut_jpg_bytes_tampered(store, flow, sid):
    flow._artifact_path(store.read(sid), "cover_preview_jpg").write_bytes(b"tampered-jpg")


def _mut_png_bytes_tampered(store, flow, sid):
    flow._artifact_path(store.read(sid), "cover_preview_png").write_bytes(b"tampered-png")


def _mut_preview_artifacts_unregistered(store, flow, sid):
    def mutate(manifest):
        manifest["artifacts"].pop("cover_preview_jpg", None)
        manifest["artifacts"].pop("cover_preview_png", None)

    _mutate(store, sid, mutate)


_NEGATIVE_MUTATIONS = {
    "no_cover_approval": _mut_no_cover_approval,
    "cover_hash_mismatch": _mut_cover_hash_mismatch,
    "cover_input_mismatch": _mut_cover_input_mismatch,
    "no_text_approval": _mut_no_text_approval,
    "text_checkpoint_mismatch": _mut_text_checkpoint_mismatch,
    "threads_stale_qa": _mut_threads_stale_qa,
    "threads_bytes_tampered": _mut_threads_bytes_tampered,
    "qa_fail": _mut_qa_fail,
    "qa_binding_mismatch": _mut_qa_binding_mismatch,
    "reels_binding_mismatch": _mut_reels_binding_mismatch,
    "selected_mismatch": _mut_selected_mismatch,
    "jpg_hash_mismatch": _mut_jpg_hash_mismatch,
    "png_hash_mismatch": _mut_png_hash_mismatch,
    "jpg_bytes_tampered": _mut_jpg_bytes_tampered,
    "png_bytes_tampered": _mut_png_bytes_tampered,
    "preview_artifacts_unregistered": _mut_preview_artifacts_unregistered,
}


@pytest.mark.parametrize("mutation_name", list(_NEGATIVE_MUTATIONS))
def test_visual_legacy_negative_variants_blocked(tmp_path, mutation_name):
    store, flow, sid = _visual_legacy_e_session(tmp_path)
    _NEGATIVE_MUTATIONS[mutation_name](store, flow, sid)
    assert flow._legacy_cover_continuation_ok(store.read(sid)) is False
    approvals_before = copy.deepcopy(store.read(sid)["approvals"])
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("bozuk legacy paket render edilmemeli")):
        with pytest.raises(SessionError):
            flow.run_render(sid, object(), reserve_bytes=0)
    after = store.read(sid)
    assert after["status"] == "HATA_KURTARILABILIR"
    assert after["approvals"] == approvals_before  # sahte onay üretilmedi


def test_gate2_session_never_enters_legacy_path(tmp_path):
    store, flow, sid = _visual_legacy_e_session(tmp_path, keep_gate=True)
    manifest = store.read(sid)
    assert manifest["metadata"].get("cover_preview_gate_version") == 2
    assert flow._legacy_cover_continuation_ok(manifest) is False
    approvals_before = copy.deepcopy(manifest["approvals"])
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("gate=2 oturumu legacy ile render edilmemeli")):
        with pytest.raises(SessionError, match="gönderilmeden"):
            flow.run_render(sid, object(), reserve_bytes=0)
    after = store.read(sid)
    assert after["status"] == "HATA_KURTARILABILIR"
    assert after["approvals"] == approvals_before


# --- B-03 + N-01: gerçek worker.main() akışı ---------------------------------

def _ok_response(message_id=777):
    return _NS(ok=True, status_code=200,
               json=lambda: {"ok": True, "result": {"message_id": message_id}})


def _error_response(status_code, description):
    return _NS(ok=False, status_code=status_code,
               json=lambda: {"ok": False, "description": description})


class _RealWorkerHarness:
    """Gerçek scheduler task + ledger + env ile worker.main() çalıştırır.

    Lease watchdog (süreç grubu denetimi) test dışıdır; delivery fencing'i
    gerçek lease doğrulaması üzerinden çalışmaya devam eder.
    """

    def __init__(self, tmp_path, monkeypatch, store, flow, sid, *, action,
                 seed_stage_text=False):
        self.queue_root = tmp_path / "queue"
        self.scheduler = ProductionScheduler(
            root=self.queue_root, max_concurrent=1, auto_reserved_slots=0,
            lease_seconds=180, max_attempts=3,
        )
        self.payloads = TaskPayloadStore(self.queue_root)
        self.task_id = f"tgman_{action}"
        self.payloads.put(self.task_id, {
            "type": "text", "text": "x", "chat_id": 42, "update_id": "1",
            "tone": "dengeli", "mode": "MANUEL", "stage": "C", "action": action,
            "session_id": sid, "note": "",
        })
        self.scheduler.enqueue(
            task_id=self.task_id, session_id=sid, chat_id=42,
            mode="MANUEL", stage="C",
        )
        self.task = self.scheduler.claim_next("real-worker")
        self.ledger = DeliveryLedger(self.queue_root, self.task_id)
        if seed_stage_text:
            self.ledger.initialize_assets({"controlled_stage_C": "pending"})
            self.ledger.begin("controlled_stage_C", 0, 1, lease_valid=lambda: True)
            self.ledger.finish("controlled_stage_C", 0, "delivered", message_id=41)
        self.posts = []

        def fake_post(url, data=None, files=None, timeout=None):
            photo_bytes = None
            if files and "photo" in files:
                photo_bytes = files["photo"][1].read()
            self.posts.append({"url": url, "data": data, "photo": photo_bytes})
            return self.respond()

        self.respond = _ok_response
        monkeypatch.setattr(tpw.requests, "post", fake_post)
        monkeypatch.setattr(tpw, "_DELIVERY_CONTEXT", None)
        monkeypatch.setattr(
            "telegram.delivery_ledger.start_lease_watchdog",
            lambda *a, **k: None,
        )
        monkeypatch.setattr(
            "core.session_manifest.SessionManifestStore",
            lambda *a, **k: store,
        )
        env = {
            "TELEGRAM_BOT_TOKEN": "123456:test-token-for-tests",
            "TELEGRAM_CHAT_ID": "42",
            "TELEGRAM_UPDATE_ID": "1",
            "CONTROLLED_STAGE": "C",
            "CONTROLLED_ACTION": action,
            "CONTROLLED_NOTE": "",
            "CONTROLLED_SESSION_ID": sid,
            "DELIVERY_TASK_ID": self.task_id,
            "DELIVERY_LEDGER_ID": self.task_id,
            "DELIVERY_WORKER_ID": "real-worker",
            "DELIVERY_LEASE_TOKEN": self.task["lease_token"],
            "DELIVERY_QUEUE_ROOT": str(self.queue_root),
            "DELIVERY_PARENT_PID": str(os.getppid()),
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("CONTROLLED_SOURCE_PATH", raising=False)

    def run_parent(self, monkeypatch, store, child):
        sent_messages = []
        monkeypatch.setattr(vds_bot, "_manual_job_calistir", child)
        monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", str(self.queue_root))
        monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
        def fake_send(chat, text, **kw):
            sent_messages.append((chat, text, kw))
            return {"message_id": 900}

        monkeypatch.setattr(vds_bot, "send", fake_send)
        monkeypatch.setattr(vds_bot, "delete_message", lambda *_a: None)
        vds_bot._scheduled_task_run(
            self.task, self.scheduler, self.payloads, "real-worker",
        )
        return sent_messages


def _covers_prepare_session(tmp_path):
    store, flow, sid = _kapak_session(tmp_path, stop_at_kapak=False)
    current = store.read(sid)
    store.approve_threads(sid, current["revision"])
    return store, flow, sid


def test_cover_prepare_ignores_stage_text_ledger_and_sends_photo(tmp_path, monkeypatch):
    store, flow, sid = _covers_prepare_session(tmp_path)
    harness = _RealWorkerHarness(
        tmp_path, monkeypatch, store, flow, sid,
        action="cover_prepare", seed_stage_text=True,
    )
    with patch("core.controlled_pipeline.pipeline_core.kapak_hazirla",
               side_effect=_fake_kapak_hazirla):
        worker.main()
    # Stage-C metni delivered olsa da fotoğraf gerçekten gönderildi.
    assert len(harness.posts) == 1
    assert harness.posts[0]["url"].endswith("/sendPhoto")
    assert harness.posts[0]["photo"] == "jpg::BİRİNCİ BAŞLIK A".encode("utf-8")
    summary = harness.ledger.summary()
    assert summary["assets"]["controlled_cover_preview"]["status"] == "delivered"
    assert summary["assets"]["controlled_stage_C"]["status"] == "delivered"
    # Teslim kaydı doğru hash'lerle yazıldı.
    package = flow.cover_review_package(sid)
    assert package["preview_delivered"] is True
    manifest = store.read(sid)
    assert manifest["metadata"]["cover_preview_delivery"]["jpg_sha256"] == \
        package["preview_jpg_sha256"]
    assert manifest["metadata"]["cover_preview_delivery"]["png_sha256"] == \
        package["preview_png_sha256"]
    # Parent görevi yalnızca fotoğraf + kayıt tamamlanınca completed yapar.
    sent_messages = harness.run_parent(
        monkeypatch, store, lambda _job, lease_context=None: 0,
    )
    assert harness.scheduler.get(harness.task_id)["state"] == "completed"
    assert sent_messages == []


def test_stage_text_delivered_still_short_circuits_text_actions(tmp_path, monkeypatch):
    store, flow, sid = _covers_prepare_session(tmp_path)
    harness = _RealWorkerHarness(
        tmp_path, monkeypatch, store, flow, sid,
        action="threads_review", seed_stage_text=True,
    )
    worker.main()
    assert harness.posts == []  # metin tekrar gönderilmedi


# --- N-01: fotoğraf gönderim hatasında parent kurtarma mesajı ----------------

@pytest.mark.parametrize("kind,status_code", [
    ("http400", 400),
    ("http429", 429),
])
def test_n01_photo_definitive_rejection_recovers_user(tmp_path, monkeypatch, kind, status_code):
    store, flow, sid = _covers_prepare_session(tmp_path)
    harness = _RealWorkerHarness(
        tmp_path, monkeypatch, store, flow, sid, action="cover_prepare",
    )
    harness.respond = lambda: _error_response(
        status_code, "Bad Request" if status_code == 400 else "Too Many Requests",
    )

    def real_child(_job, lease_context=None):
        try:
            with patch("core.controlled_pipeline.pipeline_core.kapak_hazirla",
                       side_effect=_fake_kapak_hazirla):
                worker.main()
        except Exception:
            return 1
        return 0

    sent_messages = harness.run_parent(monkeypatch, store, real_child)
    task = harness.scheduler.get(harness.task_id)
    assert task["state"] == "failed"
    summary = harness.ledger.summary()
    assert summary["assets"]["controlled_cover_preview"]["status"] == "failed_definitive"
    assert len(sent_messages) == 1
    chat_id, text, kwargs = sent_messages[0]
    assert str(chat_id) == "42"
    assert "kesin olarak reddedildi" in text
    callbacks = [
        b["callback_data"] for row in kwargs["reply_markup"]["inline_keyboard"] for b in row
    ]
    assert any(f"ctl:cov_review:{sid}" == cb for cb in callbacks)
    assert any("cover_ai" in cb for cb in callbacks)
    assert not any("cov_ok" in cb for cb in callbacks)
    manifest = store.read(sid)
    assert "cover_preview_delivery" not in (manifest.get("metadata") or {})
    assert "cover_visual" not in manifest["approvals"]


def test_n01_photo_timeout_ambiguous_recovers_without_false_claims(tmp_path, monkeypatch):
    store, flow, sid = _covers_prepare_session(tmp_path)
    harness = _RealWorkerHarness(
        tmp_path, monkeypatch, store, flow, sid, action="cover_prepare",
    )

    def timeout_respond():
        raise requests.exceptions.Timeout("timed out")

    harness.respond = timeout_respond

    def real_child(_job, lease_context=None):
        try:
            with patch("core.controlled_pipeline.pipeline_core.kapak_hazirla",
                       side_effect=_fake_kapak_hazirla):
                worker.main()
        except Exception:
            return 1
        return 0

    sent_messages = harness.run_parent(monkeypatch, store, real_child)
    assert harness.scheduler.get(harness.task_id)["state"] == "failed"
    summary = harness.ledger.summary()
    assert summary["assets"]["controlled_cover_preview"]["status"] == "ambiguous"
    assert len(sent_messages) == 1
    _chat, text, kwargs = sent_messages[0]
    assert "belirsiz" in text.lower()
    assert "ulaştı" not in text  # belirsiz sonuç teslim/onay diye sunulmaz
    callbacks = [
        b["callback_data"] for row in kwargs["reply_markup"]["inline_keyboard"] for b in row
    ]
    assert any("cov_review" in cb for cb in callbacks)
    assert not any("cov_ok" in cb for cb in callbacks)
    manifest = store.read(sid)
    assert "cover" not in manifest["approvals"]


def test_n01_photo_already_delivered_and_recorded_no_recovery(tmp_path, monkeypatch):
    task, sent_messages, _payloads, _task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_prepare",
        photo=True, text=False, recorded=True,
    )
    assert task["state"] == "completed"
    assert sent_messages == []


def test_n01_recovery_callback_works_and_double_click_is_deduped(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    enqueued = []

    class PayloadStore:
        def put(self, task_id, payload):
            enqueued.append(task_id)

    class Scheduler:
        def enqueue(self, **_kwargs):
            pass

    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE",
                        _NS(set=lambda: None))
    callback = {
        "id": "rec-1",
        "data": f"ctl:cov_review:{sid}",
        "from": {"id": 1001}, "message": {"message_id": 77, "chat": {"id": 42, "type": "group"}},
    }
    vds_bot._controlled_callback(callback)
    vds_bot._controlled_callback(callback)  # çift tıklama
    assert len(enqueued) == 2
    assert enqueued[0] == enqueued[1]  # aynı görev kimliği: mükerrer task yok
    assert sid in enqueued[0]


def test_n01_recovery_callback_other_chat_rejected(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    queued, responses = [], []

    def forbidden_enqueue(*_a, **_k):
        queued.append(True)
        raise AssertionError("başka sohbetin callback'i kuyruğa girmemeli")

    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: responses.append((method, params or {})))
    monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", forbidden_enqueue)
    vds_bot._controlled_callback({
        "id": "rec-other",
        "data": f"ctl:cov_review:{sid}",
        "from": {"id": 1001}, "message": {"message_id": 78, "chat": {"id": 43, "type": "group"}},
    })
    assert queued == []
    assert any(method == "answerCallbackQuery" for method, _p in responses)
