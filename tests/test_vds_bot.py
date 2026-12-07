import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

from telegram.vds_bot import chat_allowed, parse_message


def test_video_with_caption():
    msg = {"video": {"file_id": "F1"}, "caption": " Kia EV3 "}
    assert parse_message(msg, 5) == {"type": "video", "file_id": "F1", "filename": "telegram_5.mp4", "note": "Kia EV3"}


def test_video_document():
    msg = {"document": {"file_id": "F2", "mime_type": "video/mp4", "file_name": "a.mp4"}}
    assert parse_message(msg, 6)["filename"] == "a.mp4"


def test_text_and_start():
    assert parse_message({"text": "merhaba"}, 7) == {"type": "text", "text": "merhaba"}
    assert parse_message({"text": "/start"}, 8) is None
    assert parse_message({"document": {"file_id": "x", "mime_type": "application/pdf"}}, 9) is None


def test_allowlist(monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    assert chat_allowed(1)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42, 99")
    assert chat_allowed(42) and not chat_allowed(7)


# --- Geçici dosya yönetimi -------------------------------------------------

import subprocess
import time
import pytest

from telegram import vds_bot


def _olu_pid():
    """Kesin ölü bir PID: çocuk süreç çalıştırılıp beklendi (reap edildi)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    assert proc.wait(timeout=30) == 0
    return proc.pid


def _bekle_olum(pid, deneme=40):
    for _ in range(deneme):
        if not vds_bot._pid_yasiyor(pid):
            return True
        time.sleep(0.1)
    return False


def test_gecici_klasor_hatasi_kullaniciya_mesaj_gonderir(monkeypatch):
    """mkdtemp hata verirse iş sessizce düşmemeli."""
    mesajlar = []

    def hatali_mkdtemp(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp", hatali_mkdtemp)
    monkeypatch.setattr(vds_bot, "send", lambda chat_id, text, **extra: mesajlar.append(str(text)))
    vds_bot.job_calistir({"chat_id": 42, "update_id": "1", "type": "text", "text": "x", "tone": "dengeli"})
    assert mesajlar, "kullanıcıya mesaj gönderilmeli"
    assert "Geçici çalışma klasörü oluşturulamadı" in mesajlar[0]
    assert "disk" in mesajlar[0].lower()


def test_baslangic_temizligi_aktif_is_klasorunu_silmez(monkeypatch, tmp_path):
    """Yaşayan bir örneğin iş klasörü (aktif iş) silinmemeli; ölününki silinmeli."""
    canli = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{os.getpid()}_11_aaa"
    canli.mkdir()
    (canli / "final.mp4").write_bytes(b"x")
    olu_pid = _olu_pid()
    assert not vds_bot._pid_yasiyor(olu_pid), "test kurgusu: PID ölü olmalı"
    olu = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{olu_pid}_12_bbb"
    olu.mkdir()

    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
    silinen = vds_bot._eski_is_klasorlerini_temizle()
    assert canli.exists() and (canli / "final.mp4").exists(), "aktif iş klasörü korunmalı"
    assert not olu.exists()
    assert silinen == [olu.name]


def test_eski_indirilen_video_temizligi_aktif_dosyaya_dokunmaz(monkeypatch, tmp_path):
    taze = tmp_path / "99_taze.mp4"
    taze.write_bytes(b"taze")
    eski = tmp_path / "98_eski.mp4"
    eski.write_bytes(b"eski")
    os.utime(eski, (time.time() - vds_bot.ORIJINAL_TTL_SECONDS - 60,) * 2)
    monkeypatch.setattr(vds_bot, "DATA_DIR", tmp_path)
    silinen = vds_bot._eski_orijinal_videolari_temizle()
    assert taze.exists(), "aktif işin indirdiği dosya korunmalı"
    assert not eski.exists()
    assert silinen == [eski.name]


def test_timeout_ffmpeg_alt_sureclerini_de_sonlandirir(tmp_path):
    """30 dk timeout'ta yalnızca worker değil, onun başlattığı alt süreç de ölmeli."""
    torun_pid = tmp_path / "torun.pid"
    torun = tmp_path / "torun.py"
    torun.write_text(
        "import os, time\n"
        "open(os.environ['TORUN_PID_DOSYASI'], 'w').write(str(os.getpid()))\n"
        "time.sleep(600)\n",
        encoding="utf-8",
    )
    ebeveyn = tmp_path / "ebeveyn.py"
    ebeveyn.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1]])\n"
        "time.sleep(600)\n",
        encoding="utf-8",
    )
    env = dict(os.environ, TORUN_PID_DOSYASI=str(torun_pid))
    with pytest.raises(subprocess.TimeoutExpired):
        vds_bot._worker_calistir(env, timeout=2, komut=[sys.executable, str(ebeveyn), str(torun)])
    assert torun_pid.exists(), "alt süreç başlamalıydı"
    pid = int(torun_pid.read_text())
    assert _bekle_olum(pid), f"alt süreç (pid {pid}) hâlâ çalışıyor: süreç grubu öldürülmemiş"
