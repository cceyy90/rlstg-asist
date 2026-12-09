"""Reels altyazısı: TTS WAV'ından zamanlanmış, konuşmacı renkli ASS altyazı.

Zamanlama yöntemi (ek bağımlılık YOK; ffmpeg + Pillow zaten projede):
  * Metin zaten bilinir (TTS'e giden segmentler). Kelime kaybı/anlam bozulması
    olmaz: ekranda görünen kelimeler seslendirilenlerin BİREBİR aynısıdır.
  * Zaman, nihai WAV'dan ölçülür: ffmpeg `silencedetect` konuşma/sessizlik
    aralıklarını verir. Kelimeler konuşma süresine okunuş uzunluklarıyla
    orantılı dağıtılır; cümle/konuşmacı sınırları ölçülen sessizliklere
    ÇAPALANIR (monoton DP eşleme). Sessizlikler zaman ekseninden çıkarıldığı
    için duraklar kelimelere yedirilmez.
  * Güvenilirlik kapısı: çapa oranı, konuşma hızı ve bölümler arası hız
    tutarlılığı doğrulanamazsa altyazı ÜRETİLMEZ (tahmini/yanlış altyazı yok).
Altyazı zamanları nihai çıktının zaman çizelgesiyle aynıdır: render'da ses
t=0'da başlar ve atempo WAV'a zaten uygulanmıştır.

Altyazı render'ı ffmpeg `subtitles` (libass) filtresiyle yapılır; ffmpeg
build'inde yoksa altyazı atlanır, üretim durmaz.
"""
import math
import re
import subprocess
import warnings
import wave
from array import array
from pathlib import Path

from core.media import FFMPEG_BIN, _ffprobe_bilgi_al

FONT_KLASORU = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FONT_ADI = "Montserrat ExtraBold"
FONT_DOSYASI = FONT_KLASORU / "Montserrat-ExtraBold.ttf"

# Referans tuval 1080x1920 (kapakla aynı güvenli alanlar).
REF_W, REF_H = 1080, 1920
YAN_BOSLUK = 130            # sağ aksiyon sütunu + kenar güvenli payı
ALT_BOSLUK = 540            # Reels alt arayüzü (≥480) üstünde
FONT_PX = 60
PLAKA_YAN, PLAKA_DIKEY = 26, 14
PLAKA_ALFA = 0x66           # 0=opak, FF=şeffaf; ~%60 koyu plaka
MAKS_SATIR = 2
MAKS_KELIME = 5
MAKS_KARAKTER = 40
BEKLEME_BOLME = 0.45        # kelimeler arası bu kadar sessizlik → yeni altyazı
MIN_SURE = 0.5
TUTMA = 0.12                # son kelimeden sonra ekranda kalma

# Sessizlik analizi
SESSIZLIK_MIN = 0.10        # konuşma/sessizlik ayrımı
CAPA_MIN_BOSLUK = 0.18      # cümle sınırına çapa olabilecek en kısa sessizlik (varsayılan eşik)
CAPA_MIN_BOSLUK_ESNEK = 0.12  # kısa duraklı sesler (hızlı konuşma/DUO) için ikinci eşik
# Güvenilirlik kapısı
CAPA_ORANI_MIN = 0.5
MIN_CAPA_SINIRI = 1         # 0 sınırlı (tek cümle) oturumda zamanlama doğrulanamaz
HIZ_ORAN_ARALIK = (0.4, 2.5)
GLOBAL_HIZ_ARALIK = (6.0, 80.0)

RENKLER = {                 # ASS &HAABBGGRR
    "solo": "&H00FFFFFF",
    "female": "&H00CFB3FF",   # yumuşak pembe
    "male": "&H00FFD88E",     # açık mavi
}

_destek_onbellek = {}


def altyazi_destekleniyor_mu() -> bool:
    """ffmpeg build'inde libass `subtitles` filtresi var mı (bir kez ölçülür)."""
    if "v" not in _destek_onbellek:
        try:
            r = subprocess.run([FFMPEG_BIN, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30)
            _destek_onbellek["v"] = bool(re.search(r"\bsubtitles\b", r.stdout or "")) and FONT_DOSYASI.exists()
        except Exception:
            _destek_onbellek["v"] = False
    return _destek_onbellek["v"]


# --- Okunuş ağırlığı --------------------------------------------------------

_BIRLER = ("", "bir", "iki", "üç", "dört", "beş", "altı", "yedi", "sekiz", "dokuz")
_ONLAR = ("", "on", "yirmi", "otuz", "kırk", "elli", "altmış", "yetmiş", "seksen", "doksan")
_BASAMAK = ((10 ** 9, "milyar"), (10 ** 6, "milyon"), (1000, "bin"))
_KISALTMA_AGIRLIK = {"tl": 4, "km": 9, "kw": 9, "bg": 6, "hp": 7, "cc": 5, "kg": 8, "dk": 7, "sn": 7}
_SEMBOL_AGIRLIK = {"%": 5, "₺": 4, "$": 5, "€": 4, "°": 5}


def _uc_hane(n):
    s = []
    if n >= 100:
        s.append("yüz" if n // 100 == 1 else _BIRLER[n // 100] + "yüz")
        n %= 100
    if n >= 10:
        s.append(_ONLAR[n // 10])
        n %= 10
    if n:
        s.append(_BIRLER[n])
    return "".join(s)


def sayi_oku(n: int) -> str:
    """Tam sayının Türkçe okunuşu (uzunluk tahmini için; 0..10^12)."""
    if n == 0:
        return "sıfır"
    parcalar = []
    for deger, ad in _BASAMAK:
        if n >= deger:
            kat = n // deger
            n %= deger
            parcalar.append(("" if (ad == "bin" and kat == 1) else _uc_hane(kat)) + ad)
    if n:
        parcalar.append(_uc_hane(n))
    return "".join(parcalar)


def _rakam_okunus_uzunlugu(rakam: str) -> int:
    """'1.325.000' / '2,5' / '300' → okunuş karakter sayısı."""
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", rakam):
        rakam = rakam.replace(".", "")
    tam, _, ondalik = rakam.replace(".", ",").partition(",")
    try:
        uzun = len(sayi_oku(int(tam or 0))) if len(tam) <= 12 else len(tam) * 3
    except ValueError:
        uzun = len(tam) * 3
    if ondalik:
        uzun += 6 + len(ondalik) * 3          # "virgül" + rakamlar
    return uzun


def okunus_agirligi(token: str) -> float:
    """Tokenın konuşma süresiyle orantılı ağırlığı (≈ okunuş karakter sayısı)."""
    govde = str(token or "")
    agirlik = 1.5                              # kelime başı sabit pay
    for parca in re.finditer(r"\d[\d.,]*\d|\d|[^\W\d_]+|[%₺$€°]", govde):
        p = parca.group()
        if p[0].isdigit():
            agirlik += _rakam_okunus_uzunlugu(p)
        elif p in _SEMBOL_AGIRLIK:
            agirlik += _SEMBOL_AGIRLIK[p]
        else:
            agirlik += _KISALTMA_AGIRLIK.get(p.casefold(), len(p))
    return agirlik


# --- Ses ölçümü -------------------------------------------------------------

def _ffmpeg_stderr(args, zaman_asimi=60):
    r = subprocess.run([FFMPEG_BIN, "-hide_banner", "-nostats", *args], capture_output=True, text=True, timeout=zaman_asimi)
    return r.stderr or ""


def _wav_tepe_db(ses_yolu):
    """WAV PCM tepe seviyesi (dBFS); volumedetect ile aynı sonuç, yoksa None.

    `wave` + `audioop` (stdlib) tek geçişte ölçer; `audioop` bulunamazsa (Python
    >= 3.13) saf Python'a düşer. Ölçüm yapılamazsa volumedetect'e düşülür.
    """
    try:
        with wave.open(str(ses_yolu), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            kareler = w.readframes(w.getnframes())
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                import audioop
            tepe = audioop.max(kareler, 2)
        except (ImportError, OSError):
            ornek = array("h")
            ornek.frombytes(kareler)
            tepe = max(max(ornek), -min(ornek))
        if tepe <= 0:
            return -91.0  # dijital sessizlik: volumedetect ile aynı taban
        return 20.0 * math.log10(tepe / 32768.0)
    except Exception:
        return None


def konusma_araliklari(ses_yolu, sure=None):
    """(konuşma aralıkları, sessizlik aralıkları) — saniye cinsinden, WAV'dan ölçülür."""
    if sure is None:
        sure = float(_ffprobe_bilgi_al(str(ses_yolu)).get("duration") or 0.0)
    if sure <= 0:
        return [], []
    # Tepe seviye Python'da ölçülür (üretim WAV'ları s16 mono): eşik formülü,
    # eşik değeri ve silencedetect davranışı değişmez; FFmpeg süreci 2→1 iner.
    tepe = _wav_tepe_db(ses_yolu)
    if tepe is None:
        # WAV olarak okunamadı (farklı kapsayıcı/biçim): volumedetect'e düş.
        cikti = _ffmpeg_stderr(["-i", str(ses_yolu), "-af", "volumedetect", "-f", "null", "-"])
        m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", cikti)
        tepe = float(m.group(1)) if m else -3.0
    esik = max(-55.0, min(-30.0, tepe - 34.0))
    cikti = _ffmpeg_stderr(["-i", str(ses_yolu), "-af", f"silencedetect=noise={esik:.1f}dB:d={SESSIZLIK_MIN}", "-f", "null", "-"])
    sessizlik, basla = [], None
    for satir in cikti.splitlines():
        a = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", satir)
        b = re.search(r"silence_end:\s*(-?\d+(?:\.\d+)?)", satir)
        if a:
            basla = max(0.0, float(a.group(1)))
        elif b and basla is not None:
            sessizlik.append((basla, min(sure, float(b.group(1)))))
            basla = None
    if basla is not None:
        sessizlik.append((basla, sure))
    konusma, imlec = [], 0.0
    for s, e in sessizlik:
        if s - imlec > 0.02:
            konusma.append((imlec, s))
        imlec = max(imlec, e)
    if sure - imlec > 0.02:
        konusma.append((imlec, sure))
    return konusma, sessizlik


class _Eksen:
    """Konuşma-zamanı (u: sessizlikler çıkarılmış) ↔ gerçek zaman (t) dönüşümü."""

    def __init__(self, konusma):
        self.k = konusma
        self.bas = []
        toplam = 0.0
        for s, e in konusma:
            self.bas.append(toplam)
            toplam += e - s
        self.toplam = toplam

    def t_bas(self, u):
        """u konuşma zamanındaki an (aralık sınırında SONRAKİ aralığın başı)."""
        for (s, e), b in zip(self.k, self.bas):
            if u < b + (e - s) - 1e-9:
                return s + max(0.0, u - b)
        return self.k[-1][1]

    def t_son(self, u):
        """Bitiş anı (aralık sınırında ÖNCEKİ aralığın sonu)."""
        for (s, e), b in zip(self.k, self.bas):
            if u <= b + (e - s) + 1e-9:
                return s + max(0.0, u - b)
        return self.k[-1][1]


# --- Zamanlama --------------------------------------------------------------

_CUMLE_SONU = re.compile(r"[.!?…]+[\"'”’)]*$")


def _kelimeleri_cikar(segments):
    """[(token, konuşmacı, ağırlık, sınır)]; sınır: cümle sonu veya konuşmacı değişimi."""
    kelimeler = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        konusmaci = str(seg.get("speaker") or "").strip().lower()
        for tok in str(seg.get("text") or "").split():
            kelimeler.append({"t": tok, "k": konusmaci, "w": okunus_agirligi(tok), "sinir": False})
    for i, k in enumerate(kelimeler):
        son_mu = i == len(kelimeler) - 1
        k["sinir"] = (not son_mu) and (bool(_CUMLE_SONU.search(k["t"])) or kelimeler[i + 1]["k"] != k["k"])
    return kelimeler


def _capa_esle(sinirlar_u, bosluk_u, tol=1.5, atla_sinir=1.0, atla_bosluk=0.05):
    """Monoton DP: tahmini sınır konumları ↔ ölçülen boşluk konumları. [(k, j)] döner."""
    n, m = len(sinirlar_u), len(bosluk_u)
    INF = float("inf")
    dp = [[INF] * (m + 1) for _ in range(n + 1)]
    geri = [[None] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for k in range(n + 1):
        for j in range(m + 1):
            c = dp[k][j]
            if c == INF:
                continue
            if k < n and c + atla_sinir < dp[k + 1][j]:
                dp[k + 1][j], geri[k + 1][j] = c + atla_sinir, (k, j, None)
            if j < m and c + atla_bosluk < dp[k][j + 1]:
                dp[k][j + 1], geri[k][j + 1] = c + atla_bosluk, (k, j, None)
            if k < n and j < m:
                fark = abs(sinirlar_u[k] - bosluk_u[j])
                if fark <= tol and c + fark < dp[k + 1][j + 1]:
                    dp[k + 1][j + 1], geri[k + 1][j + 1] = c + fark, (k, j, (k, j))
    eslesme, k, j = [], n, m
    while (k, j) != (0, 0):
        onceki = geri[k][j]
        if onceki is None:
            break
        if onceki[2] is not None:
            eslesme.append(onceki[2])
        k, j = onceki[0], onceki[1]
    return sorted(eslesme)


def _eslesmeyi_bul(sinir_u, bosluk_u, sinir_w, toplam_w, toplam_u, hiz_genel):
    """İlk DP + ikinci geçiş + parça hız tutarlılığı (PR ile aynı sıra/sınır).

    Çapa üretilemiyorsa []; hız tutarlılığı reddediyorsa None döner.
    """
    if not sinir_u or not bosluk_u:
        return []
    eslesme = _capa_esle(sinir_u, bosluk_u)
    # İkinci geçiş: çapalarla düzeltilmiş tahminle eşleşmeyenleri yeniden dene.
    for _ in range(2):
        dugum = sorted({(0.0, 0.0), (toplam_w, toplam_u), *[(sinir_w[k], bosluk_u[j]) for k, j in eslesme]})
        kullanilan_k = {k for k, _ in eslesme}
        kullanilan_j = {j for _, j in eslesme}
        yeni = list(eslesme)
        for k in range(len(sinir_w)):
            if k in kullanilan_k:
                continue
            tahmin = _interp(dugum, sinir_w[k])
            sol = max([j for kk, j in yeni if kk < k], default=-1)
            sag = min([j for kk, j in yeni if kk > k], default=len(bosluk_u))
            adaylar = [j for j in range(sol + 1, sag) if j not in kullanilan_j and abs(bosluk_u[j] - tahmin) <= 0.6]
            if adaylar:
                j = min(adaylar, key=lambda x: abs(bosluk_u[x] - tahmin))
                yeni.append((k, j))
                kullanilan_k.add(k)
                kullanilan_j.add(j)
        if len(yeni) == len(eslesme):
            break
        eslesme = sorted(yeni)
    # Parça hız tutarlılığı: tutarsız çapa düşürülür; son bölüm tutarsızsa reddet.
    for _ in range(len(eslesme) + 1):
        dugum = [(0.0, 0.0)] + [(sinir_w[k], bosluk_u[j]) for k, j in eslesme] + [(toplam_w, toplam_u)]
        kotu = None
        for idx in range(1, len(dugum)):
            dw, du = dugum[idx][0] - dugum[idx - 1][0], dugum[idx][1] - dugum[idx - 1][1]
            if dw < 20:
                continue
            oran = (dw / du) / hiz_genel if du > 0.05 else 99.0
            if not (HIZ_ORAN_ARALIK[0] <= oran <= HIZ_ORAN_ARALIK[1]):
                kotu = idx - 1
                break
        if kotu is None:
            break
        if 0 <= kotu < len(eslesme):
            eslesme.pop(kotu)
        else:
            return None
    else:
        return None
    return eslesme


def _interp(dugumler, w):
    """(W, u) düğümleri arasında doğrusal u(W)."""
    for (w0, u0), (w1, u1) in zip(dugumler, dugumler[1:]):
        if w <= w1:
            return u0 if w1 == w0 else u0 + (u1 - u0) * (w - w0) / (w1 - w0)
    return dugumler[-1][1]


def _kelime_ve_sure(segments, ses_yolu, log=None, sure=None):
    """(kelime listesi, toplam süre); güvenilir zamanlama yoksa (None, None).

    `sure` verilirse ffprobe tekrarlanmaz; altyazi_hazirla tek ölçümü paylaşır.
    """
    def _log(m):
        if callable(log):
            log(m)

    kelimeler = _kelimeleri_cikar(segments)
    if len(kelimeler) < 2:
        _log("ℹ️ Altyazı atlandı: seslendirmede yeterli kelime yok.")
        return None, None
    if sure is None:
        sure = float(_ffprobe_bilgi_al(str(ses_yolu)).get("duration") or 0.0)
    konusma, sessizlik = konusma_araliklari(ses_yolu, sure)
    if not konusma:
        _log("⚠️ Altyazı atlandı: ses dosyasında konuşma aralığı ölçülemedi.")
        return None, None
    eksen = _Eksen(konusma)
    if eksen.toplam < 0.5:
        _log("⚠️ Altyazı atlandı: ölçülen konuşma süresi çok kısa.")
        return None, None
    if konusma[0][0] > 3.0 or sure - konusma[-1][1] > 3.0:
        _log("⚠️ Altyazı atlandı: konuşma başı/sonu beklenenden çok uzakta (ses metinle uyuşmuyor olabilir).")
        return None, None

    wkum, toplam_w = [], 0.0
    for k in kelimeler:
        toplam_w += k["w"]
        wkum.append(toplam_w)
    hiz_genel = toplam_w / eksen.toplam
    if not (GLOBAL_HIZ_ARALIK[0] <= hiz_genel <= GLOBAL_HIZ_ARALIK[1]):
        _log(f"⚠️ Altyazı atlandı: konuşma hızı ({hiz_genel:.1f} ağırlık/sn) makul aralık dışında; metin-ses uyuşmuyor olabilir.")
        return None, None

    sinirlar = [i for i, k in enumerate(kelimeler) if k["sinir"]]     # sınır kelimenin SONUNDA
    sinir_w = [wkum[i] for i in sinirlar]
    sinir_u = [eksen.toplam * w / toplam_w for w in sinir_w]
    ilk, son = konusma[0][0], konusma[-1][1]

    # --- Güvenilirlik kapısı (bulgu #1) -------------------------------------
    # Tek/sıfır cümle sınırında doğrulanabilir çapa yoktur; tahmin üretilmez.
    if len(sinirlar) < MIN_CAPA_SINIRI:
        _log(f"ℹ️ Altyazı atlandı: doğrulanabilir cümle sınırı yok ({len(sinirlar)} sınır); tahmini zamanlama kullanılmaz.")
        return None, None

    def _gecis(cmin):
        # İç boşluklar (baştaki/sondaki sessizlik hariç) ve konuşma-zamanı konumları.
        bosluklar = [(s, e) for s, e in sessizlik
                     if s > ilk + 1e-6 and e < son - 1e-6 and (e - s) >= cmin]
        bosluk_u = [sum(min(e2, s) - s2 for s2, e2 in konusma if s2 < s) for s, _e in bosluklar]
        es = _eslesmeyi_bul(sinir_u, bosluk_u, sinir_w, toplam_w, eksen.toplam, hiz_genel)
        return es, bosluklar, bosluk_u

    # İki eşikli çapa arayışı: önce varsayılan eşik (0.18); kısa duraklı sesler
    # (hızlı konuşma, Gemini DUO) için 0.12 ile tekrar. En çok çapa doğrulayan
    # geçiş seçilir; eşitlikte daha yüksek (daha güvenli) eşik kazanır.
    gecisler = []
    for cmin in (CAPA_MIN_BOSLUK, CAPA_MIN_BOSLUK_ESNEK):
        es, bosluklar, bosluk_u = _gecis(cmin)
        gecisler.append((es, bosluklar, bosluk_u, cmin))
    kullanilabilir = [g for g in gecisler if g[0] is not None]
    if not kullanilabilir:
        _log("⚠️ Altyazı atlandı: son bölümün konuşma hızı tutarsız (ses metinle uyuşmuyor olabilir).")
        return None, None
    eslesme, bosluklar, bosluk_u, esik = max(kullanilabilir, key=lambda g: (len(g[0]), g[3]))

    if len(eslesme) / len(sinirlar) < CAPA_ORANI_MIN:
        _log(f"⚠️ Altyazı atlandı: cümle sınırlarının yalnız {len(eslesme)}/{len(sinirlar)}'i sesteki "
             f"duraklarla doğrulanabildi (tahmini zamanlama kullanılmaz).")
        return None, None

    dugum = [(0.0, 0.0)] + [(sinir_w[k], bosluk_u[j]) for k, j in eslesme] + [(toplam_w, eksen.toplam)]
    sonuc, onceki_w = [], 0.0
    for k, w_son in zip(kelimeler, wkum):
        bas = eksen.t_bas(_interp(dugum, onceki_w))
        bit = max(bas + 0.05, eksen.t_son(_interp(dugum, w_son)))
        sonuc.append({"t": k["t"], "k": k["k"], "bas": round(bas, 3), "bit": round(min(bit, sure), 3)})
        onceki_w = w_son
    esik_not = f" | eşik {esik:.2f}s" if esik != CAPA_MIN_BOSLUK else ""
    _log(f"🔤 Altyazı zamanlaması: {len(sonuc)} kelime | konuşma {eksen.toplam:.1f}s/{sure:.1f}s | "
         f"cümle çapası {len(eslesme)}/{len(sinirlar)} | {len(bosluklar)} duraklama{esik_not}")
    return sonuc, sure


def kelime_zamanlari(segments, ses_yolu, log=None):
    """Kelime başına {t, k, bas, bit} listesi; güvenilir zamanlama yoksa None."""
    kelimeler, _ = _kelime_ve_sure(segments, ses_yolu, log)
    return kelimeler

# --- Bölme + ASS ------------------------------------------------------------

def _olcer(px):
    from PIL import ImageFont
    font = ImageFont.truetype(str(FONT_DOSYASI), int(round(px)))
    return font, font.getlength


def _satirlara_bol(tokenlar, genislik_px, olc):
    """İki satıra dengeli böler; sığmazsa None."""
    tam = " ".join(tokenlar)
    if olc(tam) <= genislik_px:
        return [tam]
    en_iyi = None
    for i in range(1, len(tokenlar)):
        a, b = " ".join(tokenlar[:i]), " ".join(tokenlar[i:])
        w = max(olc(a), olc(b))
        if w <= genislik_px and (en_iyi is None or w < en_iyi[0]):
            en_iyi = (w, [a, b])
    return en_iyi[1] if en_iyi else None


def _temiz(tok):
    return re.sub(r"[{}\\]", "", tok)


def altyazi_olaylari(kelimeler, genislik=REF_W, yukseklik=REF_H, sure=None):
    """Kelimeleri okunur altyazı bloklarına böler: [{bas, bit, satirlar, konusmaci}]."""
    olcek = min(genislik / REF_W, yukseklik / REF_H)
    px = FONT_PX * olcek
    _font, olc = _olcer(px)
    azami = genislik - 2 * YAN_BOSLUK * olcek - 2 * PLAKA_YAN * olcek
    bloklar, mevcut = [], []

    def _kapat():
        if mevcut:
            bloklar.append(list(mevcut))
            mevcut.clear()

    for i, k in enumerate(kelimeler):
        if mevcut:
            onceki = mevcut[-1]
            bosluk = k["bas"] - onceki["bit"]
            if k["k"] != onceki["k"] or bosluk > BEKLEME_BOLME or len(mevcut) >= MAKS_KELIME:
                _kapat()
            else:
                aday = [x["t"] for x in mevcut] + [k["t"]]
                if len(" ".join(aday)) > MAKS_KARAKTER or _satirlara_bol([_temiz(t) for t in aday], azami, olc) is None:
                    _kapat()
        mevcut.append(k)
        t = k["t"]
        sert = bool(_CUMLE_SONU.search(t))
        yumusak = t.endswith((",", ";", ":", "—", "–")) and len(mevcut) >= 3
        if sert or yumusak:
            _kapat()
    _kapat()

    # Tek kelimelik artık blok (ör. cümlenin son kelimesi): önceki bloktan bir kelime devral.
    for i in range(1, len(bloklar)):
        onceki, bu = bloklar[i - 1], bloklar[i]
        if (len(bu) == 1 and len(onceki) >= 3 and onceki[-1]["k"] == bu[0]["k"]
                and not _CUMLE_SONU.search(onceki[-1]["t"]) and not _CUMLE_SONU.search(onceki[-2]["t"])
                and bu[0]["bas"] - onceki[-1]["bit"] <= BEKLEME_BOLME):
            aday = [_temiz(x["t"]) for x in (onceki[-1:] + bu)]
            if _satirlara_bol(aday, azami, olc) is not None:
                bu.insert(0, onceki.pop())

    olaylar = []
    for blok in bloklar:
        tokenlar = [_temiz(x["t"]) for x in blok]
        tokenlar[-1] = tokenlar[-1].rstrip(",;:")
        satirlar = _satirlara_bol(tokenlar, azami, olc) or [" ".join(tokenlar)]
        olaylar.append({"bas": blok[0]["bas"], "bit": blok[-1]["bit"] + TUTMA, "satirlar": satirlar, "konusmaci": blok[0]["k"]})
    # Süre düzeltme: çok kısa blokları sonrakine kadar uzat, çakışmayı kes.
    for i, o in enumerate(olaylar):
        sonraki = olaylar[i + 1]["bas"] if i + 1 < len(olaylar) else (sure or o["bit"])
        if o["bit"] - o["bas"] < MIN_SURE:
            o["bit"] = min(o["bas"] + MIN_SURE, sonraki)
        if sonraki - o["bit"] < 0.25:           # hızlı ardışık: kesintisiz geçiş
            o["bit"] = max(o["bit"], sonraki - 0.02) if sonraki - o["bit"] > 0 else sonraki - 0.02
        o["bit"] = min(o["bit"], sonraki - 0.02 if i + 1 < len(olaylar) else (sure or o["bit"]))
        o["bit"] = max(o["bit"], o["bas"] + 0.1)
        if i + 1 < len(olaylar):
            # Bulgu #2: 0.1sn'lik minimum süre uzatması sonraki bloğun başını
            # geçemecek — çakışan iki altyazı satırı görünürlüğü bozar.
            ust = sonraki - 0.02 if sonraki - 0.02 > o["bas"] else sonraki
            o["bit"] = min(o["bit"], ust)
    return olaylar


def _ass_zaman(sn):
    sn = max(0.0, float(sn))
    cs = int(round(sn * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_olustur(olaylar, genislik=REF_W, yukseklik=REF_H, duo=False):
    """Plaka (yarı saydam koyu dikdörtgen) + konuşmacı renkli metin; PlayRes = çıktı boyutu."""
    olcek = min(genislik / REF_W, yukseklik / REF_H)
    px = FONT_PX * olcek
    font, olc = _olcer(px)
    asc, desc = font.getmetrics()
    satir_h = asc + desc
    yan, dikey = PLAKA_YAN * olcek, PLAKA_DIKEY * olcek
    alt_y = yukseklik - ALT_BOSLUK * olcek               # blok alt kenarı
    stiller = ["Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"]
    for ad, renk in (("solo", RENKLER["solo"]), ("female", RENKLER["female"]), ("male", RENKLER["male"])):
        stiller.append(
            f"Style: {ad},{FONT_ADI},{int(round(px))},{renk},{renk},&H00101014,&H80000000,0,0,0,0,100,100,0,0,1,"
            f"{max(1, round(3 * olcek))},{max(0, round(2 * olcek))},5,0,0,0,1"
        )
    stiller.append("Style: plaka,Arial,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1")
    satirlar = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {int(genislik)}", f"PlayResY: {int(yukseklik)}",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "YCbCr Matrix: None", "",
        "[V4+ Styles]", *stiller, "",
        "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for o in olaylar:
        w = max(olc(s) for s in o["satirlar"]) + 2 * yan
        h = len(o["satirlar"]) * satir_h + 2 * dikey
        x0, y0 = (genislik - w) / 2, alt_y - h
        bas, bit = _ass_zaman(o["bas"]), _ass_zaman(o["bit"])
        satirlar.append(
            f"Dialogue: 0,{bas},{bit},plaka,,0,0,0,,"
            f"{{\\pos({x0:.1f},{y0:.1f})\\an7\\1c&H000000&\\1a&H{PLAKA_ALFA:02X}&\\bord0\\shad0\\p1}}"
            f"m 0 0 l {w:.0f} 0 {w:.0f} {h:.0f} 0 {h:.0f}{{\\p0}}"
        )
        stil = o["konusmaci"] if (duo and o["konusmaci"] in ("female", "male")) else "solo"
        metin = "\\N".join(o["satirlar"])
        satirlar.append(
            f"Dialogue: 1,{bas},{bit},{stil},,0,0,0,,"
            f"{{\\an5\\pos({genislik / 2:.1f},{y0 + h / 2:.1f})}}{metin}"
        )
    return "\n".join(satirlar) + "\n"


def altyazi_hazirla(segments, ses_yolu, genislik, yukseklik, log, klasor, duo=False):
    """Render için {'ass_yolu','fontsdir','olay_sayisi'} veya None (altyazısız devam)."""
    try:
        if not altyazi_destekleniyor_mu():
            log("⚠️ Altyazı atlandı: ffmpeg build'inde libass (subtitles filtresi) veya font dosyası yok.")
            return None
        kelimeler, sure = _kelime_ve_sure(segments, ses_yolu, log)
        if not kelimeler:
            return None
        olaylar = altyazi_olaylari(kelimeler, genislik, yukseklik, sure)
        if not olaylar:
            return None
        ass = Path(klasor) / "altyazi.ass"
        ass.write_text(ass_olustur(olaylar, genislik, yukseklik, duo=duo), encoding="utf-8")
        log(f"🔤 Altyazı hazır: {len(olaylar)} blok | {genislik}x{yukseklik} | {'DUO renkli' if duo else 'tek renk'}.")
        return {"ass_yolu": str(ass), "fontsdir": str(FONT_KLASORU), "olay_sayisi": len(olaylar)}
    except Exception as exc:
        log(f"⚠️ Altyazı hazırlanamadı; altyazısız devam ediliyor: {type(exc).__name__}: {str(exc)[:160]}")
        return None


def altyazi_filtresi(altyazi):
    """ffmpeg `subtitles` filtre parçası (yol/boşluk/iki nokta güvenli kaçışlı)."""
    def _k(yol):
        return str(yol).replace("\\", "/").replace("'", r"'\''").replace(":", r"\:")
    return f"subtitles=filename='{_k(altyazi['ass_yolu'])}':fontsdir='{_k(altyazi['fontsdir'])}'"
