"""PR #56 / P1-3 — MANUEL aşaması çalışırken AUTO'nun beklemesi.

Kök neden: tek ``isci()`` döngüsü + ``max_concurrent=1``. MANUEL bir görev
çalışmaya başladıktan sonra ikinci bir görev (AUTO dâhil) başlayamıyordu; AUTO
önceliği yalnız SIRADAKİ görev seçilirken uygulanıyordu.

Çözüm (en küçük müdahale):
  * Scheduler'a ``require_mode`` eklendi: bir slot yalnız kendi modunun işini
    talep eder (varsayılan ``None`` = eski davranış, mevcut çağıranlar değişmez).
  * İki ayrı slot: 1 AUTO (rezerve) + 1 MANUEL; ``max_concurrent=2``,
    ``auto_reserved_slots=1``. AUTO'yu talep eden TEK döngü olduğu için aynı
    anda en fazla bir AUTO üretimi çalışır.
  * MANUEL alt süreci düşük CPU önceliğiyle (nice) çalışır ve yalnız yeterli
    boş RAM varsa başlatılır → AUTO'ya kaynak baskısı yapılmaz.

AUTO'nun süre/kalite parametreleri (TTS, QA, FFmpeg, render, prompt) DEĞİŞMEDİ.
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.production_scheduler import ProductionScheduler  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import TaskPayloadStore  # noqa: E402

CHAT_ID = 42


class _StopWake:
    """SCHEDULER_WAKE yerine geçen, N bekleyişten sonra döngüyü kapatan sahte.

    Gerçek ``isci()`` döngüsü sonsuzdur; testte iş parçacığını deterministik
    biçimde sonlandırmak için kullanılır (SystemExit döngüden çıkar).
    """

    def __init__(self, kalan=1):
        self.kalan = kalan
        self.set_cagrisi = 0
        self.clear_cagrisi = 0

    def set(self):
        self.set_cagrisi += 1

    def clear(self):
        self.clear_cagrisi += 1

    def wait(self, timeout=None):
        if self.kalan <= 0:
            raise SystemExit
        self.kalan -= 1
        time.sleep(min(0.05, timeout if timeout is not None else 0.05))
        return False


def _scheduler(tmp_path, clock=None):
    return ProductionScheduler(
        tmp_path / "queue", max_concurrent=2, auto_reserved_slots=1, clock=clock,
    )


def _enqueue(scheduler, task_id, mode, *, stage=None, chat=CHAT_ID):
    scheduler.enqueue(
        task_id=task_id, session_id=f"session-{task_id}", chat_id=chat,
        mode=mode, stage=stage or ("PIPELINE" if mode == "AUTO" else "A"),
    )


# --------------------------------------------------------------------------
# Scheduler sözleşmesi: moda göre talep
# --------------------------------------------------------------------------
def test_manuel_calisirken_auto_slotu_beklemeden_talep_edebilir(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "man1", "MANUEL")
    manuel = scheduler.claim_next("manuel-slot", require_mode="MANUEL")
    assert manuel and manuel["mode"] == "MANUEL"

    _enqueue(scheduler, "auto1", "AUTO")
    auto = scheduler.claim_next("auto-slot", require_mode="AUTO")
    assert auto and auto["mode"] == "AUTO"

    durum = scheduler.snapshot()
    assert durum["running_manual"] == 1
    assert durum["running_auto"] == 1


def test_manuel_slotu_auto_gorevini_alamaz(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "auto1", "AUTO")
    assert scheduler.claim_next("manuel-slot", require_mode="MANUEL") is None
    auto = scheduler.claim_next("auto-slot", require_mode="AUTO")
    assert auto["task_id"] == "auto1"


def test_auto_slotu_manuel_gorevini_alamaz(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "man1", "MANUEL")
    assert scheduler.claim_next("auto-slot", require_mode="AUTO") is None
    assert scheduler.claim_next("manuel-slot", require_mode="MANUEL")["task_id"] == "man1"


def test_ikinci_bir_manuel_ayni_anda_baslamaz(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "man1", "MANUEL")
    _enqueue(scheduler, "man2", "MANUEL")
    assert scheduler.claim_next("manuel-slot-a", require_mode="MANUEL")["task_id"] == "man1"
    assert scheduler.claim_next("manuel-slot-b", require_mode="MANUEL") is None
    assert scheduler.snapshot()["running_manual"] == 1


def test_kapasite_doldugunda_yeni_talep_yok(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "man1", "MANUEL")
    _enqueue(scheduler, "auto1", "AUTO")
    _enqueue(scheduler, "auto2", "AUTO")
    assert scheduler.claim_next("manuel-slot", require_mode="MANUEL")
    assert scheduler.claim_next("auto-slot", require_mode="AUTO")
    # İki slot da dolu: ne AUTO ne MANUEL yeni iş alamaz.
    assert scheduler.claim_next("auto-slot-2", require_mode="AUTO") is None
    assert scheduler.claim_next("manuel-slot-2", require_mode="MANUEL") is None


def test_gecersiz_require_mode_reddedilir(tmp_path):
    scheduler = _scheduler(tmp_path)
    with pytest.raises(ValueError):
        scheduler.claim_next("slot", require_mode="SISTEM")


def test_require_mode_none_eski_davranisi_korur(tmp_path):
    scheduler = _scheduler(tmp_path)
    _enqueue(scheduler, "man1", "MANUEL")
    _enqueue(scheduler, "auto1", "AUTO")
    ilk = scheduler.claim_next("genel-slot")
    assert ilk["task_id"] == "auto1"  # AUTO önceliği korunur
    ikinci = scheduler.claim_next("genel-slot-2")
    assert ikinci["task_id"] == "man1"


# --------------------------------------------------------------------------
# Lease / retry / recovery korunur
# --------------------------------------------------------------------------
def test_lease_yenileme_ve_suresi_dolan_gorev_kurtarma_korunur(tmp_path):
    saat = {"now": 1000.0}
    scheduler = _scheduler(tmp_path, clock=lambda: saat["now"])
    _enqueue(scheduler, "auto1", "AUTO")
    task = scheduler.claim_next("auto-slot", require_mode="AUTO")
    scheduler.renew(task["task_id"], "auto-slot", task["lease_token"])
    assert scheduler.lease_is_valid(task["task_id"], "auto-slot", task["lease_token"]) is True

    saat["now"] += 10_000  # lease süresi doldu → yeniden kuyruğa
    scheduler.reap_expired()
    assert scheduler.get("auto1")["state"] == "queued"
    tekrar = scheduler.claim_next("auto-slot", require_mode="AUTO")
    assert tekrar["task_id"] == "auto1" and tekrar["attempts"] == 2


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_worker_coktugunde_release_retry_davranisi_korunur(tmp_path, monkeypatch):
    scheduler, payloads = _slot_ortami(tmp_path, monkeypatch)
    _enqueue(scheduler, "auto-cokme", "AUTO")

    def patlat(*_a, **_k):
        raise RuntimeError("slot çöktü")

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", patlat)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=1))

    isci_thread = threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True)
    isci_thread.start()
    isci_thread.join(timeout=20)
    assert not isci_thread.is_alive()

    kayit = scheduler.get("auto-cokme")
    assert kayit["state"] == "failed"
    assert kayit["last_error"].startswith("worker_error_")


# --------------------------------------------------------------------------
# Gönderilen yapılandırma: ayrılmış AUTO slotu + iki slotlu ana döngü
# --------------------------------------------------------------------------
def test_uretim_yapilandirmasi_auto_slotunu_rezerve_eder(tmp_path, monkeypatch):
    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path / "production_queue")
    monkeypatch.setattr(vds_bot, "_SCHEDULER", None)
    scheduler, _payloads, _worker = vds_bot._scheduler_components()

    assert vds_bot.SCHEDULER_MAX_CONCURRENT == 2
    assert vds_bot.SCHEDULER_AUTO_REZERV_SLOT == 1
    assert scheduler.max_concurrent == 2
    assert scheduler.auto_reserved_slots == 1
    # Slot kimlikleri farklı: lease sahipliği/serbest bırakma karışmaz.
    assert vds_bot._slot_worker_id("AUTO") != vds_bot._slot_worker_id("MANUEL")


def test_main_iki_ayri_slot_dongusu_baslatir(monkeypatch):
    baslatilan = []

    class SahteThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            baslatilan.append({"target": target, "args": tuple(args), "name": name})

        def start(self):
            return None

    def sahte_api(method, params=None, timeout=60):
        if method == "getUpdates":
            raise SystemExit
        return {"message_id": 1}

    monkeypatch.setattr(vds_bot.threading, "Thread", SahteThread)
    monkeypatch.setattr(vds_bot, "_token", lambda: "test-token")
    monkeypatch.setattr(vds_bot, "DATA_DIR", Path("/tmp/rlstg-pr56-test"))
    monkeypatch.setattr(vds_bot, "_eski_is_klasorlerini_temizle", lambda *_a, **_k: [])
    monkeypatch.setattr(vds_bot, "_eski_orijinal_videolari_temizle", lambda *_a, **_k: [])
    monkeypatch.setattr(vds_bot, "_eski_final_artefaktlarini_temizle", lambda *_a, **_k: [])
    monkeypatch.setattr(vds_bot, "_allowlist_baslangic_kontrolu", lambda: False)
    monkeypatch.setattr(vds_bot, "api", sahte_api)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (None, None, "w"))
    monkeypatch.setattr(vds_bot, "_recover_durable_payloads", lambda: None)
    monkeypatch.setattr(vds_bot, "_bekleyen_girdileri_kurtar", lambda: 0)
    monkeypatch.setattr(vds_bot, "_notify_exhausted_tasks", lambda: None)
    monkeypatch.setattr(vds_bot, "_eski_kalici_gorevleri_temizle", lambda *_a, **_k: 0)

    with pytest.raises(SystemExit):
        vds_bot.main()

    slotlar = [t for t in baslatilan if t["target"] is vds_bot.isci]
    assert sorted(t["args"][0] for t in slotlar) == ["AUTO", "MANUEL"]
    assert {t["name"] for t in slotlar} == {"isci-auto", "isci-manuel"}


# --------------------------------------------------------------------------
# Gerçek slot döngüleri: MANUEL çalışırken AUTO başlar, AUTO tek kalır
# --------------------------------------------------------------------------
def _slot_ortami(tmp_path, monkeypatch):
    scheduler = _scheduler(tmp_path)
    payloads = TaskPayloadStore(tmp_path / "queue")
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", threading.Event())
    monkeypatch.setattr(vds_bot, "_notify_exhausted_tasks", lambda: None)
    return scheduler, payloads


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_gercek_slotlar_manuel_calisirken_auto_beklemeden_baslar(tmp_path, monkeypatch):
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    _enqueue(scheduler, "man1", "MANUEL")
    _enqueue(scheduler, "auto1", "AUTO")

    manuel_basladi = threading.Event()
    auto_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_args, **_kwargs):
        if task["mode"] == "MANUEL":
            manuel_basladi.set()
        else:
            auto_basladi.set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()
    threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True).start()

    assert manuel_basladi.wait(10), "MANUEL slotu başlamadı"
    assert auto_basladi.wait(10), "AUTO, MANUEL biterken bekletildi (P1-3 regresyonu)"
    durum = scheduler.snapshot()
    assert durum["running_manual"] == 1 and durum["running_auto"] == 1
    birak.set()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_gercek_auto_slotu_ayni_anda_tek_uretim_calistirir(tmp_path, monkeypatch):
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    _enqueue(scheduler, "auto1", "AUTO")
    _enqueue(scheduler, "auto2", "AUTO")

    baslayanlar = []
    ilk_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_args, **_kwargs):
        baslayanlar.append(task["task_id"])
        ilk_basladi.set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()

    assert ilk_basladi.wait(10)
    time.sleep(0.5)  # ikinci AUTO'nun başlaması için fırsat penceresi
    assert scheduler.snapshot()["running_auto"] == 1
    assert baslayanlar == ["auto1"]
    birak.set()


# --------------------------------------------------------------------------
# MANUEL kaynak koruması: nice + RAM kapısı
# --------------------------------------------------------------------------
def test_nice_sarmalayici_gercekten_oncelik_dusurur():
    ic_komut = [sys.executable, "-c", "import os; print(os.nice(0))"]
    sarili = vds_bot._nice_sarmalayici(ic_komut, 5)
    assert sarili[:3] == [sys.executable, "-c", vds_bot._NICE_BASLATICI]

    sonuc = subprocess.run(sarili, capture_output=True, text=True, timeout=60)
    assert sonuc.returncode == 0, sonuc.stderr
    assert int(sonuc.stdout.strip()) == 5


def test_nice_sifirsa_komut_degismez():
    komut = [sys.executable, "-m", "telegram.controlled_pipeline_worker"]
    assert vds_bot._nice_sarmalayici(komut, 0) == komut
    assert vds_bot._nice_sarmalayici(komut, None) == komut


def test_manuel_slotu_ram_kapisi(monkeypatch):
    monkeypatch.setattr(vds_bot, "MANUEL_MIN_BOS_RAM_MB", 1024)
    monkeypatch.setattr(vds_bot, "_bos_ram_bayt", lambda: 100 * 1024 * 1024)
    monkeypatch.setattr(vds_bot, "_MANUEL_RAM_UYARISI_VERILDI", threading.Event())
    assert vds_bot._manuel_baslatma_uygun() == (False, "ram")

    monkeypatch.setattr(vds_bot, "_bos_ram_bayt", lambda: 8 * 1024 * 1024 * 1024)
    assert vds_bot._manuel_baslatma_uygun() == (True, "")

    # Ölçülemiyorsa üretim sebepsiz engellenmez (fail-open).
    monkeypatch.setattr(vds_bot, "_bos_ram_bayt", lambda: None)
    assert vds_bot._manuel_baslatma_uygun() == (True, "")

    monkeypatch.setattr(vds_bot, "MANUEL_MIN_BOS_RAM_MB", 0)
    monkeypatch.setattr(vds_bot, "_bos_ram_bayt", lambda: 1)
    assert vds_bot._manuel_baslatma_uygun() == (True, "")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_manuel_slotu_ram_yetersizken_auto_kuyruguna_dokunmaz(tmp_path, monkeypatch):
    """RAM kapısı yalnız MANUEL slotunu bekletir; AUTO iş almaya devam eder."""
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    monkeypatch.setattr(vds_bot, "MANUEL_MIN_BOS_RAM_MB", 4096)
    monkeypatch.setattr(vds_bot, "_bos_ram_bayt", lambda: 128 * 1024 * 1024)
    monkeypatch.setattr(vds_bot, "_MANUEL_RAM_UYARISI_VERILDI", threading.Event())
    _enqueue(scheduler, "man1", "MANUEL")

    manuel_thread = threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=3))
    manuel_thread.start()
    manuel_thread.join(timeout=20)
    assert not manuel_thread.is_alive()
    # MANUEL aşaması hiç başlamadı; görev kuyrukta ve kaynak tüketmiyor.
    assert scheduler.get("man1")["state"] == "queued"

    auto_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_a, **_k):
        auto_basladi.set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=10))
    _enqueue(scheduler, "auto1", "AUTO")
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()

    assert auto_basladi.wait(10), "RAM kapısı AUTO üretimini etkilememeli"
    assert scheduler.snapshot()["running_auto"] == 1
    birak.set()




# --------------------------------------------------------------------------
# Ağır render koruması: MANUEL Stage E ile AUTO asla çakışmaz
# --------------------------------------------------------------------------
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_manuel_stage_e_calisirken_auto_render_baslamaz(tmp_path, monkeypatch):
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_KILIDI", threading.Lock())
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_PARALELLIK", False)
    _enqueue(scheduler, "manE", "MANUEL", stage="E")

    manuel_basladi = threading.Event()
    auto_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_a, **_k):
        if task["mode"] == "MANUEL":
            manuel_basladi.set()
        else:
            auto_basladi.set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True).start()
    assert manuel_basladi.wait(10)

    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=100))
    _enqueue(scheduler, "auto1", "AUTO")
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()

    # MANUEL render sürerken AUTO ağır render'a girmez: AUTO'nun hızı korunur.
    assert not auto_basladi.wait(1.0)
    assert scheduler.get("auto1")["state"] == "queued"

    # MANUEL render bitince AUTO beklemeden başlar.
    birak.set()
    assert auto_basladi.wait(10)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_auto_render_surerken_hafif_manuel_asamasi_paralel_calisir(tmp_path, monkeypatch):
    """Asıl P1-3 kazancı: MANUEL'in hafif (A/B/C) aşaması AUTO'yu beklemez."""
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_KILIDI", threading.Lock())
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_PARALELLIK", False)
    _enqueue(scheduler, "auto1", "AUTO")

    auto_basladi = threading.Event()
    manuel_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_a, **_k):
        (auto_basladi if task["mode"] == "AUTO" else manuel_basladi).set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()
    assert auto_basladi.wait(10)

    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=100))
    _enqueue(scheduler, "manA", "MANUEL", stage="A")
    threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True).start()

    assert manuel_basladi.wait(10), "hafif MANUEL aşaması AUTO'yu bekledi"
    durum = scheduler.snapshot()
    assert durum["running_auto"] == 1 and durum["running_manual"] == 1
    birak.set()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_auto_render_surerken_manuel_stage_e_bekler(tmp_path, monkeypatch):
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_KILIDI", threading.Lock())
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_PARALELLIK", False)
    _enqueue(scheduler, "auto1", "AUTO")

    auto_basladi = threading.Event()
    manuel_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_a, **_k):
        (auto_basladi if task["mode"] == "AUTO" else manuel_basladi).set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()
    assert auto_basladi.wait(10)

    _enqueue(scheduler, "manE", "MANUEL", stage="E")
    threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True).start()
    time.sleep(0.5)
    assert scheduler.get("manE")["state"] == "queued"
    assert not manuel_basladi.is_set()

    birak.set()
    assert manuel_basladi.wait(10)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_agir_render_paralelligi_bilincli_olarak_acilabilir(tmp_path, monkeypatch):
    scheduler, _payloads = _slot_ortami(tmp_path, monkeypatch)
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_KILIDI", threading.Lock())
    monkeypatch.setattr(vds_bot, "AGIR_RENDER_PARALELLIK", True)
    _enqueue(scheduler, "manE", "MANUEL", stage="E")
    _enqueue(scheduler, "auto1", "AUTO")

    manuel_basladi = threading.Event()
    auto_basladi = threading.Event()
    birak = threading.Event()

    def sahte_run(task, *_a, **_k):
        (manuel_basladi if task["mode"] == "MANUEL" else auto_basladi).set()
        birak.wait(20)
        raise SystemExit

    monkeypatch.setattr(vds_bot, "_scheduled_task_run", sahte_run)
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", _StopWake(kalan=100))
    threading.Thread(target=vds_bot.isci, args=("MANUEL",), daemon=True).start()
    threading.Thread(target=vds_bot.isci, args=("AUTO",), daemon=True).start()

    assert manuel_basladi.wait(10) and auto_basladi.wait(10)
    birak.set()


# --------------------------------------------------------------------------
# Ölçüm: kuyruk talep maliyeti (regresyon koruması)
# --------------------------------------------------------------------------
def test_kuyruk_talep_maliyeti_olculur(tmp_path):
    scheduler = _scheduler(tmp_path)
    basladi = time.monotonic()
    for i in range(100):
        task_id = f"auto-olcum-{i}"
        _enqueue(scheduler, task_id, "AUTO")
        task = scheduler.claim_next("auto-slot", require_mode="AUTO")
        scheduler.complete(task_id, "auto-slot", task["lease_token"])
    gecen = time.monotonic() - basladi
    print(f"100 claim+enqueue+complete: {gecen * 1000:.0f} ms")
    assert gecen < 30.0
