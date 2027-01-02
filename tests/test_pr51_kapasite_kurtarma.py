"""PR #51 düzeltme turu — MANUEL kapasite engeli kilitlenmesinin gerçek akış testleri.

Bu dosya, Claude denetimindeki B-01/B-02/B-03/B-04/B-05/B-07 bulgularını
GERÇEK kod yollarıyla doğrular:

  * gerçek ``ProductionScheduler`` + ``TaskPayloadStore`` (dosya tabanlı kuyruk),
  * gerçek ``SessionManifestStore`` + ``ControlledPipeline`` (manifest geçişleri),
  * gerçek ``_enqueue_manual_task`` (butonun ürettiği iş),
  * gerçek ``_scheduled_task_run`` (kapasite kapısı + kurtarma mesajı),
  * gerçek ``_controlled_callback`` (``ctl:resume`` düğmesi).

Yalnızca alt süreç yürütücüsü (``_worker_calistir``) ve Telegram API çağrıları
taklit edilir; bunlar test ortamında gerçek video/render/şebeke gerektirir.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import disk_guard  # noqa: E402
from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core.production_scheduler import ProductionScheduler  # noqa: E402
from core.session_manifest import SessionManifestStore  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore  # noqa: E402

GIB = 1024 ** 3
CHAT_ID = 42


# --- Ortam: gerçek scheduler + gerçek manifest deposu ----------------------

class Ortam(SimpleNamespace):
    """Test ortamının gerçek bileşenleri ve toplanan Telegram olayları."""

    def gorev_calistir(self):
        """Kuyruktaki sıradaki görevi gerçek scheduler'dan alır ve çalıştırır."""
        task = self.scheduler.claim_next("worker-1")
        assert task is not None, "kuyrukta çalıştırılacak görev olmalı"
        vds_bot._scheduled_task_run(task, self.scheduler, self.payloads, "worker-1")
        return task

    def kuyrukta_bekleyen(self):
        # Kalıcı kuyruk dosyasındaki gerçek görev kayıtları (public snapshot yalnız sayaç verir).
        gorevler = self.scheduler._read_unlocked()["tasks"].values()
        return [task for task in gorevler if task.get("state") == "queued"]

    def son_mesaj(self):
        return self.kayit["mesajlar"][-1] if self.kayit["mesajlar"] else None

    def kapasite_mesajlari(self):
        return [m for m in self.kayit["mesajlar"] if "yeterli kaynak kalmadı" in m["text"]]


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
    kayit = {"mesajlar": [], "duzenlemeler": [], "worker": [], "silinen": [], "log": []}

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", queue_root)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 60)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(vds_bot, "log", lambda msg: kayit["log"].append(str(msg)))

    def sahte_send(chat_id, text, **ek):
        kayit["mesajlar"].append({"chat_id": chat_id, "text": text, "ek": ek})
        return {"message_id": 9000 + len(kayit["mesajlar"])}

    monkeypatch.setattr(vds_bot, "send", sahte_send)
    monkeypatch.setattr(vds_bot, "edit",
                        lambda chat, mid, text, keyboard=None: kayit["duzenlemeler"].append(
                            {"chat_id": chat, "message_id": mid, "text": text, "keyboard": keyboard}))
    monkeypatch.setattr(vds_bot, "delete_message",
                        lambda chat, mid: kayit["silinen"].append(mid))
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: {"message_id": 1})

    def sahte_worker(env, **_kwargs):
        kayit["worker"].append(dict(env))
        return 0

    monkeypatch.setattr(vds_bot, "_worker_calistir", sahte_worker)
    return Ortam(scheduler=scheduler, payloads=payloads, store=store, kayit=kayit, kok=kok)


def _kapasite(monkeypatch, *, yeterli):
    """Gerçek disk_guard ölçümünü sabitler (mesaj üretimi yine gerçek koddan gelir)."""
    if yeterli:
        durum = disk_guard.KapasiteDurumu(
            yol="/tmp", bos_byte=30 * GIB, toplam_byte=40 * GIB,
            bos_inode=2_400_000, toplam_inode=2_600_000,
            rezerv_byte=3 * GIB, rezerv_inode=52_000,
        )
    else:
        durum = disk_guard.KapasiteDurumu(
            yol="/tmp", bos_byte=1 * GIB, toplam_byte=40 * GIB,
            bos_inode=2_400_000, toplam_inode=2_600_000,
            rezerv_byte=3 * GIB, rezerv_inode=52_000,
        )
    monkeypatch.setattr(vds_bot.disk_guard, "kapasite_kontrolu", lambda _yollar: (durum,))


# --- Gerçek kontrollü oturum kurulumu (gerçek manifest geçişleri) ----------

def _kontrollu_oturum(store, tmp_path, hedef="B"):
    """Kontrollü oturumu gerçek geçişlerle hedef duruma getirir.

    ``store`` botun gerçek deposudur (``_controlled_store`` ile aynı kök).
    hedef: "B" → B_KUYRUKTA (hikâye onaylandı), "C" → C_KUYRUKTA (metin
    onaylandı), "E" → E_KUYRUKTA (Threads + kapak onaylandı).
    """
    kok = tmp_path / "oturum"
    kok.mkdir(parents=True, exist_ok=True)
    source = kok / "source.mp4"
    source.write_bytes(b"source-video")
    flow = ControlledPipeline(store)
    session = flow.create_session(
        CHAT_ID, source, sure_saniye=60, production_notes="İlk not",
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
    if hedef == "B":
        return store, flow, sid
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
    if hedef == "C":
        return store, flow, sid
    session = store.transition(sid, session["revision"], "C_CALISIYOR")
    session = flow._register_json(sid, "caption_state", {"reels_aciklamasi": "Açıklama"})
    session = flow._register_json(sid, "threads_state", {"threads_aciklamasi": "Threads metni."})
    audio = store._session_dir(sid) / "tts.wav"
    audio.write_bytes(b"fake-wav-audio")
    session = store.register_artifact(sid, session["revision"], "tts_audio", audio)
    session = flow._register_json(sid, "qa_state", {
        "overall": "PASS", "regeneration_targets": [], "qa_unavailable": False,
        "cover_asset_status": {"scope": "title", "status": "VERIFIED", "reason": "", "checks": []},
    })
    session = store.transition(sid, session["revision"], "THREADS_BEKLIYOR")
    session = store.approve_threads(sid, session["revision"])
    cover = {
        "selected": {"ust": "TEST KAPAK", "alt": "Alt başlık"},
        "alternatives": [{"ust": "TEST KAPAK", "alt": "Alt başlık"}],
        "qa_status": "VERIFIED",
        "qa_state_hash": session["artifacts"]["qa_state"]["sha256"],
        "reels_state_hash": session["artifacts"]["reels_state"]["sha256"],
        "visual_preview": None,
    }
    session = flow._register_json(sid, "cover", cover)
    session = store.transition(sid, session["revision"], "KAPAK_BEKLIYOR")
    session = store.approve_cover(sid, session["revision"])
    session = store.transition(sid, session["revision"], "E_KUYRUKTA")
    assert session["status"] == "E_KUYRUKTA"
    return store, flow, sid


def _buton_bas(ortam, session_id, *, message_id, monkeypatch):
    """Gerçek ``ctl:resume`` callback'ini çalıştırır (kullanıcının düğmesi)."""
    text = f"ctl:resume:{session_id}"
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    vds_bot._controlled_callback({
        "id": f"cb-{message_id}", "data": text,
        "message": {"message_id": message_id, "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}},
    })


def _kapasite_butonu(mesaj):
    """Kapasite mesajındaki kurtarma düğmesinin callback verisini döndürür."""
    keyboard = mesaj["ek"].get("reply_markup") or {}
    rows = keyboard.get("inline_keyboard") or []
    for row in rows:
        for button in row:
            if str(button.get("callback_data", "")).startswith("ctl:resume:"):
                return button["callback_data"]
    return None


# --- B-01 / B-07: onay → kapasite engeli → resume → aşama devam ediyor -----

@pytest.mark.parametrize(
    "hedef,durum,asama,aksiyon,kaynak_gorev",
    [
        ("B", "B_KUYRUKTA", "B", "script_generate", "story_ok"),
        ("C", "C_KUYRUKTA", "C", "audio_qa_cover", "script_ok"),
        ("E", "E_KUYRUKTA", "E", "render_delivery", "cov_pick"),
    ],
)
def test_kapasite_engeli_kurtarma_butonu_ve_devam(
    monkeypatch, tmp_path, ortam, hedef, durum, asama, aksiyon, kaynak_gorev,
):
    """Onay → *_KUYRUKTA → kapasite engeli → resume düğmesi → aşama çalışıyor."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef=hedef)
    assert store.read(sid)["status"] == durum, f"test kurgusu: {kaynak_gorev} sonrası {durum}"

    # Kullanıcı onayı gerçek üretim kuyruğuna yazılır (butonun yaptığı iş).
    ilk_gorev = vds_bot._enqueue_manual_task(
        CHAT_ID, sid, asama, aksiyon, update_id=1001,
    )

    # Kapasite rezervin altında: aşama başlamamalı.
    _kapasite(monkeypatch, yeterli=False)
    task = ortam.gorev_calistir()
    assert task["task_id"] == ilk_gorev
    assert ortam.kayit["worker"] == [], "kapasite engelinde worker başlamamalı"

    mesaj = ortam.son_mesaj()
    assert "yeterli kaynak kalmadı" in mesaj["text"]
    assert "Kontrollü oturum ve önceki onayların korundu" in mesaj["text"]
    buton = _kapasite_butonu(mesaj)
    assert buton == f"ctl:resume:{sid}", "kurtarma düğmesi aynı oturuma işaret etmeli"

    # Görev terminal failed; oturum ise hâlâ kuyrukta (kilitlenme yok).
    birakilan = ortam.scheduler.get(ilk_gorev)
    assert birakilan["state"] == "failed"
    assert birakilan["last_error"] == "capacity_reserve_blocked"
    assert store.read(sid)["status"] == durum, "engel oturum durumunu bozmamalı"

    # Kapasite açıldı: kullanıcı düğmeye basar (gerçek callback yolu).
    _kapasite(monkeypatch, yeterli=True)
    _buton_bas(ortam, sid, message_id=5001, monkeypatch=monkeypatch)

    yeni_gorevler = ortam.kuyrukta_bekleyen()
    assert len(yeni_gorevler) == 1, "resume yeni bir görev üretmeli"
    yeni = yeni_gorevler[0]
    assert yeni["task_id"] != ilk_gorev, "yeni görev eski failed kaydına takılmamalı"
    assert yeni["task_id"].endswith(f"_{asama}_{aksiyon}_5001")
    assert yeni["mode"] == "MANUEL" and yeni["stage"] == asama

    calisan = ortam.gorev_calistir()
    assert calisan["task_id"] == yeni["task_id"]
    assert len(ortam.kayit["worker"]) == 1, "kapasite açılınca aşama çalışmalı"
    env = ortam.kayit["worker"][0]
    assert env["CONTROLLED_STAGE"] == asama
    assert env["CONTROLLED_SESSION_ID"] == sid
    assert env["CONTROLLED_ACTION"] == aksiyon

    # Eski görev kaydı değişmedi (yeni callback ona dokunmadı).
    assert ortam.scheduler.get(ilk_gorev)["state"] == "failed"


# --- B-02: resume sonrası kapasite hâlâ yetersiz ---------------------------

def test_resume_sonrasi_kapasite_hala_yetersizse_yeniden_kurtarma_butonu(monkeypatch, tmp_path, ortam):
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=2001)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()
    assert len(ortam.kapasite_mesajlari()) == 1

    # Düğmeye basılır, kapasite HÂLÂ yetersiz: yeni bir kurtarma mesajı gelmeli.
    _buton_bas(ortam, sid, message_id=5002, monkeypatch=monkeypatch)
    assert store.read(sid)["status"] == "B_KUYRUKTA", "oturum *_CALISIYOR'da kilitlenmemeli"
    ortam.gorev_calistir()

    assert len(ortam.kapasite_mesajlari()) == 2, "tekrarlı engelde her seferinde mesaj"
    assert _kapasite_butonu(ortam.son_mesaj()) == f"ctl:resume:{sid}"
    assert ortam.kayit["worker"] == [], "kapasite yetersizken hiçbir aşama çalışmamalı"
    assert store.read(sid)["status"] == "B_KUYRUKTA"

    # Üçüncü kez de yetersiz: düğme yine geçerli (tekrarlı engel senaryosu).
    _buton_bas(ortam, sid, message_id=5003, monkeypatch=monkeypatch)
    ortam.gorev_calistir()
    assert len(ortam.kapasite_mesajlari()) == 3
    assert _kapasite_butonu(ortam.son_mesaj()) == f"ctl:resume:{sid}"

    # Kapasite açıldı: düğmeye yeniden basılır ve kuyruktaki görev gerçekten çalışır.
    _kapasite(monkeypatch, yeterli=True)
    _buton_bas(ortam, sid, message_id=5004, monkeypatch=monkeypatch)
    ortam.gorev_calistir()
    assert len(ortam.kayit["worker"]) == 1
    assert ortam.kayit["worker"][0]["CONTROLLED_STAGE"] == "B"


def test_calisiyor_durumunda_kalan_oturum_kapasite_engelinde_kilitlenmez(monkeypatch, tmp_path, ortam):
    """B-02: süreç ortasında kalmış *_CALISIYOR oturum da kapasite engelinde kurtarılabilir kalmalı."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    manifest = store.read(sid)
    manifest = store.transition(sid, manifest["revision"], "B_CALISIYOR")
    assert manifest["status"] == "B_CALISIYOR"

    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=6001)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    mesaj = ortam.son_mesaj()
    assert "Kontrollü oturum ve önceki onayların korundu" in mesaj["text"]
    assert _kapasite_butonu(mesaj) == f"ctl:resume:{sid}",         "*_CALISIYOR oturumu için devam düğmesi üretilmeli"
    assert store.read(sid)["status"] == "B_CALISIYOR", "oturum durumu bozulmamalı"

    _kapasite(monkeypatch, yeterli=True)
    _buton_bas(ortam, sid, message_id=6002, monkeypatch=monkeypatch)
    assert ortam.kuyrukta_bekleyen()[0]["stage"] == "B"


# --- B-03: oturum yoksa yanlış koruma mesajı yok ---------------------------

def test_oturumsuz_manuel_a_gorevinde_koruma_mesaji_verilmez(monkeypatch, ortam):
    """A aşamasının ilk çalışması: henüz oturum yok, kurtarma vaat edilmemeli."""
    vds_bot._enqueue_manual_task(CHAT_ID, "", "A", "run", update_id=3001)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    mesaj = ortam.son_mesaj()
    assert "yeterli kaynak kalmadı" in mesaj["text"]
    assert "Kontrollü oturum ve önceki onayların korundu" not in mesaj["text"], \
        "olmayan oturum için koruma vaadi verilmemeli"
    assert "yeniden göndermen gerekir" in mesaj["text"]
    assert _kapasite_butonu(mesaj) is None, "oturum yoksa resume düğmesi üretilmemeli"


def test_oturumsuz_a_gorevi_baska_bir_aktif_oturumdan_koruma_devralmaz(monkeypatch, tmp_path, ortam):
    """Sohbette eski bir aktif oturum olsa bile yeni (oturumsuz) A işi onu sahiplenmez."""
    _kontrollu_oturum(ortam.store, tmp_path, hedef="B")  # sohbette aktif bir oturum var
    vds_bot._enqueue_manual_task(CHAT_ID, "", "A", "run", update_id=6101)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    mesaj = ortam.son_mesaj()
    assert "Kontrollü oturum ve önceki onayların korundu" not in mesaj["text"]
    assert "henüz kontrollü oturum oluşmadı" in mesaj["text"]
    assert _kapasite_butonu(mesaj) is None


def test_auto_gorevinde_kapasite_mesaji_tekrar_gonderim_onerir(monkeypatch, ortam):
    """AUTO'da oturum kavramı yok: kurtarma düğmesi değil, yeniden gönderim."""
    ortam.payloads.put("tg_auto_42_4001", {
        "chat_id": CHAT_ID, "update_id": "4001", "type": "text",
        "text": "örnek", "tone": "dengeli",
    })
    ortam.scheduler.enqueue(task_id="tg_auto_42_4001", session_id="tg_4001",
                            chat_id=CHAT_ID, mode="AUTO", stage="PIPELINE")
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    mesaj = ortam.son_mesaj()
    assert "tekrar gönderebilirsin" in mesaj["text"]
    assert "DİKKAT" not in mesaj["text"]
    assert _kapasite_butonu(mesaj) is None
    assert ortam.scheduler.get("tg_auto_42_4001")["last_error"] == "capacity_reserve_blocked"


# --- B-07/5: onaylar ve manifest verisi korunuyor --------------------------

def test_kapasite_engeli_onaylari_ve_manifest_verisini_korur(monkeypatch, tmp_path, ortam):
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="C")
    once = store.read(sid)
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "C", "audio_qa_cover", update_id=4101)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()
    _buton_bas(ortam, sid, message_id=5101, monkeypatch=monkeypatch)
    ortam.gorev_calistir()

    sonra = store.read(sid)
    assert sonra["status"] == once["status"] == "C_KUYRUKTA"
    assert sonra["approvals"] == once["approvals"], "önceki onaylar korunmalı"
    assert sonra["input_hash"] == once["input_hash"]
    assert {k: v.get("sha256") for k, v in sonra["artifacts"].items()} == \
           {k: v.get("sha256") for k, v in once["artifacts"].items()}
    assert sonra["metadata"].get("production_notes") == once["metadata"].get("production_notes")


# --- A_KUYRUKTA resume eşlemesi -------------------------------------------

def test_a_kuyruta_durumundan_guvenli_devam_kaynak_dogrulanir(monkeypatch, tmp_path, ortam):
    """A_KUYRUKTA, A aşaması kurtarılabilir hatadan geri dönerken oluşan gerçek durumdur."""
    store = ortam.store
    kok = tmp_path / "a-oturum"
    kok.mkdir()
    source = kok / "source.mp4"
    source.write_bytes(b"source-video")
    flow = ControlledPipeline(store)
    session = flow.create_session(
        CHAT_ID, source, sure_saniye=60, production_notes="not",
        content_tone="dengeli", reserve_bytes=0,
    )
    sid = session["session_id"]
    manifest = store.transition(sid, session["revision"], "HATA_KURTARILABILIR")
    assert manifest["resume_state"] == "A_KUYRUKTA"
    manifest = flow.resume(sid, manifest["revision"])  # gerçek resume yolu
    assert manifest["status"] == "A_KUYRUKTA"
    assert (manifest.get("source_video") or {}).get("sha256")

    _buton_bas(ortam, sid, message_id=5201, monkeypatch=monkeypatch)
    bekleyen = ortam.kuyrukta_bekleyen()
    assert len(bekleyen) == 1, "A_KUYRUKTA için güvenli devam eşlemesi olmalı"
    assert bekleyen[0]["stage"] == "A"
    assert bekleyen[0]["task_id"].endswith("_A_run_5201")


def test_a_kuyruta_kaynaksiz_oturumda_sahte_resume_uretilmez(monkeypatch, tmp_path, ortam):
    """Kaynak videosu olmayan A oturumuna resume üretilmez; kullanıcı uyarılır."""
    store = ortam.store
    flow = ControlledPipeline(store)
    session = flow.create_session(
        CHAT_ID, None, sure_saniye=60, production_notes="not",
        content_tone="dengeli", reserve_bytes=0,
    )
    sid = session["session_id"]
    manifest = store.transition(sid, session["revision"], "HATA_KURTARILABILIR")
    manifest = flow.resume(sid, manifest["revision"])
    assert manifest["status"] == "A_KUYRUKTA"
    assert not manifest.get("source_video")

    kayit = _buton_bas_ve_hata(ortam, sid, message_id=5301, monkeypatch=monkeypatch)
    assert ortam.kuyrukta_bekleyen() == [], "kaynaksız oturuma A işi kuyruklanmamalı"
    assert "kaynak" in str(kayit.get("answerCallbackQuery", {}).get("text", "")).lower()


def _buton_bas_ve_hata(ortam, session_id, *, message_id, monkeypatch):
    """Callback'in alert ile reddettiğini doğrular (kuyruğa iş eklenmez)."""
    kayit = {}
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: kayit.setdefault(method, params))
    _buton_bas(ortam, session_id, message_id=message_id, monkeypatch=monkeypatch)
    return kayit


# --- B-04: teslim edilmiş iş kapasite engeline takılmaz --------------------

def test_teslim_edilmis_auto_gorevi_kapasite_engelinde_tamamlanir(monkeypatch, ortam):
    task_id = "tg_auto_42_4401"
    ortam.payloads.put(task_id, {
        "chat_id": CHAT_ID, "update_id": "4401", "type": "text",
        "text": "örnek", "tone": "dengeli",
    })
    ortam.scheduler.enqueue(task_id=task_id, session_id="tg_4401",
                            chat_id=CHAT_ID, mode="AUTO", stage="PIPELINE")
    ledger = DeliveryLedger(ortam.scheduler.root, task_id)
    ledger.initialize_assets({"video": "pending"})
    ledger.begin("video", 0, 1, lease_valid=lambda: True)
    ledger.finish("video", 0, "delivered", message_id=1)
    ledger.set_production_status("succeeded")

    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    assert ortam.scheduler.get(task_id)["state"] == "completed", \
        "teslim edilmiş iş kapasite nedeniyle failed olmamalı"
    assert ortam.kapasite_mesajlari() == [], "teslim edilmiş iş için engel mesajı yok"
    assert ortam.kayit["worker"] == []


# --- B-05: bildirim düşse de görev/oturum kaybolmaz -----------------------

def test_bildirim_duserse_gorunur_log_ve_oturum_korunur(monkeypatch, tmp_path, ortam):
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=4501)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)  # Telegram'a ulaşmadı
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    assert any("Kapasite engeli bildirimi Telegram'a ulaşmadı" in m for m in ortam.kayit["log"])
    assert ortam.scheduler.get("tg_man_42_" + sid + "_B_script_generate_4501")["state"] == "failed"
    assert store.read(sid)["status"] == "B_KUYRUKTA", "oturum kurtarılabilir kalmalı"

    # Bildirim düşse bile oturum sonraki mesaj/düğme ile devam edebilir.
    monkeypatch.setattr(vds_bot, "send",
                        lambda chat_id, text, **ek: ortam.kayit["mesajlar"].append(
                            {"chat_id": chat_id, "text": text, "ek": ek}) or {"message_id": 1})
    _kapasite(monkeypatch, yeterli=True)
    _buton_bas(ortam, sid, message_id=5501, monkeypatch=monkeypatch)
    ortam.gorev_calistir()
    assert ortam.kayit["worker"] and ortam.kayit["worker"][0]["CONTROLLED_STAGE"] == "B"


# --- B-05 (devam): bildirim düşünce kullanıcının GERÇEKTEN ulaşabildiği yol -

def _gonder_geri_ac(monkeypatch, ortam):
    """``send`` yeniden çalışır hâle gelir (kullanıcı sonraki mesajı görür)."""
    monkeypatch.setattr(
        vds_bot, "send",
        lambda chat_id, text, **ek: ortam.kayit["mesajlar"].append(
            {"chat_id": chat_id, "text": text, "ek": ek}) or {"message_id": 7000},
    )


def test_bildirim_duserse_kontrollu_iptal_oturumu_gercekten_serbest_birakir(
    monkeypatch, tmp_path, ortam,
):
    """B-05: bildirim ulaşmasa da /kontrollu_iptal gerçekten çalışır.

    Kapasite engeli görevi bırakır (retry=False) ve oturum ``B_KUYRUKTA``
    kalır; kuyrukta bu oturuma ait aktif görev yoktur. Bu yüzden kullanıcı
    /kontrollu_iptal ile oturumu kapatıp yeniden başlatabilir. Log bu yolu
    vaat ediyorsa, yol gerçekten yürünebilir olmalıdır.
    """
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    task_id = vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=4601)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)  # Telegram'a ulaşmadı
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    assert ortam.scheduler.get(task_id)["state"] == "failed"
    assert store.read(sid)["status"] == "B_KUYRUKTA"
    assert any("/kontrollu_iptal" in m for m in ortam.kayit["log"]), \
        "log kullanıcının gerçekten kullanabileceği iptal yolunu belirtmeli"

    # Gerçek komut yolu (``/kontrollu_iptal`` -> _controlled_cancel) çalışır.
    _gonder_geri_ac(monkeypatch, ortam)
    vds_bot._controlled_cancel(CHAT_ID)

    assert store.read(sid)["status"] == "IPTAL", "kuyrukta bekleyen oturum iptal edilebilmeli"
    assert "iptal edildi" in ortam.son_mesaj()["text"]
    # İptalden sonra yeni bir MANUEL oturum başlatılabilir (terminal durum).
    ikinci_kaynak = tmp_path / "ikinci.mp4"
    ikinci_kaynak.write_bytes(b"ikinci-kaynak")
    yeni = ControlledPipeline(store).create_session(
        CHAT_ID, ikinci_kaynak, sure_saniye=30,
        production_notes="", content_tone="dengeli", reserve_bytes=0,
    )
    assert yeni["session_id"] != sid


def test_kontrollu_iptal_calisiyor_oturumu_ve_aktif_gorevi_korur(
    monkeypatch, tmp_path, ortam,
):
    """İptal genişlemesi yarım dosya riski yaratmaz: çalışan aşama korunur."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    manifest = store.read(sid)
    store.transition(sid, manifest["revision"], "B_CALISIYOR")
    # Gerçekten çalışan aşama: oturumun aktif görevi var. PR #55/F1 sonrası
    # görevsiz (askıda kalmış) B_CALISIYOR iptal edilebilir; aktif görevli
    # aşama yine korunur.
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=4609)
    assert ortam.kuyrukta_bekleyen(), "test kurgusu: oturumun aktif görevi olmalı"
    _gonder_geri_ac(monkeypatch, ortam)
    vds_bot._controlled_cancel(CHAT_ID)
    assert store.read(sid)["status"] == "B_CALISIYOR", "çalışan aşama iptal edilmemeli"
    assert "iptal etmedim" in ortam.son_mesaj()["text"]


def test_kontrollu_iptal_kuyrukta_aktif_gorev_varsa_reddedilir(
    monkeypatch, tmp_path, ortam,
):
    """*_KUYRUKTA iptal edilebilir; ama oturumun GERÇEK görevi varsa durur."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=4602)
    assert ortam.kuyrukta_bekleyen(), "test kurgusu: oturumun kuyrukta görevi olmalı"
    _gonder_geri_ac(monkeypatch, ortam)
    vds_bot._controlled_cancel(CHAT_ID)
    assert store.read(sid)["status"] == "B_KUYRUKTA"
    assert "kuyrukta veya çalışan bir işlem var" in ortam.son_mesaj()["text"]


def test_kapasite_logu_ulasilamayan_iptal_yolunu_vaat_etmez(
    monkeypatch, tmp_path, ortam,
):
    """PR #55/F1: görevi bırakılmış B_CALISIYOR oturumu askıda kalmaz;
    /kontrollu_iptal onu kurtarıp kapatabilir ve log bunu doğru söyler."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    manifest = store.read(sid)
    store.transition(sid, manifest["revision"], "B_CALISIYOR")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id=4603)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    ikaz = [m for m in ortam.kayit["log"] if "ulaşmadı" in m]
    assert ikaz, "bildirim düşerse görünür log yazılmalı"
    log_metni = " ".join(ortam.kayit["log"])
    assert "/kontrollu_iptal ile askıda kalan oturumu kurtarıp kapatabilir" in log_metni, \
        "log, gerçekten çalışabilen iptal yolunu doğru belirtmeli"

    # Log'un dediği yol gerçekten çalışmalı: aktif görev kalmadığı için
    # askıda kalan oturum iptal edilir.
    _gonder_geri_ac(monkeypatch, ortam)
    vds_bot._controlled_cancel(CHAT_ID)
    assert store.read(sid)["status"] == "IPTAL"


# --- B-04 (MANUEL): teslim edilmiş aşama kapasite engeline takılmaz ---------

def test_teslim_edilmis_manuel_e_gorevi_yeniden_calismaz_ve_tamamlanir(
    monkeypatch, tmp_path, ortam,
):
    """Teslim edilmiş MANUEL E görevi ne yeniden üretir ne terminal hata alır."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="E")
    manifest = store.read(sid)
    manifest = store.transition(sid, manifest["revision"], "E_CALISIYOR")
    manifest = store.transition(sid, manifest["revision"], "TESLIM_HAZIR")
    store.transition(sid, manifest["revision"], "GONDERILIYOR")

    # Görev kapanmadan önce teslimat defteri videoyu "delivered" işaretlemiş.
    ledger = DeliveryLedger(ortam.scheduler.root, f"controlled_{sid}_E")
    ledger.initialize_assets({"controlled_final_video": "pending"})
    ledger.begin("controlled_final_video", 0, 1, lease_valid=lambda: True)
    ledger.finish("controlled_final_video", 0, "delivered", message_id=11)

    task_id = vds_bot._enqueue_manual_task(CHAT_ID, sid, "E", "render_delivery", update_id=4701)
    # Teslimat manifesti de aynı (gerçek) depoya yazılsın.
    monkeypatch.setattr("core.session_manifest.SessionManifestStore", lambda *a, **k: store)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    assert ortam.kayit["worker"] == [], "teslim edilmiş video yeniden üretilmemeli"
    assert ortam.kapasite_mesajlari() == [], "yanlış terminal kapasite hatası olmamalı"
    assert ortam.scheduler.get(task_id)["state"] == "completed"
    assert store.read(sid)["status"] == "TESLIM_EDILDI", "teslim edilmiş oturum kapanmalı"


def test_manuel_gorev_teslim_edilmemisse_kapasite_engeli_uygulanir(
    monkeypatch, tmp_path, ortam,
):
    """Idempotency yalnız görevin KENDİ çıktısı teslim edilmişse devreye girer."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="E")
    # Başka bir aşamanın metni teslim edilmiş; video değil.
    ledger = DeliveryLedger(ortam.scheduler.root, f"controlled_{sid}_E")
    ledger.initialize_assets({"controlled_stage_C": "pending", "controlled_final_video": "pending"})
    ledger.begin("controlled_stage_C", 0, 1, lease_valid=lambda: True)
    ledger.finish("controlled_stage_C", 0, "delivered", message_id=12)

    task_id = vds_bot._enqueue_manual_task(CHAT_ID, sid, "E", "render_delivery", update_id=4702)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    assert ortam.kayit["worker"] == []
    assert ortam.scheduler.get(task_id)["state"] == "failed"
    assert ortam.scheduler.get(task_id)["last_error"] == "capacity_reserve_blocked"
    assert ortam.kapasite_mesajlari(), "teslim edilmemiş iş için engel mesajı gitmeli"
    assert store.read(sid)["status"] == "E_KUYRUKTA"


def test_kapasite_mesaji_ulasilamayan_iptal_yolunu_kullaniciya_vaat_etmez(
    monkeypatch, tmp_path, ortam,
):
    """Devam düğmesi de iptal de yoksa mesaj yalnız korunan kayıtları söyler."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="E")
    manifest = store.read(sid)
    manifest = store.transition(sid, manifest["revision"], "E_CALISIYOR")
    store.transition(sid, manifest["revision"], "TESLIM_HAZIR")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "E", "render_delivery", update_id=4801)
    _kapasite(monkeypatch, yeterli=False)
    ortam.gorev_calistir()

    mesaj = ortam.kapasite_mesajlari()[-1]["text"]
    assert "/kontrollu_iptal" not in mesaj, "TESLIM_HAZIR'da iptal komutu çalışmaz"
    assert "devam düğmesi üretilemedi" in mesaj
    assert "kayıtları korunuyor" in mesaj
    assert store.read(sid)["status"] == "TESLIM_HAZIR"


# --- Final denetim düzeltmeleri ---------------------------------------------

def _defter_yaz(task_id, key, status="delivered"):
    ledger = DeliveryLedger(vds_bot.TASK_QUEUE_ROOT, task_id)
    ledger.begin(key, 0, 1, lease_valid=lambda: True)
    ledger.finish(key, 0, status, message_id=1 if status == "delivered" else None)


def test_kismi_e_teslimatinda_eksik_parca_icin_worker_calisir(monkeypatch, tmp_path, ortam):
    """Video gitti, açıklama reddedildi: worker eksik parçayı tamamlamak için çalışmalı."""
    store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="E")
    _defter_yaz(f"controlled_{sid}_E", "controlled_final_video")
    _defter_yaz(f"controlled_{sid}_E", "controlled_caption", "failed_definitive")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "E", "render_delivery", update_id=7001)
    _kapasite(monkeypatch, yeterli=True)
    ortam.gorev_calistir()
    assert len(ortam.kayit["worker"]) == 1


def test_cover_prepare_yalniz_metin_teslimiyle_atlanmaz(monkeypatch, tmp_path, ortam):
    """Aşama C metni teslim edilmiş olsa da kapak görseli gitmediyse worker çalışmalı."""
    _store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="C")
    task_id = vds_bot._enqueue_manual_task(CHAT_ID, sid, "C", "cover_prepare", update_id=7002)
    _defter_yaz(task_id, "controlled_stage_C")
    _kapasite(monkeypatch, yeterli=True)
    ortam.gorev_calistir()
    assert len(ortam.kayit["worker"]) == 1


def test_bekleyen_gorev_varken_eski_resume_dugmesi_ikinci_gorev_acmaz(monkeypatch, tmp_path, ortam):
    _store, _flow, sid = _kontrollu_oturum(ortam.store, tmp_path, hedef="B")
    _buton_bas(ortam, sid, message_id=7003, monkeypatch=monkeypatch)
    _buton_bas(ortam, sid, message_id=7004, monkeypatch=monkeypatch)
    assert len(ortam.kuyrukta_bekleyen()) == 1


def test_root_disi_bos_inode_sifirsa_engellenir(tmp_path):
    """f_favail == 0 iken f_ffree'ye düşülmemeli."""
    stat = SimpleNamespace(f_frsize=4096, f_bsize=4096, f_blocks=10_000_000,
                           f_bavail=9_000_000, f_bfree=9_000_000,
                           f_files=100_000, f_ffree=50_000, f_favail=0)
    durum = disk_guard.kapasite_durumu(tmp_path, olc=lambda _p: stat)
    assert durum.inode_yetersiz
