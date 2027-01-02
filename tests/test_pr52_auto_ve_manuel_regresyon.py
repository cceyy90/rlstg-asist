"""PR #52 — Üretime hazırlık: AUTO/MANUEL, kuyruk, kapasite ve temizlik regresyonu.

PR #51 sonrası main HEAD (5de28a2) üzerinde, PR #51 öncesi davranışla
karşılaştırmalı doğrulama yapar. Üretim kodu DEĞİŞTİRMEZ; gerçek bileşenleri
(ProductionScheduler, TaskPayloadStore, DeliveryLedger, SessionManifestStore,
ControlledPipeline, disk_guard, vds_bot) kullanır. Yalnızca ağ/alt süreç
sınırları (Telegram API ve worker süreci) test ortamında taklit edilir.

Kapsam:
  A) AUTO normal yol: kapasite kapısının ek işi/ek gecikmesi ve worker sözleşmesi
  B) MANUEL A/B/C/E: onay, resume, iptal, tekilleştirme, UTF-16/emoji
  D) Disk/geçici dosya: aktif iş ve teslim edilmemiş çıktı güvenliği
  E) Scheduler/retry/teslimat: lease, AUTOmobile/MANUEL izolasyonu, idempotency
  F) Uzun içerik ve uç durumlar: UTF-16 sınırı, kısmi teslimat, ölçüm hatası
"""
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import disk_guard  # noqa: E402
from core import session_manifest  # noqa: E402
from core.controlled_pipeline import ControlledPipeline  # noqa: E402
from core.production_scheduler import ProductionScheduler  # noqa: E402
from core.session_manifest import SessionManifestStore  # noqa: E402
from telegram import controlled_pipeline_worker, telegram_pipeline_worker, vds_bot  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger, TaskPayloadStore  # noqa: E402

GIB = 1024 ** 3
CHAT_ID = 42


class _Statvfs:
    """Kontrollü os.statvfs sonucu (gerçek disk_guard hesabını besler)."""

    def __init__(self, *, bos_byte=30 * GIB, toplam_byte=40 * GIB,
                 bos_inode=2_400_000, toplam_inode=2_600_000):
        blok = 4096
        self.f_frsize = blok
        self.f_bsize = blok
        self.f_blocks = toplam_byte // blok
        self.f_bfree = bos_byte // blok
        self.f_bavail = bos_byte // blok
        self.f_files = toplam_inode
        self.f_ffree = bos_inode
        self.f_favail = bos_inode


def _kapasite_olc(monkeypatch, kayit, *, yeterli=True):
    """Gerçek kapasite_kontrolu'nu kontrollü statvfs ile besler ve çağrıyı sayar."""
    bilgi = _Statvfs() if yeterli else _Statvfs(bos_byte=1 * GIB)

    def olc(yol):
        kayit["statvfs"].append(str(yol))
        return bilgi

    monkeypatch.setattr(disk_guard.os, "statvfs", olc)


class Ortam(SimpleNamespace):
    """Gerçek kuyruk/manifest/defter bileşenleri + toplanan yan etkiler."""

    def enqueue_auto(self, update_id="52"):
        task_id = f"tg_auto_{CHAT_ID}_{update_id}"
        payload = {"chat_id": CHAT_ID, "update_id": update_id, "type": "text",
                   "text": "PR #52 AUTO regresyon girdisi ✨", "tone": "dengeli",
                   "progress_message_id": 71}
        self.payloads.put(task_id, payload)
        self.scheduler.enqueue(task_id=task_id, session_id=f"tg_{update_id}",
                               chat_id=CHAT_ID, mode="AUTO", stage="PIPELINE")
        return task_id

    def calistir_sonraki(self):
        task = self.scheduler.claim_next("worker-1")
        assert task is not None, "kuyrukta çalıştırılacak görev olmalı"
        vds_bot._scheduled_task_run(task, self.scheduler, self.payloads, "worker-1")
        return task

    def gorev_durumu(self, task_id):
        return self.scheduler._read_unlocked()["tasks"].get(task_id) or {}

    def kuyruk_gorevleri(self):
        return list(self.scheduler._read_unlocked()["tasks"].values())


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
    kayit = {"mesajlar": [], "duzenlemeler": [], "silinen": [], "worker": [],
             "log": [], "statvfs": [], "api": [], "worker_exit": 0}

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", queue_root)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 60)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "_controlled_store", lambda: store)
    monkeypatch.setattr(session_manifest, "SessionManifestStore", lambda *a, **k: store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(vds_bot, "log", lambda msg: kayit["log"].append(str(msg)))
    monkeypatch.setattr(vds_bot, "send", lambda chat, text, **ek: (
        kayit["mesajlar"].append({"chat": chat, "text": text, "ek": ek})
        or {"message_id": 9000 + len(kayit["mesajlar"])}
    ))
    monkeypatch.setattr(vds_bot, "edit", lambda chat, mid, text, keyboard=None: kayit["duzenlemeler"].append(
        {"chat": chat, "message_id": mid, "text": text, "keyboard": keyboard}))
    monkeypatch.setattr(vds_bot, "delete_message",
                        lambda chat, mid: kayit["silinen"].append(mid))
    monkeypatch.setattr(vds_bot, "api", lambda method, params=None, **kw: (
        kayit["api"].append((method, params)) or {"message_id": 1}))

    def sahte_worker(env, **kwargs):
        kayit["worker"].append(dict(env))
        return kayit["worker_exit"]

    monkeypatch.setattr(vds_bot, "_worker_calistir", sahte_worker)
    _kapasite_olc(monkeypatch, kayit, yeterli=True)
    return Ortam(scheduler=scheduler, payloads=payloads, store=store,
                 queue_root=queue_root, kayit=kayit, kok=kok)


def _ledger_teslim_et(ortam, ledger_id, *, production_succeeded=True, asset="final_report"):
    """Worker'ın gerçek teslim defterine başarılı üretim + rapor kaydı yazdığını simüle eder."""
    ledger = DeliveryLedger(ortam.queue_root, ledger_id)
    ledger.initialize_assets({asset: "pending"})
    ledger.begin(asset, 0, 1, lease_valid=lambda: True)
    ledger.finish(asset, 0, "delivered", message_id=123)
    if production_succeeded:
        ledger.set_production_status("succeeded")
    return ledger


def _kontrollu_oturum(ortam, hedef="HIKAYE_BEKLIYOR"):
    """Gerçek ControlledPipeline geçişleriyle onay aşamasında oturum kurar."""
    kok = ortam.kok / "oturum"
    kok.mkdir(parents=True, exist_ok=True)
    source = kok / "source.mp4"
    source.write_bytes(b"source-video")
    flow = ControlledPipeline(ortam.store)
    session = flow.create_session(
        CHAT_ID, source, sure_saniye=60, production_notes="PR #52 notu ✨",
        content_tone="dengeli", reserve_bytes=0,
    )
    sid = session["session_id"]
    session = ortam.store.transition(sid, session["revision"], "A_CALISIYOR")
    session = flow._register_json(sid, "video_state", {"video_identity": {"exact_model": "Test"}})
    session = flow._register_json(sid, "fact_state", {"verified_facts": ["kanıt"]})
    session = flow._register_json(sid, "editorial_state", {"core_story": "hikâye"})
    story = {"editorial_state": {"core_story": "hikâye"}, "context_hashes": {
        name: session["artifacts"][name]["sha256"]
        for name in ("video_state", "fact_state", "editorial_state")
    }}
    session = flow._register_json(sid, "story", story)
    session = ortam.store.transition(sid, session["revision"], "HIKAYE_BEKLIYOR")
    if hedef == "B_KUYRUKTA":
        session = ortam.store.approve_story(sid, session["revision"])
        session = ortam.store.transition(sid, session["revision"], "B_KUYRUKTA")
    return sid


# --- A) AUTO regresyonu ---------------------------------------------------

def test_auto_normal_akista_tek_statvfs_ve_degismemis_worker_sozlesmesi(ortam, monkeypatch):
    """PR #51 kapısı normal AUTO yolunda yalnızca 1 statvfs yapar; worker sözleşmesi aynıdır."""
    task_id = ortam.enqueue_auto()

    def basarili_worker(env, **_kw):
        ortam.kayit["worker"].append(dict(env))
        _ledger_teslim_et(ortam, env["DELIVERY_TASK_ID"])
        return 0

    monkeypatch.setattr(vds_bot, "_worker_calistir", basarili_worker)
    ortam.calistir_sonraki()

    assert len(ortam.kayit["statvfs"]) == 1, "tek aygıtta iş başına tek statvfs beklenir"
    assert len(ortam.kayit["worker"]) == 1, "AUTO üretimi tam bir kez başlatılmalı"
    env = ortam.kayit["worker"][0]
    assert env["DELIVERY_TASK_ID"] == task_id
    assert env["DELIVERY_QUEUE_ROOT"] == str(ortam.queue_root)
    assert env["TMPDIR"].startswith(str(Path(tempfile.gettempdir()) / "rlstg_is_"))
    assert not any(k.startswith("RLSTG_") for k in env), "kapasite kapısı worker ortamına sızmamalı"
    assert ortam.gorev_durumu(task_id)["state"] == "completed"
    with pytest.raises(Exception):
        ortam.payloads.get(task_id), "tamamlanan AUTO payload'ı silinmeli"
    assert ortam.kayit["mesajlar"] == [], "normal yolda kapasite bildirimi gönderilmemeli"
    assert ortam.kayit["silinen"] == [71], "ilerleme mesajı temizlenmeli"


def test_auto_kapasite_engeli_terminal_ve_kuyruk_donmez(ortam, monkeypatch):
    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=False)
    task_id = ortam.enqueue_auto()
    ortam.calistir_sonraki()

    assert ortam.kayit["worker"] == [], "rezerv altında worker/FFmpeg/TTS başlamamalı"
    durum = ortam.gorev_durumu(task_id)
    assert durum["state"] == "failed"
    assert durum["last_error"] == "capacity_reserve_blocked"
    assert len(ortam.kayit["mesajlar"]) == 1
    assert "yeterli kaynak kalmadı" in ortam.kayit["mesajlar"][0]["text"]
    assert ortam.payloads.get(task_id)["text"] == "PR #52 AUTO regresyon girdisi ✨"
    assert ortam.scheduler.claim_next("worker-1") is None, "terminal görev kuyruğa dönmemeli"


def test_auto_teslim_edilmis_gorev_kapasite_dusse_de_yeniden_calistirilmaz(ortam, monkeypatch):
    task_id = ortam.enqueue_auto()
    _ledger_teslim_et(ortam, task_id)
    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=False)
    ortam.calistir_sonraki()

    assert ortam.kayit["worker"] == []
    assert ortam.gorev_durumu(task_id)["state"] == "completed"
    assert ortam.kayit["mesajlar"] == []


def test_auto_basarisiz_uretimde_tek_bildirim_ve_kuyruk_donusu_yok(ortam, monkeypatch):
    task_id = ortam.enqueue_auto()

    def basarisiz_worker(env, **_kw):
        ortam.kayit["worker"].append(dict(env))
        DeliveryLedger(ortam.queue_root, env["DELIVERY_LEDGER_ID"]).set_production_status(
            "failed", error_type="RuntimeError", error="Gemini/TTS test hatası",
        )
        return 1

    monkeypatch.setattr(vds_bot, "_worker_calistir", basarisiz_worker)
    ortam.calistir_sonraki()

    durum = ortam.gorev_durumu(task_id)
    assert durum["state"] == "failed"
    assert "worker_exit_1" in durum["last_error"]
    assert len(ortam.kayit["mesajlar"]) == 1
    assert "Üretim tamamlanamadı" in ortam.kayit["mesajlar"][0]["text"]
    assert ortam.payloads.get(task_id), "başarısız işin payload'ı korunmalı"
    assert ortam.scheduler.claim_next("worker-1") is None


def test_auto_ve_manel_izolasyonu_kapasite_kapisi_sonrasi_korunur(ortam, monkeypatch):
    """AUTO kapasite engeli MANUEL kuyruğunu bozmaz; AUTO önceliği korunur."""
    scheduler = ProductionScheduler(
        root=ortam.kok / "queue_isolated", max_concurrent=2, auto_reserved_slots=1,
        lease_seconds=180.0, max_attempts=3,
    )
    payloads = TaskPayloadStore(ortam.kok / "queue_isolated")
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, payloads, "worker-1"))
    ortam.scheduler, ortam.payloads, ortam.queue_root = scheduler, payloads, ortam.kok / "queue_isolated"

    manual_id = vds_bot._enqueue_manual_task(CHAT_ID, "sess-52", "B", "script_generate", update_id="50")
    auto_id = ortam.enqueue_auto("52")

    ilk = scheduler.claim_next("worker-1")
    assert ilk is not None and ilk["task_id"] == auto_id, "AUTO MANUEL'den önce claim edilmeli"
    assert ortam.gorev_durumu(manual_id)["state"] == "queued"

    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=False)
    vds_bot._scheduled_task_run(ilk, scheduler, payloads, "worker-1")
    assert ortam.gorev_durumu(auto_id)["last_error"] == "capacity_reserve_blocked"
    assert ortam.kayit["worker"] == []
    assert ortam.gorev_durumu(manual_id)["state"] == "queued", "MANUEL kuyruğu AUTO engelinden etkilenmemeli"

    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=True)
    ikinci = scheduler.claim_next("worker-1")
    assert ikinci is not None and ikinci["task_id"] == manual_id
    vds_bot._scheduled_task_run(ikinci, scheduler, payloads, "worker-1")
    assert len(ortam.kayit["worker"]) == 1, "MANUEL aşaması kapasite geri gelince çalışmalı"
    assert ortam.gorev_durumu(manual_id)["state"] == "completed"


# --- B/E) MANUEL A/B/C/E, onay, resume, iptal, idempotency ----------------

@pytest.mark.parametrize("stage,action,ledger_key", [
    ("A", "run", "controlled_stage_A"),
    ("B", "script_generate", "controlled_stage_B"),
    ("C", "audio_qa_cover", "controlled_stage_C"),
    ("E", "render_delivery", "controlled_final_video"),
])
def test_manel_asama_payload_ve_oturum_korunarak_calisir(ortam, monkeypatch, stage, action, ledger_key):
    """Tüm ana MANUEL aşamaları PR #51 kapısından geçerken sözleşmesini korur."""
    sid = f"sess52_{stage}"
    task_id = vds_bot._enqueue_manual_task(
        CHAT_ID, sid, stage, action, note="Türkçe not: fiyatı düzelt 🎯", update_id="52",
    )
    baslangic_payload = ortam.payloads.get(task_id)

    def basarili_worker(env, **_kw):
        ortam.kayit["worker"].append(dict(env))
        ledger_id = env["DELIVERY_LEDGER_ID"]
        _ledger_teslim_et(ortam, ledger_id, asset=ledger_key)
        return 0

    monkeypatch.setattr(vds_bot, "_worker_calistir", basarili_worker)
    ortam.calistir_sonraki()

    assert len(ortam.kayit["statvfs"]) == 1
    assert len(ortam.kayit["worker"]) == 1
    env = ortam.kayit["worker"][0]
    assert env["CONTROLLED_STAGE"] == stage
    assert env["CONTROLLED_ACTION"] == action
    assert env["CONTROLLED_SESSION_ID"] == sid
    assert env["CONTROLLED_NOTE"] == "Türkçe not: fiyatı düzelt 🎯"
    assert env["DELIVERY_LEDGER_ID"] == (f"controlled_{sid}_E" if stage == "E" else task_id)
    assert "rlstg_is_" in env["TMPDIR"], "her aşama izole iş klasöründe çalışmalı"
    assert baslangic_payload["mode"] == "MANUEL"
    assert baslangic_payload["stage"] == stage and baslangic_payload["action"] == action
    assert ortam.gorev_durumu(task_id)["state"] == "completed"


def test_manel_kapasite_engeli_sonrasi_resume_ayni_asamayi_korur(ortam, monkeypatch):
    sid = _kontrollu_oturum(ortam, hedef="B_KUYRUKTA")
    vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id="52")
    onceki = ortam.store.read(sid)
    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=False)
    engellenen = ortam.calistir_sonraki()

    assert engellenen["mode"] == "MANUEL" and engellenen["stage"] == "B"
    assert ortam.gorev_durumu(engellenen["task_id"])["last_error"] == "capacity_reserve_blocked"
    mesaj = ortam.kayit["mesajlar"][-1]
    assert f"ctl:resume:{sid}" in str(mesaj["ek"]), "oturum için gerçek kurtarma düğmesi verilmeli"
    assert "Kontrollü oturum ve önceki onayların korundu" in mesaj["text"]
    assert ortam.store.read(sid)["revision"] == onceki["revision"], "kapasite engeli manifesti değiştirmemeli"
    assert ortam.store.read(sid)["artifacts"] == onceki["artifacts"]

    _kapasite_olc(monkeypatch, ortam.kayit, yeterli=True)
    ortam.kayit["worker"].clear()
    vds_bot._controlled_callback({
        "id": "cb-resume",
        "data": f"ctl:resume:{sid}",
        "message": {"message_id": 88, "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}},
    })
    devam = ortam.calistir_sonraki()
    assert devam["stage"] == "B" and devam["session_id"] == sid
    assert len(ortam.kayit["worker"]) == 1, "kurtarma sonrası aynı aşama yeniden çalışmalı"


def test_manel_iptal_aktif_gorev_varken_ertelenir_sonra_serbest_birakir(ortam):
    sid = _kontrollu_oturum(ortam, hedef="HIKAYE_BEKLIYOR")
    _enqueue = vds_bot._enqueue_manual_task(CHAT_ID, sid, "B", "script_generate", update_id="52")
    ortam.scheduler.claim_next("worker-1")  # running durumunda

    vds_bot._controlled_cancel(CHAT_ID)
    assert "iptali erteledim" in ortam.kayit["mesajlar"][-1]["text"]
    assert ortam.store.read(sid)["status"] != "IPTAL_EDILDI"

    ortam.scheduler.release(_enqueue, "worker-1", ortam.gorev_durumu(_enqueue)["lease_token"],
                            retry=False, error="test_finish")
    vds_bot._controlled_cancel(CHAT_ID)
    assert "iptal edildi" in ortam.kayit["mesajlar"][-1]["text"]


def test_manel_cift_onay_callbacki_tek_gorev_ureti(ortam):
    """Aynı onay callback'i iki kez gelirse ikinci üretim açılmaz (tekrarlı callback)."""
    sid = _kontrollu_oturum(ortam, hedef="HIKAYE_BEKLIYOR")
    token = ortam.store.read(sid)["artifacts"]["story"]["sha256"][:16]
    callback = {
        "id": "cb-story-ok",
        "data": f"ctl:story_ok:{sid}:{token}",
        "message": {"message_id": 77, "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}},
    }
    vds_bot._controlled_callback(callback)
    vds_bot._controlled_callback({**callback, "id": "cb-story-ok-repeat"})

    gorevler = [g for g in ortam.kuyruk_gorevleri() if g.get("session_id") == sid]
    assert len(gorevler) == 1, "çift callback tek B aşaması kuyruğu üretmeli"
    assert gorevler[0]["stage"] == "B"
    payloadlar = [p for tid, p in ortam.payloads.list() if tid == gorevler[0]["task_id"]]
    assert len(payloadlar) == 1 and payloadlar[0]["action"] == "script_generate"


def test_manel_kismi_teslimatta_eksik_parca_icin_worker_calisir(ortam, monkeypatch):
    """E aşamasında video gidip açıklama kesin reddedilirse iş tamamlanmış sayılmaz."""
    sid = "sess52_partial"
    task_id = vds_bot._enqueue_manual_task(CHAT_ID, sid, "E", "render_delivery", update_id="52")
    ledger = DeliveryLedger(ortam.queue_root, f"controlled_{sid}_E")
    ledger.initialize_assets({"controlled_final_video": "pending", "controlled_caption": "pending"})
    ledger.begin("controlled_final_video", 0, 1, lease_valid=lambda: True)
    ledger.finish("controlled_final_video", 0, "delivered", message_id=123)
    ledger.begin("controlled_caption", 0, 1, lease_valid=lambda: True)
    ledger.finish("controlled_caption", 0, "failed_definitive", http_status=413)
    assert ledger.recover()["overall"] == "partial"

    def worker(env, **_kw):
        ortam.kayit["worker"].append(dict(env))
        # Eksik parça tamamlanmadan worker 0 döndürse bile parent görevi kapatmamalı.
        return 0

    monkeypatch.setattr(vds_bot, "_worker_calistir", worker)
    ortam.calistir_sonraki()
    assert len(ortam.kayit["worker"]) == 1
    assert str(ortam.gorev_durumu(task_id).get("last_error") or "").startswith("manual_stage_E_exit")
    assert ortam.payloads.get(task_id), "yarım teslimatta payload korunmalı"


# --- D) Disk ve geçici dosya güvenliği ------------------------------------

def test_gecici_temizlik_aktif_is_ve_teslim_edilmemis_ciktiyi_korur(monkeypatch, tmp_path):
    simdi = time.time()
    eski = simdi - vds_bot.JOB_TIMEOUT_SECONDS * 3
    taze = simdi - 60

    def klasor(ad, yas, dosya=True):
        yol = tmp_path / ad
        yol.mkdir()
        if dosya:
            (yol / "undelivered.mp4").write_bytes(b"output")
        zaman = yas
        os.utime(yol, (zaman, zaman))
        if dosya:
            os.utime(yol / "undelivered.mp4", (zaman, zaman))
        return yol

    aktif = klasor(f"rlstg_is_{os.getpid()}_52_active", taze)
    taze_kapak = klasor("rlstg-approved-cover-fresh", taze)
    eski_kapak = klasor("rlstg-approved-cover-stale", eski)
    yabanci = klasor("baska-uygulama-gecici", eski)

    monkeypatch.setattr(vds_bot, "tempfile", SimpleNamespace(
        gettempdir=lambda: str(tmp_path),
    ))
    monkeypatch.setattr(vds_bot, "_eski_kalici_gorevleri_temizle", lambda _log: None)
    silinen = vds_bot._eski_onayli_kapak_klasorlerini_temizle(simdi=simdi)

    assert silinen == ["rlstg-approved-cover-stale"]
    assert not eski_kapak.exists()
    assert aktif.exists() and (aktif / "undelivered.mp4").exists(), "aktif iş/çıktı silinmemeli"
    assert taze_kapak.exists(), "taze kapak klasörü silinmemeli"
    assert yabanci.exists(), "başka uygulamaların dosyalarına dokunulmamalı"


def test_kapasite_olcum_hatasi_fail_open_ve_tek_sefer_olcum(ortam, monkeypatch):
    """statvfs hatası üretimi engellemez; başarılı ölçüm aygıt başına tektir."""
    monkeypatch.setattr(disk_guard.os, "statvfs", lambda _yol: (_ for _ in ()).throw(OSError(5, "EIO")))
    assert vds_bot._kapasite_engeli() is None, "ölçüm hatası fail-open olmalı"

    çağrılar = []

    def olc(yol):
        çağrılar.append(yol)
        return _Statvfs()

    monkeypatch.setattr(disk_guard.os, "statvfs", olc)
    assert vds_bot._kapasite_engeli() is None
    assert len(çağrılar) == 1, "aynı aygıttaki /tmp ve data tek kez ölçülmeli"


# --- F) Uzun içerik, emoji ve Türkçe karakter sınırları --------------------

def test_utf16_emoji_ve_turkce_uzun_metin_parcalari_siniri_asmaz():
    """Emoji (2 UTF-16 birim) + Türkçe içerik kayıpsız ve sınır içinde bölünür."""
    metin = ("🎬✨🇹🇷 Çin'de 119.900 Yuan'a satılan araç — fıyat normal değil! "
             "Açıklama: ışığında, şık, güvenli.\n") * 120
    assert len(metin.encode("utf-16-le")) // 2 > 11_000

    for parcala, sinir in ((controlled_pipeline_worker._controlled_text_chunks, 3500),
                          (telegram_pipeline_worker._telegram_text_chunks, 4096)):
        parcalar = parcala(metin, limit=sinir)
        assert len(parcalar) > 2
        assert all(0 < len(p.encode("utf-16-le")) // 2 <= sinir for p in parcalar)
        assert "".join(parcalar) == metin, "parçalama kayıpsız olmalı"
        assert all(not p.startswith("\ud800") for p in parcalar)


def test_uzun_caption_ve_rapor_utf16_sinirinda_kalir():
    metin = "\n".join(
        f"📌 {i}. Bölüm: Türkçe karakterler ğşıöçü ve emoji 🎥🔥✨ — uzun açıklama satırı"
        for i in range(1, 160)
    )
    parcalar = telegram_pipeline_worker._telegram_report_parts(metin)
    assert len(parcalar) > 1
    for baslik, govde in parcalar:
        assert 0 < len((baslik + govde).encode("utf-16-le")) // 2 <= 4096
    assert "".join(govde for _baslik, govde in parcalar) == metin
