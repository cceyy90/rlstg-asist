"""rlstg-asist: ayrıcalıksız (bot) taraf ile root güncelleyici arasındaki protokol.

Bu modül bilinçli olarak yalnızca standart kütüphane kullanır: hem bot süreci
hem de root güncelleyici (`deploy/update.sh`) aynı kodu çalıştırabilir.

Akış (indtkp-asist'te kanıtlanmış düzen):
  1. Bot, yetkili sohbetten gelen `/guncelle` için ATOMİK ve doğrulanmış bir
     istek dosyası yazar (`request.json`).
  2. systemd `.path` birimi dosyanın belirmesini görür ve root oneshot
     `rlstg-update.service`'i tetikler.
  3. Güncelleyici durumu (`status.json`) yazar; bot bu dosyayı okuyup sonucu
     Telegram'a bildirir (bildirilene kadar yeniden dener).
  4. Güncelleme sırasında bot çalışmaya devam eder. Güncelleyici, servisi
     durdurmadan önce checkpoint isteği yazar; bot yalnızca hiçbir iş
     çalışmıyorken onaylar.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import secrets
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

STATE_DIR = Path(os.environ.get("RLSTG_UPDATE_STATE_DIR", "/var/lib/rlstg/update"))
REQUEST_FILE = STATE_DIR / "bot" / "request.json"
PROCESSING_FILE = STATE_DIR / "request.processing.json"
TRANSACTION_FILE = STATE_DIR / "transaction.json"
STATUS_FILE = STATE_DIR / "bot" / "status.json"
CHECKPOINT_REQUEST_FILE = STATE_DIR / "checkpoint-request.json"
CHECKPOINT_RESULT_FILE = STATE_DIR / "bot" / "checkpoint-result.json"
LOCK_FILE = Path(os.environ.get("RLSTG_UPDATE_LOCK_FILE", "/run/lock/rlstg/update.lock"))
NOTIFY_LOCK = STATE_DIR / "bot" / "notify.lock"
GITHUB_SECRET_FILE = Path(os.environ.get("RLSTG_GITHUB_SECRET_FILE", "/etc/rlstg.github.env"))
UPDATE_PATH_UNIT = Path(os.environ.get(
    "RLSTG_UPDATE_PATH_UNIT", "/etc/systemd/system/rlstg-update.path"))
SERVICE = os.environ.get("RLSTG_SERVICE", "rlstg-bot.service")
TERMINAL_STATES = {"succeeded", "failed"}
MAX_STATUS_MESSAGE = 3400
PREFLIGHT_DIAGNOSTIC_POLICY = "root:root 0700"
_REQUEST_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_REV_RE = re.compile(r"[0-9a-f]{40}\Z")


# --------------------------------------------------------------------------
# Atomik dosya yazımı
# --------------------------------------------------------------------------

def _state_owner() -> tuple[int, int] | None:
    """Durum dizininin sahibi: root yazarken dosyalar bot kullanıcısına devredilir."""
    try:
        info = STATE_DIR.stat()
    except OSError:
        return None
    return info.st_uid, info.st_gid


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    """Dosyayı fsync + os.replace ile atomik yayınlar; yarım JSON kalmaz."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o640)
        if os.geteuid() == 0:
            owner = _state_owner()
            if owner is not None:
                try:
                    os.chown(temp_name, owner[0], owner[1])
                except OSError:
                    pass
        os.replace(temp_name, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                return None
            value = json.loads(handle.read(65537))
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


# --------------------------------------------------------------------------
# Durum ve checkpoint
# --------------------------------------------------------------------------

def read_status() -> dict[str, Any] | None:
    return _read_json(STATUS_FILE)


def read_checkpoint_request() -> dict[str, Any] | None:
    """Yalnızca iyi biçimli ve süresi dolmamış checkpoint isteğini döndürür."""
    value = _read_json(CHECKPOINT_REQUEST_FILE)
    if not value:
        return None
    request_id = str(value.get("request_id", ""))
    try:
        expires_at = float(value.get("expires_at", 0))
    except (TypeError, ValueError):
        return None
    if not _REQUEST_ID_RE.fullmatch(request_id) or not math.isfinite(expires_at) or expires_at <= time.time():
        return None
    return {**value, "request_id": request_id, "expires_at": expires_at}


def write_checkpoint_result(request_id: str, status: str, reason: str = "") -> bool:
    """Diskteki TAM o checkpoint isteğini kalıcı olarak yanıtlar."""
    if status not in TERMINAL_STATES or not _REQUEST_ID_RE.fullmatch(str(request_id or "")):
        return False
    request = read_checkpoint_request()
    if not request or request["request_id"] != request_id or time.time() >= request["expires_at"]:
        return False
    try:
        _atomic_json(CHECKPOINT_RESULT_FILE, {
            "request_id": request_id,
            "status": status,
            "reason": str(reason)[:160],
            "updated_at": int(time.time()),
        })
    except OSError:
        return False
    return True


def read_checkpoint_result(request_id: str) -> dict[str, Any] | None:
    """Yanıtı yalnızca nonce eşleşiyorsa döndürür."""
    value = _read_json(CHECKPOINT_RESULT_FILE)
    if (not value or value.get("request_id") != request_id
            or value.get("status") not in TERMINAL_STATES):
        return None
    return value


def wait_checkpoint_result(request_id: str, seconds: float = 300) -> str:
    """Monotonic, toplam en fazla 5 dakika; polling maliyeti süreye dahildir."""
    deadline = time.monotonic() + min(300, max(0, seconds))
    while time.monotonic() < deadline:
        result = read_checkpoint_result(request_id)
        if result:
            return result["status"]
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    return ""


def clear_expired_checkpoint_request() -> None:
    """Bayat/bozuk checkpoint dosyalarını temizler (kilit altında çağrılır)."""
    request = read_checkpoint_request()
    if request and request["expires_at"] > time.time():
        return
    for path in (CHECKPOINT_REQUEST_FILE, CHECKPOINT_RESULT_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            return


def update_pending() -> bool:
    """Bir güncelleme isteği/kilidi/checkpoint'i sürüyor mu? (bot poll aralığı)"""
    try:
        return any(path.exists() for path in (
            REQUEST_FILE, PROCESSING_FILE, TRANSACTION_FILE, CHECKPOINT_REQUEST_FILE))
    except OSError:
        return False


def update_running() -> bool:
    status = read_status() or {}
    return status.get("status") in {"queued", "running"} or update_pending()


# --------------------------------------------------------------------------
# Ortak bakım kilidi
# --------------------------------------------------------------------------

def try_acquire_maintenance_lock() -> tuple[int | None, str | None]:
    """Güncelleme/yeniden başlatma kilidini BEKLEMEDEN alır."""
    lock_fd = None
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o660)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if lock_fd is not None:
            os.close(lock_fd)
        return None, "Başka bir bakım işlemi (güncelleme/yeniden başlatma) çalışıyor."
    except OSError:
        if lock_fd is not None:
            os.close(lock_fd)
        return None, "Bakım kilidine erişilemiyor; VPS kullanıcı/izinlerini denetleyin."
    clear_expired_checkpoint_request()
    if any(path.exists() for path in (
            REQUEST_FILE, PROCESSING_FILE, TRANSACTION_FILE, CHECKPOINT_REQUEST_FILE)):
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        return None, "Güncelleme isteği sırada veya kurtarma bekliyor. Önce tamamlanmasını bekleyin."
    status = read_status() or {}
    if status.get("status") in {"queued", "running"}:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
        return None, "Güncelleme zaten sırada veya çalışıyor. Önce tamamlanmasını bekleyin."
    return lock_fd, None


def release_maintenance_lock(lock_fd: int | None) -> None:
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(lock_fd)


# --------------------------------------------------------------------------
# İstek oluşturma (bot tarafı)
# --------------------------------------------------------------------------

def enqueue_update(chat_id: int, sender_id: int) -> tuple[bool, str, str | None]:
    """Yetkili sohbetten gelen sabit güncelleme isteğini atomik olarak kuyruğa alır."""
    if not GITHUB_SECRET_FILE.is_file():
        return False, ("GitHub erişim sırrı ayarlı değil (root:root 0600 "
                       "/etc/rlstg.github.env). VDS'de deploy/configure-github-token.sh çalıştırın."), None
    try:
        secret_stat = GITHUB_SECRET_FILE.stat()
    except OSError:
        return False, "GitHub erişim sırrı okunamıyor; root dosya izinlerini denetleyin.", None
    if secret_stat.st_mode & 0o077:
        return False, "GitHub token dosya izinleri güvenli değil; SSH ile configure-github-token.sh --replace çalıştırın.", None
    if not UPDATE_PATH_UNIT.is_file():
        return False, "VPS güncelleme servisi kurulu değil; deploy/install.sh kurulumu tamamlanmalı.", None
    try:
        chat = int(chat_id)
        sender = int(sender_id)
    except (TypeError, ValueError):
        return False, "Komut sohbeti doğrulanamadı; güncelleme isteği oluşturulmadı.", None
    if chat == 0 or sender == 0:
        return False, "Komut sohbeti doğrulanamadı; güncelleme isteği oluşturulmadı.", None

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError:
        return False, "Güncelleme kilidine erişilemiyor; VPS yapılandırmasını denetleyin.", None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False, "Başka bir güncelleme zaten çalışıyor. Tamamlanmasını bekleyin.", None
        clear_expired_checkpoint_request()
        if any(path.exists() for path in (
                REQUEST_FILE, PROCESSING_FILE, TRANSACTION_FILE, CHECKPOINT_REQUEST_FILE)):
            return False, "Bir güncelleme isteği zaten sırada veya kurtarma bekliyor. Lütfen bekleyin.", None
        previous = read_status() or {}
        if previous.get("status") in {"queued", "running"}:
            return False, "Başka bir güncelleme zaten çalışıyor. Tamamlanmasını bekleyin.", None
        request_id = uuid.uuid4().hex
        payload = {
            "request_id": request_id,
            "chat_id": chat,
            "requested_by": sender,
            "created_at": int(time.time()),
        }
        status_payload = {
            **payload,
            "status": "queued",
            "message": "İstek alındı.",
            "notified": False,
        }
        _atomic_json(STATUS_FILE, status_payload)
        try:
            # İstek EN SON yazılır: .path birimi ancak her şey hazırken tetiklenir.
            _atomic_json(REQUEST_FILE, payload)
        except OSError:
            _atomic_json(STATUS_FILE, {
                **status_payload,
                "status": "failed",
                "message": "Güncelleme isteği kuyruğa yazılamadı.",
                "notified": True,
            })
            raise
        return True, "Güncelleme isteği güvenli şekilde kuyruğa alındı.", request_id
    except OSError:
        return False, "Güncelleme isteği güvenli şekilde yazılamadı.", None
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


# --------------------------------------------------------------------------
# Bildirim (bot tarafı)
# --------------------------------------------------------------------------

def notify_pending(send_fn: Callable[[int, str], Any]) -> bool:
    """Sonuç bildirilene kadar yeniden dener; bildirim yapıldıysa True döner."""
    status = read_status()
    if not status or status.get("status") not in TERMINAL_STATES or status.get("notified"):
        return False
    try:
        lock_fd = os.open(NOTIFY_LOCK, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        # Kilidi aldıktan sonra yeniden oku: başka bir süreç göndermiş olabilir.
        status = read_status()
        if not status or status.get("status") not in TERMINAL_STATES or status.get("notified"):
            return False
        try:
            chat_id = int(status.get("chat_id") or status.get("requested_by") or 0)
        except (TypeError, ValueError):
            chat_id = 0
        if not chat_id:
            status["notified"] = True
            _atomic_json(STATUS_FILE, status)
            return False
        ikon = "✅" if status["status"] == "succeeded" else "❌"
        detail = str(status.get("message") or "Güncelleme tamamlandı.")[:MAX_STATUS_MESSAGE]
        metin = f"{ikon} rlstg güncellemesi: {detail}"
        request_id = str(status.get("request_id") or "")[:12]
        if request_id:
            metin += f"\nİstek: {request_id}"
        eski, yeni = str(status.get("old_rev") or "")[:7], str(status.get("new_rev") or "")[:7]
        if yeni:
            metin += f"\nSürüm: {eski or '?'} → {yeni}"
        try:
            gonderildi = bool(send_fn(chat_id, metin))
        except Exception:
            gonderildi = False
        if not gonderildi:
            return False
        status["notified"] = True
        try:
            _atomic_json(STATUS_FILE, status)
        except OSError:
            return False
        return True
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


# --------------------------------------------------------------------------
# Sağlık kontrolü (preflight) yardımcıları
# --------------------------------------------------------------------------

def _assert_private_diagnostic_dir(directory: Path) -> None:
    """Yalnızca gerçek root:root 0700 dizinini kabul eder."""
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError(f"tanı dizini {PREFLIGHT_DIAGNOSTIC_POLICY} olmalı")


def ensure_writable_preflight_diagnostic_dir(path: str | Path) -> Path:
    """Tanı dizinini güvenli hale getirir ve gerçekten yazılabildiğini kanıtlar."""
    if os.geteuid() != 0:
        raise PermissionError("tanı dizini root tarafından hazırlanmalı")
    directory = Path(path)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionError(f"tanı dizini {PREFLIGHT_DIAGNOSTIC_POLICY} olmalı")
    if (info.st_uid, info.st_gid) != (0, 0):
        os.chown(directory, 0, 0, follow_symlinks=False)
    if stat.S_IMODE(directory.lstat().st_mode) != 0o700:
        os.chmod(directory, 0o700, follow_symlinks=False)
    _assert_private_diagnostic_dir(directory)
    probe = directory / f".write-probe-{secrets.token_hex(6)}"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        raise PermissionError(f"tanı dizinine yazılamıyor: {directory}") from exc
    try:
        os.write(fd, b"probe\n")
    finally:
        os.close(fd)
        try:
            os.unlink(probe)
        except OSError:
            pass
    return directory


def retain_preflight_log(source: str | Path, directory: str | Path, release_rev: str) -> Path:
    """Başarısız ön kontrol çıktısını yalnız-root okuyabilir kalıcı bir dosyaya taşır."""
    source_path = Path(source)
    directory = Path(directory)
    _assert_private_diagnostic_dir(directory)
    if source_path.parent != directory:
        raise ValueError("ön kontrol kaydı kendi özel dizininde olmalı")
    if not stat.S_ISREG(source_path.lstat().st_mode):
        raise ValueError("ön kontrol kaydı normal dosya değil")
    if not _REV_RE.fullmatch(str(release_rev)):
        raise ValueError("geçersiz release revizyonu")
    os.chmod(source_path, 0o600, follow_symlinks=False)
    if os.geteuid() == 0:
        os.chown(source_path, 0, 0, follow_symlinks=False)
    for _ in range(5):
        hedef = directory / f"update-preflight-failure-{release_rev}-{secrets.token_hex(6)}.log"
        try:
            os.link(source_path, hedef, follow_symlinks=False)
        except FileExistsError:
            continue
        os.unlink(source_path)
        return hedef
    raise FileExistsError("benzersiz tanı adı ayrılamadı")


def preflight_failure_details(
    output: str, *, diagnostic_path: str | Path | None = None, exit_code: int | None = None,
) -> str:
    """Telegram'a güvenli metin döndürür; traceback/rastgele çıktı aktarılmaz."""
    metin = str(output or "")
    yol = f" Tanı kaydı (yalnızca root): {diagnostic_path}." if diagnostic_path else ""
    if "Traceback (most recent call last)" in metin:
        return ("Ön kontrol beklenmeyen bir Python hatasıyla durdu; traceback Telegram'a "
                f"aktarılmadı.{yol}")
    problemler: list[str] = []
    for satir in metin.splitlines():
        temiz = satir.strip()
        if temiz.startswith("✗ "):
            problem = temiz[2:].strip()
            if problem and problem not in problemler:
                problemler.append(problem)
    if problemler:
        detay = "Ön kontrol sorunları:\n" + "\n".join(f"• {p}" for p in problemler)
        if diagnostic_path:
            detay += f"\nAyrıntılı kayıt (yalnızca root): {diagnostic_path}"
        return detay[:MAX_STATUS_MESSAGE]
    kod = f" (çıkış kodu {exit_code})" if exit_code is not None else ""
    if not metin.strip():
        return f"Ön kontrol{kod} çıktı üretmeden başarısız oldu.{yol}"
    return f"Ön kontrol{kod} doğrulama satırı üretmeden başarısız oldu.{yol}"


# --------------------------------------------------------------------------
# Root güncelleyicinin durum yazıcısı (CLI)
# --------------------------------------------------------------------------

def update_status_from_cli() -> int:
    """Root güncelleyici için dar, argüman güvenli durum yazıcısı."""
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("status", choices=("running", "succeeded", "failed"))
    parser.add_argument("--message", required=True)
    parser.add_argument("--old-rev", default="")
    parser.add_argument("--new-rev", default="")
    parser.add_argument("--request-id", default="")
    args = parser.parse_args()
    previous = read_status() or {}
    if not args.request_id or previous.get("request_id") != args.request_id:
        # Elle (SSH) yapılan güncellemeler Telegram bildirim durumunu değiştirmez.
        return 0
    if args.status == "running" and previous.get("status") not in {"queued", "running"}:
        return 0
    updated = dict(previous)
    updated.update({
        "status": args.status,
        "message": args.message[:MAX_STATUS_MESSAGE],
        "updated_at": int(time.time()),
        "old_rev": args.old_rev[:40],
        "new_rev": args.new_rev[:40],
    })
    try:
        _atomic_json(STATUS_FILE, updated)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(update_status_from_cli())
