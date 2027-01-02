"""PR #54 — MANUEL onay, callback ve görev sıralaması güvenilirliği.

Üç bulgu, gerçek bileşenlerle (SessionManifestStore, ControlledPipeline,
ProductionScheduler, TaskPayloadStore, vds_bot) doğrulanır. Yalnızca ağ/model
sınırları (Telegram API, worker alt süreci, LLM çağrıları) taklit edilir.

F3 — Eski metin onayının engellenmesi
    "Notla yeniden hazırla" ile bir düzeltme işi kuyruğa girdiğinde önceki
    metin onayı geçersizdir. Eski onay düğmesi, yeni düzeltme hazır olmadan
    TTS/QA aşamasını başlatamaz; yeni düzeltme tamamlanınca yeni düğme normal
    çalışır.

N3 — Eski kapakla render'ın engellenmesi
    Kapak yeniden seçildiğinde/değerlendirildiğinde önceki kapak onayı ve o
    onaya ait render geçersizdir. Render, yalnızca güncel onaylı kapağı
    kanıtlayan (payload'daki kapak bağı) bitmiş bir videoyu yeniden kullanır.

N2 — Telegram callback kimliği ve görev eşleşmesi
    Callback kimliği sohbetin etkin oturumuna, aşamasına ve güncel seçime
    bağlıdır; eski/geçersiz callback görev üretmez, aynı mesajdaki yeni seçim
    ise eski (bitmiş) görev kimliğini yeniden kullanmaz.

AUTO üretim akışı bu PR'de değişmez.
"""
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core.production_scheduler import ProductionScheduler  # noqa: E402
from core.session_manifest import SessionError, SessionManifestStore  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import TaskPayloadStore  # noqa: E402
from _kurgu_kapak import (  # noqa: E402
    _Stack,
    _deliver_and_approve_visual,
    _kapak_session,
    _pick_patches,
)

CHAT_ID = 42
USER_ID = 1001


# --- Ortam: gerçek kuyruk/manifest + sahte Telegram/model sınırları ---------

class Ortam:
    """Gerçek MANUEL kuyruğu, payload deposu ve manifest store'u."""

    def __init__(self, scheduler, payloads, store, kok):
        self.scheduler = scheduler
        self.payloads = payloads
        self.store = store
        self.kok = kok
        self.mesajlar = []
        self.duzenlemeler = []
        self.api = []
        self.loglar = []

    # Telegram yüzeyi ------------------------------------------------------
    def gonder(self, chat, text, **ek):
        self.mesajlar.append({"chat": chat, "text": str(text), "ek": ek})
        return {"message_id": 9000 + len(self.mesajlar)}

    def bas(self, data, *, message_id, user_id=USER_ID):
        """Kullanıcı gerçek inline düğmeye basar."""
        vds_bot._controlled_callback({
            "id": f"cb-{uuid.uuid4().hex[:8]}",
            "data": data,
            "from": {"id": user_id},
            "message": {"message_id": message_id, "chat": {"id": CHAT_ID, "type": "group"}},
        })

    def son_cevap(self):
        for method, params in reversed(self.api):
            if method == "answerCallbackQuery":
                return str((params or {}).get("text") or "")
        return ""

    # Kuyruk ---------------------------------------------------------------
    def gorevler(self, session_id):
        return [
            task for task in self.scheduler._read_unlocked()["tasks"].values()
            if task.get("session_id") == session_id
        ]

    def bekleyenler(self, session_id):
        return [task for task in self.gorevler(session_id) if task["state"] in {"queued", "running"}]

    def tamamla(self, task_id):
        task = self.scheduler.claim_next("worker-1")
        assert task is not None and task["task_id"] == task_id
        return self.scheduler.complete(task_id, "worker-1", task["lease_token"])


@pytest.fixture
def ortam(monkeypatch, tmp_path):
    kok = tmp_path / "kok"
    kok.mkdir()
    queue_root = kok / "queue"
    scheduler = ProductionScheduler(
        root=queue_root, max_concurrent=1, auto_reserved_slots=0,
        lease_seconds=180.0, max_attempts=3,
    )
    payloads = TaskPayloadStore(queue_root)
    store = SessionManifestStore(kok / "sessions")
    ortam = Ortam(scheduler, payloads, store, kok)

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", queue_root)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 60)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: ortam.store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(vds_bot, "log", lambda msg: ortam.loglar.append(str(msg)))
    monkeypatch.setattr(vds_bot, "send", ortam.gonder)
    monkeypatch.setattr(vds_bot, "edit", lambda chat, mid, text, keyboard=None: ortam.duzenlemeler.append(
        {"chat": chat, "message_id": mid, "text": str(text), "keyboard": keyboard}))
    monkeypatch.setattr(vds_bot, "api", lambda method, params=None, **_kw: (
        ortam.api.append((method, params)) or {"message_id": 1}))
    return ortam


# --- Oturum kurucuları ------------------------------------------------------

def _metin_oturumu(store, root, *, variant="f3"):
    """METIN_ONAYI_BEKLIYOR aşamasında, onaya hazır metin paketi olan oturum."""
    root.mkdir(parents=True, exist_ok=True)
    source = root / f"source-{variant}.mp4"
    source.write_bytes(f"source-video-{variant}".encode("utf-8"))
    flow = ControlledPipeline(store)
    session = flow.create_session(
        CHAT_ID, source, sure_saniye=60, production_notes=f"İlk not {variant}",
        content_tone="dengeli", owner_user_id=USER_ID, reserve_bytes=0,
    )
    sid = session["session_id"]
    session = store.transition(sid, session["revision"], "A_CALISIYOR")
    session = flow._register_json(sid, "video_state", {"video_identity": {"exact_model": "Test"}})
    session = flow._register_json(sid, "fact_state", {"verified_facts": ["kanıt"]})
    session = flow._register_json(sid, "editorial_state", {"core_story": f"hikâye {variant}"})
    story = {
        "editorial_state": {"core_story": f"hikâye {variant}"},
        "context_hashes": {
            name: session["artifacts"][name]["sha256"]
            for name in ("video_state", "fact_state", "editorial_state")
        },
    }
    session = flow._register_json(sid, "story", story)
    session = store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    session = store.approve_story(sid, session["revision"])
    session = store.transition(sid, session["revision"], "B_KUYRUKTA")
    session = store.transition(sid, session["revision"], "B_CALISIYOR")
    session = store.transition(sid, session["revision"], "SENARYO_BEKLIYOR")
    session = store.transition(sid, session["revision"], "METIN_ONAYI_BEKLIYOR")
    session = flow._register_json(sid, "script_checkpoint", {
        "script_state": {"segments": [{"speaker": "female", "text": f"Onaylı metin {variant}."}]},
        "critic": {"status": "approved"}, "selection": None, "mode": "SOLO_FEMALE",
        "detective_state": {}, "hook_state": {}, "tts_measurements": [],
    })
    session = flow._register_json(sid, "reels_state", {
        "seslendirme_metni": f"Onaylı metin {variant}.",
        "kapak_basliklari": [{"ust": f"KAPAK {variant.upper()}", "alt": "Alt başlık"}],
    })
    session = flow._register_json(sid, "duo_plan", {"mode": "SOLO_FEMALE"})
    session = flow._register_json(sid, "duo_script", {"segments": []})
    text_path = flow._store_bytes(sid, "text", f"Onaylı metin {variant}.".encode("utf-8"), ".txt")
    store.register_artifact(sid, session["revision"], "text", text_path)
    return flow, sid


def _duzeltme_sonucu(variant="v2"):
    """`agentic_icerik_uretimi(defer_tts=True)` sözleşmesine uygun düzeltme paketi."""
    reels = {
        "seslendirme_metni": f"Düzeltilmiş metin {variant}.",
        "kapak_basliklari": [{"ust": f"KAPAK {variant.upper()}", "alt": "Alt başlık"}],
    }
    checkpoint = {
        "script_state": {"segments": [{"speaker": "female", "text": f"Düzeltilmiş metin {variant}."}]},
        "critic": {"status": "approved"}, "selection": None, "mode": "SOLO_FEMALE",
        "detective_state": {}, "hook_state": {}, "tts_measurements": [],
    }
    return (
        reels, "agentic", {"mode": "SOLO_FEMALE"},
        {"segments": [{"speaker": "female", "text": f"Düzeltilmiş metin {variant}."}]},
        False, None, "SOLO_FEMALE", "",
        {"controlled_pending": True, "checkpoint": checkpoint},
    )


def _marker_yaz(store, sid, *, stage="script", task_id="tg_man_test"):
    """Durable düzeltme kaydını doğrudan yazar (store API'sinden bağımsız)."""
    manifest = store.read(sid)

    def mutate(current):
        metadata = dict(current.get("metadata") or {})
        pending = dict(metadata.get("pending_revisions") or {})
        pending[stage] = {"task_id": task_id, "kind": f"{stage}_ai", "requested_at": time.time()}
        metadata["pending_revisions"] = pending
        current["metadata"] = metadata

    return store._write_update(sid, manifest["revision"], mutate)


def _marker_sil(store, sid, *, stage="script"):
    manifest = store.read(sid)

    def mutate(current):
        metadata = dict(current.get("metadata") or {})
        pending = dict(metadata.get("pending_revisions") or {})
        pending.pop(stage, None)
        if pending:
            metadata["pending_revisions"] = pending
        else:
            metadata.pop("pending_revisions", None)
        current["metadata"] = metadata

    return store._write_update(sid, manifest["revision"], mutate)


def _prompt_id(ortam, sid):
    return ortam.store.read(sid)["metadata"]["awaiting_input_message_id"]


def _notu_gonder(ortam, sid, *, metin, prompt_id, message_id=611):
    assert vds_bot._controlled_text_input(CHAT_ID, {
        "message_id": message_id, "text": metin,
        "from": {"id": USER_ID},
        "chat": {"id": CHAT_ID, "type": "group"},
        "reply_to_message": {"message_id": prompt_id, "from": {"is_bot": True}},
    }) is True


# --- F3: eski metin onayının engellenmesi -----------------------------------

def test_f3_eski_metin_onayi_kuyruktaki_duzeltme_varken_reddedilir(ortam):
    """Düzeltme işi kuyrukta beklerken eski "metni onayla" düğmesi hiçbir şey yapmaz."""
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    manifest = ortam.store.read(sid)
    eski_token = manifest["artifacts"]["script_checkpoint"]["sha256"][:16]

    ortam.bas(f"ctl:script_ai:{sid}", message_id=610)
    prompt_id = ortam.store.read(sid)["metadata"]["awaiting_input_message_id"]
    _notu_gonder(ortam, sid, metin="Fiyatı 12.499 TL olarak düzelt.", prompt_id=prompt_id)

    duzeltme = ortam.gorevler(sid)
    assert len(duzeltme) == 1 and (duzeltme[0]["stage"], duzeltme[0]["state"]) == ("B", "queued")

    # Eski onay düğmesi: düzeltme kuyruktayken hiçbir onay/görev üretmemeli.
    ortam.bas(f"ctl:script_ok:{sid}:{eski_token}", message_id=610)

    sonrasi = ortam.store.read(sid)
    assert sonrasi["status"] == "METIN_ONAYI_BEKLIYOR", "eski onay C aşamasını başlatmamalı"
    assert "text" not in sonrasi["approvals"], "eski metin onayı yazılmamalı"
    assert [task["stage"] for task in ortam.gorevler(sid)] == ["B"], "TTS/QA aşaması kuyruğa alınmamalı"
    assert "düzeltme" in ortam.son_cevap().lower()

    bekleyen = sonrasi["metadata"]["pending_revisions"]["script"]
    assert bekleyen["task_id"] == duzeltme[0]["task_id"], "düzeltme görevi kimliğiyle eşleşmeli"


def test_f3_duzeltme_tamamlaninca_yeni_onay_calisir_eski_onay_reddedilir(ortam):
    """Düzeltme core'da commit edilince kayıt düşer; eski onay ölür, yeni onay çalışır."""
    flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    eski_manifest = ortam.store.read(sid)
    eski_token = eski_manifest["artifacts"]["script_checkpoint"]["sha256"][:16]
    eski_metin_hash = eski_manifest["artifacts"]["text"]["sha256"]

    ortam.bas(f"ctl:script_ai:{sid}", message_id=620)
    prompt_id = ortam.store.read(sid)["metadata"]["awaiting_input_message_id"]
    _notu_gonder(ortam, sid, metin="Fiyatı 12.499 TL olarak düzelt.", prompt_id=prompt_id, message_id=621)
    gorev = ortam.gorevler(sid)[0]
    ortam.tamamla(gorev["task_id"])

    with patch("core.controlled_pipeline.agentic_icerik_uretimi", return_value=_duzeltme_sonucu()):
        flow.reevaluate_script(
            sid, object(), "Fiyatı 12.499 TL olarak düzelt.", task_id=gorev["task_id"],
        )

    sonrasi = ortam.store.read(sid)
    assert "script" not in (sonrasi["metadata"].get("pending_revisions") or {}), "commit kaydı düşürmeli"
    assert sonrasi["artifacts"]["text"]["sha256"] != eski_metin_hash
    with pytest.raises(SessionError):
        flow.approve_script(sid, sonrasi["revision"], eski_metin_hash)

    ortam.bas(f"ctl:script_ok:{sid}:{eski_token}", message_id=620)
    orta = ortam.store.read(sid)
    assert orta["status"] == "METIN_ONAYI_BEKLIYOR" and "text" not in orta["approvals"]
    assert "eski" in ortam.son_cevap().lower()

    yeni_token = orta["artifacts"]["script_checkpoint"]["sha256"][:16]
    ortam.bas(f"ctl:script_ok:{sid}:{yeni_token}", message_id=622)
    final = ortam.store.read(sid)
    assert final["status"] == "C_KUYRUKTA"
    assert final["approvals"]["text"]["checkpoint_hash"] == final["artifacts"]["script_checkpoint"]["sha256"]
    assert [task["stage"] for task in ortam.gorevler(sid)] == ["B", "C"]


def test_f3_ikinci_duzeltme_markerini_ilk_gorev_silemez(ortam):
    """C-1: biten ilk düzeltme, kuyruktaki ikinci düzeltmenin marker'ını silemez."""
    flow, sid = _metin_oturumu(ortam.store, ortam.kok)

    # 1) İlk düzeltme talebi: görev kuyruğa alınır, marker onu gösterir.
    ortam.bas(f"ctl:script_ai:{sid}", message_id=700)
    _notu_gonder(
        ortam, sid, metin="İlk düzeltme notu.", prompt_id=_prompt_id(ortam, sid), message_id=701,
    )
    ilk = ortam.gorevler(sid)[0]
    assert ortam.store.read(sid)["metadata"]["pending_revisions"]["script"]["task_id"] == ilk["task_id"]

    # 2) İkinci düzeltme talebi, ilk görev hâlâ kuyruktayken.
    ortam.bas(f"ctl:script_ai:{sid}", message_id=702)
    _notu_gonder(
        ortam, sid, metin="İkinci düzeltme notu.", prompt_id=_prompt_id(ortam, sid), message_id=703,
    )
    gorevler = ortam.gorevler(sid)
    assert [(g["task_id"], g["state"]) for g in gorevler] == [
        (ilk["task_id"], "queued"), (gorevler[1]["task_id"], "queued"),
    ]
    ikinci = gorevler[1]

    # 3) Marker ikinci görevi gösterir.
    marker = ortam.store.read(sid)["metadata"]["pending_revisions"]["script"]
    assert marker["task_id"] == ikinci["task_id"] != ilk["task_id"]

    # 4) İlk görev kendi commit'ini tamamlar.
    ortam.tamamla(ilk["task_id"])
    with patch("core.controlled_pipeline.agentic_icerik_uretimi", return_value=_duzeltme_sonucu("v1")):
        flow.reevaluate_script(sid, object(), "İlk düzeltme notu.", task_id=ilk["task_id"])

    # 5-6) İlk commit ikinci görevin marker'ını silmedi.
    orta = ortam.store.read(sid)
    assert orta["metadata"]["pending_revisions"]["script"]["task_id"] == ikinci["task_id"]

    # 7) Koruma devam ediyor: güncel metnin onayı bile kuyruktaki düzeltme varken reddedilir.
    orta_token = orta["artifacts"]["script_checkpoint"]["sha256"][:16]
    ortam.bas(f"ctl:script_ok:{sid}:{orta_token}", message_id=704)
    korunan = ortam.store.read(sid)
    assert korunan["status"] == "METIN_ONAYI_BEKLIYOR" and "text" not in korunan["approvals"]
    assert "düzeltme" in ortam.son_cevap().lower()
    assert korunan["metadata"]["pending_revisions"]["script"]["task_id"] == ikinci["task_id"]

    # 8) İkinci görev commit eder: yalnız kendi marker'ı temizlenir, onay açılır.
    ortam.tamamla(ikinci["task_id"])
    with patch("core.controlled_pipeline.agentic_icerik_uretimi", return_value=_duzeltme_sonucu("v2")):
        flow.reevaluate_script(sid, object(), "İkinci düzeltme notu.", task_id=ikinci["task_id"])
    final = ortam.store.read(sid)
    assert "script" not in (final["metadata"].get("pending_revisions") or {})

    final_token = final["artifacts"]["script_checkpoint"]["sha256"][:16]
    ortam.bas(f"ctl:script_ok:{sid}:{final_token}", message_id=705)
    assert ortam.store.read(sid)["status"] == "C_KUYRUKTA"


def test_f3_tamamlanmis_duzeltme_kaydi_onayi_kilitlemez(ortam):
    """Sonuçlanmış (görevi bitmiş) düzeltme kaydı eski onayı süresiz kilitlemez."""
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    token = ortam.store.read(sid)["artifacts"]["script_checkpoint"]["sha256"][:16]
    # Kuyrukta olmayan bir göreve işaret eden kayıt: düzeltme artık uçuşta değil.
    _marker_yaz(ortam.store, sid, task_id="tg_man_42_kapali_gorev")

    ortam.bas(f"ctl:script_ok:{sid}:{token}", message_id=630)

    manifest = ortam.store.read(sid)
    assert manifest["status"] == "C_KUYRUKTA", "geçerli onay normal çalışmalı"
    assert "script" not in (manifest["metadata"].get("pending_revisions") or {})


def test_f3_core_bekleyen_duzeltme_varken_metin_onayini_reddeder(tmp_path):
    """Core katmanı da fail-closed: kayıt varken approve_script onay yazmaz."""
    store = SessionManifestStore(tmp_path / "sessions")
    flow, sid = _metin_oturumu(store, tmp_path / "oturum")
    manifest = store.read(sid)
    text_hash = manifest["artifacts"]["text"]["sha256"]
    _marker_yaz(store, sid, task_id="tg_man_42_bekleyen")

    with pytest.raises(SessionError, match="düzeltme"):
        flow.approve_script(sid, store.read(sid)["revision"], text_hash)
    assert "text" not in store.read(sid)["approvals"]

    _marker_sil(store, sid)
    onayli = flow.approve_script(sid, store.read(sid)["revision"], text_hash)
    assert onayli["status"] == "C_KUYRUKTA"


def test_f3_durable_kayit_commit_ile_atomik_temizlenir(tmp_path):
    """request/invalidate sözleşmesi: paket yenilenince kayıt aynı yazımda düşer."""
    store = SessionManifestStore(tmp_path / "sessions")
    _flow, sid = _metin_oturumu(store, tmp_path / "oturum")
    manifest = store.read(sid)
    yazilan = store.request_stage_revision(
        sid, manifest["revision"], "script", task_id="tg_man_42_x", kind="script_ai",
    )
    assert yazilan["metadata"]["pending_revisions"]["script"]["task_id"] == "tg_man_42_x"
    assert yazilan["approvals"]["story"]["approved"] is True, "kayıt mevcut onayları silmemeli"

    # Yabancı bir görevin commit'i bu kaydı silemez (sahiplik sözleşmesi).
    korunan = store.invalidate_artifacts(
        sid, yazilan["revision"], ["script_checkpoint"],
        stages=["script"], stage_owner="tg_man_42_baska_gorev",
    )
    assert korunan["metadata"]["pending_revisions"]["script"]["task_id"] == "tg_man_42_x"

    temiz = store.invalidate_artifacts(
        sid, korunan["revision"], ["script_checkpoint"],
        stages=["script"], stage_owner="tg_man_42_x",
    )
    assert "pending_revisions" not in temiz["metadata"]
    assert temiz["approvals"]["story"]["approved"] is True


# --- N3: eski kapakla render'ın engellenmesi --------------------------------

def _onceki_render_yaz(store, flow, sid, *, binding=None, kapak=None, ad="eski-render.mp4"):
    """Önceki bir render denemesinin final video + payload artifact'lerini yazar."""
    session_dir = store._session_dir(sid)
    video = session_dir / ad
    video.write_bytes(b"eski-kapakla-uretilmis-video")
    store.register_artifact(sid, store.read(sid)["revision"], "final_video", video)
    payload = {"final_video": str(video)}
    if kapak is not None:
        payload["kapak"] = dict(kapak)
    if binding is not None:
        payload["cover_binding"] = dict(binding)
    flow._register_json(sid, "payload", payload)
    return video


def _sahte_kapak_uret(tmp_path):
    """Kapak görseli üretimini taklit eder; gerçek JPG/PNG dosyaları yazar."""
    jpg = tmp_path / "yeni-kapak.jpg"
    png = tmp_path / "yeni-katman.png"
    jpg.write_bytes("jpg::YENİ BAŞLIK".encode("utf-8"))
    png.write_bytes("png::YENİ BAŞLIK".encode("utf-8"))
    return {
        "kapak_jpg": str(jpg), "katman_png": str(png),
        "genislik": 1080, "yukseklik": 1920, "saniye": 1.0,
        "kare_kaynagi": "test", "kare_gerekcesi": "test gerekçesi",
        "ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı", "baslik_kaynagi": "test",
    }


def _kapak_bagi(store, flow, sid):
    cover = flow._load_json(sid, "cover")
    return {
        "cover_sha256": store.read(sid)["artifacts"]["cover"]["sha256"],
        "jpg_sha256": cover["visual_preview"]["jpg_sha256"],
        "png_sha256": cover["visual_preview"]["png_sha256"],
    }


def test_n3_yeniden_secim_eski_renderi_gecersiz_kilar(tmp_path):
    """Kapak yeniden seçilip onaylanınca eski kapakla üretilmiş video kullanılmaz."""
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    eski_kapak_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    eski_binding = _kapak_bagi(store, flow, sid)
    eski_video = _onceki_render_yaz(store, flow, sid, binding=eski_binding)

    stack, _calls = _pick_patches()
    with _Stack(stack):
        secim = flow.select_cover_title(sid, object(), 2, eski_kapak_hash)
    assert secim["title_changed"] is True
    yeni_kapak_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    assert yeni_kapak_hash != eski_kapak_hash
    assert "cover" not in store.read(sid)["approvals"], "yeniden seçim önceki onayı silmeli"

    _deliver_and_approve_visual(store, flow, sid)
    onayli = flow.select_cover_title(sid, object(), 2, yeni_kapak_hash)
    assert onayli["manifest"]["status"] == "E_KUYRUKTA"

    render_cagrildi = {}

    def sahte_render(**kwargs):
        prepared = kwargs.get("prepared_cover") or {}
        render_cagrildi["jpg"] = Path(prepared["kapak_jpg"]).read_bytes() if prepared.get("kapak_jpg") else b""
        yeni = tmp_path / "yeni-render.mp4"
        yeni.write_bytes(b"yeni-kapakla-uretilmis-video")
        return {"final_video": str(yeni), "kapak": {"ust": prepared.get("ust"), "alt": prepared.get("alt")}}

    with patch("core.controlled_pipeline.pipeline_core._render_video_stage",
               side_effect=sahte_render):
        sonuc = flow.run_render(sid, object(), reserve_bytes=0)

    assert render_cagrildi, "güncel onaylı kapak için render yeniden çalışmalı"
    assert render_cagrildi["jpg"] == "jpg::ÜÇÜNCÜ BAŞLIK A".encode("utf-8")
    assert sonuc["final_video"] != str(eski_video)
    payload = flow._load_json(sid, "payload")
    assert payload["cover_binding"]["cover_sha256"] == yeni_kapak_hash
    assert store.read(sid)["status"] == "TESLIM_HAZIR"


def test_n3_eski_kapakli_final_video_worker_tarafindan_yeniden_kullanilmaz(tmp_path):
    """Teslimat yeniden denemesi, kapağı değişmiş bir render'ı teslim etmez."""
    from telegram import controlled_pipeline_worker as worker

    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    kapak_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    onayli = flow.select_cover_title(sid, object(), 0, kapak_hash)
    assert onayli["manifest"]["status"] == "E_KUYRUKTA"
    manifest = store.read(sid)
    store.transition(sid, manifest["revision"], "E_CALISIYOR")

    # Eski (farklı) kapağa bağlı render + sonradan güncel kapağa bağlı render.
    eski_binding = {"cover_sha256": "0" * 64, "jpg_sha256": "0" * 64, "png_sha256": "0" * 64}
    _onceki_render_yaz(store, flow, sid, binding=eski_binding)
    assert worker._existing_render_package(
        flow, sid, store.read(sid), lambda *_a: None,
    ) is None, "eski kapakla üretilmiş video teslim için yeniden kullanılmamalı"

    # Güncel onaylı kapağa bağlı render ise (aynı oturum, aynı kapak) yeniden kullanılır.
    flow._register_json(sid, "payload", {
        "final_video": "x", "cover_binding": _kapak_bagi(store, flow, sid),
    })
    yeniden = worker._existing_render_package(flow, sid, store.read(sid), lambda *_a: None)
    assert yeniden is not None, "güncel kapakla üretilmiş video yeniden kullanılmalı"
    assert store.read(sid)["status"] == "TESLIM_HAZIR"


def test_n3_run_render_guncel_kapak_onayi_olmadan_baslamaz(tmp_path):
    """Yeniden değerlendirilen kapak onaylanmadan render başlamaz; eski onay ölür."""
    store, flow, sid = _kapak_session(tmp_path)
    _deliver_and_approve_visual(store, flow, sid)
    eski_hash = store.read(sid)["artifacts"]["cover"]["sha256"]

    with patch("core.controlled_pipeline.pipeline_core.kapaklari_yeniden_uret",
               return_value={"kapak_basliklari": [{"ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı"}]}), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_icin_sec",
               return_value={"kapak_basliklari": [{"ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı"}],
                             "kapak_secim": {"status": "VERIFIED"},
                             "secilen_kapak": {"ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı"}}), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_adayi",
               return_value={"ust": "YENİ BAŞLIK", "alt": "Not dikkate alındı"}), \
         patch("core.controlled_pipeline.pipeline_core._qa_calistir",
               return_value=({"overall": "PASS", "qa_unavailable": False}, "qa-model")), \
         patch("core.controlled_pipeline.pipeline_core._otv_qa_zorla", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._solo_duo_qa_korumasini_uygula", side_effect=lambda state, *_a: state), \
         patch("core.controlled_pipeline.pipeline_core._qa_sonucunu_coz", return_value=("PASS", [], [])), \
         patch("core.controlled_pipeline.pipeline_core._kapak_qa_durumunu_uygula",
               side_effect=lambda reels, state: (reels, state)), \
         patch.object(flow, "_generate_cover_asset",
                      return_value=_sahte_kapak_uret(tmp_path)):
        sonuc = flow.reevaluate_cover(sid, object(), "Daha çarpıcı başlık.")
    assert sonuc["qa_pass"] is True
    yeni_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    assert yeni_hash != eski_hash
    assert "cover" not in store.read(sid)["approvals"]
    assert "cover_visual" not in store.read(sid)["approvals"]

    with pytest.raises(SessionError, match="eski"):
        flow.approve_cover(sid, store.read(sid)["revision"], eski_hash)
    with pytest.raises(SessionError):
        flow.run_render(sid, object(), reserve_bytes=0)
    assert store.read(sid)["status"] == "KAPAK_BEKLIYOR", "onaysız render durumu değiştirmemeli"


# --- N2: callback kimliği ve görev eşleşmesi --------------------------------

def test_n2_baska_oturumun_callbacki_gorev_uretmez(ortam):
    """Önceki (kapanmış) oturumun düğmesi yeni oturumun görevine uygulanmaz."""
    _flow_a, sid_a = _metin_oturumu(ortam.store, ortam.kok / "a", variant="a")
    manifest = ortam.store.read(sid_a)
    ortam.store.transition(sid_a, manifest["revision"], "IPTAL")
    _flow_b, sid_b = _metin_oturumu(ortam.store, ortam.kok / "b", variant="b")
    assert sid_a != sid_b

    onceki = ortam.store.read(sid_a)
    ortam.bas(f"ctl:script_ai:{sid_a}", message_id=640)

    assert ortam.store.read(sid_a)["revision"] == onceki["revision"], "kapalı oturum değişmemeli"
    assert not (ortam.store.read(sid_a)["metadata"].get("awaiting_input")), "girdi beklenmemeli"
    assert ortam.gorevler(sid_a) == []
    assert "etkin oturum" in ortam.son_cevap().lower()

    # Aynı düğme etkin oturum için normal çalışır.
    ortam.bas(f"ctl:script_ai:{sid_b}", message_id=641)
    assert ortam.store.read(sid_b)["metadata"]["awaiting_input"] == "script_feedback"


def test_n2_yanlis_asamadaki_eski_dugme_gorev_uretmez(ortam, tmp_path):
    """Aşaması geçmiş düğme (ör. kapak yeniden gönder) görev kuyruğa almaz."""
    store, _flow, sid = _kapak_session(tmp_path, stop_at_kapak=False)  # THREADS_BEKLIYOR
    ortam.store = store
    onceki = store.read(sid)

    ortam.bas(f"ctl:cov_review:{sid}", message_id=650)
    ortam.bas(f"ctl:cov_titles:{sid}", message_id=651)
    ortam.bas(f"ctl:script_ai:{sid}", message_id=652)

    sonrasi = store.read(sid)
    assert sonrasi["revision"] == onceki["revision"]
    assert sonrasi["status"] == "THREADS_BEKLIYOR"
    assert ortam.gorevler(sid) == [], "geçersiz aşama düğmesi görev üretmemeli"
    assert not (sonrasi["metadata"].get("awaiting_input"))


def test_n2_ayni_mesajda_yeni_secim_yeni_gorev_uretir(ortam, tmp_path):
    """Aynı mesajdaki yeni seçim, bitmiş eski görev kimliğine düşmez."""
    store, flow, sid = _kapak_session(tmp_path)
    ortam.store = store
    _deliver_and_approve_visual(store, flow, sid)
    eski_hash = store.read(sid)["artifacts"]["cover"]["sha256"]

    # Çift tıklama tek görev üretir.
    ortam.bas(f"ctl:cov_review:{sid}", message_id=700)
    ortam.bas(f"ctl:cov_review:{sid}", message_id=700)
    ilk = ortam.gorevler(sid)
    assert len(ilk) == 1 and ilk[0]["state"] == "queued"
    ortam.tamamla(ilk[0]["task_id"])

    # Kapak yeniden seçilir: aynı mesajdaki düğme artık yeni seçime aittir.
    stack, _calls = _pick_patches()
    with _Stack(stack):
        flow.select_cover_title(sid, object(), 2, eski_hash)
    yeni_hash = store.read(sid)["artifacts"]["cover"]["sha256"]
    assert yeni_hash != eski_hash

    ortam.bas(f"ctl:cov_review:{sid}", message_id=700)
    gorevler = ortam.gorevler(sid)
    assert len(gorevler) == 2, "yeni seçim yeni görev üretmeli"
    yeni_gorev = [task for task in gorevler if task["task_id"] != ilk[0]["task_id"]]
    assert len(yeni_gorev) == 1 and yeni_gorev[0]["state"] == "queued"
    assert yeni_gorev[0]["stage"] == "C"


def test_n2_gecerli_kapak_onayi_ve_metin_onayi_normal_calisir(ortam, tmp_path):
    """Geçerli düğmeler davranış değiştirmez: onay yazılır, görev kuyruğa girer."""
    store, flow, sid = _kapak_session(tmp_path)
    ortam.store = store
    package = flow.cover_review_package(sid)
    flow.record_cover_preview_delivery(
        sid, package["preview_jpg_sha256"], package["preview_png_sha256"],
    )
    token = store.read(sid)["artifacts"]["cover"]["sha256"][:16]

    ortam.bas(f"ctl:cov_ok:{sid}:{token}", message_id=710)

    manifest = store.read(sid)
    assert manifest["approvals"]["cover_visual"]["artifact_hash"] == manifest["artifacts"]["cover"]["sha256"]
    assert [task["stage"] for task in ortam.gorevler(sid)] == ["C"]


# --- AUTO izolasyonu --------------------------------------------------------

def test_pr54_auto_akisi_manuel_kontrollerinden_etkilenmez(ortam, monkeypatch):
    """AUTO görevi MANUEL callback/onay muhasebesine hiç dokunmaz."""
    def yasak(*_args, **_kwargs):
        raise AssertionError("AUTO akışı MANUEL onay kontrollerine girmemeli")

    for isim in ("_controlled_store", "_stage_revision_state",
                 "_session_is_current_for_chat", "_callback_selection_identity"):
        monkeypatch.setattr(vds_bot, isim, yasak, raising=False)

    task_id = "tg_auto_42_54"
    ortam.payloads.put(task_id, {
        "type": "text", "text": "AUTO girdisi", "chat_id": CHAT_ID,
        "update_id": "54", "tone": "dengeli", "mode": "AUTO", "stage": "PIPELINE",
    })
    ortam.scheduler.enqueue(
        task_id=task_id, session_id="tg_54", chat_id=CHAT_ID,
        mode="AUTO", stage="PIPELINE",
    )
    task = ortam.scheduler.claim_next("worker-1")
    assert task["mode"] == "AUTO" and task["stage"] == "PIPELINE"
    ortam.scheduler.complete(task_id, "worker-1", task["lease_token"])

    snapshot = ortam.scheduler.snapshot()
    assert snapshot["counts"]["completed"] == 1
    oturumlar = [d for d in ortam.store.root.iterdir() if d.is_dir()] if ortam.store.root.exists() else []
    assert oturumlar == [], "AUTO akışı MANUEL oturum kaydı açmamalı"

def test_c2_eski_gorev_kapanis_kontrolu_yeni_markeri_silemez(ortam, monkeypatch):
    """Eski görev tamamlanırken gelen yeni istek kendi marker'ını korumalı."""
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    _marker_yaz(ortam.store, sid, task_id="tg_man_eski")
    ilk_manifest = ortam.store.read(sid)

    class Scheduler:
        def get(self, task_id):
            assert task_id == "tg_man_eski"
            # Simulate the race: a newer correction replaces the marker after
            # the old task is observed as finished, but before it is cleared.
            _marker_yaz(ortam.store, sid, task_id="tg_man_yeni")
            return {"task_id": task_id, "state": "failed"}

    monkeypatch.setattr(
        vds_bot, "_scheduler_components",
        lambda: (Scheduler(), ortam.payloads, "worker-1"),
    )

    in_flight, refreshed = vds_bot._stage_revision_state(
        ortam.store, sid, ilk_manifest, "script",
    )

    assert in_flight is True
    assert refreshed["metadata"]["pending_revisions"]["script"]["task_id"] == "tg_man_yeni"
    assert ortam.store.read(sid)["metadata"]["pending_revisions"]["script"]["task_id"] == "tg_man_yeni"



def test_pr65_callback_from_non_owner_cannot_approve_manual_session(ortam):
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    manifest = ortam.store.read(sid)
    token = manifest["artifacts"]["script_checkpoint"]["sha256"][:16]

    ortam.bas(
        f"ctl:script_ok:{sid}:{token}", message_id=610, user_id=USER_ID + 1,
    )

    after = ortam.store.read(sid)
    assert after["status"] == "METIN_ONAYI_BEKLIYOR"
    assert "text" not in after["approvals"]
    assert ortam.gorevler(sid) == []
    assert "başlatan kullanıcı" in ortam.son_cevap().lower()


def test_pr65_non_owner_text_reply_does_not_consume_manual_input(ortam):
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    manifest = ortam.store.read(sid)
    waiting = ortam.store.set_interaction_state(
        sid, manifest["revision"], "script_manual", prompt_message_id=777,
    )

    consumed = vds_bot._controlled_text_input(CHAT_ID, {
        "message_id": 778,
        "text": "Başka kullanıcının metni",
        "from": {"id": USER_ID + 1},
        "chat": {"id": CHAT_ID, "type": "group"},
        "reply_to_message": {"message_id": 777, "from": {"is_bot": True}},
    })

    assert consumed is False
    current = ortam.store.read(sid)
    assert current["revision"] == waiting["revision"]
    assert current["metadata"]["awaiting_input"] == "script_manual"
    assert ortam.gorevler(sid) == []


def test_pr65_stale_session_expiry_preserves_queued_manual_scheduler_task(ortam):
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    manifest = ortam.store.read(sid)
    old = time.time() - 3 * 24 * 60 * 60
    manifest["last_user_activity_at"] = old
    from core.session_manifest import _atomic_json
    _atomic_json(ortam.store._manifest_path(sid), manifest)
    ortam.scheduler.enqueue(
        task_id="pr65-queued-manual",
        session_id=sid,
        chat_id=CHAT_ID,
        mode="MANUEL",
        stage="B",
    )

    expired = vds_bot._expire_stale_controlled_sessions()

    assert sid not in expired
    assert ortam.store.read(sid)["status"] == "METIN_ONAYI_BEKLIYOR"


def test_pr65_idle_manual_session_expires_via_safe_cleanup_caller(ortam):
    _flow, sid = _metin_oturumu(ortam.store, ortam.kok)
    manifest = ortam.store.read(sid)
    old = time.time() - 3 * 24 * 60 * 60
    manifest["last_user_activity_at"] = old
    from core.session_manifest import _atomic_json
    _atomic_json(ortam.store._manifest_path(sid), manifest)

    expired = vds_bot._expire_stale_controlled_sessions()

    assert sid in expired
    assert ortam.store.read(sid)["status"] == "SURESI_DOLDU"


def test_pr65_initial_mode_button_is_bound_to_original_message_sender(ortam, monkeypatch):
    monkeypatch.setattr(vds_bot, "PENDING", {})
    monkeypatch.setattr(
        vds_bot, "parse_message",
        lambda _message, _update_id: {
            "type": "video", "note": "", "file_size": 10,
            "filename": "input.mp4", "file_id": "file-1",
        },
    )
    monkeypatch.setattr(vds_bot, "_pending_kaydet", lambda _uid, _record: True)
    update_id = 912345
    vds_bot.mesaj_isle({
        "update_id": update_id,
        "message": {
            "chat": {"id": CHAT_ID, "type": "group"},
            "from": {"id": USER_ID},
            "text": "",
        },
    })

    vds_bot.buton_isle({
        "id": "foreign-selection",
        "from": {"id": USER_ID + 1},
        "data": f"manual:dengeli:{update_id}",
        "message": {
            "message_id": 1234,
            "chat": {"id": CHAT_ID, "type": "group"},
        },
    })

    assert str(update_id) in vds_bot.PENDING
    assert ortam.scheduler.snapshot()["queued_manual"] == 0
    assert "gönderen kullanıcı" in ortam.son_cevap().lower()
