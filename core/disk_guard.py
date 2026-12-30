"""disk_guard.py — Yeni üretim işi başlamadan önceki disk/inode rezerv kontrolü.

Tek seferlik ve ucuz bir ölçümdür (`os.statvfs`); sürekli çalışan bir izleme
DEĞİLDİR. Yalnızca "yeni ağır üretim işi başlatılsın mı?" sorusuna cevap verir;
çalışan bir üretimi hiçbir koşulda durdurmaz veya yavaşlatmaz (render/FFmpeg
akışına dokunmaz).

Rezerv, VDS'in GERÇEK kapasitesine göre oransal belirlenir:

  * Alan : toplam alanın %8'i, en az 2 GiB. (Ölçülen VDS: 40 GiB toplam,
           30 GiB boş → rezerv ~3,2 GiB. Tek bir Reels işi ~0,5 GiB kullanır,
           yani rezerv birden fazla işi değil, sistemin nefes payını korur.)
  * Inode: toplam inode'un %2'si, en az 1.000. (Ölçülen kullanım %7; geçici
           klasörler inode tüketir, alan boş olsa bile inode bitebilir.)

Mutlak değerler ortam değişkenleriyle sabitlenebilir:
  RLSTG_DISK_REZERV_BAYT  (bayt, 0 = rezerv yok)
  RLSTG_INODE_REZERV      (inode adedi, 0 = rezerv yok)

Ölçüm yapılamazsa (statvfs hata verirse) durum `olculemedi=True` olur; çağıran
taraf bu durumda üretimi SEBEPSİZ yere engellememelidir (fail-open).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

GIB = 1024 ** 3

DISK_REZERV_ORANI = 0.08
DISK_REZERV_MIN_BAYT = 2 * GIB
INODE_REZERV_ORANI = 0.02
INODE_REZERV_MIN = 1_000

DISK_REZERV_ENV = "RLSTG_DISK_REZERV_BAYT"
INODE_REZERV_ENV = "RLSTG_INODE_REZERV"


def _env_int(ad: str, varsayilan: int) -> int:
    deger = str(os.environ.get(ad, "")).strip()
    if not deger:
        return varsayilan
    try:
        sayi = int(deger)
    except (TypeError, ValueError):
        return varsayilan
    return sayi if sayi >= 0 else varsayilan


def rezerv_degerleri(toplam_byte: int, toplam_inode: int) -> tuple[int, int]:
    """(ayrılacak bayt, ayrılacak inode) — ortam değişkeni varsa o kullanılır."""
    bayt = _env_int(
        DISK_REZERV_ENV,
        max(DISK_REZERV_MIN_BAYT, int(max(0, toplam_byte) * DISK_REZERV_ORANI)),
    )
    inode = _env_int(
        INODE_REZERV_ENV,
        max(INODE_REZERV_MIN, int(max(0, toplam_inode) * INODE_REZERV_ORANI)),
    )
    return bayt, inode


def boyut_metni(bayt: int) -> str:
    """Kullanıcıya gösterilecek kısa boyut metni (GiB / MiB)."""
    bayt = max(0, int(bayt))
    if bayt >= GIB:
        return f"{bayt / GIB:.1f} GiB".replace(".", ",")
    return f"{bayt / (1024 * 1024):.0f} MiB"


@dataclass(frozen=True)
class KapasiteDurumu:
    """Tek bir dosya sistemi için ölçülen kapasite ve karşılaştırılan rezerv."""

    yol: str
    bos_byte: int = 0
    toplam_byte: int = 0
    bos_inode: int = 0
    toplam_inode: int = 0
    rezerv_byte: int = 0
    rezerv_inode: int = 0
    olculemedi: bool = False
    hata: str = ""

    @property
    def disk_yetersiz(self) -> bool:
        return not self.olculemedi and self.bos_byte < self.rezerv_byte

    @property
    def inode_yetersiz(self) -> bool:
        # Inode sayısını bildirmeyen dosya sistemlerinde (toplam_inode == 0)
        # kontrol atlanır; bilinmeyen bir değer üretimi durdurmamalı.
        return (
            not self.olculemedi
            and self.toplam_inode > 0
            and self.bos_inode < self.rezerv_inode
        )

    @property
    def yeterli(self) -> bool:
        return not (self.disk_yetersiz or self.inode_yetersiz)


def _var_olan_yol(yol) -> Path:
    """Yol henüz yoksa en yakın var olan üst dizini döndürür."""
    hedef = Path(yol)
    while not hedef.exists():
        ust = hedef.parent
        if ust == hedef:
            return hedef
        hedef = ust
    return hedef


def kapasite_durumu(yol, *, rezerv_byte=None, rezerv_inode=None, olc=None) -> KapasiteDurumu:
    """Tek yol için disk + inode durumunu ölçer. Hata fırlatmaz."""
    olc = olc or os.statvfs
    hedef = _var_olan_yol(yol)
    try:
        istatistik = olc(str(hedef))
        blok = int(getattr(istatistik, "f_frsize", 0) or getattr(istatistik, "f_bsize", 0) or 1)
        toplam_byte = int(istatistik.f_blocks) * blok
        bos_blok = getattr(istatistik, "f_bavail", None)
        if bos_blok is None:
            bos_blok = istatistik.f_bfree
        bos_byte = int(bos_blok) * blok
        toplam_inode = int(getattr(istatistik, "f_files", 0) or 0)
        favail = getattr(istatistik, "f_favail", None)
        if favail is None:
            favail = getattr(istatistik, "f_ffree", 0)
        bos_inode = int(favail or 0)
    except Exception as exc:  # OSError + beklenmeyen ölçüm hataları: fail-open
        return KapasiteDurumu(yol=str(yol), olculemedi=True,
                             hata=f"{type(exc).__name__}: {exc}"[:160])
    varsayilan_byte, varsayilan_inode = rezerv_degerleri(toplam_byte, toplam_inode)
    return KapasiteDurumu(
        yol=str(hedef),
        bos_byte=bos_byte, toplam_byte=toplam_byte,
        bos_inode=bos_inode, toplam_inode=toplam_inode,
        rezerv_byte=varsayilan_byte if rezerv_byte is None else max(0, int(rezerv_byte)),
        rezerv_inode=varsayilan_inode if rezerv_inode is None else max(0, int(rezerv_inode)),
    )


def kapasite_kontrolu(yollar, *, rezerv_byte=None, rezerv_inode=None, olc=None) -> tuple[KapasiteDurumu, ...]:
    """Verilen yolları ölçer; aynı aygıttaki yollar tek kez ölçülür.

    Böylece kontrol hızlı ve düşük maliyetli kalır (Reels işi başına en fazla
    birkaç statvfs çağrısı). Tek yol (str/Path) de kabul edilir.
    """
    if isinstance(yollar, (str, bytes, os.PathLike)):
        yollar = [yollar]
    durumlar: list[KapasiteDurumu] = []
    olculen_aygitlar: set[int] = set()
    for yol in yollar or []:
        try:
            aygit = os.stat(_var_olan_yol(yol)).st_dev
        except Exception:
            aygit = None
        if aygit is not None:
            if aygit in olculen_aygitlar:
                continue
            olculen_aygitlar.add(aygit)
        durumlar.append(kapasite_durumu(
            yol, rezerv_byte=rezerv_byte, rezerv_inode=rezerv_inode, olc=olc,
        ))
    return tuple(durumlar)


def engelleyen(durumlar) -> KapasiteDurumu | None:
    """Rezervin altına düşen ilk durumu döndürür (yoksa None)."""
    for durum in durumlar or ():
        if not durum.yeterli:
            return durum
    return None


VARSAYILAN_YONLENDIRME = (
    "Disk/inode temizliğinden sonra videoyu veya metni tekrar gönderebilirsin."
)


def engel_mesaji(durum: KapasiteDurumu, *, yonlendirme: str | None = None) -> str:
    """Rezerv altındaki durum için kullanıcıya gönderilecek anlaşılır mesaj.

    `yonlendirme` verilmezse varsayılan (girdiyi yeniden gönder) metni eklenir.
    MANUEL oturum gibi gerçek bir kurtarma yolu bulunan durumlarda çağıran taraf
    kendi yönlendirmesini verir; böylece var olmayan bir imkân vaat edilmez.
    """
    satirlar = []
    if durum.disk_yetersiz:
        satirlar.append(
            f"boş disk alanı {boyut_metni(durum.bos_byte)} < güvenlik rezervi "
            f"{boyut_metni(durum.rezerv_byte)}"
        )
    if durum.inode_yetersiz:
        satirlar.append(
            f"boş inode {durum.bos_inode} < güvenlik rezervi {durum.rezerv_inode}"
        )
    ayrinti = "; ".join(satirlar) or "kaynak durumu bilinmiyor"
    return (
        "❌ Yeni üretim güvenli biçimde başlatılmadı: sunucuda yeterli kaynak kalmadı "
        f"({ayrinti}). Çalışan işler durdurulmadı. "
        f"{VARSAYILAN_YONLENDIRME if yonlendirme is None else yonlendirme}"
    )
