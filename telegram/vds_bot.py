"""VDS Telegram botu (long polling).

Cloudflare Worker + GitHub Actions yerine geçer. Mevcut Reels üretim
pipeline'ını değiştirmeden girdiyi kalıcı AUTO kuyruğuna alır ve tek worker
olarak alt süreçte çalıştırır. İşler sırayla yürür.
"""
import errno
import fcntl
import hashlib
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from telegram.telegram_webhook_intake import _safe_filename  # noqa: E402
from core import disk_guard  # noqa: E402
from core.production_scheduler import ProductionScheduler, LeaseError, TaskNotFound  # noqa: E402
from telegram.delivery_ledger import (  # noqa: E402
    DeliveryLedger, PendingInputStore, TaskPayloadStore,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
TASK_QUEUE_ROOT = DATA_DIR / "production_queue"


def _env_int(ad, varsayilan):
    """Ortam değişkenini güvenli biçimde tam sayıya çevirir (hatalıysa varsayılan)."""
    ham = str(os.environ.get(ad, "") or "").strip()
    if not ham:
        return int(varsayilan)
    try:
        return int(ham)
    except ValueError:
        return int(varsayilan)


SCHEDULER_LEASE_SECONDS = 180.0
# P1-3: iki AYRI yürütme slotu — 1 AUTO + 1 MANUEL. AUTO için 1 slot rezerve
# edilir (auto_reserved_slots=1), MANUEL en fazla 1 slot kullanabilir. Böylece
# çalışan bir hafif MANUEL aşaması AUTO'yu beklemez; AUTO tarafında ise TEK talep
# eden (claim) döngü olduğu için aynı anda en fazla bir AUTO üretimi çalışır.
SCHEDULER_MAX_CONCURRENT = 2
SCHEDULER_AUTO_REZERV_SLOT = 1
# MANUEL alt süreçleri düşük CPU önceliğiyle (nice) çalışır: çakışma anında CPU
# payı AUTO üretiminde kalır. 0 = kapalı. (FFmpeg/görüntü parametreleri DEĞİŞMEZ.)
MANUEL_NICE_SEC = max(0, min(19, _env_int("RLSTG_MANUEL_NICE", 10)))
# MANUEL yeni aşama, yalnızca sistemde yeterli boş RAM varsa başlatılır; AUTO'ya
# kaynak baskısı oluşturulmaz. 0 = kontrol kapalı.
MANUEL_MIN_BOS_RAM_MB = max(0, _env_int("RLSTG_MANUEL_MIN_BOS_RAM_MB", 1024))
MANUEL_KAYNAK_BEKLEME_SECONDS = 15.0
# AĞIR RENDER MUTEX'I (P1-3/AUTO koruması):
# Ölçüm (2 vCPU, tek çekirdeğe pinlenmiş gerçek FFmpeg/x264): AUTO tek başına
# 0,73 s; yanında nice(10) MANUEL render varken 1,05 s (AUTO %+45), nice(0)
# iken 1,77 s (AUTO %+143). Yani eş zamanlı iki AĞIR render, AUTO'nun hızını
# ölçülebilir biçimde düşürüyor. Bu yüzden yalnız HAFİF MANUEL aşamaları (A/B/C:
# model/API ağırlıklı) AUTO ile paralel çalışır; MANUEL Stage E (video render)
# ile AUTO asla aynı anda çalışmaz. Böylece "gereksiz bekleme" kalkar, AUTO'nun
# hızı/kalitesi korunur. RLSTG_AGIR_RENDER_PARALELLIK=1 ile bilinçli olarak
# açılabilir (o durumda ölçülen AUTO yavaşlaması kabul edilir).
#
# Kilit SÜREÇ İÇİ (threading) ve SÜREÇLER ARASI (fcntl.flock) koruma sağlar:
# aynı VDS'te ikinci bir bot süreci başlarsa da iki AĞIR render çakışmaz.
# ``acquire()`` kısmi kilit bırakmaz; ``release()`` çekirdek tarafından da
# serbest bırakılır (süreç çökse bile kilit asılı kalmaz).
AGIR_RENDER_KILIT_YOLU = DATA_DIR / "agir_render.lock"
# Kilit bırakıldığında bekleyenleri uyandırır (zamanlayıcıya bağlı kalmadan).
AGIR_RENDER_BOSALDI = threading.Event()
# MANUEL Stage E kuyruğa alınırken ve slot "sıradaki iş ağır mı" kararını
# verirken AYNI kilit tutulur: tarama ile görev sahiplenme arasına yeni bir
# Stage E işi giremez (P1-3 yarışının kök nedeni buydu).
AGIR_KOORDINASYON_KILIDI = threading.Lock()
# Görev sahiplenildikten sonra kilidin kesinleşmesi için en fazla bekleme
# süresi; bu süre içinde kilit alınamazsa görev kayıpsız biçimde kuyruğa döner.
AGIR_KILIT_BEKLEME_SECONDS = 120.0


class _AgirRenderKilidi:
    """Ağır render mutex'i: süreç içi + süreçler arası (flock) koruma.

    * Aynı süreçteki iki slot: ``threading.Lock``.
    * Birden fazla bot süreci: ``<DATA_DIR>/agir_render.lock`` üzerinde
      ``LOCK_EX``. Kilit dosyası yalnızca kilit amacıyla açılır; içine yazılmaz.
    * ``fcntl`` yoksa (Windows) yalnız süreç içi koruma vardır ve bu durum bir
      kez loglanır (VDS Linux'tur; tek süreç varsayımı böylece belgelenmiş olur).
    * ``threading.Lock`` ile aynı arayüz: ``acquire(blocking=False)`` /
      ``release()`` / ``locked()``.
    """

    # Aynı hata saniyede bir tekrarlanır (boş AUTO döngüsü) — log spam'i olmasın
    # diye açıklama en fazla bu aralıkla yazılır.
    UYARI_ARALIGI_SECONDS = 60.0

    def __init__(self, yol=None):
        self._ic = threading.Lock()
        self._yol = Path(yol) if yol is not None else AGIR_RENDER_KILIT_YOLU
        self._fd = None
        self._son_uyari = None

    def _uyar(self, metin):
        """Uyarıyı yazar; LOG HATASI kilit kararını asla etkilemez (P3-4).

        Kilit hatası sırasında ``log()`` da hata verirse eskiden istisna
        yukarıya sızıp süreç içi kilidi tutulu bırakabiliyordu. Artık loglama
        hatası yutulur: karar (fail-closed) değişmez, kilit serbest kalır.
        """
        try:
            su_an = time.monotonic()
            if self._son_uyari is None or su_an - self._son_uyari >= self.UYARI_ARALIGI_SECONDS:
                self._son_uyari = su_an
                log(metin)
        except Exception:
            pass

    def _flock_al(self):
        """Süreçler arası kilidi alır; alınamazsa False (kısmi kilit yok).

        FAIL-CLOSED: kilit dosyası açılamıyor ya da ``flock`` hata veriyorsa
        kilit ALINMIŞ SAYILMAZ. Ağır render (AUTO pipeline / MANUEL Stage E)
        kilit kanıtlanmadan başlatılmaz; çağıranlar mevcut güvenli bekleme ve
        yeniden kuyruğa alma yolunu kullanır. Sessiz fail-open YOK.
        """
        try:
            # Kilit dizini yoksa oluşturulur (taze kurulum). Oluşturulamıyorsa
            # aşağıdaki except devreye girer ve kilit ALINMAZ.
            self._yol.parent.mkdir(parents=True, exist_ok=True)
            dosya = os.open(str(self._yol), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            self._uyar(f"⚠️ Ağır render kilit dosyası açılamadı "
                       f"({type(exc).__name__}); ağır render başlatılmayacak.")
            return False
        try:
            fcntl.flock(dosya, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # Kilit başka slot/süreçte olabilir: normal "meşgul" durumu. Dosya
            # tanımlayıcısı kapatılır, kısmi kilit bırakılmaz.
            os.close(dosya)
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                # Beklenen "meşgul" kodları dışındaki hatalar görünür olmalı.
                self._uyar(f"⚠️ Ağır render kilidi alınamadı "
                           f"({type(exc).__name__}, errno={exc.errno}); "
                           "ağır render başlatılmayacak.")
            return False
        self._fd = dosya
        return True

    def acquire(self, blocking=True, timeout=None):
        if timeout is not None:
            alindi = self._ic.acquire(timeout=timeout)
        else:
            alindi = self._ic.acquire(blocking=blocking)
        if not alindi:
            return False
        try:
            flock_alindi = self._flock_al()
        except BaseException:
            # Beklenmeyen hata (ör. loglama): süreç içi kilit TUTULU BIRAKILMAZ,
            # ağır render başlatılmaz (fail-closed) — kilit yeniden kullanılabilir.
            try:
                self._ic.release()
            except RuntimeError:
                pass
            return False
        if not flock_alindi:
            try:
                self._ic.release()
            except RuntimeError:
                pass
            return False
        AGIR_RENDER_BOSALDI.clear()
        return True

    def release(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            self._ic.release()
        except RuntimeError:
            pass
        AGIR_RENDER_BOSALDI.set()

    def locked(self):
        return self._ic.locked()


AGIR_RENDER_KILIDI = _AgirRenderKilidi()
AGIR_RENDER_PARALELLIK = str(
    os.environ.get("RLSTG_AGIR_RENDER_PARALELLIK", "0")
).strip().lower() in {"1", "true", "evet"}
SCHEDULER_HEARTBEAT_SECONDS = SCHEDULER_LEASE_SECONDS / 3
SCHEDULER_HEARTBEAT_RETRY_SECONDS = 1.0
JOB_TIMEOUT_SECONDS = 30 * 60
# İş klasörü adı sahibinin PID'ini taşır: rlstg_is_<pid>_<update_id>_<rastgele>.
# Başlangıç temizliği yalnızca sahibi ÖLMÜŞ klasörlere dokunur; yaşayan bir bot
# örneğinin (aktif işin) dosyaları asla silinmez.
IS_KLASORU_ONEKI = "rlstg_is_"
# Kontrollü (MANUEL) E aşamasının onaylı kapak render klasörü. TMPDIR ayarlıysa
# iş klasörünün İÇİNDE açılır; bot dışından başlatılan aşamalarda sistem geçici
# klasörüne düşebilir ve rlstg_is_* taraması bunları görmez.
ONAYLI_KAPAK_ONEKI = "rlstg-approved-cover-"
PENDING_TTL_SECONDS = 24 * 60 * 60
# Sert kapanmada data/ altında kalan indirilmiş orijinaller için güvenli yaş sınırı.
ORIJINAL_TTL_SECONDS = 24 * 60 * 60
# Bot yeniden başlatılmasa bile disk temizliğinin günde bir kez tekrar çalışması.
GUNLUK_TEMIZLIK_ARALIGI_SECONDS = 24 * 60 * 60
DURABLE_TASK_RETENTION_SECONDS = 30 * 24 * 60 * 60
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
    [{"text": "🛠 Kontrollü MANUEL üretim", "callback_data": "manual:dengeli:{id}"}],
]}

PENDING = {}
PENDING_LOCK = threading.Lock()
# P1-1: seçim bekleyen girdiler artık yalnız bellekte değil, data/pending_inputs
# altında atomik JSON kayıtları olarak da tutulur. Bot yeniden başlarsa bu
# kayıtlar PENDING'e geri yüklenir; eski seçim butonu çalışmaya devam eder.
PENDING_INPUT_ROOT = DATA_DIR / "pending_inputs"
# P1-4: kurtarılabilir final video deposu (geçici iş klasörlerinin DIŞINDA).
FINAL_ARTIFACT_ROOT = DATA_DIR / "final_artifacts"
_FINAL_ARTEFAKT_DEPOSU = None
PENDING_TEMIZLIK_ARALIGI_SECONDS = 60.0
_SON_PENDING_TEMIZLIGI = 0.0
_PENDING_STORE = None
_PENDING_STORE_LOCK = threading.Lock()
JOBS = queue.Queue()
STATE = {"running": False}
SCHEDULER_WAKE = threading.Event()
_SCHEDULER = None
_PAYLOAD_STORE = None
_WORKER_ID = None
_SCHEDULER_INIT_LOCK = threading.Lock()
_NOTIFY_LOCK = threading.Lock()


class LeaseLostError(RuntimeError):
    """The parent worker lost its scheduler lease and stopped the child."""


def _scheduler_components():
    global _SCHEDULER, _PAYLOAD_STORE, _WORKER_ID
    if _SCHEDULER is None:
        with _SCHEDULER_INIT_LOCK:
            if _SCHEDULER is None:
                _SCHEDULER = ProductionScheduler(
                    root=TASK_QUEUE_ROOT,
                    max_concurrent=SCHEDULER_MAX_CONCURRENT,
                    auto_reserved_slots=SCHEDULER_AUTO_REZERV_SLOT,
                    lease_seconds=SCHEDULER_LEASE_SECONDS, max_attempts=3,
                )
                _PAYLOAD_STORE = TaskPayloadStore(TASK_QUEUE_ROOT)
                _WORKER_ID = f"vds-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    return _SCHEDULER, _PAYLOAD_STORE, _WORKER_ID


def _slot_worker_id(mode):
    """Slot başına sabit worker kimliği (lease sahipliği ile aynı)."""
    _scheduler, _payload_store, worker_id = _scheduler_components()
    return f"{worker_id}-{str(mode or 'AUTO').lower()}"


def _pending_store():
    """Seçim bekleyen girdilerin kalıcı deposu (erişilemezse None).

    Depo kurulamazsa giriş akışı ASLA durmaz: girdi bellekteki PENDING ile
    işlenmeye devam eder, yalnız yeniden başlatma dayanıklılığı kaybedilir ve
    durum loga yazılır.
    """
    global _PENDING_STORE
    if _PENDING_STORE is None:
        with _PENDING_STORE_LOCK:
            if _PENDING_STORE is None:
                try:
                    _PENDING_STORE = PendingInputStore(PENDING_INPUT_ROOT)
                except Exception as exc:
                    log(f"Kalıcı bekleyen girdi deposu açılamadı "
                        f"(girdi akışı bellekte sürüyor): {type(exc).__name__}: {exc}")
                    return None
    return _PENDING_STORE


def _pending_kaydet(uid, kayit):
    """Girdiyi Telegram'dan alındığı ANDA kalıcı olarak yazar."""
    depo = _pending_store()
    if depo is None:
        return False
    try:
        depo.put({**kayit, "update_id": str(uid)})
        return True
    except Exception as exc:
        # Kalıcılık kaybı kullanıcıyı engellemez; seçim bellekte çalışmaya devam eder.
        log(f"Bekleyen girdi kalıcı kaydedilemedi ({uid}): {type(exc).__name__}: {exc}")
        return False


def _pending_sil(uid):
    """Kuyruk kabulünden SONRA kalıcı kaydı siler (hata akışı bozmaz)."""
    depo = _pending_store()
    if depo is None:
        return
    try:
        depo.delete(str(uid))
    except Exception as exc:
        log(f"Bekleyen girdi kaydı silinemedi ({uid}): {type(exc).__name__}: {exc}")


def _pending_geri_getir(uid, chat_id=None):
    """Bellekte yoksa kalıcı kayıttan getirir (yeniden başlatma sonrası)."""
    depo = _pending_store()
    if depo is None:
        return None
    try:
        kayit = depo.get(str(uid))
    except FileNotFoundError:
        return None
    except Exception as exc:
        log(f"Bekleyen girdi okunamadı ({uid}): {type(exc).__name__}: {exc}")
        return None
    if time.time() - float(kayit.get("created") or 0) >= PENDING_TTL_SECONDS:
        _pending_sil(uid)
        return None
    if chat_id is not None and str(kayit.get("chat_id")) != str(chat_id):
        # Kayıt başka bir sohbete ait: bu callback'e asla verilmez.
        return None
    return kayit


def _girdi_gorevi_kuyrukta_mi(chat_id, uid):
    """Bu girdi için daha önce kuyruğa alınmış bir görev var mı?

    Kuyruğa alma ile PENDING kaydının silinmesi arasında bir kesinti olursa
    yeniden başlatmada kayıt geri yüklenir; kullanıcı aynı butona tekrar basarsa
    aynı görev kimliği kullanılır ve İKİNCİ bir görev oluşmaz. Kayıt bu durumda
    tamamen düşürülür.
    """
    scheduler, _payload_store, _worker_id = _scheduler_components()
    for task_id in (f"tg_auto_{chat_id}_{uid}", f"tg_man_{chat_id}_{uid}"):
        try:
            scheduler.get(task_id)
            return True
        except TaskNotFound:
            continue
        except Exception as exc:
            log(f"Görev kimliği doğrulanamadı ({task_id}): {type(exc).__name__}: {exc}")
            return True  # kuyruk okunamıyorsa temkinli davran: kaydı geri yükle
    return False


def _bekleyen_girdileri_kurtar():
    """Yeniden başlatmada kalıcı bekleyen girdileri PENDING'e yükler (P1-1).

    * TTL'si dolmuş kayıtlar güvenli biçimde silinir.
    * Kuyruğa alınmış girdiler düşürülür (çift görev oluşmaz).
    * Kalanlar yeniden yüklenir; böylece eski seçim butonu aynı girdiye bağlı
      olarak çalışmaya devam eder.
    """
    depo = _pending_store()
    if depo is None:
        return 0
    try:
        kayitlar = depo.list()
    except Exception as exc:
        log(f"Bekleyen girdi kurtarma okunamadı: {type(exc).__name__}: {exc}")
        return 0
    su_an = time.time()
    geri_yuklenen = 0
    for kayit in kayitlar:
        uid = str(kayit.get("update_id") or "")
        try:
            if su_an - float(kayit.get("created") or 0) >= PENDING_TTL_SECONDS:
                depo.delete(uid)
                log(f"Süresi dolmuş bekleyen girdi temizlendi: {uid}")
                continue
            chat_id = kayit.get("chat_id")
            if _girdi_gorevi_kuyrukta_mi(chat_id, uid):
                depo.delete(uid)
                continue
            with PENDING_LOCK:
                PENDING.setdefault(uid, {**kayit, "created": float(kayit.get("created") or su_an)})
            geri_yuklenen += 1
        except Exception as exc:
            log(f"Bekleyen girdi geri yüklenemedi ({uid}): {type(exc).__name__}: {exc}")
    if geri_yuklenen:
        log(f"♻️ {geri_yuklenen} bekleyen girdi kalıcı kayıttan geri yüklendi; "
            "seçim butonları çalışmaya devam ediyor.")
    return geri_yuklenen


def _recover_durable_payloads():
    """Re-enqueue callback payloads saved just before a process crash."""
    scheduler, payload_store, _worker_id = _scheduler_components()
    try:
        pending = payload_store.list()
    except Exception as exc:
        log(f"Kalıcı payload kurtarma okunamadı: {type(exc).__name__}: {exc}")
        return
    for task_id, payload in pending:
        try:
            existing = scheduler.get(task_id)
            if existing.get("state") in {"completed", "cancelled"}:
                payload_store.delete(task_id)
        except TaskNotFound:
            try:
                payload_path = payload_store._path(task_id)
                if time.time() - payload_path.stat().st_mtime >= DURABLE_TASK_RETENTION_SECONDS:
                    payload_store.delete(task_id)
                    try:
                        DeliveryLedger(TASK_QUEUE_ROOT, task_id).delete()
                    except Exception:
                        pass
                    log(f"Saklama süresi dolmuş sahipsiz payload temizlendi: {task_id}")
                    continue
                mode = str(payload.get("mode") or "AUTO").upper()
                stage = str(payload.get("stage") or ("PIPELINE" if mode == "AUTO" else "A")).upper()
                session_id = str(payload.get("session_id") or f"tg_{payload['update_id']}")
                scheduler.enqueue(
                    task_id=task_id, session_id=session_id,
                    chat_id=payload["chat_id"], mode=mode, stage=stage,
                )
                log(f"Önceki kesintide kuyruğa eklenemeyen {mode} işi kurtarıldı: {task_id}")
            except Exception as exc:
                log(f"Payload kuyruğa eklenemedi ({task_id}): {type(exc).__name__}: {exc}")
        except Exception as exc:
            log(f"Payload görev durumu doğrulanamadı ({task_id}): {type(exc).__name__}: {exc}")


# Bounded notification retry (N6): only the exhausted-task notice below uses
# this. At most 3 attempts, only for transient classes (HTTP 429/5xx explicit
# responses and connect-phase failures where the request demonstrably never
# reached Telegram); never for definitive 4xx or read timeouts (ambiguous).
_EXHAUSTED_NOTICE_MAX_ATTEMPTS = 3
_EXHAUSTED_NOTICE_RETRY_DELAYS = (0.5, 1.0)


def _notice_is_transient(exc) -> bool:
    """True only when retrying cannot duplicate an already-delivered notice."""
    status = getattr(exc, "status_code", None)
    if status == 429 or (type(status) is int and 500 <= status < 600):
        # Telegram answered with an explicit error response; the message was
        # not accepted, so a bounded retry cannot create a duplicate.
        return True
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError) and getattr(exc, "response", None) is None:
        # Retry only connect-phase failures (DNS/connect), never a reset
        # while reading the response, which stays ambiguous.
        seen = set()
        current = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if type(current).__name__ in {
                "NewConnectionError", "NameResolutionError", "ConnectTimeoutError",
            }:
                return True
            current = current.__cause__ or current.__context__
    return False


def _send_exhausted_notice(chat_id, text, keyboard=None):
    """Send one notice with the bounded N6 retry.

    Returns ``(message_id, definitive_http_status, error_type)`` where
    exactly one outcome is meaningful: a positive message id (delivered),
    a definitive 4xx status (never retry), or neither (ambiguous: the
    ledger record prevents any later resend).
    """
    attempts = max(1, int(_EXHAUSTED_NOTICE_MAX_ATTEMPTS))
    delays = tuple(_EXHAUSTED_NOTICE_RETRY_DELAYS or ())
    for attempt in range(attempts):
        try:
            params = {"chat_id": chat_id, "text": str(text)[:4096]}
            if keyboard:
                params["reply_markup"] = keyboard
            result = api("sendMessage", params)
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is int and message_id > 0:
                return message_id, None, None
            return None, None, "unverified_response"
        except Exception as exc:
            if _notice_is_transient(exc) and attempt < attempts - 1:
                delay = delays[min(attempt, len(delays) - 1)] if delays else 0
                if delay:
                    time.sleep(delay)
                continue
            status = getattr(exc, "status_code", None)
            definitive = status if (
                type(status) is int and 400 <= status < 500 and status != 429
            ) else None
            return None, definitive, type(exc).__name__
    return None, None, "attempts_exhausted"


_MANUEL_EXHAUSTED_STAGE_STATUSES = {
    "A": frozenset({"A_KUYRUKTA", "A_CALISIYOR"}),
    "B": frozenset({"B_KUYRUKTA", "B_CALISIYOR"}),
    "C": frozenset({"C_KUYRUKTA", "C_CALISIYOR"}),
    "E": frozenset({"E_KUYRUKTA", "E_CALISIYOR", "GONDERILIYOR"}),
}


def _recover_exhausted_manual_session(scheduler, task, payload):
    """Move a MANUEL session off ``*_CALISIYOR`` after lease exhaustion (F1).

    Only the exhausted task's own session is touched, and only when the
    session is still in that task's stage, that task's chat owns the
    session, no other MANUEL task for the session is queued/running, and
    the session is not terminal. A delivery in ``GONDERILIYOR`` whose
    outcome is uncertain becomes ``TESLIM_BELIRSIZ`` instead of being made
    retryable. Returns the refreshed manifest, or None when recovery does
    not apply (AUTO tasks, pre-session first-stage failures, mismatches).

    Deployment assumption (C-3): a single dispatcher process runs this
    recovery; multi-instance dispatch is not supported or added here. The
    scheduler lease fencing still protects task execution itself.
    """
    try:
        if str(task.get("mode") or "") != "MANUEL":
            return None
        session_id = str(task.get("session_id") or "")
        if not session_id or str((payload or {}).get("session_id") or "") != session_id:
            return None
        stage = str(task.get("stage") or "").upper()
        expected_statuses = _MANUEL_EXHAUSTED_STAGE_STATUSES.get(stage)
        if not expected_statuses:
            return None
        store = _controlled_store()
        manifest = store.read(session_id)
        if manifest.get("chat_id") != str(task.get("chat_id") or ""):
            return None
        if (manifest.get("metadata") or {}).get("controlled_pipeline") is not True:
            return None
        status = str(manifest.get("status") or "")
        if status not in expected_statuses:
            return None
        if scheduler.has_active_manual_session_tasks(session_id):
            return None
        fresh = store.read(session_id)
        # Re-verify on the fresh revision: a concurrent callback must not
        # let this recovery move a session that has since advanced stage.
        if (
            str(fresh.get("status") or "") != status
            or fresh.get("chat_id") != str(task.get("chat_id") or "")
            or (fresh.get("metadata") or {}).get("controlled_pipeline") is not True
        ):
            return None
        if status == "GONDERILIYOR":
            ledger_id = str(
                (payload or {}).get("delivery_task_id") or f"controlled_{session_id}_E"
            )
            summary = DeliveryLedger(TASK_QUEUE_ROOT, ledger_id).recover()
            assets = summary.get("assets") or {}
            uncertain = summary.get("overall") == "ambiguous" or any(
                (asset or {}).get("status") in {"ambiguous", "sending"}
                for asset in assets.values()
            )
            if uncertain:
                # A send may already have reached Telegram; never make it
                # silently retryable (operator resolution stays available).
                store.transition(
                    session_id, fresh["revision"], "TESLIM_BELIRSIZ",
                    error="Telegram teslimatı belirsiz: worker kesintisi gönderim sırasında oldu.",
                )
            else:
                store.transition(
                    session_id, fresh["revision"], "HATA_KURTARILABILIR",
                    error="Kontrollü Stage E: worker kesintileri deneme sınırına ulaştı; "
                          "kesin ret/başlamamış teslimat güvenli aşamadan yeniden denenebilir.",
                )
        else:
            store.transition(
                session_id, fresh["revision"], "HATA_KURTARILABILIR",
                error="Worker kesintileri deneme sınırına ulaştı; oturum güvenli aşamadan devam edebilir.",
            )
        return store.read(session_id)
    except Exception as exc:
        log(f"Tükenmiş MANUEL oturum kurtarılamadı ({task.get('task_id')}): "
            f"{type(exc).__name__}: {exc}")
        return None


def _notify_exhausted_tasks():
    """Notify once when expired leases exhaust the scheduler's retry budget.

    N5: candidates come from one locked queue read (``tasks_with_state``);
    task payloads are fetched only for exhausted tasks instead of listing
    and re-reading every durable payload on every dispatcher loop.
    """
    if not _NOTIFY_LOCK.acquire(blocking=False):
        # Diğer slot bu taramayı yapıyor; iki bildirim yarışı oluşmasın.
        return
    try:
        _notify_exhausted_tasks_locked()
    finally:
        _NOTIFY_LOCK.release()


def _notify_exhausted_tasks_locked():
    scheduler, payload_store, _worker_id = _scheduler_components()
    try:
        exhausted = [
            task for task in scheduler.tasks_with_state("failed")
            if task.get("last_error") == "worker_lease_expired"
        ]
    except Exception as exc:
        log(f"Tükenmiş görev taraması yapılamadı: {type(exc).__name__}: {exc}")
        return
    for task in exhausted:
        task_id = task["task_id"]
        try:
            payload = payload_store.get(task_id)
        except Exception as exc:
            log(f"Tükenmiş görev verisi okunamadı ({task_id}): {type(exc).__name__}")
            continue
        # F1: recover this task's own MANUEL session before notifying, so the
        # notice can carry the working resume button for the real state.
        recovered = _recover_exhausted_manual_session(scheduler, task, payload)
        try:
            ledger = DeliveryLedger(TASK_QUEUE_ROOT, task_id)
            summary = ledger.recover()
            notice = summary.get("assets", {}).get("scheduler_failure_notice", {})
            if notice.get("status") in {"delivered", "ambiguous", "sending", "failed_definitive"}:
                continue
            keyboard = None
            if recovered is not None and recovered.get("status") == "HATA_KURTARILABILIR":
                text = (
                    "⚠️ Üretim görevi worker kesintileri nedeniyle 3 denemede tamamlanamadı. "
                    "Oturum ve önceki onayların korundu; aşağıdaki düğmeyle güvenli kaldığı "
                    "aşamadan devam edebilirsin."
                )
                try:
                    keyboard = _kontrollu_kurtarma_klavyesi(_controlled_store(), recovered)
                except Exception:
                    keyboard = None
            elif recovered is not None and recovered.get("status") == "TESLIM_BELIRSIZ":
                text = (
                    "⚠️ Üretim görevi worker kesintileri nedeniyle 3 denemede tamamlanamadı "
                    "ve Telegram teslimatının sonucu belirsiz kaldı. Çift gönderimi önlemek "
                    "için otomatik tekrar yapılmadı; sohbeti kontrol et, gerekirse "
                    "/kontrollu_iptal ile teslimatı doğrulayabilirsin."
                )
            else:
                text = (
                    "⚠️ Üretim görevi worker kesintileri nedeniyle 3 denemede tamamlanamadı. "
                    "İş verisi korundu; yeniden başlatmak için videoyu/metni tekrar gönderebilirsin."
                )
            ledger.initialize_assets({"scheduler_failure_notice": "pending"})
            ledger.begin("scheduler_failure_notice", 0, 1, lease_valid=lambda: True)
            message_id, definitive_status, error_type = _send_exhausted_notice(
                payload.get("chat_id") or task.get("chat_id"), text, keyboard,
            )
            if message_id is not None:
                ledger.finish("scheduler_failure_notice", 0, "delivered",
                              message_id=message_id)
            elif definitive_status is not None:
                ledger.finish("scheduler_failure_notice", 0, "failed_definitive",
                              http_status=definitive_status, error_type=error_type)
            else:
                ledger.finish("scheduler_failure_notice", 0, "ambiguous",
                              error_type=error_type)
        except Exception as exc:
            log(f"Başarısız görev bildirimi kaydedilemedi ({task_id}): {type(exc).__name__}")


def _token():
    return os.environ["TELEGRAM_BOT_TOKEN"]


def _approval_token(manifest, artifact_name):
    record = (manifest.get("artifacts") or {}).get(artifact_name) or {}
    digest = str(record.get("sha256") or "")
    return digest[:16] if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def _button(text, action, session_id, approval_token=None):
    """Build one controlled-session callback button in the bot process."""
    callback = f"ctl:{action}:{session_id}"
    if approval_token:
        callback += f":{approval_token}"
    return {"text": text, "callback_data": callback}


def _threads_recovery_keyboard(store, manifest):
    """Threads-gate recovery buttons; approve only when current QA passes."""
    sid = manifest["session_id"]
    rows = []
    token = _approval_token(manifest, "threads_state")
    qa_pass = False
    try:
        from core.controlled_pipeline import ControlledPipeline
        qa_pass = bool(ControlledPipeline(store).threads_review_package(sid).get("qa_pass"))
    except Exception:
        qa_pass = False
    if token and qa_pass:
        rows.append([_button("✅ Threads'i onayla", "threads_ok", sid, token)])
    rows.append([_button("🤖 Threads'i notla yeniden üret", "threads_ai", sid)])
    return {"inline_keyboard": rows}


def _cover_preview_recorded(store, session_id):
    """True only when the manifest record matches the current cover preview.

    Used by the parent completion check: a delivered ``sendPhoto`` ledger
    entry alone is never proof that the user-visible preview was
    registered, so the task completes only when this also holds for the
    session's current cover artifacts.
    """
    try:
        from core.controlled_pipeline import ControlledPipeline
        package = ControlledPipeline(store).cover_review_package(session_id)
        return bool(package.get("preview_delivered"))
    except Exception:
        return False


def _cover_recovery_keyboard(store, manifest, sid=None):
    """Cover-gate recovery buttons; approval only for the delivered preview."""
    sid = str(sid or (manifest or {}).get("session_id") or "")
    if not sid:
        return {"inline_keyboard": []}
    rows = []
    try:
        from core.controlled_pipeline import ControlledPipeline
        package = ControlledPipeline(store).cover_review_package(sid)
    except Exception:
        # No verifiable current preview: never offer a direct approval.
        return {"inline_keyboard": [[_button("🤖 Kapağı notla yeniden hazırla", "cover_ai", sid)]]}
    token = _approval_token(package.get("manifest") or manifest, "cover")
    if package.get("visual_approved"):
        rows.append([_button("🏷️ Başlık seçeneklerini göster", "cov_titles", sid)])
    elif package.get("preview_delivered") and token:
        rows.append([_button("✅ Görseli onayla", "cov_ok", sid, token)])
    rows.append([_button("🖼️ Kapak önizlemesini yeniden gönder", "cov_review", sid)])
    rows.append([_button("🤖 Kapağı notla yeniden hazırla", "cover_ai", sid)])
    return {"inline_keyboard": rows}


def _kontrollu_kurtarma_klavyesi(store, manifest):
    """Manifest durumuna göre güvenli devam klavyesi (tek kaynak).

    Kapasite engeli ve aşama hatalarının ortak kurtarma yüzeyidir: yalnızca
    oturumun GERÇEKTEN bulunduğu durumun izin verdiği düğmeler üretilir;
    hiçbir durumda var olmayan bir kurtarma imkânı vaat edilmez.
    Dönüş: Telegram reply_markup sözlüğü ya da None.
    """
    sid = str((manifest or {}).get("session_id") or "")
    if not sid:
        return None
    status = manifest.get("status")
    if status in {
        "HATA_KURTARILABILIR",
        "A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR",
        "A_KUYRUKTA", "B_KUYRUKTA", "C_KUYRUKTA", "E_KUYRUKTA",
    }:
        # *_KUYRUKTA: iş kuyruğa alındı ama hiç başlamadı (ör. kapasite engeli);
        # resume aynı aşamayı yeniden kuyruğa alır, dosya ve onaylar korunur.
        return {"inline_keyboard": [[{"text": "♻️ Güvenli aşamadan devam et",
                                      "callback_data": f"ctl:resume:{sid}"}]]}
    if status == "HIKAYE_BEKLIYOR":
        return {"inline_keyboard": [[
            {"text": "🤖 Hikâyeyi notla yeniden değerlendir", "callback_data": f"ctl:story_ai:{sid}"},
            {"text": "✍️ Konuyu elle gir", "callback_data": f"ctl:story_manual:{sid}"},
        ]]}
    if status in {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}:
        return {"inline_keyboard": [[
            {"text": "🤖 Senaryoyu notla yeniden hazırla", "callback_data": f"ctl:script_ai:{sid}"},
            {"text": "✍️ Metni elle düzenle", "callback_data": f"ctl:script_manual:{sid}"},
        ]]}
    if status == "THREADS_BEKLIYOR":
        return _threads_recovery_keyboard(store, manifest)
    if status == "KAPAK_BEKLIYOR":
        return _cover_recovery_keyboard(store, manifest)
    return None


def _scrub(metin):
    ham = str(metin or "")
    try:
        ham = ham.replace(_token(), "bot***")
    except Exception:
        pass
    patterns = (
        (r"(?i)(https?://api\.telegram\.org/bot)\d+:[A-Za-z0-9_-]+", r"\1[REDACTED]"),
        (r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;]+", r"\1[REDACTED]"),
        (r"(?i)([?&](?:key|api_key|token|access_token)=)[^&\s]+", r"\1[REDACTED]"),
        (r"(?i)(api[_-]?key|token|password|secret)(\s*[:=]\s*)[^\s,;]+", r"\1\2[REDACTED]"),
        (r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED_BOT_TOKEN]"),
    )
    for pattern, replacement in patterns:
        ham = re.sub(pattern, replacement, ham)
    return ham


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {_scrub(msg)}", flush=True)


def api(method, params=None, timeout=60):
    r = requests.post(f"https://api.telegram.org/bot{_token()}/{method}", json=params or {}, timeout=timeout)
    try:
        data = r.json()
    except Exception:
        error = RuntimeError(f"{method}: HTTP {r.status_code}")
        error.status_code = r.status_code
        raise error
    if not data.get("ok"):
        error = RuntimeError(f"{method}: {data.get('description')}")
        # Additive only: lets the bounded notification retry (N6) classify
        # definitive 4xx vs transient 429/5xx responses. Existing callers
        # that catch RuntimeError are unaffected.
        error.status_code = r.status_code
        raise error
    return data["result"]


def send(chat_id, text, **extra):
    try:
        return api("sendMessage", {"chat_id": chat_id, "text": text[:4096], **extra})
    except Exception as exc:
        log(f"sendMessage hatası: {exc}")
        return None


def edit(chat_id, message_id, text, keyboard=None):
    try:
        params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4096]}
        if keyboard:
            params["reply_markup"] = keyboard if isinstance(keyboard, str) else json.dumps(keyboard, ensure_ascii=False)
        api("editMessageText", params)
    except Exception as exc:
        log(f"editMessageText hatası: {exc}")


def delete_message(chat_id, message_id):
    """Geçici Telegram mesajını siler; temizlik hatası işi asla etkilemez."""
    if not chat_id or not message_id:
        return
    try:
        api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    except Exception as exc:
        log(f"deleteMessage hatası (mesaj temizliği üretimi etkilemez): {exc}")


_ALLOWLIST_UYARISI_VERILDI = threading.Event()


def allowed_chats():
    """Yetkili sohbet kimlikleri (boş küme = yapılandırma YOK).

    P1-2: Eskiden değişken tanımsız/boşken ``None`` dönüyordu ve çağıran bunu
    "herkes serbest" olarak yorumluyordu. Artık yapılandırma yoksa BOŞ küme
    döner; yetkilendirme kararı ``chat_allowed()`` içinde fail-closed verilir.
    """
    ham = str(os.environ.get("ALLOWED_CHAT_IDS", "") or "")
    return {parca.strip() for parca in ham.split(",") if parca.strip()}


def _allowlist_uyarisini_bir_kez_logla():
    """Eksik yapılandırmayı token/ID içermeyen tek satırla bildirir."""
    if _ALLOWLIST_UYARISI_VERILDI.is_set():
        return
    _ALLOWLIST_UYARISI_VERILDI.set()
    log("⛔ ALLOWED_CHAT_IDS tanımlı değil veya boş: güvenli varsayılan uygulanıyor, "
        "bot hiçbir sohbete üretim/erişim izni vermiyor. Yetkili sohbet kimliklerini "
        "virgülle ayrılmış biçimde tanımlayın (ör. ALLOWED_CHAT_IDS=123456789).")


def _allowlist_baslangic_kontrolu():
    """Başlangıçta yetki yapılandırmasının durumunu loglar (kimlik yazmadan)."""
    izinli = allowed_chats()
    if not izinli:
        _allowlist_uyarisini_bir_kez_logla()
        return False
    log(f"🔐 Yetkili sohbet listesi etkin: {len(izinli)} sohbet.")
    return True


def _telegram_user_matches_owner(user_id, chat_id, chat_type, owner_user_id=""):
    """Bind a Telegram action to its MANUEL session owner.

    Legacy private chats can safely fall back to chat_id == user_id. Group
    sessions without a recorded owner fail closed rather than letting any
    member operate another member's session.
    """
    sender = str(user_id or "").strip()
    owner = str(owner_user_id or "").strip()
    if owner:
        return bool(sender) and sender == owner
    if not sender:
        # Telegram's real callback/message payload always carries "from.id".
        # Older internal callers and historical test fixtures may omit the
        # field entirely; retain legacy behavior only for that non-Telegram
        # shape. Any supplied identity in a group remains fail-closed.
        return True
    return str(chat_type or "").strip().lower() == "private" and sender == str(chat_id or "").strip()


def chat_allowed(chat_id):
    """Mesaj ve callback girişlerinin ORTAK yetki kuralı (fail-closed).

    ALLOWED_CHAT_IDS tanımsız, boş ya da yalnızca boşluk/virgülden oluşuyorsa
    hiçbir sohbet yetkili sayılmaz; hatalı yapılandırma sessizce "herkese açık"
    moda düşmez.
    """
    if chat_id is None or not str(chat_id).strip():
        return False
    izinli = allowed_chats()
    if not izinli:
        _allowlist_uyarisini_bir_kez_logla()
        return False
    return str(chat_id).strip() in izinli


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


def _guvenli_zaman(deger):
    """``created_at`` benzeri alanı güvenle float'a çevirir; geçersizse None (P3-5).

    Marker elle/yarım yazılmış olabilir (``"created_at": ""``, ``"abc"``, ``NaN``).
    Eski kod ``float(...)`` çağrısını doğrudan yapıyordu ve temizlik taraması
    istisna ile kesilebiliyordu; artık geçersiz değer "bilinmiyor" sayılır.
    """
    if deger is None or isinstance(deger, bool):
        return None
    try:
        sayi = float(deger)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(sayi) or sayi <= 0:
        return None
    return sayi


def _kurtarilan_is_klasoru_korunuyor(klasor, simdi=None):
    """İş klasörü kurtarılamamış bir final video nedeniyle korunuyor mu? (P1-4)

    * ``unprotected`` işareti: saklama süresi dolana kadar korunur.
    * ``preserved`` işareti ama depodaki kopya doğrulanamıyor (dosya eksik/bozuk):
      tek kopya olabileceği için yine saklama süresi boyunca korunur.
    * ``preserved`` ve hedef dosya doğrulanıyor: silinebilir (dosya depoda duruyor).
    * İşaret YOK (sert çökme ya da işaret yazılamaması): klasörde kurtarılabilecek
      bir video varsa saklama süresi dolana kadar korunur — koruma kanıtlanmadığı
      için tek kopya bu olabilir.
    * İşaret yok ve video yok: eski davranış (korunmaz).
    """
    simdi = time.time() if simdi is None else simdi
    isaret = _final_artefakt_isareti_oku(klasor)
    if not isaret:
        if _is_klasorunde_final_video_adayi(klasor, logla=False) is None:
            return False
        return (simdi - _son_etkinlik(klasor)) < _final_artefakt_saklama_suresi()
    if (str(isaret.get("state") or "") == "preserved"
            and _final_artefakt_isareti_guvenilir(
                isaret, str(isaret.get("task_id") or ""))):
        return False
    olusturma = _guvenli_zaman(isaret.get("created_at"))
    if olusturma is None:
        # Tarih yok/bozuk (P3-5): koruma kanıtlanamıyor. Klasörde video varsa
        # silinmez; yaş ölçütü olarak klasörün son etkinliği kullanılır — böylece
        # ne veri kaybı ne de süresiz birikme olur.
        if _is_klasorunde_final_video_adayi(klasor, logla=False) is None:
            return False
        return (simdi - _son_etkinlik(klasor)) < _final_artefakt_saklama_suresi()
    return (simdi - olusturma) < _final_artefakt_saklama_suresi()


def _eski_kurtarilan_finalleri_temizle(log_ekle=None, simdi=None):
    """DATA_DIR altındaki son çare final video kopyalarını yaşlandırır (P1-4).

    Bu kopyalar yalnız kurtarılabilir depo kurulamadığında oluşur; saklama
    süresi dolmadan SİLİNMEZLER.
    """
    silinen = []
    simdi = time.time() if simdi is None else simdi
    sinir = simdi - _final_artefakt_saklama_suresi()
    try:
        adaylar = list(DATA_DIR.glob(f"{KURTARILAN_FINAL_ONEKI}*"))
    except OSError:
        return silinen
    for eski in adaylar:
        try:
            if eski.is_symlink() or not eski.is_file():
                continue
            if os.path.getmtime(eski) > sinir:
                continue
            eski.unlink(missing_ok=True)
            eski.with_suffix(eski.suffix + ".json").unlink(missing_ok=True)
            silinen.append(eski.name)
        except OSError:
            continue
    if silinen and callable(log_ekle):
        log_ekle(f"🧹 Saklama süresi dolmuş {len(silinen)} son çare final video kopyası silindi.")
    return silinen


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
            if _kurtarilan_is_klasoru_korunuyor(eski, simdi):
                # P1-4: korunmuş (kurtarılamamış) final video içeren klasör
                # saklama süresi dolmadan SİLİNMEZ.
                continue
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


def _eski_onayli_kapak_klasorlerini_temizle(log_ekle=None, simdi=None):
    """Sahipsiz kalmış onaylı kapak render klasörlerini yaş sınırıyla siler.

    Bu klasör TMPDIR ayarlı çalışan işlerde iş klasörünün içinde açılır ve onunla
    birlikte silinir. Yalnızca bot dışından başlatılan bir aşama sert kapatılırsa
    doğrudan sistem geçici klasöründe kalabilir; rlstg_is_* taraması bunları
    görmediği için ayrıca yaş kontrolüyle temizlenir.

    Klasör adı PID taşımaz; bu yüzden tek güvence yaştır: klasör, render adımının
    hemen önünde açıldığından JOB_TIMEOUT'un 2 katından eski bir klasör hiçbir
    canlı işe ait olamaz. Başka uygulamaların dosyalarına dokunulmaz (yalnızca
    bu önek taranır).
    """
    silinen = []
    simdi = time.time() if simdi is None else simdi
    try:
        adaylar = list(Path(tempfile.gettempdir()).glob(f"{ONAYLI_KAPAK_ONEKI}*"))
    except OSError:
        return silinen
    for eski in adaylar:
        try:
            if eski.is_symlink() or not eski.is_dir():
                continue
            if simdi - _son_etkinlik(eski) < JOB_TIMEOUT_SECONDS * 2:
                continue  # taze: hâlâ kullanılıyor olabilir
            shutil.rmtree(eski, ignore_errors=True)
            silinen.append(eski.name)
        except OSError:
            continue
    if silinen and callable(log_ekle):
        log_ekle(f"🧹 Eski kapak render klasörleri temizlendi ({len(silinen)}): {', '.join(silinen[:5])}")
    return silinen


def _eski_kalici_gorevleri_temizle(log_ekle=None):
    """Prune only terminal scheduler records older than the retention window."""
    scheduler, payload_store, _worker_id = _scheduler_components()
    task_ids = scheduler.cleanup_terminal_tasks(
        retention_seconds=DURABLE_TASK_RETENTION_SECONDS,
    )
    for task_id in task_ids:
        try:
            payload_store.delete(task_id)
        except Exception as exc:
            if callable(log_ekle):
                log_ekle(f"Eski payload temizlenemedi ({task_id}): {type(exc).__name__}")
        try:
            DeliveryLedger(TASK_QUEUE_ROOT, task_id).delete()
        except Exception as exc:
            if callable(log_ekle):
                log_ekle(f"Eski teslimat kaydı temizlenemedi ({task_id}): {type(exc).__name__}")
    # A crash between queue pruning and artifact deletion must not leave
    # orphan ledgers accumulating indefinitely.
    delivery_root = TASK_QUEUE_ROOT / "delivery"
    if delivery_root.exists() and not delivery_root.is_symlink():
        for path in delivery_root.glob("*.json"):
            if path.is_symlink() or time.time() - path.stat().st_mtime < DURABLE_TASK_RETENTION_SECONDS:
                continue
            try:
                scheduler.get(path.stem)
            except TaskNotFound:
                try:
                    DeliveryLedger(TASK_QUEUE_ROOT, path.stem).delete()
                except Exception as exc:
                    if callable(log_ekle):
                        log_ekle(f"Sahipsiz teslimat kaydı temizlenemedi ({path.stem}): {type(exc).__name__}")
            except Exception:
                continue
    if task_ids and callable(log_ekle):
        log_ekle(f"🧹 {len(task_ids)} eski tamamlanmış/başarısız kuyruk kaydı temizlendi.")
    return len(task_ids)


def _final_artefakt_deposu():
    """Kurtarılabilir final video deposu (kurulamazsa None)."""
    global _FINAL_ARTEFAKT_DEPOSU
    if _FINAL_ARTEFAKT_DEPOSU is None:
        try:
            from telegram.final_artifact import FinalArtifactStore
            _FINAL_ARTEFAKT_DEPOSU = FinalArtifactStore(FINAL_ARTIFACT_ROOT)
        except Exception as exc:
            log(f"Kurtarılabilir artefakt deposu açılamadı: {type(exc).__name__}: {exc}")
            return None
    return _FINAL_ARTEFAKT_DEPOSU


def _final_artefakt_teslim_edildi_mi(task_id):
    """Teslimat defterine göre final video gerçekten teslim edildi mi?"""
    try:
        assets = DeliveryLedger(TASK_QUEUE_ROOT, task_id).summary().get("assets") or {}
    except Exception:
        return None
    return (assets.get("video") or {}).get("status")


# --------------------------------------------------------------------------
# P1-4: parent worker temizliğinde final videoyu KORUMA (son savunma hattı)
# --------------------------------------------------------------------------
FINAL_ARTEFAKT_ISARET_ADI = ".rlstg_final_artifact.json"
KURTARILAN_FINAL_ONEKI = "kurtarilan_final_"
_VIDEO_UZANTILARI = frozenset({".mp4", ".mov", ".webm", ".m4v", ".mkv", ".avi", ".3gp"})


def _final_artefakt_isareti_oku(klasor):
    """İş klasöründeki koruma işaretini okur (yoksa/bozuksa None)."""
    try:
        yol = Path(klasor) / FINAL_ARTEFAKT_ISARET_ADI
        if yol.is_symlink() or not yol.is_file():
            return None
        kayit = json.loads(yol.read_text(encoding="utf-8"))
    except Exception:
        return None
    return kayit if isinstance(kayit, dict) else None


def _final_artefakt_isareti_yaz(klasor, kayit):
    """Koruma işaretini yazar (başarısız olursa temizlik kararı değişmez)."""
    try:
        from telegram.delivery_ledger import _atomic_json
        _atomic_json(Path(klasor) / FINAL_ARTEFAKT_ISARET_ADI, kayit)
        return True
    except Exception as exc:
        log(f"Final video koruma işareti yazılamadı: {type(exc).__name__}: {exc}")
        return False


def _is_klasorunde_final_video_adayi(klasor, isaret=None, logla=True):
    """İş klasöründe HERHANGİ bir video var mı? (P2-1: final KARARI DEĞİL)

    UYARI: Bu fonksiyon yalnız "kurtarılacak bir video var mı / klasör korunmalı
    mı" sorusunu yanıtlar. İşaret yoksa en büyük video dosyasını döndürür; bu
    dosya analiz/sıkıştırma kopyası olabilir, bu yüzden **final video seçimi için
    kullanılamaz**. Final seçimi yalnız ``_final_artefakt_kanitli_aday()``
    üzerinden (alt worker'ın işareti + doğrulanmış SHA-256) yapılır.
    """
    kok = Path(klasor)
    if isaret:
        ad = str(isaret.get("source_name") or "")
        if ad and "/" not in ad and "\\" not in ad and ad not in {".", ".."}:
            aday = kok / ad
            if aday.is_file() and not aday.is_symlink():
                return aday
    try:
        adaylar = [
            yol for yol in kok.iterdir()
            if yol.is_file() and not yol.is_symlink()
            and yol.suffix.lower() in _VIDEO_UZANTILARI
        ]
    except OSError:
        return None
    if not adaylar:
        return None
    adaylar.sort(key=lambda yol: (yol.stat().st_size, yol.name), reverse=True)
    if logla:
        log(f"Final video işareti yok/bozuk; en büyük video adayı seçildi: "
            f"{adaylar[0].name} ({adaylar[0].stat().st_size} bayt).")
    return adaylar[0]


def _final_artefakt_kanitli_aday(klasor, isaret, task_id=""):
    """GERÇEK final video için kanıt arar; kanıt yoksa ``None`` (P2-1/P2-2).

    Final kararı dosya BOYUTU, UZANTISI veya ADI üzerinden VERİLMEZ. Tek kanıt,
    üretimi yapan alt worker'ın (``telegram_pipeline_worker``) işaretidir:
    pipeline'ın kendi ``final_video`` çıktısını adıyla ve SHA-256'sıyla kaydeder.

    Kabul koşulları (hepsi zorunlu):
      * işaret sözlü ve ``source_name`` güvenli bir dosya adı (yol bileşeni yok),
      * dosya klasörde gerçekten var, symlink değil,
      * işaret ``sha256`` taşıyor **ve** dosyanın hash'i eşleşiyor (boyut da varsa),
      * ``task_id`` bu klasörün göreviyle uyumlu (boş bırakılmışsa kabul).

    Eski sürümlerde parent'ın kendisi ``unprotected`` işaret yazıyordu; o kayıtlarda
    ``sha256`` boştur ve bu yüzden kanıt SAYILMAZ (yanlış dosyayı final yapmamak
    için). Dönüş: ``{"path": Path, "sha256": str, "size_bytes": int}`` ya da None.
    """
    if not isinstance(isaret, dict):
        return None
    if str(isaret.get("state") or "") not in {"preserved", "unprotected"}:
        return None
    if str(isaret.get("task_id") or "") not in {"", str(task_id)}:
        return None  # başka görevin işareti: bu klasör için kanıt değil
    ad = str(isaret.get("source_name") or "")
    if not ad or "/" in ad or "\\" in ad or ad in {".", ".."}:
        return None
    beklenen_sha = str(isaret.get("sha256") or "")
    if not beklenen_sha:
        return None  # kanıtsız işaret (ör. eski parent kaydı): final seçilemez
    yol = Path(klasor) / ad
    if yol.is_symlink() or not yol.is_file():
        return None
    try:
        boyut = yol.stat().st_size
        beklenen_boyut = isaret.get("size_bytes")
        if beklenen_boyut not in (None, "") and int(beklenen_boyut) != boyut:
            log(f"⚠️ Final video kanıtı boyutla uyuşmuyor ({ad}); final olarak kaydedilmedi.")
            return None
        from telegram.final_artifact import sha256_of
        if sha256_of(yol) != beklenen_sha:
            log(f"⚠️ Final video kanıtı SHA-256 ile uyuşmuyor ({ad}); final olarak kaydedilmedi.")
            return None
    except Exception as exc:
        log(f"⚠️ Final video kanıtı doğrulanamadı ({ad}): {type(exc).__name__}: {exc}")
        return None
    return {"path": yol, "sha256": beklenen_sha, "size_bytes": boyut}


def _final_artefakt_isareti_guvenilir(isaret, task_id):
    """İşaret "preserved" diyorsa ve depodaki kopya GERÇEKTEN sağlamsa True.

    Manifest kaydının varlığı kanıt değildir: hedef video dosyasının varlığı,
    boyutu ve SHA-256'sı ``FinalArtifactStore.verify()`` ile yeniden doğrulanır.
    Dosya eksik/bozuksa işaret güvenilmez sayılır; çağıran videoyu yeniden
    kurtarmayı dener (kaynak hâlâ klasördeyken).
    """
    if not isaret or str(isaret.get("state") or "") != "preserved":
        return False
    if str(isaret.get("task_id") or "") not in {"", str(task_id)}:
        return False
    depo = _final_artefakt_deposu()
    if depo is None:
        return False
    try:
        manifest = depo.read(str(task_id))
    except Exception:
        return False
    sha = str(manifest.get("sha256") or "")
    if not sha or (isaret.get("sha256") and sha != isaret.get("sha256")):
        return False
    # Varlık + boyut + SHA-256 (dosya her çağrıda yeniden okunur).
    return bool(depo.verify(str(task_id)))


def _deftere_gore_video_teslim_durumu(task_id):
    """Kurtarılan video için teslimat durumu: delivered / failed_definitive / ambiguous."""
    try:
        ozet = DeliveryLedger(TASK_QUEUE_ROOT, task_id).recover()
    except Exception:
        return "ambiguous"
    video = ((ozet.get("assets") or {}).get("video") or {}).get("status")
    if video == "delivered":
        return "delivered"
    if video in {"failed", "failed_definitive"}:
        return "failed_definitive"
    # Belirsiz sonuç: otomatik tekrar gönderim YOK, kayıt operatör kararına kalır.
    return "ambiguous"


def _kurtarilan_final_kaydet(task_id, manifest, durum="preserved", goreli_yol=None):
    """Kurtarılan videoyu teslimat defterine görev kimliğiyle yazar (P1-4).

    ``goreli_yol`` verilirse (son çare kopyası) defter gerçek dosyayı gösterir;
    aksi hâlde depo kaydının yolu (``<görev>/final_video.mp4``) kullanılır.
    """
    try:
        from telegram.final_artifact import artifact_ledger_record
        kayit = artifact_ledger_record(manifest, durum)
        if goreli_yol:
            kayit["relative_path"] = str(goreli_yol)
        DeliveryLedger(TASK_QUEUE_ROOT, task_id).record_recoverable_artifact(kayit, durum)
        return True
    except Exception as exc:
        log(f"Kurtarılan final video deftere yazılamadı ({task_id}): "
            f"{type(exc).__name__}: {exc}")
        return False


def _final_videoyu_karantinaya_al(kaynak, task_id, chat_id, teslim_durumu):
    """Son çare: final videoyu DATA_DIR altında görev kimliğiyle saklar (P1-4).

    Kurtarılabilir depo kurulamadığında (disk dolu, kök yazılamıyor) dosya yine
    de kaybolmaz: DATA_DIR içine ``kurtarilan_final_<görev>_<zaman>.mp4`` olarak
    fsync'li kopyalanır, SHA-256/boyut doğrulanır ve görev kimliğiyle en az bir
    kalıcı ilişkilendirme (JSON sidecar **veya** teslimat defteri) yazılır.
    İkisi de yazılamazsa hata yükseltilir: çağıran orijinal iş klasörünü korur.
    Saklama süresi dolunca günlük temizlik kopyaları da siler.
    """
    import hashlib

    kaynak = Path(kaynak)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    zaman = time.strftime("%Y%m%d%H%M%S", time.localtime())
    hedef = DATA_DIR / f"{KURTARILAN_FINAL_ONEKI}{task_id}_{zaman}{kaynak.suffix.lower() or '.mp4'}"
    gecici = hedef.with_name(f".{hedef.name}.kopya")
    digest = hashlib.sha256()
    boyut = 0
    try:
        with open(kaynak, "rb") as kaynak_akis, open(gecici, "wb") as cikti:
            while True:
                blok = kaynak_akis.read(1024 * 1024)
                if not blok:
                    break
                digest.update(blok)
                boyut += len(blok)
                cikti.write(blok)
            cikti.flush()
            os.fsync(cikti.fileno())
        if gecici.stat().st_size != boyut or boyut != kaynak.stat().st_size:
            raise OSError("Kurtarılan final video boyutu doğrulanamadı.")
        from telegram.final_artifact import sha256_of
        if sha256_of(gecici) != digest.hexdigest():
            raise OSError("Kurtarılan final video SHA-256 doğrulaması başarısız.")
        os.replace(gecici, hedef)
        klasor_fd = os.open(DATA_DIR, os.O_RDONLY)
        try:
            os.fsync(klasor_fd)
        finally:
            os.close(klasor_fd)
    finally:
        try:
            gecici.unlink(missing_ok=True)
        except OSError:
            pass
    kayit = {
        "schema_version": 1,
        "task_id": str(task_id),
        "chat_id": str(chat_id or ""),
        "mode": "AUTO",
        "artifact": hedef.name,
        "sha256": digest.hexdigest(),
        "size_bytes": int(boyut),
        "placement": "quarantine",
        "delivery_status": str(teslim_durumu),
        "created_at": time.time(),
        "retention_until": time.time() + _final_artefakt_saklama_suresi(),
    }
    # Görev↔video ilişkilendirmesi ZORUNLU: sidecar (JSON) ve teslimat defteri
    # bağımsız iki kalıcı kayıttır; en az biri yazılmalıdır. İkisi de yazılamazsa
    # kopya "korundu" sayılmaz (çağıran orijinal klasörü silmez).
    yan_kayit_yazildi = False
    try:
        from telegram.delivery_ledger import _atomic_json
        _atomic_json(hedef.with_suffix(hedef.suffix + ".json"), kayit)
        yan_kayit_yazildi = True
    except Exception as exc:
        log(f"Kurtarılan final video kaydı yazılamadı ({task_id}): "
            f"{type(exc).__name__}: {exc}")
    deftere_yazildi = _kurtarilan_final_kaydet(
        task_id, kayit, "preserved", goreli_yol=hedef.name,
    )
    if not (yan_kayit_yazildi or deftere_yazildi):
        raise OSError(
            "Kurtarılan final video görevle ilişkilendirilemedi "
            "(sidecar ve teslimat defteri yazılamadı); kopya tek başına koruma sayılmaz."
        )
    return hedef, kayit


def _klasordeki_videolar(klasor):
    """Klasördeki video dosyaları (boyuta göre büyükten küçüğe)."""
    try:
        videolar = [
            yol for yol in Path(klasor).iterdir()
            if yol.is_file() and not yol.is_symlink()
            and yol.suffix.lower() in _VIDEO_UZANTILARI
        ]
    except OSError:
        return []
    try:
        videolar.sort(key=lambda yol: (yol.stat().st_size, yol.name), reverse=True)
    except OSError:
        pass
    return videolar


def _farkli_icerikli_video(videolar, sha256_beklenen):
    """Depodaki doğrulanmış kopyadan FARKLI içerikli ilk video (yoksa None).

    Hash okunamayan dosya "farklı" sayılır: doğrulanmış kopyayı korumak için
    ihtiyatlı davranılır (aday silinmez, klasör saklama süresince korunur).
    """
    if not sha256_beklenen:
        return None
    try:
        from telegram.final_artifact import sha256_of
    except Exception:
        return videolar[0] if videolar else None
    for yol in videolar:
        try:
            if sha256_of(yol) != sha256_beklenen:
                return yol
        except Exception:
            return yol
    return None


def _final_artefakt_saklama_suresi():
    """Kurtarılabilir final video saklama süresi (saniye)."""
    try:
        from telegram.final_artifact import retention_seconds
        return float(retention_seconds())
    except Exception:
        return 14 * 24 * 60 * 60.0


def _guvenli_is_klasoru_temizle(is_klasoru, job, lease_context=None):
    """AUTO iş klasörünü final video KORUNDUKTAN sonra siler (P1-4).

    Normal akış (alt worker videoyu depoya aldı ve ``preserved`` işareti bıraktı)
    değişmez: klasör eskisi gibi silinir. Koruma kurulamamışsa (disk dolu,
    manifest/kopya hatası, hardlink hatası, çökme) parent worker videoyu önce
    kurtarmayı dener; hiçbir yol başarılı olmazsa klasör SİLİNMEZ ve başlangıç
    temizliği de bu klasöre saklama süresi dolmadan dokunmaz.

    P2-1/P2-2: kurtarma için "en büyük video" gibi bir tahmin KULLANILMAZ. Dosya
    yalnız alt worker'ın işareti (gerçek ``final_video`` çıktısı + doğrulanmış
    SHA-256) ile final kabul edilir; kanıt yoksa video final olarak KAYDEDİLMEZ
    (klasör korunur). Depoda doğrulanmış bir artefakt varsa adayla değiştirilmez.

    MANUEL aşamaları bu yolu kullanmaz (``_manual_job_calistir``), davranışı
    değişmez.
    """
    klasor = Path(is_klasoru)
    task_id = str((lease_context or {}).get("task_id") or "").strip()
    isaret = _final_artefakt_isareti_oku(klasor)
    if _final_artefakt_isareti_guvenilir(isaret, task_id):
        # Alt worker videoyu doğrulanmış biçimde depoya aldı: mevcut temizlik.
        shutil.rmtree(klasor, ignore_errors=True)
        return True
    if not task_id:
        # Zamanlanmış görev kimliği yok (eski/doğrudan çağrı): davranış korunur.
        shutil.rmtree(klasor, ignore_errors=True)
        return True
    teslim = _deftere_gore_video_teslim_durumu(task_id)
    if teslim == "delivered":
        # Video Telegram'a ulaştı: kurtarma kopyası gerekmez, mevcut güvenli
        # temizlik aynen uygulanır (gereksiz kopya bırakılmaz).
        log(f"🧹 Final video teslim edilmiş; geçici iş klasörü silindi "
            f"(görev={task_id}, kurtarma kopyası gerekmiyor).")
        shutil.rmtree(klasor, ignore_errors=True)
        return True
    depo = _final_artefakt_deposu()
    # P2-1: Bu görev için DEPODA DOĞRULANMIŞ bir artefakt zaten varsa, iş
    # klasöründeki doğrulanmamış bir adayla ASLA değiştirilmez. Kurtarma
    # tamamlanmıştır; mevcut (sağlam) kopya korunur, klasör silinir.
    if depo is not None:
        depo_sha = ""
        try:
            if depo.verify(task_id):
                depo_sha = str((depo.read(task_id) or {}).get("sha256") or "")
        except Exception as exc:
            depo_sha = ""
            log(f"⚠️ Depodaki artefakt doğrulanamadı (görev={task_id}): "
                f"{type(exc).__name__}: {exc}")
        if depo_sha:
            # Depoda DOĞRULANMIŞ artefakt var: kurtarma tamamlanmıştır ve doğru
            # kopya adayla DEĞİŞTİRİLMEZ. Klasördeki doğrulanmamış videolar
            # (analiz kopyası ya da yarım deneme) final olarak kaydedilmez;
            # klasör mevcut güvenli temizlikle silinir.
            farkli = _farkli_icerikli_video(_klasordeki_videolar(klasor), depo_sha)
            if farkli is None:
                log(f"🗄️ Doğrulanmış final artefakt depoda mevcut; iş klasöründeki "
                    f"adayla değiştirilmedi (görev={task_id}).")
            else:
                log(f"🗄️ Doğrulanmış final artefakt depoda mevcut; iş klasöründeki "
                    f"farklı video ({farkli.name}) final olarak KAYDEDİLMEDİ "
                    f"(görev={task_id}).")
            shutil.rmtree(klasor, ignore_errors=True)
            return True
    kanit = _final_artefakt_kanitli_aday(klasor, isaret, task_id)
    if kanit is None:
        if _is_klasorunde_final_video_adayi(klasor, logla=False) is None:
            # Final video yok (ör. metin işi): kurtarılacak üretim çıktısı yok.
            shutil.rmtree(klasor, ignore_errors=True)
            return True
        # Video var ama GERÇEK final olduğu kanıtlanamıyor (P2-1/P2-2): analiz
        # videosunu final diye kaydetmemek için KAYDETME; klasör korunur.
        log(f"⚠️ Final video kanıtı yok (işaret/doğrulanmış kayıt yok); dosya final "
            f"olarak KAYDEDİLMEDİ, iş klasörü korundu (görev={task_id}).")
        _final_artefakt_isareti_yaz(klasor, {
            "schema_version": 1,
            "state": "unprotected",
            "task_id": task_id,
            "source_name": "",
            "sha256": "",
            "size_bytes": 0,
            "created_at": time.time(),
            "reason": "final_kaniti_yok",
        })
        return False
    aday = kanit["path"]
    # 1) Kurtarılabilir depoya al (görev kimliğiyle, doğrulanmış).
    if depo is not None:
        try:
            manifest = depo.preserve(
                aday, task_id, chat_id=job.get("chat_id"),
                mode="AUTO", delivery_status=teslim,
            )
            _kurtarilan_final_kaydet(task_id, manifest, "preserved")
            log(f"🗄️ Final video parent temizliğinde kurtarıldı "
                f"(görev={task_id}, {manifest.get('placement')}, "
                f"{manifest.get('size_bytes', 0)} bayt, teslimat={teslim}). "
                "Otomatik tekrar gönderim yapılmadı.")
            shutil.rmtree(klasor, ignore_errors=True)
            return True
        except Exception as exc:
            log(f"⚠️ Final video parent temizliğinde depoya alınamadı "
                f"(görev={task_id}): {type(exc).__name__}: {exc}")
    # 2) Son çare: DATA_DIR altında görev kimliğiyle kopya.
    try:
        hedef, kayit = _final_videoyu_karantinaya_al(
            aday, task_id, job.get("chat_id"), teslim,
        )
        log(f"🗄️ Final video son çare konumda korundu: {hedef.name} "
            f"(görev={task_id}, {kayit['size_bytes']} bayt, teslimat={teslim}).")
        shutil.rmtree(klasor, ignore_errors=True)
        return True
    except Exception as exc:
        log(f"❌ Final video kurtarılamadı; iş klasörü SİLİNMEDİ "
            f"(görev={task_id}): {type(exc).__name__}: {exc}")
    # 3) Hiçbiri olmadı: klasör olduğu gibi bırakılır, temizlik onu korur.
    _final_artefakt_isareti_yaz(klasor, {
        "schema_version": 1,
        "state": "unprotected",
        "task_id": task_id,
        "source_name": aday.name,
        "sha256": kanit["sha256"],
        "size_bytes": kanit["size_bytes"],
        "created_at": time.time(),
        "reason": "kurtarma_basarisiz",
    })
    return False


def _eski_final_artefaktlarini_temizle(log_ekle=None):
    """Saklama politikası (P1-4): yalnızca süresi DOLMUŞ kayıtlar silinir.

    Kurtarılabilir final video disk temizliğinde ASLA erken silinmez; teslimat
    defteri "delivered" diyorsa (başarılı teslimat, kayıt bırakılamadan kesinti)
    güvenle bırakılır. Defter kesin ret/belirsiz diyorsa kayıt saklama süresi
    dolana kadar korunur.
    """
    depo = _final_artefakt_deposu()
    if depo is None:
        return []

    def _defteri_isaretle(task_id, manifest, neden):
        """Silinen kaydın defterdeki durumunu güncelle (denetim izi)."""
        if manifest is None:
            return
        try:
            from telegram.final_artifact import artifact_ledger_record
            DeliveryLedger(TASK_QUEUE_ROOT, task_id).record_recoverable_artifact(
                artifact_ledger_record(manifest, "expired"),
                "released" if neden in {"delivered", "ledger_delivered"} else "expired",
            )
        except Exception as exc:
            log(f"Artefakt defter kaydı güncellenemedi ({task_id}): {type(exc).__name__}")

    try:
        silinen = depo.cleanup(
            ledger_delivery=_final_artefakt_teslim_edildi_mi,
            on_release=_defteri_isaretle,
        )
    except Exception as exc:
        if callable(log_ekle):
            log_ekle(f"Kurtarılabilir artefakt temizliği atlandı: {type(exc).__name__}: {exc}")
        return []
    if silinen and callable(log_ekle):
        log_ekle(f"🧹 Süresi dolmuş/teslim edilmiş {len(silinen)} kurtarılabilir final video kaydı temizlendi.")
    # Son çare kopyaları da aynı saklama politikasına tabidir.
    _eski_kurtarilan_finalleri_temizle(log_ekle)
    return silinen


def _gerekirse_gecici_temizlik_yap(son_temizlik, log_ekle=None, simdi=None):
    """Günde bir kez sahipsiz geçici dosyaları temizler; sonraki kontrol zamanını döndürür.

    Bot yeniden başlatılmasa bile temizlik arada çalışsın diye ana döngüden
    çağrılır. Mevcut güvenli temizlik fonksiyonlarını yeniden kullanır: PID
    (sahibi yaşıyor mu / bot süreci mi) ve yaş (2×JOB_TIMEOUT / ORIJINAL_TTL)
    kontrolleri aynen korunur; aktif işlerin dosyalarına dokunulmaz.
    """
    simdi = time.time() if simdi is None else simdi
    if simdi - son_temizlik < GUNLUK_TEMIZLIK_ARALIGI_SECONDS:
        return son_temizlik
    _eski_is_klasorlerini_temizle(log_ekle, simdi=simdi)
    _eski_orijinal_videolari_temizle(log_ekle, simdi=simdi)
    _eski_onayli_kapak_klasorlerini_temizle(log_ekle, simdi=simdi)
    _eski_final_artefaktlarini_temizle(log_ekle)
    try:
        _eski_kalici_gorevleri_temizle(log_ekle)
    except Exception as exc:
        if callable(log_ekle):
            log_ekle(f"Kalıcı görev temizlik hatası (üretim etkilenmedi): {type(exc).__name__}: {exc}")
    return simdi


def _kapasite_engeli():
    """Yeni ağır üretim işi başlamadan önce disk ve inode rezervini kontrol eder.

    Tek seferlik ve ucuz bir ölçümdür (iş başına birkaç statvfs); sürekli çalışan
    bir izleme değildir ve render/FFmpeg akışına dokunmaz. Bu fonksiyon yalnızca
    yeni iş BAŞLAMADAN çağrılır; çalışan üretim hiçbir koşulda yarıda kesilmez.

    Dönüş: rezerv altındaki ilk ``KapasiteDurumu`` ya da None (üretim başlayabilir).
    Mesaj metni çağıran tarafta kurulur (``disk_guard.engel_mesaji``), böylece
    AUTO ve MANUEL için doğru yönlendirme verilir.
    Ölçüm yapılamazsa üretim sebepsiz yere engellenmez (fail-open); yalnızca log
    yazılır. Rezerv değerleri core.disk_guard içinde VDS kapasitesine göre
    oransal belirlenir.
    """
    yollar = [tempfile.gettempdir(), str(DATA_DIR)]
    try:
        durumlar = disk_guard.kapasite_kontrolu(yollar)
    except Exception as exc:  # beklenmeyen ölçüm hatası: üretim durdurulmaz
        log(f"Kapasite kontrolü yapılamadı (üretim etkilenmedi): {type(exc).__name__}: {exc}")
        return None
    for durum in durumlar:
        if durum.olculemedi:
            log(f"Kapasite ölçülemedi ({durum.yol}): {durum.hata}; üretim engellenmedi.")
            continue
        if not durum.yeterli:
            log(f"Kapasite rezervi altında ({durum.yol}): boş alan {durum.bos_byte} bayt "
                f"(rezerv {durum.rezerv_byte}), boş inode {durum.bos_inode} "
                f"(rezerv {durum.rezerv_inode}); yeni üretim başlatılmadı.")
            return durum
    return None


# ``/kontrollu_iptal`` komutunun gerçekten iptal edebildiği durumlar (tek kaynak).
# *_KUYRUKTA dâhildir: aşama henüz başlamadığı için dosya riski yoktur; oturumun
# kuyrukta/çalışan görevi varsa ``_controlled_cancel`` içindeki scheduler kontrolü
# iptali yine reddeder. TESLIM_BELIRSIZ ayrı ele alınır (kullanıcı doğrulaması).
IPTAL_EDILEBILIR_DURUMLAR = frozenset({
    "HIKAYE_BEKLIYOR", "METIN_ONAYI_BEKLIYOR", "THREADS_BEKLIYOR",
    "KAPAK_BEKLIYOR", "QA_KALDI", "HATA_KURTARILABILIR",
    "A_KUYRUKTA", "B_KUYRUKTA", "C_KUYRUKTA", "E_KUYRUKTA",
})


def _kapasite_engelini_bildir(task, job, scheduler, worker_id, kapasite_engeli):
    """Kapasite engelini kullanıcıya iletir ve görevi güvenli biçimde bırakır.

    Görev, üretim hiç başlamadan ``capacity_reserve_blocked`` ile bırakılır
    (retry=False): kuyruk dönmez, çalışan üretim etkilenmez, payload korunur.

    MANUEL görevde gerçek bir kontrollü oturum varsa mevcut kurtarma klavyesi
    YENİ bir mesajla gönderilir; callback ``ctl:resume:<session_id>`` taşıdığı
    için yeni bir mesaj kimliğiyle çalışır ve başarısız görev kaydına takılmaz.
    Böylece kullanıcı kaynak temizliğinden sonra aynı oturumdan devam edebilir
    (kapasite hâlâ yetersizse aynı akış yeniden çalışır).

    Oturum henüz oluşmamışsa (ör. MANUEL A aşamasının ilk çalışması) kurtarma
    vaat edilmez; videonun/metnin yeniden gönderilmesi gerektiği söylenir.
    """
    task_id = task["task_id"]
    chat_id = job.get("chat_id")
    log(f"Kapasite engeli: {task_id} başlatılmadı.")
    scheduler.release(task_id, worker_id, task["lease_token"], retry=False,
                      error="capacity_reserve_blocked")

    klavye, manifest = None, None
    if task.get("mode") == "MANUEL":
        store = None
        session_id = str(job.get("session_id") or "")
        if session_id:
            # Yalnızca bu görevin GERÇEKTEN bağlı olduğu oturum okunur; sohbetin
            # eski/ilgisiz bir aktif oturumu "korundu" diye sunulmaz (B-03).
            try:
                store = _controlled_store()
                manifest = store.read(session_id)
            except Exception as exc:
                manifest = None
                log(f"Kapasite engelinde kontrollü oturum okunamadı: {type(exc).__name__}: {exc}")
        if manifest and (manifest.get("metadata") or {}).get("controlled_pipeline") is True:
            klavye = _kontrollu_kurtarma_klavyesi(store, manifest)
            durum = str(manifest.get("status") or "")
            if klavye:
                ek = ""
            elif durum in IPTAL_EDILEBILIR_DURUMLAR:
                # Bu durumda devam düğmesi yok ama /kontrollu_iptal gerçekten çalışır.
                ek = (" Bu oturum durumu için devam düğmesi üretilemedi; oturum kayıtları "
                      "korunuyor, oturumu /kontrollu_iptal ile kapatıp yeniden başlatabilirsin.")
            elif durum == "TESLIM_BELIRSIZ":
                ek = (" Teslimat sonucu belirsiz; /kontrollu_iptal komutu teslimatı "
                      "doğrulama seçeneklerini gösterir.")
            else:
                # Ne devam düğmesi ne iptal var: var olmayan bir yol vaat edilmez.
                ek = (" Bu aşama için devam düğmesi üretilemedi; oturum kayıtları korunuyor.")
            bildirim = disk_guard.engel_mesaji(
                kapasite_engeli,
                yonlendirme=(
                    "Kontrollü oturum ve önceki onayların korundu; kaynak temizliğinden "
                    "sonra aşağıdaki düğmeyle aynı aşamadan güvenli biçimde devam edebilirsin."
                    if klavye else
                    "Kontrollü oturum ve önceki onayların korundu." + ek
                ),
            )
        else:
            bildirim = disk_guard.engel_mesaji(
                kapasite_engeli,
                yonlendirme=(
                    "Bu iş için henüz kontrollü oturum oluşmadı; kaynak temizliğinden sonra "
                    "videoyu veya metni yeniden göndermen gerekir."
                ),
            )
    else:
        # AUTO: girdi yeniden gönderilir (varsayılan yönlendirme).
        bildirim = disk_guard.engel_mesaji(kapasite_engeli)

    yanit = None
    try:
        yanit = send(chat_id, bildirim, reply_markup=klavye) if klavye else send(chat_id, bildirim)
    except Exception as exc:
        yanit = None
        log(f"Kapasite engeli bildirimi gönderilemedi (görev={task_id}): "
            f"{type(exc).__name__}: {exc}")
    if not isinstance(yanit, dict) or not yanit.get("message_id"):
        # B-05: bildirim düşse bile görev kaydı ve oturumun kurtarma yolu korunur;
        # başarısızlık görünür biçimde loglanır (sessiz kaybolma yok).
        log(f"⚠️ Kapasite engeli bildirimi Telegram'a ulaşmadı (görev={task_id}); "
            f"görev capacity_reserve_blocked olarak kayıtlı, oturum kayıtları korunuyor.")
        if manifest:
            # Ulaşılabilirliği doğrulanmış yolları yaz: /kontrollu_iptal
            # kuyrukta bekleyen/onay bekleyen oturumlarda çalışır; PR #55/F1
            # sonrası görevi bırakılmış ``*_CALISIYOR`` oturumu da önce
            # kurtarılabilir duruma alıp kapatabilir.
            durum = str(manifest.get("status") or "")
            if durum in IPTAL_EDILEBILIR_DURUMLAR:
                log(f"   Oturum {durum}; kullanıcı /kontrollu_iptal ile oturumu kapatıp "
                    f"yeniden başlatabilir (bu görev zaten bırakıldı, aktif görev yok).")
            elif durum in {"A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR"}:
                log(f"   Oturum {durum}; bu görev bırakıldığı için aktif görev yok, "
                    f"kullanıcı /kontrollu_iptal ile askıda kalan oturumu kurtarıp kapatabilir.")
            elif durum == "TESLIM_BELIRSIZ":
                log(f"   Oturum {durum}; kullanıcı /kontrollu_iptal ile teslimatı doğrulayabilir.")
            else:
                log(f"   Oturum {durum}; bu durumda /kontrollu_iptal iptal etmez, kullanıcıya "
                    f"ulaşan bir sonraki aşama/onay mesajı beklenmeli.")
    try:
        delete_message(chat_id, job.get("progress_message_id"))
    except Exception as exc:
        log(f"Kapasite engeli sonrası ilerleme mesajı silinemedi: {type(exc).__name__}")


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


# MANUEL alt sürecini düşük CPU önceliğine alan minik başlatıcı. preexec_fn
# çok iş parçacıklı süreçlerde önerilmediği için ayrı bir exec sarmalayıcı
# kullanılır: nice değeri ayarlanır ve aynı PID ile asıl komut exec edilir.
# Bu yalnızca ZAMANLAMA önceliğidir; hiçbir FFmpeg/render parametresi değişmez.
_NICE_BASLATICI = (
    "import os, sys\n"
    "try:\n"
    "    os.nice(int(sys.argv[1]))\n"
    "except OSError:\n"
    "    pass\n"
    "os.execv(sys.argv[2], sys.argv[2:])\n"
)


def _nice_sarmalayici(komut, nice_degeri):
    """Komutu düşük öncelikli başlatıcıyla sarar (nice 0 ise dokunmaz)."""
    try:
        deger = int(nice_degeri)
    except (TypeError, ValueError):
        return list(komut)
    if deger <= 0:
        return list(komut)
    return [sys.executable, "-c", _NICE_BASLATICI, str(deger), *komut]


def _worker_calistir(env, timeout=None, komut=None, cancel_event=None, poll_interval=0.5,
                     dusuk_oncelik=False):
    """Worker ve FFmpeg torunlarını timeout veya lease kaybında birlikte durdurur."""
    timeout = JOB_TIMEOUT_SECONDS if timeout is None else timeout
    komut = komut or [sys.executable, "-m", "telegram.telegram_pipeline_worker"]
    if dusuk_oncelik:
        komut = _nice_sarmalayici(komut, MANUEL_NICE_SEC)
    proc = subprocess.Popen(
        komut, cwd=str(ROOT), env=env, start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _surec_grubunu_sonlandir(proc)
                raise LeaseLostError("Production lease renewal failed; child process group stopped.")
            code = proc.poll()
            if code is not None:
                return code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _surec_grubunu_sonlandir(proc)
                raise subprocess.TimeoutExpired(komut, timeout)
            time.sleep(min(poll_interval, remaining))
    except subprocess.TimeoutExpired:
        if proc.poll() is None:
            _surec_grubunu_sonlandir(proc)
        raise


def job_calistir(job, lease_context=None):
    chat_id = job["chat_id"]

    def _notify_user(message):
        # Durable scheduler owns the single terminal notification; this avoids
        # contradictory retry advice before the delivery ledger is inspected.
        if not lease_context:
            send(chat_id, message)

    def _record_parent_failure(exc):
        if lease_context:
            try:
                DeliveryLedger(TASK_QUEUE_ROOT, lease_context["task_id"]).set_production_status(
                    "failed", error_type=type(exc).__name__, error=_scrub(str(exc)),
                )
            except Exception as ledger_exc:
                log(f"Üretim hatası ledger'a yazılamadı: {type(ledger_exc).__name__}")
    # Bu işin tüm geçici dosyaları (final video, sıkıştırılmış kopya, wav'lar,
    # Gemini analiz kopyası) bu klasöre yazılır; iş bitince klasör silinir.
    # Klasör adı sahibinin PID'ini taşır (güvenli başlangıç temizliği için).
    try:
        is_klasoru = Path(tempfile.mkdtemp(prefix=f"{IS_KLASORU_ONEKI}{os.getpid()}_{job['update_id']}_"))
    except OSError as exc:
        log(f"Geçici klasör oluşturulamadı: {type(exc).__name__}: {exc}")
        _record_parent_failure(exc)
        _notify_user(f"❌ Geçici çalışma klasörü oluşturulamadı: {_scrub(str(exc))[:180]}")
        delete_message(chat_id, job.get("progress_message_id"))
        return
    heartbeat_stop = threading.Event()
    cancel_event = threading.Event()
    heartbeat_thread = None
    if lease_context:
        def _heartbeat():
            while not heartbeat_stop.wait(SCHEDULER_HEARTBEAT_SECONDS):
                for attempt in range(3):
                    try:
                        lease_context["scheduler"].renew(
                            lease_context["task_id"], lease_context["worker_id"], lease_context["lease_token"],
                        )
                        break
                    except LeaseError as exc:
                        log(f"Lease kesin olarak kaybedildi; worker durdurulacak: {exc}")
                        cancel_event.set()
                        return
                    except Exception as exc:
                        log(f"Lease yenileme geçici hatası ({attempt + 1}/3): {type(exc).__name__}: {exc}")
                        if attempt == 2:
                            cancel_event.set()
                            return
                        if heartbeat_stop.wait(SCHEDULER_HEARTBEAT_RETRY_SECONDS):
                            return
        heartbeat_thread = threading.Thread(target=_heartbeat, name="production-lease-heartbeat", daemon=True)

    env = dict(os.environ)
    env.update({
        "TELEGRAM_CHAT_ID": str(chat_id),
        "TELEGRAM_UPDATE_ID": str(job["update_id"]),
        "CONTENT_TONE": job["tone"],
        "VIDEO_ANALYSIS_NOTE": job.get("note", ""),
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": str(is_klasoru),
    })
    if lease_context:
        env.update({
            "DELIVERY_TASK_ID": lease_context["task_id"],
            "DELIVERY_WORKER_ID": lease_context["worker_id"],
            "DELIVERY_LEASE_TOKEN": lease_context["lease_token"],
            "DELIVERY_QUEUE_ROOT": str(TASK_QUEUE_ROOT),
            "DELIVERY_PARENT_PID": str(os.getpid()),
        })
    env.pop("VIDEO_FILES", None)
    env.pop("TEXT_INPUT", None)
    video_yolu = None
    if heartbeat_thread is not None:
        heartbeat_thread.start()
    try:
        if job["type"] == "video":
            ad = f"{job['update_id']}_{_safe_filename(job['filename'])}"
            video_yolu = DATA_DIR / ad
            # Mesajdaki file_size varsa indirmeye başlamadan sınırı kontrol et
            # (TelegramDosyaLimiti aşağıdaki except bloğunda kullanıcıya iletilir).
            _indirme_boyutunu_dogrula(job.get("file_size"))
            indirme_mesaji = send(chat_id, "📥 Video indiriliyor...")
            indirme_mesaji_id = (indirme_mesaji.get("message_id")
                                 if isinstance(indirme_mesaji, dict) else None)
            try:
                video_indir(job["file_id"], video_yolu)
            finally:
                # İndirme bildirimi yalnızca indirme sürerken görünür kalsın.
                delete_message(chat_id, indirme_mesaji_id)
            env["VIDEO_FILES"] = video_yolu.as_posix()
        else:
            env["TEXT_INPUT"] = job["text"]
        if cancel_event.is_set():
            raise LeaseLostError("Production lease was lost before child start.")
        kod = _worker_calistir(env, cancel_event=cancel_event if lease_context else None)
        if kod != 0:
            _notify_user("❌ Reels pipeline bu çalışmada sonuç üretemedi.")
        return kod
    except LeaseLostError as exc:
        log(f"Lease kaybı: {exc}")
        _record_parent_failure(exc)
        _notify_user("⚠️ Üretim güvenliği için worker durduruldu.")
        return 2
    except subprocess.TimeoutExpired as exc:
        _record_parent_failure(exc)
        _notify_user(f"❌ Pipeline 30 dakikada bitmedi, durduruldu: {_scrub(str(exc))[:160]}")
        return 1
    except TelegramDosyaLimiti as exc:
        log(f"İndirme limiti: {exc}")
        _record_parent_failure(exc)
        _notify_user(str(exc))
        return 1
    except Exception as exc:
        log(f"İş hatası: {type(exc).__name__}: {exc}")
        _record_parent_failure(exc)
        # Her hatayı 20 MB sınırına bağlamıyoruz; gerçek hata metni kullanıcıya gider.
        _notify_user(_indirme_hatasi_mesaji(exc) if job["type"] == "video"
                     else f"❌ İş başlatılamadı: {_scrub(str(exc))[:300]}")
        return 1
    finally:
        if heartbeat_thread is not None:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=10)
        # P1-4: final video KORUNDUĞU KANITLANMADAN geçici klasör silinmez.
        # (Normal akışta alt worker videoyu depoya alır ve klasör eskisi gibi
        # silinir; koruma kurulamadıysa dosya burada kurtarılır ya da kalır.)
        try:
            _guvenli_is_klasoru_temizle(is_klasoru, job, lease_context)
        except Exception as exc:
            # Temizlik kararı verilemiyorsa dosya kaybı yerine disk kullanımı
            # tercih edilir: klasör bırakılır, hata loglanır.
            log(f"⚠️ İş klasörü güvenli temizliği atlandı, klasör korundu "
                f"({is_klasoru.name}): {type(exc).__name__}: {exc}")
        if video_yolu is not None:
            try:
                video_yolu.unlink(missing_ok=True)
            except OSError:
                pass
        # Seçim/kuyruk bildirimi işin tamamlanması veya başarısızlığı sonrası kalkar.
        delete_message(chat_id, job.get("progress_message_id"))


def _delivery_recovery_message(overall):
    if overall == "ambiguous":
        return ("⚠️ Telegram teslimatının sonucu belirsiz kaldı. Çift gönderimi önlemek için otomatik tekrar yapılmadı. "
                "Sohbeti kontrol et; gerekirse eksik parçayı manuel iste.")
    if overall == "partial":
        return ("⚠️ Üretimin bazı parçaları teslim edildi, bazıları tamamlanamadı. Gönderilmiş içerikler tekrar edilmeyecek; "
                "eksik parçalar ayrıca kontrol edilmeli.")
    if overall == "failed":
        return "❌ Telegram teslimatı kesin olarak reddedildi. Otomatik tekrar yapılmadı; hata kontrol edilmeli."
    return "❌ Teslimat doğrulanamadı. Güvenlik nedeniyle otomatik tekrar yapılmadı."


def _final_report_may_have_reached_user(summary):
    status = (summary.get("assets", {}).get("final_report") or {}).get("status")
    return status in {"delivered", "ambiguous", "partial", "sending"}


def _final_report_requires_missing_media_notice(summary):
    """Notify once when a report may be visible but deliverable media remains incomplete."""
    if not _final_report_may_have_reached_user(summary):
        return False
    if (summary.get("report_update_status") or {}).get("status") == "delivered":
        return False
    assets = summary.get("assets", {})
    media_assets = [
        asset for key, asset in assets.items()
        if key != "final_report"
        and (asset or {}).get("status") not in {"not_available", "quarantined", "delivered"}
    ]
    return bool(media_assets)


def _manual_job_calistir(job, lease_context=None):
    """Run one MANUEL controlled stage in the same fenced single worker slot."""
    chat_id = job["chat_id"]
    stage = str(job.get("stage") or "").upper()
    if stage not in {"A", "B", "C", "E"}:
        raise ValueError("Geçersiz kontrollü üretim aşaması.")
    work_dir = Path(tempfile.mkdtemp(prefix=f"{IS_KLASORU_ONEKI}{os.getpid()}_manual_"))
    heartbeat_stop = threading.Event()
    cancel_event = threading.Event()
    heartbeat_thread = None
    source_path = None
    try:
        if stage == "A" and not job.get("session_id"):
            if job.get("type") != "video":
                raise ValueError("MANUEL başlangıç için video gönderilmelidir.")
            _indirme_boyutunu_dogrula(job.get("file_size"))
            source_path = work_dir / _safe_filename(job.get("filename") or "manual.mp4")
            video_indir(job["file_id"], source_path)

        if lease_context:
            def _heartbeat():
                while not heartbeat_stop.wait(SCHEDULER_HEARTBEAT_SECONDS):
                    for attempt in range(3):
                        try:
                            lease_context["scheduler"].renew(
                                lease_context["task_id"], lease_context["worker_id"], lease_context["lease_token"],
                            )
                            break
                        except LeaseError as exc:
                            log(f"MANUEL lease kaybedildi; aşama durdurulacak: {exc}")
                            cancel_event.set()
                            return
                        except Exception as exc:
                            log(f"MANUEL lease yenileme geçici hatası ({attempt + 1}/3): {type(exc).__name__}: {exc}")
                            if attempt == 2:
                                cancel_event.set()
                                return
                            if heartbeat_stop.wait(SCHEDULER_HEARTBEAT_RETRY_SECONDS):
                                return
            heartbeat_thread = threading.Thread(target=_heartbeat, name="manual-lease-heartbeat", daemon=True)
            heartbeat_thread.start()

        env = dict(os.environ)
        env.update({
            "TELEGRAM_CHAT_ID": str(chat_id),
            "TELEGRAM_USER_ID": str(job.get("user_id") or ""),
            "TELEGRAM_UPDATE_ID": str(job.get("update_id") or "0"),
            "CONTENT_TONE": str(job.get("tone") or "dengeli"),
            "VIDEO_ANALYSIS_NOTE": str(job.get("note") or ""),
            "CONTROLLED_STAGE": stage,
            "CONTROLLED_ACTION": str(job.get("action") or "run"),
            "CONTROLLED_NOTE": str(job.get("note") or ""),
            "CONTROLLED_SESSION_ID": str(job.get("session_id") or ""),
            "CONTROLLED_COVER_HASH": str(job.get("cover_hash") or ""),
            "PYTHONUNBUFFERED": "1",
            "TMPDIR": str(work_dir),
        })
        if source_path is not None:
            env["CONTROLLED_SOURCE_PATH"] = str(source_path)
        else:
            env.pop("CONTROLLED_SOURCE_PATH", None)
        env.pop("VIDEO_FILES", None)
        env.pop("TEXT_INPUT", None)
        if lease_context:
            env.update({
                # The running stage task's own identity: a commit may only
                # clear the pending-revision record this very task created.
                "CONTROLLED_TASK_ID": lease_context["task_id"],
                "DELIVERY_TASK_ID": lease_context["task_id"],
                "DELIVERY_LEDGER_ID": str(job.get("delivery_task_id") or lease_context["task_id"]),
                "DELIVERY_WORKER_ID": lease_context["worker_id"],
                "DELIVERY_LEASE_TOKEN": lease_context["lease_token"],
                "DELIVERY_QUEUE_ROOT": str(TASK_QUEUE_ROOT),
                "DELIVERY_PARENT_PID": str(os.getpid()),
            })
        if cancel_event.is_set():
            raise LeaseLostError("MANUEL stage lease lost before child start.")
        return _worker_calistir(
            env, cancel_event=cancel_event if lease_context else None,
            komut=[sys.executable, "-m", "telegram.controlled_pipeline_worker"],
            # CPU payı AUTO üretiminde kalır (yalnızca zamanlama önceliği).
            dusuk_oncelik=True,
        )
    finally:
        if heartbeat_thread is not None:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=10)
        shutil.rmtree(work_dir, ignore_errors=True)


def _gorev_cikti_teslim_edilmis_mi(ledger, task, action=""):
    """Görevin işi teslimat defterine göre TAMAMEN bitmiş mi?

    Kapasite kontrolünden ÖNCE bakılır: bitmiş bir aşama yeniden çalıştırılmaz.
    Kısmi teslimatta False döner; eksik parçayı yalnız worker tamamlayabilir.

    * E: video + açıklama birlikte teslim edilmiş olmalı (``overall``).
    * C: kapak görseli kaydı varsa veya iş ``cover_prepare`` ise atlanmaz; yalnız
      metnin gitmiş olması görseli kanıtlamaz (karar worker'ındır).
    * A/B: aşama metni teslim edilmiş olmalı.

    Defter okunamazsa kapasite kontrolü normal biçimde uygulanır.
    """
    stage = str(task.get("stage") or "").upper()
    try:
        durum = ledger.recover()
    except Exception as exc:
        log(f"Teslimat defteri okunamadı, kapasite kontrolü uygulanacak "
            f"(görev={task.get('task_id')}): {type(exc).__name__}: {exc}")
        return False
    assets = durum.get("assets") or {}
    if stage == "E":
        return ((assets.get("controlled_final_video") or {}).get("status") == "delivered"
                and durum.get("overall") == "delivered")
    if stage == "C" and (action == "cover_prepare" or "controlled_cover_preview" in assets):
        return False
    return (assets.get(f"controlled_stage_{stage}") or {}).get("status") == "delivered"


def _scheduled_task_run(task, scheduler, payload_store, worker_id):
    task_id = task["task_id"]
    ledger = DeliveryLedger(TASK_QUEUE_ROOT, task_id)
    lease = {"scheduler": scheduler, "task_id": task_id, "worker_id": worker_id,
             "lease_token": task["lease_token"]}
    try:
        job = payload_store.get(task_id)
    except Exception as exc:
        scheduler.release(task_id, worker_id, task["lease_token"], retry=False,
                          error=f"payload_unavailable_{type(exc).__name__}")
        send(task["chat_id"], "❌ Kuyruk kaydı bulundu ancak iş verisi okunamadı. Güvenlik için üretim başlatılmadı.")
        return
    job["chat_id"] = task["chat_id"]
    if task.get("mode") == "MANUEL" and job.get("delivery_task_id"):
        ledger = DeliveryLedger(TASK_QUEUE_ROOT, str(job["delivery_task_id"]))
    if task.get("mode") == "MANUEL":
        parent_error_reported = False
        # Idempotency önce (B-04): çıktısı teslim defterinde zaten teslim
        # edilmiş bir MANUEL aşaması yeniden ÇALIŞTIRILMAZ. Bu durumda yeni
        # kaynak tüketilmediği için kapasite rezervi de aranmaz; aksi hâlde
        # tekrar işlenen tamamlanmış bir görev yanlışlıkla terminal
        # ``capacity_reserve_blocked`` hatası alırdı. Görev, mevcut kapanış
        # mantığıyla (code=0 -> teslimat durumuna göre) kapatılır.
        if _gorev_cikti_teslim_edilmis_mi(ledger, task, str(job.get("action") or "")):
            log(f"Teslim edilmiş MANUEL aşama yeniden çalıştırılmadı: {task_id}")
            code = 0
        else:
            # Yeni ağır üretim aşaması başlamadan önce disk/inode rezervi kontrol
            # edilir. Rezerv yetersizse aşama hiç başlatılmaz; kullanıcıya oturumun
            # gerçek durumuna uygun kurtarma düğmesiyle yeni bir mesaj gider.
            kapasite_engeli = _kapasite_engeli()
            if kapasite_engeli:
                _kapasite_engelini_bildir(task, job, scheduler, worker_id, kapasite_engeli)
                return
            try:
                code = _manual_job_calistir(job, lease)
            except Exception as exc:
                code = 1
                parent_error_reported = True
                log(f"MANUEL aşama hatası: {type(exc).__name__}: {exc}")
                keyboard = None
                try:
                    store = _controlled_store()
                    manifest = store.read(str(job.get("session_id") or "")) if job.get("session_id") else store.active_session(job["chat_id"])
                    if manifest and (manifest.get("metadata") or {}).get("controlled_pipeline") is True:
                        keyboard = _kontrollu_kurtarma_klavyesi(store, manifest)
                except Exception:
                    pass
                error_text = f"❌ Kontrollü üretim aşaması tamamlanamadı: {_scrub(str(exc))[:220]}"
                if keyboard:
                    send(job["chat_id"], error_text, reply_markup=keyboard)
                else:
                    send(job["chat_id"], error_text)
        current = ledger.recover()
        final_asset = (current.get("assets") or {}).get("controlled_final_video") or {}
        final_status = final_asset.get("status")
        delivery_complete = current.get("overall") == "delivered"
        assets_now = current.get("assets") or {}
        stage_output_status = (assets_now.get(f"controlled_stage_{task.get('stage')}") or {}).get("status")
        session_id = str(job.get("session_id") or "")
        # Cover-photo tasks have two independent success conditions: this
        # task's dedicated ``controlled_cover_preview`` ledger entry must be
        # delivered AND the manifest must carry the delivery record for the
        # current preview hashes. Neither a delivered stage-C text, nor the
        # photo alone, nor a zero child exit code substitutes for the other.
        photo_status = (
            (assets_now.get("controlled_cover_preview") or {}).get("status")
            if task.get("stage") == "C" else None
        )
        photo_recorded = bool(
            photo_status == "delivered" and session_id
            and _cover_preview_recorded(_controlled_store(), session_id)
        )
        photo_unrecorded = photo_status == "delivered" and not photo_recorded
        # ``cover_prepare`` has exactly one output -- the preview photo plus
        # its manifest record -- so neither a stage-C text nor a zero exit
        # code can ever complete it. (``cover_review`` may legitimately end
        # with a delivered error text when no usable preview exists; that
        # completion still never marks a preview as delivered.)
        photo_only_action = str(job.get("action") or "") == "cover_prepare"
        if task.get("stage") == "E" and final_status == "delivered" and delivery_complete and session_id:
            try:
                from core.session_manifest import SessionManifestStore
                store = SessionManifestStore()
                manifest = store.read(session_id)
                if manifest.get("status") == "GONDERILIYOR":
                    store.transition(session_id, manifest["revision"], "TESLIM_EDILDI")
            except Exception as exc:
                log(f"MANUEL teslimat manifesti kurtarılamadı: {type(exc).__name__}: {exc}")
        if task.get("stage") == "E":
            task_complete = delivery_complete
        elif photo_unrecorded:
            # Photo sent but manifest record missing/mismatched: the task
            # must not complete on child exit or ledger state alone.
            task_complete = False
        elif photo_status == "delivered":
            task_complete = photo_recorded
        elif photo_only_action:
            task_complete = False
        elif stage_output_status == "delivered":
            task_complete = True
        elif code == 0 and str(job.get("action") or "") != "cover_review":
            task_complete = True
        else:
            task_complete = False
        if task_complete:
            scheduler.complete(task_id, worker_id, task["lease_token"])
            try:
                payload_store.delete(task_id)
            except Exception as exc:
                log(f"Tamamlanan MANUEL payload temizlenemedi ({task_id}): {type(exc).__name__}")
        else:
            delivery_failure_status = ""
            if task.get("stage") == "E" and session_id and current.get("overall") in {"ambiguous", "partial", "failed"}:
                try:
                    from core.session_manifest import SessionManifestStore
                    store = SessionManifestStore()
                    manifest = store.read(session_id)
                    assets = current.get("assets") or {}
                    uncertain = current.get("overall") == "ambiguous" or any(
                        (asset or {}).get("status") in {"ambiguous", "sending"}
                        for asset in assets.values()
                    )
                    if manifest.get("status") == "GONDERILIYOR":
                        manifest = store.transition(
                            session_id, manifest["revision"],
                            "TESLIM_BELIRSIZ" if uncertain else "HATA_KURTARILABILIR",
                            error=("Telegram teslimat sonucu belirsiz." if uncertain
                                   else "Telegram teslimatı: kesin ret; teslim edilmeyen parçalar güvenli biçimde yeniden denenebilir."),
                        )
                    delivery_failure_status = str(manifest.get("status") or "")
                except Exception as exc:
                    log(f"MANUEL teslimat hata durumu kaydedilemedi: {type(exc).__name__}: {exc}")
            scheduler.release(task_id, worker_id, task["lease_token"], retry=False,
                              error=f"manual_stage_{task.get('stage')}_exit_{code}")
            if task.get("stage") == "E":
                status = delivery_failure_status
                if not status:
                    try:
                        from core.session_manifest import SessionManifestStore
                        status = str(SessionManifestStore().read(session_id).get("status") or "")
                    except Exception:
                        status = ""
                if status == "HATA_KURTARILABILIR":
                    if not parent_error_reported:
                        keyboard = {"inline_keyboard": [[{"text": "♻️ Teslimatı güvenli biçimde yeniden dene", "callback_data": f"ctl:resume:{session_id}"}]]}
                        video_ready = False
                        try:
                            from core.session_manifest import SessionManifestStore
                            current_manifest = SessionManifestStore().read(session_id)
                            video_record = (current_manifest.get("artifacts") or {}).get("final_video") or {}
                            video_ready = (
                                SessionManifestStore()._verified_named_artifact(
                                    current_manifest, "final_video", video_record.get("sha256"),
                                ) == "final_video"
                            )
                        except Exception:
                            video_ready = False
                        if current.get("overall") in {"ambiguous", "partial"}:
                            message_text = "⚠️ Telegram teslimatının bir bölümü tamamlandı, kalan bölüm tamamlanamadı. Teslim edilen parçalar korunuyor; yalnız güvenli biçimde eksik kalanlar yeniden denenebilir."
                        elif video_ready:
                            message_text = "❌ Telegram teslimatı tamamlanamadı. Doğrulanmış final video ve onaylar korundu; yalnız teslimat yeniden denenebilir."
                        else:
                            message_text = "❌ Render/teslimat tamamlanamadı. Final video henüz doğrulanamadı; oturum ve onay kayıtları korundu, güvenli aşamadan devam edebilirsin."
                        send(job["chat_id"], message_text, reply_markup=keyboard)
                elif (status == "TESLIM_BELIRSIZ" or current.get("overall") in {"ambiguous", "partial"}) and not parent_error_reported:
                    send(job["chat_id"], "⚠️ Aşama mesajının teslim sonucu belirsiz. Çift gönderim yapmamak için otomatik tekrar durduruldu; sohbeti kontrol et.")
                elif current.get("overall") == "not_started" and not parent_error_reported:
                    keyboard = None
                    detail = ""
                    try:
                        from core.session_manifest import SessionManifestStore
                        detail = str(SessionManifestStore().read(session_id).get("last_error") or "").strip()
                    except Exception:
                        pass
                    suffix = f"\nAyrıntı: {_scrub(detail)[:180]}" if detail else ""
                    if status in {"HATA_KURTARILABILIR", "E_CALISIYOR", "E_KUYRUKTA"}:
                        keyboard = {"inline_keyboard": [[{"text": "♻️ Güvenli aşamadan devam et", "callback_data": f"ctl:resume:{session_id}"}]]}
                    message_text = "❌ Kontrollü render/teslimat aşaması tamamlanamadı. Oturum kayıtları korundu; güvenli devam için düğmeyi kullan." if keyboard else "❌ Kontrollü render/teslimat aşaması tamamlanamadı. Oturum kayıtları korundu; hata incelenmeli."
                    send(job["chat_id"], message_text + suffix, reply_markup=keyboard)
            elif photo_unrecorded and not parent_error_reported:
                keyboard = _cover_recovery_keyboard(_controlled_store(), {}, sid=session_id)
                send(job["chat_id"], "🖼️ Kapak fotoğrafı Telegram'a ulaştı ancak sistemdeki teslim kaydı tamamlanamadı. Görseli onaylayabilmek için aşağıdaki düğmeyle önizlemeyi yeniden göndererek kaydı güvenli biçimde tamamla; render kapalı kalacak.", reply_markup=keyboard)
            elif (
                task.get("stage") == "C" and session_id
                and photo_status in {"failed_definitive", "ambiguous", "partial"}
                and not parent_error_reported
            ):
                # The mandatory cover photo failed definitively or its
                # outcome is uncertain: never leave the user locked out
                # without a state-aware recovery path. The keyboard only
                # offers earned actions (cov_review resend / cover_ai, or
                # the current cov_ok when a real delivery record exists).
                keyboard = _cover_recovery_keyboard(_controlled_store(), {}, sid=session_id)
                if photo_status == "failed_definitive":
                    message_text = "❌ Kapak fotoğrafı Telegram tarafından kesin olarak reddedildi; görsel teslim edilmedi ve onay verilemez. Aşağıdaki düğmelerle önizlemeyi yeniden göndermeyi deneyebilir veya kapağı notla yeniden hazırlatabilirsin; render kapalı kalacak."
                else:
                    message_text = "⚠️ Kapak fotoğrafının Telegram teslim sonucu belirsiz kaldı; fotoğrafın ulaşıp ulaşmadığı doğrulanamadı ve hiçbir onay kaydedilmedi. Aşağıdaki düğmelerle önizlemeyi yeniden göndererek kaydı güvenli biçimde tamamlayabilir veya kapağı notla yeniden hazırlatabilirsin; render kapalı kalacak."
                sent = send(job["chat_id"], message_text, reply_markup=keyboard)
                if sent is None:
                    log(f"Kapak fotoğrafı kurtarma mesajı gönderilemedi (oturum={session_id}, photo_status={photo_status}); görev failed bırakıldı, payload ve oturum korundu.")
            elif stage_output_status != "delivered":
                if current.get("overall") == "not_started" and not parent_error_reported:
                    detail = ""
                    status = ""
                    try:
                        from core.session_manifest import SessionManifestStore
                        failed_manifest = SessionManifestStore().read(session_id) if session_id else None
                        detail = str((failed_manifest or {}).get("last_error") or "").strip()
                        status = str((failed_manifest or {}).get("status") or "")
                    except Exception:
                        pass
                    suffix = f"\nAyrıntı: {_scrub(detail)[:180]}" if detail else ""
                    keyboard = None
                    if status in {"HATA_KURTARILABILIR", "A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR", "B_KUYRUKTA", "C_KUYRUKTA", "E_KUYRUKTA"}:
                        keyboard = {"inline_keyboard": [[{"text": "♻️ Güvenli aşamadan devam et", "callback_data": f"ctl:resume:{session_id}"}]]}
                    elif status == "HIKAYE_BEKLIYOR":
                        keyboard = {"inline_keyboard": [[
                            _button("🤖 Hikâyeyi notla yeniden değerlendir", "story_ai", session_id),
                            _button("✍️ Konuyu elle gir", "story_manual", session_id),
                        ]]}
                    elif status in {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}:
                        keyboard = {"inline_keyboard": [[
                            _button("🤖 Senaryoyu notla yeniden hazırla", "script_ai", session_id),
                            _button("✍️ Metni elle düzenle", "script_manual", session_id),
                        ]]}
                    elif status == "THREADS_BEKLIYOR":
                        keyboard = _threads_recovery_keyboard(_controlled_store(), failed_manifest)
                    elif status == "KAPAK_BEKLIYOR":
                        keyboard = _cover_recovery_keyboard(_controlled_store(), failed_manifest or {}, sid=session_id)
                    send(job["chat_id"], "❌ Kontrollü aşama tamamlanamadı. Oturum ve önceki onayların korundu; aşağıdaki düğmelerle güvenli biçimde devam edebilirsin." + suffix, reply_markup=keyboard)
                elif current.get("overall") in {"ambiguous", "partial"} and not parent_error_reported:
                    send(job["chat_id"], "⚠️ Aşama mesajının bazı parçalarının teslim sonucu belirsiz. Çift gönderim yapmamak için otomatik tekrar durduruldu; sohbeti kontrol et.")
        delete_message(job.get("chat_id"), job.get("progress_message_id"))
        return
    previous = ledger.recover()
    previous_production = (previous.get("production_status") or {}).get("status", "not_started")
    # A delivered report is not proof that a Reels/video was produced.
    if previous_production == "succeeded" and previous["overall"] == "delivered":
        scheduler.complete(task_id, worker_id, task["lease_token"])
        try:
            payload_store.delete(task_id)
        except Exception as exc:
            log(f"Tamamlanan payload temizlenemedi ({task_id}): {type(exc).__name__}")
        delete_message(job.get("chat_id"), job.get("progress_message_id"))
        return
    if previous_production in {"running", "failed"} or previous["overall"] != "not_started":
        scheduler.release(task_id, worker_id, task["lease_token"], retry=False,
                          error=f"production_{previous_production}_delivery_{previous['overall']}")
        if _final_report_requires_missing_media_notice(previous):
            send(job["chat_id"], "⚠️ Rapordaki bekleyen parçalar tamamlanamadı; sohbeti kontrol et.")
        elif not _final_report_may_have_reached_user(previous):
            if previous_production in {"running", "failed"}:
                send(job["chat_id"], "❌ Önceki üretim tamamlanmadan kesildi. İş verisi korundu; otomatik tekrar yapılmadı.")
            else:
                send(job["chat_id"], _delivery_recovery_message(previous["overall"]))
        delete_message(job.get("chat_id"), job.get("progress_message_id"))
        return

    # Kapasite kontrolü burada, ledger idempotency kontrollerinden SONRA çalışır:
    # teslim edilmiş veya kesin sonuçlanmış bir iş kapasite nedeniyle yanlışlıkla
    # engellenmez; yalnızca gerçekten yeni kaynak tüketen üretim engellenir.
    kapasite_engeli = _kapasite_engeli()
    if kapasite_engeli:
        _kapasite_engelini_bildir(task, job, scheduler, worker_id, kapasite_engeli)
        return
    code = job_calistir(job, lease_context=lease)
    current = ledger.recover()
    production_status = (current.get("production_status") or {}).get("status", "not_started")
    if code == 0 and production_status == "succeeded" and current["overall"] == "delivered":
        scheduler.complete(task_id, worker_id, task["lease_token"])
        try:
            payload_store.delete(task_id)
        except Exception as exc:
            log(f"Tamamlanan payload temizlenemedi ({task_id}): {type(exc).__name__}")
    else:
        scheduler.release(task_id, worker_id, task["lease_token"], retry=False,
                          error=f"worker_exit_{code}_production_{production_status}_delivery_{current['overall']}")
        # The worker's final report is already the terminal user notification.
        # Never send a second, potentially contradictory message after it.
        if _final_report_requires_missing_media_notice(current):
            send(job["chat_id"], "⚠️ Rapordaki bekleyen parçalar tamamlanamadı; sohbeti kontrol et.")
        elif not _final_report_may_have_reached_user(current):
            detail = (current.get("production_status") or {}).get("error")
            if production_status in {"failed", "running"}:
                message = "❌ Üretim tamamlanamadı."
                if detail:
                    message += f" Neden: {_scrub(detail)[:180]}"
                message += " İş verisi korundu; yeni istek gönderebilirsin."
            elif current["overall"] != "not_started":
                message = _delivery_recovery_message(current["overall"])
            else:
                message = "❌ Üretim doğrulanamadı. İş verisi korundu; yeni istek gönderebilirsin."
            send(job["chat_id"], message)


_MANUEL_RAM_UYARISI_VERILDI = threading.Event()


def _bos_ram_bayt():
    """MemAvailable (bayt) ya da ölçülemiyorsa None."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for satir in fh:
                if satir.startswith("MemAvailable:"):
                    return int(satir.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _manuel_baslatma_uygun():
    """MANUEL yeni aşama AUTO'ya kaynak baskısı yapmadan başlayabilir mi?

    Ölçüm başarısızsa üretim SEBEPSİZ engellenmez (fail-open, disk_guard ile
    aynı felsefe). Yalnızca MANUEL slotu bu kapıdan geçer; AUTO yolu hiç
    değişmez.
    """
    if MANUEL_MIN_BOS_RAM_MB > 0:
        bos = _bos_ram_bayt()
        if bos is not None and bos < MANUEL_MIN_BOS_RAM_MB * 1024 * 1024:
            if not _MANUEL_RAM_UYARISI_VERILDI.is_set():
                _MANUEL_RAM_UYARISI_VERILDI.set()
                log(f"⏸️ MANUEL aşama bekletiliyor: boş RAM {bos / (1024 * 1024):.0f} MB < "
                    f"eşik {MANUEL_MIN_BOS_RAM_MB} MB (AUTO üretimi korunuyor).")
            return False, "ram"
    return True, ""


def _agir_render_kilidi_al(blocking=False):
    """Ağır render kilidini almayı dener (varsayılan: beklemeden)."""
    try:
        return bool(AGIR_RENDER_KILIDI.acquire(blocking=blocking))
    except TypeError:
        # Testte yerine konan düz ``threading.Lock`` uyumluluğu.
        return bool(AGIR_RENDER_KILIDI.acquire(False))


def _agir_render_kilidini_birak():
    """Kilidi bırakır ve bekleyen slotları uyandırır (hata akışında da güvenli)."""
    try:
        AGIR_RENDER_KILIDI.release()
    except RuntimeError:
        pass
    finally:
        AGIR_RENDER_BOSALDI.set()


def _agir_kilidi_bekle(sure=1.0):
    """Kilit doluyken slot döngüsünü bekletir (mevcut uyandırma düzeni korunur)."""
    SCHEDULER_WAKE.wait(timeout=sure)
    SCHEDULER_WAKE.clear()


def _manuel_slotunun_sonraki_gorevi(scheduler):
    """MANUEL slotunun bir sonraki talep edeceği görev (talep sırasının aynısı).

    Dönüş: ``(gorev, belirsiz)``. ``belirsiz=True`` ise kuyruk okunamadı; çağıran
    temkinli davranıp işi AĞIR kabul eder (AUTO'nun hızı riske atılmaz).
    """
    try:
        adaylar = [
            task for task in scheduler.tasks_with_state("queued")
            if task.get("mode") == "MANUEL"
        ]
    except Exception as exc:
        log(f"Ağır MANUEL iş taraması yapılamadı: {type(exc).__name__}: {exc}")
        return None, True
    if not adaylar:
        return None, False
    # claim_next() sırası: (created_at, task_id). Aynı sıra burada da uygulanır.
    adaylar.sort(key=lambda task: (float(task.get("created_at") or 0.0),
                                   str(task.get("task_id") or "")))
    return adaylar[0], False


def _manuel_slotu_gorev_talep_et(scheduler, worker_id):
    """MANUEL görevini ağır render kilidiyle KOORDİNELİ biçimde talep eder.

    Kök neden (P1-3): eskiden "sırada ağır iş var mı" taraması ile
    ``claim_next`` arasında yeni bir Stage E işi kuyruğa girebiliyordu; o zaman
    MANUEL slotu Stage E'yi kilidi ALMADAN çalıştırıyor, AUTO da kendi kilidini
    alıp render'a giriyordu (iki ağır render aynı anda).

    Çözüm: tarama + (gerekirse) kilit alma + talep AYNI koordinasyon kilidi
    altında yapılır; Stage E kuyruğa alınırken de bu kilit tutulur. Böylece
    tarama ile talep arasına yeni bir ağır iş giremez.

    Dönüş: ``(task, kilit_tutuluyor, beklemeli)``.
      * ``beklemeli=True``: kilit başka slotta; görev TALEP EDİLMEDİ.
      * ``kilit_tutuluyor=True``: ağır render kilidi bu slotta.
    """
    kilit = False
    try:
        with AGIR_KOORDINASYON_KILIDI:
            aday, belirsiz = _manuel_slotunun_sonraki_gorevi(scheduler)
            agir = belirsiz or (
                aday is not None and str(aday.get("stage") or "").upper() == "E"
            )
            if agir:
                if not _agir_render_kilidi_al():
                    return None, False, True
                kilit = True
            task = scheduler.claim_next(worker_id, require_mode="MANUEL")
    except BaseException:
        if kilit:
            _agir_render_kilidini_birak()
        raise
    if kilit and task is not None and str(task.get("stage") or "").upper() != "E":
        # Sıradaki iş bu arada hafif çıktı: kilit gereksiz yere TUTULMAZ.
        _agir_render_kilidini_birak()
        kilit = False
    return task, kilit, False


def _agir_render_kilidini_kesinlestir(scheduler, task, worker_id):
    """Sahiplenilen ağır görev için kilidi KESİNLEŞTİRİR (P1-3 emniyet ağı).

    Tarama+talep atomik olduğu için bu yol yalnız iki durumda gerekir:
      * lease süresi dolmuş bir Stage E işi ``claim_next`` içinde yeniden
        kuyruğa dönüp aynı çağrıda sahiplenildiyse,
      * kuyruk başka bir süreç tarafından değiştirildiyse.
    Kilit alınana kadar beklenir; bu sırada lease YENİLENİR (iş kaybolmaz).
    Kilit alınamazsa False döner ve çağıran görevi kayıpsız biçimde kuyruğa
    geri bırakır: ağır render ASLA kilitsiz başlatılmaz.
    """
    bitis = time.monotonic() + AGIR_KILIT_BEKLEME_SECONDS
    son_yenileme = time.monotonic()
    while True:
        if _agir_render_kilidi_al():
            return True
        kalan = bitis - time.monotonic()
        if kalan <= 0:
            return False
        if time.monotonic() - son_yenileme >= SCHEDULER_HEARTBEAT_SECONDS:
            try:
                scheduler.renew(task["task_id"], worker_id, task["lease_token"])
            except Exception as exc:
                log(f"Ağır render kilidi beklenirken lease yenilenemedi: "
                    f"{type(exc).__name__}: {exc}")
                return False
            son_yenileme = time.monotonic()
        # Uyandırma kaybolursa bile döngü en geç 5 s içinde yeniden dener
        # (meşgul bekleme yok, süre sınırı korunur).
        AGIR_RENDER_BOSALDI.clear()
        AGIR_RENDER_BOSALDI.wait(timeout=min(kalan, 5.0))


def isci(mode=None):
    """Tek bir yürütme slotunun döngüsü (P1-3).

    ``mode`` verilirse slot YALNIZCA o modun görevini talep eder:
      * AUTO slotu: tek AUTO talep eden döngüdür → aynı anda en fazla bir AUTO
        üretimi çalışır, kapasite/hız/paralellik düzeni değişmez.
      * MANUEL slotu: HAFİF MANUEL aşamaları (A/B/C) AUTO ile paralel çalışır;
        AUTO kendi rezerve slotundan hemen başlar. AĞIR MANUEL Stage E (video
        render) ile AUTO aynı anda çalışmaz (ölçülen AUTO yavaşlaması nedeniyle,
        bkz. AGIR_RENDER_KILIDI).

    Kilit, görev TALEP EDİLMEDEN ÖNCE alınır ve "sıradaki iş ağır mı" taraması
    ile talep AYNI koordinasyon kilidi altında yapılır; bu yüzden tarama ile
    talep arasına giren bir Stage E işi kilitsiz çalıştırılamaz. Kilit hem süreç
    içinde (threading) hem süreçler arasında (fcntl.flock) geçerlidir.
    ``mode=None`` eski davranışı (tek genel döngü) korur.
    """
    slot = str(mode).strip().upper() if mode else None
    scheduler, payload_store, _base_worker = _scheduler_components()
    worker_id = _slot_worker_id(slot) if slot else _base_worker
    if slot == "AUTO":
        log(f"Kalıcı AUTO worker başladı: {worker_id} "
            f"(ayrılmış AUTO slotu; aynı anda tek AUTO üretimi).")
    elif slot == "MANUEL":
        log(f"Kalıcı MANUEL worker başladı: {worker_id} "
            f"(ayrı slot; nice={MANUEL_NICE_SEC}, RAM eşiği={MANUEL_MIN_BOS_RAM_MB} MB).")
    else:
        log(f"Kalıcı worker başladı: {worker_id} (genel kuyruk döngüsü).")
    while True:
        task = None
        kilit_tutuluyor = False
        STATE["running"] = False
        try:
            if slot == "MANUEL":
                uygun, _neden = _manuel_baslatma_uygun()
                if not uygun:
                    # Yalnızca MANUEL slotu bekler; AUTO kendi slotunda devam eder.
                    if SCHEDULER_WAKE.wait(timeout=MANUEL_KAYNAK_BEKLEME_SECONDS):
                        SCHEDULER_WAKE.clear()
                    continue
            if not AGIR_RENDER_PARALELLIK:
                if slot == "AUTO":
                    # Ağır MANUEL render sürüyorsa AUTO talep etmez: AUTO'nun
                    # render hızı korunur (ölçülen %+45 kaybın önüne geçilir).
                    # Kilit, görev TALEP EDİLMEDEN ÖNCE alınır.
                    if not _agir_render_kilidi_al():
                        _agir_kilidi_bekle()
                        continue
                    kilit_tutuluyor = True
                    task = scheduler.claim_next(worker_id, require_mode=slot)
                elif slot == "MANUEL":
                    # Tarama + kilit + talep atomik (koordinasyon kilidi).
                    task, kilit_tutuluyor, beklemeli = _manuel_slotu_gorev_talep_et(
                        scheduler, worker_id,
                    )
                    if beklemeli:
                        _agir_kilidi_bekle()
                        continue
                else:
                    # Eski genel döngü (mode=None): tarama yapılmaz, kilit yok.
                    task = scheduler.claim_next(worker_id, require_mode=slot)
            else:
                task = scheduler.claim_next(worker_id, require_mode=slot)
            _notify_exhausted_tasks()
            if task is None:
                if kilit_tutuluyor:
                    _agir_render_kilidini_birak()
                    kilit_tutuluyor = False
                _agir_kilidi_bekle()
                continue
            if (not AGIR_RENDER_PARALELLIK and slot == "MANUEL"
                    and not kilit_tutuluyor
                    and str(task.get("stage") or "").upper() == "E"):
                # Emniyet ağı: kilit alınmadan ağır render BAŞLATILMAZ.
                if _agir_render_kilidini_kesinlestir(scheduler, task, worker_id):
                    kilit_tutuluyor = True
                else:
                    log(f"⚠️ Ağır render kilidi {AGIR_KILIT_BEKLEME_SECONDS:.0f} s içinde "
                        f"alınamadı; görev kayıpsız biçimde kuyruğa geri bırakıldı "
                        f"(görev={task.get('task_id')}).")
                    try:
                        scheduler.release(task["task_id"], worker_id, task["lease_token"],
                                          retry=True, error="agir_render_kilidi_bekliyor")
                    except Exception as release_exc:
                        log(f"Ağır görev kuyruğa geri bırakılamadı: "
                            f"{type(release_exc).__name__}: {release_exc}")
                    task = None
                    _agir_kilidi_bekle()
                    continue
            elif (kilit_tutuluyor and slot == "MANUEL"
                    and str(task.get("stage") or "").upper() != "E"):
                # Sıradaki iş hafif çıktı: kilit AUTO'ya bırakılır, MANUEL hafif
                # aşaması AUTO ile paralel çalışır.
                _agir_render_kilidini_birak()
                kilit_tutuluyor = False
            STATE["running"] = True
            _scheduled_task_run(task, scheduler, payload_store, worker_id)
        except LeaseError as exc:
            log(f"Lease artık geçerli değil; eski worker işlem yapmayacak: {exc}")
        except Exception as exc:
            log(f"Kalıcı kuyruk worker hatası: {type(exc).__name__}: {exc}")
            time.sleep(2)
            if task is not None:
                try:
                    scheduler.release(task["task_id"], worker_id, task["lease_token"], retry=False,
                                      error=f"worker_error_{type(exc).__name__}")
                except Exception:
                    pass
        finally:
            if kilit_tutuluyor:
                # Hata, timeout, lease kaybı ve döngü kapanışı: kilit her hâlde
                # bırakılır (süreç ölürse çekirdek flock'u zaten serbest bırakır).
                _agir_render_kilidini_birak()
            STATE["running"] = False


def eski_bekleyenleri_temizle():
    """TTL temizliği: hem bellekteki hem KALICI bekleyen girdileri kapsar."""
    sinir = time.time() - PENDING_TTL_SECONDS
    with PENDING_LOCK:
        for anahtar in [k for k, v in PENDING.items() if v.get("created", 0) < sinir]:
            PENDING.pop(anahtar, None)
    depo = _pending_store()
    if depo is None:
        return
    global _SON_PENDING_TEMIZLIGI
    su_an = time.time()
    # Kalıcı tarama her polling turunda değil, dakikada en fazla bir kez yapılır
    # (ana döngü saniyede bir döner; kayıt sayısı küçük ama gereksiz I/O olmasın).
    if su_an - _SON_PENDING_TEMIZLIGI < PENDING_TEMIZLIK_ARALIGI_SECONDS:
        return
    _SON_PENDING_TEMIZLIGI = su_an
    try:
        suresi_dolan = depo.prune(PENDING_TTL_SECONDS)
    except Exception as exc:
        log(f"Süresi dolmuş kalıcı girdiler temizlenemedi: {type(exc).__name__}: {exc}")
        return
    if suresi_dolan:
        log(f"🧹 Süresi dolmuş {len(suresi_dolan)} bekleyen girdi kaydı silindi.")


def _manual_task_id(chat_id, session_id, stage, action, update_id, identity=""):
    """Deterministic MANUEL task identity for one button/selection.

    ``update_id`` keeps the Telegram message the button belongs to (double taps
    map to the same task), ``identity`` adds the selection the button was
    produced for, so a *new* selection on the same message never reuses an
    already finished task id.
    """
    suffix = f"_{identity}" if str(identity or "").strip() else ""
    return f"tg_man_{chat_id}_{session_id or 'new'}_{stage}_{action}_{update_id}{suffix}"


def _enqueue_manual_task(chat_id, session_id, stage, action, *, note="", source_payload=None,
                         update_id=None, identity=""):
    scheduler, payload_store, _worker_id = _scheduler_components()
    update_id = str(update_id or int(time.time() * 1000))
    task_id = _manual_task_id(chat_id, session_id, stage, action, update_id, identity)
    payload = dict(source_payload or {})
    payload.update({
        "type": payload.get("type") or "text",
        "text": payload.get("text") or str(note or "controlled-stage"),
        "chat_id": chat_id, "update_id": update_id,
        "tone": payload.get("tone") or "dengeli",
        "mode": "MANUEL", "stage": stage, "action": action,
        "session_id": session_id or "",
        "note": str(note or payload.get("note") or ""),
    })
    if str(stage).upper() == "E" and session_id:
        payload["delivery_task_id"] = f"controlled_{session_id}_E"
    payload_store.put(task_id, payload)
    # P1-3: MANUEL görevi kuyruğa alınırken koordinasyon kilidi tutulur. MANUEL
    # slotu "sıradaki iş ağır mı" kararını (ve ağır render kilidini) aynı kilit
    # altında verdiği için, tarama ile görev sahiplenme arasına yeni bir Stage E
    # işi giremez; ağır iş asla kilitsiz başlamaz.
    with AGIR_KOORDINASYON_KILIDI:
        scheduler.enqueue(
            task_id=task_id, session_id=session_id or f"tg_{update_id}",
            chat_id=chat_id, mode="MANUEL", stage=stage,
        )
    SCHEDULER_WAKE.set()
    return task_id


# Stage actions that replace a stage's package carry a durable revision request
# for that stage: an old approval button must never skip a correction the user
# already sent for redaction. PR #55 (C-2) extends the PR #54 script marker to
# the story/threads/cover gates, which share the same reachable race (the
# correction task stays queued while the previous review message and its
# approval button remain live in the same waiting status).
_STAGE_ACTION_REVISION_STAGE = {
    "script_ai": "script", "script_manual": "script",
    "story_ai": "story", "story_manual": "story",
    "threads_ai": "threads", "threads_manual": "threads",
    "caption_manual": "caption", "cover_ai": "cover",
    "cov_title_manual": "cover", "cover_title_manual": "cover",
}

# Approval/selection buttons that must not overtake a queued correction of
# their stage (C-2). The marker check runs before any approval is recorded;
# a finished correction's stale marker is cleared by ``_stage_revision_state``
# so the current package can then be approved normally.
_REVISION_GATED_CALLBACKS = {
    "story_ok": ("story", "Hikâye"),
    "script_ok": ("script", "Senaryo"),
    "threads_ok": ("threads", "Threads"),
    "thr_pick": ("threads", "Threads"),
    "threads_skip": ("threads", "Threads"),
    "threads_ai": ("threads", "Threads"),
    "caption_manual": ("caption", "Caption"),
    "threads_manual": ("threads", "Threads"),
    "cover_ai": ("cover", "Kapak"),
    "cov_title_manual": ("cover", "Kapak"),
    "cov_ok": ("cover", "Kapak"),
    "cov_skip": ("cover", "Kapak"),
    "cov_pick": ("cover", "Kapak"),
}

_REVISION_GATED_EXTRA_STAGES = {
    "threads_ok": ("caption",),
    "thr_pick": ("caption",),
    "threads_skip": ("caption",),
    "threads_ai": ("caption",),
    "threads_manual": ("caption",),
    "caption_manual": ("threads",),
    "cover_ai": ("caption", "threads"),
    "cov_title_manual": ("caption", "threads"),
    "cov_ok": ("caption", "threads"),
    "cov_skip": ("caption", "threads"),
    "cov_pick": ("caption", "threads"),
}


def _pending_revision_entry(manifest, stage):
    pending = (manifest.get("metadata") or {}).get("pending_revisions")
    if not isinstance(pending, dict):
        return None
    entry = pending.get(str(stage))
    return entry if isinstance(entry, dict) and entry else None


def _stage_revision_state(store, session_id, manifest, stage):
    """Return ``(in_flight, manifest)`` for the durable revision request.

    A request whose task already ended (worker crash, model error, exhausted
    retries) never produced a replacement package, so it is not in flight: the
    record is dropped and the previous approval gate reopens instead of leaving
    the session stuck. Anything that cannot be proven finished fails closed.
    The returned manifest is refreshed whenever the record was dropped, so the
    caller never continues on a stale revision.
    """
    entry = _pending_revision_entry(manifest, stage)
    if not entry:
        return False, manifest
    task_id = str(entry.get("task_id") or "")
    if not task_id:
        return True, manifest
    try:
        scheduler, _payload_store, _worker_id = _scheduler_components()
        task = scheduler.get(task_id)
    except TaskNotFound:
        task = None
    except Exception as exc:
        log(f"Bekleyen düzeltme görevi durumu okunamadı: {type(exc).__name__}: {exc}")
        return True, manifest
    if isinstance(task, dict) and str(task.get("state") or "") in {"queued", "running"}:
        return True, manifest
    try:
        current = store.read(session_id)
        cleared = store.clear_pending_revision(
            session_id, current["revision"], stage, task_id=task_id,
        )
    except Exception as exc:
        log(f"Bekleyen düzeltme kaydı temizlenemedi: {type(exc).__name__}: {exc}")
        return True, manifest
    # The marker may have been replaced by a newer task after the scheduler
    # status read. Keep the approval gate closed in that case.
    return bool(_pending_revision_entry(cleared, stage)), cleared


def _controlled_store():
    from core.session_manifest import SessionManifestStore
    return SessionManifestStore()


def _expire_stale_controlled_sessions(log_fn=None):
    """Expire only idle MANUEL sessions; never race queued/running scheduler work."""
    log_fn = log_fn if callable(log_fn) else log
    try:
        scheduler, _payload_store, _worker_id = _scheduler_components()
        preserve = set()
        for state in ("queued", "running"):
            for task in scheduler.tasks_with_state(state):
                if str(task.get("mode") or "").upper() != "MANUEL":
                    continue
                session_id = str(task.get("session_id") or "").strip()
                if session_id:
                    preserve.add(session_id)
        expired = _controlled_store().expire_stale_sessions(preserve_session_ids=preserve)
        if expired:
            log_fn(f"🧹 Süresi dolan boşta MANUEL oturum temizlendi: {len(expired)}")
        return expired
    except Exception as exc:
        # Cleanup is best-effort and fail-closed: an unreadable scheduler must
        # never cause a potentially active session to be expired.
        log_fn(f"MANUEL oturum TTL temizliği atlandı: {type(exc).__name__}")
        return []


def _has_active_manual_task_for_cancel(scheduler, chat_id, session_id) -> bool:
    """True when this chat has a queued/running MANUEL task (P1-1).

    The first MANUEL stage-A task is enqueued with scheduler session id
    ``tg_<update_id>`` while the worker's manifest uses a UUID session id,
    so a session-id check alone misses that running task and could cancel
    a live session. The chat-wide MANUEL check is therefore authoritative
    when available; the session check is kept as an additional guard.
    Schedulers without the chat query (test doubles) fall back to
    ``tasks_with_state`` and finally to the session check.
    """
    chat_check = getattr(scheduler, "has_active_manual_chat_tasks", None)
    if callable(chat_check):
        if chat_check(str(chat_id)):
            return True
        session_check = getattr(scheduler, "has_active_manual_session_tasks", None)
        return bool(session_check(session_id)) if callable(session_check) else False
    tasks_with_state = getattr(scheduler, "tasks_with_state", None)
    if callable(tasks_with_state):
        # Queued snapshot first: a task claimed between the two reads is
        # then still seen in the queued list.
        for state in ("queued", "running"):
            if any(
                task.get("mode") == "MANUEL"
                and str(task.get("chat_id") or "") == str(chat_id)
                for task in tasks_with_state(state)
            ):
                return True
        return False
    return bool(scheduler.has_active_manual_session_tasks(session_id))


def _controlled_cancel(chat_id):
    """Cancel a waiting MANUEL session, or request explicit resolution if delivery is ambiguous."""
    store = _controlled_store()
    manifest = store.active_session(chat_id)
    if not manifest or (manifest.get("metadata") or {}).get("controlled_pipeline") is not True:
        send(chat_id, "Açık bir kontrollü MANUEL oturum bulunamadı.")
        return
    session_id = manifest["session_id"]
    status = manifest.get("status")
    if status == "TESLIM_BELIRSIZ":
        keyboard = {"inline_keyboard": [[
            {"text": "Teslim edildiğini doğruladım", "callback_data": f"ctl:resolve_delivered:{session_id}"},
        ], [
            {"text": "Teslim edilmediğini doğruladım", "callback_data": f"ctl:resolve_not_delivered:{session_id}"},
        ]]}
        send(
            chat_id,
            "⚠️ Telegram teslimatının sonucu belirsiz. Önce sohbeti kontrol et. "
            "Yalnız gerçekten doğruladığın sonucu seç; seçim oturumu kapatacak.",
            reply_markup=keyboard,
        )
        return
    # F1: worker kesintileriyle sahipsiz kalan ``*_CALISIYOR`` oturumu önce
    # kurtarılabilir duruma alınır; böylece iptal de (ve resume da) doğru
    # oturum üzerinden çalışır. Oturumun gerçekten kuyrukta/çalışan görevi
    # varsa kurtarma yapılmaz ve aşağıdaki ret mesajı aynen geçerlidir.
    # P1-1: ilk Stage A görevi manifest UUID'siyle değil tg_<update_id>
    # kimliğiyle kayıtlıdır; sahipsiz kararı bu yüzden aynı sohbetin aktif
    # MANUEL görevleriyle verilir, yalnız session_id ile değil.
    if status in {"A_CALISIYOR", "B_CALISIYOR", "C_CALISIYOR", "E_CALISIYOR"}:
        try:
            scheduler, _payload_store, _worker_id = _scheduler_components()
            if not _has_active_manual_task_for_cancel(scheduler, chat_id, session_id):
                manifest = store.transition(
                    session_id, manifest["revision"], "HATA_KURTARILABILIR",
                    error="Worker kesintisi sonrası kalan oturum kurtarılabilir duruma alındı.",
                )
                status = str(manifest.get("status") or "")
        except Exception as exc:
            log(f"Askıda kalan MANUEL oturum kurtarılamadı: {type(exc).__name__}: {exc}")
    # *_KUYRUKTA = aşama kuyruğa alındı, henüz başlamadı (bkz.
    # ``IPTAL_EDILEBILIR_DURUMLAR``). Bu durumda dosya üretilmediği için iptal
    # güvenlidir; oturumun kuyrukta/çalışan görevi varsa aşağıdaki scheduler
    # kontrolü iptali yine reddeder. Bu yol, kapasite engeliyle görevi
    # bırakılmış bir MANUEL oturumun kilitli kalmaması için gereklidir.
    if status not in IPTAL_EDILEBILIR_DURUMLAR:
        send(
            chat_id,
            "⚠️ Bu aşama şu anda çalışıyor ya da teslimata hazırlanıyor. "
            "Çift işlem/yarım dosya riskini önlemek için şu anda iptal etmedim; "
            "aşama tamamlanınca /kontrollu_iptal komutunu tekrar kullan.",
        )
        return
    try:
        scheduler, _payload_store, _worker_id = _scheduler_components()
        if _has_active_manual_task_for_cancel(scheduler, chat_id, session_id):
            send(
                chat_id,
                "⚠️ Bu MANUEL oturum için kuyrukta veya çalışan bir işlem var. "
                "Dosyaları korumak için iptali erteledim; işlem tamamlanınca /kontrollu_iptal komutunu tekrar kullan.",
            )
            return
        store.transition(
            session_id, manifest["revision"], "IPTAL",
            error="Kullanıcı kontrollü MANUEL oturumu iptal etti.",
        )
    except Exception as exc:
        send(
            chat_id,
            "⚠️ Oturum şu anda güvenle iptal edilemiyor. "
            f"Aşama tamamlandıktan sonra tekrar dene. ({str(exc)[:160]})",
        )
        return
    send(chat_id, "🛑 Kontrollü MANUEL oturum iptal edildi. Yeni bir iş başlatabilirsin.")


# Which session status each controlled button is allowed to act in. A callback
# for any other status belongs to a stale message and is rejected before it can
# touch the session or enqueue work.
_CALLBACK_STATUSES = {
    "story_ok": {"HIKAYE_BEKLIYOR"},
    "story_ai": {"HIKAYE_BEKLIYOR"},
    "story_manual": {"HIKAYE_BEKLIYOR"},
    "script_ok": {"METIN_ONAYI_BEKLIYOR"},
    "script_ai": {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"},
    "script_manual": {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"},
    "threads_ok": {"THREADS_BEKLIYOR"},
    "threads_ai": {"THREADS_BEKLIYOR"},
    "threads_manual": {"THREADS_BEKLIYOR"},
    "caption_manual": {"THREADS_BEKLIYOR"},
    "threads_skip": {"THREADS_BEKLIYOR"},
    "thr_pick": {"THREADS_BEKLIYOR"},
    "cov_ok": {"KAPAK_BEKLIYOR"},
    "cov_pick": {"KAPAK_BEKLIYOR"},
    "cov_titles": {"KAPAK_BEKLIYOR"},
    "cov_review": {"KAPAK_BEKLIYOR"},
    "cover_ai": {"KAPAK_BEKLIYOR"},
    "cov_title_manual": {"KAPAK_BEKLIYOR"},
    "cov_skip": {"KAPAK_BEKLIYOR"},
    "resolve_delivered": {"TESLIM_BELIRSIZ"},
    "resolve_not_delivered": {"TESLIM_BELIRSIZ"},
}

# Tokenless buttons carry no content hash, so the selection they were produced
# for is part of their task identity instead: a replayed old button can then
# never be mistaken for (or silently reuse) the task of a newer selection on
# the same Telegram message. Approval buttons are already bound by their
# artifact token and keep their existing task identity.
_CALLBACK_SELECTION_BOUND = frozenset({
    "story_ai", "story_manual", "script_ai", "script_manual",
    "cover_ai", "cov_title_manual", "threads_ai", "caption_manual", "threads_manual", "cov_titles", "cov_review",
})

_CALLBACK_SELECTION_ARTIFACTS = {
    "story_ai": ("story",), "story_manual": ("story",),
    "script_ai": ("script_checkpoint", "text"),
    "script_manual": ("script_checkpoint", "text"),
    "threads_ai": ("threads_state",),
    "caption_manual": ("caption_state",), "threads_manual": ("threads_state",),
    "cover_ai": ("cover",), "cov_title_manual": ("cover",),
    "cov_titles": ("cover",), "cov_review": ("cover",),
}


def _callback_selection_identity(manifest, action) -> str:
    """Short, stable digest of the state the pressed button belongs to."""
    action = str(action or "")
    if action not in _CALLBACK_SELECTION_BOUND:
        return ""
    artifacts = manifest.get("artifacts") or {}
    material = [str(manifest.get("status") or "")]
    for name in _CALLBACK_SELECTION_ARTIFACTS.get(action, ()):
        record = artifacts.get(name) or {}
        material.append(str(record.get("sha256") or ""))
    return hashlib.sha256("|".join(material).encode("utf-8")).hexdigest()[:12]


def _require_callback_stage(action, manifest) -> None:
    """Reject a callback whose message belongs to another stage/selection."""
    allowed = _CALLBACK_STATUSES.get(str(action or ""))
    if allowed is None:
        return
    status = str(manifest.get("status") or "")
    if status not in allowed:
        raise ValueError(
            "Bu düğme artık geçerli aşamaya ait değil; güncel mesajdaki düğmeleri kullan."
        )


def _session_is_current_for_chat(store, chat_id, session_id) -> bool:
    """True only for the chat's active controlled session.

    A callback carries the session id, so a message from an earlier session
    (finished, cancelled or replaced) must not act on this chat's current task.
    Stores without the active-session index (test doubles) keep working.
    """
    lookup = getattr(store, "active_session", None)
    if not callable(lookup):
        return True
    try:
        active = lookup(chat_id)
    except Exception as exc:
        log(f"Etkin oturum doğrulanamadı: {type(exc).__name__}: {exc}")
        return False
    if not isinstance(active, dict):
        return False
    return str(active.get("session_id") or "") == str(session_id)


def _controlled_callback(callback):
    from core.controlled_pipeline import ControlledPipeline

    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    message_id = (callback.get("message") or {}).get("message_id")
    cb_id = callback.get("id")
    parts = str(callback.get("data") or "").split(":")
    if not chat_id or len(parts) not in {3, 4, 5} or parts[0] != "ctl" or not chat_allowed(chat_id):
        api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Geçersiz seçim."})
        return
    action, session_id = parts[1], parts[2]
    store = _controlled_store()
    try:
        manifest = store.read(session_id)
        if manifest.get("chat_id") != str(chat_id) or (manifest.get("metadata") or {}).get("controlled_pipeline") is not True:
            raise ValueError("Oturum doğrulanamadı.")
        chat = (callback.get("message") or {}).get("chat") or {}
        if not _telegram_user_matches_owner(
            (callback.get("from") or {}).get("id"), chat_id, chat.get("type"),
            (manifest.get("metadata") or {}).get("owner_user_id"),
        ):
            raise ValueError("Bu MANUEL oturumu yalnızca başlatan kullanıcı yönetebilir.")
        if not _session_is_current_for_chat(store, chat_id, session_id):
            # The message belongs to an earlier session of this chat: never let
            # it act on the current task/queue.
            raise ValueError("Bu oturum artık bu sohbetin etkin oturumu değil; güncel düğmeleri kullan.")
        if action == "cover_ok":
            # Legacy pre-PR49 direct-approval button (``ctl:cover_ok:...``).
            # It must never grant an approval or queue a render: the chat
            # was verified above, and the user gets the current
            # state-aware recovery keyboard for this exact session instead
            # (current ``cov_ok`` only when the preview was delivered and
            # recorded, ``cov_review`` resend, or ``cover_ai``). Editing the
            # original message in place keeps double-clicks from stacking
            # duplicate messages or tasks.
            keyboard = _cover_recovery_keyboard(store, manifest)
            text = "⌛ Bu eski kapak onay düğmesi artık geçerli değil; hiçbir onay verilmedi. Güncel kapak durumuna göre aşağıdaki düğmeleri kullan."
            if message_id:
                edit(chat_id, message_id, text, keyboard=keyboard)
            else:
                send(chat_id, text, reply_markup=keyboard)
            try:
                api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Eski düğme geçersiz; güncel seçenekleri kullan."})
            except Exception:
                pass
            return
        flow = ControlledPipeline(store)
        approval_artifacts = {"story_ok": "story", "script_ok": "script_checkpoint",
                              "cov_ok": "cover", "cov_pick": "cover",
                              "threads_ok": "threads_state",
                              "thr_pick": "threads_state"}
        expected_artifact = approval_artifacts.get(action)
        if expected_artifact:
            record = (manifest.get("artifacts") or {}).get(expected_artifact) or {}
            expected_token = str(record.get("sha256") or "")[:16]
            supplied_token = parts[3] if len(parts) >= 4 else ""
            expected_parts = 5 if action in {"thr_pick", "cov_pick"} else 4
            if len(parts) != expected_parts or len(expected_token) != 16 or supplied_token != expected_token:
                raise ValueError("Bu onay düğmesi eski veya içeriği değişmiş. Güncel mesajdaki onay düğmesini kullan.")
        elif len(parts) != 3:
            raise ValueError("Geçersiz kontrollü işlem düğmesi.")
        # Identity is bound to the current stage/selection, not only to the
        # session: a button from an older message of this session is rejected
        # before it can change state or enqueue a task.
        _require_callback_stage(action, manifest)
        gated = _REVISION_GATED_CALLBACKS.get(action)
        if gated:
            stage_key, stage_label = gated
            in_flight, manifest = _stage_revision_state(store, session_id, manifest, stage_key)
            if in_flight:
                raise ValueError(
                    f"{stage_label} için yeni bir düzeltme işi kuyrukta veya çalışıyor; "
                    "bu eski onay geçersiz. Yeni paket geldiğinde güncel düğmeyle onayla."
                )
            for extra_stage in _REVISION_GATED_EXTRA_STAGES.get(action, ()):
                in_flight, manifest = _stage_revision_state(
                    store, session_id, manifest, extra_stage,
                )
                if in_flight:
                    raise ValueError(
                        "Sosyal/kapak paketinin başka bir parçası için düzeltme işi "
                        "kuyrukta veya çalışıyor; güncel paket gelince tekrar dene."
                    )
        selection_identity = _callback_selection_identity(manifest, action)
        if action in {"story_ai", "story_manual", "script_ai", "script_manual", "cover_ai", "cov_title_manual", "threads_ai", "caption_manual", "threads_manual"}:
            waiting = {
                "story_ai": "story_feedback", "story_manual": "story_manual",
                "script_ai": "script_feedback", "script_manual": "script_manual",
                "cover_ai": "cover_feedback", "threads_ai": "threads_feedback",
                "cov_title_manual": "cover_title_manual",
                "caption_manual": "caption_manual", "threads_manual": "threads_manual",
            }[action]
            store.set_interaction_state(session_id, manifest["revision"], waiting)
            prompts = {
                "story_ai": "Hikâyeyi nasıl yeniden değerlendireyim? Bu mesaja yanıt vererek notunu gönder.",
                "story_manual": "Kullanmak istediğin hikâye konusunu/açısını bu mesaja yanıt vererek gönder.",
                "script_ai": "Senaryoda neyi değiştireyim? Bu mesaja yanıt ver. Örn. fiyatı düzelt, daha vurucu yap, teknik bilgileri ve DUO doğallığını koru.",
                "script_manual": "Tam seslendirme metnini bu mesaja yanıt vererek gönder. DUO için KADIN/ERKEK etiketlerini açıkça kullan.",
                "cover_ai": "Kapak için istediğin değişiklikleri bu mesaja yanıt vererek not olarak gönder.",
                "cov_title_manual": "Kullanmak istediğin kapak başlığını gönder. Üst ve alt başlık için iki satır veya 'Üst | Alt' biçimini kullanabilirsin.",
                "threads_ai": "Threads metninde neyi değiştireyim? Bu mesaja yanıt vererek notunu gönder. Seslendirme ve video yeniden üretilmeyecek.",
                "caption_manual": "Kullanmak istediğin Reels caption metnini bu mesaja yanıt vererek gönder. Hashtagleri de aynı mesaja ekleyebilirsin.",
                "threads_manual": "Kullanmak istediğin Threads metnini bu mesaja yanıt vererek gönder.",
            }
            prompt = send(chat_id, prompts[action])
            prompt_message_id = prompt.get("message_id") if isinstance(prompt, dict) else None
            current = store.read(session_id)
            if prompt_message_id:
                store.set_interaction_state(
                    session_id, current["revision"], waiting,
                    prompt_message_id=prompt_message_id,
                )
            elif (current.get("metadata") or {}).get("awaiting_input") == waiting:
                # Do not leave a live input slot when Telegram did not confirm
                # that the user actually received the prompt.
                store.set_interaction_state(session_id, current["revision"], None)
        elif action == "story_ok":
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            flow.approve_story(session_id, manifest["revision"])
            try:
                _enqueue_manual_task(
                    chat_id, session_id, "B", "script_generate",
                    update_id=callback.get("message", {}).get("message_id"),
                    identity=selection_identity,
                )
            except Exception:
                current = store.read(session_id)
                if current.get("status") == "B_KUYRUKTA":
                    store.transition(session_id, current["revision"], "HIKAYE_BEKLIYOR")
                raise
            edit(chat_id, message_id, "✅ Hikâye onaylandı. Senaryo hazırlanıyor...")
        elif action == "script_ok":
            text_hash = (manifest.get("artifacts") or {}).get("text", {}).get("sha256")
            if not text_hash:
                raise ValueError("Onaylanacak seslendirme metni bulunamadı.")
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            flow.approve_script(session_id, manifest["revision"], text_hash)
            try:
                _enqueue_manual_task(
                    chat_id, session_id, "C", "audio_qa_cover",
                    update_id=callback.get("message", {}).get("message_id"),
                    identity=selection_identity,
                )
            except Exception:
                current = store.read(session_id)
                if current.get("status") == "C_KUYRUKTA":
                    store.transition(session_id, current["revision"], "METIN_ONAYI_BEKLIYOR")
                raise
            edit(chat_id, message_id, "✅ Seslendirme metni onaylandı. Seslendirme ve QA başlıyor...")
        elif action == "cov_skip":
            flow.skip_quarantined_cover(session_id)
            try:
                _enqueue_manual_task(
                    chat_id, session_id, "E", "render_delivery",
                    update_id=message_id, identity=selection_identity,
                )
            except Exception:
                current = store.read(session_id)
                if current.get("status") == "E_KUYRUKTA":
                    store.transition(session_id, current["revision"], "KAPAK_BEKLIYOR")
                raise
            edit(chat_id, message_id, "⏭️ Kapak QA karantinasında bırakıldı. Kapaksız video render ve teslimat kuyruğa alındı.")
        elif action == "cov_ok":
            cover_hash = (manifest.get("artifacts") or {}).get("cover", {}).get("sha256")
            if not cover_hash:
                raise ValueError("Onaylanacak kapak görseli bulunamadı.")
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            # Core re-verifies the delivered-preview record and this exact
            # cover hash; a superseded preview's button is rejected there.
            flow.approve_cover_visual(session_id, manifest["revision"], cover_hash)
            _enqueue_manual_task(
                chat_id, session_id, "C", "cover_titles",
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "✅ Kapak görseli onaylandı. Başlık seçenekleri hazırlanıyor...")
        elif action == "cov_titles":
            _enqueue_manual_task(
                chat_id, session_id, "C", "cover_titles",
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "🏷️ Başlık seçenekleri gönderiliyor...")
        elif action == "cov_review":
            _enqueue_manual_task(
                chat_id, session_id, "C", "cover_review",
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "🖼️ Kapak önizlemesi yeniden gönderiliyor...")
        elif action == "cov_pick":
            try:
                pick_index = int(parts[4])
            except (TypeError, ValueError) as exc:
                raise ValueError("Geçersiz kapak başlığı seçimi.") from exc
            if not 0 <= pick_index <= 9:
                raise ValueError("Geçersiz kapak başlığı seçimi.")
            cover_hash = (manifest.get("artifacts") or {}).get("cover", {}).get("sha256")
            if not cover_hash:
                raise ValueError("Seçilecek kapak başlığı bulunamadı.")
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            # Approving the title already on the approved preview is a
            # core-only finalization the bot can complete synchronously
            # (and then queue render); switching titles needs the worker's
            # QA re-run and a fresh preview, so it stays a stage-C task.
            package = flow.cover_review_package(session_id)
            if package.get("selected_index") == pick_index:
                flow.approve_cover(session_id, manifest["revision"], cover_hash)
                try:
                    _enqueue_manual_task(
                        chat_id, session_id, "E", "render_delivery",
                        update_id=callback.get("message", {}).get("message_id"),
                        identity=selection_identity,
                    )
                except Exception:
                    current = store.read(session_id)
                    if current.get("status") == "E_KUYRUKTA":
                        store.transition(session_id, current["revision"], "KAPAK_BEKLIYOR")
                    raise
                edit(chat_id, message_id, "✅ Kapak görseli ve başlık onaylandı. Render ve teslimat kuyruğa alındı...")
            else:
                _enqueue_manual_task(
                    chat_id, session_id, "C", "cover_pick", note=str(pick_index),
                    source_payload={"cover_hash": cover_hash},
                    update_id=callback.get("message", {}).get("message_id"),
                    identity=selection_identity,
                )
                edit(chat_id, message_id, "🏷️ Seçtiğin başlık doğrulanıyor...")
        elif action == "threads_skip":
            _enqueue_manual_task(
                chat_id, session_id, "C", "threads_skip",
                update_id=message_id, identity=selection_identity,
            )
            edit(chat_id, message_id, "⏭️ Threads karantinada bırakılıyor; güvenli video/kapak aşamasına geçiliyor...")
        elif action == "threads_ok":
            threads_hash = (manifest.get("artifacts") or {}).get("threads_state", {}).get("sha256")
            if not threads_hash:
                raise ValueError("Onaylanacak Threads metni bulunamadı.")
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            # Core re-verifies the supplied hash against the current
            # threads_state artifact and its QA package; a superseded
            # generation's button is rejected there as well.
            flow.approve_threads(session_id, manifest["revision"], threads_hash)
            _enqueue_manual_task(
                chat_id, session_id, "C", "cover_prepare",
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "✅ Threads onaylandı. Kapak hazırlanıyor...")
        elif action == "thr_pick":
            try:
                pick_index = int(parts[4])
            except (TypeError, ValueError) as exc:
                raise ValueError("Geçersiz Threads alternatifi.") from exc
            if not 0 <= pick_index <= 9:
                raise ValueError("Geçersiz Threads alternatifi.")
            if (manifest.get("metadata") or {}).get("awaiting_input"):
                manifest = store.set_interaction_state(session_id, manifest["revision"], None)
            _enqueue_manual_task(
                chat_id, session_id, "C", "threads_pick", note=str(pick_index),
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "🧵 Seçtiğin Threads alternatifi QA ile doğrulanıyor...")
        elif action == "resolve_delivered":
            store.resolve_ambiguous_delivery(
                session_id, manifest["revision"], delivered=True,
            )
            edit(chat_id, message_id, "✅ Teslimatın gerçekleştiği operatör tarafından doğrulandı; oturum kapatıldı.")
        elif action == "resolve_not_delivered":
            store.resolve_ambiguous_delivery(
                session_id, manifest["revision"], delivered=False,
            )
            edit(chat_id, message_id, "🛑 Teslimatın gerçekleşmediği operatör tarafından doğrulandı; oturum kapatıldı. Yeni video gönderebilirsin.")
        elif action == "resume":
            # Aynı oturum için bekleyen/çalışan iş varken eski bir düğme ikinci
            # (çift) üretim açmasın.
            if _scheduler_components()[0].has_active_manual_session_tasks(session_id):
                raise ValueError("Bu oturumda zaten bekleyen veya çalışan bir işlem var; bitmesini bekle.")
            if manifest.get("status") == "HATA_KURTARILABILIR":
                resumed = flow.resume(session_id, manifest["revision"])
            else:
                resumed = manifest
            resume_stage = {
                "A_KUYRUKTA": ("A", "run"), "A_CALISIYOR": ("A", "run"),
                "B_CALISIYOR": ("B", "script_generate"),
                "C_CALISIYOR": ("C", "audio_qa_cover"), "E_CALISIYOR": ("E", "render_delivery"),
                "B_KUYRUKTA": ("B", "script_generate"), "C_KUYRUKTA": ("C", "audio_qa_cover"),
                "E_KUYRUKTA": ("E", "render_delivery"),
                "KAPAK_BEKLIYOR": ("C", "cover_review"),
            }.get(resumed.get("status"))
            if resume_stage == ("A", "run") and not (manifest.get("source_video") or {}).get("sha256"):
                # A aşaması yalnızca gerçekten var olan, doğrulanmış kaynak videosu
                # olan bir oturumda devam edebilir; olmayan oturuma sahte resume yok.
                raise ValueError("Oturumun doğrulanmış kaynak videosu yok; A aşaması yeniden başlatılamaz.")
            if resume_stage is None and resumed.get("status") == "THREADS_BEKLIYOR":
                # Approved but cover not yet prepared -> prepare it; otherwise
                # resend the durable review without regenerating anything.
                try:
                    resume_stage = (
                        ("C", "cover_prepare") if flow._has_valid_threads_approval(resumed)
                        else ("C", "threads_review")
                    )
                except Exception:
                    resume_stage = ("C", "threads_review")
            if resume_stage is None:
                raise ValueError("Oturumun güvenli devam aşaması bulunamadı.")
            _enqueue_manual_task(
                chat_id, session_id, resume_stage[0], resume_stage[1],
                update_id=callback.get("message", {}).get("message_id"),
                identity=selection_identity,
            )
            edit(chat_id, message_id, "♻️ Kontrollü oturum güvenli kaldığı aşamadan devam ediyor...")
        else:
            raise ValueError("Bilinmeyen kontrollü işlem.")
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "İşlem alındı."})
        except Exception:
            pass
    except Exception as exc:
        log(f"Kontrollü callback hatası: {type(exc).__name__}: {exc}")
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": str(exc)[:180], "show_alert": True})
        except Exception:
            pass


def _controlled_text_input(chat_id, message):
    """Consume a text reply only when a controlled stage explicitly awaits it."""
    text = str(message.get("text") or "").strip()
    if not text:
        return False
    store = _controlled_store()
    manifest = store.active_session(chat_id)
    if not manifest or (manifest.get("metadata") or {}).get("controlled_pipeline") is not True:
        return False
    metadata = manifest.get("metadata") or {}
    chat_type = (message.get("chat") or {}).get("type")
    if not _telegram_user_matches_owner(
        (message.get("from") or {}).get("id"), chat_id, chat_type,
        metadata.get("owner_user_id"),
    ):
        return False
    action = metadata.get("awaiting_input")
    if not action:
        # No MANUEL prompt is awaiting a reply: leave ordinary text/link input
        # to the existing AUTO intake path instead of consuming it here.
        return False
    reply = message.get("reply_to_message") or {}
    expected_prompt_id = metadata.get("awaiting_input_message_id")
    if (
        not expected_prompt_id
        or str(reply.get("message_id") or "") != str(expected_prompt_id)
        or (reply.get("from") or {}).get("is_bot") is not True
    ):
        # A live MANUEL input slot must never swallow unrelated user messages.
        return False
    stage_action = {
        "story_feedback": ("A", "story_ai", {"HIKAYE_BEKLIYOR"}),
        "story_manual": ("A", "story_manual", {"HIKAYE_BEKLIYOR"}),
        "script_feedback": ("B", "script_ai", {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}),
        "script_manual": ("B", "script_manual", {"METIN_ONAYI_BEKLIYOR", "QA_KALDI"}),
        "cover_feedback": ("C", "cover_ai", {"KAPAK_BEKLIYOR"}),
        "cover_title_manual": ("C", "cover_title_manual", {"KAPAK_BEKLIYOR"}),
        "threads_feedback": ("C", "threads_ai", {"THREADS_BEKLIYOR"}),
        "caption_manual": ("C", "caption_manual", {"THREADS_BEKLIYOR"}),
        "threads_manual": ("C", "threads_manual", {"THREADS_BEKLIYOR"}),
    }.get(action)
    if stage_action is None:
        return False
    if manifest.get("status") not in stage_action[2]:
        send(chat_id, "⚠️ Bu yanıt artık geçerli aşamada beklenmiyor. İlgili aşama düğmesini yeniden kullan.")
        return True
    session_id = manifest["session_id"]
    cleared = False
    enqueued = False
    pending_stage = _STAGE_ACTION_REVISION_STAGE.get(stage_action[1])
    revision_task_id = ""
    try:
        # Clear before enqueue so the worker cannot race a manifest revision
        # update while its stage is starting. Restore the prompt if enqueue fails.
        updated = store.set_interaction_state(session_id, manifest["revision"], None)
        cleared = True
        update_id = str(message.get("message_id") or int(time.time() * 1000))
        if pending_stage:
            # Record the request BEFORE enqueue: from this point the previous
            # approval of this stage is stale (a newer revision is on its way),
            # and the record is dropped again when the replacement commits.
            revision_task_id = _manual_task_id(
                chat_id, session_id, stage_action[0], stage_action[1], update_id,
            )
            store.request_stage_revision(
                session_id, updated["revision"], pending_stage,
                task_id=revision_task_id,
                kind=stage_action[1],
            )
        _enqueue_manual_task(
            chat_id, session_id, stage_action[0], stage_action[1],
            note=text, update_id=update_id,
        )
        enqueued = True
        if stage_action[1] in {"caption_manual", "threads_manual"}:
            send(chat_id, "📝 Manuel sosyal metnin alındı. QA kontrolünden geçiriliyor; TTS ve video yeniden üretilmeyecek.")
        else:
            send(chat_id, "📝 Notun alındı. Aynı model sırası ve kalite kapılarıyla yeniden hazırlanıyor...")
        return True
    except Exception as exc:
        if cleared and pending_stage and not enqueued:
            # Nothing was queued, so no correction is in flight: never block a
            # still-valid approval behind a request that does not exist.
            try:
                current = store.read(session_id)
                store.clear_pending_revision(
                    session_id, current["revision"], pending_stage,
                    task_id=revision_task_id,
                )
            except Exception as clear_exc:
                log(f"Bekleyen düzeltme kaydı temizlenemedi: {type(clear_exc).__name__}: {clear_exc}")
        if cleared:
            try:
                current = store.read(session_id)
                if current.get("status") in stage_action[2] and not (current.get("metadata") or {}).get("awaiting_input"):
                    store.set_interaction_state(
                        current["session_id"], current["revision"], action,
                        prompt_message_id=expected_prompt_id,
                    )
            except Exception as restore_exc:
                log(f"Kontrollü giriş bekleme durumu geri yüklenemedi: {type(restore_exc).__name__}: {restore_exc}")
        log(f"Kontrollü kullanıcı girdisi kuyruğa alınamadı: {type(exc).__name__}: {exc}")
        send(chat_id, "❌ Not güvenli biçimde kuyruğa alınamadı. Bekleme durumu korundu; lütfen tekrar gönder.")
        return True


def mesaj_isle(update):
    message = update.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if not chat_id:
        return
    if not chat_allowed(chat_id):
        send(chat_id, "⛔ Bu bot yalnızca yetkili sohbetlerde çalışır.")
        return
    command_text = str(message.get("text") or "").strip()
    command = command_text.split(maxsplit=1)[0].split("@", 1)[0].lower() if command_text else ""
    if command == "/kontrollu_iptal":
        _controlled_cancel(chat_id)
        return
    if _controlled_text_input(chat_id, message):
        return
    girdi = parse_message(message, update["update_id"])
    if girdi is None:
        if message.get("text") == "/start":
            send(chat_id, "🤖 Reels Asistanı hazır.\n\n🎥 Video gönderirsen düzenleyip final videoyu üretirim.\n📝 Sadece metin gönderirsen ses + açıklama + başlık + Threads üretirim.\n\nVideoyu açıklamayla gönderebilirsin; açıklamadaki marka/model ve talepler tüm aşamalarda öncelikli kullanılır.")
        return
    uid = str(update["update_id"])
    kayit = {
        **girdi, "chat_id": chat_id, "user_id": str((message.get("from") or {}).get("id") or ""),
        "update_id": uid, "created": time.time(),
    }
    with PENDING_LOCK:
        PENDING[uid] = kayit
    # P1-1: girdi, seçim butonu sunulmadan ÖNCE kalıcı olarak yazılır; böylece
    # bot bu andan sonra yeniden başlasa da girdi ve butonu kaybolmaz.
    # Kalıcı yazma BAŞARISIZ olursa seçim butonu GÖSTERİLMEZ: buton, yeniden
    # başlatmada kaybolacak bellekteki bir kayda bağlı olurdu ve kullanıcı
    # seçimini yaptıktan sonra "bu girdi artık yok" cevabı alırdı. Bu yüzden
    # girdi bellekte kontrollü biçimde geri alınır ve kullanıcıdan tekrar
    # göndermesi istenir (kalıcılık garantisi olmadan kabul edilmez).
    if not _pending_kaydet(uid, kayit):
        with PENDING_LOCK:
            PENDING.pop(uid, None)
        send(
            chat_id,
            "❌ Girdin güvenli biçimde saklanamadı (depolama hatası). Seçim "
            "butonu bu yüzden gösterilmedi; bot yeniden başladığında kaybolurdu. "
            "Lütfen videoyu/metni tekrar gönder.",
        )
        return
    if girdi["type"] == "video":
        intro = "📥 Videonu aldım."
        if girdi["note"]:
            intro += f"\n📝 Video açıklamasını analiz notu olarak aldım: {girdi['note']}"
    else:
        intro = "📝 Metnini aldım."
    kb = {"inline_keyboard": [[{**b, "callback_data": b["callback_data"].format(id=uid)} for b in satir] for satir in KLAVYE["inline_keyboard"]]}
    send(chat_id, f"{intro}\n\n🎯 İçerik türünü seç:", reply_markup=kb)


def buton_isle(callback):
    if str(callback.get("data") or "").startswith("ctl:"):
        _controlled_callback(callback)
        return
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    message_id = (callback.get("message") or {}).get("message_id")
    veri = str(callback.get("data") or "").split(":")
    cb_id = callback.get("id")
    manual_selected = len(veri) == 3 and veri[0] == "manual" and veri[1] in TON_ETIKETLERI
    if not chat_id or (not manual_selected and (len(veri) != 3 or veri[0] != "mode" or veri[1] not in TON_ETIKETLERI)) or not chat_allowed(chat_id):
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Geçersiz seçim."})
        except Exception:
            pass
        return
    uid = veri[2]
    with PENDING_LOCK:
        bekleyen = PENDING.get(uid)
    if bekleyen is None:
        # P1-1: bot yeniden başladıysa bellek boştur; girdi kalıcı kayıttan
        # gelir, böylece eski seçim butonu aynı girdiye bağlı çalışmaya devam eder.
        bekleyen = _pending_geri_getir(uid, chat_id)
        if bekleyen is not None:
            with PENDING_LOCK:
                PENDING.setdefault(uid, bekleyen)
    if bekleyen is None:
        try:
            api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Bu girdi artık yok; tekrar gönder."})
        except Exception:
            pass
        return
    if manual_selected and not _telegram_user_matches_owner(
        (callback.get("from") or {}).get("id"), chat_id,
        ((callback.get("message") or {}).get("chat") or {}).get("type"),
        bekleyen.get("user_id"),
    ):
        try:
            api("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "Bu girdi yalnızca videoyu/metni gönderen kullanıcı tarafından seçilebilir.",
                "show_alert": True,
            })
        except Exception:
            pass
        return
    ton = veri[1]
    bekleyen = dict(bekleyen)
    bekleyen["tone"] = ton
    bekleyen["progress_message_id"] = message_id
    if manual_selected:
        bekleyen.update({"mode": "MANUEL", "stage": "A", "action": "run"})
        task_id = f"tg_man_{chat_id}_{bekleyen['update_id']}"
    else:
        bekleyen.update({"mode": "AUTO", "stage": "PIPELINE"})
        task_id = f"tg_auto_{chat_id}_{bekleyen['update_id']}"
    scheduler, payload_store, _worker_id = _scheduler_components()
    try:
        # Payload is durable before enqueue; PENDING is removed only after both succeed.
        payload_store.put(task_id, bekleyen)
    except Exception as exc:
        log(f"Kalıcı payload kaydı başarısız: {type(exc).__name__}: {exc}")
        send(chat_id, "❌ Girdi güvenli biçimde kaydedilemedi. Aynı tonu tekrar seçebilirsin.")
        return
    try:
        scheduler.enqueue(
            task_id=task_id, session_id=f"tg_{bekleyen['update_id']}",
            chat_id=chat_id, mode="MANUEL" if manual_selected else "AUTO",
            stage="A" if manual_selected else "PIPELINE",
        )
    except Exception as exc:
        log(f"Kalıcı kuyruğa alma başarısız: {type(exc).__name__}: {exc}")
        # Payload is intentionally retained: enqueue may have committed before
        # a later fsync/error surfaced, and startup recovery is idempotent.
        send(chat_id, "⚠️ Girdin güvenli biçimde kaydedildi ancak kuyruk onayı alınamadı. Servis kurtarma sırasında tekrar kuyruğa alacak; lütfen aynı videoyu/metni yeniden gönderme.")
        return
    with PENDING_LOCK:
        PENDING.pop(uid, None)
    # Kuyruk kabulünden SONRA silinir: bu noktadan önce bir kesinti olursa
    # kayıt yeniden yüklenir, ancak aynı görev kimliği kullanıldığı için ikinci
    # bir görev oluşmaz (_girdi_gorevi_kuyrukta_mi).
    _pending_sil(uid)
    SCHEDULER_WAKE.set()
    snapshot = scheduler.snapshot()
    if manual_selected:
        sira = max(0, snapshot["queued_manual"] + snapshot["running_manual"] - 1)
        durum = "⏳ Kontrollü MANUEL üretim başlatılıyor..." if sira == 0 else f"⏳ MANUEL kuyruğunda, önünde {sira} iş var."
    else:
        sira = max(0, snapshot["queued_auto"] + snapshot["running_auto"] - 1)
        durum = "⏳ Reels pipeline başlatılıyor..." if sira == 0 else f"⏳ Kuyrukta, önünde {sira} iş var."
    try:
        api("answerCallbackQuery", {"callback_query_id": cb_id, "text": ("MANUEL üretim seçildi." if manual_selected else f"{TON_ETIKETLERI[ton]} seçildi.")})
    except Exception:
        pass
    edit(chat_id, message_id, f"🎯 İçerik türü: {TON_ETIKETLERI[ton]}\n\n{durum}")
    # The durable scheduler is the sole execution queue; JOBS remains unused for compatibility.


def main():
    _token()
    DATA_DIR.mkdir(exist_ok=True)
    # Yalnızca sahibi ölmüş klasörler silinir; başka bir örneğin aktif işi korunur.
    _eski_is_klasorlerini_temizle(log)
    _eski_orijinal_videolari_temizle(log)
    _eski_final_artefaktlarini_temizle(log)
    son_disk_temizligi = time.time()
    _allowlist_baslangic_kontrolu()
    # Eski Cloudflare webhook'u açıksa getUpdates çalışmaz. drop_pending_updates
    # True kalır: Telegram'ın kendi kuyruğundaki ESKİ update'ler yeniden
    # işlenmez. Dayanıklılık sınırı botun KABUL ETTİĞİ girdilerdir ve bunlar
    # kalıcı bekleyen girdi deposunda tutulur (P1-1).
    api("deleteWebhook", {"drop_pending_updates": True})
    _scheduler_components()
    _recover_durable_payloads()
    _bekleyen_girdileri_kurtar()
    _expire_stale_controlled_sessions(log)
    _notify_exhausted_tasks()
    try:
        _eski_kalici_gorevleri_temizle(log)
    except Exception as exc:
        log(f"Kalıcı görev başlangıç temizliği atlandı (üretim etkilenmedi): {type(exc).__name__}: {exc}")
    # P1-3: iki bağımsız yürütme slotu. AUTO slotu rezerve kapasiteyle çalışır;
    # hafif MANUEL aşamaları çalışırken AUTO beklemez, AUTO paralelliği artmaz.
    threading.Thread(target=isci, args=("AUTO",), name="isci-auto", daemon=True).start()
    threading.Thread(target=isci, args=("MANUEL",), name="isci-manuel", daemon=True).start()
    log("VDS botu başladı (long polling).")
    offset = None
    while True:
        try:
            eski_bekleyenleri_temizle()
            # Yeniden başlatma olmasa da günde bir kez sahipsiz geçici dosyalar
            # temizlenir (PID + yaş güvenlik kontrolleri aynen korunur).
            onceki_disk_temizligi = son_disk_temizligi
            son_disk_temizligi = _gerekirse_gecici_temizlik_yap(son_disk_temizligi, log)
            if son_disk_temizligi != onceki_disk_temizligi:
                _expire_stale_controlled_sessions(log)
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
