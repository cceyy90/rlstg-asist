"""VDS Telegram botu (long polling).

Cloudflare Worker + GitHub Actions yerine geçer. Mevcut pipeline worker'ına
DOKUNMAZ: videoyu indirir, ton butonunu sorar, worker'ı alt süreç olarak
aynı ortam değişkenleriyle çalıştırır. İşler sırayla (kuyrukta) yürür.
"""
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.telegram_webhook_intake import _safe_filename  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
JOB_TIMEOUT_SECONDS = 30 * 60
IS_KLASORU_ONEKI = "rlstg_is_"
PENDING_TTL_SECONDS = 24 * 60 * 60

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
STATE = {"running": False}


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


def parse_message(message, update_id):
    """Mesajdan iş girdisini çıkarır; işlenecek bir şey yoksa None."""
    if message.get("video"):
        return {"type": "video", "file_id": message["video"]["file_id"],
                "filename": f"telegram_{update_id}.mp4",
                "note": str(message.get("caption") or "").strip()}
    doc = message.get("document") or {}
    if doc and str(doc.get("mime_type") or "").startswith("video/"):
        return {"type": "video", "file_id": doc["file_id"],
                "filename": doc.get("file_name") or f"telegram_{update_id}.mp4",
                "note": str(message.get("caption") or "").strip()}
    text = str(message.get("text") or "").strip()
    if text and text != "/start":
        return {"type": "text", "text": text}
    return None


def video_indir(file_id, hedef):
    info = api("getFile", {"file_id": file_id})
    url = f"https://api.telegram.org/file/bot{_token()}/{info['file_path']}"
    DATA_DIR.mkdir(exist_ok=True)
    with requests.get(url, stream=True, timeout=(10, 60)) as r:
        r.raise_for_status()
        with open(hedef, "wb") as fh:
            for parca in r.iter_content(chunk_size=1024 * 1024):
                fh.write(parca)


def job_calistir(job):
    chat_id = job["chat_id"]
    # Bu işin tüm geçici dosyaları (final video, sıkıştırılmış kopya, wav'lar) bu klasöre yazılır;
    # iş bitince klasör komple silinir (VDS diski dolmasın).
    is_klasoru = tempfile.mkdtemp(prefix=f"{IS_KLASORU_ONEKI}{job['update_id']}_")
    env = dict(os.environ)
    env.update({
        "TELEGRAM_CHAT_ID": str(chat_id),
        "TELEGRAM_UPDATE_ID": str(job["update_id"]),
        "CONTENT_TONE": job["tone"],
        "VIDEO_ANALYSIS_NOTE": job.get("note", ""),
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": is_klasoru,
    })
    env.pop("VIDEO_FILES", None)
    env.pop("TEXT_INPUT", None)
    video_yolu = None
    try:
        if job["type"] == "video":
            ad = f"{job['update_id']}_{_safe_filename(job['filename'])}"
            video_yolu = DATA_DIR / ad
            send(chat_id, "📥 Video indiriliyor...")
            video_indir(job["file_id"], video_yolu)
            env["VIDEO_FILES"] = video_yolu.as_posix()
        else:
            env["TEXT_INPUT"] = job["text"]
        sonuc = subprocess.run(
            [sys.executable, "-m", "telegram.telegram_pipeline_worker"],
            cwd=str(ROOT), env=env, timeout=JOB_TIMEOUT_SECONDS,
        )
        if sonuc.returncode != 0:
            send(chat_id, "❌ Reels pipeline bu çalışmada sonuç üretemedi.\n\nYeni bir video veya metin göndererek tekrar deneyebilirsin.")
    except subprocess.TimeoutExpired:
        send(chat_id, "❌ Pipeline 30 dakikada bitmedi, durduruldu. Tekrar deneyebilirsin.")
    except Exception as exc:
        log(f"İş hatası: {type(exc).__name__}: {exc}")
        send(chat_id, f"❌ İş başlatılamadı: {_scrub(str(exc))[:300]}\n\n(Telegram bot indirme sınırı 20 MB; daha büyük videolarda bu hata çıkar.)")
    finally:
        shutil.rmtree(is_klasoru, ignore_errors=True)
        if video_yolu is not None:
            try:
                video_yolu.unlink(missing_ok=True)
            except OSError:
                pass


def isci():
    while True:
        job = JOBS.get()
        STATE["running"] = True
        try:
            job_calistir(job)
        except Exception as exc:
            log(f"İşçi hatası: {type(exc).__name__}: {exc}")
        finally:
            STATE["running"] = False
            JOBS.task_done()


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
    girdi = parse_message(message, update["update_id"])
    if girdi is None:
        if message.get("text") == "/start":
            send(chat_id, "🤖 Reels Asistanı hazır.\n\n🎥 Video gönderirsen düzenleyip final videoyu üretirim.\n📝 Sadece metin gönderirsen ses + açıklama + başlık + Threads üretirim.\n\nVideoyu açıklamayla gönderebilirsin; açıklamadaki marka/model ve talepler tüm aşamalarda öncelikli kullanılır.")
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
    _token()
    DATA_DIR.mkdir(exist_ok=True)
    for eski in Path(tempfile.gettempdir()).glob(f"{IS_KLASORU_ONEKI}*"):
        shutil.rmtree(eski, ignore_errors=True)
    # Eski Cloudflare webhook'u açıksa getUpdates çalışmaz.
    api("deleteWebhook", {"drop_pending_updates": True})
    threading.Thread(target=isci, name="isci", daemon=True).start()
    log("VDS botu başladı (long polling).")
    offset = None
    while True:
        try:
            eski_bekleyenleri_temizle()
            params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            for update in api("getUpdates", params, timeout=70):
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
