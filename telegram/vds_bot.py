"""VDS Telegram botu (long polling).

Cloudflare Worker + GitHub Actions yerine geçer. Mevcut pipeline worker'ına
DOKUNMAZ: videoyu indirir, ton butonunu sorar, worker'ı alt süreç olarak
aynı ortam değişkenleriyle çalıştırır. İşler sırayla (kuyrukta) yürür.
"""
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import updateflow  # noqa: E402  (depo kökü: bot ile root güncelleyici arasındaki protokol)
from telegram.saglik import env_dosyasini_yukle  # noqa: E402
from telegram.telegram_webhook_intake import _safe_filename  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JOB_TIMEOUT_SECONDS = 30 * 60
# İş klasörü adı sahibinin PID'ini taşır: rlstg_is_<pid>_<update_id>_<rastgele>.
# Başlangıç temizliği yalnızca sahibi ÖLMÜŞ klasörlere dokunur; yaşayan bir bot
# örneğinin (aktif işin) dosyaları asla silinmez.
IS_KLASORU_ONEKI = "rlstg_is_"
PENDING_TTL_SECONDS = 24 * 60 * 60
# Sert kapanmada data/ altında kalan indirilmiş orijinaller için güvenli yaş sınırı.
ORIJINAL_TTL_SECONDS = 24 * 60 * 60
# Telegram HOSTED Bot API (api.telegram.org) getFile ile botların indirebildiği
# dosya sınırı 20 MB'tır. Bu bir kalite tercihi DEĞİL, indirme kısıtıdır; Local
# Bot API Server kullanılırsa kalkar (bu kod hosted API'yi kullanıyor).
TELEGRAM_INDIRME_MAKS_MB = 20
TELEGRAM_INDIRME_MAKS_BAYT = TELEGRAM_INDIRME_MAKS_MB * 1024 * 1024
# Botun kendi indirdiği dosya adı deseni: <update_id>_<dosya>.<video uzantısı>.
INDIRILEN_DOSYA_DESENI = re.compile(r"^\d+_.+\.(mp4|mov|webm|m4v|mkv|avi|3gp|mpeg|mpg)$", re.I)

TON_ETIKETLERI = {
    "eglence": "🎭 Eğlence Ağırlıklı",
    "dengeli": "⚖️ Dengeli",
    "bilgi": "🧠 Bilgi Ağırlıklı",
    "teknik": "📊 Teknik / Detaylı",
}
KLAVYE = {"inline_keyboard": [
    [{"text": "🎭 Eğlenceli", "callback_data": "mode:eglence:{id}"},
     {"text": "⚖️ Dengeli", "callback_data": "mode:dengeli:{id}"}],
    [{"text": "🧠 Bilgi Ağırlıklı", "callback_data": "mode:bilgi:{id}"},
     {"text": "📊 Teknik / Detaylı", "callback_data": "mode:teknik:{id}"}],
]}

PENDING = {}
PENDING_LOCK = threading.Lock()
JOBS = queue.Queue()
STATE = {"running": False, "paused": False}
WORK_LOCK = threading.RLock()


def _token():
    return os.environ["TELEGRAM_BOT_TOKEN"]


def _scrub(metin):
    ham = str(metin or "")
    try:
        ham = ham.replace(_token(), "bot***")
    except Exception:
        pass
    return ham


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {_scrub(msg)}", flush=True)


def api(method, params=None, timeout=60):
    r = requests.post(f"https://api.telegram.org/bot{_token()}/{method}", json=params or {}, timeout=timeout)
    try:
        data = r.json()
    except Exception:
        raise RuntimeError(f"{method}: HTTP {r.status_code}")
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def send(chat_id, text, **extra):
    try:
        return api("sendMessage", {"chat_id": chat_id, "text": text[:4096], **extra})
    except Exception as exc:
        log(f"sendMessage hatası: {exc}")
        return None


def edit(chat_id, message_id, text):
    try:
        api("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text[:4096]})
    except Exception as exc:
        log(f"editMessageText hatası: {exc}")


def allowed_chats():
    ham = os.environ.get("ALLOWED_CHAT_IDS", "").strip()
    return {x.strip() for x in ham.split(",") if x.strip()} if ham else None


def chat_allowed(chat_id):
    izinli = allowed_chats()
    return izinli is None or str(chat_id) in izinli


# --- Operasyon komutları: /guncelle, /restart, /surum ------------------------
# Güncelleme MİMARİSİ: bot yalnızca doğrulanmış bir istek dosyası yazar; kodu
# root systemd oneshot servisi (rlstg-update.service) değiştirir. Bot, yeni
# sürüm hazırlanırken çalışmaya devam eder; sonuç updateflow/status.json
# üzerinden Telegram'a bildirilir.

KOMUT_YARDIM = (
    "🤖 Reels Asistanı hazır.\n\n"
    "🎥 Video gönderirsen düzenleyip final videoyu üretirim.\n"
    "📝 Sadece metin gönderirsen ses + açıklama + başlık + Threads üretirim.\n\n"
    "Komutlar:\n"
    "/guncelle — GitHub main'deki son sürüme güvenli güncelleme\n"
    "/restart — Servisi yeniden başlatır (güncelleme yapmaz)\n"
    "/surum — Çalışan sürüm bilgisi\n\n"
    "Videoyu açıklamayla gönderebilirsin; açıklamadaki marka/model ve talepler "
    "tüm aşamalarda öncelikli kullanılır."
)


def komut_adi(message):
    """/komut veya /komut@BotAdi metninden sabit komut adını çıkarır (yoksa None)."""
    metin = str(message.get("text") or "").strip()
    if not metin.startswith("/"):
        return None
    ad = metin.split(maxsplit=1)[0][1:].split("@", 1)[0].lower()
    return ad if ad in {"start", "guncelle", "restart", "surum", "yardim"} else None


def _calisan_surum():
    release = ROOT.resolve()
    if release.parent.name == "releases" and re.fullmatch(r"[0-9a-f]{40}", release.name):
        return release.name[:7]
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"], cwd=str(ROOT),
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def surum_metni():
    surum = _calisan_surum() or "bilinmiyor"
    durum = updateflow.read_status() or {}
    satirlar = [f"🧩 Çalışan sürüm: {surum}"]
    if durum.get("status") and durum.get("request_id"):
        satirlar.append(f"Son güncelleme: {durum.get('status')} — "
                        f"{str(durum.get('message') or '')[:200]}")
    if updateflow.update_pending():
        satirlar.append("⚠️ Bekleyen bir güncelleme/kurtarma işlemi var.")
    return "\n".join(satirlar)


def _bot_mesgul():
    """Kuyrukta veya çalışmakta iş var mı? (güncelleme güvenli drain için)"""
    return bool(STATE.get("running")) or JOBS.qsize() > 0


def _guncelleme_duyurusu():
    """Açılışta yarım kalmış güncelleme varsa istek sahibine kısa not düşer."""
    durum = updateflow.read_status() or {}
    try:
        chat_id = int(durum.get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID") or 0)
    except (TypeError, ValueError):
        chat_id = 0
    if chat_id and updateflow.update_pending():
        send(chat_id, "⏳ Bir güncelleme/kurtarma işlemi sürüyor; sonucu buraya yazacağım.")


def _checkpoint_yanitla(log_ekle=None):
    """Güncelleyicinin checkpoint isteğini YALNIZCA iş yokken onaylar.

    Bot çalışmaya devam eder; onay, servisin kontrollü durdurulmasından önce
    hiçbir videonun yarıda kesilmediğini kanıtlar. Onaylanamazsa güncelleyici
    servisi durdurmaz ve güncelleme yapılmaz.
    """
    with WORK_LOCK:
        istek = updateflow.read_checkpoint_request()
        if not istek:
            STATE["paused"] = False
            return
        request_id = istek["request_id"]
        if updateflow.read_checkpoint_result(request_id):
            return
        # Aktif işin bitmesini bekle; kuyruktan yeni iş alma aynı kilitle korunur.
        if _bot_mesgul():
            return
        STATE["paused"] = True
        if not updateflow.write_checkpoint_result(
                request_id, "succeeded", "Aktif iş yok; worker duraklatıldı."):
            STATE["paused"] = False


def guncelle_komutu(chat_id, sender_id):
    if not chat_allowed(chat_id):
        # Yetkisiz sohbet: istek dosyasına HİÇ dokunulmaz.
        send(chat_id, "⛔ Bu bot yalnızca yetkili sohbetlerde çalışır.")
        return
    # Telegram'da aynı istek iki kez işlenirse ikinci kez iş açılmasın.
    uid = f"guncelle:{chat_id}:{time.time():.0f}"
    with PENDING_LOCK:
        tekrar = any(k.startswith("guncelle:") and time.time() - v["created"] < 120
                     for k, v in PENDING.items())
        PENDING[uid] = {"created": time.time()}
    if tekrar:
        send(chat_id, "⏳ Bir güncelleme isteği zaten alındı; sonucunu bekleyin.")
        return
    basarili, mesaj, _ = updateflow.enqueue_update(chat_id, sender_id)
    if basarili:
        send(chat_id, f"🔄 {mesaj}\n\nYeni sürüm hazırlanırken bot çalışmaya devam eder. "
                      "Sonucu buraya yazacağım.")
    else:
        send(chat_id, f"⛔ Güncelleme başlatılamadı: {mesaj}")


def restart_komutu(chat_id):
    """/restart: yalnızca servisi yeniden başlatır; güncelleme YAPMAZ."""
    if not chat_allowed(chat_id):
        send(chat_id, "⛔ Bu bot yalnızca yetkili sohbetlerde çalışır.")
        return
    kilit, hata = updateflow.try_acquire_maintenance_lock()
    if kilit is None:
        send(chat_id, f"⛔ Yeniden başlatılamadı: {hata}")
        return
    try:
        with WORK_LOCK:
            if _bot_mesgul():
                send(chat_id, "⏳ Şu an bir video işi çalışıyor; yarıda kesmemek için "
                              "yeniden başlatma yapılmadı. İş bitince tekrar dene.")
                return
            send(chat_id, "🔄 Bot yeniden başlatılıyor (güncelleme yapılmaz)...")
            sonuc = subprocess.run(
                ["sudo", "-n", "/usr/bin/systemctl", "--no-block", "restart", "rlstg-bot.service"],
                capture_output=True, text=True, timeout=60,
            )
            if sonuc.returncode != 0:
                send(chat_id, "❌ Bot yeniden başlatılamadı; sunucu günlüklerini denetleyin.")
    finally:
        updateflow.release_maintenance_lock(kilit)


def komut_isle(message, chat_id):
    ad = komut_adi(message)
    if ad is None:
        return False
    if ad in {"start", "yardim"}:
        send(chat_id, KOMUT_YARDIM)
    elif ad == "surum":
        send(chat_id, surum_metni())
    elif ad == "guncelle":
        guncelle_komutu(chat_id, (message.get("from") or {}).get("id") or chat_id)
    elif ad == "restart":
        restart_komutu(chat_id)
    return True


def _systemd_bildir(mesaj):
    """systemd Type=notify soketine minimal bildirim; soket yoksa sessiz geçer."""
    adres = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not adres:
        return False
    if adres.startswith("@"):
        adres = "\0" + adres[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as kanal:
            kanal.connect(adres)
            kanal.sendall(mesaj.encode("utf-8"))
        return True
    except OSError:
        return False


class TelegramDosyaLimiti(RuntimeError):
    """Hosted Bot API 20 MB getFile sınırı aşıldı (video indirilemez)."""


def indirme_limiti_mesaji(boyut_mb=None):
    boyut = f"Video {boyut_mb:.1f} MB. " if boyut_mb else ""
    return (f"❌ {boyut}Telegram hosted Bot API'nin getFile indirme sınırı "
            f"{TELEGRAM_INDIRME_MAKS_MB} MB; bu video indirilemez.\n\n"
            "Bu bir kalite ayarı değil, api.telegram.org indirme kısıtıdır. "
            "Videoyu kısaltıp/çözünürlüğünü düşürüp tekrar gönderebilirsin. "
            "(Telegram Local Bot API Server ile bu sınır kalkar.)")


def _indirme_hatasi_mesaji(exc):
    """Hatayı GERÇEK içeriğine göre sınıflandırır; her hatayı 20 MB'a bağlamaz."""
    metin = str(exc or "")
    if "too big" in metin.lower():
        return indirme_limiti_mesaji()
    return f"❌ Video indirilemedi: {_scrub(metin)[:300]}"


def _indirme_boyutunu_dogrula(file_size):
    """İndirmeden ÖNCE boyut kontrolü (Telegram mesajındaki file_size)."""
    try:
        boyut = int(file_size or 0)
    except (TypeError, ValueError):
        boyut = 0
    if boyut > TELEGRAM_INDIRME_MAKS_BAYT:
        raise TelegramDosyaLimiti(indirme_limiti_mesaji(boyut / (1024 * 1024)))


def parse_message(message, update_id):
    """Mesajdan iş girdisini çıkarır; işlenecek bir şey yoksa None."""
    if message.get("video"):
        video = message["video"]
        return {"type": "video", "file_id": video["file_id"],
                "filename": f"telegram_{update_id}.mp4",
                "file_size": int(video.get("file_size") or 0),
                "note": str(message.get("caption") or "").strip()}
    doc = message.get("document") or {}
    if doc and str(doc.get("mime_type") or "").startswith("video/"):
        return {"type": "video", "file_id": doc["file_id"],
                "filename": doc.get("file_name") or f"telegram_{update_id}.mp4",
                "file_size": int(doc.get("file_size") or 0),
                "note": str(message.get("caption") or "").strip()}
    text = str(message.get("text") or "").strip()
    if text and text != "/start":
        return {"type": "text", "text": text}
    return None


def video_indir(file_id, hedef):
    info = api("getFile", {"file_id": file_id})
    # Telegram getFile yanıtı da boyut verir: indirmeye başlamadan kontrol et.
    try:
        bildirilen = int(info.get("file_size") or 0)
    except (TypeError, ValueError):
        bildirilen = 0
    if bildirilen > TELEGRAM_INDIRME_MAKS_BAYT:
        raise TelegramDosyaLimiti(indirme_limiti_mesaji(bildirilen / (1024 * 1024)))
    url = f"https://api.telegram.org/file/bot{_token()}/{info['file_path']}"
    DATA_DIR.mkdir(exist_ok=True)
    yazilan = 0
    with requests.get(url, stream=True, timeout=(10, 60)) as r:
        r.raise_for_status()
        with open(hedef, "wb") as fh:
            for parca in r.iter_content(chunk_size=1024 * 1024):
                yazilan += len(parca)
                if yazilan > TELEGRAM_INDIRME_MAKS_BAYT:
                    # Beklenmedik durum: yarım dosya bırakma.
                    fh.close()
                    raise TelegramDosyaLimiti(indirme_limiti_mesaji(yazilan / (1024 * 1024)))
                fh.write(parca)


def _pid_yasiyor(pid):
    """PID gerçekten çalışıyor mu? Zombi süreç 'ölü' sayılır."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
            durum = fh.read().rsplit(")", 1)[-1].split()[0]
        if durum == "Z":
            return False
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


_ONEK_PARCALARI = IS_KLASORU_ONEKI.rstrip("_").split("_")  # ["rlstg", "is"]


def _is_klasoru_pid(klasor_adi):
    """rlstg_is_<pid>_<update_id>_<rastgele> → pid (ad beklenen biçimde değilse None)."""
    parcalar = str(klasor_adi).split("_")
    n = len(_ONEK_PARCALARI)
    if len(parcalar) < n + 2 or parcalar[:n] != _ONEK_PARCALARI:
        return None
    try:
        return int(parcalar[n])
    except ValueError:
        return None


def _bot_sureci_mi(pid):
    """PID bu botun süreci mi? PID yeniden kullanımını ayırt eder.

    Dönüş: True / False; /proc okunamıyorsa None (bilinmiyor → temkinli davran).
    """
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            komut = fh.read().decode("utf-8", "ignore")
    except (OSError, ValueError):
        return None
    if not komut:
        return None
    return "vds_bot" in komut


def _son_etkinlik(klasor):
    """Klasörün ve doğrudan içindeki dosyaların en yeni değişiklik zamanı (epoch)."""
    try:
        son = klasor.stat().st_mtime
    except OSError:
        return 0.0
    try:
        for cocuk in klasor.iterdir():
            try:
                son = max(son, cocuk.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        return son
    return son


def _eski_is_klasorlerini_temizle(log_ekle=None, simdi=None):
    """Yalnızca KANITLANMIŞ eski iş klasörlerini siler.

    Kural: bir klasör ancak (a) sahibi çalışan BOTUMUZ değilse (ya da PID ölü /
    PID başka bir sürece ait — yeniden kullanım) VE (b) 2×JOB_TIMEOUT'tan uzun
    süredir hiçbir etkinlik yoksa silinir. (b) kuralı, bot sert kapatıldığında
    sahipsiz kalan worker'ın hâlâ yazdığı klasörü korur.
    """
    silinen = []
    simdi = time.time() if simdi is None else simdi
    try:
        adaylar = list(Path(tempfile.gettempdir()).glob(f"{IS_KLASORU_ONEKI}*"))
    except OSError:
        return silinen
    for eski in adaylar:
        try:
            pid = _is_klasoru_pid(eski.name)
            if pid is not None and _pid_yasiyor(pid) and _bot_sureci_mi(pid) is not False:
                continue  # çalışan botumuzun (veya PID'i bilinmeyen) aktif işi
            if simdi - _son_etkinlik(eski) < JOB_TIMEOUT_SECONDS * 2:
                continue  # yakın zamanda kullanılmış: yetim worker olabilir
            shutil.rmtree(eski, ignore_errors=True)
            silinen.append(eski.name)
        except OSError:
            continue
    if silinen and callable(log_ekle):
        log_ekle(f"🧹 Eski iş klasörleri temizlendi ({len(silinen)}): {', '.join(silinen[:5])}")
    return silinen


def _eski_orijinal_videolari_temizle(log_ekle=None, simdi=None):
    """Sert kapanma sonrası data/ altında kalan indirilmiş orijinalleri siler.

    Yalnızca vds_bot'un kendi indirme biçimindeki (<update_id>_<dosya>) ve
    ORIJINAL_TTL_SECONDS'ten eski dosyalara dokunur: aktif işin dosyası yeni
    olduğu için korunur.
    """
    silinen = []
    simdi = time.time() if simdi is None else simdi
    try:
        adaylar = list(DATA_DIR.glob("[0-9]*_*"))
    except OSError:
        return silinen
    for eski in adaylar:
        try:
            if not eski.is_file():
                continue
            # Yalnızca botun kendi indirme biçimi: <update_id>_<dosya>.<video uzantısı>.
            # data/ altındaki ilgisiz sayısal önekli dosyalar korunur.
            if not INDIRILEN_DOSYA_DESENI.match(eski.name):
                continue
            if simdi - eski.stat().st_mtime < ORIJINAL_TTL_SECONDS:
                continue
            eski.unlink(missing_ok=True)
            silinen.append(eski.name)
        except OSError:
            continue
    if silinen and callable(log_ekle):
        log_ekle(f"🧹 Eski giriş videoları temizlendi ({len(silinen)}): {', '.join(silinen[:5])}")
    return silinen


def _surec_grubunu_sonlandir(proc, bekleme=10):
    """Worker'ı VE onun başlattığı FFmpeg alt süreçlerini sonlandırır.

    `Popen.kill()` yalnızca doğrudan çocuğu öldürür: FFmpeg sahipsiz kalıp
    (PPID 1) silinmiş dosyalara yazmaya ve CPU tüketmeye devam ediyordu.
    Bu yüzden worker kendi süreç grubunda başlatılır ve grup bütünü öldürülür.

    DİKKAT: ana worker SIGTERM'i alınca hemen çıkabilir. Bu, gruptaki diğer
    süreçlerin (SIGTERM'i yok sayan FFmpeg/sarmalayıcı) öldüğü anlamına
    GELMEZ; bu yüzden lider çıksa bile gruba SIGKILL gönderilir. Grup kimliği,
    grubun üyeleri varken PID olarak yeniden kullanılamaz (start_new_session=True
    → pgid == worker PID), bu nedenle killpg güvenlidir.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=bekleme)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass


def _worker_calistir(env, timeout=None, komut=None):
    """Worker'ı AYRI süreç grubunda çalıştırır; timeout'ta grubun tamamını öldürür."""
    timeout = JOB_TIMEOUT_SECONDS if timeout is None else timeout
    komut = komut or [sys.executable, "-m", "telegram.telegram_pipeline_worker"]
    proc = subprocess.Popen(
        komut, cwd=str(ROOT), env=env, start_new_session=True,
    )
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _surec_grubunu_sonlandir(proc)
        raise


def job_calistir(job):
    chat_id = job["chat_id"]
    # Bu işin tüm geçici dosyaları (final video, sıkıştırılmış kopya, wav'lar,
    # Gemini analiz kopyası) bu klasöre yazılır; iş bitince klasör silinir.
    # Klasör adı sahibinin PID'ini taşır (güvenli başlangıç temizliği için).
    try:
        is_klasoru = Path(tempfile.mkdtemp(prefix=f"{IS_KLASORU_ONEKI}{os.getpid()}_{job['update_id']}_"))
    except OSError as exc:
        log(f"Geçici klasör oluşturulamadı: {type(exc).__name__}: {exc}")
        send(chat_id, "❌ Geçici çalışma klasörü oluşturulamadı (VDS diski dolu olabilir).\n\n"
                      "Yer açıldıktan sonra videoyu tekrar gönderebilirsin.")
        return
    env = dict(os.environ)
    env.update({
        "TELEGRAM_CHAT_ID": str(chat_id),
        "TELEGRAM_UPDATE_ID": str(job["update_id"]),
        "CONTENT_TONE": job["tone"],
        "VIDEO_ANALYSIS_NOTE": job.get("note", ""),
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": str(is_klasoru),
    })
    env.pop("VIDEO_FILES", None)
    env.pop("TEXT_INPUT", None)
    video_yolu = None
    try:
        if job["type"] == "video":
            ad = f"{job['update_id']}_{_safe_filename(job['filename'])}"
            video_yolu = DATA_DIR / ad
            # Mesajdaki file_size varsa indirmeye başlamadan sınırı kontrol et
            # (TelegramDosyaLimiti aşağıdaki except bloğunda kullanıcıya iletilir).
            _indirme_boyutunu_dogrula(job.get("file_size"))
            send(chat_id, "📥 Video indiriliyor...")
            video_indir(job["file_id"], video_yolu)
            env["VIDEO_FILES"] = video_yolu.as_posix()
        else:
            env["TEXT_INPUT"] = job["text"]
        kod = _worker_calistir(env)
        if kod != 0:
            send(chat_id, "❌ Reels pipeline bu çalışmada sonuç üretemedi.\n\nYeni bir video veya metin göndererek tekrar deneyebilirsin.")
    except subprocess.TimeoutExpired:
        send(chat_id, "❌ Pipeline 30 dakikada bitmedi, durduruldu. Tekrar deneyebilirsin.")
    except TelegramDosyaLimiti as exc:
        log(f"İndirme limiti: {exc}")
        send(chat_id, str(exc))
    except Exception as exc:
        log(f"İş hatası: {type(exc).__name__}: {exc}")
        # Her hatayı 20 MB sınırına bağlamıyoruz; gerçek hata metni kullanıcıya gider.
        send(chat_id, _indirme_hatasi_mesaji(exc) if job["type"] == "video"
             else f"❌ İş başlatılamadı: {_scrub(str(exc))[:300]}")
    finally:
        shutil.rmtree(is_klasoru, ignore_errors=True)
        if video_yolu is not None:
            try:
                video_yolu.unlink(missing_ok=True)
            except OSError:
                pass


def _siradaki_is():
    """Checkpoint onayı ile dequeue/running geçişi tek kritik bölgedir."""
    with WORK_LOCK:
        _checkpoint_yanitla(log)
        if STATE.get("paused"):
            return None
        try:
            job = JOBS.get_nowait()
        except queue.Empty:
            return None
        STATE["running"] = True
        return job


def isci():
    while True:
        job = _siradaki_is()
        if job is None:
            time.sleep(0.1)
            continue
        try:
            job_calistir(job)
        except Exception as exc:
            log(f"İşçi hatası: {type(exc).__name__}: {exc}")
        finally:
            with WORK_LOCK:
                STATE["running"] = False
                JOBS.task_done()
                _checkpoint_yanitla(log)


def eski_bekleyenleri_temizle():
    sinir = time.time() - PENDING_TTL_SECONDS
    with PENDING_LOCK:
        for anahtar in [k for k, v in PENDING.items() if v["created"] < sinir]:
            PENDING.pop(anahtar, None)


def mesaj_isle(update):
    message = update.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if not chat_id:
        return
    if not chat_allowed(chat_id):
        send(chat_id, "⛔ Bu bot yalnızca yetkili sohbetlerde çalışır.")
        return
    # Sabit komutlar (/start, /guncelle, /restart, /surum) pipeline'a GİRMEZ.
    if komut_isle(message, chat_id):
        return
    girdi = parse_message(message, update["update_id"])
    if girdi is None:
        return
    uid = str(update["update_id"])
    with PENDING_LOCK:
        PENDING[uid] = {**girdi, "chat_id": chat_id, "update_id": uid, "created": time.time()}
    if girdi["type"] == "video":
        intro = "📥 Videonu aldım."
        if girdi["note"]:
            intro += f"\n📝 Video açıklamasını analiz notu olarak aldım: {girdi['note']}"
    else:
        intro = "📝 Metnini aldım."
    kb = {"inline_keyboard": [[{**b, "callback_data": b["callback_data"].format(id=uid)} for b in satir] for satir in KLAVYE["inline_keyboard"]]}
    send(chat_id, f"{intro}\n\n🎯 İçerik türünü seç:", reply_markup=kb)


def buton_isle(callback):
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    message_id = (callback.get("message") or {}).get("message_id")
    veri = str(callback.get("data") or "").split(":")
    cb_id = callback.get("id")
    if not chat_id or len(veri) != 3 or veri[0] != "mode" or veri[1] not in TON_ETIKETLERI or not chat_allowed(chat_id):
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Geçersiz seçim."})
        except Exception:
            pass
        return
    with PENDING_LOCK:
        bekleyen = PENDING.pop(veri[2], None)
    if bekleyen is None:
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Bu girdi artık yok; tekrar gönder."})
        except Exception:
            pass
        return
    ton = veri[1]
    bekleyen["tone"] = ton
    sira = JOBS.qsize() + (1 if STATE["running"] else 0)
    durum = "⏳ Reels pipeline başlatılıyor..." if sira == 0 else f"⏳ Kuyrukta, önünde {sira} iş var."
    try:
        api("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"{TON_ETIKETLERI[ton]} seçildi."})
    except Exception:
        pass
    edit(chat_id, message_id, f"🎯 İçerik türü: {TON_ETIKETLERI[ton]}\n\n{durum}")
    JOBS.put(bekleyen)


def main():
    # Servis olarak çalışırken ortam systemd'den gelir; SSH ile elle
    # başlatmada /etc/rlstg.env okunur (tanımlı değişkenler ezilmez).
    env_dosyasini_yukle()
    _token()
    DATA_DIR.mkdir(exist_ok=True)
    # Yalnızca sahibi ölmüş klasörler silinir; başka bir örneğin aktif işi korunur.
    _eski_is_klasorlerini_temizle(log)
    _eski_orijinal_videolari_temizle(log)
    # Eski Cloudflare webhook'u açıksa getUpdates çalışmaz.
    api("deleteWebhook", {"drop_pending_updates": False})
    threading.Thread(target=isci, name="isci", daemon=True).start()
    log("VDS botu başladı (long polling).")
    hazir = False
    _guncelleme_duyurusu()
    offset = None
    while True:
        try:
            # Güncelleyici beklerken checkpoint'i onayla/reddet (iş yokken onay).
            try:
                _checkpoint_yanitla(log)
            except Exception as exc:
                log(f"Checkpoint hatası: {type(exc).__name__}: {exc}")
            # Güncelleme sonucu Telegram'a gidene kadar periyodik olarak denenir.
            try:
                updateflow.notify_pending(send)
            except Exception as exc:
                log(f"Güncelleme bildirimi hatası: {type(exc).__name__}: {exc}")
            eski_bekleyenleri_temizle()
            if STATE.get("paused"):
                time.sleep(0.1)
                continue
            params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            updates = api("getUpdates", params, timeout=70)
            if not hazir:
                _systemd_bildir("READY=1\nSTATUS=Telegram getUpdates bağlantısı doğrulandı")
                hazir = True
            for update in updates:
                with WORK_LOCK:
                    # Checkpoint onayıyla yeni işi kuyruğa koyma da yarışamaz.
                    # İşlenmeyen Telegram update offset'i ilerletilmez.
                    if STATE.get("paused"):
                        break
                    offset = update["update_id"] + 1
                    try:
                        if update.get("callback_query"):
                            buton_isle(update["callback_query"])
                        else:
                            mesaj_isle(update)
                    except Exception as exc:
                        log(f"Update hatası: {type(exc).__name__}: {exc}")
        except Exception as exc:
            log(f"Polling hatası: {type(exc).__name__}: {exc}")
            time.sleep(5)


if __name__ == "__main__":
    main()
