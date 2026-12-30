"""Claude bulguları B-01..B-06/B-09 için regresyon testleri (PR #49 düzeltmesi).

- B-01: kapı öncesi (legacy) E_KUYRUKTA/E_CALISIYOR oturumları kilitlenmez;
  eski onay zinciri doğrulandığında devam eder, güncel oturumlar önizleme
  kapısına tabi kalır, bozuk legacy paket güvenle kurtarılabilir hatada durur.
- B-02: fotoğraf gönderimi ile manifest teslim kaydı ayrı başarı koşullarıdır;
  kayıt RevisionConflict için sınırlı kez yeniden denenir (fotoğraf
  tekrar gönderilmez), kalıcı başarısızlıkta görev parent tarafından
  tamamlanmış sayılmaz ve cov_review kurtarma yolu sunulur.
- B-03: fotoğraf ``controlled_cover_preview`` ledger anahtarıyla izlenir;
  stage-C metni fotoğraf teslimini kanıtlamaz.
- B-04: legacy ``cover_ok`` düğmesi onay vermez/render başlatmaz; güncel
  kurtarma klavyesini sunar, çift tıklama görev üretmez.
- B-05: başlık değişimi/reevaluate'te QA geçse bile görsel üretimi veya hash
  doğrulaması başarısızsa önceki geçerli paket (onaylarıyla) korunur.
- B-06: yeni paket tek revision'da atomik commit edilir; çakışmada eski
  paket ve daha yeni callback onayları korunur.
- B-09: Threads QA rebind'i tüm önkoşulları içeride doğrular; olmayan veya
  geçersiz onayı asla oluşturmaz/taşımmaz.
"""
import sys
from types import SimpleNamespace as _NS
from unittest.mock import patch

import pytest

from core.production_scheduler import ProductionScheduler
from core.session_manifest import RevisionConflict, SessionError
from telegram import controlled_pipeline_worker as worker
from telegram import vds_bot
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore
from test_manual_cover_preview import (
    _Stack,
    _deliver_and_approve_visual,
    _kapak_session,
    _norm,
    _pick_patches,
    _record_preview,
    _titles,
    _worker_no_context,
)


def _strip_gate_marker(store, sid):
    def mutate(current):
        current["metadata"].pop("cover_preview_gate_version", None)

    manifest = store.read(sid)
    return store._write_update(sid, manifest["revision"], mutate)


def _legacy_e_session(tmp_path, *, final_video=False):
    """Pre-PR49 şekli: görselsiz cover artifact + eski usul final onay + E_*."""
    store, flow, sid = _kapak_session(tmp_path, preview=False, variant="legacy")
    current = store.read(sid)
    current = store.approve_cover(sid, current["revision"])
    current = store.transition(sid, current["revision"], "E_KUYRUKTA")
    _strip_gate_marker(store, sid)
    if final_video:
        current = store.read(sid)
        video = store._session_dir(sid) / "final.mp4"
        video.write_bytes(b"already-rendered")
        current = store.register_artifact(sid, current["revision"], "final_video", video)
        payload_path = store._session_dir(sid) / "payload.json"
        payload_path.write_text('{"caption_state": {"reels_aciklamasi": "x"}}', encoding="utf-8")
        current = store.register_artifact(sid, current["revision"], "payload", payload_path)
        current = store.transition(sid, current["revision"], "E_CALISIYOR")
    return store, flow, sid


# --- B-01: legacy E kuyruğu kilitlenmez, güncel kapı korunur ----------------

def test_legacy_e_queue_renders_on_old_approval_chain(tmp_path):
    store, flow, sid = _legacy_e_session(tmp_path)
    rendered = tmp_path / "rendered.mp4"
    rendered.write_bytes(b"legacy-final")
    seen = {}

    def fake_render(**kwargs):
        seen.update(kwargs)
        return {"final_video": str(rendered), "kapak": {}}

    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=fake_render):
        result = flow.run_render(sid, object(), reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"
    assert seen["prepared_cover"] == {}  # legacy pakette görsel önizleme yok
    assert store.read(sid)["approvals"]["cover"]["approved"] is True


def test_legacy_e_existing_final_video_reused_without_rerender(tmp_path):
    store, flow, sid = _legacy_e_session(tmp_path, final_video=True)
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("mevcut final video tekrar render edilmemeli")):
        result = flow.run_render(sid, object(), reserve_bytes=0)
    assert result["manifest"]["status"] == "TESLIM_HAZIR"
    assert result["final_video"].endswith(".mp4")


def test_current_gate_session_without_preview_record_stays_blocked(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    current = store.read(sid)
    current = flow.approve_cover(sid, current["revision"])  # -> E_KUYRUKTA
    assert current["metadata"].get("cover_preview_gate_version") == 2

    def strip(manifest):
        manifest["metadata"].pop("cover_preview_delivery", None)
        manifest["approvals"].pop("cover_visual", None)

    store._write_update(sid, store.read(sid)["revision"], strip)
    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("render kapalı kalmalı")):
        with pytest.raises(SessionError, match="gönderilmeden"):
            flow.run_render(sid, object(), reserve_bytes=0)
    after = store.read(sid)
    assert after["status"] == "HATA_KURTARILABILIR"
    assert after["resume_state"] == "E_CALISIYOR"


def test_corrupt_legacy_package_fails_safely_and_preserves_media(tmp_path):
    store, flow, sid = _legacy_e_session(tmp_path)
    cover_path = flow._artifact_path(store.read(sid), "cover")
    cover_path.write_bytes(b"tampered-cover")
    with pytest.raises(SessionError):
        flow.run_render(sid, object(), reserve_bytes=0)
    after = store.read(sid)
    assert after["status"] == "HATA_KURTARILABILIR"
    # Medya/senaryo/TTS silinmez: oturum ve artifact dosyaları korunur.
    assert (store._session_dir(sid) / "manifest.json").is_file()
    assert flow._artifact_path(after, "tts_audio").is_file()


def test_legacy_kapak_session_cannot_receive_fabricated_approval(tmp_path):
    store, flow, sid = _kapak_session(tmp_path, preview=False)
    _strip_gate_marker(store, sid)
    with pytest.raises(SessionError, match="önizleme"):
        flow.approve_cover(sid, store.read(sid)["revision"])
    after = store.read(sid)
    assert after["status"] == "KAPAK_BEKLIYOR"
    assert "cover" not in after["approvals"]


# --- B-02: kayıt retry'ı fotoğrafı tekrar göndermez -------------------------

def test_manifest_record_retries_conflict_without_resending_photo(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)
    sends = []

    def fake_api(method, **_kwargs):
        sends.append(method)
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(worker, "_api", fake_api)
    original_record = store.record_cover_preview_delivery
    attempts = {"n": 0}

    def flaky_record(session_id, revision, jpg, png):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise RevisionConflict("uyumsuz revision")
        return original_record(session_id, revision, jpg, png)

    monkeypatch.setattr(store, "record_cover_preview_delivery", flaky_record)
    result = {"cover": flow._load_json(sid, "cover"), "manifest": store.read(sid)}
    worker._send_cover_and_record(flow, 42, result, sid, store=store)
    assert sends == ["sendPhoto"]  # tek fotoğraf, kayıt retry'ı tekrar göndermez
    assert attempts["n"] == 3
    assert flow.cover_review_package(sid)["preview_delivered"] is True


def test_manifest_record_persistent_failure_raises_without_resend(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)
    sends = []

    def fake_api(method, **_kwargs):
        sends.append(method)
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(worker, "_api", fake_api)

    def always_conflict(session_id, revision, jpg, png):
        raise RevisionConflict("kalıcı çakışma")

    monkeypatch.setattr(store, "record_cover_preview_delivery", always_conflict)
    result = {"cover": flow._load_json(sid, "cover"), "manifest": store.read(sid)}
    with pytest.raises(RevisionConflict):
        worker._send_cover_and_record(flow, 42, result, sid, store=store)
    assert sends == ["sendPhoto"]  # kayıt başarısız olsa da fotoğraf ikinci kez gitmez
    manifest = store.read(sid)
    assert "cover_preview_delivery" not in (manifest.get("metadata") or {})


# --- B-02/B-03: parent tamamlama koşulu (gerçek scheduler + ledger) ---------

def _run_parent_cover_task(tmp_path, monkeypatch, *, action, photo, text, recorded):
    queue_root = tmp_path / "queue"
    scheduler = ProductionScheduler(
        root=queue_root, max_concurrent=1, auto_reserved_slots=0,
        lease_seconds=180, max_attempts=3,
    )
    payloads = TaskPayloadStore(queue_root)
    store, flow, sid = _kapak_session(tmp_path)
    if recorded:
        _record_preview(flow, sid)
    task_id = f"tgman_{action}"
    payloads.put(task_id, {
        "type": "text", "text": "x", "chat_id": 42, "update_id": "1",
        "tone": "dengeli", "mode": "MANUEL", "stage": "C", "action": action,
        "session_id": sid, "note": "",
    })
    scheduler.enqueue(task_id=task_id, session_id=sid, chat_id=42, mode="MANUEL", stage="C")
    task = scheduler.claim_next("parent-worker")
    ledger = DeliveryLedger(queue_root, task_id)
    sent_messages = []

    def fake_child(_job, lease_context=None):
        if photo:
            ledger.initialize_assets({"controlled_cover_preview": "pending"})
            ledger.begin("controlled_cover_preview", 0, 1, lease_valid=lambda: True)
            ledger.finish("controlled_cover_preview", 0, "delivered", message_id=99)
        if text:
            ledger.initialize_assets({"controlled_stage_C": "pending"})
            ledger.begin("controlled_stage_C", 0, 1, lease_valid=lambda: True)
            ledger.finish("controlled_stage_C", 0, "delivered", message_id=100)
        return 0

    monkeypatch.setattr(vds_bot, "_manual_job_calistir", fake_child)
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", str(queue_root))
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "send",
                        lambda chat, text_value, **kw: sent_messages.append((chat, text_value, kw)))
    monkeypatch.setattr(vds_bot, "delete_message", lambda *_a: None)
    vds_bot._scheduled_task_run(task, scheduler, payloads, "parent-worker")
    return scheduler.get(task_id), sent_messages, payloads, task_id


def test_parent_photo_delivered_but_unrecorded_does_not_complete(tmp_path, monkeypatch):
    task, sent_messages, _payloads, _task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_prepare",
        photo=True, text=False, recorded=False,
    )
    assert task["state"] != "completed"
    texts = [text for _chat, text, _kw in sent_messages]
    assert any("teslim kaydı tamamlanamadı" in text for text in texts)
    keyboards = [kw.get("reply_markup") for _c, _t, kw in sent_messages if kw.get("reply_markup")]
    callbacks = [b["callback_data"] for kb in keyboards for row in kb["inline_keyboard"] for b in row]
    assert any("cov_review" in cb for cb in callbacks)


def test_parent_photo_and_record_both_delivered_completes(tmp_path, monkeypatch):
    task, _sent, payloads, task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_prepare",
        photo=True, text=False, recorded=True,
    )
    assert task["state"] == "completed"
    with pytest.raises(Exception):
        payloads.get(task_id)


def test_parent_stage_text_alone_never_proves_photo(tmp_path, monkeypatch):
    task, _sent, _payloads, _task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_prepare",
        photo=False, text=True, recorded=False,
    )
    assert task["state"] != "completed"


def test_parent_zero_exit_alone_never_completes_photo_task(tmp_path, monkeypatch):
    task, _sent, _payloads, _task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_prepare",
        photo=False, text=False, recorded=False,
    )
    assert task["state"] != "completed"


def test_parent_text_action_still_completes_on_stage_text(tmp_path, monkeypatch):
    task, _sent, _payloads, _task_id = _run_parent_cover_task(
        tmp_path, monkeypatch, action="cover_titles",
        photo=False, text=True, recorded=False,
    )
    assert task["state"] == "completed"


# --- B-03: worker fotoğrafı ayrı ledger anahtarıyla gönderir ----------------

def test_worker_photo_uses_dedicated_cover_preview_key(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    sent = {}
    initialized = {}

    def fake_tracked(method, *, data=None, files=None, **kwargs):
        sent.update(method=method, delivery_key=kwargs.get("delivery_key"))
        return {"result": {"message_id": 7}}

    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", _NS(
        _delivery_context=lambda: (object(), lambda: True),
        _delivery_initialize_assets=lambda statuses: initialized.update(statuses),
        _tracked_telegram_request=fake_tracked,
    ))
    result = {"cover": flow._load_json(sid, "cover")}
    worker._send_cover(42, result, sid, store=store)
    assert sent["method"] == "sendPhoto"
    assert sent["delivery_key"] == "controlled_cover_preview"
    assert initialized == {"controlled_cover_preview": "pending"}


# --- B-04: legacy cover_ok onay vermez, kurtarma klavyesi sunar -------------

def _bot_fixtures(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    queued, edits, sent_messages, responses = [], [], [], []

    def fake_edit(chat_id, message_id, text, keyboard=None):
        edits.append((chat_id, message_id, text, keyboard))

    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: responses.append((method, params or {})))
    monkeypatch.setattr(vds_bot, "edit", fake_edit)
    monkeypatch.setattr(vds_bot, "send",
                        lambda chat, text, **kw: sent_messages.append((chat, text, kw)))
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task",
                        lambda *a, **k: queued.append((a, k)))
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    return store, flow, sid, digest, queued, edits, sent_messages, responses


def _callback(sid, data, chat=42):
    return {
        "id": "cb-legacy",
        "data": data,
        "message": {"message_id": 5, "chat": {"id": chat}},
    }


def test_legacy_cover_ok_grants_nothing_and_offers_recovery(tmp_path, monkeypatch):
    store, _flow, sid, digest, queued, edits, _sent, _resp = _bot_fixtures(tmp_path, monkeypatch)
    before = store.read(sid)
    vds_bot._controlled_callback(_callback(sid, f"ctl:cover_ok:{sid}:{digest[:16]}"))
    assert queued == []
    after = store.read(sid)
    assert after["revision"] == before["revision"]
    assert "cover" not in after["approvals"] and "cover_visual" not in after["approvals"]
    assert after["status"] == "KAPAK_BEKLIYOR"
    assert edits and "eski kapak onay" in edits[0][2]
    callbacks = [
        b["callback_data"] for row in edits[0][3]["inline_keyboard"] for b in row
    ]
    assert any("cov_review" in cb for cb in callbacks)
    assert any("cover_ai" in cb for cb in callbacks)
    assert not any("cov_ok" in cb for cb in callbacks)  # teslim kaydı yokken onay yok


def test_legacy_cover_ok_double_click_creates_no_task_or_approval(tmp_path, monkeypatch):
    store, _flow, sid, digest, queued, edits, _sent, _resp = _bot_fixtures(tmp_path, monkeypatch)
    callback = _callback(sid, f"ctl:cover_ok:{sid}:{digest[:16]}")
    vds_bot._controlled_callback(callback)
    vds_bot._controlled_callback(callback)
    assert queued == []
    assert len(edits) == 2  # aynı mesaj düzenlenir; görev/şekil çoğaltılmaz
    after = store.read(sid)
    assert "cover" not in after["approvals"] and "cover_visual" not in after["approvals"]


def test_legacy_cover_ok_other_chat_and_stale_token_get_no_approval(tmp_path, monkeypatch):
    store, _flow, sid, digest, queued, edits, _sent, responses = _bot_fixtures(tmp_path, monkeypatch)
    # Başka sohbet: oturum sohbeti eşleşmediği için kurtarma bile sunulmaz.
    vds_bot._controlled_callback(_callback(sid, f"ctl:cover_ok:{sid}:{digest[:16]}", chat=43))
    assert edits == [] and queued == []
    # Yanlış/eski token bile onay üretmez; yalnızca kurtarma klavyesi gider.
    responses.clear()
    vds_bot._controlled_callback(_callback(sid, f"ctl:cover_ok:{sid}:{'0' * 16}"))
    assert queued == []
    assert edits and "eski kapak onay" in edits[0][2]
    assert "cover_visual" not in store.read(sid)["approvals"]


# --- B-05: üretim başarısızsa önceki paket aynen korunur --------------------

def test_generation_exception_is_not_swallowed(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    manifest = store.read(sid)
    with patch("core.controlled_pipeline.pipeline_core.kapak_hazirla",
               side_effect=RuntimeError("ffmpeg patladı")):
        with pytest.raises(SessionError, match="üretilemedi"):
            flow._generate_cover_asset(
                sid, object(), manifest, lambda *_a: None, flow._load_json(sid, "reels_state"),
            )


def test_title_pick_generation_failure_preserves_previous_package(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    cover_hash = before["artifacts"]["cover"]["sha256"]
    stack, _calls = _pick_patches()
    with _Stack(stack), \
         patch.object(flow, "_generate_cover_asset",
                      side_effect=SessionError("görsel üretilemedi")):
        result = flow.select_cover_title(sid, object(), 1, cover_hash)
    assert result["qa_pass"] is False
    after = store.read(sid)
    assert after["revision"] == before["revision"]  # atomik: hiç yazım yok
    for name in ("cover", "reels_state", "qa_state", "production_context",
                 "cover_preview_jpg", "cover_preview_png", "threads_state"):
        assert after["artifacts"][name]["sha256"] == before["artifacts"][name]["sha256"]
    assert after["approvals"]["cover_visual"]["artifact_hash"] == cover_hash
    assert after["approvals"]["threads"]["qa_state_hash"] == \
        before["approvals"]["threads"]["qa_state_hash"]
    assert flow._has_valid_threads_approval(after) is True
    assert flow.cover_review_package(sid)["preview_delivered"] is True


def test_title_pick_missing_generated_file_preserves_previous_package(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    cover_hash = before["artifacts"]["cover"]["sha256"]
    stack, _calls = _pick_patches()
    missing_asset = {
        "kapak_jpg": str(store._session_dir(sid) / "yok.jpg"),
        "katman_png": str(store._session_dir(sid) / "yok.png"),
        "ust": _titles("a")[1]["ust"], "alt": _titles("a")[1]["alt"],
    }
    with _Stack(stack), \
         patch.object(flow, "_generate_cover_asset", return_value=missing_asset):
        result = flow.select_cover_title(sid, object(), 1, cover_hash)
    assert result["qa_pass"] is False
    after = store.read(sid)
    assert after["revision"] == before["revision"]
    assert after["approvals"]["cover_visual"]["artifact_hash"] == cover_hash


def test_reevaluate_generation_failure_preserves_package_and_approvals(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    titles = _titles("a")
    candidate = {
        "seslendirme_metni": "Onaylı seslendirme metni.",
        "kapak_basliklari": [dict(t) for t in titles],
        "secilen_kapak": dict(_norm(titles[1])),
        "kapak_secim": {"kaynak": "model", "status": "VERIFIED", "secilen_index": 1},
    }

    def fake_apply(reels, state):
        return reels, {**state, "cover_asset_status": {
            "scope": "title", "status": "VERIFIED", "reason": "", "checks": [],
        }}

    with patch("core.controlled_pipeline.pipeline_core.kapaklari_yeniden_uret",
               return_value=candidate), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_icin_sec",
               return_value=candidate), \
         patch("core.controlled_pipeline.pipeline_core._qa_calistir",
               return_value=({"overall": "PASS", "qa_unavailable": False}, "qa-model")), \
         patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla",
               side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula",
               side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz",
               return_value=("PASS", [], [])), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula",
               side_effect=fake_apply), \
         patch.object(flow, "_generate_cover_asset",
                      side_effect=SessionError("görsel üretilemedi")):
        result = flow.reevaluate_cover(sid, object(), "Daha vurucu başlık olsun.")
    assert result["qa_pass"] is False
    after = store.read(sid)
    assert after["revision"] == before["revision"]  # feedback bile yazılmadı
    assert after["artifacts"]["cover"]["sha256"] == before["artifacts"]["cover"]["sha256"]
    assert after["approvals"]["cover_visual"]["artifact_hash"] == \
        before["approvals"]["cover_visual"]["artifact_hash"]
    assert "cover" not in (after["metadata"].get("stage_feedback") or {})


# --- B-06: tek atomik commit, çakışmada eski paket korunur -------------------

def test_title_pick_success_commits_exactly_one_revision(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    cover_hash = before["artifacts"]["cover"]["sha256"]
    stack, _calls = _pick_patches()
    with _Stack(stack):
        result = flow.select_cover_title(sid, object(), 2, cover_hash)
    assert result["qa_pass"] is True and result["title_changed"] is True
    after = store.read(sid)
    assert after["revision"] == before["revision"] + 1  # tek atomik commit
    assert "cover" not in after["approvals"]
    assert "cover_visual" not in after["approvals"]
    assert "cover_preview_delivery" not in (after["metadata"] or {})
    assert after["metadata"]["cover_preview_gate_version"] == 2
    assert after["approvals"]["threads"]["qa_state_hash"] == \
        after["artifacts"]["qa_state"]["sha256"]
    assert flow._has_valid_threads_approval(after) is True
    assert flow._load_json(sid, "cover")["selected"] == _norm(_titles("a")[2])


def test_title_pick_commit_conflict_preserves_old_package(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    cover_hash = before["artifacts"]["cover"]["sha256"]
    stack, _calls = _pick_patches()
    with _Stack(stack), \
         patch.object(store, "_write_update", side_effect=RevisionConflict("stale")):
        with pytest.raises(RevisionConflict):
            flow.select_cover_title(sid, object(), 1, cover_hash)
    after = store.read(sid)
    assert after["revision"] == before["revision"]
    assert after["artifacts"]["cover"]["sha256"] == cover_hash
    assert after["approvals"]["cover_visual"]["artifact_hash"] == cover_hash
    assert flow._has_valid_threads_approval(after) is True


def test_title_pick_newer_callback_write_is_not_overwritten(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    cover_hash = before["artifacts"]["cover"]["sha256"]
    original_generate = flow._generate_cover_asset

    def touching_generate(*args, **kwargs):
        current = store.read(sid)
        store.touch_user_activity(sid, current["revision"])  # eşzamanlı callback yazımı
        return original_generate(*args, **kwargs)

    stack, _calls = _pick_patches()
    with _Stack(stack), patch.object(flow, "_generate_cover_asset", touching_generate):
        with pytest.raises(RevisionConflict):
            flow.select_cover_title(sid, object(), 1, cover_hash)
    after = store.read(sid)
    assert after["revision"] == before["revision"] + 1  # yalnız dokunma yazımı
    assert after["artifacts"]["cover"]["sha256"] == cover_hash
    assert after["approvals"]["cover_visual"]["artifact_hash"] == cover_hash


def test_title_pick_without_threads_approval_creates_none(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)

    def drop_threads(manifest):
        manifest["approvals"].pop("threads", None)

    current = store.read(sid)
    # Legacy grandfather: Threads onayı kaydı olmayan eski oturum şekli.
    _strip_gate_marker(store, sid)
    current = store.read(sid)
    store._write_update(sid, current["revision"], drop_threads)
    current = store.read(sid)
    cover_hash = current["artifacts"]["cover"]["sha256"]
    stack, _calls = _pick_patches()
    with _Stack(stack):
        result = flow.select_cover_title(sid, object(), 1, cover_hash)
    assert result["qa_pass"] is True
    after = store.read(sid)
    assert "threads" not in after["approvals"]  # rebind asla onay oluşturmaz
    assert after["metadata"]["cover_preview_gate_version"] == 2


# --- B-09: rebind önkoşulları içeride doğrulanır -----------------------------

def test_rebind_moves_only_with_all_prerequisites(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    manifest = store.read(sid)
    approval_before = dict(manifest["approvals"]["threads"])
    threads_hash = manifest["artifacts"]["threads_state"]["sha256"]
    previous_qa = manifest["artifacts"]["qa_state"]["sha256"]
    flow._rebind_threads_approval(
        manifest, threads_hash=threads_hash, previous_qa_hash=previous_qa,
        new_qa_hash="f" * 64, new_qa_passed=True,
    )
    moved = manifest["approvals"]["threads"]
    assert moved["qa_state_hash"] == "f" * 64
    assert {k: v for k, v in moved.items() if k != "qa_state_hash"} == \
        {k: v for k, v in approval_before.items() if k != "qa_state_hash"}


@pytest.mark.parametrize("override", [
    {"previous_qa_hash": "0" * 64},
    {"new_qa_passed": False},
    {"threads_hash": "0" * 64},
    {"new_qa_hash": None},
])
def test_rebind_rejects_mismatched_prerequisites(tmp_path, override):
    store, flow, sid = _kapak_session(tmp_path)
    manifest = store.read(sid)
    kwargs = {
        "threads_hash": manifest["artifacts"]["threads_state"]["sha256"],
        "previous_qa_hash": manifest["artifacts"]["qa_state"]["sha256"],
        "new_qa_hash": "f" * 64,
        "new_qa_passed": True,
    }
    kwargs.update(override)
    original_qa_hash = manifest["approvals"]["threads"]["qa_state_hash"]
    with pytest.raises(SessionError):
        flow._rebind_threads_approval(manifest, **kwargs)
    assert manifest["approvals"]["threads"]["qa_state_hash"] == original_qa_hash


def test_rebind_never_creates_or_repairs_approval(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    # Onay kaydı yoksa no-op (legacy grandfather); asla oluşturulmaz.
    manifest = store.read(sid)
    manifest["approvals"].pop("threads")
    flow._rebind_threads_approval(
        manifest, threads_hash="0" * 64, previous_qa_hash="1" * 64,
        new_qa_hash="2" * 64, new_qa_passed=False,
    )
    assert "threads" not in manifest["approvals"]
    # Var ama geçersiz (approved değil / input uyumsuz) onay taşınmaz.
    manifest = store.read(sid)
    manifest["approvals"]["threads"]["approved"] = False
    threads_hash = manifest["artifacts"]["threads_state"]["sha256"]
    previous_qa = manifest["artifacts"]["qa_state"]["sha256"]
    with pytest.raises(SessionError):
        flow._rebind_threads_approval(
            manifest, threads_hash=threads_hash, previous_qa_hash=previous_qa,
            new_qa_hash="f" * 64, new_qa_passed=True,
        )
    manifest = store.read(sid)
    manifest["approvals"]["threads"]["input_hash"] = "0" * 64
    with pytest.raises(SessionError):
        flow._rebind_threads_approval(
            manifest, threads_hash=threads_hash, previous_qa_hash=previous_qa,
            new_qa_hash="f" * 64, new_qa_passed=True,
        )
