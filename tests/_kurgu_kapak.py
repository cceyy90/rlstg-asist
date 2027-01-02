"""MANUEL kapak/session test yardımcıları (B-1).

Kapak önizleme zincirinin paylaşımlı kurgusu burada toplanır. Bu modül bir
test dosyası DEĞİLDİR (pytest toplamaz); gövdeler eski halleriyle birebir
taşınmıştır. Yalnızca kapak yardımcılarını kullanan testler, AUTO/candidate
yardımcılarının modüllerini yüklemez.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# B-2 ile aynı desen: core/telegram importlarından ÖNCE test varsayılanları
# (conftest de bunu yapar; tekrar yalnızca doğrudan çalıştırmalarda bağımsızlık
# içindir ve setdefault olduğu için CI değerlerini ezmez).
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core.production_scheduler import ProductionScheduler  # noqa: E402
from core.session_manifest import SessionManifestStore  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore  # noqa: E402


def _titles(variant="a"):
    return [
        {"ust": f"BİRİNCİ BAŞLIK {variant.upper()}", "alt": "İlk alt başlık metni burada", "vurgu": "alt başlık"},
        {"ust": f"İKİNCİ BAŞLIK {variant.upper()}", "alt": "İkinci alt başlık metni burada", "vurgu": "alt başlık"},
        {"ust": f"ÜÇÜNCÜ BAŞLIK {variant.upper()}", "alt": "Üçüncü alt başlık metni burada", "vurgu": "alt başlık"},
        {"ust": f"DÖRDÜNCÜ BAŞLIK {variant.upper()}", "alt": "Dördüncü alt başlık metni burada", "vurgu": "alt başlık"},
        {"ust": f"BEŞİNCİ BAŞLIK {variant.upper()}", "alt": "Beşinci alt başlık metni burada", "vurgu": "alt başlık"},
    ]


def _norm(title):
    return {key: title.get(key, "") for key in ("ust", "alt", "vurgu")}


def _kapak_session(tmp_path, *, preview=True, variant="a", stop_at_kapak=True):
    """Controlled session at THREADS_BEKLIYOR (stop) or KAPAK_BEKLIYOR."""
    root = tmp_path / variant
    source = root / "source.mp4"
    root.mkdir(parents=True, exist_ok=True)
    source.write_bytes(f"source-video-{variant}".encode())
    store = SessionManifestStore(root / "sessions")
    flow = ControlledPipeline(store)
    session = flow.create_session(
        42, source, sure_saniye=60, production_notes=f"İlk not {variant}",
        content_tone="dengeli", owner_user_id=1001, reserve_bytes=0,
    )
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = flow._register_json(sid, "video_state", {"video_identity": {"exact_model": "Test"}})
    session = flow._register_json(sid, "fact_state", {"verified_facts": ["kanıt"]})
    session = flow._register_json(sid, "editorial_state", {"core_story": "hikâye"})
    story = {"editorial_state": {"core_story": "hikâye"}, "context_hashes": {
        name: session["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    session = flow._register_json(sid, "story", story)
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    session = store.approve_story(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")
    checkpoint = {
        "script_state": {"segments": []}, "critic": {"status": "approved"},
        "selection": None, "mode": "SOLO_FEMALE",
        "detective_state": {}, "hook_state": {}, "tts_measurements": [],
    }
    session = flow._register_json(sid, "script_checkpoint", checkpoint)
    titles = _titles(variant)
    selected = _norm(titles[0])
    reels = {
        "seslendirme_metni": "Onaylı seslendirme metni.",
        "kapak_basliklari": [dict(x) for x in titles],
        "secilen_kapak": dict(selected),
        "kapak_secim": {"kaynak": "model", "status": "VERIFIED", "secilen_index": 0},
        "hook_families": [{"kapak_ana": selected["ust"], "kapak_alt": selected["alt"],
                           "ilk_uc_saniye": "kanca"}],
    }
    session = flow._register_json(sid, "reels_state", reels)
    session = flow._register_json(sid, "duo_plan", {"mode": "SOLO_FEMALE"})
    session = flow._register_json(sid, "duo_script", {"segments": []})
    text_path = flow._store_bytes(sid, "text", "Onaylı seslendirme metni.".encode("utf-8"), ".txt")
    session = store.register_artifact(sid, session["revision"], "text", text_path)
    session = store.approve_text(sid, session["revision"], session["artifacts"]["text"]["sha256"])
    session = store.transition(sid, session["revision"], "C_KUYRUKTA")
    session = store.transition(sid, session["revision"], "C_CALISIYOR")
    session = flow._register_json(sid, "caption_state", {"reels_aciklamasi": "Açıklama"})
    session = flow._register_json(sid, "threads_state", {"threads_aciklamasi": "Threads metni."})
    audio = store._session_dir(sid) / "tts.wav"
    audio.write_bytes(b"fake-wav-audio")
    session = store.register_artifact(sid, session["revision"], "tts_audio", audio)
    context = {
        "model_caption": "caption-model", "model_threads": "threads-model",
        "tts_model": "tts-model", "ses_modu": "SOLO_FEMALE",
        "legacy_voice": "Autonoe", "content_tone": "dengeli",
        "production_notes": f"İlk not {variant}", "dikey_kompozisyon": False,
        "social_asset_provenance": {
            "caption": {"source": "caption-model"},
            "threads": {"source": "threads-model"},
        },
        "qa_dependencies": {
            name: session["artifacts"][name]["sha256"]
            for name in ("tts_audio", "reels_state", "duo_plan", "duo_script",
                         "caption_state", "threads_state")
        },
    }
    session = flow._register_json(sid, "production_context", context)
    session = flow._register_json(sid, "qa_state", {
        "overall": "PASS", "regeneration_targets": [], "qa_unavailable": False,
        "cover_asset_status": {"scope": "title", "status": "VERIFIED", "reason": "", "checks": []},
        "social_asset_provenance": context["social_asset_provenance"],
    })
    session = store.transition(sid, session["revision"], "THREADS_BEKLIYOR")
    if not stop_at_kapak:
        return store, flow, sid
    # Threads approval (PR #48 gate) then the durable cover package.
    session = store.approve_threads(sid, session["revision"])
    visual_preview = None
    if preview:
        jpg = store._session_dir(sid) / "cover.jpg"
        jpg.write_bytes(b"cover-jpg-v1")
        png = store._session_dir(sid) / "katman.png"
        png.write_bytes(b"cover-png-v1")
        session = store.register_artifact(sid, session["revision"], "cover_preview_jpg", jpg)
        session = store.register_artifact(sid, session["revision"], "cover_preview_png", png)
        visual_preview = {
            "genislik": 1080, "yukseklik": 1920, "saniye": 1.0,
            "kare_kaynagi": "test", "kare_gerekcesi": "test",
            "ust": selected["ust"], "alt": selected["alt"],
            "jpg_sha256": session["artifacts"]["cover_preview_jpg"]["sha256"],
            "png_sha256": session["artifacts"]["cover_preview_png"]["sha256"],
        }
    cover = {
        "selected": dict(selected),
        "alternatives": [dict(x) for x in titles],
        "qa_status": "VERIFIED",
        "qa_state_hash": session["artifacts"]["qa_state"]["sha256"],
        "reels_state_hash": session["artifacts"]["reels_state"]["sha256"],
        "visual_preview": visual_preview,
    }
    session = flow._register_json(sid, "cover", cover)
    session = store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")
    return store, flow, sid


class _Stack:
    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.patches):
            item.stop()
        return False


def _fake_kapak_hazirla(*args, **kwargs):
    reels = args[3]
    folder = Path(args[9])
    folder.mkdir(parents=True, exist_ok=True)
    secili = reels.get("secilen_kapak") or {}
    jpg = folder / "kapak.jpg"
    png = folder / "katman.png"
    jpg.write_bytes(f"jpg::{secili.get('ust', '')}".encode("utf-8"))
    png.write_bytes(f"png::{secili.get('ust', '')}".encode("utf-8"))
    return {
        "kapak_jpg": str(jpg), "katman_png": str(png),
        "genislik": 1080, "yukseklik": 1920, "saniye": 1.0,
        "kare_kaynagi": "test", "kare_gerekcesi": "test gerekçesi",
        "ust": secili.get("ust", ""), "alt": secili.get("alt", ""),
        "baslik_kaynagi": "test",
    }


def _pick_patches(*, qa_result=("PASS", [], [])):
    qa_state = {"overall": qa_result[0], "qa_unavailable": False}
    calls = {}

    def fake_qa(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
        return dict(qa_state), "qa-model"

    def fake_apply(reels, state):
        updated = dict(reels)
        updated["kapak_secim"] = {**(reels.get("kapak_secim") or {}), "status": "VERIFIED"}
        return updated, {**state, "cover_asset_status": {
            "scope": "title", "status": "VERIFIED", "reason": "", "checks": [],
        }}

    stack = [
        patch("core.controlled_pipeline.pipeline_core._qa_calistir", side_effect=fake_qa),
        patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla",
              side_effect=lambda state, *_a: state),
        patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula",
              side_effect=lambda state, *_a: state),
        patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=qa_result),
        patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula",
              side_effect=fake_apply),
        patch("core.controlled_pipeline.pipeline_core.kapak_hazirla",
              side_effect=_fake_kapak_hazirla),
    ]
    return stack, calls


def _record_preview(flow, sid):
    """Teslim kaydını fotoğrafın gerçek JPG/PNG özetleriyle yazar (PR #49+)."""
    package = flow.cover_review_package(sid)
    return flow.record_cover_preview_delivery(
        sid, package["preview_jpg_sha256"], package["preview_png_sha256"],
    )


def _deliver_and_approve_visual(store, flow, sid):
    _record_preview(flow, sid)
    current = store.read(sid)
    return flow.approve_cover_visual(
        sid, current["revision"], current["artifacts"]["cover"]["sha256"],
    )


def _worker_no_context(monkeypatch):
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
        _delivery_initialize_assets=lambda *_a, **_k: None,
        _tracked_telegram_request=lambda *_a, **_k: None,
        _tracked_send=lambda *_a, **_k: None,
    ))


def _strip_gate_marker(store, sid):
    def mutate(current):
        current["metadata"].pop("cover_preview_gate_version", None)

    manifest = store.read(sid)
    return store._write_update(sid, manifest["revision"], mutate)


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
