"""PR #56 / P1-1 — Seçim bekleyen girdinin yeniden başlatmaya dayanıklılığı.

Kök neden: video/metin ``PENDING`` sözlüğünde yalnız BELLEKTE tutuluyordu;
içerik türü seçilmeden bot yeniden başlarsa girdi ve ona bağlı inline buton
kullanılamaz hâle geliyordu (``main()`` ayrıca ``drop_pending_updates=True``
ile Telegram tarafındaki update'leri de atıyor).

Çözüm: girdi, seçim butonu SUNULMADAN önce ``data/pending_inputs`` altına
atomik olarak yazılır; yeniden başlatmada geri yüklenir. Kuyruğa alma başarılı
olduktan sonra silinir; aradaki kesintide aynı görev kimliği kullanıldığı için
çift görev oluşmaz.

Testler gerçek `ProductionScheduler`/`TaskPayloadStore`/`PendingInputStore`
bileşenlerini kullanır; yalnız Telegram HTTP yüzeyi taklit edilir.
"""
import time

import pytest

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.production_scheduler import ProductionScheduler  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import PendingInputStore, TaskPayloadStore  # noqa: E402

CHAT_ID = 42


class Ortam:
    """İzole kuyruk + Telegram yüzeyi; PENDING testin kendi sözlüğüdür."""

    def __init__(self, tmp_path, monkeypatch):
        kok = tmp_path / "queue"
        self.scheduler = ProductionScheduler(kok, max_concurrent=2, auto_reserved_slots=1)
        self.payloads = TaskPayloadStore(kok)
        self.pending = {}
        self.sent = []
        self.api_calls = []
        self.edits = []
        monkeypatch.setattr(vds_bot, "_scheduler_components",
                            lambda: (self.scheduler, self.payloads, "worker-1"))
        monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
        monkeypatch.setattr(vds_bot, "PENDING", self.pending)
        monkeypatch.setattr(vds_bot, "send", self._send)
        monkeypatch.setattr(vds_bot, "api", self._api)
        monkeypatch.setattr(vds_bot, "edit", self._edit)

    def _send(self, chat, text, **extra):
        self.sent.append({"chat": chat, "text": str(text), "extra": extra})
        return {"message_id": 5000 + len(self.sent)}

    def _api(self, method, params=None, timeout=60):
        self.api_calls.append((method, dict(params or {})))
        return {"message_id": 6000 + len(self.api_calls)}

    def _edit(self, chat, message_id, text, keyboard=None):
        self.edits.append({"chat": chat, "message_id": message_id, "text": str(text)})

    # --- Telegram update üreticileri ------------------------------------
    def video_gonder(self, update_id, *, note="Kia EV3 incelemesi"):
        vds_bot.mesaj_isle({
            "update_id": update_id,
            "message": {
                "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID},
                "video": {"file_id": f"FILE-{update_id}", "file_size": 1_000_000},
                "caption": note,
            },
        })

    def metin_gonder(self, update_id, *, text="Elektrikli araç pazarı"):
        vds_bot.mesaj_isle({
            "update_id": update_id,
            "message": {"chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}, "text": text},
        })

    def sec(self, update_id, *, data=None, callback_id="cb-1", chat=CHAT_ID):
        vds_bot.buton_isle({
            "id": callback_id, "from": {"id": chat},
            "data": data or f"mode:dengeli:{update_id}",
            "message": {"message_id": 700, "chat": {"id": chat, "type": "private"}},
        })

    def yeniden_baslat(self):
        """Belleği kaybettirip kalıcı kayıttan kurtarmayı çalıştırır."""
        self.pending.clear()
        return vds_bot._bekleyen_girdileri_kurtar()

    def gorevler(self):
        return self.scheduler.tasks_with_state("queued") + self.scheduler.tasks_with_state("running")

    def son_cevap(self):
        for method, params in reversed(self.api_calls):
            if method == "answerCallbackQuery":
                return str((params or {}).get("text") or "")
        return ""


@pytest.fixture()
def ortam(tmp_path, monkeypatch):
    return Ortam(tmp_path, monkeypatch)


def _depo():
    return PendingInputStore(vds_bot.PENDING_INPUT_ROOT)


# --------------------------------------------------------------------------
# Girdi alındı, seçim yapılmadı, bot yeniden başladı
# --------------------------------------------------------------------------
def test_video_girdisi_secim_butonu_sunulmadan_kalici_kaydedilir(ortam):
    ortam.video_gonder(101)

    kayit = _depo().get("101")
    assert kayit["type"] == "video"
    assert kayit["file_id"] == "FILE-101"
    assert kayit["chat_id"] == CHAT_ID
    assert kayit["note"] == "Kia EV3 incelemesi"
    assert "101" in ortam.pending
    # Buton, kayıt yazıldıktan SONRA sunulur.
    assert "İçerik türünü seç" in ortam.sent[-1]["text"]
    assert ortam.sent[-1]["extra"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "mode:eglence:101"


def test_video_girdisi_yeniden_baslatmada_bulunur_ve_secim_tek_gorev_uretir(ortam):
    ortam.video_gonder(102)
    assert ortam.yeniden_baslat() == 1

    assert "102" in ortam.pending
    assert ortam.pending["102"]["file_id"] == "FILE-102"

    # Eski (yeniden başlatma öncesi) seçim butonu çalışır.
    ortam.sec(102)
    gorevler = ortam.gorevler()
    assert len(gorevler) == 1
    assert gorevler[0]["task_id"] == f"tg_auto_{CHAT_ID}_102"
    assert ortam.payloads.get(gorevler[0]["task_id"])["file_id"] == "FILE-102"
    # Kuyruk kabulünden sonra hem bellek hem kalıcı kayıt temizlenir.
    assert "102" not in ortam.pending
    with pytest.raises(FileNotFoundError):
        _depo().get("102")


def test_metin_girdisi_yeniden_baslatmada_bulunur_ve_manuel_secim_calisir(ortam):
    ortam.metin_gonder(103, text="Elektrikli araç pazarı analizi")
    assert ortam.yeniden_baslat() == 1

    ortam.sec(103, data="manual:dengeli:103")
    gorevler = ortam.gorevler()
    assert len(gorevler) == 1
    assert gorevler[0]["mode"] == "MANUEL"
    assert gorevler[0]["stage"] == "A"
    payload = ortam.payloads.get(gorevler[0]["task_id"])
    assert payload["text"] == "Elektrikli araç pazarı analizi"
    assert "103" not in ortam.pending


def test_restart_sonrasi_ayni_girdi_iki_kez_kuyruga_alinmaz(ortam):
    ortam.video_gonder(104)
    ortam.yeniden_baslat()
    ortam.sec(104, callback_id="cb-first")
    ortam.sec(104, callback_id="cb-second")

    assert len(ortam.gorevler()) == 1
    assert ortam.son_cevap() == "Bu girdi artık yok; tekrar gönder."


def test_kuyruk_ile_silme_arasindaki_kesinti_cift_gorev_uretmez(ortam):
    """enqueue başarılı, PENDING silinemeden çökme: kurtarma kaydı düşürür."""
    ortam.video_gonder(105)
    task_id = f"tg_auto_{CHAT_ID}_105"
    ortam.payloads.put(task_id, {
        "type": "video", "file_id": "FILE-105", "filename": "telegram_105.mp4",
        "file_size": 1_000_000, "note": "", "chat_id": CHAT_ID,
        "update_id": "105", "tone": "dengeli", "mode": "AUTO", "stage": "PIPELINE",
    })
    ortam.scheduler.enqueue(task_id=task_id, session_id="tg_105", chat_id=CHAT_ID,
                            mode="AUTO", stage="PIPELINE")

    assert ortam.yeniden_baslat() == 0
    assert "105" not in ortam.pending
    with pytest.raises(FileNotFoundError):
        _depo().get("105")
    assert len(ortam.gorevler()) == 1  # çift kayıt yok


def test_eski_callback_yeni_girdiyi_ezmez(ortam):
    ortam.video_gonder(106)
    ortam.metin_gonder(107, text="yeni girdi metni")

    ortam.sec(106, callback_id="cb-old")
    gorevler = ortam.gorevler()
    assert [g["task_id"] for g in gorevler] == [f"tg_auto_{CHAT_ID}_106"]

    # Yeni girdi hâlâ seçim bekliyor ve kendi payload'ıyla kuyruğa girer.
    assert "107" in ortam.pending
    assert _depo().get("107")["text"] == "yeni girdi metni"
    ortam.sec(107, callback_id="cb-new")
    task_ids = sorted(g["task_id"] for g in ortam.gorevler())
    assert task_ids == sorted([f"tg_auto_{CHAT_ID}_106", f"tg_auto_{CHAT_ID}_107"])
    assert ortam.payloads.get(f"tg_auto_{CHAT_ID}_107")["text"] == "yeni girdi metni"


def test_baska_sohbetin_kalici_kaydi_bu_callback_e_verilmez(ortam):
    """Kalıcı kayıt sohbet kimliğiyle eşleşmiyorsa kullanılmaz."""
    _depo().put({
        "type": "text", "text": "başka sohbet", "chat_id": 999,
        "update_id": "108", "created": time.time(),
    })
    vds_bot._bekleyen_girdileri_kurtar()
    ortam.pending.pop("108", None)  # bellek yoluyla değil, doğrudan callback testi

    ortam.sec(108)
    assert ortam.gorevler() == []
    assert ortam.son_cevap() == "Bu girdi artık yok; tekrar gönder."
    # Kayıt sahibine ait olduğu için SİLİNMEZ.
    assert _depo().get("108")["chat_id"] == 999


# --------------------------------------------------------------------------
# TTL temizliği
# --------------------------------------------------------------------------
def test_ttl_temizligi_kalici_kayitlari_da_temizler(ortam):
    eski = time.time() - vds_bot.PENDING_TTL_SECONDS - 60
    _depo().put({"type": "text", "text": "eski", "chat_id": CHAT_ID,
                 "update_id": "109", "created": eski})
    _depo().put({"type": "text", "text": "taze", "chat_id": CHAT_ID,
                 "update_id": "110", "created": time.time()})
    ortam.pending["109"] = {"type": "text", "text": "eski", "chat_id": CHAT_ID,
                            "update_id": "109", "created": eski}

    vds_bot.eski_bekleyenleri_temizle()

    assert "109" not in ortam.pending
    with pytest.raises(FileNotFoundError):
        _depo().get("109")
    assert _depo().get("110")["text"] == "taze"


def test_suresi_dolmus_kayit_butondan_gelince_guvenle_temizlenir(ortam):
    eski = time.time() - vds_bot.PENDING_TTL_SECONDS - 60
    _depo().put({"type": "video", "file_id": "FILE-111", "filename": "a.mp4",
                 "file_size": 1, "note": "", "chat_id": CHAT_ID,
                 "update_id": "111", "created": eski})

    ortam.sec(111)

    assert ortam.gorevler() == []
    assert ortam.son_cevap() == "Bu girdi artık yok; tekrar gönder."
    with pytest.raises(FileNotFoundError):
        _depo().get("111")


# --------------------------------------------------------------------------
# Mevcut kalıcı görev kurtarma akışı bozulmadı
# --------------------------------------------------------------------------
def test_kalicı_payload_kurtarma_akisi_bozulmadi(ortam):
    task_id = f"tg_auto_{CHAT_ID}_112"
    ortam.payloads.put(task_id, {
        "type": "text", "text": "kurtarılacak", "chat_id": CHAT_ID, "update_id": "112",
        "tone": "dengeli", "mode": "AUTO", "stage": "PIPELINE",
    })

    vds_bot._recover_durable_payloads()

    gorevler = ortam.gorevler()
    assert [g["task_id"] for g in gorevler] == [task_id]
    assert gorevler[0]["mode"] == "AUTO"


# --------------------------------------------------------------------------
# Kalıcı yazma BAŞARISIZ: buton gösterilmez, kullanıcı tekrar göndermeye çağrılır
# --------------------------------------------------------------------------
class _BozukDepo:
    """Gerçek depo yerine geçen, yazma sırasında disk hatası veren depo."""

    def __init__(self, hata=None):
        self.hata = hata or OSError("disk yazma hatası")
        self.yazilan = {}
        self.put_cagrisi = 0

    def put(self, kayit, **_kwargs):
        self.put_cagrisi += 1
        raise self.hata

    def get(self, uid):
        raise FileNotFoundError(uid)

    def list(self):
        return []

    def delete(self, uid):
        return False

    def prune(self, *_a, **_k):
        return []


def _hata_ortami(tmp_path, monkeypatch):
    """Kalıcı depo kurulamıyor / yazamıyor; Telegram yüzeyi taklit edilir."""
    scheduler = ProductionScheduler(tmp_path / "q", max_concurrent=2, auto_reserved_slots=1)
    payloads = TaskPayloadStore(tmp_path / "q")
    pending = {}
    sent = []
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (scheduler, payloads, "worker-1"))
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "PENDING", pending)
    monkeypatch.setattr(vds_bot, "send",
                        lambda chat, text, **extra: sent.append({"text": str(text), "extra": extra}) or {"message_id": 1})
    monkeypatch.setattr(vds_bot, "api", lambda method, params=None, timeout=60: {"message_id": 1})
    return scheduler, payloads, pending, sent


def test_kalici_girdi_deposu_kurulamazsa_secim_butonu_gosterilmez(tmp_path, monkeypatch):
    """Depo açılamıyorsa kalıcılık garantisi yoktur: buton GÖSTERİLMEZ."""
    _scheduler, _payloads, pending, sent = _hata_ortami(tmp_path, monkeypatch)

    def patlat(*_a, **_k):
        raise OSError("depo açılamadı")

    monkeypatch.setattr(vds_bot, "PendingInputStore", patlat)
    monkeypatch.setattr(vds_bot, "_PENDING_STORE", None)

    vds_bot.mesaj_isle({"update_id": 113, "message": {
        "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}, "text": "depo yokken metin",
    }})

    # Ne buton ne de bellekte yarım kayıt kalır.
    assert pending == {}
    assert sent, "kullanıcı bilgilendirilmedi"
    assert all("İçerik türünü seç" not in kayit["text"] for kayit in sent)
    assert all("reply_markup" not in kayit["extra"] for kayit in sent)
    assert "saklanamadı" in sent[-1]["text"]
    assert "tekrar gönder" in sent[-1]["text"]


def test_kalici_kayit_disk_hatasi_verirse_buton_gosterilmez_ve_bellek_temizlenir(
    tmp_path, monkeypatch,
):
    """``put()`` disk hatası verirse buton gösterilmez, bellek kaydı silinir."""
    _scheduler, _payloads, pending, sent = _hata_ortami(tmp_path, monkeypatch)
    depo = _BozukDepo(OSError("disk dolu"))
    monkeypatch.setattr(vds_bot, "_PENDING_STORE", depo, raising=False)

    vds_bot.mesaj_isle({"update_id": 114, "message": {
        "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID},
        "video": {"file_id": "FILE-114", "file_size": 1000},
        "caption": "disk dolu senaryosu",
    }})

    assert depo.put_cagrisi == 1
    assert pending == {}  # geçici bellek kaydı kontrollü biçimde temizlendi
    assert all("İçerik türünü seç" not in kayit["text"] for kayit in sent)
    assert "saklanamadı" in sent[-1]["text"]


def test_put_hatasindan_sonra_kuyrukta_hicbir_gorev_olusmaz(tmp_path, monkeypatch):
    """Kalıcılık hatası çift/yetim görev üretmez; sonraki girdi normal çalışır."""
    scheduler, _payloads, pending, sent = _hata_ortami(tmp_path, monkeypatch)
    depo = _BozukDepo()
    monkeypatch.setattr(vds_bot, "_PENDING_STORE", depo, raising=False)

    vds_bot.mesaj_isle({"update_id": 115, "message": {
        "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}, "text": "kaydedilemeyen girdi",
    }})
    assert scheduler.tasks_with_state("queued") == []
    assert pending == {}

    # Depo düzeldiğinde akış eskisi gibi devam eder: buton gelir, seçim tek
    # görev üretir.
    monkeypatch.setattr(vds_bot, "_PENDING_STORE", None, raising=False)
    vds_bot.mesaj_isle({"update_id": 116, "message": {
        "chat": {"id": CHAT_ID, "type": "private"}, "from": {"id": CHAT_ID}, "text": "kaydedilen girdi",
    }})
    assert "İçerik türünü seç" in sent[-1]["text"]
    assert _depo().get("116")["text"] == "kaydedilen girdi"

    vds_bot.buton_isle({
        "id": "cb-116", "data": "mode:dengeli:116",
        "message": {"message_id": 700, "chat": {"id": CHAT_ID}},
    })
    gorevler = scheduler.tasks_with_state("queued") + scheduler.tasks_with_state("running")
    assert [g["task_id"] for g in gorevler] == [f"tg_auto_{CHAT_ID}_116"]
