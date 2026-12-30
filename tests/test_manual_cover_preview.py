"""PR #49: MANUEL kapak seçimi ve önizleme güvenliği testleri.

Mimari gerçek: ``kapak_basliklari`` beş *başlık* alternatifidir; sistem
bunlardan yalnızca QA'nın seçtiği başlıkla tek bir gerçek görsel (kapak JPG
+ katman PNG çifti) üretir. Bu testler yalnızca gerçekten var olan o görselin
fotoğrafla gönderilmesini, teslim kaydını, görsel onayını, başlık seçimini
ve hash-bağlı onayları doğrular.
"""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.controlled_pipeline import ControlledPipeline
from core.session_manifest import InvalidTransition, SessionError, SessionManifestStore
from telegram import controlled_pipeline_worker as worker
from telegram import vds_bot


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
        content_tone="dengeli", reserve_bytes=0,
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


# --- Senaryo 1: yalnızca gerçekten var olan alternatifler listeleniyor ------

def test_cover_package_lists_title_alternatives_and_single_real_preview(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    package = flow.cover_review_package(sid)
    assert package["alternatives"] == _titles("a")
    assert package["selected_index"] == 0
    manifest = store.read(sid)
    assert package["preview_jpg_sha256"] == manifest["artifacts"]["cover_preview_jpg"]["sha256"]
    assert package["preview_png_sha256"] == manifest["artifacts"]["cover_preview_png"]["sha256"]
    assert package["preview_delivered"] is False
    assert package["visual_approved"] is False
    # Beş başlık metni var; gerçek görsel tek JPG/PNG çiftidir.
    previews = [name for name in manifest["artifacts"] if name.startswith("cover_preview")]
    assert sorted(previews) == ["cover_preview_jpg", "cover_preview_png"]


# --- Senaryo 5+11+15: teslim kaydı, hash bağı ve çift tıklama --------------

def test_delivery_record_idempotent_and_visual_approval_hash_bound(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    current = store.read(sid)
    cover_hash = current["artifacts"]["cover"]["sha256"]
    # Önizleme gönderilmeden görsel onaylanamaz.
    with pytest.raises(SessionError, match="gönderilmeden"):
        flow.approve_cover_visual(sid, current["revision"], cover_hash)
    _record_preview(flow, sid)
    revision_after_record = store.read(sid)["revision"]
    again = _record_preview(flow, sid)
    assert again["revision"] == revision_after_record  # idempotent: tekrar yazım yok
    # Eski/yanlış hash ile onay reddedilir.
    with pytest.raises(SessionError, match="eski"):
        flow.approve_cover_visual(sid, revision_after_record, "0" * 64)
    approved = flow.approve_cover_visual(sid, revision_after_record, cover_hash)
    assert approved["status"] == "KAPAK_BEKLIYOR"
    assert approved["approvals"]["cover_visual"]["artifact_hash"] == cover_hash
    assert approved["approvals"]["cover_visual"]["artifact_name"] == "cover"
    # Çift tıklama idempotent: aynı onay tekrarlanabilir, durum değişmez.
    current = store.read(sid)
    flow.approve_cover_visual(sid, current["revision"], cover_hash)
    assert store.read(sid)["approvals"]["cover_visual"]["artifact_hash"] == cover_hash


def test_recovery_record_completes_send_ok_manifest_fail_without_resend(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)

    def forbidden_api(*_args, **_kwargs):
        raise AssertionError("Kurtarma kaydı fotoğrafı tekrar göndermemeli")

    monkeypatch.setattr(worker, "_api", forbidden_api)
    worker._record_delivered_cover_preview(flow, sid)
    package = flow.cover_review_package(sid)
    assert package["preview_delivered"] is True


# --- Senaryo 3+4: doğru görsel Telegram'a gönderiliyor, hata güvenli -------

def test_worker_sends_exact_registered_jpg_and_records_delivery(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)
    sent = {}

    def fake_api(method, data=None, files=None, **kwargs):
        handle = files["photo"][1]
        sent.update(method=method, data=data, filename=files["photo"][0],
                    content=handle.read())
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(worker, "_api", fake_api)
    result = {"cover": flow._load_json(sid, "cover"), "manifest": store.read(sid)}
    preview = worker._send_cover_and_record(flow, 42, result, sid, store=store)
    assert sent["method"] == "sendPhoto"
    assert sent["content"] == b"cover-jpg-v1"
    assert "BİRİNCİ BAŞLIK A" in sent["data"]["caption"]
    manifest = store.read(sid)
    cover_digest = manifest["artifacts"]["cover"]["sha256"]
    assert f"ctl:cov_ok:{sid}:{cover_digest[:16]}" in sent["data"]["reply_markup"]
    assert preview["jpg_sha256"] == manifest["artifacts"]["cover_preview_jpg"]["sha256"]
    assert flow.cover_review_package(sid)["preview_delivered"] is True


def test_telegram_send_failure_leaves_no_delivery_or_approval(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)

    def failing_api(*_args, **_kwargs):
        raise RuntimeError("Telegram sendPhoto kesin ret")

    monkeypatch.setattr(worker, "_api", failing_api)
    result = {"cover": flow._load_json(sid, "cover"), "manifest": store.read(sid)}
    with pytest.raises(RuntimeError, match="kesin ret"):
        worker._send_cover_and_record(flow, 42, result, sid, store=store)
    manifest = store.read(sid)
    assert "cover_preview_delivery" not in (manifest.get("metadata") or {})
    assert "cover_visual" not in manifest["approvals"]
    with pytest.raises(SessionError, match="gönderilmeden"):
        flow.approve_cover_visual(
            sid, manifest["revision"], manifest["artifacts"]["cover"]["sha256"],
        )


def test_tampered_preview_file_is_not_sent(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _worker_no_context(monkeypatch)
    sent = []
    monkeypatch.setattr(worker, "_api", lambda method, **kw: sent.append(method))
    path = flow._artifact_path(store.read(sid), "cover_preview_jpg")
    path.write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="eşleşmiyor"):
        worker._send_cover(
            42, {"cover": flow._load_json(sid, "cover")}, sid, store=store,
        )
    assert sent == []


# --- Senaryo 6: önizleme yokken onay/render kapalı (kapaksız bypass yok) ---

def test_missing_preview_blocks_approval_and_render(tmp_path):
    store, flow, sid = _kapak_session(tmp_path, preview=False)
    with pytest.raises(SessionError, match="önizleme"):
        flow.cover_review_package(sid)
    with pytest.raises(SessionError):
        flow.approve_cover(sid, store.read(sid)["revision"])
    with pytest.raises(InvalidTransition):
        flow.run_render(sid, object(), reserve_bytes=0)


def test_unapproved_render_is_blocked_at_cover_gate(tmp_path):
    _store, flow, sid = _kapak_session(tmp_path)
    with pytest.raises(InvalidTransition):
        flow.run_render(sid, object(), reserve_bytes=0)


# --- Senaryo 11+12+13: başlık onayı güncel hash'e bağlı ---------------------

def test_default_title_pick_finalizes_cover_approval_once(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    current = store.read(sid)
    cover_hash = current["artifacts"]["cover"]["sha256"]
    with pytest.raises(SessionError, match="eski"):
        flow.select_cover_title(sid, object(), 0, "0" * 64)
    result = flow.select_cover_title(sid, object(), 0, cover_hash)
    assert result["title_approved"] is True
    assert result["manifest"]["status"] == "E_KUYRUKTA"
    approval = result["manifest"]["approvals"]["cover"]
    assert approval["artifact_hash"] == cover_hash
    assert approval["artifact_name"] == "cover"
    assert flow._load_json(sid, "cover")["selected"] == _norm(_titles("a")[0])
    # Çift tıklama: ikinci seçim durum gereği reddedilir, render tekrarı yok.
    with pytest.raises(InvalidTransition):
        flow.select_cover_title(sid, object(), 0, cover_hash)


# --- Senaryo 2+9+10+18: başka başlık seçimi, QA, eski onay geçersiz ---------

def test_pick_other_title_reruns_qa_new_preview_and_invalidates_old_approval(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    tts_hash = store.read(sid)["artifacts"]["tts_audio"]["sha256"]
    old_cover_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    _deliver_and_approve_visual(store, flow, sid)
    stack, calls = _pick_patches()
    with _Stack(stack), \
         patch("core.controlled_pipeline.agentic_icerik_uretimi",
               side_effect=AssertionError("TTS tekrar çalışmamalı")), \
         patch("core.controlled_pipeline.pipeline_core._threads_calistir",
               side_effect=AssertionError("Threads tekrar çalışmamalı")), \
         patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("Render çalışmamalı")):
        result = flow.select_cover_title(sid, object(), 2, old_cover_hash)
    assert result["qa_pass"] is True
    assert result["title_changed"] is True
    # QA kullanıcının seçtiği başlıkla koştu (args[4] reels_state).
    assert calls["args"][4]["secilen_kapak"] == _norm(_titles("a")[2])
    after = store.read(sid)
    assert after["artifacts"]["tts_audio"]["sha256"] == tts_hash
    # PR #48 Threads onayı: artifact değişmedi, yeni PASS QA'ya yeniden bağlandı.
    assert after["approvals"]["threads"]["artifact_hash"] == after["artifacts"]["threads_state"]["sha256"]
    assert after["approvals"]["threads"]["qa_state_hash"] == after["artifacts"]["qa_state"]["sha256"]
    assert flow._has_valid_threads_approval(after) is True
    assert after["artifacts"]["cover"]["sha256"] != old_cover_hash
    assert "cover" not in after["approvals"]
    assert "cover_visual" not in after["approvals"]
    cover = flow._load_json(sid, "cover")
    assert cover["selected"] == _norm(_titles("a")[2])
    # Yeni önizleme seçilen başlığın görselidir ve artifact hash'iyle bağlıdır.
    jpg_path = flow._artifact_path(after, "cover_preview_jpg")
    assert jpg_path.read_bytes() == "jpg::ÜÇÜNCÜ BAŞLIK A".encode("utf-8")
    assert cover["visual_preview"]["jpg_sha256"] == after["artifacts"]["cover_preview_jpg"]["sha256"]
    package = flow.cover_review_package(sid)
    assert package["selected_index"] == 2
    assert package["preview_delivered"] is False
    assert package["visual_approved"] is False
    # Eski hash'li onay/seçim artık geçersiz.
    with pytest.raises(SessionError, match="eski"):
        flow.approve_cover_visual(sid, after["revision"], old_cover_hash)
    with pytest.raises(SessionError, match="eski"):
        flow.approve_cover(sid, after["revision"], old_cover_hash)
    # Yeni görsel gönderilip onaylandıktan sonra (yeni varsayılan) başlık
    # onayı render'ı kuyruğa alır.
    _deliver_and_approve_visual(store, flow, sid)
    current = store.read(sid)
    final = flow.select_cover_title(
        sid, object(), 2, current["artifacts"]["cover"]["sha256"],
    )
    assert final["title_approved"] is True
    assert final["manifest"]["status"] == "E_KUYRUKTA"
    assert flow._load_json(sid, "cover")["selected"] == _norm(_titles("a")[2])


def test_title_pick_qa_failure_keeps_previous_cover_package(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    before = store.read(sid)
    preserved = {name: before["artifacts"][name]["sha256"]
                 for name in ("cover", "reels_state", "qa_state", "tts_audio")}
    cover_hash = before["artifacts"]["cover"]["sha256"]
    stack, calls = _pick_patches(qa_result=("FAIL", [], ["cover_check"]))
    with _Stack(stack):
        result = flow.select_cover_title(sid, object(), 1, cover_hash)
    assert result["qa_pass"] is False
    assert calls["args"][4]["secilen_kapak"] == _norm(_titles("a")[1])
    after = store.read(sid)
    assert {name: after["artifacts"][name]["sha256"] for name in preserved} == preserved
    assert flow._load_json(sid, "cover")["selected"] == _norm(_titles("a")[0])
    # PR #49 sonrası düzeltme (B-05/B-06): QA başarısızsa hiçbir şey
    # yazılmaz -- görsel onayı ve teslim kaydı aynen korunur, manifest
    # revision'ı bile değişmez; kullanıcı önceki görseli olduğu gibi
    # onaylamaya devam edebilir.
    assert after["revision"] == before["revision"]
    assert after["approvals"]["cover_visual"]["artifact_hash"] == cover_hash
    assert flow.cover_review_package(sid)["preview_delivered"] is True
    flow.approve_cover_visual(sid, after["revision"], cover_hash)
    assert "cover_visual" in store.read(sid)["approvals"]


# --- Senaryo 7+8: eski callback ve başka oturum callback'i reddediliyor -----

def test_other_session_cover_hash_is_rejected(tmp_path):
    store_a, flow_a, sid_a = _kapak_session(tmp_path, variant="a")
    store_b, flow_b, sid_b = _kapak_session(tmp_path, variant="b")
    _deliver_and_approve_visual(store_a, flow_a, sid_a)
    hash_b = store_b.read(sid_b)["artifacts"]["cover"]["sha256"]
    current_a = store_a.read(sid_a)
    assert hash_b != current_a["artifacts"]["cover"]["sha256"]
    with pytest.raises(SessionError, match="eski"):
        flow_a.select_cover_title(sid_a, object(), 0, hash_b)
    with pytest.raises(SessionError, match="eski"):
        flow_a.approve_cover_visual(sid_a, current_a["revision"], hash_b)
    assert store_a.read(sid_a)["status"] == "KAPAK_BEKLIYOR"


def test_bot_cov_ok_success_stale_other_chat_and_legacy_cover_ok(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _record_preview(flow, sid)
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    queued, edits, responses = [], [], []

    class Flow:
        def __init__(self, _store):
            pass

        def approve_cover_visual(self, session_id, revision, cover_hash):
            pytest.fail("Reddedilmesi beklenen çağrı core'a ulaşmamalı")

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: responses.append((method, params or {})))
    monkeypatch.setattr(vds_bot, "edit", lambda _c, _m, text, **_k: edits.append(text))
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k)))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)
    base = {"id": "cb", "message": {"message_id": 5, "chat": {"id": 42}}}
    # Eski token: önce core stub bile çağrılmadan bot reddeder.
    vds_bot._controlled_callback({**base, "data": f"ctl:cov_ok:{sid}:{'0' * 16}"})
    assert queued == [] and "eski" in responses[-1][1].get("text", "").lower()
    # Legacy cover_ok: onay vermez, görev kuyruğa almaz; mesajı güncel
    # kurtarma klavyesi ve açıklamasıyla yerinde düzenler (B-04).
    responses.clear()
    edits.clear()
    vds_bot._controlled_callback({**base, "data": f"ctl:cover_ok:{sid}:{digest[:16]}"})
    assert queued == [] and responses
    assert edits and "eski kapak onay" in edits[0]
    assert "cover_visual" not in store.read(sid)["approvals"]
    # Başka sohbetten gelen callback uygulanmaz.
    responses.clear()
    vds_bot._controlled_callback({
        "id": "cb2", "data": f"ctl:cov_ok:{sid}:{digest[:16]}",
        "message": {"message_id": 5, "chat": {"id": 43}},
    })
    assert queued == []

    # Geçerli token + doğru sohbet: görsel onaylanır, başlıklar kuyruğa girer.
    queued.clear()
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", lambda _store: flow)
    vds_bot._controlled_callback({**base, "data": f"ctl:cov_ok:{sid}:{digest[:16]}"})
    assert "cover_visual" in store.read(sid)["approvals"]
    assert queued and queued[0][0][2:4] == ("C", "cover_titles")
    assert any("görseli onaylandı" in text for text in edits)


def test_bot_cov_pick_enqueues_with_full_cover_hash(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    queued = []
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda *_a: None)
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k)))
    vds_bot._controlled_callback({
        "id": "pick",
        "data": f"ctl:cov_pick:{sid}:{digest[:16]}:3",
        "message": {"message_id": 9, "chat": {"id": 42}},
    })
    assert queued[0][0][2:4] == ("C", "cover_pick")
    assert queued[0][1]["note"] == "3"
    assert queued[0][1]["source_payload"] == {"cover_hash": digest}
    assert len(f"ctl:cov_pick:{sid}:{digest[:16]}:3".encode("utf-8")) <= 64


def test_cover_pick_enqueue_task_id_deterministic_for_retry(monkeypatch):
    enqueued = []

    class PayloadStore:
        def put(self, task_id, payload):
            enqueued.append((task_id, payload))

    class Scheduler:
        def enqueue(self, **_kwargs):
            pass

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", type("Wake", (), {"set": lambda self: None})())
    first = vds_bot._enqueue_manual_task(
        42, "a" * 32, "C", "cover_pick", note="1",
        source_payload={"cover_hash": "d" * 64}, update_id=777,
    )
    second = vds_bot._enqueue_manual_task(
        42, "a" * 32, "C", "cover_pick", note="1",
        source_payload={"cover_hash": "d" * 64}, update_id=777,
    )
    assert first == second
    assert enqueued[0][1]["cover_hash"] == "d" * 64


def test_bot_default_title_pick_finalizes_and_enqueues_render(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    queued, edits = [], []
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda _c, _m, text: edits.append(text))
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k)))
    # Bot varsayılan başlığı senkron onayıp E kuyruğa alır (worker'a iş vermez).
    vds_bot._controlled_callback({
        "id": "pick0",
        "data": f"ctl:cov_pick:{sid}:{digest[:16]}:0",
        "message": {"message_id": 11, "chat": {"id": 42}},
    })
    after = store.read(sid)
    assert after["status"] == "E_KUYRUKTA"
    assert after["approvals"]["cover"]["artifact_hash"] == digest
    assert queued and queued[0][0][2:4] == ("E", "render_delivery")
    assert edits and "başlık onaylandı" in edits[0]
    # Aynı (eski) düğmeye ikinci basış render'ı ikinci kez kuyruğa almaz:
    # core artık KAPAK_BEKLIYOR'da olmadığı için onayı reddeder.
    queued.clear()
    vds_bot._controlled_callback({
        "id": "pick0b",
        "data": f"ctl:cov_pick:{sid}:{digest[:16]}:0",
        "message": {"message_id": 11, "chat": {"id": 42}},
    })
    assert queued == []
    assert store.read(sid)["status"] == "E_KUYRUKTA"


# --- Senaryo 14: recovery eski onayla render yapmıyor ------------------------

def test_recovery_keyboard_never_offers_unearned_approval(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)

    def callbacks(keyboard):
        return [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]

    keyboard = vds_bot._cover_recovery_keyboard(store, store.read(sid))
    found = callbacks(keyboard)
    assert not any("cov_ok" in cb or "cov_titles" in cb for cb in found)
    assert any("cov_review" in cb for cb in found)
    assert any("cover_ai" in cb for cb in found)

    _record_preview(flow, sid)
    keyboard = vds_bot._cover_recovery_keyboard(store, store.read(sid))
    found = callbacks(keyboard)
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    assert f"ctl:cov_ok:{sid}:{digest[:16]}" in found

    _deliver_and_approve_visual_done = store.read(sid)
    flow.approve_cover_visual(
        sid, _deliver_and_approve_visual_done["revision"], digest,
    )
    keyboard = vds_bot._cover_recovery_keyboard(store, store.read(sid))
    found = callbacks(keyboard)
    assert any("cov_titles" in cb for cb in found)
    assert not any("cov_ok" in cb for cb in found)


def test_worker_cover_titles_buttons_are_hash_bound_and_bounded(tmp_path, monkeypatch):
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    package = flow.cover_review_package(sid)
    sent = []
    monkeypatch.setitem(sys.modules, "telegram.telegram_pipeline_worker", SimpleNamespace(
        _delivery_context=lambda: None,
    ))
    monkeypatch.setattr(
        worker, "_tracked_send",
        lambda chat, text, keyboard, key, **kw: sent.append((text, keyboard, key)),
    )
    worker._send_cover_titles(42, package, sid, store=store)
    text, keyboard, key = sent[0]
    assert "BEŞİNCİ BAŞLIK A" in text
    assert "(mevcut kapaktaki başlık)" in text
    callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    digest = store.read(sid)["artifacts"]["cover"]["sha256"]
    for index in range(5):
        assert f"ctl:cov_pick:{sid}:{digest[:16]}:{index}" in callbacks
    assert all(len(cb.encode("utf-8")) <= 64 for cb in callbacks)
    assert key == "controlled_stage_C"


# --- Senaryo 16+17: PR #48 Threads kapısı korunuyor, TTS tekrarı yok --------

def test_threads_gate_still_blocks_cover_preparation(tmp_path):
    store, flow, sid = _kapak_session(tmp_path, stop_at_kapak=False)
    assert store.read(sid)["status"] == "THREADS_BEKLIYOR"
    with patch("core.controlled_pipeline.pipeline_core.kapak_hazirla") as prepare:
        with pytest.raises(SessionError, match="Threads onayı"):
            flow.prepare_cover_after_threads_approval(sid, object(), lambda *_a: None)
    assert prepare.call_count == 0


def test_threads_gate_legacy_grandfather_unchanged(tmp_path):
    store, flow, sid = _kapak_session(tmp_path)
    base = store.read(sid)
    legacy_kapak = {**base, "status": "KAPAK_BEKLIYOR", "approvals": {}}
    assert flow._threads_gate_satisfied(legacy_kapak) is True
    waiting = {**base, "status": "THREADS_BEKLIYOR", "approvals": {}}
    assert flow._threads_gate_satisfied(waiting) is False
    stale = {
        **base, "status": "KAPAK_BEKLIYOR",
        "approvals": {"threads": {"approved": True, "artifact_name": "threads_state",
                                  "artifact_hash": "0" * 64,
                                  "input_hash": base["input_hash"],
                                  "qa_state_hash": base["artifacts"]["qa_state"]["sha256"]}},
    }
    with pytest.raises(SessionError):
        flow._threads_gate_satisfied(stale)


# --- Senaryo 19: AUTO seçim davranışı ve AUTO girdisi etkilenmiyor ----------

def test_auto_cover_selection_semantics_unchanged(tmp_path):
    from core import pipeline as pipeline_core

    _store, flow, sid = _kapak_session(tmp_path)
    reels = flow._load_json(sid, "reels_state")
    assert pipeline_core._kapak_qa_adayi(reels) == _norm(_titles("a")[0])


def test_unrelated_text_still_falls_through_during_cover_gate(tmp_path, monkeypatch):
    store, _flow, sid = _kapak_session(tmp_path)
    manifest = store.read(sid)
    assert manifest["status"] == "KAPAK_BEKLIYOR"
    assert not (manifest.get("metadata") or {}).get("awaiting_input")

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    assert vds_bot._controlled_text_input(42, {"text": "https://example.com/yeni-video"}) is False
