"""PR #48: MANUEL Threads inceleme/onay kapısı testleri.

Senaryolar: Threads kullanıcıya gösterilir, onay doğru session'a ve güncel
hash'e bağlanır, notla yeniden üretim TTS/render çalıştırmadan yalnız
Threads + QA'yı yeniler, eski onay callback'i reddedilir, Telegram retry
çift üretim yapmaz, session recovery aynı paketi yeniden gönderir ve AUTO
girdisi MANUEL bekleyen girdisi tarafından tüketilmez.
"""
from unittest.mock import patch

import pytest

from core.controlled_pipeline import ControlledPipeline
from core.session_manifest import InvalidTransition, SessionError, SessionManifestStore
from telegram import controlled_pipeline_worker as worker
from telegram import vds_bot

OLD_THREADS = "İlk Threads metni, kullanıcı onayına sunulacak."
NEW_THREADS = "Yeni Threads metni, not dikkate alınarak üretildi."


def _threads_session(tmp_path, *, threads_text=OLD_THREADS, alternatives=None):
    """Build a controlled session durably waiting at THREADS_BEKLIYOR."""
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source-video")
    store = SessionManifestStore(tmp_path / "sessions")
    flow = ControlledPipeline(store)
    session = flow.create_session(
        42, source, sure_saniye=60, production_notes="İlk video notu",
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
    session = flow._register_json(sid, "reels_state", {
        "seslendirme_metni": "Onaylı seslendirme metni.",
        "kapak_basliklari": [{"ust": "TEST KAPAK", "alt": "Alt başlık"}],
    })
    session = flow._register_json(sid, "duo_plan", {"mode": "SOLO_FEMALE"})
    session = flow._register_json(sid, "duo_script", {"segments": []})
    text_path = flow._store_bytes(sid, "text", "Onaylı seslendirme metni.".encode("utf-8"), ".txt")
    session = store.register_artifact(sid, session["revision"], "text", text_path)
    session = store.approve_text(sid, session["revision"], session["artifacts"]["text"]["sha256"])
    session = store.transition(sid, session["revision"], "C_KUYRUKTA")
    session = store.transition(sid, session["revision"], "C_CALISIYOR")
    session = flow._register_json(sid, "caption_state", {"reels_aciklamasi": "Açıklama"})
    threads_state = {"threads_aciklamasi": threads_text}
    if alternatives is not None:
        threads_state["alternatives"] = alternatives
    session = flow._register_json(sid, "threads_state", threads_state)
    audio = store._session_dir(sid) / "tts.wav"
    audio.write_bytes(b"fake-wav-audio")
    session = store.register_artifact(sid, session["revision"], "tts_audio", audio)
    context = {
        "model_caption": "caption-model", "model_threads": "threads-model",
        "tts_model": "tts-model", "ses_modu": "SOLO_FEMALE",
        "legacy_voice": "Autonoe", "content_tone": "dengeli",
        "production_notes": "İlk video notu", "dikey_kompozisyon": False,
        "qa_dependencies": {
            name: session["artifacts"][name]["sha256"]
            for name in ("tts_audio", "reels_state", "duo_plan", "duo_script",
                         "caption_state", "threads_state")
        },
    }
    session = flow._register_json(sid, "production_context", context)
    session = flow._register_json(sid, "qa_state", {
        "overall": "PASS", "regeneration_targets": [], "qa_unavailable": False,
        "social_asset_provenance": {
            "caption": {"source": "caption-model"},
            "threads": {"source": "threads-model"},
        },
    })
    session = store.transition(sid, session["revision"], "THREADS_BEKLIYOR")
    return store, flow, sid


def _qa_patches(*, qa_result=("PASS", [], []), qa_state=None):
    """Patch set for one Threads QA re-run; returns (stack, qa_call recorder)."""
    qa_state = qa_state or {"overall": "PASS", "qa_unavailable": False}
    calls = {}

    def fake_qa(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
        return dict(qa_state), "qa-model"

    stack = [
        patch("core.controlled_pipeline.pipeline_core._otv_sosyal_kilitle",
              side_effect=lambda _r, cap, thr, _f, _l: (cap, thr)),
        patch("core.controlled_pipeline.pipeline_core._qa_calistir", side_effect=fake_qa),
        patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla",
              side_effect=lambda state, *_a: state),
        patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula",
              side_effect=lambda state, *_a: state),
        patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=qa_result),
        patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula",
              side_effect=lambda reels, state: (reels, state)),
    ]
    return stack, calls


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


def _forbidden(name):
    return patch(name, side_effect=AssertionError(f"{name} çağrılmamalı"))


# --- Senaryo 1: Threads kullanıcıya doğru (birebir) gönderiliyor ------------

def test_threads_review_package_returns_exact_durable_text_and_passing_qa(tmp_path):
    _store, flow, sid = _threads_session(tmp_path)
    package = flow.threads_review_package(sid)
    assert package["qa_pass"] is True
    assert package["threads_state"]["threads_aciklamasi"] == OLD_THREADS
    assert package["alternatives"] == []
    sent_text = worker._threads_text(package)
    assert OLD_THREADS in sent_text


def test_worker_threads_review_message_exact_text_and_bounded_callbacks(monkeypatch):
    sid = "a" * 32
    digest = "b" * 64
    manifest = {"session_id": sid, "artifacts": {"threads_state": {"sha256": digest}}}

    class Store:
        def read(self, _session_id):
            return dict(manifest)

    sent = []
    monkeypatch.setattr(worker, "_send_long_text",
                        lambda chat, text, keyboard, delivery_key=None: sent.append((text, keyboard, delivery_key)))
    worker._send_threads_review(
        42,
        {"qa_pass": True, "threads_state": {"threads_aciklamasi": OLD_THREADS},
         "alternatives": ["Alt bir.", "Alt iki."]},
        sid, store=Store(),
    )
    text, keyboard, delivery_key = sent[0]
    assert OLD_THREADS in text
    callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    assert f"ctl:threads_ok:{sid}:{digest[:16]}" in callbacks
    assert f"ctl:threads_ai:{sid}" in callbacks
    assert f"ctl:thr_pick:{sid}:{digest[:16]}:1" in callbacks
    assert all(len(cb.encode("utf-8")) <= 64 for cb in callbacks)
    assert delivery_key == "controlled_stage_C"


# --- Senaryo 3+4+5+6: notla yeniden üretim, TTS/render yok, QA yeniden ------

def test_threads_feedback_regenerates_without_tts_or_render_and_reruns_qa(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    before = store.read(sid)
    tts_hash = before["artifacts"]["tts_audio"]["sha256"]
    qa_hash = before["artifacts"]["qa_state"]["sha256"]
    threads_hash = before["artifacts"]["threads_state"]["sha256"]
    stack, qa_calls = _qa_patches()
    with _Stack(stack), \
         patch("core.controlled_pipeline.pipeline_core._threads_calistir",
               return_value=({"threads_aciklamasi": NEW_THREADS}, "threads-model-2")) as threads_run, \
         patch("core.controlled_pipeline.agentic_icerik_uretimi",
               side_effect=AssertionError("TTS/agentic yeniden çalışmamalı")) as agentic, \
         patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=AssertionError("Render yeniden çalışmamalı")) as render:
        result = flow.reevaluate_threads(sid, object(), "Daha kısa ve keskin yaz.", lambda *_a: None)
    assert result["qa_pass"] is True
    assert threads_run.call_args.kwargs["qa_geri_bildirimi"] == "Daha kısa ve keskin yaz."
    # QA, yeni Threads metniyle yeniden koştu (args[6] threads_state).
    assert qa_calls["args"][6]["threads_aciklamasi"] == NEW_THREADS
    assert "THREADS YENİDEN DEĞERLENDİRME NOTU" in qa_calls["kwargs"]["kullanici_notu"]
    assert agentic.call_count == 0
    assert render.call_count == 0
    after = store.read(sid)
    assert after["status"] == "THREADS_BEKLIYOR"
    assert after["artifacts"]["tts_audio"]["sha256"] == tts_hash
    assert "final_video" not in after["artifacts"]
    assert after["artifacts"]["threads_state"]["sha256"] != threads_hash
    assert after["artifacts"]["qa_state"]["sha256"] != qa_hash
    assert "threads" not in after["approvals"]
    context = flow._load_json(sid, "production_context")
    assert context["qa_dependencies"]["threads_state"] == after["artifacts"]["threads_state"]["sha256"]
    assert context["model_threads"] == "threads-model-2"
    assert flow._load_json(sid, "threads_state")["threads_aciklamasi"] == NEW_THREADS


def test_threads_qa_failure_keeps_previous_text_and_qa_unchanged(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    before = store.read(sid)
    preserved = {name: before["artifacts"][name]["sha256"]
                 for name in ("threads_state", "qa_state", "tts_audio", "caption_state")}
    stack, qa_calls = _qa_patches(
        qa_result=("FAIL", ["THREADS_FAIL"], ["threads_check"]),
        qa_state={"overall": "FAIL", "qa_unavailable": False},
    )
    with _Stack(stack), \
         patch("core.controlled_pipeline.pipeline_core._threads_calistir",
               return_value=({"threads_aciklamasi": NEW_THREADS}, "threads-model-2")):
        result = flow.reevaluate_threads(sid, object(), "Tamamen farklı bir açı dene.", lambda *_a: None)
    assert result["qa_pass"] is False
    assert result["rejected_assets"] == ["threads"]
    assert result["threads_state"]["threads_aciklamasi"] == OLD_THREADS
    assert qa_calls["args"][6]["threads_aciklamasi"] == NEW_THREADS
    after = store.read(sid)
    # Rejected replacement is never published: the old social/QA package
    # and the TTS artifact remain byte-for-byte registered as before.
    for name, digest in preserved.items():
        assert after["artifacts"][name]["sha256"] == digest
    assert flow._load_json(sid, "threads_state")["threads_aciklamasi"] == OLD_THREADS


# --- Senaryo 2+7: onay doğru hash/QA'ya bağlı, eski callback reddediliyor ---

def test_manual_caption_qa_failure_keeps_previous_caption_and_qa_unchanged(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    before = store.read(sid)
    preserved = {
        name: before["artifacts"][name]["sha256"]
        for name in ("caption_state", "threads_state", "qa_state", "tts_audio")
    }
    stack, qa_calls = _qa_patches(
        qa_result=("FAIL", ["CAPTION_FAIL"], {"caption_check": "FAIL: caption too long"}),
        qa_state={
            "overall": "FAIL", "qa_unavailable": False,
            "caption_check": "FAIL: caption too long",
        },
    )
    with _Stack(stack):
        result = flow.set_manual_caption(
            sid, object(), "Yeni ama QA tarafından reddedilen açıklama",
            lambda *_a: None,
        )
    assert result["qa_pass"] is False
    assert result["rejected_assets"] == ["caption"]
    assert result["caption_state"]["reels_aciklamasi"] == "Açıklama"
    assert qa_calls["args"][5]["reels_aciklamasi"] == "Yeni ama QA tarafından reddedilen açıklama"
    after = store.read(sid)
    for name, digest in preserved.items():
        assert after["artifacts"][name]["sha256"] == digest
    assert flow._load_json(sid, "caption_state")["reels_aciklamasi"] == "Açıklama"


def test_approve_threads_rejects_stale_hash_and_unverified_qa_package(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    current = store.read(sid)
    with pytest.raises(SessionError, match="eski"):
        flow.approve_threads(sid, current["revision"], "0" * 64)
    # QA paketi güncel Threads'e bağlı değilse güncel hash bile onaylanamaz.
    flow._register_json(sid, "threads_state", {"threads_aciklamasi": "QA görmemiş metin"})
    tampered = store.read(sid)
    with pytest.raises(SessionError, match="QA paketi"):
        flow.approve_threads(sid, tampered["revision"], tampered["artifacts"]["threads_state"]["sha256"])


def test_old_threads_token_rejected_in_bot_callback_after_regeneration(tmp_path, monkeypatch):
    store, flow, sid = _threads_session(tmp_path)
    old_digest = store.read(sid)["artifacts"]["threads_state"]["sha256"]
    stack, _calls = _qa_patches()
    with _Stack(stack), \
         patch("core.controlled_pipeline.pipeline_core._threads_calistir",
               return_value=({"threads_aciklamasi": NEW_THREADS}, "threads-model-2")):
        flow.reevaluate_threads(sid, object(), "Yeniden yaz.", lambda *_a: None)
    # Core: eski hash artık güncel artifact değil.
    current = store.read(sid)
    with pytest.raises(SessionError, match="eski"):
        flow.approve_threads(sid, current["revision"], old_digest)
    # Bot: eski token'lı callback core'a hiç ulaşmadan reddedilir.
    responses = []

    class Flow:
        def __init__(self, _store):
            pass

        def approve_threads(self, *_args):
            pytest.fail("Eski Threads onay düğmesi yeni içeriği onaylamamalı")

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: responses.append((method, params or {})))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)
    vds_bot._controlled_callback({
        "id": "stale-threads",
        "data": f"ctl:threads_ok:{sid}:{old_digest[:16]}",
        "from": {"id": 1001}, "message": {"message_id": 88, "chat": {"id": 42, "type": "group"}},
    })
    assert responses and "eski" in responses[-1][1].get("text", "").lower()


def test_threads_approval_binds_current_threads_and_qa_hashes(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    current = store.read(sid)
    approved = flow.approve_threads(
        sid, current["revision"], current["artifacts"]["threads_state"]["sha256"],
    )
    approval = approved["approvals"]["threads"]
    assert approval["approved"] is True
    assert approval["artifact_name"] == "threads_state"
    assert approval["artifact_hash"] == current["artifacts"]["threads_state"]["sha256"]
    assert approval["qa_state_hash"] == current["artifacts"]["qa_state"]["sha256"]


def test_threads_ok_callback_approves_and_enqueues_cover_prepare(monkeypatch):
    sid = "c" * 32
    digest = "d" * 64
    manifest = {
        "session_id": sid, "revision": 6, "chat_id": "42", "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "owner_user_id": "1001"},
        "artifacts": {"threads_state": {"sha256": digest}},
    }
    approved = []
    queued = []
    edits = []

    class Store:
        def read(self, _session_id):
            return dict(manifest)

    class Flow:
        def __init__(self, _store):
            pass

        def approve_threads(self, session_id, revision, threads_hash):
            approved.append((session_id, revision, threads_hash))
            manifest["revision"] += 1
            return dict(manifest)

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda _c, _m, text: edits.append(text))
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k)))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)
    callback = {
        "id": "threads-ok",
        "data": f"ctl:threads_ok:{sid}:{digest[:16]}",
        "from": {"id": 1001}, "message": {"message_id": 71, "chat": {"id": 42, "type": "group"}},
    }
    vds_bot._controlled_callback(callback)
    assert approved == [(sid, 6, digest)]
    assert queued and queued[0][0][2:4] == ("C", "cover_prepare")
    assert edits and "Threads onaylandı" in edits[0]
    # Yanlış sohbetten gelen aynı session callback'i uygulanmaz (senaryo 2).
    approved.clear()
    vds_bot._controlled_callback({**callback, "message": {"message_id": 71, "chat": {"id": 43, "type": "group"}}})
    assert approved == []


# --- Senaryo 4: alternatif seçimi (artifact'te alternatif varsa) ------------

def test_select_threads_alternative_reruns_qa_and_invalidates_approval(tmp_path):
    store, flow, sid = _threads_session(
        tmp_path, alternatives=["Alternatif bir metni.", "Alternatif iki metni."],
    )
    current = store.read(sid)
    flow.approve_threads(sid, current["revision"], current["artifacts"]["threads_state"]["sha256"])
    assert "threads" in store.read(sid)["approvals"]
    with pytest.raises(ValueError):
        flow.select_threads_alternative(sid, object(), 9, lambda *_a: None)
    with pytest.raises(ValueError):
        flow.select_threads_alternative(sid, object(), "1", lambda *_a: None)
    tts_hash = store.read(sid)["artifacts"]["tts_audio"]["sha256"]
    stack, qa_calls = _qa_patches()
    with _Stack(stack), \
         _forbidden("core.controlled_pipeline.agentic_icerik_uretimi") as agentic, \
         _forbidden("core.controlled_pipeline.pipeline_core._render_video_stage") as render:
        result = flow.select_threads_alternative(sid, object(), 1, lambda *_a: None)
    assert result["qa_pass"] is True
    assert qa_calls["args"][6]["threads_aciklamasi"] == "Alternatif iki metni."
    assert agentic.call_count == 0 and render.call_count == 0
    after = store.read(sid)
    assert after["artifacts"]["tts_audio"]["sha256"] == tts_hash
    assert flow._load_json(sid, "threads_state")["threads_aciklamasi"] == "Alternatif iki metni."
    # Seçim yeni içerik getirdi: eski onay yeni metni kapsayamaz.
    assert "threads" not in after["approvals"]


# --- Senaryo 9: recovery doğru aşamadan, üretim tekrarı olmadan -------------

def test_threads_review_recovery_resends_without_regenerating_anything(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    threads_hash = store.read(sid)["artifacts"]["threads_state"]["sha256"]
    with _forbidden("core.controlled_pipeline.pipeline_core._threads_calistir"), \
         _forbidden("core.controlled_pipeline.pipeline_core._qa_calistir"), \
         _forbidden("core.controlled_pipeline.agentic_icerik_uretimi"), \
         _forbidden("core.controlled_pipeline.pipeline_core._render_video_stage"):
        first = flow.threads_review_package(sid)
        second = flow.threads_review_package(sid)
    assert first["threads_state"] == second["threads_state"]
    assert store.read(sid)["artifacts"]["threads_state"]["sha256"] == threads_hash


def test_cover_preparation_after_threads_approval_keeps_audio_and_text(tmp_path):
    store, flow, sid = _threads_session(tmp_path)
    current = store.read(sid)
    tts_hash = current["artifacts"]["tts_audio"]["sha256"]
    threads_hash = current["artifacts"]["threads_state"]["sha256"]
    flow.approve_threads(sid, current["revision"], threads_hash)
    with patch("core.controlled_pipeline.pipeline_core.KAPAK_AKTIF", False), \
         _forbidden("core.controlled_pipeline.agentic_icerik_uretimi"), \
         _forbidden("core.controlled_pipeline.pipeline_core._render_video_stage") as render:
        result = flow.prepare_cover_after_threads_approval(sid, object(), lambda *_a: None)
    assert render.call_count == 0
    assert result["manifest"]["status"] == "KAPAK_BEKLIYOR"
    after = store.read(sid)
    assert after["artifacts"]["tts_audio"]["sha256"] == tts_hash
    assert after["artifacts"]["threads_state"]["sha256"] == threads_hash
    assert after["approvals"]["threads"]["artifact_hash"] == threads_hash
    # Kapak onaylanmadan render başlamaz; THREADS onayı ikinci kez
    # uygulanamaz (çift tıklama/Telegram retry zararsızca reddedilir).
    with pytest.raises(InvalidTransition):
        flow.run_render(sid, object(), reserve_bytes=0)
    with pytest.raises(InvalidTransition):
        flow.approve_threads(sid, after["revision"], threads_hash)


def test_threads_gate_legacy_grandfather_is_bounded(tmp_path):
    _store, flow, sid = _threads_session(tmp_path)
    base = _store.read(sid)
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


# --- Senaryo 8: Telegram retry çift üretim yapmıyor --------------------------

def test_threads_enqueue_task_id_is_deterministic_for_telegram_retry(monkeypatch):
    enqueued = []

    class PayloadStore:
        def put(self, task_id, _payload):
            enqueued.append(task_id)

    class Scheduler:
        def enqueue(self, **_kwargs):
            pass

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", type("Wake", (), {"set": lambda self: None})())
    first = vds_bot._enqueue_manual_task(42, "a" * 32, "C", "threads_ai", note="kısalt", update_id=555)
    second = vds_bot._enqueue_manual_task(42, "a" * 32, "C", "threads_ai", note="kısalt", update_id=555)
    assert first == second


# --- Senaryo 10: AUTO mesaj/link alımı Threads beklemesinden etkilenmiyor ---

def test_threads_feedback_reply_routes_to_threads_ai_and_unrelated_text_falls_through(monkeypatch):
    sid = "e" * 32
    manifest = {
        "session_id": sid, "revision": 3, "chat_id": "42", "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "owner_user_id": "1001",
                     "awaiting_input": "threads_feedback",
                     "awaiting_input_message_id": 910},
    }
    queued = []

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

        def read(self, _session_id):
            return dict(manifest)

        def set_interaction_state(self, _session_id, _revision, value, *, prompt_message_id=None):
            if value is None:
                manifest["metadata"].pop("awaiting_input", None)
                manifest["metadata"].pop("awaiting_input_message_id", None)
            return dict(manifest)

        def request_stage_revision(self, _session_id, _revision, stage, *, task_id="", kind=""):
            manifest["metadata"].setdefault("pending_revisions", {})[stage] = {
                "task_id": task_id, "kind": kind,
            }
            return dict(manifest)

        def clear_pending_revision(self, _session_id, _revision, stage):
            (manifest["metadata"].get("pending_revisions") or {}).pop(stage, None)
            return dict(manifest)

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k)))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    # Prompt'a yanıt olmayan metin/link AUTO alımına düşer, tüketilmez.
    assert vds_bot._controlled_text_input(42, {"text": "https://example.com/yeni-video"}) is False
    assert vds_bot._controlled_text_input(42, {
        "from": {"id": 1001}, "chat": {"id": 42, "type": "group"},
        "text": "yanlış mesaja yanıt",
        "reply_to_message": {"message_id": 911, "from": {"is_bot": True}},
    }) is False
    assert queued == []
    # Kurulmuş bot prompt'una birebir yanıt Threads işi olarak kuyruklanır.
    assert vds_bot._controlled_text_input(42, {
        "message_id": 912, "text": "Daha kısa yaz.",
        "from": {"id": 1001}, "chat": {"id": 42, "type": "group"},
        "reply_to_message": {"message_id": 910, "from": {"is_bot": True}},
    }) is True
    assert queued[0][0][2:4] == ("C", "threads_ai")
    assert queued[0][1]["note"] == "Daha kısa yaz."


def test_threads_recovery_keyboard_shows_approve_only_when_qa_passes(tmp_path):
    store, _flow, sid = _threads_session(tmp_path)
    manifest = store.read(sid)
    keyboard = vds_bot._threads_recovery_keyboard(store, manifest)
    callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    digest = manifest["artifacts"]["threads_state"]["sha256"]
    assert f"ctl:threads_ok:{sid}:{digest[:16]}" in callbacks
    assert f"ctl:threads_ai:{sid}" in callbacks
    # QA paketi güncel Threads'e bağlı değilse approve düğmesi sunulmaz.
    flow = ControlledPipeline(store)
    flow._register_json(sid, "threads_state", {"threads_aciklamasi": "QA görmemiş"})
    keyboard = vds_bot._threads_recovery_keyboard(store, store.read(sid))
    callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
    assert not any("threads_ok" in cb for cb in callbacks)
    assert f"ctl:threads_ai:{sid}" in callbacks
