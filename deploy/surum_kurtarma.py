#!/usr/bin/env python3
"""Açılış kurtarıcısı (root, yalnızca standart kütüphane).

`rlstg-bot.service` her başlatılmadan ÖNCE ve root güncelleyicinin başında
çalışır (`deploy/install.sh` tarafından /usr/local/libexec/rlstg/ altına
kopyalanır; böylece Git çalışma ağacının durumundan bağımsızdır).

Kurallar:
  * Yarım kalmış bir güncelleme journal'ı (`transaction.json`) varsa, current
    symlink'inin gösterdiği release'e göre karar verilir:
      - current == yeni release      → yeni sürüm seçili ama hizmet hazır değil:
                                        eski release'e DÖN ve servisi başlat.
      - current == eski release      → release değişmedi: journal silinir,
                                        servis normal açılışla başlar.
      - başka bir hedef / bozuk      → fail-closed: journal korunur, çıkış 1.
    Geri dönüşte süreç hiçbir zaman yarıda kalmaz: symlink atomik değişir.
  * `checkpoint-request.json` gibi geçici dosyalar temizlenir.
  * Journal yoksa hiçbir şeyi değiştirmez (salt okunur hızlı yol).

Kullanım: surum_kurtarma.py [--kontrol]
  --kontrol : yalnızca durumu raporlar; hiçbir şeyi değiştirmez (0 = temiz).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

APP_DIR = Path(os.environ.get("RLSTG_APP_DIR", "/opt/rlstg-asist"))
STATE_DIR = Path(os.environ.get("RLSTG_UPDATE_STATE_DIR", "/var/lib/rlstg/update"))
RELEASES = APP_DIR / "releases"
CURRENT = APP_DIR / "current"
SERVICE = os.environ.get("RLSTG_SERVICE", "rlstg-bot.service")
LOCK_FILE = Path(os.environ.get("RLSTG_UPDATE_LOCK_FILE", "/run/lock/rlstg/update.lock"))
TRANSACTION_FILE = STATE_DIR / "transaction.json"
CHECKPOINT_REQUEST = STATE_DIR / "checkpoint-request.json"
CHECKPOINT_RESULT = STATE_DIR / "bot" / "checkpoint-result.json"

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")


def log(mesaj: str) -> None:
    print(f"[surum_kurtarma] {mesaj}", flush=True)


def _aktif_hedef() -> str:
    try:
        return str(CURRENT.resolve(strict=True))
    except OSError:
        return ""


def _journal_oku(telegram_id: str | None = None) -> tuple[str, str, str, str] | None:
    """Journal'ı yapısal olarak doğrular; bozuksa None."""
    try:
        veri = json.loads(TRANSACTION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(veri, dict):
        return None
    request_id = str(veri.get("request_id", ""))
    old_target = str(veri.get("old_target", ""))
    new_target = str(veri.get("new_target", ""))
    new_rev = str(veri.get("new_rev", ""))
    if not _REQUEST_ID.fullmatch(request_id) or not _SHA.fullmatch(new_rev):
        return None
    if new_target != str(RELEASES / new_rev):
        return None
    if not old_target.startswith(str(RELEASES) + "/") or not _SHA.fullmatch(old_target.rsplit("/", 1)[-1]):
        return None
    if telegram_id and request_id != telegram_id:
        return None
    return request_id, old_target, new_target, new_rev


def _ayni_kilit_mi(bir: os.stat_result, iki: os.stat_result) -> bool:
    return (bir.st_dev, bir.st_ino) == (iki.st_dev, iki.st_ino)


def _kilit_al(temizle_gecici: bool = False) -> int | None:
    """Ortak bakım kilidini BEKLEYEREK alır (kurtarma yarım bırakılmaz).

    Devredilen (miras kalan) kilit FD'si varsa aynı open-file-description
    kullanılır: flock yeniden alınmaz (aynı OFD'de ikinci flock bloklamaz ama
    yeni bir kilit de kurmaz), böylece kendini kilitleme (deadlock) olmaz.
    """
    devredilen = os.environ.pop("RLSTG_ISLEM_KILIT_FD", "")
    if devredilen:
        try:
            kaynak = int(devredilen)
            if kaynak < 3:
                raise ValueError("geçersiz kilit FD")
            if not _ayni_kilit_mi(os.fstat(kaynak), os.stat(LOCK_FILE, follow_symlinks=False)):
                raise ValueError("kilit inode uyuşmazlığı")
            fd = os.dup(kaynak)
            os.close(kaynak)
        except (OSError, ValueError) as exc:
            log(f"Devredilen kilit doğrulanamadı: {type(exc).__name__}")
            return None
    else:
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o660)
        except OSError as exc:
            log(f"Kilit açılamadı: {type(exc).__name__}")
            return None
        # Kira: kurtarma yarım bırakılmaz ama güncelleyiciyle sonsuza dek
        # yarışmaz. Kilit sahibi (güncelleyici) çıkınca toparlama hemen başlar.
        try:
            kira = max(1, int(os.environ.get("RLSTG_KURTARMA_LEASE", "300")))
        except ValueError:
            kira = 300
        deadline = time.monotonic() + kira
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(fd)
                    log(f"Bakım kilidi {kira} sn içinde alınamadı; "
                        "kurtarma bir sonraki açılışa/yeniden çalıştırmaya bırakıldı.")
                    return None
                time.sleep(0.2)
    if temizle_gecici:
        for dosya in (CHECKPOINT_REQUEST, CHECKPOINT_RESULT):
            try:
                dosya.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                pass
    return fd


def _kilit_birak(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=120)


def _servis_baslat() -> bool:
    _systemctl("reset-failed", SERVICE)
    try:
        sonuc = _systemctl("start", SERVICE)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"Servis başlatılamadı: {type(exc).__name__}")
        return False
    if sonuc.returncode != 0:
        log(f"Servis başlatılamadı: {sonuc.stderr.strip()[:200]}")
        return False
    return True


def _symlink_degistir(hedef: str) -> bool:
    gecici = APP_DIR / f".current.kurtarma.{os.getpid()}"
    try:
        if os.path.lexists(gecici):
            gecici.unlink()
        os.symlink(hedef, gecici)
        os.replace(gecici, CURRENT)
        return True
    except OSError as exc:
        log(f"Symlink değiştirilemedi: {type(exc).__name__}")
        try:
            gecici.unlink()
        except OSError:
            pass
        return False


def kurtar(*, servis_baslat: bool = True) -> int:
    """Yarım kalan güncellemeyi toparlar; 0 = güvenli durum."""
    fd = _kilit_al(temizle_gecici=True)
    if fd is None:
        return 1
    try:
        if not TRANSACTION_FILE.exists():
            return 0
        alanlar = _journal_oku()
        if alanlar is None:
            log("Güncelleme journal'ı okunamadı; otomatik değişiklik YAPILMADI (fail-closed).")
            return 1
        _, old_target, new_target, new_rev = alanlar
        aktif = _aktif_hedef()
        if aktif == new_target:
            log(f"Yarım güncelleme: current yeni release'i ({new_rev[:7]}) gösteriyor; "
                "önceki sürüme dönülüyor.")
            if not _symlink_degistir(old_target):
                return 1
            if servis_baslat and not _servis_baslat():
                log("Önceki release seçildi ancak servis başlamadı; journal korundu.")
                return 1
            TRANSACTION_FILE.unlink(missing_ok=True)
            log("Önceki sürüm geri seçildi ve servis başlatıldı.")
            return 0
        if aktif == old_target:
            log("Yarım güncelleme: release değişmemiş; journal temizleniyor.")
            TRANSACTION_FILE.unlink(missing_ok=True)
            return 0
        log("Current hedefi journal ile uyuşmuyor; otomatik değişiklik YAPILMADI (fail-closed).")
        return 1
    finally:
        _kilit_birak(fd)


def kontrol() -> int:
    """Salt okunur durum raporu."""
    if not TRANSACTION_FILE.exists():
        print("KURTARMA: TEMIZ")
        return 0
    if _journal_oku() is None:
        print("KURTARMA: JOURNAL_BOZUK")
        return 1
    print(f"KURTARMA: BEKLIYOR current={_aktif_hedef()}")
    return 1


def main(argv: list[str]) -> int:
    if argv == ["--servissiz"]:
        return kurtar(servis_baslat=False)
    if argv[:1] == ["--kontrol"]:
        return kontrol()
    if argv:
        print("Kullanım: surum_kurtarma.py [--kontrol]", file=sys.stderr)
        return 2
    return kurtar()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
