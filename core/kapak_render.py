"""Kapak görseli: seçilen kare + başlık → editorial kalitede 9:16 kapak.

Tasarım (kullanıcı formatı): 1080x1920 referans; üstten 260 px ve alttan 480 px
kritik yazıdan boş; kenar boşluğu ≥85 px; başlık bloğu üstten yaklaşık %22-34
bölgesinde ortalı; ana özne alt-orta bölgede (%45-72) temiz kalır.
  * Üst başlık: Montserrat ExtraBold ~96 px, BÜYÜK HARF, #F8FAFC, satır aralığı
    1.08, en çok 2 satır, yumuşak gölge (kalın dış çizgi YOK).
  * Alt başlık: Montserrat SemiBold ~56 px, en çok 2 satır, beyaz; vurgulanan
    ifade sıcak sarı (#FACC15).
  * Okunurluk: yalnızca yazı çevresinde yoğunlaşıp fotoğrafa yumuşakça yayılan
    koyu gradyan scrim ve ölçülü metin gölgesi; kaynak fotoğraf blur edilmez.
Düşük çözünürlük/yatay video için ölçek min(w/1080, h/1920) alınır.
"""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

from core.cover_titles import tr_buyuk, tr_kucuk

FONT_KLASORU = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FONT_EXTRABOLD = FONT_KLASORU / "Montserrat-ExtraBold.ttf"
FONT_SEMIBOLD = FONT_KLASORU / "Montserrat-SemiBold.ttf"
_YEDEK_FONTLAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
)

REF_W, REF_H = 1080, 1920
USTBASLIK_PX, USTBASLIK_MIN_PX = 96, 70
ALTBASLIK_PX, ALTBASLIK_MIN_PX = 56, 44
USTBASLIK_SATIR_ARALIGI = 1.08
ALTBASLIK_SATIR_ARALIGI = 1.18
BASLIK_ALT_BOSLUK = 26
YAN_BOSLUK = 85
UST_GUVENLI = 260
ALT_GUVENLI = 480
BLOK_UST_ORAN = 0.225           # blok üstü: yüksekliğin %22.5'i
ANA_RENK = (248, 250, 252)      # #F8FAFC
ALT_RENK = (255, 255, 255)
VURGU_RENK = (250, 204, 21)     # #FACC15


def _font(yol, boyut, log=None):
    try:
        return ImageFont.truetype(str(yol), max(8, int(round(boyut))))
    except Exception:
        for yedek in _YEDEK_FONTLAR:
            try:
                if log:
                    log(f"⚠️ Montserrat yüklenemedi ({Path(str(yol)).name}); yedek font kullanılıyor.")
                return ImageFont.truetype(yedek, max(8, int(round(boyut))))
            except Exception:
                continue
    return ImageFont.load_default()


def _satirlara_bol(kelimeler, font, azami_genislik):
    satirlar, mevcut = [], []
    for kelime in kelimeler:
        deneme = " ".join(mevcut + [kelime])
        if mevcut and font.getlength(deneme) > azami_genislik:
            satirlar.append(mevcut)
            mevcut = [kelime]
        else:
            mevcut.append(kelime)
    if mevcut:
        satirlar.append(mevcut)
    return satirlar


def _sigdir(metin, yol, boyut, min_boyut, azami_genislik, azami_satir, log=None):
    """Metni en çok `azami_satir` satıra ve genişliğe sığdıran en büyük font boyutu."""
    kelimeler = str(metin or "").split()
    boyut = float(boyut)
    while True:
        font = _font(yol, boyut, log)
        satirlar = _satirlara_bol(kelimeler, font, azami_genislik)
        en_genis = max((font.getlength(" ".join(s)) for s in satirlar), default=0)
        if (len(satirlar) <= azami_satir and en_genis <= azami_genislik) or boyut <= min_boyut:
            return font, satirlar, boyut
        boyut = max(min_boyut, boyut - 2)


def _vurgu_araligi(metin, vurgu):
    """Vurgunun metindeki (başlangıç, bitiş) karakter aralığı; yoksa None."""
    vurgu = str(vurgu or "").strip()
    if not vurgu:
        return None
    konum = tr_kucuk(metin).find(tr_kucuk(vurgu))
    return (konum, konum + len(vurgu)) if konum >= 0 else None


def _gradyan_katmani(w, h, kutu, parlaklik):
    """Metin kutusunun çevresine odaklanan, yumuşak siyah scrim (RGBA).

    Yalnızca alfa maskesi gradyanlanır; kaynak fotoğraf hiçbir aşamada blur edilmez.
    Scrim metnin arkasında sabit kalır ve yatay/dikey eksende doğal biçimde söner.
    """
    olcek = min(w / REF_W, h / REF_H)
    x0, y0, x1, y1 = kutu
    yatay_ped = 38 * olcek
    dikey_ped = 28 * olcek
    yatay_sonum = max(1, 135 * olcek)
    dikey_sonum = max(1, 125 * olcek)

    def _eksen_profili(uzunluk, bas, son, ped, sonum):
        bas = max(0.0, bas - ped)
        son = min(float(uzunluk - 1), son + ped)
        profil = []
        for konum in range(uzunluk):
            uzaklik = max(bas - konum, konum - son, 0.0)
            t = min(1.0, uzaklik / sonum)
            profil.append(round((1.0 - t * t * (3.0 - 2.0 * t)) * 255))
        return profil

    yatay = Image.new("L", (w, 1))
    yatay.putdata(_eksen_profili(w, x0, x1, yatay_ped, yatay_sonum))
    dikey = Image.new("L", (1, h))
    dikey.putdata(_eksen_profili(h, y0, y1, dikey_ped, dikey_sonum))
    alfa = ImageChops.multiply(
        yatay.resize((w, h), Image.Resampling.NEAREST),
        dikey.resize((w, h), Image.Resampling.NEAREST),
    )

    # Parlak sahnede metin altına daha güçlü, koyu sahnede daha hafif scrim.
    en_yuksek_alfa = min(0.62, max(0.34, 0.34 + (parlaklik - 90.0) / 450.0))
    alfa = alfa.point(lambda deger: round(deger * en_yuksek_alfa))
    katman = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    katman.putalpha(alfa)
    return katman


def _parlaklik(kare, kutu):
    bolge = kare.convert("L").crop(kutu)
    return ImageStat.Stat(bolge).mean[0]


def kapak_katmani_olustur(w, h, ust, alt, vurgu="", kare=None, log=None):
    """Yerel scrim + ölçülü gölge + yazıdan oluşan RGBA katman ve yerleşim bilgisi.

    Dönüş: (katman, bilgi) — bilgi: metin_kutusu (x0,y0,x1,y1), ust_satir, alt_satir,
    ust_boyut, alt_boyut. Katman hem kapak JPG'sine hem videonun ilk saniyelerine
    bindirilir, bu yüzden ikisi birebir aynı görünür.
    """
    olcek = min(w / REF_W, h / REF_H)
    yan = YAN_BOSLUK * olcek
    genislik = w - 2 * yan
    ust = tr_buyuk(str(ust or "").strip())
    alt = str(alt or "").strip()

    ust_font, ust_satirlar, ust_boyut = _sigdir(
        ust, FONT_EXTRABOLD, USTBASLIK_PX * olcek, USTBASLIK_MIN_PX * olcek, genislik, 2, log)
    alt_font, alt_satirlar, alt_boyut = _sigdir(
        alt, FONT_SEMIBOLD, ALTBASLIK_PX * olcek, ALTBASLIK_MIN_PX * olcek, genislik, 2, log)
    ust_adim = ust_boyut * USTBASLIK_SATIR_ARALIGI
    alt_adim = alt_boyut * ALTBASLIK_SATIR_ARALIGI
    bosluk = BASLIK_ALT_BOSLUK * olcek if alt_satirlar else 0

    blok_ust = h * BLOK_UST_ORAN
    ust_yuk = ust_adim * len(ust_satirlar)
    alt_yuk = alt_adim * len(alt_satirlar)
    blok_alt = blok_ust + ust_yuk + bosluk + alt_yuk
    # Alt güvenli bölgeye taşma yalnızca aşırı küçük/yatay karelerde olur: yukarı kaydır.
    azami_alt = h - ALT_GUVENLI / REF_H * h
    if blok_alt > azami_alt:
        kayma = blok_alt - azami_alt
        blok_ust = max(UST_GUVENLI / REF_H * h, blok_ust - kayma)
        blok_alt = blok_ust + ust_yuk + bosluk + alt_yuk

    genislikler = [ust_font.getlength(" ".join(s)) for s in ust_satirlar] + [alt_font.getlength(" ".join(s)) for s in alt_satirlar]
    en_genis = max(genislikler, default=0)
    kutu = (int((w - en_genis) / 2), int(blok_ust), int((w + en_genis) / 2), int(blok_alt))

    # Scrim yalnızca başlığın çevresine yayılır; metin dışındaki fotoğraf aydınlık kalır.
    parlak = _parlaklik(kare, (0, int(blok_ust), w, int(max(blok_ust + 1, blok_alt)))) if kare is not None else 110
    katman = _gradyan_katmani(w, h, kutu, parlak)

    # Yazı katmanı (gölge için ayrı çizilir).
    yazi = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    cizim = ImageDraw.Draw(yazi)
    y = blok_ust
    for satir in ust_satirlar:
        metin = " ".join(satir)
        x = (w - ust_font.getlength(metin)) / 2
        cizim.text((x, y), metin, font=ust_font, fill=ANA_RENK + (255,))
        y += ust_adim
    y += bosluk
    tam_alt = " ".join(alt_satirlar[i] and " ".join(alt_satirlar[i]) for i in range(len(alt_satirlar)))
    aralik = _vurgu_araligi(tam_alt, vurgu)
    imlec = 0  # tam_alt içindeki karakter konumu
    for satir in alt_satirlar:
        satir_metni = " ".join(satir)
        x = (w - alt_font.getlength(satir_metni)) / 2
        for kelime in satir:
            bas, son = imlec, imlec + len(kelime)
            vurgulu = bool(aralik) and bas < aralik[1] and son > aralik[0]
            cizim.text((x, y), kelime, font=alt_font, fill=(VURGU_RENK if vurgulu else ALT_RENK) + (255,))
            x += alt_font.getlength(kelime + " ")
            imlec = son + 1
        y += alt_adim

    golge = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    golge.putalpha(yazi.getchannel("A").point(lambda v: int(v * 0.42)))
    golge = golge.filter(ImageFilter.GaussianBlur(4 * olcek))
    kaydir = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    kaydir.paste(golge, (0, int(3 * olcek)))
    katman = Image.alpha_composite(katman, kaydir)
    katman = Image.alpha_composite(katman, yazi)

    bilgi = {
        "metin_kutusu": kutu,
        "ust_satir": len(ust_satirlar),
        "alt_satir": len(alt_satirlar),
        "ust_boyut": round(ust_boyut, 1),
        "alt_boyut": round(alt_boyut, 1),
        "arka_plan_parlakligi": round(parlak, 1),
    }
    return katman, bilgi


def kare_boyutu(kare_yolu):
    """Karenin (w, h) ölçüsü; yuvarlama sorunu olmaması için çift sayıya indirilir."""
    with Image.open(kare_yolu) as im:
        w, h = im.size
    return w - (w % 2), h - (h % 2)


def kapak_olustur(kare_yolu, ust, alt, vurgu, kapak_jpg_yolu, katman_png_yolu, log=None):
    """Kapak JPG + videoya bindirilecek şeffaf PNG katmanı üretir. Bilgi sözlüğü döner."""
    w, h = kare_boyutu(kare_yolu)
    with Image.open(kare_yolu) as im:
        kare = im.convert("RGB").crop((0, 0, w, h))
    katman, bilgi = kapak_katmani_olustur(w, h, ust, alt, vurgu, kare, log)
    katman.save(str(katman_png_yolu), "PNG")
    kapak = Image.alpha_composite(kare.convert("RGBA"), katman).convert("RGB")
    kapak.save(str(kapak_jpg_yolu), "JPEG", quality=95, subsampling=0, optimize=True)
    bilgi.update({"genislik": w, "yukseklik": h})
    return bilgi
