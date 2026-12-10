"""Aday sürüm ön kontrolü (`python -m telegram.saglik --check`).

Root güncelleyici yeni sürümü etkinleştirmeden ÖNCE bu kontrolü servis
kullanıcısıyla çalıştırır:

  1. Bu adayın KENDİ Python ortamında import edilebilirlik (core, telegram),
  2. zorunlu ortam değişkenleri (Telegram token, Gemini anahtarı),
  3. Telegram Bot API `getMe` ile canlı kimlik/bağlantı doğrulaması,
  4. kalıcı veri ve güncelleme durum dizinlerinin yazılabilirliği.

Her satır `✓ ` veya `✗ ` ile başlar; güncelleyici yalnız `✗` satırlarını
Telegram'a taşır (traceback veya anahtar sızdırılmaz). Tüm kontroller geçerse
çıkış kodu 0, aksi halde 1'dir.

Bu modül çalışan bot sürecinden bağımsızdır: yalnızca standart kütüphane ve
kurulu bağımlılıkları kullanır, hiçbir işi kuyruğa almaz, mesaj göndermez.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ZORUNLU_DEGISKENLER = ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY")
OZEL_DOSYA = Path("/etc/rlstg.env")


def _kok() -> Path:
    return Path(__file__).resolve().parent.parent


def env_dosyasi_yolu() -> Path:
    return Path(os.environ.get("RLSTG_ENV_FILE") or OZEL_DOSYA)


def env_dosyasini_yukle(yol: Path | None = None, ortam: dict | None = None) -> dict:
    """systemd EnvironmentFile biçimindeki dosyayı okur.

    Zaten tanımlı ortam değişkenleri EZİLMEZ: servis olarak çalışırken systemd
    ortamı geçerlidir; elle (SSH) çalıştırmada bu dosya okunur.
    """
    ortam = os.environ if ortam is None else ortam
    yol = env_dosyasi_yolu() if yol is None else Path(yol)
    try:
        satirlar = yol.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ortam
    for satir in satirlar:
        satir = satir.strip()
        if not satir or satir.startswith("#") or "=" not in satir:
            continue
        anahtar, deger = satir.split("=", 1)
        anahtar = anahtar.strip()
        if not anahtar.replace("_", "").isalnum():
            continue
        deger = deger.strip()
        if len(deger) >= 2 and deger[0] == deger[-1] and deger[0] in "'\"":
            deger = deger[1:-1]
        ortam.setdefault(anahtar, deger)
    return ortam


def veri_dizini() -> Path:
    return Path(os.environ.get("RLSTG_DATA_DIR") or (_kok() / "data"))


def durum_dizini() -> Path:
    return Path(os.environ.get("RLSTG_UPDATE_STATE_DIR") or "/var/lib/rlstg/update") / "bot"


def _telegram_getme(token: str, zaman_asimi: float = 15.0) -> tuple[bool, str]:
    """Bot token'ını canlı doğrular; hata metninde token bulunmaz."""
    adres = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with urllib.request.urlopen(adres, timeout=zaman_asimi) as yanit:
            veri = json.loads(yanit.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return False, f"getMe HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, "Telegram'a ulaşılamadı (ağ/DNS)"
    except ValueError:
        return False, "getMe yanıtı okunamadı"
    if not isinstance(veri, dict) or not veri.get("ok"):
        return False, "getMe başarısız (token geçersiz olabilir)"
    sonuc = veri.get("result") or {}
    if not sonuc.get("is_bot"):
        return False, "getMe: kimlik bot değil"
    return True, f"getMe tamam (@{sonuc.get('username', '?')})"


def _yazilabilirlik(yol: Path) -> tuple[bool, str]:
    try:
        yol.mkdir(parents=True, exist_ok=True)
        probe = yol / f".saglik-{os.getpid()}.tmp"
        probe.write_bytes(b"ok\n")
        probe.unlink()
        return True, str(yol)
    except OSError as exc:
        return False, f"{yol}: {type(exc).__name__}"


def _import_kontrolu(modul: str) -> tuple[bool, str]:
    try:
        __import__(modul)
        return True, modul
    except Exception as exc:  # import hatası sınıfı önemsiz: adı raporlanır
        return False, f"{modul}: {type(exc).__name__}: {str(exc)[:160]}"


def kontroller(*, ag_kontrolu: bool = True, ortam: dict | None = None) -> list[tuple[bool, str]]:
    """Sıralı sağlık kontrolleri; (başarılı, açıklama) listesi döndürür."""
    ortam = env_dosyasini_yukle(ortam=ortam) if ortam is None else ortam
    sonuclar: list[tuple[bool, str]] = []

    py = sys.version_info
    sonuclar.append((py >= (3, 10), f"Python {py.major}.{py.minor}.{py.micro}"))
    sonuclar.append(_import_kontrolu("core.config"))
    sonuclar.append(_import_kontrolu("telegram.vds_bot"))
    sonuclar.append(_import_kontrolu("telegram.telegram_pipeline_worker"))

    eksik = [ad for ad in ZORUNLU_DEGISKENLER if not str(ortam.get(ad) or "").strip()]
    if eksik:
        sonuclar.append((False, "Eksik ortam değişkeni: " + ", ".join(eksik)))
    else:
        sonuclar.append((True, "Zorunlu ortam değişkenleri tanımlı"))
    if not str(ortam.get("ALLOWED_CHAT_IDS") or "").strip():
        # Warn-only: yetki listesi boşsa bot her sohbeti kabul eder (sert hata değil).
        sonuclar.append((True, "UYARI: ALLOWED_CHAT_IDS boş; bot her sohbeti kabul eder"))

    sonuclar.append(_yazilabilirlik(veri_dizini()))
    sonuclar.append(_yazilabilirlik(durum_dizini()))

    if ag_kontrolu:
        token = str(ortam.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if token:
            sonuclar.append(_telegram_getme(token))
        else:
            sonuclar.append((False, "getMe atlandı: TELEGRAM_BOT_TOKEN yok"))
    return sonuclar


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in {"--check", "--hazir"}:
        print("Kullanım: python -m telegram.saglik --check|--hazir", file=sys.stderr)
        return 2
    ag = os.environ.get("RLSTG_CHECK_NETWORK", "1").strip().lower() not in {"0", "false", "no"}
    sonuclar = kontroller(ag_kontrolu=ag)
    for basarili, mesaj in sonuclar:
        print(f"{'✓' if basarili else '✗'} {mesaj}", flush=True)
    if all(b for b, _ in sonuclar):
        print("SONUC: SAGLIK_TAMAM", flush=True)
        return 0
    print("SONUC: SAGLIK_HATASI", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
