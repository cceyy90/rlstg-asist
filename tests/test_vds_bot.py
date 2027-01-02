import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")

from telegram.vds_bot import chat_allowed, parse_message


def test_video_with_caption():
    msg = {"video": {"file_id": "F1", "file_size": 5_000_000}, "caption": " Kia EV3 "}
    assert parse_message(msg, 5) == {"type": "video", "file_id": "F1", "filename": "telegram_5.mp4",
                                     "file_size": 5_000_000, "note": "Kia EV3"}


def test_video_document():
    msg = {"document": {"file_id": "F2", "mime_type": "video/mp4", "file_name": "a.mp4", "file_size": 7_000_000}}
    girdi = parse_message(msg, 6)
    assert girdi["filename"] == "a.mp4"
    assert girdi["file_size"] == 7_000_000, "file_size kuyruğa taşınmalı"


def test_text_and_start():
    assert parse_message({"text": "merhaba"}, 7) == {"type": "text", "text": "merhaba"}
    assert parse_message({"text": "/start"}, 8) is None
    assert parse_message({"document": {"file_id": "x", "mime_type": "application/pdf"}}, 9) is None


def test_allowlist(monkeypatch):
    """P1-2: yetki listesi yoksa/boşsa erişim KAPALI (güvenli varsayılan).

    Bu test eskiden "değişken yoksa herkes yetkili" davranışını sabitliyordu;
    o davranış canlı öncesi güvenilirlik düzeltmesiyle kapatıldı.
    """
    monkeypatch.delenv("ALLOWED_CHAT_IDS", raising=False)
    assert not chat_allowed(1)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "")
    assert not chat_allowed(1)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "  ,  , ")
    assert not chat_allowed(1)
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42, 99")
    assert chat_allowed(42) and chat_allowed(99) and not chat_allowed(7)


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
    assert "No space left on device" in mesajlar[0]


def _yaslandir(yol, saniye):
    zaman = time.time() - saniye
    os.utime(yol, (zaman, zaman))


def test_baslangic_temizligi_aktif_is_klasorunu_silmez(monkeypatch, tmp_path):
    """Yaşayan örneğin iş klasörü korunur; yalnızca kanıtlanmış eski klasör silinir."""
    canli = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{os.getpid()}_11_aaa"
    canli.mkdir()
    (canli / "final.mp4").write_bytes(b"x")
    olu_pid = _olu_pid()
    assert not vds_bot._pid_yasiyor(olu_pid), "test kurgusu: PID ölü olmalı"
    olu = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{olu_pid}_12_bbb"
    olu.mkdir()
    _yaslandir(olu, vds_bot.JOB_TIMEOUT_SECONDS * 3)
    # PID'i ölü ama TAZE klasör: bot sert kapatıldıysa yetim worker hâlâ
    # yazıyor olabilir → silinmemeli.
    yetim = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{olu_pid}_13_ccc"
    yetim.mkdir()
    (yetim / "output.mp4").write_bytes(b"y")

    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
    silinen = vds_bot._eski_is_klasorlerini_temizle()
    assert canli.exists() and (canli / "final.mp4").exists(), "aktif iş klasörü korunmalı"
    assert yetim.exists() and (yetim / "output.mp4").exists(), "taze klasör korunmalı"
    assert not olu.exists()
    assert silinen == [olu.name]


def test_pid_yeniden_kullanilirsa_eski_klasor_temizlenir(monkeypatch, tmp_path):
    """PID başka bir sürece aitse (yeniden kullanım) eski klasör takılı kalmamalı."""
    yabanci = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        # Popen döndüğünde exec henüz tamamlanmamış olabilir (/proc/<pid>/cmdline
        # bir an boş). Kısa süre bekle: PID yeniden kullanım testi buna takılmasın.
        for _ in range(60):
            if vds_bot._pid_yasiyor(yabanci.pid) and vds_bot._bot_sureci_mi(yabanci.pid) is False:
                break
            time.sleep(0.05)
        assert vds_bot._pid_yasiyor(yabanci.pid), "test kurgusu: PID yaşıyor olmalı"
        assert vds_bot._bot_sureci_mi(yabanci.pid) is False, "yabancı süreç bot sayılmamalı"
        klasor = tmp_path / f"{vds_bot.IS_KLASORU_ONEKI}{yabanci.pid}_21_ddd"
        klasor.mkdir()
        _yaslandir(klasor, vds_bot.JOB_TIMEOUT_SECONDS * 3)

        monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
        silinen = vds_bot._eski_is_klasorlerini_temizle()
        assert not klasor.exists(), "PID yeniden kullanımında eski klasör silinmeli"
        assert silinen == [klasor.name]
    finally:
        yabanci.kill()
        yabanci.wait(timeout=30)


def test_bot_sureci_mi_okunamayan_pid_icin_none():
    """Emin olunamıyorsa temkinli taraf: None (klasör korunur)."""
    assert vds_bot._bot_sureci_mi(999_999_999) is None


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


# --- Telegram gelen dosya sınırı (hosted getFile = 20 MB) ------------------

def _video_isi(**ek):
    is_ = {"chat_id": 1, "update_id": "77", "type": "video", "file_id": "F",
           "filename": "x.mp4", "tone": "dengeli"}
    is_.update(ek)
    return is_


def test_20mb_ustu_video_indirilmeden_kullaniciya_soylenir(monkeypatch):
    """Hosted Bot API getFile 20 MB sınırı: indirmeye kalkmadan açık mesaj."""
    mesajlar = []
    monkeypatch.setattr(vds_bot, "send", lambda chat_id, text, **k: mesajlar.append(str(text)))

    def patlat(*_a, **_k):
        raise AssertionError("20 MB üstü dosya indirilmeye çalışılmamalı")

    monkeypatch.setattr(vds_bot, "video_indir", patlat)
    vds_bot.job_calistir(_video_isi(file_size=25 * 1024 * 1024))
    self = " ".join(mesajlar)
    assert "20 MB" in self and "getFile" in self, mesajlar
    assert "Local Bot API Server" in self, "sınırın nedeni ve çözümü yazılmalı"


def test_getfile_boyut_bildirimi_de_kontrol_edilir(monkeypatch, tmp_path):
    """Mesajda file_size yoksa getFile yanıtındaki boyut kullanılır; indirme başlamaz."""
    monkeypatch.setattr(vds_bot, "api",
                        lambda *a, **k: {"file_path": "videos/x.mp4", "file_size": 30 * 1024 * 1024})
    hedef = tmp_path / "asla_yazilmamali.mp4"
    with pytest.raises(vds_bot.TelegramDosyaLimiti) as ctx:
        vds_bot.video_indir("F", hedef)
    assert "20 MB" in str(ctx.value)
    assert not hedef.exists()


def test_baska_hata_20mb_limiti_gibi_sunulmaz(monkeypatch):
    mesajlar = []
    monkeypatch.setattr(vds_bot, "send", lambda chat_id, text, **k: mesajlar.append(str(text)))
    monkeypatch.setattr(vds_bot, "video_indir",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("getFile: Unauthorized")))
    vds_bot.job_calistir(_video_isi())
    son = mesajlar[-1]
    assert "Unauthorized" in son, son
    assert "20 MB" not in son, "ilgisiz hata 20 MB sınırına bağlanmamalı"


def test_telegram_too_big_hatasi_limite_eslenir(monkeypatch):
    mesajlar = []
    monkeypatch.setattr(vds_bot, "send", lambda chat_id, text, **k: mesajlar.append(str(text)))
    monkeypatch.setattr(vds_bot, "video_indir",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Bad Request: file is too big")))
    vds_bot.job_calistir(_video_isi())
    assert any("20 MB" in m for m in mesajlar), mesajlar


# --- data/ temizliği: yalnızca botun kendi indirdiği dosyalar --------------

def test_ilgisiz_sayisal_onekli_dosyalar_silinmez(monkeypatch, tmp_path):
    bot_dosyasi = tmp_path / "77_video.mp4"
    bot_dosyasi.write_bytes(b"x")
    rapor = tmp_path / "2024_rapor.json"
    rapor.write_bytes(b"{}")
    notlar = tmp_path / "123_notlar.txt"
    notlar.write_bytes(b"n")
    for dosya in (bot_dosyasi, rapor, notlar):
        _yaslandir(dosya, vds_bot.ORIJINAL_TTL_SECONDS * 2)
    monkeypatch.setattr(vds_bot, "DATA_DIR", tmp_path)
    silinen = vds_bot._eski_orijinal_videolari_temizle()
    assert silinen == [bot_dosyasi.name]
    assert not bot_dosyasi.exists()
    assert rapor.exists() and notlar.exists(), "ilgisiz dosyalar korunmalı"


# --- Günlük periyodik temizlik (yeniden başlatma olmadan) -------------------

def test_gunluk_temizlik_yalnizca_zamani_geldiginde_calisir(monkeypatch):
    """Süre dolmadan temizlik tetiklenmez; dolunca mevcut iki fonksiyon çalışır."""
    cagrilar = []
    monkeypatch.setattr(vds_bot, "_eski_is_klasorlerini_temizle",
                        lambda log_ekle=None, simdi=None: cagrilar.append("is") or [])
    monkeypatch.setattr(vds_bot, "_eski_orijinal_videolari_temizle",
                        lambda log_ekle=None, simdi=None: cagrilar.append("orijinal") or [])
    simdi = 1_000_000.0
    aralik = vds_bot.GUNLUK_TEMIZLIK_ARALIGI_SECONDS
    son = vds_bot._gerekirse_gecici_temizlik_yap(simdi - aralik + 60, simdi=simdi)
    assert son == simdi - aralik + 60, "süre dolmadan temizlik yapılmamalı"
    assert cagrilar == []
    son = vds_bot._gerekirse_gecici_temizlik_yap(simdi - aralik, simdi=simdi)
    assert son == simdi
    assert cagrilar == ["is", "orijinal"], "mevcut güvenli temizlik fonksiyonları çalışmalı"


def test_gunluk_temizlik_aktif_islerin_dosyalarina_dokunmaz(monkeypatch, tmp_path):
    """Periyodik temizlik PID + yaş kontrollerini korur: aktif işin klasörü ve
    taze giriş videosu silinmez; yalnız kanıtlanmış eskiler gider."""
    tmp_kok = tmp_path / "tmp"
    tmp_kok.mkdir()
    data_kok = tmp_path / "data"
    data_kok.mkdir()
    canli = tmp_kok / f"{vds_bot.IS_KLASORU_ONEKI}{os.getpid()}_31_eee"
    canli.mkdir()
    (canli / "final.mp4").write_bytes(b"x")
    olu_pid = _olu_pid()
    olu = tmp_kok / f"{vds_bot.IS_KLASORU_ONEKI}{olu_pid}_32_fff"
    olu.mkdir()
    _yaslandir(olu, vds_bot.JOB_TIMEOUT_SECONDS * 3)
    eski_video = data_kok / "97_eski.mp4"
    eski_video.write_bytes(b"e")
    _yaslandir(eski_video, vds_bot.ORIJINAL_TTL_SECONDS + 60)
    taze_video = data_kok / "96_taze.mp4"
    taze_video.write_bytes(b"t")

    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_kok))
    monkeypatch.setattr(vds_bot, "DATA_DIR", data_kok)
    simdi = time.time()
    son = vds_bot._gerekirse_gecici_temizlik_yap(0.0, simdi=simdi)
    assert son == simdi
    assert canli.exists() and (canli / "final.mp4").exists(), "aktif iş klasörü korunmalı"
    assert not olu.exists()
    assert not eski_video.exists()
    assert taze_video.exists(), "taze giriş videosu korunmalı"


# --- Süreç grubu: SIGTERM'i yok sayan çocuk ---------------------------------

def test_timeout_sigtermi_yoksayan_cocugu_da_oldurur(tmp_path):
    """Lider SIGTERM ile çıksa bile gruptaki SIGTERM'i yok sayan çocuk ölmeli."""
    cocuk_pid_dosyasi = tmp_path / "cocuk.pid"
    lider = tmp_path / "lider.py"
    lider.write_text(
        "import os, subprocess, sys, time\n"
        "cocuk = subprocess.Popen([sys.executable, '-c',\n"
        "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)'])\n"
        "open(os.environ['COCUK_PID'], 'w').write(str(cocuk.pid))\n"
        "time.sleep(600)\n"
    )
    proc = subprocess.Popen([sys.executable, str(lider)], start_new_session=True,
                            env={**os.environ, "COCUK_PID": str(cocuk_pid_dosyasi)})
    try:
        for _ in range(100):
            if cocuk_pid_dosyasi.exists() and cocuk_pid_dosyasi.read_text().strip():
                break
            time.sleep(0.05)
        cocuk_pid = int(cocuk_pid_dosyasi.read_text())
        assert vds_bot._pid_yasiyor(cocuk_pid), "test kurgusu: çocuk yaşıyor olmalı"
        vds_bot._surec_grubunu_sonlandir(proc, bekleme=3)
        assert _bekle_olum(cocuk_pid), "SIGTERM'i yok sayan çocuk SIGKILL ile ölmeli"
    finally:
        try:
            proc.kill()
        except OSError:
            pass


# --- Geçici Telegram mesajlarının yaşam döngüsü ----------------------------

def test_job_calistir_indirme_mesajini_indirme_biter_bitmez_siler(monkeypatch, tmp_path):
    olaylar = []
    is_klasoru = tmp_path / "job"

    def sahte_mkdtemp(**_kwargs):
        is_klasoru.mkdir()
        return str(is_klasoru)

    def sahte_send(chat_id, text, **_kwargs):
        olaylar.append(("send", text))
        if text == "📥 Video indiriliyor...":
            return {"message_id": 202}
        return None

    def sahte_api(method, params=None, **_kwargs):
        if method == "deleteMessage":
            olaylar.append(("delete", params["message_id"]))
        return True

    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp", sahte_mkdtemp)
    monkeypatch.setattr(vds_bot, "send", sahte_send)
    monkeypatch.setattr(vds_bot, "api", sahte_api)
    monkeypatch.setattr(vds_bot, "video_indir", lambda *_a, **_k: olaylar.append(("download", None)))
    monkeypatch.setattr(vds_bot, "_worker_calistir", lambda *_a, **_k: olaylar.append(("worker", None)) or 0)

    vds_bot.job_calistir(_video_isi(progress_message_id=101))

    assert ("delete", 202) in olaylar
    assert olaylar.index(("delete", 202)) < olaylar.index(("worker", None))
    assert olaylar[-1] == ("delete", 101)


def test_indirme_hatasi_iki_gecici_mesaji_da_temizler(monkeypatch, tmp_path):
    silinenler = []
    is_klasoru = tmp_path / "job"
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **_k: (is_klasoru.mkdir() or str(is_klasoru)))

    def sahte_send(_chat_id, text, **_kwargs):
        return {"message_id": 202} if text == "📥 Video indiriliyor..." else None

    monkeypatch.setattr(vds_bot, "send", sahte_send)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: silinenler.append(params["message_id"])
                        if method == "deleteMessage" else True)
    monkeypatch.setattr(vds_bot, "video_indir",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("download failed")))
    monkeypatch.setattr(vds_bot, "_worker_calistir",
                        lambda *_a, **_k: pytest.fail("indirme hatasında worker başlatılmamalı"))

    vds_bot.job_calistir(_video_isi(progress_message_id=101))

    assert silinenler == [202, 101]


def test_mesaj_silme_hatasi_uretim_isini_etkilemez(monkeypatch, tmp_path):
    is_klasoru = tmp_path / "job"
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **_k: (is_klasoru.mkdir() or str(is_klasoru)))
    monkeypatch.setattr(vds_bot, "send",
                        lambda _chat_id, text, **_k: {"message_id": 202}
                        if text == "📥 Video indiriliyor..." else None)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, **_k: (_ for _ in ()).throw(RuntimeError("Telegram delete failed"))
                        if method == "deleteMessage" else True)
    monkeypatch.setattr(vds_bot, "video_indir", lambda *_a, **_k: None)
    calisan = []
    monkeypatch.setattr(vds_bot, "_worker_calistir",
                        lambda *_a, **_k: calisan.append(True) or 0)

    vds_bot.job_calistir(_video_isi(progress_message_id=101))

    assert calisan == [True]


def test_gecici_klasor_olusturma_hatasinda_secim_mesaji_silinir(monkeypatch):
    silinenler = []
    monkeypatch.setattr(vds_bot.tempfile, "mkdtemp",
                        lambda **_k: (_ for _ in ()).throw(OSError(28, "No space left")))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "api",
                        lambda method, params=None, **_k: silinenler.append(params["message_id"])
                        if method == "deleteMessage" else True)

    vds_bot.job_calistir({"chat_id": 42, "update_id": "1", "type": "text",
                          "text": "x", "tone": "dengeli", "progress_message_id": 101})

    assert silinenler == [101]


def test_buton_secim_mesaj_id_kalici_kuyruga_tasinir(monkeypatch):
    # P1-2: yetki listesi yoksa erişim kapalı; bu test yetkili sohbeti açar.
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42")
    bekleyen = {"77": {"chat_id": 42, "update_id": "77", "type": "text",
                       "text": "örnek", "created": time.time()}}
    kayitlar = []
    enqueued = []

    class SahtePayloadStore:
        def put(self, task_id, payload):
            kayitlar.append((task_id, dict(payload)))

    class SahteScheduler:
        def enqueue(self, **kwargs):
            enqueued.append(kwargs)

        def snapshot(self):
            return {"queued_auto": 1, "running_auto": 0}

    monkeypatch.setattr(vds_bot, "PENDING", bekleyen)
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (SahteScheduler(), SahtePayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: True)
    monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)

    vds_bot.buton_isle({
        "id": "callback-1", "from": {"id": 42},
        "data": "mode:dengeli:77",
        "message": {"chat": {"id": 42}, "message_id": 501},
    })

    assert len(kayitlar) == 1
    assert kayitlar[0][1]["progress_message_id"] == 501
    assert enqueued[0]["task_id"] == "tg_auto_42_77"
    assert enqueued[0]["mode"] == "AUTO"
    assert "77" not in bekleyen


def test_buton_kuyruga_alma_hatasinda_pending_kaybi_yasanmaz(monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42")
    bekleyen = {"78": {"chat_id": 42, "update_id": "78", "type": "text",
                       "text": "örnek", "created": time.time()}}

    class SahtePayloadStore:
        def put(self, *_a, **_k):
            return None

    class SahteScheduler:
        def enqueue(self, **_kwargs):
            raise OSError("queue disk unavailable")

    monkeypatch.setattr(vds_bot, "PENDING", bekleyen)
    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (SahteScheduler(), SahtePayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: True)

    vds_bot.buton_isle({
        "id": "callback-2",
        "data": "mode:teknik:78",
        "message": {"chat": {"id": 42}, "message_id": 502},
    })

    assert "78" in bekleyen, "enqueue başarısızsa PENDING silinmemeli"


def test_manual_secimi_ayni_durable_worker_uzerinden_a_asamasina_kuyruklanir(monkeypatch):
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "42")
    pending = {"91": {"chat_id": 42, "update_id": "91", "type": "video",
                      "file_id": "FILE", "filename": "video.mp4", "file_size": 100,
                      "note": "Fiyatı özellikle doğrula.", "created": time.time()}}
    saved = []
    enqueued = []

    class PayloadStore:
        def put(self, task_id, payload):
            saved.append((task_id, dict(payload)))

    class Scheduler:
        def enqueue(self, **kwargs):
            enqueued.append(kwargs)

        def snapshot(self):
            return {"queued_manual": 1, "running_manual": 0}

    monkeypatch.setattr(vds_bot, "PENDING", pending)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: True)
    monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)

    vds_bot.buton_isle({
        "id": "manual-callback", "from": {"id": 42}, "data": "manual:dengeli:91",
        "message": {"chat": {"id": 42, "type": "private"}, "message_id": 901},
    })

    assert saved[0][1]["mode"] == "MANUEL"
    assert saved[0][1]["stage"] == "A"
    assert saved[0][1]["note"] == "Fiyatı özellikle doğrula."
    assert enqueued[0]["mode"] == "MANUEL" and enqueued[0]["stage"] == "A"
    assert "91" not in pending


def test_manual_stage_worker_uses_existing_single_slot_child_and_lease(monkeypatch):
    captured = {}

    def fake_worker(env, **kwargs):
        captured["env"] = env
        captured["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(vds_bot, "_worker_calistir", fake_worker)
    result = vds_bot._manual_job_calistir({
        "chat_id": 42, "update_id": "123", "type": "text", "text": "run",
        "tone": "dengeli", "mode": "MANUEL", "stage": "B",
        "action": "script_generate", "session_id": "a" * 32,
    }, lease_context={
        "task_id": "manual-task", "worker_id": "worker", "lease_token": "lease",
        "scheduler": object(),
    })
    assert result == 0
    assert captured["env"]["CONTROLLED_STAGE"] == "B"
    assert captured["env"]["CONTROLLED_SESSION_ID"] == "a" * 32
    assert captured["env"]["DELIVERY_TASK_ID"] == "manual-task"
    assert captured["kwargs"]["komut"][-1] == "telegram.controlled_pipeline_worker"


def test_durable_recovery_preserves_manual_mode_and_stage(monkeypatch):
    payload = {
        "type": "text", "text": "not", "chat_id": 42, "update_id": "222",
        "tone": "dengeli", "mode": "MANUEL", "stage": "C",
        "session_id": "b" * 32, "action": "audio_qa_cover",
    }
    enqueued = []

    class PayloadStore:
        def list(self):
            return [("manual-recovery", payload)]

        def _path(self, _task_id):
            class P:
                def stat(self):
                    import os
                    return os.stat(__file__)
            return P()

    class Scheduler:
        def get(self, _task_id):
            raise vds_bot.TaskNotFound("missing")

        def enqueue(self, **kwargs):
            enqueued.append(kwargs)

    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), PayloadStore(), "worker"))
    vds_bot._recover_durable_payloads()
    assert enqueued == [{
        "task_id": "manual-recovery", "session_id": "b" * 32,
        "chat_id": 42, "mode": "MANUEL", "stage": "C",
    }]


def test_controlled_text_reply_becomes_stage_note_not_a_new_auto_job(monkeypatch):
    queued = []
    manifest = {
        "session_id": "c" * 32, "revision": 7, "chat_id": "42", "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "awaiting_input": "script_feedback",
                     "awaiting_input_message_id": 900},
    }

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

        def set_interaction_state(self, _session_id, _revision, value, *, prompt_message_id=None):
            if value is None:
                manifest["metadata"].pop("awaiting_input", None)
                manifest["metadata"].pop("awaiting_input_message_id", None)
            else:
                manifest["metadata"]["awaiting_input"] = value
                if prompt_message_id is not None:
                    manifest["metadata"]["awaiting_input_message_id"] = prompt_message_id
            return dict(manifest)

        def read(self, _session_id):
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
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task", lambda *a, **k: queued.append((a, k, manifest["metadata"].get("awaiting_input"))))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    consumed = vds_bot._controlled_text_input(42, {
        "message_id": 123, "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "Fiyatı güncelle, DUO doğallığını koru.",
        "reply_to_message": {"message_id": 900, "from": {"is_bot": True}},
    })
    assert consumed is True
    assert queued[0][0][2:4] == ("B", "script_ai")
    assert queued[0][1]["note"] == "Fiyatı güncelle, DUO doğallığını koru."
    assert queued[0][2] is None
    assert "awaiting_input" not in manifest["metadata"]
    assert "awaiting_input_message_id" not in manifest["metadata"]


def test_controlled_unrelated_text_does_not_consume_waiting_manual_input(monkeypatch):
    manifest = {
        "session_id": "d" * 32, "revision": 3, "chat_id": "42",
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "awaiting_input": "script_feedback",
                     "awaiting_input_message_id": 901},
    }

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    assert vds_bot._controlled_text_input(42, {
        "message_id": 124, "text": "https://example.com/yeni-video",
    }) is False
    assert vds_bot._controlled_text_input(42, {
        "message_id": 125, "text": "Bu da başka bir bot mesajına yanıt.",
        "reply_to_message": {"message_id": 902, "from": {"is_bot": True}},
    }) is False


def test_controlled_session_unprompted_text_falls_through_to_auto_intake(monkeypatch):
    manifest = {
        "session_id": "d" * 32, "revision": 3, "chat_id": "42", "status": "HIKAYE_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }

    class Store:
        def active_session(self, _chat_id):
            return manifest

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    messages = []
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))
    assert vds_bot._controlled_text_input(42, {"text": "https://example.com/new-auto-input"}) is False
    assert messages == []



def test_controlled_text_input_keeps_awaiting_state_when_enqueue_fails(monkeypatch):
    manifest = {
        "session_id": "e" * 32, "revision": 4, "chat_id": "42",
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "awaiting_input": "script_feedback",
                     "awaiting_input_message_id": 903},
    }
    calls = []

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

        def read(self, _session_id):
            return dict(manifest)

        def set_interaction_state(self, _session_id, _revision, value, *, prompt_message_id=None):
            calls.append((value, prompt_message_id))
            if value is None:
                manifest["metadata"].pop("awaiting_input", None)
                manifest["metadata"].pop("awaiting_input_message_id", None)
            else:
                manifest["metadata"]["awaiting_input"] = value
                if prompt_message_id is not None:
                    manifest["metadata"]["awaiting_input_message_id"] = prompt_message_id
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
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("queue unavailable")))
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: None)
    assert vds_bot._controlled_text_input(42, {
        "message_id": 456, "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "Daha kısa yaz.",
        "reply_to_message": {"message_id": 903, "from": {"is_bot": True}},
    }) is True
    assert manifest["metadata"].get("awaiting_input") == "script_feedback"
    assert manifest["metadata"].get("awaiting_input_message_id") == 903
    assert calls == [(None, None), ("script_feedback", 903)]


def test_controlled_text_input_rejects_stale_waiting_state(monkeypatch):
    manifest = {
        "session_id": "f" * 32, "revision": 5, "chat_id": "42",
        "status": "KAPAK_BEKLIYOR",
        "metadata": {"controlled_pipeline": True, "awaiting_input": "script_manual",
                     "awaiting_input_message_id": 904},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return dict(manifest)

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_k: messages.append(text))
    assert vds_bot._controlled_text_input(42, {
        "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
        "text": "Yanlış aşama girdisi.",
        "reply_to_message": {"message_id": 904, "from": {"is_bot": True}},
    }) is True
    assert messages and "geçerli aşamada" in messages[0]


def test_manual_enqueue_task_id_is_deterministic(monkeypatch):
    enqueued = []

    class PayloadStore:
        def put(self, task_id, _payload):
            enqueued.append(("payload", task_id))

    class Scheduler:
        def enqueue(self, **kwargs):
            enqueued.append(("queue", kwargs["task_id"]))

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", type("Wake", (), {"set": lambda self: None})())
    first = vds_bot._enqueue_manual_task(42, "a" * 32, "B", "script_generate", update_id=999)
    second = vds_bot._enqueue_manual_task(42, "a" * 32, "B", "script_generate", update_id=999)
    assert first == second


def test_manual_stage_e_payload_uses_stable_delivery_ledger_id(monkeypatch):
    payloads = []

    class PayloadStore:
        def put(self, _task_id, payload):
            payloads.append(dict(payload))

    class Scheduler:
        def enqueue(self, **_kwargs):
            pass

    monkeypatch.setattr(vds_bot, "_scheduler_components",
                        lambda: (Scheduler(), PayloadStore(), "worker"))
    monkeypatch.setattr(vds_bot, "SCHEDULER_WAKE", type("Wake", (), {"set": lambda self: None})())
    vds_bot._enqueue_manual_task(42, "a" * 32, "E", "render_delivery", update_id=100)
    vds_bot._enqueue_manual_task(42, "a" * 32, "E", "render_delivery", update_id=101)
    assert payloads[0]["delivery_task_id"] == payloads[1]["delivery_task_id"] == f"controlled_{'a' * 32}_E"


def test_story_approval_enqueue_failure_rolls_manifest_back_to_approval_stage(monkeypatch):
    sid = "b" * 32
    manifest = {
        "session_id": sid, "revision": 9, "chat_id": "42", "status": "HIKAYE_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
        "artifacts": {"story": {"sha256": "a" * 64}},
    }

    class Store:
        def read(self, _session_id):
            return manifest

        def transition(self, _session_id, _revision, status):
            manifest["status"] = status
            manifest["revision"] += 1
            return manifest

    class Flow:
        def __init__(self, _store):
            pass

        def approve_story(self, _session_id, _revision):
            manifest["status"] = "B_KUYRUKTA"
            manifest["revision"] += 1
            return manifest

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "_enqueue_manual_task",
                        lambda *_a, **_k: (_ for _ in ()).throw(OSError("queue down")))
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "log", lambda *_a, **_k: None)
    from core import controlled_pipeline
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)

    vds_bot._controlled_callback({
        "id": "callback-1", "from": {"id": 42},
        "data": f"ctl:story_ok:{sid}:{'a' * 16}",
        "message": {"message_id": 77, "chat": {"id": 42, "type": "private"}},
    })
    assert manifest["status"] == "HIKAYE_BEKLIYOR"




def test_controlled_callback_rejects_stale_script_approval(monkeypatch):
    sid = "c" * 32
    manifest = {
        "session_id": sid, "revision": 4, "chat_id": "42",
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
        "artifacts": {"text": {"sha256": "b" * 64}},
    }
    responses = []

    class Store:
        def read(self, _session_id):
            return manifest

    class Flow:
        def __init__(self, _store):
            pass

        def approve_script(self, *_args):
            pytest.fail("Eski onay düğmesi senaryoyu onaylamamalı")

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda method, params=None, **_kwargs: responses.append((method, params)))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)

    vds_bot._controlled_callback({
        "id": "stale-callback", "from": {"id": 42},
        "data": f"ctl:script_ok:{sid}:{'a' * 16}",
        "message": {"message_id": 88, "chat": {"id": 42, "type": "private"}, "from": {"id": 42}},
    })

    assert responses
    assert "eski" in responses[-1][1]["text"].lower()


def test_controlled_error_buttons_are_available_in_parent_bot():
    sid = "a" * 32
    assert vds_bot._button("Metni düzelt", "script_manual", sid) == {
        "text": "Metni düzelt",
        "callback_data": f"ctl:script_manual:{sid}",
    }


def test_scrub_masks_telegram_bot_urls_bearer_and_query_credentials(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
    value = (
        "https://api.telegram.org/bot987654321:another-secret-token/sendMessage "
        "Authorization: Bearer bearer-secret ?key=query-secret API_KEY=plain-secret"
    )
    redacted = vds_bot._scrub(value)
    for secret in ("another-secret-token", "bearer-secret", "query-secret", "plain-secret"):
        assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_manual_script_explicit_solo_female_overrides_legacy_charon():
    from core.manual_script import parse_manual_script

    parsed = parse_manual_script(
        "KADIN: Bu metin kadın sesiyle okunmalı.",
        "SOLO_FEMALE",
        legacy_voice="Charon",
    )
    assert parsed["script_state"]["segments"][0]["speaker"] == "female"



def test_controlled_cancel_closes_a_waiting_manual_session(monkeypatch):
    manifest = {
        "session_id": "d" * 32, "revision": 8, "chat_id": "42",
        "status": "HIKAYE_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

        def transition(self, _session_id, _revision, status, error=None):
            manifest["status"] = status
            manifest["last_error"] = error
            return manifest

    class Scheduler:
        def has_active_manual_session_tasks(self, _session_id):
            return False

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), None, "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))

    vds_bot._controlled_cancel(42)

    assert manifest["status"] == "IPTAL"
    assert messages and "iptal edildi" in messages[0].lower()


def test_controlled_cancel_closes_threads_waiting_session(monkeypatch):
    """PR #48 P1 regresyonu: Threads onay aşamasında /kontrollu_iptal çalışmalı."""
    manifest = {
        "session_id": "d" * 32, "revision": 8, "chat_id": "42",
        "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

        def transition(self, _session_id, _revision, status, error=None):
            manifest["status"] = status
            manifest["last_error"] = error
            return manifest

    class Scheduler:
        def has_active_manual_session_tasks(self, _session_id):
            return False

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), None, "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))

    vds_bot._controlled_cancel(42)

    assert manifest["status"] == "IPTAL"
    assert messages and "iptal edildi" in messages[0].lower()


def test_controlled_cancel_defers_threads_waiting_session_when_task_active(monkeypatch):
    """Scheduler aktif iş kontrolü Threads beklemesinde de aynen korunmalı."""
    manifest = {
        "session_id": "d" * 32, "revision": 8, "chat_id": "42",
        "status": "THREADS_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

        def transition(self, *_args, **_kwargs):
            pytest.fail("Aktif MANUEL işi varken Threads oturumu iptal edilmemeli")

    class Scheduler:
        def has_active_manual_session_tasks(self, _session_id):
            return True

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), None, "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))

    vds_bot._controlled_cancel(42)

    assert manifest["status"] == "THREADS_BEKLIYOR"
    assert messages and "kuyrukta veya çalışan" in messages[0]


def test_controlled_cancel_offers_explicit_resolution_for_ambiguous_delivery(monkeypatch):
    manifest = {
        "session_id": "e" * 32, "revision": 9, "chat_id": "42",
        "status": "TESLIM_BELIRSIZ",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(
        vds_bot, "send",
        lambda _chat, text, **kwargs: messages.append((text, kwargs.get("reply_markup"))),
    )

    vds_bot._controlled_cancel(42)

    keyboard = messages[0][1]["inline_keyboard"]
    callbacks = [button["callback_data"] for row in keyboard for button in row]
    assert callbacks == [
        f"ctl:resolve_delivered:{'e' * 32}",
        f"ctl:resolve_not_delivered:{'e' * 32}",
    ]


def test_controlled_callback_resolves_ambiguous_delivery(monkeypatch):
    sid = "f" * 32
    manifest = {
        "session_id": sid, "revision": 5, "chat_id": "42",
        "status": "TESLIM_BELIRSIZ",
        "metadata": {"controlled_pipeline": True},
    }
    edits = []

    class Store:
        def read(self, _session_id):
            return manifest

        def resolve_ambiguous_delivery(self, _session_id, _revision, *, delivered):
            manifest["status"] = "TESLIM_EDILDI" if delivered else "HATA_KALICI"
            return manifest

    class Flow:
        def __init__(self, _store):
            pass

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "edit", lambda _chat, _message, text: edits.append(text))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)

    vds_bot._controlled_callback({
        "id": "resolve-callback", "from": {"id": 42},
        "data": f"ctl:resolve_not_delivered:{sid}",
        "message": {"message_id": 99, "chat": {"id": 42, "type": "private"}, "from": {"id": 42}},
    })

    assert manifest["status"] == "HATA_KALICI"
    assert edits and "gerçekleşmediği" in edits[0]



def test_video_without_text_caption_still_reaches_normal_intake(monkeypatch):
    pending = {}
    sent = []

    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "_controlled_text_input", lambda *_args: False)
    monkeypatch.setattr(vds_bot, "parse_message", lambda _message, _uid: {
        "type": "video", "file_id": "VIDEO", "filename": "video.mp4",
        "file_size": 100, "note": "",
    })
    monkeypatch.setattr(vds_bot, "PENDING", pending)
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: sent.append(text))

    vds_bot.mesaj_isle({
        "update_id": 321,
        "message": {"chat": {"id": 42}, "video": {"file_id": "VIDEO"}},
    })

    assert pending["321"]["type"] == "video"
    assert sent and "Videonu aldım" in sent[0]



def test_controlled_cancel_does_not_interrupt_a_running_stage(monkeypatch):
    manifest = {
        "session_id": "1" * 32, "revision": 10, "chat_id": "42",
        "status": "A_CALISIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

        def transition(self, *_args, **_kwargs):
            pytest.fail("Çalışan aşama iptal edilmemeli")

    class Scheduler:
        def has_active_manual_session_tasks(self, session_id):
            assert session_id == manifest["session_id"]
            return True

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), None, "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))

    vds_bot._controlled_cancel(42)

    assert manifest["status"] == "A_CALISIYOR"
    assert messages and "şu anda iptal etmedim" in messages[0]



def test_cover_error_approval_button_uses_current_artifact_token():
    digest = "c" * 64
    manifest = {"artifacts": {"cover": {"sha256": digest}}}
    token = vds_bot._approval_token(manifest, "cover")
    button = vds_bot._button("✅ Görseli onayla", "cov_ok", "a" * 32, token)
    assert token == "c" * 16
    assert button["callback_data"] == "ctl:cov_ok:" + ("a" * 32) + ":" + ("c" * 16)
    assert len(button["callback_data"].encode("utf-8")) <= 64
    pick = f"ctl:cov_pick:{'a' * 32}:{token}:4"
    assert pick == "ctl:cov_pick:" + ("a" * 32) + ":" + ("c" * 16) + ":4"
    assert len(pick.encode("utf-8")) <= 64



def test_controlled_cancel_defers_when_manual_session_task_is_queued_or_running(monkeypatch):
    manifest = {
        "session_id": "2" * 32, "revision": 11, "chat_id": "42",
        "status": "HIKAYE_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
    }
    messages = []

    class Store:
        def active_session(self, _chat_id):
            return manifest

        def transition(self, *_args, **_kwargs):
            pytest.fail("Aktif MANUEL işi varken oturum iptal edilmemeli")

    class Scheduler:
        def has_active_manual_session_tasks(self, session_id):
            assert session_id == manifest["session_id"]
            return True

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "_scheduler_components", lambda: (Scheduler(), None, "worker"))
    monkeypatch.setattr(vds_bot, "send", lambda _chat, text, **_kwargs: messages.append(text))
    vds_bot._controlled_cancel(42)

    assert manifest["status"] == "HIKAYE_BEKLIYOR"
    assert messages and "kuyrukta veya çalışan" in messages[0]



def test_script_approval_rejects_old_text_only_token_when_checkpoint_changes(monkeypatch):
    sid = "7" * 32
    text_hash = "a" * 64
    checkpoint_hash = "b" * 64
    manifest = {
        "session_id": sid, "revision": 12, "chat_id": "42",
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
        "artifacts": {
            "text": {"sha256": text_hash},
            "script_checkpoint": {"sha256": checkpoint_hash},
        },
    }
    responses = []

    class Store:
        def read(self, _session_id):
            return manifest

    class Flow:
        def __init__(self, _store):
            pass

        def approve_script(self, *_args):
            pytest.fail("Eski düz metin hash'i yeni konuşmacı yapısını onaylamamalı")

    from core import controlled_pipeline
    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda method, params=None, **_kwargs: responses.append((method, params)))
    monkeypatch.setattr(controlled_pipeline, "ControlledPipeline", Flow)

    # Eski düğme yalnızca düz metin hash'ini taşıyor; checkpoint hash'i farklı.
    vds_bot._controlled_callback({
        "id": "old-script-approval", "from": {"id": 42},
        "data": f"ctl:script_ok:{sid}:{text_hash[:16]}",
        "message": {"message_id": 91, "chat": {"id": 42, "type": "private"}, "from": {"id": 42}},
    })

    assert responses
    assert "eski" in responses[-1][1]["text"].lower()


def test_controlled_prompt_persists_exact_bot_message_id(monkeypatch):
    sid = "8" * 32
    manifest = {
        "session_id": sid,
        "revision": 2,
        "chat_id": "42",
        "status": "METIN_ONAYI_BEKLIYOR",
        "metadata": {"controlled_pipeline": True},
        "artifacts": {},
    }

    class Store:
        def read(self, _session_id):
            return dict(manifest)

        def set_interaction_state(self, _session_id, expected_revision, value, *, prompt_message_id=None):
            assert expected_revision == manifest["revision"]
            if value is None:
                manifest["metadata"].pop("awaiting_input", None)
                manifest["metadata"].pop("awaiting_input_message_id", None)
            else:
                manifest["metadata"]["awaiting_input"] = value
                if prompt_message_id is not None:
                    manifest["metadata"]["awaiting_input_message_id"] = prompt_message_id
            manifest["revision"] += 1
            return dict(manifest)

    monkeypatch.setattr(vds_bot, "_controlled_store", Store)
    monkeypatch.setattr(vds_bot, "chat_allowed", lambda _chat: True)
    monkeypatch.setattr(vds_bot, "api", lambda *_a, **_k: None)
    monkeypatch.setattr(vds_bot, "send", lambda *_a, **_k: {"message_id": 777})

    vds_bot._controlled_callback({
        "id": "prompt-callback", "from": {"id": 42},
        "data": f"ctl:script_ai:{sid}",
        "message": {"message_id": 55, "chat": {"id": 42, "type": "private"}, "from": {"id": 42}},
    })

    assert manifest["metadata"]["awaiting_input"] == "script_feedback"
    assert manifest["metadata"]["awaiting_input_message_id"] == 777


def test_pr69_callback_sender_identity_is_top_level_and_missing_sender_fails_closed():
    from telegram import vds_bot

    assert vds_bot._telegram_user_matches_owner(42, 42, "private", "") is True
    assert vds_bot._telegram_user_matches_owner(None, 42, "private", "") is False
    # A sender embedded only in callback.message is not callback_query.from.
    nested_message_sender = {"message": {"from": {"id": 42}, "chat": {"id": 42}}}
    assert vds_bot._telegram_user_matches_owner(
        nested_message_sender.get("from", {}).get("id"), 42, "private", "",
    ) is False

