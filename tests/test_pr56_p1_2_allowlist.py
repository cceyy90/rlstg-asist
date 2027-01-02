"""PR #56 / P1-2 — ALLOWED_CHAT_IDS boşken botun herkese açık olması.

Kök neden: ``allowed_chats()`` değişken tanımsız/boşken ``None`` dönüyor,
``chat_allowed()`` de ``None`` durumunu "herkes serbest" olarak yorumluyordu.
Aynı gevşek kontrol hem mesaj hem callback girişinde kullanılıyordu.

Çözüm: yapılandırma yoksa BOŞ küme → fail-closed. Mesaj ve callback aynı ortak
kuralı kullanır. Testlerde gerçek token/chat kimliği yazdırılmaz; yalnız
örnek kimlikler kullanılır.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core.production_scheduler import ProductionScheduler  # noqa: E402
from telegram import vds_bot  # noqa: E402
from telegram.delivery_ledger import PendingInputStore, TaskPayloadStore  # noqa: E402

IZINLI = 4242
YETKISIZ = 9999


class Ortam:
    def __init__(self, tmp_path, monkeypatch):
        kok = tmp_path / "queue"
        self.scheduler = ProductionScheduler(kok, max_concurrent=2, auto_reserved_slots=1)
        self.payloads = TaskPayloadStore(kok)
        self.pending = {}
        self.sent = []
        self.api_calls = []
        monkeypatch.setattr(vds_bot, "_scheduler_components",
                            lambda: (self.scheduler, self.payloads, "worker-1"))
        monkeypatch.setattr(vds_bot, "PENDING", self.pending)
        monkeypatch.setattr(vds_bot, "send", self._send)
        monkeypatch.setattr(vds_bot, "api", self._api)
        monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)
        import threading
        monkeypatch.setattr(vds_bot, "_ALLOWLIST_UYARISI_VERILDI", threading.Event())

    def _send(self, chat, text, **extra):
        self.sent.append({"chat": chat, "text": str(text), "extra": extra})
        return {"message_id": len(self.sent)}

    def _api(self, method, params=None, timeout=60):
        self.api_calls.append((method, dict(params or {})))
        return {"message_id": 100 + len(self.api_calls)}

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


# --------------------------------------------------------------------------
# Yapılandırma biçimleri
# --------------------------------------------------------------------------
@pytest.mark.parametrize("deger", [None, "", "   ", " , ,  ", "\t", ",,"])
def test_eksik_veya_bos_yapilandirma_erisimi_kapatir(monkeypatch, deger):
    if deger is None:
        monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    else:
        monkeypatch.setenv("ALLOWED_CHAT_IDS", deger)
    assert vds_bot.allowed_chats() == set()
    assert vds_bot.chat_allowed(IZINLI) is False
    assert vds_bot.chat_allowed(YETKISIZ) is False


def test_tekli_yetkili_id(monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", str(IZINLI))
    assert vds_bot.allowed_chats() == {str(IZINLI)}
    assert vds_bot.chat_allowed(IZINLI) is True
    assert vds_bot.chat_allowed(YETKISIZ) is False


def test_coklu_yetkili_id_bosluklu_yapilandirma(monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", f" {IZINLI} , 777 ,{YETKISIZ} ")
    assert vds_bot.allowed_chats() == {str(IZINLI), "777", str(YETKISIZ)}
    assert vds_bot.chat_allowed(IZINLI) and vds_bot.chat_allowed(777)
    assert vds_bot.chat_allowed(1234) is False


def test_chat_id_yoksa_erisim_yok(monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", str(IZINLI))
    assert vds_bot.chat_allowed(None) is False
    assert vds_bot.chat_allowed("") is False
    assert vds_bot.chat_allowed("   ") is False


def test_eksik_yapilandirma_logu_token_icermez(monkeypatch, capsys):
    import threading
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    # "Bir kez logla" koruması testler arasında taşınmasın.
    monkeypatch.setattr(vds_bot, "_ALLOWLIST_UYARISI_VERILDI", threading.Event())
    vds_bot.chat_allowed(IZINLI)
    cikti = capsys.readouterr().out
    assert "ALLOWED_CHAT_IDS" in cikti
    assert "123456789:test-only-token-value" not in cikti
    assert str(IZINLI) not in cikti  # kimlik de yazılmaz


# --------------------------------------------------------------------------
# Yetkisiz mesaj / callback
# --------------------------------------------------------------------------
def test_yetkisiz_mesaj_girdi_olmaz(ortam, monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    vds_bot.mesaj_isle({"update_id": 900, "message": {
        "chat": {"id": YETKISIZ, "type": "private"}, "from": {"id": YETKISIZ}, "text": "merhaba",
    }})

    assert ortam.pending == {}
    assert ortam.sent[-1]["text"].startswith("⛔")
    assert ortam.sent[-1]["chat"] == YETKISIZ


def test_yetkisiz_callback_gorev_uretmez(ortam, monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    vds_bot.buton_isle({
        "id": "cb-yetkisiz", "from": {"id": YETKISIZ}, "data": "mode:dengeli:900",
        "message": {"message_id": 10, "chat": {"id": YETKISIZ, "type": "private"}},
    })
    assert ortam.gorevler() == []
    assert ortam.son_cevap() == "Geçersiz seçim."


def test_yetkili_sohbet_auto_ve_manuel_girisleri_calisir(ortam, monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", str(IZINLI))
    vds_bot.mesaj_isle({"update_id": 901, "message": {
        "chat": {"id": IZINLI, "type": "private"}, "from": {"id": IZINLI}, "video": {"file_id": "F1", "file_size": 10}, "caption": "not",
    }})
    vds_bot.mesaj_isle({"update_id": 902, "message": {
        "chat": {"id": IZINLI, "type": "private"}, "from": {"id": IZINLI}, "text": "metin girdisi",
    }})
    assert set(ortam.pending) == {"901", "902"}

    vds_bot.buton_isle({"id": "cb1", "from": {"id": IZINLI}, "data": "mode:dengeli:901",
                        "message": {"message_id": 11, "chat": {"id": IZINLI, "type": "private"}}})
    vds_bot.buton_isle({"id": "cb2", "from": {"id": IZINLI}, "data": "manual:bilgi:902",
                        "message": {"message_id": 12, "chat": {"id": IZINLI, "type": "private"}}})

    gorevler = {g["task_id"]: g for g in ortam.gorevler()}
    assert gorevler[f"tg_auto_{IZINLI}_901"]["mode"] == "AUTO"
    assert gorevler[f"tg_man_{IZINLI}_902"]["mode"] == "MANUEL"
    assert gorevler[f"tg_man_{IZINLI}_902"]["stage"] == "A"


def test_allowlist_disi_mesaj_kalici_kayda_yazilmaz(ortam, monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", str(IZINLI))
    vds_bot.mesaj_isle({"update_id": 903, "message": {
        "chat": {"id": YETKISIZ, "type": "private"}, "from": {"id": YETKISIZ}, "text": "sızma denemesi",
    }})
    depo = PendingInputStore(vds_bot.PENDING_INPUT_ROOT)
    assert depo.list() == []
